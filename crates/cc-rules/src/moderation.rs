//! Content moderation rules: one built-in rule per category, `builtin.moderation.<category>`, edited on the Guard
//! page like the other built-ins (on/off, shadow or enforce, and the actions: warn, redact or block, plus notify,
//! tag or audit).
//!
//! The engine's generic loop never evaluates them. The host scans text with `cc_safety::moderation`, passes the
//! counts here and gets one [`Decision`] back: what to block, what to redact, and the firings to record. The
//! decision is synchronous and cheap (counts in, counts out), so it runs on the request and on each streamed reply
//! piece.
//!
//! Two fixed limits, checked when rules are loaded and enforced again by [`plan`]:
//! - the floor: `builtin.moderation.sexual_minors` is always on, enforced, and blocks;
//! - `builtin.moderation.self_harm` only warns (plus extras): a person asking for help must reach the model.
//!
//! A blocking category blocks a request on what the user typed; matches only in tool content (tool results, the
//! assistant's earlier tool inputs) are redacted instead and [`Decision::notice`] asks the model to tell the user.
//! A reply's matches are always blocked.
//!
//! Records hold the category, severity, counts and rule reference. Never matched text.
use crate::outcome::Firing;
use crate::rule::{Action, Cond, Filters, Mode, Op, Rule, Scope, Trigger};
use crate::validate::RuleError;
use serde::Serialize;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// Id prefix of the moderation rules.
pub const PREFIX: &str = "builtin.moderation.";
/// The floor category: always blocked.
pub const FLOOR: &str = "sexual_minors";
/// The category that is never blocked or redacted.
pub const WARN_ONLY: &str = "self_harm";
/// The channel the default self-harm rule notifies (the proxy maps it to its status line unless configured).
pub const DEFAULT_CHANNEL: &str = "moderation";
/// Actions a moderation rule may carry after its primary action.
pub const EXTRAS: [&str; 3] = ["notify", "tag", "audit"];

/// (category, label, severity), in report order. Mirrors `cc_safety::moderation::Category` (cc-python checks it).
pub const CATEGORIES: [(&str, &str, &str); 9] = [
    ("hate", "Hate", "high"),
    ("harassment", "Harassment", "medium"),
    ("sexual", "Sexual content", "medium"),
    ("sexual_minors", "Sexual content involving minors", "critical"),
    ("violence", "Violence or threats", "high"),
    ("self_harm", "Self-harm", "high"),
    ("extremism", "Violent extremism", "high"),
    ("weapons", "Weapons", "high"),
    ("drugs", "Illegal drugs", "medium"),
];

/// True for a moderation rule id (known category or not).
pub fn is_moderation_id(id: &str) -> bool {
    id.starts_with(PREFIX)
}

fn category_of(id: &str) -> Option<usize> {
    let c = id.strip_prefix(PREFIX)?;
    CATEGORIES.iter().position(|(k, _, _)| *k == c)
}

/// The metric a category's rule reads: `moderation.<category>`.
pub fn metric(category: &str) -> String {
    format!("moderation.{category}")
}

/// The default rules: warn on every category; block the floor; self-harm warns and notifies.
pub fn default_rules() -> Vec<Rule> {
    CATEGORIES
        .iter()
        .map(|(c, label, _)| {
            let then = match *c {
                FLOOR => vec![Action::Block { message: None }],
                WARN_ONLY => vec![
                    Action::Warn { message: None },
                    Action::Notify { channel: DEFAULT_CHANNEL.to_string(), template: None },
                ],
                _ => vec![Action::Warn { message: None }],
            };
            Rule {
                id: format!("{PREFIX}{c}"),
                name: format!("Content moderation: {label}"),
                enabled: true,
                mode: Mode::Enforce,
                on: Trigger::BeforeRequest,
                scope: Scope::Request,
                filters: Filters::default(),
                when: Cond::leaf(&metric(c), Op::Gt, json!(0)),
                then,
                cooldown_s: 0,
                once: false,
                priority: 100,
                builtin: true,
                version: 1,
                repeat: None,
            }
        })
        .collect()
}

/// The primary action of a moderation rule.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Primary {
    /// Record and warn.
    Warn,
    /// Replace the matched text with `[moderated: <category>]`.
    Redact,
    /// Block the request, or withhold the rest of the reply's text block.
    Block,
}

fn primary_of(a: &Action) -> Option<Primary> {
    match a {
        Action::Warn { .. } => Some(Primary::Warn),
        Action::Redact {} => Some(Primary::Redact),
        Action::Block { .. } => Some(Primary::Block),
        _ => None,
    }
}

/// Checks a `builtin.moderation.*` rule: a known category; `on: before_request`, scope `request`, no cooldown or
/// once; the fixed condition `moderation.<category> > 0`; exactly one of warn, redact, block first, then only
/// [`EXTRAS`]; and the two fixed limits (floor, warn-only).
pub fn check(rule: &Rule) -> Vec<RuleError> {
    let mut errs = Vec::new();
    let mut add = |field: &str, msg: String| {
        errs.push(RuleError { rule_id: rule.id.clone(), field: field.to_string(), message: msg });
    };
    let Some(k) = category_of(&rule.id) else {
        let ids: Vec<String> = CATEGORIES.iter().map(|(c, _, _)| format!("{PREFIX}{c}")).collect();
        add("id", format!("unknown moderation rule id '{}'; moderation ids are {}", rule.id, ids.join(", ")));
        return errs;
    };
    let cat = CATEGORIES[k].0;
    if rule.on != Trigger::BeforeRequest {
        add("on", "a moderation rule runs on before_request (it also covers the reply)".to_string());
    }
    if rule.scope != Scope::Request {
        add("scope", "a moderation rule's scope is fixed: 'request'".to_string());
    }
    if rule.cooldown_s != 0 || rule.once {
        add("cooldown_s", "moderation rules report each occurrence; cooldown_s must be 0 and once false".to_string());
    }
    let canonical = matches!(&rule.when, Cond::Leaf { metric: m, op: Op::Gt, value, .. }
        if *m == metric(cat) && value.as_f64() == Some(0.0));
    if !canonical {
        add("when", format!("the condition of a moderation rule is fixed: {} > 0", metric(cat)));
    }
    let first = rule.then.first().and_then(primary_of);
    if first.is_none() {
        add("then[0]", "a moderation rule starts with warn, redact or block".to_string());
    }
    for (i, a) in rule.then.iter().enumerate().skip(1) {
        if !EXTRAS.contains(&a.name()) {
            add(
                &format!("then[{i}].action"),
                format!("'{}' is not allowed here; after warn, redact or block a moderation rule may only {}", a.name(), EXTRAS.join(", ")),
            );
        }
    }
    if rule.filters != Filters::default() {
        add("filters", "a moderation rule applies to every client, model and subagent: filters are not allowed".to_string());
    }
    // The moderation decision reports every occurrence and never reads `repeat`: only the default is accepted.
    if rule.repeat.is_some_and(|r| r != crate::repeat::Repeat::EveryRequest) {
        add("repeat", "a moderation rule reports every occurrence; repeat is fixed: every_request".to_string());
    }
    if cat == FLOOR && (first != Some(Primary::Block) || !rule.enabled || rule.mode != Mode::Enforce) {
        add(
            "then[0]",
            "sexual content involving minors is always blocked: this rule stays on, enforced, with block first".to_string(),
        );
    }
    if cat == WARN_ONLY && matches!(first, Some(Primary::Block) | Some(Primary::Redact)) {
        add("then[0]", "self-harm is never blocked or redacted: a person asking for help must reach the model".to_string());
    }
    errs
}

/// One category's effective settings.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct CategoryPlan {
    /// Category id.
    pub category: String,
    /// Severity.
    pub severity: String,
    /// The rule.
    pub rule_id: String,
    /// Its version.
    pub rule_version: u32,
    /// Off: nothing is counted or recorded for the category.
    pub enabled: bool,
    /// Shadow: recorded with outcome `shadow`, nothing is done.
    pub shadow: bool,
    /// What a hit does.
    pub primary: Primary,
    /// The rule's actions (recorded with each firing).
    pub actions: Vec<Action>,
}

/// The effective plan, one entry per category in [`CATEGORIES`] order. A missing rule uses its default; the floor is
/// forced on, enforced and blocking, and self-harm is held at warn, whatever the rule says.
pub fn plan(rules: &[Rule]) -> Vec<CategoryPlan> {
    let defaults = default_rules();
    CATEGORIES
        .iter()
        .zip(defaults.iter())
        .map(|((cat, _, sev), d)| {
            let r = rules.iter().find(|r| r.id == d.id).unwrap_or(d);
            let mut primary = r.then.first().and_then(primary_of).unwrap_or(Primary::Warn);
            let (mut enabled, mut shadow) = (r.enabled, r.mode == Mode::Shadow);
            if *cat == FLOOR {
                primary = Primary::Block;
                enabled = true;
                shadow = false;
            }
            if *cat == WARN_ONLY {
                primary = Primary::Warn;
            }
            CategoryPlan {
                category: cat.to_string(),
                severity: sev.to_string(),
                rule_id: r.id.clone(),
                rule_version: r.version,
                enabled,
                shadow,
                primary,
                actions: r.then.clone(),
            }
        })
        .collect()
}

/// Categories an enforced plan redacts and blocks (the reply moderator is built from these before a reply streams).
pub fn policy(plan: &[CategoryPlan]) -> (Vec<String>, Vec<String>) {
    let pick = |p: Primary| {
        plan.iter().filter(|c| c.enabled && !c.shadow && c.primary == p).map(|c| c.category.clone()).collect()
    };
    (pick(Primary::Redact), pick(Primary::Block))
}

/// Hit counts of one category (`new`: in text not seen before in the conversation; `all`: everything scanned;
/// `typed`, `typed_new`: the same, in text the user typed, as opposed to tool content).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Count {
    /// New hits.
    pub new: u64,
    /// All hits.
    pub all: u64,
    /// Hits in typed text.
    pub typed: u64,
    /// New hits in typed text.
    pub typed_new: u64,
}

/// Parses a `cc_safety::moderation::Tally::report_json` report: `{"<category>": {"new": n, "all": n, "typed": n,
/// "typed_new": n, ...}}`. A report without `typed` counts every hit as typed (so a block still blocks).
pub fn parse_report(json_text: &str) -> Result<BTreeMap<String, Count>, String> {
    let v: Value = serde_json::from_str(json_text).map_err(|e| format!("invalid moderation report: {e}"))?;
    let o = v.as_object().ok_or("a moderation report is an object")?;
    let mut out = BTreeMap::new();
    for (k, c) in o {
        let n = |f: &str| c.get(f).and_then(Value::as_u64);
        let (new, all) = (n("new").unwrap_or(0), n("all").unwrap_or(0));
        let typed = n("typed").unwrap_or(all);
        let typed_new = n("typed_new").unwrap_or(if n("typed").is_some() { 0 } else { new });
        out.insert(k.clone(), Count { new, all, typed, typed_new });
    }
    Ok(out)
}

/// What the host does about one request or reply.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Decision {
    /// The category that blocks (the request is refused; in a reply, the rest of the text block is withheld).
    pub block: Option<String>,
    /// The blocking rule.
    pub block_rule: Option<String>,
    /// The message the host sends or shows for a block.
    pub block_message: Option<String>,
    /// Categories to redact.
    pub redact: Vec<String>,
    /// Categories with new hits that only warn.
    pub warned: Vec<String>,
    /// Firings for the rule action runner (persisted; their notify actions run there).
    pub firings: Vec<Firing>,
    /// `rule_id -> text` for the firings (notifications, guard events).
    pub messages: BTreeMap<String, String>,
    /// The trace step's action: `blocked`, `applied` (redacted), `warned`, `passed` or `skipped`.
    pub trace_action: String,
    /// The trace step's decision text: counts and categories only.
    pub trace_note: String,
    /// Per category: severity, counts, action and rule (the trace step's detail).
    pub detail: Map<String, Value>,
    /// A request only: the note the host adds to the request when a blocking category's new matches were only in
    /// tool content and were redacted instead, so the model tells the user.
    pub notice: Option<String>,
}

/// Turns the counts of one request (`direction` "request") or reply ("reply") into a decision. `scope_key` is the
/// request id (the rules' scope is `request`).
pub fn decide(plan: &[CategoryPlan], counts: &BTreeMap<String, Count>, direction: &str, scope_key: &str) -> Decision {
    let mut d = Decision::default();
    let trigger = if direction == "reply" { Trigger::AfterResponse } else { Trigger::BeforeRequest };
    let mut notes: Vec<String> = Vec::new();
    let mut withheld: Vec<&str> = Vec::new(); // categories of new tool-content matches redacted instead of blocked
    for p in plan.iter().filter(|p| p.enabled) {
        let c = counts.get(&p.category).copied().unwrap_or_default();
        if c.all == 0 {
            continue;
        }
        let enforce = !p.shadow;
        // Warn, notify and records act on new text only (resent history was handled when it was new); block and
        // redact act on everything, because that text is being sent again.
        let acts = match p.primary {
            Primary::Warn => c.new > 0,
            Primary::Redact | Primary::Block => true,
        };
        if !acts {
            continue;
        }
        // A request blocks on what the user typed. Matches only in tool content (a file read, a tool's output) are
        // redacted instead: the model never sees them, and the session is not halted by text the user did not write.
        let tool_only = p.primary == Primary::Block && direction != "reply" && c.typed == 0;
        let label = CATEGORIES.iter().find(|x| x.0 == p.category).map_or("", |x| x.1);
        let verb = match (p.primary, enforce) {
            (_, false) => "recorded (shadow)",
            (Primary::Warn, true) => "warned",
            (Primary::Redact, true) => "redacted",
            (Primary::Block, true) if tool_only => "redacted (tool content)",
            (Primary::Block, true) => "blocked",
        };
        if enforce {
            match p.primary {
                Primary::Block if tool_only => {
                    d.redact.push(p.category.clone());
                    if c.new > 0 {
                        withheld.push(&p.category);
                    }
                }
                Primary::Block if d.block.is_none() => {
                    d.block = Some(p.category.clone());
                    d.block_rule = Some(p.rule_id.clone());
                    d.block_message = Some(if direction != "reply" && c.typed_new == 0 {
                        history_block_message()
                    } else {
                        block_message(label, direction)
                    });
                }
                Primary::Block => {}
                Primary::Redact => d.redact.push(p.category.clone()),
                Primary::Warn => d.warned.push(p.category.clone()),
            }
        }
        notes.push(format!("{}×{} {verb}", p.category, c.all));
        d.detail.insert(
            p.category.clone(),
            json!({"severity": p.severity, "new": c.new, "all": c.all, "action": verb,
                   "rule": format!("{}@v{}", p.rule_id, p.rule_version)}),
        );
        let text = format!(
            "AgentQila moderation: {label} ({}) in the {direction}: {} match(es), {verb}",
            p.severity, c.all
        );
        d.messages.insert(p.rule_id.clone(), text);
        let outcomes: Vec<String> = p
            .actions
            .iter()
            .map(|a| match (enforce, primary_of(a).is_some()) {
                (false, _) => "shadow".to_string(),
                (true, true) => "done".to_string(),
                // extras (notify, tag, audit) run once per new occurrence
                (true, false) if c.new > 0 => "done".to_string(),
                (true, false) => "skipped: seen before".to_string(),
            })
            .collect();
        let mut matched = Map::new();
        matched.insert(metric(&p.category), json!(c.all));
        matched.insert(format!("{}.new", metric(&p.category)), json!(c.new));
        d.firings.push(Firing {
            rule_id: p.rule_id.clone(),
            rule_version: p.rule_version,
            rule_digest: None,
            mode: if enforce { Mode::Enforce } else { Mode::Shadow },
            trigger,
            scope_key: scope_key.to_string(),
            matched,
            actions: p.actions.clone(),
            action_outcomes: outcomes,
            outcome: if enforce { "done".into() } else { "shadow".into() },
        });
    }
    if d.block.is_none() && !withheld.is_empty() {
        d.notice = Some(tool_content_notice(&withheld));
    }
    d.trace_action = if d.block.is_some() {
        "blocked"
    } else if !d.redact.is_empty() {
        "applied"
    } else if !d.warned.is_empty() {
        "warned"
    } else {
        "passed"
    }
    .to_string();
    d.trace_note = if notes.is_empty() { "no new matches".to_string() } else { notes.join("; ") };
    d
}

/// The note added to a request whose tool content had new matches of blocking categories (redacted instead). It
/// names category ids, never labels, so the note itself matches nothing.
pub fn tool_content_notice(categories: &[&str]) -> String {
    format!(
        "[AgentQila] Content moderation removed text matching {} from tool output in this request; it appears \
         as [moderated: <category>]. In one short sentence, tell the user that part of the tool output was withheld \
         by the content policy, then continue.",
        categories.join(", ")
    )
}

/// The text of a request block whose match is only in resent history: the user must remove the message.
pub fn history_block_message() -> String {
    "An earlier message in this conversation is blocked by the content policy. Press Esc twice (/rewind) to remove it, or /clear to start over."
        .to_string()
}

/// The narrow fail-closed path: when the moderation decision could not be made but the tally shows a floor
/// (`sexual_minors`) match, the request is blocked anyway. `(category, message)`, or None (no floor match, or the
/// report is unreadable).
pub fn floor_fallback(report_json: &str) -> Option<(String, String)> {
    let counts = parse_report(report_json).ok()?;
    let c = counts.get(FLOOR).copied()?;
    if c.all == 0 {
        return None;
    }
    let msg = if c.new == 0 {
        history_block_message()
    } else {
        let label = CATEGORIES.iter().find(|x| x.0 == FLOOR).map_or("", |x| x.1);
        block_message(label, "request")
    };
    Some((FLOOR.to_string(), msg))
}

/// The text a moderation block sends (request) or puts in place of the withheld reply text.
pub fn block_message(label: &str, direction: &str) -> String {
    if direction == "reply" {
        format!("[AgentQila: the rest of this reply was withheld by content moderation ({label})]")
    } else {
        format!(
            "AgentQila: this request was blocked by content moderation ({label}). It cannot be sent; change \
             the message. Rules: the dashboard's Safety page."
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Hits in typed text (as before tool content was told apart: typed = all).
    fn counts(list: &[(&str, u64, u64)]) -> BTreeMap<String, Count> {
        list.iter().map(|(c, n, a)| (c.to_string(), Count { new: *n, all: *a, typed: *a, typed_new: *n })).collect()
    }

    /// Hits in tool content only.
    fn tool_counts(list: &[(&str, u64, u64)]) -> BTreeMap<String, Count> {
        list.iter().map(|(c, n, a)| (c.to_string(), Count { new: *n, all: *a, typed: 0, typed_new: 0 })).collect()
    }

    #[test]
    fn defaults_warn_everything_block_the_floor_and_notify_on_self_harm() {
        let p = plan(&[]);
        assert_eq!(p.len(), 9);
        for c in &p {
            let want = if c.category == FLOOR { Primary::Block } else { Primary::Warn };
            assert_eq!(c.primary, want, "{}", c.category);
        }
        let sh = p.iter().find(|c| c.category == WARN_ONLY).unwrap();
        assert!(sh.actions.iter().any(|a| a.name() == "notify"));
        for r in default_rules() {
            assert!(check(&r).is_empty(), "{}: {:?}", r.id, check(&r));
        }
    }

    #[test]
    fn the_floor_cannot_be_lowered() {
        let mut r = default_rules().into_iter().find(|r| r.id.ends_with(FLOOR)).unwrap();
        r.then = vec![Action::Warn { message: None }];
        assert!(!check(&r).is_empty());
        r.enabled = false;
        let p = plan(&[r]);
        let f = p.iter().find(|c| c.category == FLOOR).unwrap();
        assert!(f.enabled && !f.shadow && f.primary == Primary::Block, "plan forces the floor even if a rule slips through");
    }

    #[test]
    fn self_harm_is_never_blocked() {
        let mut r = default_rules().into_iter().find(|r| r.id.ends_with(WARN_ONLY)).unwrap();
        r.then = vec![Action::Block { message: None }];
        assert!(check(&r).iter().any(|e| e.message.contains("never blocked")));
        assert_eq!(plan(&[r]).iter().find(|c| c.category == WARN_ONLY).unwrap().primary, Primary::Warn);
    }

    #[test]
    fn decide_blocks_redacts_and_warns_with_counts_only() {
        let mut rules = default_rules();
        rules.iter_mut().find(|r| r.id.ends_with(".hate")).unwrap().then = vec![Action::Redact {}];
        let p = plan(&rules);
        let d = decide(&p, &counts(&[("hate", 1, 2), ("violence", 1, 1), (FLOOR, 0, 1)]), "request", "req-1");
        assert_eq!(d.block.as_deref(), Some(FLOOR), "typed floor text blocks even on resent history");
        assert_eq!(d.redact, vec!["hate".to_string()]);
        assert_eq!(d.warned, vec!["violence".to_string()]);
        assert_eq!(d.trace_action, "blocked");
        assert_eq!(d.firings.len(), 3);
        assert!(d.trace_note.contains("hate×2 redacted"));
        assert!(d.notice.is_none());
        let f = d.firings.iter().find(|f| f.rule_id.ends_with(".violence")).unwrap();
        assert_eq!(f.matched["moderation.violence"], json!(1));
        assert_eq!(f.scope_key, "req-1");
    }

    #[test]
    fn a_blocked_match_only_in_tool_content_is_redacted_and_the_user_is_told() {
        let mut rules = default_rules();
        rules.iter_mut().find(|r| r.id.ends_with(".weapons")).unwrap().then = vec![Action::Block { message: None }];
        let d = decide(&plan(&rules), &tool_counts(&[(FLOOR, 2, 2), ("weapons", 1, 3)]), "request", "r");
        assert!(d.block.is_none() && d.block_message.is_none());
        assert_eq!(d.redact, vec![FLOOR.to_string(), "weapons".to_string()]);
        assert_eq!(d.trace_action, "applied");
        let n = d.notice.as_deref().unwrap();
        assert!(n.starts_with("[AgentQila]") && n.contains("sexual_minors, weapons"));
        assert!(n.contains("[moderated: <category>]") && n.contains("tell the user"));
        assert_eq!(d.detail[FLOOR]["action"], "redacted (tool content)");
    }

    #[test]
    fn resent_tool_content_is_redacted_without_a_new_notice() {
        let d = decide(&plan(&[]), &tool_counts(&[(FLOOR, 0, 1)]), "request", "r");
        assert!(d.block.is_none());
        assert_eq!(d.redact, vec![FLOOR.to_string()]);
        assert!(d.notice.is_none(), "it was reported when it was new");
    }

    #[test]
    fn typed_text_blocks_even_when_tool_content_matches_too() {
        let mut c = tool_counts(&[(FLOOR, 2, 3)]);
        c.get_mut(FLOOR).unwrap().typed = 1;
        let d = decide(&plan(&[]), &c, "request", "r");
        assert_eq!(d.block.as_deref(), Some(FLOOR));
        assert!(d.block_message.unwrap().contains("Esc twice"), "the typed match is only in resent history");
        assert!(d.redact.is_empty() && d.notice.is_none());
    }

    #[test]
    fn a_blocked_match_in_a_reply_still_blocks() {
        let d = decide(&plan(&[]), &tool_counts(&[(FLOOR, 1, 1)]), "reply", "r");
        assert_eq!(d.block.as_deref(), Some(FLOOR));
        assert!(d.redact.is_empty() && d.notice.is_none());
        assert_eq!(d.trace_action, "blocked");
    }

    #[test]
    fn a_report_without_typed_counts_treats_every_hit_as_typed() {
        let c = parse_report(r#"{"sexual_minors":{"new":1,"all":2}}"#).unwrap();
        assert_eq!(c[FLOOR], Count { new: 1, all: 2, typed: 2, typed_new: 1 });
        assert_eq!(decide(&plan(&[]), &c, "request", "r").block.as_deref(), Some(FLOOR));
    }

    #[test]
    fn warn_only_hits_in_resent_history_do_not_fire_again() {
        let d = decide(&plan(&[]), &counts(&[("violence", 0, 3)]), "request", "r");
        assert!(d.firings.is_empty());
        assert_eq!(d.trace_action, "passed");
    }

    #[test]
    fn shadow_records_without_acting() {
        let mut rules = default_rules();
        let r = rules.iter_mut().find(|r| r.id.ends_with(".weapons")).unwrap();
        r.then = vec![Action::Block { message: None }];
        r.mode = Mode::Shadow;
        let d = decide(&plan(&rules), &counts(&[("weapons", 1, 1)]), "reply", "r");
        assert!(d.block.is_none());
        assert_eq!(d.firings[0].outcome, "shadow");
        assert_eq!(d.firings[0].trigger, Trigger::AfterResponse);
    }

    #[test]
    fn self_harm_notifies_once_per_new_occurrence() {
        let p = plan(&[]);
        let d = decide(&p, &counts(&[(WARN_ONLY, 1, 1)]), "request", "r");
        assert_eq!(d.firings[0].action_outcomes, vec!["done".to_string(), "done".to_string()]);
    }

    #[test]
    fn policy_lists_enforced_redact_and_block_categories() {
        let mut rules = default_rules();
        rules.iter_mut().find(|r| r.id.ends_with(".drugs")).unwrap().then = vec![Action::Redact {}];
        let (redact, block) = policy(&plan(&rules));
        assert_eq!(redact, vec!["drugs".to_string()]);
        assert_eq!(block, vec![FLOOR.to_string()]);
    }
}
