//! The built-in rules: today's runaway-guard checks (`guard.py` `LIMITS`, `_LIMIT_TEXT`, `_BLOCK_HOW`, `ONE_SHOT`,
//! `_PRIORITY`, `EXPIRY_WARN_EVERY_S`) expressed as rules.
//!
//! Each guard scope becomes two rules mirroring `Limit(warn, block, enabled)`: `builtin.<scope>` (warn) and
//! `builtin.<scope>.block` (block, disabled by default), plus `builtin.stopped`. Their conditions are real
//! conditions (shown and validated like any rule), but the engine evaluates them on a built-in code path that
//! reproduces the guard exactly: the threshold is read from the rule's leaf on the scope's metric, spend includes
//! the current request's estimate, and messages, event keys, one-shot release and block priority are the guard's.
use crate::pyfmt::fixed;
use crate::repeat::Repeat;
use crate::rule::{Cond, Op, Rule};
use crate::validate::RuleError;
use serde_json::{json, Map, Value};

/// Every guard message starts with this.
pub const PREFIX: &str = "AgentQila guard: ";
/// Tool calls kept per run for loop detection.
pub const LOOP_WINDOW: usize = 10;
/// Where users change the guard.
pub const GUARD_PAGE: &str = "the dashboard's Safety page";
/// Issued tool calls tracked per run awaiting their result (`guard._MAX_PENDING`).
pub const MAX_PENDING: usize = 256;
/// Cache-expiry warnings are shown at most once per session in this window.
pub const EXPIRY_WARN_EVERY_S: f64 = 1800.0;
/// A cache hit after a longer idle gap can only come from the 1-hour cache.
pub const SHORT_GAP_S: f64 = 300.0;
/// ... when it read at least this share of the previous prefix.
pub const FULL_HIT: f64 = 0.9;
/// A predicted cache miss resolves as "the cache was still hit" (no loss) when the response read at least this
/// share of the previous request's cached prefix.
pub const RESOLVED_HIT_SHARE: f64 = 0.9;
/// Claude Code's client name: with no evidence either way, assume its 1-hour cache.
pub const CLAUDE_CODE: &str = "claude_code";

/// Kind of the block a root's spend cap gives (C3 R4 AG20: an A2A task's `spend_usd`, `RuleEngine::set_root_cap`).
pub const TASK_SPEND_KIND: &str = "task_spend_usd";
/// `guard.message`: `"AgentQila guard: <reason> — <how>"`.
pub fn message(reason: &str, how: &str) -> String {
    format!("{PREFIX}{reason} — {how}")
}

/// The seven limit kinds, in `LIMITS` order.
pub const KINDS: [&str; 7] = ["session_usd", "subagent_usd", "day_usd", "session_turns", "loop", "no_progress", "cache_loss_usd"];
/// Index of each kind in [`KINDS`].
pub mod kind {
    /// `session_usd`
    pub const SESSION_USD: usize = 0;
    /// `subagent_usd`
    pub const SUBAGENT_USD: usize = 1;
    /// `day_usd`
    pub const DAY_USD: usize = 2;
    /// `session_turns`
    pub const SESSION_TURNS: usize = 3;
    /// `loop`
    pub const LOOP: usize = 4;
    /// `no_progress`
    pub const NO_PROGRESS: usize = 5;
    /// `cache_loss_usd`
    pub const CACHE_LOSS_USD: usize = 6;
}
/// Blocks that fire once per occurrence: the next request with the same key passes.
pub const ONE_SHOT: [&str; 3] = ["loop", "no_progress", "cache_loss_usd"];
/// Which block is reported when several fire (user-rule blocks come after all of these). A quota refusal comes last
/// of the built-ins: a lasting block (a stop, a limit) is the more useful answer than "retry later".
pub const PRIORITY: [&str; 10] = [
    "stopped",
    TASK_SPEND_KIND,
    "session_usd",
    "subagent_usd",
    "day_usd",
    "session_turns",
    "loop",
    "no_progress",
    "cache_loss_usd",
    QUOTA_KIND,
];
/// Id of the stop rule.
pub const STOPPED_ID: &str = "builtin.stopped";

/// Block priority of a finding kind (user-rule kinds rank after every built-in).
pub fn priority(kind: &str) -> usize {
    PRIORITY.iter().position(|k| *k == kind).unwrap_or(PRIORITY.len())
}

/// (label, unit, default warn, rule scope, metric) per kind.
const TABLE: [(&str, &str, f64, &str, &str); 7] = [
    ("Session spend (incl. subagents)", "usd", 20.0, "session", "session.cost_usd"),
    ("Subagent run spend", "usd", 5.0, "subagent", "subagent.cost_usd"),
    ("Spend today (all runs)", "usd", 100.0, "day", "day.cost_usd"),
    ("Turns per session", "turns", 200.0, "session", "session.turns"),
    ("Identical tool call repeats (last 10 calls)", "repeats", 3.0, "subagent", "tool.loop_repeats"),
    ("Failed tool calls in a row", "errors", 5.0, "subagent", "tool.consecutive_errors"),
    ("Predicted cache loss (block: model switch only)", "usd", 1.0, "request", "request.cache_loss_usd"),
];

/// The guard's label for a kind (`LIMITS[kind][0]`).
pub fn label(k: usize) -> &'static str {
    TABLE[k].0
}
/// The unit of a kind (`LIMITS[kind][1]`).
pub fn unit(k: usize) -> &'static str {
    TABLE[k].1
}
/// The metric a kind's threshold applies to.
pub fn metric(k: usize) -> &'static str {
    TABLE[k].4
}
/// Id of a kind's warn rule.
pub fn warn_id(k: usize) -> String {
    format!("builtin.{}", KINDS[k])
}
/// Id of a kind's block rule.
pub fn block_id(k: usize) -> String {
    format!("builtin.{}.block", KINDS[k])
}

/// Every built-in rule id.
pub fn ids() -> Vec<String> {
    let mut v: Vec<String> = (0..KINDS.len()).flat_map(|k| [warn_id(k), block_id(k)]).collect();
    v.push(STOPPED_ID.to_string());
    v.push(QUOTA_ID.to_string());
    v
}

/// What a built-in id refers to: `Some((kind, is_block))`, `None` for `builtin.stopped` or unknown ids.
pub fn parse_id(id: &str) -> Option<(usize, bool)> {
    let rest = id.strip_prefix("builtin.")?;
    let (name, block) = match rest.strip_suffix(".block") {
        Some(n) => (n, true),
        None => (rest, false),
    };
    KINDS.iter().position(|k| *k == name).map(|k| (k, block))
}

/// `DEFAULT_SETTINGS` as `{scope: [warn, block, enabled]}`.
pub fn default_limits() -> Value {
    let mut m = Map::new();
    for (k, name) in KINDS.iter().enumerate() {
        m.insert(name.to_string(), json!([TABLE[k].2, null, true]));
    }
    Value::Object(m)
}

/// One `Limit(warn, block, enabled)`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Limit {
    /// Warning threshold.
    pub warn: Option<f64>,
    /// Block threshold.
    pub block: Option<f64>,
    /// Both levels are off when false.
    pub enabled: bool,
    /// The warn rule's `repeat` (object form only; `None`: the kind's default, see [`crate::repeat::default_for`]).
    pub repeat: Option<Repeat>,
}

/// Version of the shipped spend and turn warn rules (2: `repeat` crossing / double by default; 1 warned on every
/// request).
pub const SPEND_WARN_VERSION: u32 = 2;

fn parse_limit(v: &Value) -> Result<Limit, String> {
    let rep = |x: Option<&Value>| -> Result<Option<Repeat>, String> {
        match x {
            None | Some(Value::Null) => Ok(None),
            Some(r) => serde_json::from_value::<Repeat>(r.clone()).map(Some).map_err(|e| format!("repeat: {e}")),
        }
    };
    let num = |x: Option<&Value>| -> Result<Option<f64>, String> {
        match x {
            None | Some(Value::Null) => Ok(None),
            Some(Value::Number(n)) => Ok(n.as_f64()),
            Some(other) => Err(format!("threshold must be a number or null, got {other}")),
        }
    };
    let flag = |x: Option<&Value>| match x {
        None | Some(Value::Null) => Ok(true),
        Some(Value::Bool(b)) => Ok(*b),
        Some(other) => Err(format!("enabled must be true or false, got {other}")),
    };
    match v {
        Value::Array(a) if (2..=4).contains(&a.len()) => {
            Ok(Limit { warn: num(a.first())?, block: num(a.get(1))?, enabled: flag(a.get(2))?, repeat: rep(a.get(3))? })
        }
        Value::Object(o) => {
            let repeat = rep(o.get("repeat"))?;
            Ok(Limit { warn: num(o.get("warn"))?, block: num(o.get("block"))?, enabled: flag(o.get("enabled"))?, repeat })
        }
        other => Err(format!("a limit is [warn, block, enabled(, repeat)] or {{warn, block, enabled, repeat}}, got {other}")),
    }
}

/// The rule scope of a kind's rules.
pub fn scope(k: usize) -> &'static str {
    TABLE[k].3
}

fn parse_settings(settings_json: &str) -> Result<Vec<Limit>, String> {
    let v: Value = if settings_json.trim().is_empty() {
        Value::Object(Map::new())
    } else {
        serde_json::from_str(settings_json).map_err(|e| format!("invalid JSON: {e}"))?
    };
    let obj = match &v {
        Value::Object(o) => o.clone(),
        Value::Null => Map::new(),
        _ => return Err("settings must be an object of scope -> limit".into()),
    };
    let mut limits: Vec<Limit> = TABLE.iter().map(|t| Limit { warn: Some(t.2), block: None, enabled: true, repeat: None }).collect();
    for (scope, lv) in &obj {
        let k = KINDS.iter().position(|x| x == scope).ok_or_else(|| format!("unknown guard scope '{scope}'"))?;
        limits[k] = parse_limit(lv).map_err(|e| format!("{scope}: {e}"))?;
    }
    Ok(limits)
}

fn level_json(x: Option<f64>) -> Value {
    x.map_or(Value::Null, |f| json!(f))
}

fn cache_switch_leaf() -> Value {
    json!({"metric": "request.cache_loss_cause", "op": "starts_with", "value": "model changed"})
}

/// Converts guard settings (`{scope: [warn, block, enabled]}` or `{scope: {"warn", "block", "enabled"}}`, merged
/// over the defaults like `RunawayGuard`) into the built-in rules as a JSON array.
///
/// Lossless (see [`limits_from_rules`]): both rules of a scope carry the Limit's `enabled`, and a level that is
/// `None` keeps its rule with a `null` threshold — "no level set", the rule never fires.
pub fn rules_from_limits(settings_json: &str) -> Result<String, String> {
    let limits = parse_settings(settings_json)?;
    let mut rules = Vec::new();
    for (k, lim) in limits.iter().enumerate() {
        let (lab, _, _, scope, m) = TABLE[k];
        let mut warn = json!({
            "id": warn_id(k), "name": lab, "enabled": lim.enabled, "on": "before_request",
            "scope": scope, "when": {"metric": m, "op": ">=", "value": level_json(lim.warn)}, "then": [{"action": "warn"}],
        });
        let spend = crate::repeat::CROSSING_KINDS.contains(&k);
        let rep = lim.repeat.or(spend.then_some(Repeat::Crossing(crate::repeat::Step::Double)));
        if let Some(r) = rep {
            warn["repeat"] = r.to_json();
        }
        if spend {
            warn["version"] = json!(SPEND_WARN_VERSION);
        }
        rules.push(warn);
        let mut when = json!({"metric": m, "op": ">=", "value": level_json(lim.block)});
        if k == kind::CACHE_LOSS_USD {
            when = json!({"all": [when, cache_switch_leaf()]});
        }
        rules.push(json!({
            "id": block_id(k), "name": format!("{lab} — block"), "enabled": lim.enabled,
            "on": "before_request", "scope": scope, "when": when, "then": [{"action": "block"}],
        }));
    }
    rules.push(json!({
        "id": STOPPED_ID, "name": "Stopped from the dashboard", "on": "before_request", "scope": "session",
        "when": {"metric": "request.stopped", "op": "==", "value": true}, "then": [{"action": "block"}],
    }));
    Ok(Value::Array(rules).to_string())
}

/// The inverse of [`rules_from_limits`]: `{scope: [warn, block, enabled]}` from a rule list (a JSON array or
/// `{"rules": [...]}`; non-built-in rules are ignored, missing built-ins count as their defaults). A warn rule whose
/// `repeat` is not its kind's default adds it as a fourth item: `[warn, block, enabled, repeat]`.
///
/// `limits -> rules -> limits` is the identity, and so is `rules -> limits -> rules` for canonical built-ins (up to
/// their stored `version`). When a scope's two rules disagree on `enabled` (edited one by one
/// in the rule builder), the scope reads as enabled and the disabled rule's level as `None`.
pub fn limits_from_rules(rules_json: &str) -> Result<String, String> {
    let set = crate::validate::load(rules_json).map_err(|errs| {
        errs.iter().map(|e| format!("{} {}: {}", e.rule_id, e.field, e.message)).collect::<Vec<_>>().join("; ")
    })?;
    let defaults = crate::validate::load(&rules_from_limits("{}")?).map_err(|_| "built-in defaults are invalid".to_string())?;
    let find = |id: &str| -> Option<Rule> { set.rules.iter().chain(defaults.rules.iter()).find(|r| r.id == id).cloned() };
    let mut out = Map::new();
    for (k, name) in KINDS.iter().enumerate() {
        let (w, b) = (find(&warn_id(k)).ok_or("missing default")?, find(&block_id(k)).ok_or("missing default")?);
        let wl = level(&w, k).ok_or_else(|| format!("{}: not a canonical built-in rule", w.id))?;
        let bl = level(&b, k).ok_or_else(|| format!("{}: not a canonical built-in rule", b.id))?;
        let lim = if w.enabled == b.enabled {
            Limit { warn: wl, block: bl, enabled: w.enabled, repeat: None }
        } else {
            Limit { warn: wl.filter(|_| w.enabled), block: bl.filter(|_| b.enabled), enabled: true, repeat: None }
        };
        // the warn rule's repeat when it is not the kind's default (so rules -> limits -> rules keeps it)
        let mut row = vec![level_json(lim.warn), level_json(lim.block), json!(lim.enabled)];
        if let Some(r) = w.repeat.filter(|r| *r != crate::repeat::default_for(&w)) {
            row.push(r.to_json());
        }
        out.insert(name.to_string(), Value::Array(row));
    }
    Ok(Value::Object(out).to_string())
}

fn threshold_leaf(c: &Cond, m: &str) -> Option<Option<f64>> {
    match c {
        Cond::Leaf { metric, op: Op::Ge, value, .. } if metric == m => match value {
            Value::Null => Some(None),
            v => v.as_f64().map(Some),
        },
        _ => None,
    }
}

/// The level of a built-in limit rule in its canonical shape: `Some(None)` = no level set, `None` = not canonical.
pub fn level(rule: &Rule, k: usize) -> Option<Option<f64>> {
    let (kk, is_block) = parse_id(&rule.id)?;
    if kk != k {
        return None;
    }
    if is_block && k == kind::CACHE_LOSS_USD {
        let Cond::All { all } = &rule.when else { return None };
        return match all.as_slice() {
            [leaf, Cond::Leaf { metric, op: Op::StartsWith, value, .. }]
                if metric == "request.cache_loss_cause" && value.as_str() == Some("model changed") =>
            {
                threshold_leaf(leaf, TABLE[k].4)
            }
            _ => None,
        };
    }
    threshold_leaf(&rule.when, TABLE[k].4)
}

/// The threshold a built-in limit rule fires at (`None`: no level set, or not canonical).
pub fn threshold(rule: &Rule, k: usize) -> Option<f64> {
    level(rule, k).flatten()
}

/// Extra actions a built-in rule may carry after its warn/block; they run (as host actions) when the built-in
/// records a new event.
pub const BUILTIN_EXTRAS: [&str; 4] = ["notify", "tag", "audit", "advisor_note"];

/// Checks a rule with a `builtin.*` id against its canonical shape: a known id; `on: before_request`; the kind's
/// scope; no cooldown or once (built-ins report each occurrence once); the fixed condition (`<metric> >= <number or
/// null>`, plus the model-switch leaf for `builtin.cache_loss_usd.block`, `request.stopped == true` for
/// `builtin.stopped`); `then` starting with a message-less `warn` (warn rules) or `block` (block rules, stopped)
/// followed only by [`BUILTIN_EXTRAS`]. Name, enabled, mode, filters, priority and version may change.
pub fn check(rule: &Rule) -> Vec<RuleError> {
    let mut errs = Vec::new();
    if crate::moderation::is_moderation_id(&rule.id) {
        return crate::moderation::check(rule);
    }
    if rule.id == QUOTA_ID {
        return quota_check(rule);
    }
    let mut add = |field: &str, msg: String| {
        errs.push(RuleError { rule_id: rule.id.clone(), field: field.to_string(), message: msg });
    };
    let parsed = parse_id(&rule.id);
    if rule.id != STOPPED_ID && parsed.is_none() {
        add("id", format!("unknown built-in rule id '{}'; built-in ids are {}", rule.id, ids().join(", ")));
        return errs;
    }
    if rule.on != crate::rule::Trigger::BeforeRequest {
        add("on", "a built-in rule runs on before_request".to_string());
    }
    let want_scope = parsed.map_or("session", |(k, _)| scope(k));
    if rule.scope.as_str() != want_scope {
        add("scope", format!("a built-in rule's scope is fixed: '{want_scope}'"));
    }
    if rule.cooldown_s != 0 {
        add("cooldown_s", "built-in rules report each occurrence once; cooldown_s must be 0".to_string());
    }
    if rule.once {
        add("once", "built-in rules report each occurrence once; once must be false".to_string());
    }
    let blocks = parsed.is_none_or(|(_, b)| b);
    if blocks && rule.repeat.is_some_and(|r| r != Repeat::EveryRequest) {
        add("repeat", "a block is never held back: a built-in block rule's repeat is every_request (or absent)".to_string());
    }
    match parsed {
        None => {
            let ok = matches!(&rule.when, Cond::Leaf { metric, op: Op::Eq, value: Value::Bool(true), .. } if metric == "request.stopped");
            if !ok {
                add("when", "the condition of builtin.stopped is fixed: request.stopped == true".to_string());
            }
        }
        Some((k, is_block)) => {
            if level(rule, k).is_none() {
                let extra = if is_block && k == kind::CACHE_LOSS_USD {
                    ", together (all) with request.cache_loss_cause starts_with \"model changed\""
                } else {
                    ""
                };
                add("when", format!("the condition of a built-in rule is fixed: {} >= <number or null>{extra}", TABLE[k].4));
            }
        }
    }
    let first_block = parsed.is_none_or(|(_, b)| b);
    let first_ok = match rule.then.first() {
        Some(crate::rule::Action::Warn { message: None }) => !first_block,
        Some(crate::rule::Action::Block { message: None }) => first_block,
        _ => false,
    };
    if !first_ok && !rule.then.is_empty() {
        let want = if first_block { "block" } else { "warn" };
        add("then[0]", format!("a built-in rule's first action is '{want}' with no message (the guard writes the message)"));
    }
    for (i, a) in rule.then.iter().enumerate().skip(1) {
        if !BUILTIN_EXTRAS.contains(&a.name()) {
            add(
                &format!("then[{i}].action"),
                format!("'{}' is not allowed on a built-in rule; allowed extras: {}", a.name(), BUILTIN_EXTRAS.join(", ")),
            );
        }
    }
    errs
}

/// `_LIMIT_TEXT` / `_BLOCK_HOW`: (reason, how) of a spend or turn limit finding.
pub fn limit_text(k: usize, x: f64, t: f64, lv: &str) -> (String, String) {
    let page = GUARD_PAGE;
    match k {
        kind::SESSION_USD => (
            format!("session spend ${} (incl. subagents and this request, est.) reached the {lv} limit ${}", fixed(x, 2), fixed(t, 2)),
            format!("raise or turn off the session limit on {page}, or start a new session"),
        ),
        kind::SUBAGENT_USD => (
            format!("this subagent's spend ${} (incl. this request, est.) reached the {lv} limit ${}", fixed(x, 2), fixed(t, 2)),
            format!("raise or turn off the subagent limit on {page}, or stop the subagent from its run page"),
        ),
        kind::DAY_USD => (
            format!("spend today ${} (all runs, incl. this request, est.) reached the {lv} limit ${}", fixed(x, 2), fixed(t, 2)),
            format!("raise or turn off the daily limit on {page}"),
        ),
        _ => (
            format!("this session has {} turns, the {lv} limit is {}", fixed(x, 0), fixed(t, 0)),
            if lv == "block" {
                format!("raise the turn limit on {page}, or start a new session")
            } else {
                format!("start a new session (or /compact), or raise the turn limit on {page}")
            },
        ),
    }
}

/// The loop finding's message.
pub fn loop_message(name: &str, n: usize) -> String {
    message(
        &format!("{name} was called {n} times with identical input in the last {LOOP_WINDOW} tool calls (possible loop)"),
        &format!("check what the agent keeps retrying; change the loop check on {GUARD_PAGE}"),
    )
}

/// The no-progress finding's message.
pub fn no_progress_message(errors: i64) -> String {
    message(
        &format!("{errors} tool calls in a row failed in this run"),
        &format!("check the failing tool or stop the run; change the no-progress check on {GUARD_PAGE}"),
    )
}

/// The stop finding's message.
pub fn stopped_message() -> String {
    message("this run was stopped from the dashboard", "resume it on its run page (Guard strip → Resume) to continue")
}

// ── Workspace quotas (C3 R3 SO9) ─────────────────────────────────────────────────────────────────────────────────

/// Id of the workspace quota rule.
pub const QUOTA_ID: &str = "builtin.workspace_quota";
/// Finding kind (and guard event kind) of a quota refusal; the proxy answers it with HTTP 429 `workspace_quota`.
pub const QUOTA_KIND: &str = "workspace_quota";
/// The fact the requests-per-minute quota reads: the workspace's requests in the current minute, before this one.
pub const QUOTA_RPM_METRIC: &str = "workspace_requests_per_min";
/// The fact the streams quota reads: the workspace's streaming requests open now, before this one.
pub const QUOTA_STREAMS_METRIC: &str = "workspace_active_streams";
/// Where operators set a workspace's quotas.
pub const QUOTA_PAGE: &str = "Account › Workspaces › the workspace › Quotas";

fn quota_when() -> Cond {
    Cond::Any {
        any: vec![
            Cond::leaf(QUOTA_RPM_METRIC, Op::Ge, Value::Null),
            Cond::leaf(QUOTA_STREAMS_METRIC, Op::Ge, Value::Null),
        ],
    }
}

fn is_quota_when(c: &Cond) -> bool {
    let Cond::Any { any } = c else { return false };
    let leaf = |c: &Cond, m: &str| matches!(c, Cond::Leaf { metric, op: Op::Ge, value: Value::Null, .. } if metric == m);
    any.len() == 2 && leaf(&any[0], QUOTA_RPM_METRIC) && leaf(&any[1], QUOTA_STREAMS_METRIC)
}

/// The default quota rule: on and enforced. Its condition is fixed: each fact against the workspace's quota
/// (`>= null` here: the levels are not in the rule but in `cc_workspace_quotas`, one pair per workspace).
pub fn quota_rule() -> Rule {
    Rule {
        id: QUOTA_ID.to_string(),
        name: "Workspace quotas (requests per minute, concurrent streams)".to_string(),
        enabled: true,
        mode: crate::rule::Mode::Enforce,
        on: crate::rule::Trigger::BeforeRequest,
        scope: crate::rule::Scope::Request,
        filters: crate::rule::Filters::default(),
        when: quota_when(),
        then: vec![crate::rule::Action::Block { message: None }],
        cooldown_s: 0,
        once: false,
        priority: 100,
        builtin: true,
        version: 1,
        repeat: None,
    }
}

/// Checks a `builtin.workspace_quota` rule against its canonical shape: `on: before_request`, scope `request`, no
/// cooldown, once, repeat or filters (a quota holds for every client, model and subagent), the fixed condition, and
/// `then` starting with a message-less `block` followed only by [`BUILTIN_EXTRAS`]. Name, enabled, mode (shadow
/// records what would be refused), priority and version may change.
pub fn quota_check(rule: &Rule) -> Vec<RuleError> {
    let mut errs = Vec::new();
    let mut add = |field: &str, msg: &str| {
        errs.push(RuleError { rule_id: rule.id.clone(), field: field.to_string(), message: msg.to_string() });
    };
    if rule.on != crate::rule::Trigger::BeforeRequest {
        add("on", "the quota rule runs on before_request");
    }
    if rule.scope != crate::rule::Scope::Request {
        add("scope", "the quota rule's scope is fixed: 'request'");
    }
    if rule.cooldown_s != 0 || rule.once {
        add("cooldown_s", "the quota rule refuses every request over a quota; cooldown_s must be 0 and once false");
    }
    if rule.repeat.is_some_and(|r| r != Repeat::EveryRequest) {
        add("repeat", "a block is never held back: the quota rule's repeat is every_request (or absent)");
    }
    if rule.filters != crate::rule::Filters::default() {
        add("filters", "a quota holds for every client, model and subagent: filters are not allowed");
    }
    if !is_quota_when(&rule.when) {
        add(
            "when",
            "the condition of the quota rule is fixed: workspace_requests_per_min >= null or workspace_active_streams >= null (the levels are the workspace's quotas)",
        );
    }
    if !matches!(rule.then.first(), Some(crate::rule::Action::Block { message: None })) {
        add("then[0]", "the quota rule's first action is 'block' with no message (the guard writes the message)");
    }
    for (i, a) in rule.then.iter().enumerate().skip(1) {
        if !BUILTIN_EXTRAS.contains(&a.name()) {
            add(
                &format!("then[{i}].action"),
                &format!("'{}' is not allowed on the quota rule; allowed extras: {}", a.name(), BUILTIN_EXTRAS.join(", ")),
            );
        }
    }
    errs
}

/// One request's quota input, from the host: the workspace, the facts (the shared counters' counts before this
/// request), the limits to compare them with (the workspace's quotas, or this replica's local share of them while
/// the counters are degraded: the counter view's limit) and whether the request streams.
#[derive(Debug, Clone, PartialEq, Eq, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct QuotaInput {
    /// Workspace id.
    pub workspace: String,
    /// `{workspace_requests_per_min, workspace_active_streams}`.
    pub facts: cc_scale::quota::Facts,
    /// `{rpm, streams}` (null: no quota).
    #[serde(default)]
    pub limits: cc_scale::quota::Limits,
    /// The request asks for a streamed reply (only those hold a stream slot).
    #[serde(default)]
    pub streaming: bool,
}

/// The longest workspace id a quota input names.
const MAX_QUOTA_WORKSPACE: usize = 128;

/// Parses a quota input (JSON text). The error is a fixed code (`bad_quota`), never the input.
pub fn parse_quota(raw: &str) -> Result<QuotaInput, &'static str> {
    let q: QuotaInput = serde_json::from_str(raw).map_err(|_| "bad_quota")?;
    if q.workspace.is_empty() || q.workspace.len() > MAX_QUOTA_WORKSPACE || q.workspace.chars().any(char::is_control) {
        return Err("bad_quota");
    }
    Ok(q)
}

/// The quota finding's message.
pub fn quota_message(workspace: &str, quota: cc_scale::quota::Quota, count: u64, limit: u64, retry_after: u32) -> String {
    let reason = match quota {
        cc_scale::quota::Quota::Rpm => {
            format!("workspace {workspace} made {count} requests this minute, its quota is {limit} per minute")
        }
        cc_scale::quota::Quota::Streams => {
            format!("workspace {workspace} has {count} streaming requests open, its quota is {limit} at a time")
        }
    };
    message(&reason, &format!("retry after {retry_after} s, or raise the quota on {QUOTA_PAGE}"))
}
