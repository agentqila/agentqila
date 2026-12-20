//! Turning matched rules into one deterministic outcome: block, request edits and host actions.
use crate::edit::EditOp;
use crate::rule::{Action, Mode, Rule, Trigger};
use crate::throttle::ThrottleView;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

/// A request change produced by a rule. Hosts apply the edits whose outcome is `done` (see [`crate::edit`]).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Edit {
    /// Action name, e.g. `switch_model`.
    pub action: String,
    /// JSON path of the field (`model`, `max_tokens`, ...) or `messages.last_user`.
    pub field: String,
    /// The new value.
    pub value: Value,
    /// The rule that produced it.
    pub rule_id: String,
    /// `done`, `overridden`, or `skipped: <why>` (see [`crate::edit::plan`]).
    pub outcome: String,
    /// Index of the action in the rule's `then`.
    #[serde(default)]
    pub action_index: usize,
    /// The planned change to the body (`done` edits of `before_request`; none for `compress_more`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub op: Option<EditOp>,
}

/// Work the host performs (I/O, waiting, storage).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct HostAction {
    /// Action name.
    pub action: String,
    /// Action parameters.
    pub params: Value,
    /// The rule that produced it.
    pub rule_id: String,
}

/// One rule firing, recorded whether enforced or shadow.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Firing {
    /// Rule id.
    pub rule_id: String,
    /// Rule version.
    pub rule_version: u32,
    /// Exact revision under the configured history key, absent when unavailable.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rule_digest: Option<String>,
    /// Enforce or shadow.
    pub mode: Mode,
    /// Trigger.
    pub trigger: Trigger,
    /// Scope instance key the firing belongs to.
    pub scope_key: String,
    /// Metric values that were read.
    pub matched: Map<String, Value>,
    /// The rule's actions.
    pub actions: Vec<Action>,
    /// Outcome of each action, in order: `done`, `shadow`, `overridden`, `applied` (a deferred block), `skipped:
    /// <why>` (an edit that could not apply), or for throttles `wait <ms> ms`, `queued` (waiting for a subagent
    /// slot), `over: warn` / `over: block`.
    pub action_outcomes: Vec<String>,
    /// `shadow`, `overridden` (every action lost), `done`, or `applied` (a deferred block taking effect).
    pub outcome: String,
}

/// The resolved result of one event.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Outcome {
    /// Set when the request must be blocked.
    pub block: Option<Firing>,
    /// Request edits (all `overridden` when blocked).
    pub edits: Vec<Edit>,
    /// Host work, in priority order.
    pub actions: Vec<HostAction>,
    /// Every firing, in priority order. A block that a non-request trigger fired is recorded (`done`) in that
    /// event's outcome (whose `block` stays empty) and appears again in the scope's next `before_request` outcome,
    /// where it is applied: there its firing has outcome `applied` (and is `block`), so a host that persists
    /// firings should skip `applied` ones to avoid counting the firing twice.
    pub firings: Vec<Firing>,
    /// `before_request` only: waits the host performs before forwarding (none when no throttle rule acted).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub throttle: Option<ThrottleView>,
    /// `before_request` only: what the guard reports for this request (the Python `Decision`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub guard: Option<GuardView>,    /// `after_response` only: how the request's predicted cache miss turned out (`{request_id, resolution:
    /// "cache_hit" | "cache_missed", predicted_usd, actual_usd, predicted_tokens, prev_prefix_tokens,
    /// cache_read_tokens, cache_write_tokens, warned}`); absent when no miss was predicted for it.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cache_resolution: Option<Value>,
}

/// One guard finding (Python `guard.Finding`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Finding {
    /// Built-in kind (`session_usd`, ..., `stopped`) or a user rule's id.
    pub kind: String,
    /// `warn` or `block`.
    pub action: String,
    /// `"AgentQila guard: <reason> — <how to change it>"`.
    pub message: String,
    /// Spend or predicted loss in USD (0 for counts).
    pub usd: f64,
    /// Occurrence key: event dedupe and one-shot blocks.
    pub key: String,
}

/// A new guard event row (deduplicated), as `cc_guard_events` stores it.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct GuardEvent {
    /// Run the request belongs to.
    pub run_id: String,
    /// Its root run.
    pub root_run_id: String,
    /// The request.
    pub request_id: String,
    /// Finding kind.
    pub kind: String,
    /// `warn` or `block`.
    pub action: String,
    /// Finding message.
    pub message: String,
    /// USD rounded to 6 places.
    pub usd: f64,
}

/// What the guard reports for one request (Python `guard.Decision`): findings, new events, the reported block and
/// the trace steps.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct GuardView {
    /// Every finding, after expiry limiting and one-shot release.
    pub findings: Vec<Finding>,
    /// New event rows.
    pub events: Vec<GuardEvent>,
    /// The block reported to the client, if any.
    pub block: Option<Finding>,
    /// The `cache_check` trace step: action, note, detail.
    pub cache: Value,
    /// The `runaway_guard` trace step: action, note, detail.
    pub runaway: Value,
    /// When the check ran.
    pub at: f64,
    /// The workspace quota rule's answer (`{"state": "off" | "allow" | "over" | "shadow" | "error", "quota",
    /// "retry_after", "count", "limit"}`); absent when the request carried no quota input.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub quota: Option<Value>,
}

/// A rule whose condition held, with the values that made it hold.
#[derive(Debug, Clone)]
pub struct Match {
    /// The rule.
    pub rule: Rule,
    /// Metric values read by the condition.
    pub matched: Map<String, Value>,
    /// Key of the scope instance (e.g. the session id) for cooldown/once.
    pub scope_key: String,
}

/// Read access to when rules last fired, kept by the engine state.
pub trait FiringLog {
    /// Time (seconds) of the last firing, if any.
    fn last_fired(&self, rule_id: &str, scope_key: &str) -> Option<f64>;
    /// Whether the rule ever fired for this scope instance.
    fn fired_ever(&self, rule_id: &str, scope_key: &str) -> bool;
}

/// A simple in-memory firing log.
#[derive(Debug, Default, Clone)]
pub struct MemoryLog {
    fired: HashMap<(String, String), f64>,
}

impl MemoryLog {
    /// Records a firing at `now`.
    pub fn record(&mut self, rule_id: &str, scope_key: &str, now: f64) {
        self.fired.insert((rule_id.to_string(), scope_key.to_string()), now);
    }
    /// Records every firing of an outcome at `now`.
    pub fn record_outcome(&mut self, outcome: &Outcome, now: f64) {
        for f in &outcome.firings {
            self.record(&f.rule_id, &f.scope_key, now);
        }
    }
}

impl FiringLog for MemoryLog {
    fn last_fired(&self, rule_id: &str, scope_key: &str) -> Option<f64> {
        self.fired.get(&(rule_id.to_string(), scope_key.to_string())).copied()
    }
    fn fired_ever(&self, rule_id: &str, scope_key: &str) -> bool {
        self.fired.contains_key(&(rule_id.to_string(), scope_key.to_string()))
    }
}

fn edit_of(a: &Action) -> Option<(&'static str, Value)> {
    Some(match a {
        Action::SwitchModel { to } => ("model", json!(to)),
        Action::CapMaxTokens { max } => ("max_tokens", json!(max)),
        Action::SetEffort { effort } => ("effort", json!(effort)),
        Action::DisableThinking {} => ("thinking", json!({"type": "disabled"})),
        Action::AddNote { text } => ("messages.last_user", json!(text)),
        Action::CompressMore { level } => ("compress_level", json!(level)),
        _ => return None,
    })
}

/// Resolves matched rules: skips those on cooldown/once, orders by priority (ties by id), lets a
/// block win over every edit, and lets the higher priority win when two rules change one field.
pub fn resolve(matches: Vec<Match>, log: &dyn FiringLog, now: f64) -> Outcome {
    let mut live: Vec<Match> = matches
        .into_iter()
        .filter(|m| {
            let r = &m.rule;
            if r.once && log.fired_ever(&r.id, &m.scope_key) {
                return false;
            }
            if r.cooldown_s > 0 {
                if let Some(t) = log.last_fired(&r.id, &m.scope_key) {
                    if now - t < f64::from(r.cooldown_s) {
                        return false;
                    }
                }
            }
            true
        })
        .collect();
    live.sort_by(|a, b| b.rule.priority.cmp(&a.rule.priority).then_with(|| a.rule.id.cmp(&b.rule.id)));

    let mut out = Outcome::default();
    let blocker = live.iter().position(|m| m.rule.mode == Mode::Enforce && m.rule.then.iter().any(Action::is_block));
    let mut claimed: HashSet<&'static str> = HashSet::new();

    for (idx, m) in live.iter().enumerate() {
        let r = &m.rule;
        let mut per_action: Vec<String> = Vec::with_capacity(r.then.len());
        for (ai, a) in r.then.iter().enumerate() {
            if r.mode == Mode::Shadow {
                per_action.push("shadow".into());
            } else if let Some((field, value)) = edit_of(a) {
                let lost = blocker.is_some() || !claimed.insert(field);
                let oc = if lost { "overridden" } else { "done" };
                out.edits.push(Edit {
                    action: a.name().to_string(),
                    field: field.to_string(),
                    value,
                    rule_id: r.id.clone(),
                    outcome: oc.to_string(),
                    action_index: ai,
                    op: None,
                });
                per_action.push(oc.into());
            } else if blocker.is_some() && a.is_throttle() {
                per_action.push("overridden".into());
            } else {
                if !matches!(a, Action::Block { .. }) {
                    out.actions.push(HostAction { action: a.name().to_string(), params: a.params(), rule_id: r.id.clone() });
                }
                per_action.push("done".into());
            }
        }
        let outcome = if r.mode == Mode::Shadow {
            "shadow"
        } else if !per_action.is_empty() && per_action.iter().all(|o| o == "overridden") {
            "overridden"
        } else {
            "done"
        };
        let firing = Firing {
            rule_id: r.id.clone(),
            rule_version: r.version,
            rule_digest: None,
            mode: r.mode,
            trigger: r.on,
            scope_key: m.scope_key.clone(),
            matched: m.matched.clone(),
            actions: r.then.clone(),
            action_outcomes: per_action,
            outcome: outcome.to_string(),
        };
        if blocker == Some(idx) {
            out.block = Some(firing.clone());
        }
        out.firings.push(firing);
    }
    out
}
