//! Action Center, phase 1 (decision record `2026-11-29-action-center`): the action record, the one ranker, the roll-up of
//! children into parents, and the state machine decisions.
//!
//! Python gathers facts from the existing producers (advisor, run signals, stuck alerts, ...), shapes each into an
//! [`Action`] and calls [`op`]; this module is the only place that ranks, rolls up, escalates, snoozes or decides a
//! verification. The dashboard renders what it is given.
//!
//! Ranking: `priority = severity x impact x confidence x (1 + urgency boost)`; safety and blocking kinds sit in a higher
//! tier than quality kinds, which sit above savings (a leak outranks a $5 saving whatever the dollars). Every weight is in
//! [`weights`].
//!
//! Federation: an action has `owner_scope` (the lowest level whose owner may apply the fix), `escalates_to` (the next one
//! up) and `detected_at` (where the evidence lives). A viewer at a level sees the actions owned at that level (plus those
//! escalated to it) as a list and the levels below as a roll-up only; levels above are hidden. A local install collapses
//! to one level: everything is the viewer's.
//!
//! No evidence, no action: an action without at least one evidence fact that links somewhere is dropped (and counted).

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

/// Every tunable of the Action Center in one place (tune on real data).
pub mod weights {
    /// Severity weights, lowest to highest.
    pub const SEVERITY: [(&str, f64); 5] = [("info", 1.0), ("low", 2.0), ("medium", 4.0), ("high", 8.0), ("critical", 16.0)];
    /// Risk-level weights added to the impact weight.
    pub const RISK: [(&str, f64); 4] = [("none", 0.0), ("low", 0.5), ("medium", 1.5), ("high", 3.0)];
    /// Weight of `ln(1 + usd_per_week)` in the impact weight.
    pub const USD_LOG_WEIGHT: f64 = 1.0;
    /// Weight of a quality loss (a negative `quality` delta) in the impact weight.
    pub const QUALITY_WEIGHT: f64 = 5.0;
    /// Urgency (0..1) boosts the priority by up to this fraction.
    pub const URGENCY_BOOST: f64 = 1.0;
    /// Confidence used when an action gives none.
    pub const DEFAULT_CONFIDENCE: f64 = 0.7;
    /// Each earlier dismissal of the same kind multiplies the confidence by this (dismissal reasons feed confidence).
    pub const DISMISS_CONFIDENCE_FACTOR: f64 = 0.8;
    /// Confidence never falls below this through dismissals.
    pub const CONFIDENCE_FLOOR: f64 = 0.3;
    /// Tier 2: safety and blocking kinds.
    pub const TIER_SAFETY: &[&str] =
        &["safety", "incident", "stuck", "shadow_tool", "shadow_mcp_server", "shadow_agent", "guard_limit", "enforcement"];
    /// Tier 1: quality and reliability kinds. Any other kind is tier 0 (savings).
    pub const TIER_QUALITY: &[&str] = &["quality", "tool_failure", "coverage"];
    /// An open action older than this escalates one level (the record's default, 14 days).
    pub const ESCALATE_AFTER_DAYS: i64 = 14;
    /// Default and longest snooze.
    pub const SNOOZE_DAYS: i64 = 7;
    /// The longest snooze a caller may ask for.
    pub const SNOOZE_MAX_DAYS: i64 = 30;
    /// A done action is measured this many days after it was done ("Checking 7 days").
    pub const VERIFY_AFTER_DAYS: i64 = 7;
    /// A metric must move at least this fraction in the expected direction to count as verified.
    pub const VERIFY_MIN_CHANGE: f64 = 0.10;
    /// Longest dismissal reason kept.
    pub const REASON_MAX: usize = 200;
    /// Actions in the push set per level (only the top N ever notify).
    pub const PUSH_TOP: usize = 3;
}

/// Hierarchy levels, lowest to highest (the view levels of `view_level.LEVELS`, reversed).
pub const LEVELS: [&str; 4] = ["user", "workspace", "department", "org"];
const MS_DAY: i64 = 86_400_000;

pub(crate) fn level_rank(l: &str) -> Option<usize> {
    LEVELS.iter().position(|x| *x == l)
}

fn lookup(table: &[(&str, f64)], k: &str, default: f64) -> f64 {
    table.iter().find(|(n, _)| *n == k).map(|(_, v)| *v).unwrap_or(default)
}

/// One evidence fact: what was observed and where to see it.
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Fact {
    /// Human line ("12 of 30 Bash calls failed").
    pub label: String,
    /// Dashboard path (with its filter) of the detail page that shows exactly this.
    pub link: String,
    /// The number behind the label, when there is one.
    pub value: Option<f64>,
}

/// What the action is worth.
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Impact {
    /// Dollars per week the fix is estimated to save or protect.
    pub usd_per_week: f64,
    /// `none|low|medium|high`.
    pub risk: String,
    /// Quality delta (negative: the action protects quality that is being lost).
    pub quality: f64,
    /// 0..1; absent means the default.
    pub confidence: Option<f64>,
    /// What `usd_per_week` is over: `week` (a weekly figure), `run` (this run's estimate) or `unknown`; shown, never ranked.
    pub basis: String,
    /// Time lost in seconds when the producer prices time, not dollars; shown, never ranked.
    pub time_lost_s: Option<f64>,
}

/// How the fix is applied (phase 1 only links to the place that applies it).
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Fix {
    /// `link|config|decision`.
    #[serde(rename = "type")]
    pub kind: String,
    /// Where to go / what to change.
    pub target: String,
    /// Who may do it (a level or role name).
    pub who: String,
    /// The label of the primary button.
    pub label: String,
    /// The producer's fix text, shown as given.
    pub text: String,
}

/// What is measured after the fix.
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Verify {
    /// Metric name ("cost per run").
    pub metric: String,
    /// Where it is measured (`run:<id>`, a workspace, ...).
    pub scope: String,
    /// `down` or `up`.
    pub expected: String,
    /// How the metric is read again: `evidence_count` (the first evidence fact's value, 0 once the finding is gone) is the
    /// only one the 7-day pass ([`verification_pass`]) measures itself; empty means a person or another producer decides.
    pub measure: String,
    /// What the metric is counted in: `percent` (the first evidence value is a percentage) or empty. Producers that know
    /// their figure is a rate say so; the target's words depend on it.
    pub unit: String,
    /// The goal of the metric ("from 57% to under 5%"), worked out by [`crate::action_meta::verify_target`] (filled).
    #[serde(skip_deserializing)]
    pub target: Option<crate::action_meta::VerifyTarget>,
}

/// One leaf that shares the cause.
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Instance {
    /// Human label (run title, turn).
    pub label: String,
    /// Dashboard path.
    pub link: String,
    /// Its own share of the dollars.
    pub usd_per_week: f64,
}

/// Stored state of one action (a row of `cc_action_state`); times are Unix milliseconds.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct StateRow {
    /// `open|accepted|snoozed|dismissed|done|verified`.
    pub status: String,
    /// Who took it.
    pub owner: String,
    /// Dismissal reason.
    pub reason: String,
    /// Snooze end.
    pub snooze_until_ms: Option<i64>,
    /// Level it was escalated to by hand ("" none).
    pub escalated_to: String,
    /// When it was accepted.
    pub accepted_at_ms: Option<i64>,
    /// When it was marked done.
    pub done_at_ms: Option<i64>,
    /// When verification closed it.
    pub verified_at_ms: Option<i64>,
    /// The measured saving, once verified.
    pub realised_usd: Option<f64>,
    /// The metric value recorded when it was marked done (the "before" of the 7-day check).
    pub baseline: Option<f64>,
    /// Row version (optimistic concurrency); 0 = no row yet.
    pub version: i64,
}

impl Default for StateRow {
    fn default() -> Self {
        StateRow {
            status: "open".into(),
            owner: String::new(),
            reason: String::new(),
            snooze_until_ms: None,
            escalated_to: String::new(),
            accepted_at_ms: None,
            done_at_ms: None,
            verified_at_ms: None,
            realised_usd: None,
            baseline: None,
            version: 0,
        }
    }
}

/// One action. `state`, `phase`, `effective_owner`, `escalated`, `priority`, `tier`, `confidence` are filled by [`rank`].
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Action {
    /// Stable key (`kind:discriminator`): the state is stored under it.
    pub id: String,
    /// What sort of thing (`safety`, `cost`, `tool_failure`, ...).
    pub kind: String,
    /// One line.
    pub title: String,
    /// Evidence facts.
    pub why: Vec<Fact>,
    /// Worth.
    pub impact: Impact,
    /// `info|low|medium|high|critical`.
    pub severity: String,
    /// 0..1.
    pub urgency: f64,
    /// The fix.
    pub fix: Fix,
    /// What is checked afterwards.
    pub verify: Verify,
    /// The leaves sharing the cause.
    pub instances: Vec<Instance>,
    /// Where the evidence lives (`run:<id>`, `workspace:<id>`, ...).
    pub detected_at: String,
    /// Lowest level whose owner may apply the fix.
    pub owner_scope: String,
    /// The next level up ("" none).
    pub escalates_to: String,
    /// When the cause was first seen (Unix ms), for the escalation window.
    pub first_seen_ms: Option<i64>,
    /// Real asset names the cause was detected in (a tool, an MCP server, an agent), as the producer knows them.
    pub assets: Vec<String>,
    /// `assets`, cleaned and capped (filled).
    #[serde(skip_deserializing)]
    pub detected_assets: Vec<String>,
    /// Position by impact among the viewer's open actions, 1 is first; None once it is not open (filled).
    #[serde(skip_deserializing)]
    pub rank: Option<usize>,
    /// The saved preview's expected effect (filled; None until a preview with a number was saved).
    #[serde(skip_deserializing)]
    pub preview_range: Option<crate::action_meta::PreviewRange>,
    /// Measured against that range (filled with `preview_range`).
    #[serde(skip_deserializing)]
    pub range_verdict: Option<crate::action_meta::RangeVerdict>,
    /// The pilot (filled).
    #[serde(skip_deserializing)]
    pub pilot: crate::action_meta::PilotView,
    /// Effective state (filled).
    #[serde(skip_deserializing)]
    pub state: Option<StateRow>,
    /// Display phase: `open|accepted|snoozed|dismissed|done|checking|verify_due|verified` (filled).
    #[serde(skip_deserializing)]
    pub phase: String,
    /// The level that owns it now, after escalation (filled).
    #[serde(skip_deserializing)]
    pub effective_owner: String,
    /// Escalated past its owner scope, by hand or by the window (filled).
    #[serde(skip_deserializing)]
    pub escalated: bool,
    /// Confidence after dismissals (filled).
    #[serde(skip_deserializing)]
    pub confidence: f64,
    /// 0 savings, 1 quality, 2 safety/blocking (filled).
    #[serde(skip_deserializing)]
    pub tier: u8,
    /// The ranking score inside its tier (filled).
    #[serde(skip_deserializing)]
    pub priority: f64,
    /// Escalated to the viewer from a level below (filled).
    #[serde(skip_deserializing)]
    pub escalated_in: bool,
}

/// Tier of a kind: 2 safety/blocking, 1 quality, 0 savings.
pub fn tier(kind: &str) -> u8 {
    if weights::TIER_SAFETY.contains(&kind) {
        2
    } else if weights::TIER_QUALITY.contains(&kind) {
        1
    } else {
        0
    }
}

fn sev_weight(s: &str) -> f64 {
    lookup(&weights::SEVERITY, s, 1.0)
}

/// Order of severities for "worst".
fn sev_rank(s: &str) -> i32 {
    weights::SEVERITY.iter().position(|(n, _)| *n == s).map(|i| i as i32).unwrap_or(-1)
}

/// The ranking score of an action with the given confidence: `severity x impact x confidence x (1 + urgency boost)`.
pub fn priority(a: &Action, confidence: f64) -> f64 {
    let usd = a.impact.usd_per_week.max(0.0);
    let impact = 1.0
        + weights::USD_LOG_WEIGHT * (1.0 + usd).ln()
        + lookup(&weights::RISK, &a.impact.risk, 0.0)
        + weights::QUALITY_WEIGHT * (-a.impact.quality).max(0.0);
    sev_weight(&a.severity) * impact * confidence * (1.0 + weights::URGENCY_BOOST * a.urgency.clamp(0.0, 1.0))
}

/// Why an action was refused entry, or None when it may be ranked.
pub fn admission(a: &Action) -> Option<&'static str> {
    if a.id.trim().is_empty() {
        return Some("no_id");
    }
    if a.why.is_empty() || a.why.iter().any(|f| f.label.trim().is_empty() || f.link.trim().is_empty()) {
        return Some("no_evidence");
    }
    if a.owner_scope.is_empty() || level_rank(&a.owner_scope).is_none() {
        return Some("bad_owner_scope");
    }
    if !a.escalates_to.is_empty() && level_rank(&a.escalates_to).is_none() {
        return Some("bad_escalates_to");
    }
    None
}

/// Roll-up of a group of actions: what a parent shows for its children.
#[derive(Debug, Clone, Default, Serialize, PartialEq)]
pub struct Rollup {
    /// Actions in the group.
    pub actions: usize,
    /// Leaves behind them (an action with no listed instance counts as one).
    pub instances: usize,
    /// Dollars per week, rounded to 6 places.
    pub usd_per_week: f64,
    /// Worst severity, "" for an empty group.
    pub worst: String,
}

fn round6(x: f64) -> f64 {
    (x * 1e6).round() / 1e6
}

/// Roll up actions into one [`Rollup`].
pub fn rollup<'a>(actions: impl IntoIterator<Item = &'a Action>) -> Rollup {
    let mut r = Rollup::default();
    let mut usd = 0.0;
    for a in actions {
        r.actions += 1;
        r.instances += a.instances.len().max(1);
        usd += a.impact.usd_per_week.max(0.0);
        if sev_rank(&a.severity) > sev_rank(&r.worst) {
            r.worst = a.severity.clone();
        }
    }
    r.usd_per_week = round6(usd);
    r
}

/// Merge child roll-ups into the parent's: counts and dollars add, the worst severity is the worst.
pub fn merge<'a>(children: impl IntoIterator<Item = &'a Rollup>) -> Rollup {
    let mut r = Rollup::default();
    let mut usd = 0.0;
    for c in children {
        r.actions += c.actions;
        r.instances += c.instances;
        usd += c.usd_per_week;
        if sev_rank(&c.worst) > sev_rank(&r.worst) {
            r.worst = c.worst.clone();
        }
    }
    r.usd_per_week = round6(usd);
    r
}

/// The viewer of a ranked list.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Viewer {
    /// `user|workspace|department|org`, or `local` / empty: a single-level install where everything is the viewer's.
    pub level: String,
}

/// Input of [`rank`].
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct RankIn {
    /// Candidate actions from the adapters.
    pub actions: Vec<Action>,
    /// Stored state by action id.
    pub states: BTreeMap<String, StateRow>,
    /// Dismissal counts by kind (from the stored dismissals).
    pub dismissals: BTreeMap<String, u32>,
    /// Who is looking.
    pub viewer: Viewer,
    /// Now, Unix ms.
    pub now_ms: i64,
    /// Stored extras by action id: the verify "from", the pilot row, the last saved preview.
    pub meta: BTreeMap<String, Meta>,
}

/// What is stored with an action beyond its state (a row of `cc_action_meta` and its latest preview).
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Meta {
    /// The verify figure when the action was first seen.
    pub verify_from: Option<f64>,
    /// The pilot row.
    pub pilot: crate::action_meta::PilotRow,
    /// The latest saved preview.
    pub preview: Option<crate::action_meta::PreviewFig>,
}

/// Fill the stored-extras fields of one action.
fn enrich(a: &mut Action, meta: Option<&Meta>, realised: Option<f64>, now_ms: i64) {
    use crate::action_meta as m;
    let default = Meta::default();
    let meta = meta.unwrap_or(&default);
    a.verify.target = Some(m::verify_target(a, meta.verify_from));
    a.detected_assets = m::detected_assets(&a.assets);
    a.pilot = m::pilot_view(&meta.pilot, now_ms);
    if let Some((r, v)) = meta.preview.as_ref().and_then(|p| m::range_of(p, realised)) {
        a.preview_range = Some(r);
        a.range_verdict = Some(v);
    }
}

/// Output of [`rank`].
#[derive(Debug, Serialize)]
pub struct RankOut {
    /// The viewer's list, ranked: tier, then priority, then id.
    pub actions: Vec<Action>,
    /// Ids that may notify (the top [`weights::PUSH_TOP`] open ones of the viewer's level).
    pub push: Vec<String>,
    /// Open actions the viewer owns (or that escalated to them).
    pub yours: Rollup,
    /// Open actions owned below the viewer, by level: counts only, never a list.
    pub below: BTreeMap<String, Rollup>,
    /// All open actions the viewer can see: equals `yours` merged with every `below` entry.
    pub total: Rollup,
    /// Counts by phase tab over the viewer's list.
    pub counts: BTreeMap<String, usize>,
    /// Actions refused entry, with the reason.
    pub dropped: Vec<Value>,
    /// Days between "done" and the verification check (the card says it, the dashboard never hard-codes it).
    pub verify_after_days: i64,
    /// Default snooze in days (the button says it).
    pub snooze_days: i64,
}

/// The display phase of a state at `now_ms`.
pub fn phase_of(s: &StateRow, now_ms: i64) -> &'static str {
    match s.status.as_str() {
        "accepted" => "accepted",
        "snoozed" => {
            if s.snooze_until_ms.map(|u| u > now_ms).unwrap_or(false) {
                "snoozed"
            } else {
                "open"
            }
        }
        "dismissed" => "dismissed",
        "verified" => "verified",
        "done" => {
            let due = s.done_at_ms.map(|d| d + weights::VERIFY_AFTER_DAYS * MS_DAY).unwrap_or(i64::MAX);
            if now_ms >= due {
                "verify_due"
            } else {
                "checking"
            }
        }
        _ => "open",
    }
}

fn effective_owner(a: &Action, s: &StateRow, phase: &str, now_ms: i64) -> (String, bool) {
    if !s.escalated_to.is_empty() {
        return (s.escalated_to.clone(), true);
    }
    let open = phase == "open" || phase == "accepted";
    if open && !a.escalates_to.is_empty() {
        if let Some(t0) = a.first_seen_ms {
            if now_ms - t0 >= weights::ESCALATE_AFTER_DAYS * MS_DAY {
                return (a.escalates_to.clone(), true);
            }
        }
    }
    (a.owner_scope.clone(), false)
}

/// Rank the candidates for a viewer: admission, state, confidence, federation, order, roll-ups.
pub fn rank(i: RankIn) -> RankOut {
    let local = i.viewer.level.is_empty() || i.viewer.level == "local";
    let vrank = level_rank(&i.viewer.level);
    let mut dropped = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    let mut open_all: Vec<Action> = Vec::new(); // every visible open action, for the roll-ups
    let mut mine: Vec<Action> = Vec::new();
    let mut below_open: BTreeMap<String, Vec<Action>> = BTreeMap::new();
    for mut a in i.actions {
        if let Some(why) = admission(&a) {
            dropped.push(json!({"id": a.id, "reason": why}));
            continue;
        }
        if !seen.insert(a.id.clone()) {
            dropped.push(json!({"id": a.id, "reason": "duplicate"}));
            continue;
        }
        let st = i.states.get(&a.id).cloned().unwrap_or_default();
        let phase = phase_of(&st, i.now_ms);
        let (owner, escalated) = effective_owner(&a, &st, phase, i.now_ms);
        let n_dis = i.dismissals.get(&a.kind).copied().unwrap_or(0);
        let conf = (a.impact.confidence.unwrap_or(weights::DEFAULT_CONFIDENCE).clamp(0.0, 1.0)
            * weights::DISMISS_CONFIDENCE_FACTOR.powi(n_dis as i32))
        .max(weights::CONFIDENCE_FLOOR.min(a.impact.confidence.unwrap_or(weights::DEFAULT_CONFIDENCE)));
        a.tier = tier(&a.kind);
        a.confidence = round6(conf);
        a.priority = round6(priority(&a, conf));
        a.phase = phase.to_string();
        a.state = Some(st);
        a.escalated = escalated;
        a.effective_owner = owner.clone();
        let realised = a.state.as_ref().and_then(|s| s.realised_usd);
        let key = a.id.clone();
        enrich(&mut a, i.meta.get(&key), realised, i.now_ms);
        let orank = level_rank(&owner).unwrap_or(0);
        let visible_mine = local || vrank.map(|v| orank == v).unwrap_or(false);
        let below = !local && vrank.map(|v| orank < v).unwrap_or(false);
        let is_open = phase == "open" || phase == "accepted";
        if visible_mine {
            a.escalated_in = escalated && !local && owner != a.owner_scope;
            if is_open {
                open_all.push(a.clone());
            }
            mine.push(a);
        } else if below && is_open {
            below_open.entry(owner).or_default().push(a.clone());
            open_all.push(a);
        }
    }
    mine.sort_by(|x, y| {
        y.tier
            .cmp(&x.tier)
            .then(y.priority.partial_cmp(&x.priority).unwrap_or(std::cmp::Ordering::Equal))
            .then(x.id.cmp(&y.id))
    });
    let mut n = 0usize;
    for a in mine.iter_mut().filter(|a| a.phase == "open" || a.phase == "accepted") {
        n += 1;
        a.rank = Some(n);
    }
    let open_mine: Vec<&Action> = mine.iter().filter(|a| a.phase == "open" || a.phase == "accepted").collect();
    let push = mine.iter().filter(|a| a.phase == "open").take(weights::PUSH_TOP).map(|a| a.id.clone()).collect();
    let yours = rollup(open_mine.iter().copied());
    let below: BTreeMap<String, Rollup> = below_open.iter().map(|(k, v)| (k.clone(), rollup(v.iter()))).collect();
    let total = rollup(open_all.iter());
    let mut counts: BTreeMap<String, usize> = BTreeMap::new();
    for a in &mine {
        let tab = match a.phase.as_str() {
            "open" | "accepted" => "open",
            "snoozed" => "snoozed",
            "done" | "checking" | "verify_due" | "verified" => "done",
            _ => "dismissed",
        };
        *counts.entry(tab.to_string()).or_insert(0) += 1;
    }
    for t in ["open", "snoozed", "done", "dismissed"] {
        counts.entry(t.to_string()).or_insert(0);
    }
    let esc = mine.iter().filter(|a| a.escalated_in && (a.phase == "open" || a.phase == "accepted")).count();
    counts.insert("escalated_to_you".into(), esc);
    RankOut {
        actions: mine,
        push,
        yours,
        below,
        total,
        counts,
        dropped,
        verify_after_days: weights::VERIFY_AFTER_DAYS,
        snooze_days: weights::SNOOZE_DAYS,
    }
}

/// A state change asked for.
#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum Transition {
    /// Take it.
    Accept {
        /// Who takes it.
        #[serde(default)]
        owner: String,
    },
    /// Hide it for a while (default [`weights::SNOOZE_DAYS`]).
    Snooze {
        /// Snooze end, Unix ms.
        #[serde(default)]
        until_ms: Option<i64>,
    },
    /// Reject it, with a reason.
    Dismiss {
        /// Required.
        #[serde(default)]
        reason: String,
    },
    /// Hand it to the next level up.
    Escalate {
        /// The action's `escalates_to`.
        #[serde(default)]
        to: String,
    },
    /// The fix was applied; `baseline` is the verify metric's value now (what the 7-day check compares against).
    Done {
        /// Metric value at the time.
        #[serde(default)]
        baseline: Option<f64>,
    },
    /// Put it back.
    Reopen,
    /// Close the loop with the measured outcome (see [`verify`]).
    Verify {
        /// `verified|no_effect|worse|insufficient`.
        outcome: String,
        /// The measured saving.
        #[serde(default)]
        realised_usd: f64,
    },
}

/// A refused transition.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Refusal {
    /// Machine code.
    pub code: &'static str,
}

fn refuse(code: &'static str) -> Result<StateRow, Refusal> {
    Err(Refusal { code })
}

/// Decide a state change. The caller bumps nothing: the returned row has the next version.
pub fn transition(cur: &StateRow, t: &Transition, now_ms: i64, actor: &str) -> Result<StateRow, Refusal> {
    let phase = phase_of(cur, now_ms);
    let mut n = cur.clone();
    n.version = cur.version + 1;
    let open_like = phase == "open" || phase == "accepted";
    match t {
        Transition::Accept { owner } => {
            if phase != "open" && phase != "snoozed" {
                return refuse("invalid_transition");
            }
            n.status = "accepted".into();
            n.owner = if owner.trim().is_empty() { actor.to_string() } else { owner.trim().to_string() };
            n.accepted_at_ms = Some(now_ms);
            n.snooze_until_ms = None;
        }
        Transition::Snooze { until_ms } => {
            if !open_like {
                return refuse("invalid_transition");
            }
            let until = until_ms.unwrap_or(now_ms + weights::SNOOZE_DAYS * MS_DAY);
            if until <= now_ms || until > now_ms + weights::SNOOZE_MAX_DAYS * MS_DAY {
                return refuse("bad_until");
            }
            n.status = "snoozed".into();
            n.snooze_until_ms = Some(until);
        }
        Transition::Dismiss { reason } => {
            if !(open_like || phase == "snoozed") {
                return refuse("invalid_transition");
            }
            let r = reason.trim();
            if r.is_empty() {
                return refuse("reason_required");
            }
            if r.chars().count() > weights::REASON_MAX {
                return refuse("reason_too_long");
            }
            n.status = "dismissed".into();
            n.reason = r.to_string();
            n.snooze_until_ms = None;
        }
        Transition::Escalate { to } => {
            if !open_like {
                return refuse("invalid_transition");
            }
            if to.is_empty() || level_rank(to).is_none() {
                return refuse("no_higher_level");
            }
            if &cur.escalated_to == to {
                return refuse("already_escalated");
            }
            n.escalated_to = to.clone();
            n.owner = String::new();
            n.status = "open".into();
        }
        Transition::Done { baseline } => {
            if phase != "accepted" {
                return refuse("invalid_transition");
            }
            n.status = "done".into();
            n.done_at_ms = Some(now_ms);
            n.baseline = baseline.filter(|b| b.is_finite());
        }
        Transition::Reopen => {
            if phase == "open" || phase == "verified" {
                return refuse("invalid_transition");
            }
            n.status = "open".into();
            n.owner = String::new();
            n.reason = String::new();
            n.snooze_until_ms = None;
            n.done_at_ms = None;
            n.realised_usd = None;
            n.baseline = None;
        }
        Transition::Verify { outcome, realised_usd } => {
            if phase != "verify_due" {
                return refuse(if phase == "checking" { "too_early" } else { "invalid_transition" });
            }
            match outcome.as_str() {
                "verified" => {
                    n.status = "verified".into();
                    n.verified_at_ms = Some(now_ms);
                    n.realised_usd = Some(round6(*realised_usd));
                }
                "no_effect" | "worse" => {
                    n.status = "open".into();
                    n.reason = format!("verification: {}", outcome);
                    n.done_at_ms = None;
                    n.baseline = None;
                    n.owner = String::new();
                }
                "insufficient" => {
                    return refuse("insufficient_data");
                }
                _ => return refuse("bad_outcome"),
            }
        }
    }
    Ok(n)
}

/// Input of [`verify`]: the verify metric measured on the same scope before and after the fix.
#[derive(Debug, Deserialize)]
pub struct VerifyIn {
    /// Metric value before the fix (per week for dollars).
    pub before: Option<f64>,
    /// After.
    pub after: Option<f64>,
    /// `down` or `up`.
    #[serde(default)]
    pub expected: String,
    /// Dollars one unit of the metric is worth (1 when the metric is dollars per week).
    #[serde(default = "one")]
    pub usd_per_unit: f64,
}

fn one() -> f64 {
    1.0
}

/// Outcome of a verification.
#[derive(Debug, Serialize, PartialEq)]
pub struct VerifyOut {
    /// `verified|no_effect|worse|insufficient`.
    pub outcome: &'static str,
    /// Measured change in the expected direction (positive = good), in metric units.
    pub change: f64,
    /// `change x usd_per_unit` when verified, else 0.
    pub realised_usd: f64,
}

/// Did the metric move the expected way by at least [`weights::VERIFY_MIN_CHANGE`] of its before value?
pub fn verify(i: &VerifyIn) -> VerifyOut {
    let (Some(b), Some(a)) = (i.before, i.after) else {
        return VerifyOut { outcome: "insufficient", change: 0.0, realised_usd: 0.0 };
    };
    if b <= 0.0 {
        return VerifyOut { outcome: "insufficient", change: 0.0, realised_usd: 0.0 };
    }
    let change = if i.expected == "up" { a - b } else { b - a };
    let rel = change / b;
    if rel >= weights::VERIFY_MIN_CHANGE {
        VerifyOut { outcome: "verified", change: round6(change), realised_usd: round6(change * i.usd_per_unit) }
    } else if rel <= -weights::VERIFY_MIN_CHANGE {
        VerifyOut { outcome: "worse", change: round6(change), realised_usd: 0.0 }
    } else {
        VerifyOut { outcome: "no_effect", change: round6(change), realised_usd: 0.0 }
    }
}

/// One done action for the 7-day pass.
#[derive(Debug, Clone, Deserialize)]
pub struct PassItem {
    /// The action key.
    pub id: String,
    /// Its stored state (the recorded `baseline` and `done_at_ms` are read).
    pub state: StateRow,
    /// The verify metric now (`None`: could not be read).
    #[serde(default)]
    pub current: Option<f64>,
    /// `down` or `up`.
    #[serde(default)]
    pub expected: String,
}

/// The verdict on one action.
#[derive(Debug, Serialize, PartialEq)]
pub struct Verdict {
    /// The action key.
    pub id: String,
    /// `verified|did_not_help`.
    pub outcome: &'static str,
    /// The recorded value.
    pub before: f64,
    /// The value now.
    pub after: f64,
    /// Change in the expected direction (positive = good).
    pub change: f64,
}

/// The 7-day verification pass: for each action in state `done` for at least [`weights::VERIFY_AFTER_DAYS`], compare the
/// metric recorded when it was marked done with the current one. A move of at least [`weights::VERIFY_MIN_CHANGE`] in
/// the expected direction is `verified`; anything else is `did_not_help`. An action that is not yet due, has no recorded
/// baseline (or a baseline of zero, so nothing could shrink), or whose current value could not be read gets no verdict
/// (it is never guessed).
pub fn verification_pass(items: &[PassItem], now_ms: i64) -> Vec<Verdict> {
    items
        .iter()
        .filter(|i| i.state.status == "done" && phase_of(&i.state, now_ms) == "verify_due")
        .filter_map(|i| {
            let (before, after) = (i.state.baseline?, i.current?);
            let v = verify(&VerifyIn { before: Some(before), after: Some(after), expected: i.expected.clone(), usd_per_unit: 1.0 });
            let outcome = match v.outcome {
                "verified" => "verified",
                "no_effect" | "worse" => "did_not_help",
                _ => return None,
            };
            Some(Verdict { id: i.id.clone(), outcome, before, after, change: v.change })
        })
        .collect()
}

#[derive(Deserialize)]
struct TransitionIn {
    #[serde(default)]
    current: StateRow,
    #[serde(flatten)]
    t: Transition,
    #[serde(default)]
    now_ms: i64,
    #[serde(default)]
    actor: String,
}

/// JSON dispatcher: `{"op": "rank" | "transition" | "verify" | "verification_pass" | "weights", ...}` in, `{"ok": ..., ...}` out. Never panics
/// on bad input (the refusal says why).
pub fn op(input: &str) -> String {
    let v: Value = match serde_json::from_str(input) {
        Ok(v) => v,
        Err(_) => return json!({"ok": false, "refusal": {"code": "bad_json"}}).to_string(),
    };
    let name = v.get("op").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let out = match name.as_str() {
        "rank" => match serde_json::from_value::<RankIn>(v) {
            Ok(i) => json!({"ok": true, "result": rank(i)}),
            Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
        },
        "transition" => match serde_json::from_value::<TransitionIn>(v) {
            Ok(i) => match transition(&i.current, &i.t, i.now_ms, &i.actor) {
                Ok(s) => json!({"ok": true, "from": i.current.status, "state": s}),
                Err(r) => json!({"ok": false, "refusal": r}),
            },
            Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
        },
        "verification_pass" => {
            #[derive(Deserialize)]
            struct PassIn {
                #[serde(default)]
                items: Vec<PassItem>,
                #[serde(default)]
                now_ms: i64,
            }
            match serde_json::from_value::<PassIn>(v) {
                Ok(i) => json!({"ok": true, "verdicts": verification_pass(&i.items, i.now_ms)}),
                Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
            }
        }
        "pilot" => {
            #[derive(Deserialize)]
            struct PilotIn {
                #[serde(default)]
                current: crate::action_meta::PilotRow,
                #[serde(flatten)]
                step: crate::action_meta::PilotStep,
                #[serde(default)]
                now_ms: i64,
            }
            match serde_json::from_value::<PilotIn>(v) {
                Ok(i) => match crate::action_meta::pilot_step(&i.current, &i.step, i.now_ms) {
                    Ok(s) => json!({"ok": true, "from": crate::action_meta::pilot_phase(&i.current, i.now_ms),
                                    "state": s, "view": crate::action_meta::pilot_view(&s, i.now_ms)}),
                    Err(r) => json!({"ok": false, "refusal": r}),
                },
                Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
            }
        }
        "example_request" => match serde_json::from_value::<crate::action_meta::ExampleIn>(v) {
            Ok(i) => json!({"ok": true, "example": crate::action_meta::example_request(&i)}),
            Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
        },
        "verify" => match serde_json::from_value::<VerifyIn>(v) {
            Ok(i) => json!({"ok": true, "result": verify(&i)}),
            Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
        },
        "weights" => json!({"ok": true, "levels": LEVELS, "escalate_after_days": weights::ESCALATE_AFTER_DAYS,
                            "snooze_days": weights::SNOOZE_DAYS, "verify_after_days": weights::VERIFY_AFTER_DAYS,
                            "push_top": weights::PUSH_TOP, "severity": weights::SEVERITY, "risk": weights::RISK,
                            "usd_log_weight": weights::USD_LOG_WEIGHT, "urgency_boost": weights::URGENCY_BOOST,
                            "tier_safety": weights::TIER_SAFETY, "tier_quality": weights::TIER_QUALITY}),
        _ => json!({"ok": false, "refusal": {"code": "unknown_op"}}),
    };
    out.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn act(id: &str, kind: &str, sev: &str, usd: f64, owner: &str, up: &str) -> Action {
        Action {
            id: id.into(),
            kind: kind.into(),
            title: id.into(),
            why: vec![Fact { label: "evidence".into(), link: "/runs/x".into(), value: Some(1.0) }],
            impact: Impact { usd_per_week: usd, risk: "none".into(), quality: 0.0, confidence: Some(0.8), ..Default::default() },
            severity: sev.into(),
            owner_scope: owner.into(),
            escalates_to: up.into(),
            ..Default::default()
        }
    }

    fn rank_for(actions: Vec<Action>, level: &str) -> RankOut {
        rank(RankIn { actions, viewer: Viewer { level: level.into() }, now_ms: 1_000_000_000_000, ..Default::default() })
    }

    #[test]
    fn no_evidence_means_no_action() {
        let mut a = act("a", "cost", "high", 100.0, "user", "workspace");
        a.why.clear();
        let mut b = act("b", "cost", "high", 100.0, "user", "workspace");
        b.why[0].link = String::new();
        let out = rank_for(vec![a, b, act("c", "cost", "low", 1.0, "user", "workspace")], "user");
        assert_eq!(out.actions.len(), 1);
        assert_eq!(out.dropped.len(), 2);
        assert_eq!(out.dropped[0]["reason"], "no_evidence");
    }

    #[test]
    fn a_leak_outranks_a_big_saving() {
        let leak = act("leak", "safety", "low", 0.0, "user", "");
        let save = act("save", "cost", "high", 5000.0, "user", "");
        let out = rank_for(vec![save, leak], "user");
        assert_eq!(out.actions[0].id, "leak");
        assert!(out.actions[0].priority < out.actions[1].priority, "tier decides, not the score");
    }

    #[test]
    fn quality_sits_between_safety_and_savings() {
        let out = rank_for(
            vec![
                act("s", "cost", "high", 900.0, "user", ""),
                act("q", "tool_failure", "low", 1.0, "user", ""),
                act("x", "stuck", "info", 0.0, "user", ""),
            ],
            "user",
        );
        assert_eq!(out.actions.iter().map(|a| a.id.as_str()).collect::<Vec<_>>(), ["x", "q", "s"]);
    }

    #[test]
    fn inside_a_tier_severity_dollars_confidence_urgency_decide() {
        let hi = act("hi", "cost", "high", 10.0, "user", "");
        let lo = act("lo", "cost", "low", 10.0, "user", "");
        let mut big = act("big", "cost", "low", 1000.0, "user", "");
        big.impact.confidence = Some(0.8);
        let mut urgent = lo.clone();
        urgent.id = "urgent".into();
        urgent.urgency = 1.0;
        assert!(priority(&hi, 0.8) > priority(&lo, 0.8));
        assert!(priority(&big, 0.8) > priority(&lo, 0.8));
        assert!(priority(&urgent, 0.8) > priority(&lo, 0.8));
        assert!(priority(&lo, 0.9) > priority(&lo, 0.5));
    }

    #[test]
    fn dismissals_lower_confidence_with_a_floor() {
        let mut d = BTreeMap::new();
        d.insert("cost".to_string(), 2u32);
        let out = rank(RankIn {
            actions: vec![act("a", "cost", "high", 10.0, "user", "")],
            dismissals: d,
            viewer: Viewer { level: "user".into() },
            ..Default::default()
        });
        assert!((out.actions[0].confidence - 0.8 * 0.64).abs() < 1e-6);
        let mut d = BTreeMap::new();
        d.insert("cost".to_string(), 30u32);
        let out = rank(RankIn { actions: vec![act("a", "cost", "high", 10.0, "user", "")], dismissals: d, ..Default::default() });
        assert!((out.actions[0].confidence - weights::CONFIDENCE_FLOOR).abs() < 1e-6);
    }

    #[test]
    fn the_viewer_sees_own_level_list_below_as_counts_above_not_at_all() {
        let all = vec![
            act("u", "cost", "low", 1.0, "user", "workspace"),
            act("w1", "cost", "high", 20.0, "workspace", "department"),
            act("w2", "safety", "medium", 3.0, "workspace", "department"),
            act("d", "cost", "medium", 7.0, "department", "org"),
            act("o", "cost", "medium", 9.0, "org", ""),
        ];
        let out = rank_for(all, "department");
        assert_eq!(out.actions.iter().map(|a| a.id.as_str()).collect::<Vec<_>>(), ["d"]);
        assert_eq!(out.below.keys().cloned().collect::<Vec<_>>(), ["user", "workspace"]);
        assert_eq!(out.below["workspace"].actions, 2);
        assert_eq!(out.below["workspace"].worst, "high");
        assert_eq!(out.yours.actions, 1);
    }

    #[test]
    fn parent_equals_the_roll_up_of_its_children() {
        let mut a = act("a", "cost", "high", 10.25, "user", "workspace");
        a.instances = vec![Instance::default(), Instance::default(), Instance::default()];
        let b = act("b", "cost", "low", 0.1, "workspace", "department");
        let c = act("c", "safety", "critical", 0.3, "department", "org");
        let out = rank_for(vec![a, b, c], "department");
        let kids: Vec<&Rollup> = std::iter::once(&out.yours).chain(out.below.values()).collect();
        let merged = merge(kids);
        assert_eq!(out.total.actions, merged.actions);
        assert_eq!(out.total.instances, merged.instances);
        assert!((out.total.usd_per_week - merged.usd_per_week).abs() < 1e-9);
        assert_eq!(out.total.worst, merged.worst);
        assert_eq!(out.total.instances, 5);
        assert_eq!(out.total.worst, "critical");
        assert!((out.total.usd_per_week - 10.65).abs() < 1e-9);
    }

    #[test]
    fn local_install_collapses_to_one_level() {
        let out = rank_for(vec![act("u", "cost", "low", 1.0, "user", "workspace"), act("o", "cost", "low", 1.0, "org", "")], "local");
        assert_eq!(out.actions.len(), 2);
        assert!(out.below.is_empty());
    }

    #[test]
    fn manual_escalation_moves_an_action_up_and_it_arrives_flagged() {
        let a = act("a", "cost", "high", 10.0, "workspace", "department");
        let mut st = BTreeMap::new();
        st.insert("a".to_string(), StateRow { escalated_to: "department".into(), version: 1, ..Default::default() });
        let mk = |level: &str| {
            rank(RankIn { actions: vec![a.clone()], states: st.clone(), viewer: Viewer { level: level.into() }, now_ms: 5, ..Default::default() })
        };
        assert_eq!(mk("workspace").actions.len(), 0);
        let dep = mk("department");
        assert_eq!(dep.actions.len(), 1);
        assert!(dep.actions[0].escalated_in);
        assert_eq!(dep.counts["escalated_to_you"], 1);
    }

    #[test]
    fn an_open_action_escalates_after_the_window() {
        let mut a = act("a", "cost", "high", 10.0, "workspace", "department");
        a.first_seen_ms = Some(0);
        let day = 86_400_000;
        let at = |days: i64, level: &str| {
            rank(RankIn { actions: vec![a.clone()], viewer: Viewer { level: level.into() }, now_ms: days * day, ..Default::default() })
        };
        assert_eq!(at(13, "workspace").actions.len(), 1);
        assert_eq!(at(14, "workspace").actions.len(), 0);
        assert_eq!(at(14, "department").actions.len(), 1);
    }

    #[test]
    fn only_the_top_three_open_actions_push() {
        let acts: Vec<Action> = (0..6).map(|i| act(&format!("a{i}"), "cost", "high", 10.0 * (i + 1) as f64, "user", "")).collect();
        let mut st = BTreeMap::new();
        st.insert("a5".to_string(), StateRow { status: "snoozed".into(), snooze_until_ms: Some(i64::MAX), ..Default::default() });
        let out = rank(RankIn { actions: acts, states: st, viewer: Viewer { level: "user".into() }, ..Default::default() });
        assert_eq!(out.push, ["a4", "a3", "a2"]);
        assert_eq!(out.counts["snoozed"], 1);
        assert_eq!(out.counts["open"], 5);
    }

    fn t(cur: &StateRow, t: Transition, now: i64) -> Result<StateRow, &'static str> {
        transition(cur, &t, now, "me").map_err(|r| r.code)
    }
    const NOW: i64 = 1_000_000_000_000;
    const DAY: i64 = 86_400_000;

    #[test]
    fn the_closing_flow_open_accepted_done_checking_verified() {
        let s0 = StateRow::default();
        let s1 = t(&s0, Transition::Accept { owner: String::new() }, NOW).unwrap();
        assert_eq!((s1.status.as_str(), s1.owner.as_str(), s1.version), ("accepted", "me", 1));
        let s2 = t(&s1, Transition::Done { baseline: Some(4.0) }, NOW).unwrap();
        assert_eq!(phase_of(&s2, NOW + 6 * DAY), "checking");
        assert_eq!(t(&s2, Transition::Verify { outcome: "verified".into(), realised_usd: 4.0 }, NOW + 6 * DAY), Err("too_early"));
        assert_eq!(phase_of(&s2, NOW + 7 * DAY), "verify_due");
        let s3 = t(&s2, Transition::Verify { outcome: "verified".into(), realised_usd: 4.123456789 }, NOW + 7 * DAY).unwrap();
        assert_eq!((s3.status.as_str(), s3.realised_usd), ("verified", Some(4.123457)));
        assert_eq!(t(&s3, Transition::Reopen, NOW + 8 * DAY), Err("invalid_transition"));
    }

    #[test]
    fn a_failed_verification_reopens_the_action() {
        let s = StateRow { status: "done".into(), done_at_ms: Some(NOW), version: 3, ..Default::default() };
        let r = t(&s, Transition::Verify { outcome: "no_effect".into(), realised_usd: 0.0 }, NOW + 8 * DAY).unwrap();
        assert_eq!(r.status, "open");
        assert!(r.reason.contains("no_effect"));
        assert_eq!(t(&s, Transition::Verify { outcome: "insufficient".into(), realised_usd: 0.0 }, NOW + 8 * DAY), Err("insufficient_data"));
    }

    #[test]
    fn done_needs_accepted_and_dismiss_needs_a_reason() {
        let s = StateRow::default();
        assert_eq!(t(&s, Transition::Done { baseline: Some(4.0) }, NOW), Err("invalid_transition"));
        assert_eq!(t(&s, Transition::Dismiss { reason: "  ".into() }, NOW), Err("reason_required"));
        assert_eq!(t(&s, Transition::Dismiss { reason: "x".repeat(201) }, NOW), Err("reason_too_long"));
        let d = t(&s, Transition::Dismiss { reason: "known and accepted".into() }, NOW).unwrap();
        assert_eq!((d.status.as_str(), d.reason.as_str()), ("dismissed", "known and accepted"));
        assert_eq!(t(&d, Transition::Accept { owner: String::new() }, NOW), Err("invalid_transition"));
        assert_eq!(t(&d, Transition::Reopen, NOW).unwrap().status, "open");
    }

    #[test]
    fn snooze_defaults_to_seven_days_and_lapses_to_open() {
        let s = t(&StateRow::default(), Transition::Snooze { until_ms: None }, NOW).unwrap();
        assert_eq!(s.snooze_until_ms, Some(NOW + 7 * DAY));
        assert_eq!(phase_of(&s, NOW + DAY), "snoozed");
        assert_eq!(phase_of(&s, NOW + 7 * DAY), "open");
        assert_eq!(t(&StateRow::default(), Transition::Snooze { until_ms: Some(NOW - 1) }, NOW), Err("bad_until"));
        assert_eq!(t(&StateRow::default(), Transition::Snooze { until_ms: Some(NOW + 31 * DAY) }, NOW), Err("bad_until"));
        // a lapsed snooze can be accepted again
        assert!(t(&s, Transition::Accept { owner: "ann".into() }, NOW + 8 * DAY).is_ok());
    }

    #[test]
    fn escalate_needs_a_target_and_is_not_repeated() {
        let s = StateRow::default();
        assert_eq!(t(&s, Transition::Escalate { to: String::new() }, NOW), Err("no_higher_level"));
        let e = t(&s, Transition::Escalate { to: "department".into() }, NOW).unwrap();
        assert_eq!(e.escalated_to, "department");
        assert_eq!(t(&e, Transition::Escalate { to: "department".into() }, NOW), Err("already_escalated"));
    }

    #[test]
    fn verification_needs_a_real_move_in_the_expected_direction() {
        let v = |b: f64, a: f64, e: &str| verify(&VerifyIn { before: Some(b), after: Some(a), expected: e.into(), usd_per_unit: 1.0 });
        assert_eq!(v(100.0, 60.0, "down").outcome, "verified");
        assert_eq!(v(100.0, 60.0, "down").realised_usd, 40.0);
        assert_eq!(v(100.0, 95.0, "down").outcome, "no_effect");
        assert_eq!(v(100.0, 130.0, "down").outcome, "worse");
        assert_eq!(v(0.8, 0.95, "up").outcome, "verified");
        assert_eq!(verify(&VerifyIn { before: None, after: Some(1.0), expected: "down".into(), usd_per_unit: 1.0 }).outcome, "insufficient");
        assert_eq!(verify(&VerifyIn { before: Some(0.0), after: Some(0.0), expected: "down".into(), usd_per_unit: 1.0 }).outcome, "insufficient");
    }

    fn done_row(done_ms: i64, baseline: Option<f64>) -> StateRow {
        StateRow { status: "done".into(), done_at_ms: Some(done_ms), baseline, version: 3, ..Default::default() }
    }

    #[test]
    fn the_seven_day_pass_compares_the_recorded_metric_with_the_current_one() {
        let item = |id: &str, st: StateRow, cur: Option<f64>| PassItem { id: id.into(), state: st, current: cur, expected: "down".into() };
        let items = vec![
            item("gone", done_row(NOW, Some(4.0)), Some(0.0)),
            item("same", done_row(NOW, Some(4.0)), Some(4.0)),
            item("worse", done_row(NOW, Some(4.0)), Some(6.0)),
            item("early", done_row(NOW + 2 * DAY, Some(4.0)), Some(0.0)),
            item("no_baseline", done_row(NOW, None), Some(0.0)),
            item("unreadable", done_row(NOW, Some(4.0)), None),
            item("zero_before", done_row(NOW, Some(0.0)), Some(0.0)),
            item("open", StateRow { baseline: Some(4.0), ..Default::default() }, Some(0.0)),
        ];
        let v = verification_pass(&items, NOW + 8 * DAY);
        let got: Vec<(&str, &str)> = v.iter().map(|x| (x.id.as_str(), x.outcome)).collect();
        assert_eq!(got, [("gone", "verified"), ("same", "did_not_help"), ("worse", "did_not_help")]);
        assert_eq!((v[0].before, v[0].after, v[0].change), (4.0, 0.0, 4.0));
        // "up" metrics move the other way
        let up = PassItem { id: "q".into(), state: done_row(NOW, Some(0.5)), current: Some(0.9), expected: "up".into() };
        assert_eq!(verification_pass(&[up], NOW + 7 * DAY)[0].outcome, "verified");
    }

    #[test]
    fn the_pass_runs_through_the_dispatcher_and_done_records_the_baseline() {
        let r: Value = serde_json::from_str(&op(&json!({"op": "verification_pass", "now_ms": NOW + 9 * DAY, "items": [
            {"id": "a", "state": {"status": "done", "done_at_ms": NOW, "baseline": 10.0}, "current": 2.0, "expected": "down"}]}).to_string())).unwrap();
        assert_eq!(r["verdicts"][0]["outcome"], "verified");
        let r: Value = serde_json::from_str(&op(&json!({"op": "transition", "action": "done", "baseline": 7.0, "now_ms": NOW,
            "current": {"status": "accepted", "version": 1}}).to_string())).unwrap();
        assert_eq!(r["state"]["baseline"], 7.0);
        assert_eq!(r["state"]["status"], "done");
    }

    #[test]
    fn the_json_dispatcher_round_trips_and_refuses_bad_input() {
        let r: Value = serde_json::from_str(&op(&json!({"op": "transition", "action": "dismiss", "reason": "", "now_ms": 5}).to_string())).unwrap();
        assert_eq!(r["ok"], false);
        assert_eq!(r["refusal"]["code"], "reason_required");
        let r: Value = serde_json::from_str(&op(&json!({"op": "transition", "action": "accept", "now_ms": 5, "actor": "ann"}).to_string())).unwrap();
        assert_eq!(r["state"]["status"], "accepted");
        assert_eq!(r["state"]["owner"], "ann");
        let r: Value = serde_json::from_str(&op("not json")).unwrap();
        assert_eq!(r["refusal"]["code"], "bad_json");
        let r: Value = serde_json::from_str(&op(&json!({"op": "rank", "viewer": {"level": "user"}, "actions": [
            {"id": "a", "kind": "cost", "severity": "high", "owner_scope": "user", "why": [{"label": "l", "link": "/x"}]}]}).to_string())).unwrap();
        assert_eq!(r["result"]["actions"][0]["id"], "a");
        assert_eq!(r["result"]["yours"]["actions"], 1);
        assert_eq!(r["result"]["verify_after_days"], 7);
        assert_eq!(r["result"]["snooze_days"], 7);
    }

    #[test]
    fn rank_numbers_follow_the_order_and_only_open_actions_have_one() {
        let mut st = BTreeMap::new();
        st.insert("c".to_string(), StateRow { status: "dismissed".into(), reason: "x".into(), version: 1, ..Default::default() });
        let out = rank(RankIn {
            actions: vec![act("a", "cost", "low", 1.0, "user", ""), act("b", "safety", "low", 0.0, "user", ""), act("c", "cost", "high", 9000.0, "user", ""),
                          act("d", "cost", "high", 50.0, "user", "")],
            states: st,
            viewer: Viewer { level: "user".into() },
            ..Default::default()
        });
        let ranks: Vec<(&str, Option<usize>)> = out.actions.iter().map(|a| (a.id.as_str(), a.rank)).collect();
        assert_eq!(ranks, [("b", Some(1)), ("c", None), ("d", Some(2)), ("a", Some(3))]);
    }

    #[test]
    fn rank_fills_target_range_verdict_pilot_and_assets_from_the_stored_extras() {
        let mut a = act("a", "tool_failure", "high", 4.0, "user", "");
        a.why[0].value = Some(57.0);
        a.verify = Verify { unit: "percent".into(), expected: "down".into(), ..Default::default() };
        a.assets = vec!["Bash".into(), " Bash".into(), "".into()];
        let mut meta = BTreeMap::new();
        meta.insert(
            "a".to_string(),
            Meta {
                verify_from: Some(60.0),
                pilot: crate::action_meta::PilotRow { status: "piloting".into(), days: 7, started_ms: Some(0), ends_ms: Some(7 * 86_400_000), version: 2, ..Default::default() },
                preview: Some(crate::action_meta::PreviewFig { low_usd_week: Some(2.0), high_usd_week: Some(5.0), window_days: 7, scope: "workspace".into(),
                                                               measured_usd_week: Some(3.5), ..Default::default() }),
            },
        );
        let out = rank(RankIn { actions: vec![a.clone()], meta, viewer: Viewer { level: "user".into() }, now_ms: 86_400_000, ..Default::default() });
        let g = &out.actions[0];
        assert_eq!(g.verify.target.as_ref().unwrap().text, "from 60% to under 5%");
        assert_eq!(g.detected_assets, ["Bash"]);
        assert_eq!((g.pilot.status.as_str(), g.pilot.days_left, g.pilot.version), ("piloting", Some(6), 2));
        assert_eq!(g.range_verdict.as_ref().unwrap().verdict, "within_range");
        assert_eq!(g.preview_range.as_ref().unwrap().high_usd_week, 5.0);
        // no stored extras: a target from today's figure, no range, no pilot
        let bare = rank(RankIn { actions: vec![a], viewer: Viewer { level: "user".into() }, ..Default::default() });
        assert_eq!(bare.actions[0].verify.target.as_ref().unwrap().text, "from 57% to under 5%");
        assert!(bare.actions[0].preview_range.is_none() && bare.actions[0].range_verdict.is_none());
        assert_eq!(bare.actions[0].pilot.status, "none");
    }

    #[test]
    fn pilot_and_example_run_through_the_dispatcher() {
        let r: Value = serde_json::from_str(&op(&json!({"op": "pilot", "action": "pilot", "scope": "workspace", "days": 3, "now_ms": NOW}).to_string())).unwrap();
        assert_eq!((r["ok"].as_bool(), r["state"]["status"].as_str(), r["view"]["days_left"].as_i64()), (Some(true), Some("piloting"), Some(3)));
        let r: Value = serde_json::from_str(&op(&json!({"op": "pilot", "action": "apply", "scope": "workspace", "now_ms": NOW}).to_string())).unwrap();
        assert_eq!(r["refusal"]["code"], "bad_scope");
        let r: Value = serde_json::from_str(&op(&json!({"op": "pilot", "action": "launch"}).to_string())).unwrap();
        assert_eq!(r["refusal"]["code"], "bad_input");
        let r: Value = serde_json::from_str(&op(&json!({"op": "example_request", "requests": [], "scope": "workspace"}).to_string())).unwrap();
        assert_eq!((r["ok"].as_bool(), r["example"].is_null()), (Some(true), true));
    }
}
