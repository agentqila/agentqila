//! `RuleEngine`: the stateful rule engine. It ports the runaway guard (`guard.py`: `RunawayGuard.check`,
//! `record_usage`, `note_tool_call`, `note_result`, `apply_snapshot`, `status`, `active_conversations`) and runs the
//! user rules on the same state.
//!
//! One mutex guards everything; no I/O; time is always passed in. Every table is bounded by `max_tracked`.
use crate::builtin::{self, kind, message, GUARD_PAGE, KINDS, PREFIX};
use crate::cache::{advice_for, cache_ttl, predict, Divergence, Fingerprint, JsonView, Key, Kind, CAUSE_EXPIRED, CAUSE_RESTORED_MISS};
use crate::condition::{eval, metrics_used, MetricSource};
use crate::cost::{wrote_5m, Prices, UsageRow};
use crate::edit::{self, EditFacts};
use crate::outcome::{resolve, Edit, Finding, Firing, FiringLog, GuardEvent, GuardView, HostAction, Match, Outcome};
use crate::pyfmt::{fixed, g, py_round, thousands};
use crate::repeat::{self, Repeat, Step};
use crate::rule::{Action, Mode, Over, Rule, Scope, Trigger};
use crate::state::{day_of, Conv, Counters, Day, Lru, PendingMiss, Run, Ttl};
use crate::throttle::{self, SlotPoll, Throttle, ThrottleNote, ThrottleView, Waiter};
use crate::validate::{self, RuleError};
use serde::Serialize;
use serde_json::{json, Map, Number, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Mutex, OnceLock};

/// What the compiler saw in a request, as content-free counts (C3 R3 CT27, CT28): the rule facts
/// `request.context_items_<kind>`, `request.context_tokens_<kind>` and `request.tool_outputs_ungranted`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ContextFacts {
    /// Per context kind: (items, estimated tokens). A kind not listed counts 0.
    pub kinds: BTreeMap<String, (u64, u64)>,
    /// Tool outputs whose tool is not granted to the workspace (recorded `tool_output_ungranted`).
    pub tool_outputs_ungranted: u64,
    /// Binary documents (base64 PDFs and the like) in the request, counted and never changed (CT27).
    pub document_binary: u64,
    /// The Responses facts (C3 R4 RA10, RA14): the request relies on state the provider holds.
    pub server_history: bool,
    /// `item_reference` items in the request.
    pub item_references: u64,
    /// The request names a stored prompt template.
    pub stored_prompt: bool,
    /// The provider stores the response (`store` is not `false`). Only a Responses request sets it.
    pub response_stored: bool,
    /// Unknown top-level fields of a Responses request.
    pub responses_unknown_fields: u64,
    /// Built-in tool calls per tool in a Responses request (RA35; tools never called are absent).
    pub builtin_calls: BTreeMap<String, u64>,
    /// An `mcp` tool of the request carries `authorization` or headers (RA31); the values are never read.
    pub mcp_authorization_present: bool,
    /// `mcp` tools of the request that are not routes of a CC MCP gateway (RA31).
    pub mcp_server_ungoverned: u64,
}

impl ContextFacts {
    /// Reads `{"kinds": {"<kind>": {"items": n, "tokens": n}}, "tool_outputs_ungranted": n}` (the shape
    /// `compress_body` answers, plus the ungranted count). Not valid JSON or not an object: `None`.
    pub fn from_json(text: &str) -> Option<ContextFacts> {
        let v: Value = serde_json::from_str(text).ok()?;
        Self::from_value(&v)
    }

    /// [`ContextFacts::from_json`] over a parsed value.
    pub fn from_value(v: &Value) -> Option<ContextFacts> {
        let o = v.as_object()?;
        let mut f = ContextFacts { tool_outputs_ungranted: o.get("tool_outputs_ungranted").and_then(Value::as_u64).unwrap_or(0), document_binary: o.get("document_binary").and_then(Value::as_u64).unwrap_or(0), server_history: o.get("server_history").and_then(Value::as_bool).unwrap_or(false), item_references: o.get("item_references").and_then(Value::as_u64).unwrap_or(0), stored_prompt: o.get("stored_prompt").and_then(Value::as_bool).unwrap_or(false), response_stored: o.get("response_stored").and_then(Value::as_bool).unwrap_or(false), responses_unknown_fields: o.get("responses_unknown_fields").and_then(Value::as_u64).unwrap_or(0), mcp_authorization_present: o.get("mcp_authorization_present").and_then(Value::as_bool).unwrap_or(false), mcp_server_ungoverned: o.get("mcp_server_ungoverned").and_then(Value::as_u64).unwrap_or(0), ..Default::default() };
        if let Some(calls) = o.get("builtin_calls").and_then(Value::as_object) {
            for (k, c) in calls {
                f.builtin_calls.insert(k.clone(), c.as_u64().unwrap_or(0));
            }
        }
        if let Some(kinds) = o.get("kinds").and_then(Value::as_object) {
            for (k, c) in kinds {
                f.kinds.insert(k.clone(), (c.get("items").and_then(Value::as_u64).unwrap_or(0), c.get("tokens").and_then(Value::as_u64).unwrap_or(0)));
            }
        }
        Some(f)
    }

    fn get(&self, tail: &str) -> Option<Value> {
        if tail == "tool_outputs_ungranted" {
            return Some(json!(self.tool_outputs_ungranted));
        }
        if tail == "document_binary" {
            return Some(json!(self.document_binary));
        }
        match tail {
            "server_history" => return Some(json!(self.server_history)),
            "item_references" => return Some(json!(self.item_references)),
            "stored_prompt" => return Some(json!(self.stored_prompt)),
            "response_stored" => return Some(json!(self.response_stored)),
            "responses_unknown_fields" => return Some(json!(self.responses_unknown_fields)),
            "mcp_authorization_present" => return Some(json!(self.mcp_authorization_present)),
            "mcp_server_ungoverned" => return Some(json!(self.mcp_server_ungoverned)),
            _ => {}
        }
        if let Some(tool) = tail.strip_prefix("builtin_calls_") {
            return Some(json!(self.builtin_calls.get(tool).copied().unwrap_or(0)));
        }
        if let Some(kind) = tail.strip_prefix("context_items_") {
            return Some(json!(self.kinds.get(kind).map_or(0, |c| c.0)));
        }
        if let Some(kind) = tail.strip_prefix("context_tokens_") {
            return Some(json!(self.kinds.get(kind).map_or(0, |c| c.1)));
        }
        None
    }
}

/// One request about to be forwarded.
#[derive(Debug, Clone, Default)]
pub struct RequestCtx {
    /// Run id.
    pub run_id: String,
    /// Root run id (empty = the run is a root).
    pub root_run_id: String,
    /// Turn number of the request.
    pub turn_seq: i64,
    /// Conversation key within the run.
    pub conv: String,
    /// The run's workspace ("" in local mode): keys the restored view with the conversation (CR17).
    pub workspace: String,
    /// Model.
    pub model: String,
    /// Client name (`claude_code`, ...).
    pub client: String,
    /// Subagent type, when known.
    pub subagent_type: String,
    /// Bytes of the body sent upstream.
    pub body_bytes: i64,
    /// Request id.
    pub request_id: String,
    /// Subagent runs: the parent's tool call that spawned it.
    pub tool_use_id: String,
    /// Now (epoch seconds).
    pub now: f64,
    /// The request starts a turn (its last message is a human prompt). `switch_model` and `add_note` only act on
    /// such requests; the proxy passes "a new turn was placed" (false on a retried prompt; for a subagent, its first
    /// request only).
    pub starts_turn: bool,
    /// The request's fingerprint as sent upstream (`None`: no cache prediction).
    pub fingerprint: Option<Fingerprint>,
    /// The workspace quota input as JSON text (`builtin::QuotaInput`: workspace, facts, limits, streaming); `None`:
    /// no quota applies (local mode, an unattributed request, a workspace without quotas). An input that does not
    /// parse is reported as `guard.quota.state = "error"` (the host applies the org's `cost_rules_fail`).
    pub quota: Option<String>,
    /// The compiler's kind facts for this request; `None`: the host has none (the context metrics are then absent).
    pub context: Option<ContextFacts>,
}

/// One response's usage.
#[derive(Debug, Clone, Default)]
pub struct UsageCtx {
    /// Run id.
    pub run_id: String,
    /// Root run id (empty = the run is a root).
    pub root_run_id: String,
    /// Model.
    pub model: String,
    /// Client name.
    pub client: String,
    /// Conversation key; `None` when the request's check did not run (spend only, no cache state).
    pub conv: Option<String>,
    /// The run's workspace ("" in local mode): keys the restored view with the conversation (CR17).
    pub workspace: String,
    /// The provider's usage object.
    pub usage: Value,
    /// Bytes of the request sent upstream.
    pub body_bytes: i64,
    /// When the request's check ran (`Outcome.guard.at`); `None`/0 = now.
    pub guard_at: Option<f64>,
    /// The request's fingerprint (committed as the conversation's cache state).
    pub fingerprint: Option<Fingerprint>,
    /// Request id.
    pub request_id: String,
    /// Now (epoch seconds).
    pub now: f64,
    /// The usage object's family when the host knows it (RA32); `None`: detected by shape.
    pub family: Option<cc_shape::Family>,
}

/// What `load_rules` installed.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Summary {
    /// Rules in the active set.
    pub total: usize,
    /// Built-in rules.
    pub builtin: usize,
    /// User rules.
    pub user: usize,
    /// Enabled rules.
    pub enabled: usize,
    /// Rules in shadow mode.
    pub shadow: usize,
}

fn default_builtins() -> &'static Vec<Rule> {
    static B: OnceLock<Vec<Rule>> = OnceLock::new();
    B.get_or_init(|| {
        let json = builtin::rules_from_limits("{}").expect("default limits convert");
        let mut rules = validate::load(&json).expect("built-in rules are valid").rules;
        rules.extend(crate::moderation::default_rules());
        rules.push(builtin::quota_rule());
        rules
    })
}

fn tix(t: Trigger) -> usize {
    match t {
        Trigger::BeforeRequest => 0,
        Trigger::AfterResponse => 1,
        Trigger::ToolCall => 2,
        Trigger::ToolResult => 3,
        Trigger::Tick => 4,
    }
}

#[derive(Default)]
struct RuleIndex {
    rules: Vec<Rule>,
    by_id: HashMap<String, usize>,
    by_trigger: [Vec<usize>; 5],
    shadow: HashSet<String>,
    warn: [Option<(usize, f64)>; 7],
    block: [Option<(usize, f64)>; 7],
    stopped: Option<usize>,
    /// `builtin.workspace_quota`.
    quota: Option<usize>,
    /// An enforced user rule limits concurrent subagent requests: in-flight subagent requests are counted.
    concurrency: bool,
}

impl RuleIndex {
    fn new(rules: Vec<Rule>) -> RuleIndex {
        let mut ix = RuleIndex::default();
        for (i, r) in rules.iter().enumerate() {
            ix.by_id.insert(r.id.clone(), i);
            if r.mode == Mode::Shadow {
                ix.shadow.insert(r.id.clone());
            }
            if r.builtin {
                if r.id == builtin::STOPPED_ID {
                    ix.stopped = Some(i);
                } else if r.id == builtin::QUOTA_ID {
                    ix.quota = Some(i);
                } else if let Some((k, is_block)) = builtin::parse_id(&r.id) {
                    if let Some(t) = builtin::threshold(r, k) {
                        if is_block {
                            ix.block[k] = Some((i, t));
                        } else {
                            ix.warn[k] = Some((i, t));
                        }
                    }
                }
            } else if r.enabled {
                ix.by_trigger[tix(r.on)].push(i);
                if r.mode == Mode::Enforce && r.then.iter().any(|a| matches!(a, Action::MaxConcurrentSubagents { .. })) {
                    ix.concurrency = true;
                }
            }
        }
        ix.rules = rules;
        ix
    }
}

/// What `before_request` reads from the request body (`request.max_tokens`, `request.tools_count`, and what edits
/// need to plan their changes).
struct BodyShape {
    max_tokens: Option<f64>,
    /// `None` when the body is not an object.
    tools: Option<f64>,
    facts: EditFacts,
}

/// Who an event is about, for rule filters.
#[derive(Default, Clone)]
struct Who {
    client: String,
    model: String,
    subagent_type: String,
}

fn filters_match(r: &Rule, w: &Who) -> bool {
    let ok = |list: &Vec<String>, v: &str| list.is_empty() || list.iter().any(|x| x == v);
    ok(&r.filters.client, &w.client) && ok(&r.filters.model, &w.model) && ok(&r.filters.subagent_type, &w.subagent_type)
}

// ---------------------------------------------------------------- metrics

fn num(x: f64) -> Option<Value> {
    Number::from_f64(x).map(Value::Number)
}

#[derive(Default, Clone)]
struct ScopeM {
    cost: f64,
    turns: f64,
    requests: f64,
    subagents: f64,
    cache_misses: f64,
    retries: f64,
    duration: f64,
    idle: f64,
    rpm: f64,
    cph: f64,
}

impl ScopeM {
    fn of(c: &Counters, cost: f64, turns: f64, now: f64) -> ScopeM {
        let duration = if c.first_at > 0.0 { (now - c.first_at).max(0.0) } else { 0.0 };
        let idle = if c.last_at > 0.0 { (now - c.last_at).max(0.0) } else { 0.0 };
        ScopeM {
            cost,
            turns,
            requests: c.requests as f64,
            subagents: c.subagents as f64,
            cache_misses: c.cache_misses as f64,
            retries: c.retries as f64,
            duration,
            idle,
            rpm: c.per_min(now) as f64,
            cph: cost / (duration / 3600.0).max(1.0 / 60.0),
        }
    }
    fn get(&self, m: &str) -> Option<Value> {
        num(match m {
            "cost_usd" => self.cost,
            "turns" => self.turns,
            "requests" => self.requests,
            "subagents" => self.subagents,
            "cache_misses" => self.cache_misses,
            "retries" => self.retries,
            "duration_s" => self.duration,
            "idle_s" => self.idle,
            "requests_per_min" => self.rpm,
            "cost_per_hour_usd" => self.cph,
            _ => return None,
        })
    }
}

#[derive(Default)]
struct ReqM {
    model: String,
    client: String,
    is_subagent: bool,
    tokens: f64,
    est: f64,
    max_tokens: Option<f64>,
    tools: Option<f64>,
    /// (hit predicted, predicted loss, cause)
    cache: Option<(bool, f64, String)>,
    stopped: Option<bool>,
    context: Option<ContextFacts>,
    /// Indirect-injection hits withheld from this run's replies so far (RA29).
    injections: f64,
}

#[derive(Default)]
struct ToolM {
    name: Option<String>,
    loop_repeats: Option<f64>,
    errors: Option<f64>,
    duration: Option<f64>,
}

#[derive(Default)]
struct Metrics {
    req: Option<ReqM>,
    session: Option<ScopeM>,
    subagent: Option<ScopeM>,
    day: Option<ScopeM>,
    global: Option<ScopeM>,
    tool: Option<ToolM>,
}

impl MetricSource for Metrics {
    fn get(&self, metric: &str) -> Option<Value> {
        let (head, tail) = metric.split_once('.')?;
        match head {
            "request" => {
                let r = self.req.as_ref()?;
                match tail {
                    "model" => Some(json!(r.model)),
                    "client" => Some(json!(r.client)),
                    "is_subagent" => Some(json!(r.is_subagent)),
                    "input_tokens_est" => num(r.tokens),
                    "est_cost_usd" => num(r.est),
                    "max_tokens" => r.max_tokens.and_then(num),
                    "tools_count" => r.tools.and_then(num),
                    "cache_hit_predicted" => r.cache.as_ref().map(|c| json!(c.0)),
                    "cache_loss_usd" => r.cache.as_ref().and_then(|c| num(c.1)),
                    "cache_loss_cause" => r.cache.as_ref().map(|c| json!(c.2)),
                    "stopped" => r.stopped.map(|s| json!(s)),
                    "indirect_injection" => num(r.injections),
                    other => r.context.as_ref()?.get(other),
                }
            }
            "session" => self.session.as_ref()?.get(tail),
            "subagent" => self.subagent.as_ref()?.get(tail),
            "day" => self.day.as_ref()?.get(tail),
            "global" => self.global.as_ref()?.get(tail),
            "tool" => {
                let t = self.tool.as_ref()?;
                match tail {
                    "name" => t.name.as_ref().map(|n| json!(n)),
                    "loop_repeats" => t.loop_repeats.and_then(num),
                    "consecutive_errors" => t.errors.and_then(num),
                    "duration_s" => t.duration.and_then(num),
                    _ => None,
                }
            }
            _ => None,
        }
    }
}

fn matched_values(r: &Rule, m: &Metrics) -> Map<String, Value> {
    metrics_used(&r.when).into_iter().filter_map(|k| m.get(k).map(|v| (k.to_string(), v))).collect()
}

struct LogView<'a> {
    log: &'a Lru<(String, String, bool), f64>,
    shadow: &'a HashSet<String>,
}

impl FiringLog for LogView<'_> {
    fn last_fired(&self, rule_id: &str, scope_key: &str) -> Option<f64> {
        let s = self.shadow.contains(rule_id);
        self.log.get(&(rule_id.to_string(), scope_key.to_string(), s)).copied()
    }
    fn fired_ever(&self, rule_id: &str, scope_key: &str) -> bool {
        self.last_fired(rule_id, scope_key).is_some()
    }
}

// ---------------------------------------------------------------- cache prediction

enum Pred {
    NoFp,
    First,
    Restored { gap: f64, ttl: i64 },
    Hit { prefix: i64, gap: f64, ttl: i64 },
    /// `prefix`: the previous cached prefix; `tokens`: the part of it predicted to be written again.
    Miss { cause: String, usd: f64, prefix: i64, tokens: i64, divergence: Option<Divergence>, at: f64, ttl: i64 },
}


/// Where a finding came from (what to record when it becomes an event).
#[derive(Clone)]
enum Origin {
    /// A built-in rule: (rule index, scope key, metric, value).
    Builtin(usize, String, &'static str, f64),
    /// A user rule (its firing is already in the outcome).
    User,
}

struct F {
    f: Finding,
    origin: Origin,
}

fn finding(kind: &str, action: &str, message: String, usd: f64, key: String) -> Finding {
    Finding { kind: kind.to_string(), action: action.to_string(), message, usd, key }
}

fn display(r: &Rule) -> &str {
    if r.name.trim().is_empty() {
        &r.id
    } else {
        &r.name
    }
}

fn user_message(r: &Rule, a: &Action) -> String {
    let how = format!("change or turn off the rule on {GUARD_PAGE}");
    match a {
        Action::Warn { message: m } => {
            message(m.as_deref().filter(|s| !s.is_empty()).unwrap_or(&format!("rule '{}' matched", display(r))), &how)
        }
        Action::StopSession { .. } => message(
            &format!("rule '{}' stopped this session", display(r)),
            "resume it on its run page (Guard strip → Resume) to continue",
        ),
        Action::Block { message: m } => message(
            m.as_deref().filter(|s| !s.is_empty()).unwrap_or(&format!("rule '{}' blocked this request", display(r))),
            &how,
        ),
        _ => message(&format!("rule '{}' matched", display(r)), &how),
    }
}

/// The finding message of a throttle rule whose wait budget is spent.
fn throttle_message(r: &Rule, a: &Action) -> String {
    let how = format!("change or turn off the rule on {GUARD_PAGE}");
    let (reason, over) = match a {
        Action::RateLimit { per_min, max_wait_s, over } => (
            format!(
                "rule '{}' allows {per_min} requests per minute and this request would wait more than {} s",
                display(r),
                (*max_wait_s).min(60)
            ),
            *over,
        ),
        Action::MaxConcurrentSubagents { n, max_wait_s, over } => (
            format!(
                "rule '{}' allows {n} subagent requests at once and no slot freed within {} s",
                display(r),
                (*max_wait_s).min(60)
            ),
            *over,
        ),
        _ => (format!("rule '{}' matched", display(r)), Over::Warn),
    };
    match over {
        Over::Warn => message(&format!("{reason}; forwarded without waiting longer"), &how),
        Over::Block => message(&reason, &how),
    }
}

/// The sticky edits of a run's current turn, and which requests they belong to.
#[derive(Debug, Clone)]
struct TurnEdits {
    /// The turn whose start made them.
    turn: i64,
    /// The conversation of the turn start (side requests in other conversations are left alone).
    conv: String,
    /// The model the client sent at the turn start (a request naming another model is the client's own choice).
    client_model: String,
    edits: Vec<Edit>,
}

impl Inner {
    /// Drops a run's sticky edits when they belong to `turn`.
    fn drop_sticky(&mut self, run_id: &str, turn: i64) {
        if self.sticky.get(run_id).is_some_and(|t| t.turn == turn) {
            self.sticky.remove(run_id);
        }
    }
}

/// The subagent slot decision of one request.
enum SlotPlan {
    /// Count the request in flight.
    Take,
    /// Queue it; the host polls.
    Queue(Waiter),
}

/// Throttle work planned before the reported block is known, carried out only when the request is not blocked.
#[derive(Default)]
struct ThrottlePlan {
    view: ThrottleView,
    /// (rule id, scope key, send time) admitted by rate windows.
    commits: Vec<(String, String, f64)>,
    slot: Option<SlotPlan>,
    /// (firing index, action index, outcome)
    outcomes: Vec<(usize, usize, String)>,
}

/// Marks an outcome's request edits and throttles as overridden by a block.
fn override_for_block(out: &mut Outcome) {
    for e in &mut out.edits {
        e.outcome = "overridden".into();
    }
    out.actions.retain(|h| !matches!(h.action.as_str(), "delay" | "rate_limit" | "max_concurrent_subagents"));
    for f in &mut out.firings {
        if f.mode == Mode::Shadow {
            continue;
        }
        for (a, oc) in f.actions.iter().zip(f.action_outcomes.iter_mut()) {
            if (a.changes_request() || a.is_throttle()) && oc == "done" {
                *oc = "overridden".into();
            }
        }
        if !f.action_outcomes.is_empty() && f.action_outcomes.iter().all(|o| o == "overridden") {
            f.outcome = "overridden".into();
        }
    }
}

/// A fingerprint with its model replaced (the request as it will be sent after a model switch).
fn with_model(fp: Option<&Fingerprint>, model: Option<&str>) -> Option<Fingerprint> {
    let mut fp = fp.cloned()?;
    if let Some(m) = model {
        fp.model = m.to_string();
    }
    Some(fp)
}

/// Whether an action outcome means the action took effect (or will: a wait, a queued slot).
fn acted(oc: &str) -> bool {
    !(oc == "overridden" || oc == "shadow" || oc.starts_with("skipped") || oc.starts_with("failed"))
}

fn over_name(over: Over) -> &'static str {
    match over {
        Over::Warn => "warn",
        Over::Block => "block",
    }
}

/// The finding of a throttle whose wait budget is spent (its `over`: warn or block).
fn throttle_finding(r: &Rule, a: &Action, scope_key: &str, over: Over, now: f64) -> F {
    let key = format!("{}:{scope_key}:throttle:{}", r.id, fixed(now, 3));
    F { f: finding(&r.id, over_name(over), throttle_message(r, a), 0.0, key), origin: Origin::User }
}

fn pending_key(scope: Scope, key: &str) -> String {
    format!("{}:{key}", scope.as_str())
}

/// The turn a firing belongs to: (root run id, the root's turn). `None`: no turn known (a tick outside a session).
type TurnRef<'a> = Option<(&'a str, i64)>;

/// A repeat decision for one match: fire or hold back, and the crossing level the value reached (-1: none).
#[derive(Debug, Clone, Copy)]
struct Gate {
    fire: bool,
    level: i64,
}

/// The watched (metric, threshold) of a rule and the value of that metric.
fn watched_value(r: &Rule, value: impl Fn(&str) -> Option<Value>) -> (Option<&str>, Option<f64>, Option<f64>) {
    match repeat::watched(&r.when) {
        Some((m, t)) => (Some(m), t, value(m).and_then(|v| v.as_f64())),
        None => (None, None, None),
    }
}

/// A crossing's state: (watched metric, threshold, step, highest level warned about).
type Crossed = (String, f64, Step, i64);

/// The metric a rule's crossing watches (empty: none).
fn watched_metric(r: &Rule) -> String {
    repeat::watched(&r.when).map(|(m, _)| m.to_string()).unwrap_or_default()
}

/// What remains of a rule while `repeat` holds it back: its exempt actions (`audit`), if it has any.
fn held_rule(r: &Rule) -> Option<Rule> {
    if !r.then.iter().any(repeat::exempt) {
        return None;
    }
    let mut h = r.clone();
    h.then.retain(repeat::exempt);
    Some(h)
}

/// The outcome of an action `repeat` held back.
pub const HELD: &str = "held: repeat";

/// A firing that only ran its exempt actions while the rest was held back (it starts no cooldown or repeat level).
fn is_held(f: &Firing) -> bool {
    f.action_outcomes.iter().any(|o| o == HELD)
}

/// Puts a held rule's full action list back on its firings: the exempt actions with their outcome, the others `held:
/// repeat`.
fn expand_held(out: &mut Outcome, held: &[(Rule, String)]) {
    for f in &mut out.firings {
        let Some((r, _)) = held.iter().find(|(r, k)| r.id == f.rule_id && *k == f.scope_key) else { continue };
        let mut done = f.action_outcomes.iter().cloned();
        f.action_outcomes = r.then.iter().map(|a| if repeat::exempt(a) { done.next().unwrap_or_default() } else { HELD.into() }).collect();
        f.actions = r.then.clone();
    }
}

/// The `turn_fired` key: request-scoped rules count turns per root (each request is its own scope instance).
fn repeat_turn_key(r: &Rule, scope_key: &str, root: &str, shadow: bool) -> (String, String, String, bool) {
    let sk = if r.scope == Scope::Request { "" } else { scope_key };
    (r.id.clone(), root.to_string(), sk.to_string(), shadow)
}

/// What a user rule's warn message adds about its repeat (`will warn again at $40.00`).
fn user_note(r: &Rule, matched: &Map<String, Value>) -> Option<String> {
    let rep = repeat::effective(r);
    if rep == Repeat::EveryRequest {
        return None;
    }
    let (m, t, x) = watched_value(r, |k| matched.get(k).cloned());
    let level = match (rep, t, x) {
        (Repeat::Crossing(step), Some(t), Some(x)) => step.level_of(t, x),
        _ => 0,
    };
    match (rep, m, t) {
        (Repeat::Crossing(_), Some(m), Some(t)) => repeat::note(rep, m, t, level),
        (Repeat::Crossing(_), _, _) => None,
        _ => repeat::note(rep, "", 0.0, 0),
    }
}

// ---------------------------------------------------------------- state

struct Inner {
    ix: RuleIndex,
    revision_key: Option<[u8; 32]>,
    revision_refs: HashMap<String, String>,
    prices: Prices,
    stops: HashSet<String>,
    /// Per-root spend caps (C3 R4 AG20): root run id -> USD. A root at or over its cap is blocked
    /// (`task_spend_usd`) whatever the configured limits say: the cap is the budget a task was accepted with.
    root_caps: Lru<String, f64>,
    day_offset: i64,
    runs: Lru<String, Run>,
    /// Conversation cache state by (workspace, run id, conversation key): "" is local mode (C3 R3 SO24).
    convs: Lru<(String, String, String), Conv>,
    emitted: Lru<String, ()>,
    released: Lru<String, ()>,
    counts: Lru<String, [u64; 2]>,
    spawns: Lru<String, String>,
    expiry_warned: Lru<String, f64>,
    firings: Lru<(String, String, bool), f64>,
    pending_blocks: Lru<String, Firing>,
    throttle: Throttle,
    /// Turn-sticky edits: run id → the switch_model / set_effort / disable_thinking edits done at its current turn's
    /// turn's start, re-applied to every later request of the turn (tool loop, retries).
    sticky: Lru<String, TurnEdits>,
    /// `repeat` crossing: (rule id, scope key, shadow) -> (watched metric, threshold, step, highest level warned about).
    crossed: Lru<(String, String, bool), Crossed>,
    /// `repeat` turns: (rule id, root run id, scope key — empty for request scope, shadow) -> turn it last fired in.
    turn_fired: Lru<(String, String, String, bool), i64>,
    day: Day,
    global: Counters,
    global_cost: f64,
    /// Conversations restored from the compile checkpoint after a restart (CR17), by (workspace, conversation key),
    /// never the conversation alone, until their first response: when their last call was, whether they use the
    /// 1-hour cache, and their model. No digests.
    restored: Lru<(String, String), Restored>,
    /// Restored conversations whose first response read the cache / missed it anyway.
    restored_hits: u64,
    restored_misses: u64,
    last_restored_miss: Option<String>,
}

/// A conversation the compile checkpoint restored (CR17).
struct Restored {
    at: f64,
    uses_1h: bool,
    model: String,
}

/// The compile checkpoint's health for the restart guard (CR17): open and without errors, and how long ago its last
/// successful flush was.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CheckpointHealth {
    /// On, with no open or flush error.
    pub healthy: bool,
    /// Seconds since the last successful flush (`None`: never).
    pub flushed_age_s: Option<f64>,
}

/// A restart loses no provider cache when the checkpoint is healthy and flushed at most this long ago (s).
pub const CHECKPOINT_FRESH_S: f64 = 2.0;

impl CheckpointHealth {
    /// `recoverable`, `stale` (healthy, but not flushed within [`CHECKPOINT_FRESH_S`]) or `unhealthy`.
    pub fn state(&self) -> &'static str {
        if !self.healthy {
            "unhealthy"
        } else if self.flushed_age_s.is_some_and(|a| (0.0..=CHECKPOINT_FRESH_S).contains(&a)) {
            "recoverable"
        } else {
            "stale"
        }
    }
}

/// The rule engine (Send + Sync).
pub struct RuleEngine {
    inner: Mutex<Inner>,
}

impl RuleEngine {
    /// A new engine with the default built-in rules; every table holds at most `max_tracked` entries.
    pub fn new(max_tracked: usize) -> RuleEngine {
        let max = max_tracked.max(1);
        RuleEngine {
            inner: Mutex::new(Inner {
                ix: RuleIndex::new(default_builtins().clone()),
                revision_key: None,
                revision_refs: HashMap::new(),
                prices: Prices::default(),
                stops: HashSet::new(),
                root_caps: Lru::new(max),
                day_offset: 0,
                runs: Lru::new(max),
                convs: Lru::new(max),
                emitted: Lru::new(max),
                released: Lru::new(max),
                counts: Lru::new(max),
                spawns: Lru::new(max),
                expiry_warned: Lru::new(max),
                firings: Lru::new(max),
                pending_blocks: Lru::new(max),
                throttle: Throttle::new(max),
                sticky: Lru::new(max),
                crossed: Lru::new(max),
                turn_fired: Lru::new(max),
                day: Day::default(),
                global: Counters::default(),
                global_cost: 0.0,
                restored: Lru::new(max),
                restored_hits: 0,
                restored_misses: 0,
                last_restored_miss: None,
            }),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Validates and installs a rule set (array or `{"rules": [...]}`). Built-in rules are always present; a rule
    /// with a built-in id replaces that built-in. On any error nothing changes and every error is returned.
    pub fn load_rules(&self, json: &str) -> Result<Summary, Vec<RuleError>> {
        let set = validate::load(json)?;
        let errs: Vec<RuleError> = set.rules.iter().filter(|r| r.builtin).flat_map(builtin::check).collect();
        if !errs.is_empty() {
            return Err(errs);
        }
        let mut stored: HashMap<&str, &Rule> = set.rules.iter().filter(|r| r.builtin).map(|r| (r.id.as_str(), r)).collect();
        let mut rules: Vec<Rule> =
            default_builtins().iter().map(|d| stored.remove(d.id.as_str()).cloned().unwrap_or_else(|| d.clone())).collect();
        rules.extend(set.rules.iter().filter(|r| !r.builtin).cloned());
        let summary = Summary {
            total: rules.len(),
            builtin: rules.iter().filter(|r| r.builtin).count(),
            user: rules.iter().filter(|r| !r.builtin).count(),
            enabled: rules.iter().filter(|r| r.enabled).count(),
            shadow: rules.iter().filter(|r| r.mode == Mode::Shadow).count(),
        };
        let mut inner = self.lock();
        inner.ix = RuleIndex::new(rules);
        inner.refresh_revision_refs();
        Ok(summary)
    }

    /// The active rule set (built-ins first, then user rules in load order).
    pub fn rules(&self) -> Vec<Rule> {
        self.lock().ix.rules.clone()
    }

    /// Enable exact keyed rule provenance. Keys remain in memory and are never serialized.
    pub fn set_revision_key(&self, key: [u8; 32]) {
        let mut inner = self.lock();
        inner.revision_key = Some(key);
        inner.refresh_revision_refs();
    }

    /// The content moderation plan of the active rules (see [`crate::moderation::plan`]).
    pub fn moderation_plan(&self) -> Vec<crate::moderation::CategoryPlan> {
        crate::moderation::plan(&self.lock().ix.rules)
    }

    /// [`crate::moderation::decide`] over the active rules, as JSON (`report_json` is a
    /// `cc_safety::moderation::Tally` report).
    pub fn moderation_decide(&self, report_json: &str, direction: &str, scope_key: &str) -> Result<String, String> {
        let counts = crate::moderation::parse_report(report_json)?;
        let inner = self.lock();
        let plan = crate::moderation::plan(&inner.ix.rules);
        let mut d = crate::moderation::decide(&plan, &counts, direction, scope_key);
        for firing in &mut d.firings { inner.stamp_firing(firing); }
        serde_json::to_string(&d).map_err(|e| e.to_string())
    }

    /// `{"redact": [...], "block": [...]}`: the enforced moderation categories a streamed reply acts on.
    pub fn moderation_policy(&self) -> String {
        let (redact, block) = crate::moderation::policy(&self.moderation_plan());
        serde_json::json!({"redact": redact, "block": block}).to_string()
    }

    /// Installs the price table (see [`Prices::from_json`]).
    pub fn set_prices(&self, json: &str) -> Result<(), String> {
        let p = Prices::from_json(json)?;
        self.lock().prices = p;
        Ok(())
    }

    /// (5-minute, 1-hour) cache write prices of a model under the current table.
    pub fn cache_write_prices(&self, model: &str) -> (f64, f64) {
        self.lock().prices.get(model).cache_write_prices()
    }

    /// Replaces the stopped run ids.
    pub fn set_stops(&self, ids: Vec<String>) {
        self.lock().stops = ids.into_iter().collect();
    }

    /// A root run's spend cap (C3 R4 AG20: an A2A task run's `spend_usd`): every request whose root is `root_id` is
    /// blocked (`task_spend_usd`) once the root's family spend (recorded on any replica, plus this request's
    /// estimate) reaches `usd`. Independent of the configured limits (they cannot turn it off). A non-finite or
    /// non-positive `usd`, or an empty id, is ignored. Setting it again replaces the cap.
    pub fn set_root_cap(&self, root_id: &str, usd: f64) {
        if root_id.is_empty() || !usd.is_finite() || usd <= 0.0 {
            return;
        }
        self.lock().root_caps.put(root_id.to_string(), usd);
    }

    /// The local UTC offset (seconds east) used for day keys.
    pub fn set_day_offset(&self, seconds: i64) {
        self.lock().day_offset = seconds;
    }

    /// Pre-boot base of a root the engine already knows (applied once per root): its family's spend, its highest
    /// stored turn, and each run's own spend.
    pub fn set_base(&self, root_id: &str, family_cost: f64, turns: i64, runs: HashMap<String, f64>) {
        let mut st = self.lock();
        let Some(root) = st.runs.get_mut(root_id) else { return };
        if root.based {
            return;
        }
        root.base_family = family_cost;
        root.base_turns = turns;
        root.base_cost = runs.get(root_id).copied().unwrap_or(0.0);
        root.based = true;
        for (rid, cost) in &runs {
            if rid != root_id {
                if let Some(child) = st.runs.get_mut(rid.as_str()) {
                    child.base_cost = *cost;
                }
            }
        }
        if let Some(root) = st.runs.get_mut(root_id) {
            root.base_runs = runs;
        }
    }

    /// C3 R3 SO14: the spend and turns every replica recorded for a root active here (`family_recorded`: the root
    /// and its children; `runs`: per run), re-read every second. The recorded spend includes this replica's own
    /// flushed spend, which the engine already counts live, so each base becomes `recorded − own live spend now`:
    /// never above what other replicas (and earlier processes) spent, short by at most this replica's spend not yet
    /// recorded (the sink's flush interval). A base only grows (an older, higher base stays), turns are a floor
    /// (`max`). A root not based yet takes this as its base. Unknown roots are ignored.
    pub fn refresh_base(&self, root_id: &str, family_recorded: f64, turns: i64, runs: HashMap<String, f64>) {
        let mut st = self.lock();
        let Some(root) = st.runs.get_mut(root_id) else { return };
        let fin = |x: f64| if x.is_finite() { x.max(0.0) } else { 0.0 };
        root.base_family = root.base_family.max(fin(family_recorded - root.family));
        root.base_turns = root.base_turns.max(turns);
        if let Some(c) = runs.get(root_id) {
            root.base_cost = root.base_cost.max(fin(c - root.cost));
        }
        root.based = true;
        let mut unseen = Vec::new();
        for (rid, cost) in runs {
            if rid == root_id {
                continue;
            }
            match st.runs.get_mut(rid.as_str()) {
                Some(child) => child.base_cost = child.base_cost.max(fin(cost - child.cost)),
                // a child not seen here yet: all of its recorded spend is other replicas' (its base when it arrives)
                None => unseen.push((rid, fin(cost))),
            }
        }
        if let Some(root) = st.runs.get_mut(root_id) {
            for (rid, cost) in unseen {
                let e = root.base_runs.entry(rid).or_insert(0.0);
                *e = e.max(cost);
            }
        }
    }

    /// Root runs with a request here in the last `within_s` seconds (most recent first, at most `limit`): the
    /// roots whose bases [`RuleEngine::refresh_base`] keeps current across replicas.
    pub fn active_roots(&self, now: f64, within_s: f64, limit: usize) -> Vec<String> {
        let st = self.lock();
        let mut v: Vec<(f64, String)> = st
            .runs
            .iter()
            .filter(|(id, r)| &r.root == *id && !r.done && now - r.fam.last_at <= within_s)
            .map(|(id, r)| (r.fam.last_at, id.clone()))
            .collect();
        v.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
        v.into_iter().take(limit).map(|(_, id)| id).collect()
    }

    /// Spend of the current day recorded before this process started (applied once, current day only).
    pub fn set_day_base(&self, day_key: &str, cost: f64) {
        let mut st = self.lock();
        if day_key == st.day.key && !st.day.based {
            st.day.base = cost;
            st.day.based = true;
        }
    }

    /// Roots whose pre-boot base has not arrived yet (oldest first).
    pub fn roots_needing_base(&self, limit: usize) -> Vec<String> {
        let st = self.lock();
        st.runs.iter().filter(|(id, r)| &r.root == *id && !r.based).map(|(id, _)| id.clone()).take(limit).collect()
    }

    /// (day key, day start) when the current day's base has not arrived yet.
    pub fn day_needs_base(&self) -> Option<(String, f64)> {
        let st = self.lock();
        (!st.day.key.is_empty() && !st.day.based).then(|| (st.day.key.clone(), st.day.start))
    }

    /// Drops every conversation's cache state (offline replay of a proxy restart).
    pub fn forget_conversations(&self) {
        let mut st = self.lock();
        st.convs.clear();
        st.restored.clear();
    }

    /// Whether the tracked conversation `(run_id, conv)` writes the 1-hour cache (what a host saves for CR17).
    pub fn conversation_uses_1h(&self, run_id: &str, conv: &str) -> Option<bool> {
        self.conversation_uses_1h_in("", run_id, conv)
    }

    /// [`RuleEngine::conversation_uses_1h`] of the conversation in `workspace` ("" in local mode, SO24).
    pub fn conversation_uses_1h_in(&self, workspace: &str, run_id: &str, conv: &str) -> Option<bool> {
        self.lock().convs.get(&(workspace.to_string(), run_id.to_string(), conv.to_string())).map(|c| c.uses_1h())
    }

    /// Register a conversation the compile checkpoint restored after a restart (CR17): `last_at` its last call
    /// (epoch seconds), `uses_1h` whether it writes the 1-hour cache, `model` its model. Its first request's cache
    /// check then predicts warm within the TTL (the checkpoint resends the same bytes) instead of "first request since
    /// the proxy started"; a conversation this process already tracks in the same `workspace` is not touched (another
    /// workspace's run with the same conversation key is another conversation).
    pub fn restore_conversation(&self, workspace: &str, conv: &str, last_at: f64, uses_1h: bool, model: &str) {
        if conv.is_empty() || !last_at.is_finite() {
            return;
        }
        let mut st = self.lock();
        if st.convs.iter().any(|((w, _, c), _)| c == conv && w == workspace) {
            return;
        }
        st.restored.put((workspace.to_string(), conv.to_string()), Restored { at: last_at, uses_1h, model: model.to_string() });
    }

    /// Entries per table (diagnostics, bound tests).
    pub fn table_sizes(&self) -> BTreeMap<&'static str, usize> {
        let st = self.lock();
        let mut m = BTreeMap::new();
        m.insert("runs", st.runs.len());
        m.insert("convs", st.convs.len());
        m.insert("emitted", st.emitted.len());
        m.insert("released", st.released.len());
        m.insert("counts", st.counts.len());
        m.insert("spawns", st.spawns.len());
        m.insert("expiry_warned", st.expiry_warned.len());
        m.insert("firings", st.firings.len());
        m.insert("pending_blocks", st.pending_blocks.len());
        let (windows, roots) = st.throttle.sizes();
        m.insert("throttle_windows", windows);
        m.insert("throttle_roots", roots);
        m.insert("sticky", st.sticky.len());
        m.insert("repeat_crossed", st.crossed.len());
        m.insert("repeat_turns", st.turn_fired.len());
        let (mut pending, mut occ) = (0, 0);
        for (_, r) in st.runs.iter() {
            pending = pending.max(r.pending.len());
            occ = occ.max(r.loop_occ.len());
        }
        m.insert("run_pending_max", pending);
        m.insert("run_loop_occ_max", occ);
        m
    }

    /// The check before a request is forwarded: built-in guard checks and user `before_request` rules.
    /// `body` is the request as sent upstream: read for request metrics and to plan rule edits, which are returned
    /// (`Outcome.edits`, with their ops), not applied: apply them with [`crate::apply_edits`]. Throttle waits come back
    /// in `Outcome.throttle`; the host sleeps, polls [`RuleEngine::slot_wait`] when a subagent slot is queued, and
    /// calls [`RuleEngine::request_done`] when the request ends.
    pub fn before_request(&self, ctx: &RequestCtx, body: &mut Value) -> Outcome {
        self.before_request_view(ctx, &&*body)
    }

    /// [`RuleEngine::before_request`] over any [`JsonView`] of the body (hosts pass their own objects, e.g.
    /// Python dicts, without converting them). The body is read before the engine's lock is taken: a host's view
    /// may run host code (e.g. Python `str()`), which must never happen while the lock is held.
    pub fn before_request_view<B: JsonView>(&self, ctx: &RequestCtx, body: &B) -> Outcome {
        let facts = EditFacts::read(body);
        let shape = BodyShape {
            // `request.max_tokens`: the output cap (OpenAI chat: `max_completion_tokens` when the body has it; Responses: `max_output_tokens`)
            max_tokens: facts.output_cap().map(|(_, n)| n),
            tools: facts.is_object.then(|| match body.field(Key::Tools) {
                Some(t) => match t.kind() {
                    Kind::Array(n) => n as f64,
                    _ => 0.0,
                },
                None => 0.0,
            }),
            facts,
        };
        let mut st = self.lock();
        let out = st.before_request(ctx, &shape);
        st.trim();
        out
    }

    /// One response's usage: spend counters, the conversation's cache state, then `after_response` rules.
    pub fn after_response(&self, ctx: &UsageCtx) -> Outcome {
        let mut st = self.lock();
        let out = st.after_response(ctx);
        st.trim();
        out
    }

    /// Indirect-injection hits withheld from a reply of `run_id` (RA29, content-free: a count). They add to the run's
    /// fact `request.indirect_injection`, which a Guard rule can act on at the run's next request. An unknown run
    /// has nothing to note on.
    pub fn note_indirect_injection(&self, run_id: &str, count: u64) {
        let mut st = self.lock();
        if let Some(run) = st.runs.get_mut(run_id) {
            run.injections = run.injections.saturating_add(count);
        }
    }

    /// A copy of a run's state (spend, turns, the tool-call loop window, failure streaks), for a host that keeps run
    /// state outside this engine so it survives the engine being replaced.
    pub fn export_run(&self, run_id: &str) -> Option<Run> {
        self.lock().runs.get(run_id).cloned()
    }

    /// Sets a run's state to `state`, or forgets the run when `None`.
    pub fn import_run(&self, run_id: &str, state: Option<Run>) {
        let mut st = self.lock();
        match state {
            Some(r) => {
                st.runs.put(run_id.to_string(), r);
            }
            None => {
                st.runs.remove(run_id);
            }
        }
    }

    /// A tool call the model issued in `run_id`, then `tool_call` rules.
    pub fn tool_call(&self, run_id: &str, tool_use_id: &str, name: &str, input_hash: &str, now: f64) -> Outcome {
        let mut st = self.lock();
        let out = st.tool_call(run_id, tool_use_id, name, input_hash, now);
        st.trim();
        out
    }

    /// A tool result sent back in `run_id` (counted once, only for calls seen issued), then `tool_result` rules.
    pub fn tool_result(&self, run_id: &str, tool_use_id: &str, is_error: bool, now: f64) -> Outcome {
        let mut st = self.lock();
        let out = st.tool_result(run_id, tool_use_id, is_error, now);
        st.trim();
        out
    }

    /// The periodic tick: `tick` rules, per warm session/subagent and once for day/global/request scope.
    pub fn tick(&self, now: f64) -> Outcome {
        let mut st = self.lock();
        let out = st.tick(now);
        st.trim();
        out
    }

    /// A request ended (response finished, upstream error, client gone, exception, or it was blocked): its subagent
    /// slot, or its place in the slot queue, is released. Hosts call it on every completion path; slots also expire
    /// after [`throttle::SLOT_TTL_S`].
    pub fn request_done(&self, run_id: &str, root_run_id: &str, request_id: &str) {
        let root = if root_run_id.is_empty() { run_id } else { root_run_id };
        self.lock().throttle.done(root, request_id);
    }

    /// Subagent requests of `root_run_id` other live replicas have in flight (`others`, the `guard_subagents` gauge
    /// less this replica's own level), or, while the shared counters are degraded, `others` 0 and `live` the replica
    /// count at the last read (each replica then allows its local share `max(1, n ÷ live)`). `max_concurrent_subagents`
    /// counts them against `n` in `before_request` and `slot_wait`. Hosts set it before each; `(0, 1)` is a single
    /// replica (today's behaviour).
    pub fn set_remote_slots(&self, root_run_id: &str, others: u32, live: u32) {
        self.lock().throttle.set_remote(root_run_id, others as usize, live);
    }

    /// The workspace quota rule alone (C3 R3 SO9) for a request the guard does not check (no linked run, the guard
    /// off): the same answer as the guard view's `quota` (`{"state": "off" | "allow" | "over" | "shadow" | "error",
    /// ...}`, the rule's on/off and shadow mode honoured), plus `message` when `over` and `firings` (the shadow
    /// occurrence, once per window, for the host to record). Nothing else of the engine is read or changed.
    pub fn quota_only(&self, raw: &str, now: f64) -> Value {
        let (mut fs, mut shadow) = (Vec::new(), Vec::new());
        let mut v = self.lock().quota_step(raw, &mut fs, &mut shadow, now);
        if let Some(obj) = v.as_object_mut() {
            if let Some(f) = fs.first() {
                obj.insert("message".into(), json!(f.f.message));
            }
            if !shadow.is_empty() {
                obj.insert("firings".into(), serde_json::to_value(&shadow).unwrap_or(Value::Null));
            }
        }
        v
    }

    /// A request queued for a subagent slot (`throttle.slot_wait` in its outcome) asks whether it may go. The host
    /// sleeps `wait_ms` between polls (outside any lock); see [`SlotPoll`].
    pub fn slot_wait(&self, run_id: &str, root_run_id: &str, request_id: &str, now: f64) -> SlotPoll {
        let root = if root_run_id.is_empty() { run_id } else { root_run_id };
        let mut st = self.lock();
        let (poll, blocked) = st.throttle.poll(root, request_id, now);
        if let Some(w) = blocked {
            // the request never went out: its rules did nothing (no cooldown/once, no sticky turn edits)
            for (key, prev) in w.undo {
                match prev {
                    Some(t) => st.firings.put(key, t),
                    None => {
                        st.firings.remove(&key);
                    }
                }
            }
            if let Some((run, turn)) = w.sticky {
                st.drop_sticky(&run, turn);
            }
        }
        poll
    }

    /// The host could not apply a request's edits (its all-or-nothing apply failed): when that request was the
    /// turn start that made sticky edits, they are dropped, so the rest of the turn is not changed either.
    pub fn edits_failed(&self, run_id: &str, turn_seq: i64) {
        self.lock().drop_sticky(run_id, turn_seq);
    }

    /// Main conversations whose cached prefix is still warm, costliest re-cache first (`active_conversations`).
    pub fn active_conversations(&self, now: f64) -> Value {
        Value::Array(self.lock().active(now))
    }

    /// Test hook for hosts' fail-open paths: panics while holding the engine's lock (the lock recovers from the
    /// poisoning, so the engine keeps working). Never call it outside tests.
    #[doc(hidden)]
    pub fn debug_panic_in_lock(&self) {
        let _st = self.lock();
        panic!("debug panic requested by a test");
    }

    /// Restart-guard status, and one session's numbers when `session` is given (`RunawayGuard.status`).
    pub fn status(&self, session: Option<&str>, now: f64) -> Value {
        self.lock().status(session, now, None)
    }

    /// [`RuleEngine::status`] with the compile checkpoint's health (CR17): when it is `recoverable` (healthy and
    /// flushed within [`CHECKPOINT_FRESH_S`]) a restart re-caches nothing, so `safe_to_restart` is true even with
    /// warm sessions; otherwise the TTL rule applies as before. Adds `checkpoint: {state, flushed_age_s, restored,
    /// restored_hits, restored_misses, last_restored_miss}`.
    pub fn status_with(&self, session: Option<&str>, now: f64, checkpoint: Option<CheckpointHealth>) -> Value {
        self.lock().status(session, now, checkpoint)
    }
}

impl Inner {
    fn stamp_firing(&self, firing: &mut Firing) {
        firing.rule_digest = self.revision_refs.get(&firing.rule_id).cloned();
    }

    fn refresh_revision_refs(&mut self) {
        self.revision_refs = match self.revision_key.as_ref() {
            Some(key) => self.ix.rules.iter().map(|r| (r.id.clone(), crate::history::digest(key, r))).collect(),
            None => HashMap::new(),
        };
    }

    fn stamp_outcome(&self, outcome: &mut Outcome) {
        for firing in &mut outcome.firings { self.stamp_firing(firing); }
        if let Some(firing) = &mut outcome.block { self.stamp_firing(firing); }
    }

    /// The cache prediction of a request in a conversation (`fp`: the request as sent).
    fn predict(&self, conv_key: &(String, String, String), workspace: &str, fp: Option<&Fingerprint>, now: f64) -> Pred {
        let Some(fp) = fp else { return Pred::NoFp };
        match self.convs.get(conv_key).and_then(|c| c.fp.as_ref().map(|p| (p, c))) {
            None => match self.restored.get(&(workspace.to_string(), conv_key.2.clone())) {
                // Restored after a restart (CR17): the checkpoint resends the bytes of the last call, so the cache
                // is warm while the TTL lasts, on the same model.
                Some(r) if r.model == fp.model && now - r.at < cache_ttl(r.uses_1h) as f64 => {
                    Pred::Restored { gap: now - r.at, ttl: cache_ttl(r.uses_1h) }
                }
                _ => Pred::First,
            },
            Some((pfp, c)) => {
                let uses_1h = c.uses_1h();
                let ttl = cache_ttl(uses_1h);
                match predict(Some(pfp), c.at, uses_1h, fp, now) {
                    None => Pred::Hit { prefix: c.prefix, gap: now - c.at, ttl },
                    Some(p) => {
                        // Like the provider's cache: the matching prefix before the first differing piece is still
                        // read, only the rest is written again.
                        let tokens = (c.prefix as f64 * p.share).round() as i64;
                        Pred::Miss {
                            usd: self.prices.recache_usd(&fp.model, tokens, uses_1h),
                            cause: p.cause,
                            prefix: c.prefix,
                            tokens,
                            divergence: p.divergence,
                            at: c.at,
                            ttl,
                        }
                    }
                }
            }
        }
    }

    fn trim(&mut self) {
        self.runs.trim();
        self.convs.trim();
        self.pending_blocks.trim();
    }

    fn roll_day(&mut self, now: f64) {
        let (key, start) = day_of(now, self.day_offset);
        if key != self.day.key {
            self.day = Day { key, start, ..Day::default() };
        }
    }

    /// `guard._run`: get or create (moved to the end).
    fn ensure_run(&mut self, run_id: &str, root_id: &str, now: f64) {
        if self.runs.contains_key(run_id) {
            self.runs.touch(run_id);
            return;
        }
        let mut run = Run::new(root_id);
        run.own.first_at = now;
        run.fam.first_at = now;
        if let Some(root) = self.runs.get_mut(root_id) {
            if let Some(c) = root.base_runs.get(run_id) {
                run.base_cost = *c;
            }
            if run_id != root_id {
                root.fam.subagents += 1;
            }
        }
        if run_id != root_id {
            self.day.counters.subagents += 1;
            self.global.subagents += 1;
        }
        self.runs.put_untrimmed(run_id.to_string(), run);
    }

    fn touch_activity(&mut self, run_id: &str, root_id: &str, now: f64) {
        if let Some(r) = self.runs.get_mut(run_id) {
            r.own.touch(now);
        }
        if let Some(r) = self.runs.get_mut(root_id) {
            r.fam.touch(now);
        }
        self.day.counters.touch(now);
        self.global.touch(now);
    }

    fn session_m(&self, root_id: &str, now: f64) -> Option<ScopeM> {
        let r = self.runs.get(root_id)?;
        Some(ScopeM::of(&r.fam, r.base_family + r.family, r.base_turns.max(r.turn) as f64, now))
    }

    fn subagent_m(&self, run_id: &str, now: f64) -> Option<ScopeM> {
        let r = self.runs.get(run_id)?;
        if r.root == run_id {
            return None;
        }
        Some(ScopeM::of(&r.own, r.base_cost + r.cost, r.turn as f64, now))
    }

    fn day_m(&self, now: f64) -> Option<ScopeM> {
        let d = &self.day;
        (!d.key.is_empty()).then(|| ScopeM::of(&d.counters, d.base + d.live, d.counters.turns as f64, now))
    }

    fn global_m(&self, now: f64) -> ScopeM {
        ScopeM::of(&self.global, self.global_cost, self.global.turns as f64, now)
    }

    fn who_of(&self, run_id: &str) -> Who {
        self.runs
            .get(run_id)
            .map(|r| Who { client: r.client.clone(), model: r.model.clone(), subagent_type: r.subagent_type.clone() })
            .unwrap_or_default()
    }

    /// The turn of a root: the root's own turn number.
    fn root_turn(&self, root_id: &str) -> i64 {
        self.runs.get(root_id).map_or(0, |r| r.own_turn)
    }

    /// Whether a rule's `repeat` lets this match fire (read only). `x`: the watched value; `t`: the threshold.
    fn gate(&self, r: &Rule, scope_key: &str, turn: TurnRef, x: Option<f64>, t: Option<f64>) -> Gate {
        let shadow = r.mode == Mode::Shadow;
        // turn 0: the host sent no turn, so there is no per-turn hold
        let turn_held = || {
            turn.is_some_and(|(root, n)| n != 0 && self.turn_fired.get(&repeat_turn_key(r, scope_key, root, shadow)) == Some(&n))
        };
        match repeat::effective(r) {
            Repeat::EveryRequest => Gate { fire: true, level: -1 },
            Repeat::PerTurn => Gate { fire: !turn_held(), level: -1 },
            Repeat::Crossing(step) => {
                let (Some(x), Some(t)) = (x, t) else { return Gate { fire: !turn_held(), level: -1 } };
                let n = step.level_of(t, x);
                let last = self.last_level(r, scope_key, t, step);
                Gate { fire: n > last && !turn_held(), level: n }
            }
        }
    }

    /// The highest crossing level already warned about (-1: none; a changed metric, threshold or step starts over).
    fn last_level(&self, r: &Rule, scope_key: &str, t: f64, step: Step) -> i64 {
        let key = (r.id.clone(), scope_key.to_string(), r.mode == Mode::Shadow);
        let m = watched_metric(r);
        self.crossed.get(&key).filter(|c| c.0 == m && c.1 == t && c.2 == step).map_or(-1, |c| c.3)
    }

    /// Records a firing that `repeat` let through: its turn, and the crossing level reached.
    fn commit(&mut self, r: &Rule, scope_key: &str, turn: TurnRef, level: i64, t: Option<f64>) {
        let rep = repeat::effective(r);
        if rep == Repeat::EveryRequest {
            return;
        }
        let shadow = r.mode == Mode::Shadow;
        if let Some((root, n)) = turn.filter(|(_, n)| *n != 0) {
            self.turn_fired.put(repeat_turn_key(r, scope_key, root, shadow), n);
        }
        if let (Repeat::Crossing(step), Some(t)) = (rep, t) {
            if level >= 0 {
                self.crossed.put((r.id.clone(), scope_key.to_string(), shadow), (watched_metric(r), t, step, level));
            }
        }
    }

    /// [`Inner::commit`] for a user rule's firing (its watched value is in `matched`).
    fn commit_firing(&mut self, f: &Firing, turn: TurnRef) {
        let Some(&i) = self.ix.by_id.get(&f.rule_id) else { return };
        let r = &self.ix.rules[i];
        if r.builtin || repeat::effective(r) == Repeat::EveryRequest {
            return;
        }
        let r = r.clone();
        let (_, t, x) = watched_value(&r, |k| f.matched.get(k).cloned());
        let level = match (repeat::effective(&r), t, x) {
            (Repeat::Crossing(step), Some(t), Some(x)) => step.level_of(t, x),
            _ => -1,
        };
        self.commit(&r, &f.scope_key, turn, level, t);
    }

    /// The turn of a tick evaluation or firing: session scope keys are roots, subagent keys runs of a root.
    fn turn_of_scope(&self, scope: Scope, key: &str) -> Option<(String, i64)> {
        let root = match scope {
            Scope::Session => key.to_string(),
            Scope::Subagent => self.runs.get(key)?.root.clone(),
            _ => return None,
        };
        (!root.is_empty()).then(|| {
            let n = self.root_turn(&root);
            (root, n)
        })
    }

    /// The `repeat` gate of a built-in warn finding (enforced; decided and recorded here): `None` holds it back;
    /// otherwise the occurrence key suffix (a crossing level past the first) and the message note.
    #[allow(clippy::too_many_arguments)]
    fn builtin_gate(&mut self, i: usize, scope_key: &str, turn: TurnRef, x: f64, t: f64, metric: &str) -> Option<(String, Option<String>)> {
        let r = &self.ix.rules[i];
        let rep = repeat::effective(r);
        if rep == Repeat::EveryRequest {
            return Some((String::new(), None));
        }
        let gate = self.gate(r, scope_key, turn, Some(x), Some(t));
        if !gate.fire {
            return None;
        }
        let r = r.clone();
        self.commit(&r, scope_key, turn, gate.level, Some(t));
        let suffix = match rep {
            Repeat::Crossing(step) if gate.level > 0 => format!(":{}", g(step.level_value(t, gate.level))),
            _ => String::new(),
        };
        Some((suffix, repeat::note(rep, metric, t, gate.level)))
    }

    /// The next warning of a built-in limit kind with a `crossing` repeat: {value, limit, next_at, repeat,
    /// warned_levels}; `None` for other repeats or a rule that is off.
    fn next_warn(&self, k: usize, scope_key: &str, x: f64) -> Option<Value> {
        let (i, t) = self.ix.warn[k]?;
        let r = &self.ix.rules[i];
        if !r.enabled || r.mode != Mode::Enforce {
            return None;
        }
        let rep = repeat::effective(r);
        let Repeat::Crossing(step) = rep else { return None };
        let last = self.last_level(r, scope_key, t, step);
        let next = step.level_value(t, last + 1);
        Some(json!({"value": py_round(x, 4), "limit": t, "next_at": py_round(next, 4), "repeat": rep.to_json(),
                    "warned_levels": last + 1}))
    }

    /// Evaluates enabled user rules of a trigger whose filters match, then resolves and logs the firings.
    fn run_rules(&mut self, trigger: Trigger, evals: &[(Who, Metrics, [String; 5])], now: f64, turn: TurnRef) -> Outcome {
        let out = self.eval_rules(trigger, evals, now, turn);
        self.log_firings(&out.firings, now, turn);
        out
    }

    /// Evaluates and resolves (the firing log and the repeat state are read, not written).
    fn eval_rules(&self, trigger: Trigger, evals: &[(Who, Metrics, [String; 5])], now: f64, turn: TurnRef) -> Outcome {
        let mut matches = Vec::new();
        let mut held: Vec<(Rule, String)> = Vec::new();
        for &i in &self.ix.by_trigger[tix(trigger)] {
            let r = &self.ix.rules[i];
            for (who, m, keys) in evals {
                if !filters_match(r, who) || !eval(&r.when, m) {
                    continue;
                }
                let key = match r.scope {
                    Scope::Request => &keys[0],
                    Scope::Subagent => &keys[1],
                    Scope::Session => &keys[2],
                    Scope::Day => &keys[3],
                    Scope::Global => &keys[4],
                };
                let (_, t, x) = watched_value(r, |k| m.get(k));
                if !self.gate(r, key, turn, x, t).fire {
                    if let Some(h) = held_rule(r) {
                        held.push((r.clone(), key.clone()));
                        matches.push(Match { rule: h, matched: matched_values(r, m), scope_key: key.clone() });
                    }
                    continue;
                }
                matches.push(Match { rule: r.clone(), matched: matched_values(r, m), scope_key: key.clone() });
            }
        }
        if matches.is_empty() {
            return Outcome::default();
        }
        let mut out = resolve(matches, &LogView { log: &self.firings, shadow: &self.ix.shadow }, now);
        self.stamp_outcome(&mut out);
        expand_held(&mut out, &held);
        out
    }

    /// Starts cooldown/once for the firings that acted (or, shadow, would have): an enforced firing whose actions
    /// were all overridden, skipped or failed did nothing, so it does not. Returns the enforced entries written with
    /// their previous values (to undo them when the request is dropped while queued).
    #[allow(clippy::type_complexity)]
    fn log_firings(&mut self, firings: &[Firing], now: f64, turn: TurnRef) -> Vec<((String, String, bool), Option<f64>)> {
        let mut undo = Vec::new();
        for f in firings {
            if is_held(f) {
                continue; // only its exempt actions ran: no cooldown, no repeat level
            }
            if f.mode == Mode::Shadow {
                self.firings.put((f.rule_id.clone(), f.scope_key.clone(), true), now);
                self.commit_firing(f, turn);
            } else if f.action_outcomes.iter().any(|o| acted(o)) {
                let key = (f.rule_id.clone(), f.scope_key.clone(), false);
                undo.push((key.clone(), self.firings.get(&key).copied()));
                self.firings.put(key, now);
                self.commit_firing(f, turn);
            }
        }
        undo
    }

    /// Non-request triggers: a block (or stop_session) waits for the scope's next request.
    fn defer_block(&mut self, mut out: Outcome) -> Outcome {
        if let Some(b) = out.block.take() {
            let scope = self.ix.by_id.get(&b.rule_id).map(|i| self.ix.rules[*i].scope).unwrap_or_default();
            self.pending_blocks.put(pending_key(scope, &b.scope_key), b);
        }
        out
    }

    fn keys(run_id: &str, root_id: &str, day_key: &str, request_key: &str) -> [String; 5] {
        [request_key.to_string(), run_id.to_string(), root_id.to_string(), day_key.to_string(), "global".to_string()]
    }

    // ------------------------------------------------------------ before_request

    fn before_request(&mut self, ctx: &RequestCtx, body: &BodyShape) -> Outcome {
        let now = ctx.now;
        let run_id = ctx.run_id.as_str();
        let root_id = if ctx.root_run_id.is_empty() { run_id } else { ctx.root_run_id.as_str() };
        let is_sub = run_id != root_id;
        self.roll_day(now);
        self.ensure_run(root_id, root_id, now);
        if is_sub {
            self.ensure_run(run_id, root_id, now);
            if !ctx.tool_use_id.is_empty() {
                self.spawns.put(ctx.tool_use_id.clone(), run_id.to_string());
            }
        }
        // Both runs were just ensured (untrimmed, so neither was evicted); a missing one is an engine bug, reported
        // as an outcome without a guard view (hosts fail open) instead of a panic.
        if !self.runs.contains_key(root_id) || !self.runs.contains_key(run_id) {
            return Outcome::default();
        }
        if let Some(root) = self.runs.get_mut(root_id) {
            root.turn = root.turn.max(ctx.turn_seq);
            if !is_sub {
                root.own_turn = root.own_turn.max(ctx.turn_seq);
            }
        }
        if let Some(run) = self.runs.get_mut(run_id) {
            if is_sub {
                run.done = false;
                run.turn = run.turn.max(ctx.turn_seq);
            }
            run.client.clone_from(&ctx.client);
            run.model.clone_from(&ctx.model);
            if !ctx.subagent_type.is_empty() {
                run.subagent_type.clone_from(&ctx.subagent_type);
            }
        }
        let day_key = self.day.key.clone();

        // _estimate and the limit values
        let conv_key = (ctx.workspace.clone(), run_id.to_string(), ctx.conv.clone());
        let conv = self.convs.get(&conv_key);
        let body_n = ctx.body_bytes.max(0);
        let tokens = match conv {
            Some(c) if c.body_bytes > 0 && c.in_tokens > 0 => (c.in_tokens as i128 * body_n as i128) as f64 / c.body_bytes as f64,
            _ => body_n as f64 / 4.0,
        };
        let (Some(run), Some(root)) = (self.runs.get(run_id), self.runs.get(root_id)) else { return Outcome::default() };
        let price = if run.in_tokens != 0 {
            run.in_cost / run.in_tokens as f64
        } else {
            self.prices.get(&ctx.model).input / 1e6
        };
        let est = tokens * price;
        let session_usd = root.base_family + root.family + est;
        let subagent_usd = is_sub.then_some(run.base_cost + run.cost + est);
        let day_usd = self.day.base + self.day.live + est;
        let turns = root.base_turns.max(root.turn);
        let top = run.top_call().map(|(c, n)| (c.clone(), n));
        let loop_occ = top.as_ref().and_then(|(c, _)| run.loop_occ.get(c).copied()).unwrap_or(0);
        let (errors, streak, injections) = (run.errors, run.streak, run.injections);

        // A turn whose start was edited keeps those edits for the rest of the turn (tool loop, retries); the cache is
        // predicted for the request as it will be sent (the sticky model).
        // Only requests of the same turn, in the same conversation, still naming the model the client sent at the
        // turn start (not a side request, not a model the client changed to).
        let sticky: Vec<Edit> = match self.sticky.get(run_id) {
            Some(t) if !ctx.starts_turn && t.turn == ctx.turn_seq && t.conv == ctx.conv && t.client_model == ctx.model => {
                t.edits.clone()
            }
            _ => Vec::new(),
        };
        let sticky_switch = edit::switch_target(&sticky).is_some();
        let sent_fp = with_model(ctx.fingerprint.as_ref(), edit::switch_target(&sticky));
        let pred = self.predict(&conv_key, &ctx.workspace, sent_fp.as_ref(), now);
        let stopped_id = [run_id, root_id].into_iter().find(|i| self.stops.contains(*i)).map(str::to_string);

        // activity counters (user-rule metrics)
        let retry = run.last_check.as_ref().is_some_and(|(c, t)| *c == ctx.conv && *t == ctx.turn_seq);
        let miss = matches!(pred, Pred::Miss { .. });
        if let Some(run) = self.runs.get_mut(run_id) {
            run.last_check = Some((ctx.conv.clone(), ctx.turn_seq));
            run.own.request(now, ctx.starts_turn, retry, miss);
        }
        if let Some(root) = self.runs.get_mut(root_id) {
            root.fam.request(now, ctx.starts_turn, retry, miss);
        }
        self.day.counters.request(now, ctx.starts_turn, retry, miss);
        self.global.request(now, ctx.starts_turn, retry, miss);

        let who = Who { client: ctx.client.clone(), model: ctx.model.clone(), subagent_type: self.who_of(run_id).subagent_type };
        let metrics = Metrics {
            req: Some(ReqM {
                model: ctx.model.clone(),
                client: ctx.client.clone(),
                is_subagent: is_sub,
                tokens,
                est,
                max_tokens: body.max_tokens,
                tools: body.tools,
                cache: match &pred {
                    Pred::Hit { .. } | Pred::Restored { .. } => Some((true, 0.0, String::new())),
                    Pred::Miss { cause, usd, .. } => Some((false, *usd, cause.clone())),
                    _ => None,
                },
                stopped: Some(stopped_id.is_some()),
                context: ctx.context.clone(),
                injections: injections as f64,
            }),
            session: self.session_m(root_id, now),
            subagent: self.subagent_m(run_id, now),
            day: self.day_m(now),
            global: Some(self.global_m(now)),
            tool: Some(ToolM {
                name: None,
                loop_repeats: Some(top.as_ref().map_or(0, |t| t.1) as f64),
                errors: Some(errors as f64),
                duration: None,
            }),
        };

        // built-in checks (guard order: limits, tools, cache; the stop goes first)
        let mut fs: Vec<F> = Vec::new();
        let mut shadow: Vec<Firing> = Vec::new();
        let limits = [
            (kind::SESSION_USD, Some(session_usd), root_id),
            (kind::SUBAGENT_USD, subagent_usd, run_id),
            (kind::DAY_USD, Some(day_usd), day_key.as_str()),
            (kind::SESSION_TURNS, Some(turns as f64), root_id),
        ];
        // `repeat`: warnings (never blocks) are held back per the rule's repeat, in the root's turn
        let turn_n = self.root_turn(root_id);
        let turn: TurnRef = Some((root_id, turn_n));
        let pass = || Some((String::new(), None::<String>));
        let mut next_warn = Map::new();
        for (k, x, scope_id) in limits {
            let Some(x) = x else { continue };
            let key = |lv: &str, t: f64| format!("{}:{scope_id}:{lv}:{}", KINDS[k], g(t));
            if let Some((lv, t, i)) = self.level(k, x, true, &who, &mut shadow, &key, scope_id) {
                let gate = if lv == "warn" { self.builtin_gate(i, scope_id, turn, x, t, builtin::metric(k)) } else { pass() };
                if let Some((suffix, note)) = gate {
                    let (reason, how) = builtin::limit_text(k, x, t, lv);
                    let usd = if KINDS[k].ends_with("_usd") { x } else { 0.0 };
                    fs.push(F {
                        f: finding(KINDS[k], lv, repeat::with_note(message(&reason, &how), note.as_deref()), usd, key(lv, t) + &suffix),
                        origin: Origin::Builtin(i, scope_id.to_string(), builtin::metric(k), x),
                    });
                }
            }
            if let Some(v) = self.next_warn(k, scope_id, x) {
                next_warn.insert(KINDS[k].to_string(), v);
            }
        }
        if let Some(((name, h), n)) = &top {
            let key = |_: &str, _: f64| format!("loop:{run_id}:{name}:{h}:{loop_occ}");
            if let Some((lv, t, i)) = self.level(kind::LOOP, *n as f64, true, &who, &mut shadow, &key, run_id) {
                let gate = if lv == "warn" { self.builtin_gate(i, run_id, turn, *n as f64, t, builtin::metric(kind::LOOP)) } else { pass() };
                if let Some((suffix, note)) = gate {
                    fs.push(F {
                        f: finding("loop", lv, repeat::with_note(builtin::loop_message(name, *n), note.as_deref()), 0.0, key(lv, 0.0) + &suffix),
                        origin: Origin::Builtin(i, run_id.to_string(), builtin::metric(kind::LOOP), *n as f64),
                    });
                }
            }
        }
        {
            let key = |_: &str, _: f64| format!("no_progress:{run_id}:{streak}");
            if let Some((lv, t, i)) = self.level(kind::NO_PROGRESS, errors as f64, true, &who, &mut shadow, &key, run_id) {
                let gate = if lv == "warn" {
                    self.builtin_gate(i, run_id, turn, errors as f64, t, builtin::metric(kind::NO_PROGRESS))
                } else {
                    pass()
                };
                if let Some((suffix, note)) = gate {
                    fs.push(F {
                        f: finding("no_progress", lv, repeat::with_note(builtin::no_progress_message(errors), note.as_deref()), 0.0, key(lv, 0.0) + &suffix),
                        origin: Origin::Builtin(i, run_id.to_string(), builtin::metric(kind::NO_PROGRESS), errors as f64),
                    });
                }
            }
        }
        let request_key = if ctx.request_id.is_empty() { format!("{run_id}@{}", fixed(now, 3)) } else { ctx.request_id.clone() };

        // user rules (their edits decide the model the cache check predicts for)
        let keys = Self::keys(run_id, root_id, &day_key, &request_key);
        let mut out = self.eval_rules(Trigger::BeforeRequest, &[(who.clone(), metrics, keys)], now, turn);
        let n_user = out.firings.len();
        edit::plan_outcome(&mut out, &body.facts, ctx.starts_turn);
        edit::apply_sticky(&mut out, &sticky, &body.facts);
        let switched = if ctx.starts_turn { edit::switch_target(&out.edits) } else { None };
        let pred = match switched {
            Some(m) => self.predict(&conv_key, &ctx.workspace, with_model(ctx.fingerprint.as_ref(), Some(m)).as_ref(), now),
            None => pred,
        };

        let mut cache = match &pred {
            Pred::NoFp => json!({"action": "skipped", "note": "no request fingerprint", "detail": {}}),
            Pred::First => json!({"action": "skipped", "note": "first request of this conversation since the proxy started", "detail": {}}),
            Pred::Restored { gap, ttl } => json!({
                "action": "passed",
                "note": format!("warm: restored from the compile checkpoint, last call {}s ago (cache lasts {} min)", fixed(*gap, 0), ttl.div_euclid(60)),
                "detail": {"restored": true}}),
            Pred::Hit { prefix, gap, ttl } => json!({
                "action": "passed",
                "note": format!("warm: {} tokens cached, last call {}s ago (cache lasts {} min)", thousands(*prefix), fixed(*gap, 0), ttl.div_euclid(60)),
                "detail": {"prefix_tokens": prefix}}),
            Pred::Miss { cause, usd, prefix, tokens, divergence, at, ttl } => {
                let mut detail = json!({"cause": cause, "prefix_tokens": prefix, "recache_tokens": tokens, "usd": py_round(*usd, 4)});
                if let Some(d) = divergence {
                    // content-free: where the history first differs, never what it says
                    detail["first_diff_index"] = json!(d.index);
                    detail["first_diff_kind"] = json!(d.kind.as_str());
                    detail["prev_pieces"] = json!(d.prev_pieces);
                    detail["cur_pieces"] = json!(d.cur_pieces);
                }
                let switch = cause.starts_with("model changed");
                let key = |_: &str, _: f64| format!("cache_loss_usd:{run_id}:{}:{}", ctx.conv, fixed(*at, 3));
                // a switch made by a rule (at this turn start, or sticky for the turn) is warned about, never
                // blocked: the user did not switch
                let block_ok = switch && switched.is_none() && !sticky_switch;
                match self.level(kind::CACHE_LOSS_USD, *usd, block_ok, &who, &mut shadow, &key, &request_key) {
                    None => json!({"action": "passed", "detail": detail, "note": format!(
                        "predicted miss ({}), re-cache ≈${} is under the warning threshold",
                        cause.split(':').next().unwrap_or(""), fixed(*usd, 2))}),
                    Some((lv, t, i)) => {
                        let gate = if lv == "warn" {
                            self.builtin_gate(i, &request_key, turn, *usd, t, builtin::metric(kind::CACHE_LOSS_USD))
                        } else {
                            pass()
                        };
                        match gate {
                        None => json!({"action": "passed", "detail": detail, "note": format!(
                            "predicted miss ({}), re-cache ≈${}; not warned again (rule repeat: {})",
                            cause.split(':').next().unwrap_or(""), fixed(*usd, 2), repeat::effective(&self.ix.rules[i]).mode())}),
                        Some((suffix, note)) => {
                        let how = if switch {
                            format!("switch back with /model to keep the cache, or change the cache-loss limit on {GUARD_PAGE}")
                        } else {
                            let a = advice_for(cause, *ttl);
                            if a.is_empty() {
                                format!("change the cache-loss limit on {GUARD_PAGE}")
                            } else {
                                a
                            }
                        };
                        let msg = message(&format!("{cause}; this request re-caches ≈{} tokens (≈${})", thousands(*tokens), fixed(*usd, 2)), &how);
                        let msg = repeat::with_note(msg, note.as_deref());
                        let step = json!({"action": "warned", "note": msg, "detail": detail});
                        fs.push(F {
                            f: finding("cache_loss_usd", lv, msg, *usd, key(lv, 0.0) + &suffix),
                            origin: Origin::Builtin(i, request_key.clone(), builtin::metric(kind::CACHE_LOSS_USD), *usd),
                        });
                        step
                        }
                        }
                    }
                }
            }
        };
        if let Some(cap) = self.root_caps.get(root_id).copied() {
            if session_usd >= cap {
                let msg = message(
                    &format!("this task's spend ${} (incl. this request, est.) reached its budget ${}", fixed(session_usd, 2), fixed(cap, 2)),
                    "the task's spend_usd is set on the agent's registration; start a new task or raise it there",
                );
                fs.push(F { f: finding(builtin::TASK_SPEND_KIND, "block", msg, session_usd, format!("{}:{root_id}", builtin::TASK_SPEND_KIND)), origin: Origin::User });
            }
        }
        // Kept with the conversation until this request's usage arrives, which says whether the cache was hit.
        if let Some(c) = self.convs.get_mut(&conv_key) {
            c.pending = match &pred {
                Pred::Miss { usd, prefix, tokens, .. } => Some(PendingMiss {
                    request_id: ctx.request_id.clone(),
                    usd: *usd,
                    prefix: *prefix,
                    tokens: *tokens,
                    warned: cache.get("action").and_then(Value::as_str) == Some("warned"),
                }),
                _ => None,
            };
        }
        if let (Some(id), Some(i)) = (&stopped_id, self.ix.stopped) {
            let r = &self.ix.rules[i];
            if r.enabled && filters_match(r, &who) {
                let f = finding("stopped", "block", builtin::stopped_message(), 0.0, format!("stopped:{id}"));
                if r.mode == Mode::Enforce {
                    fs.insert(0, F { f, origin: Origin::Builtin(i, root_id.to_string(), "request.stopped", 1.0) });
                } else {
                    self.shadow_firing(i, root_id, "request.stopped", json!(true), &f.key, &mut shadow);
                }
            }
        }

        let quota = ctx.quota.as_deref().map(|raw| self.quota_step(raw, &mut fs, &mut shadow, now));

        // throttles, and blocks waiting from other triggers
        let mut tplan = self.plan_throttle(&out, &mut fs, is_sub, root_id, &request_key, now);
        let mut deferred: Vec<Firing> = Vec::new();
        for (scope, k) in [
            (Scope::Request, run_id),
            (Scope::Subagent, run_id),
            (Scope::Session, root_id),
            (Scope::Day, day_key.as_str()),
            (Scope::Global, "global"),
        ] {
            if let Some(mut f) = self.pending_blocks.remove(&pending_key(scope, k)) {
                // already recorded ("done") by the event that fired it; here it is only applied
                f.outcome = "applied".into();
                for (a, oc) in f.actions.iter().zip(f.action_outcomes.iter_mut()) {
                    if a.is_block() {
                        *oc = "applied".into();
                    }
                }
                deferred.push(f);
            }
        }
        for fr in &out.firings {
            if fr.mode != Mode::Enforce {
                continue;
            }
            let Some(r) = self.ix.by_id.get(&fr.rule_id).map(|i| &self.ix.rules[*i]) else { continue };
            let mut blocked = false;
            for (a, oc) in fr.actions.iter().zip(&fr.action_outcomes) {
                if oc != "done" {
                    continue;
                }
                let key = format!("{}:{}:{}", fr.rule_id, fr.scope_key, fixed(now, 3));
                match a {
                    Action::Warn { .. } => {
                        let msg = repeat::with_note(user_message(r, a), user_note(r, &fr.matched).as_deref());
                        fs.push(F { f: finding(&fr.rule_id, "warn", msg, 0.0, key), origin: Origin::User })
                    }
                    Action::Block { .. } | Action::StopSession { .. } if !blocked => {
                        blocked = true;
                        fs.push(F { f: finding(&fr.rule_id, "block", user_message(r, a), 0.0, key), origin: Origin::User });
                    }
                    _ => {}
                }
            }
        }
        for fr in &deferred {
            let msg = match self.ix.by_id.get(&fr.rule_id).map(|i| &self.ix.rules[*i]) {
                Some(r) => {
                    let a = r.then.iter().find(|a| a.is_block()).cloned().unwrap_or(Action::Block { message: None });
                    user_message(r, &a)
                }
                None => message(&format!("rule '{}' blocked this request", fr.rule_id), &format!("change or turn off the rule on {GUARD_PAGE}")),
            };
            let key = format!("{}:{}:deferred:{}", fr.rule_id, fr.scope_key, fixed(now, 3));
            fs.push(F { f: finding(&fr.rule_id, "block", msg, 0.0, key), origin: Origin::User });
        }

        // _expiry_once, _settle
        self.expiry_once(&mut fs, &mut cache, root_id, now);
        let (block, events, builtin_firings) = self.settle(&mut fs, run_id, root_id, &ctx.request_id);
        let findings: Vec<Finding> = fs.into_iter().map(|x| x.f).collect();
        if let Some(b) = &block {
            if b.kind == "cache_loss_usd" {
                cache["action"] = json!("blocked");
                cache["note"] = json!(b.message);
            }
        }

        // the outcome: built-in firings and host actions, the reported block, edits overridden by any block
        let block_firing = match &block {
            Some(b) if builtin::priority(&b.kind) < builtin::PRIORITY.len() => {
                builtin_firings.iter().find(|(key, _)| *key == b.key).map(|(_, f)| f.clone())
            }
            Some(b) => out
                .block
                .clone()
                .filter(|f| f.rule_id == b.kind)
                .or_else(|| deferred.iter().find(|f| f.rule_id == b.kind).cloned())
                .or_else(|| out.firings.iter().find(|f| f.rule_id == b.kind).cloned()),
            None => None,
        };
        for (_, f) in &builtin_firings {
            for a in &f.actions {
                if !matches!(a, Action::Warn { .. } | Action::Block { .. }) && !a.changes_request() && !a.is_throttle() {
                    out.actions.push(HostAction { action: a.name().to_string(), params: a.params(), rule_id: f.rule_id.clone() });
                }
            }
        }
        out.firings.extend(builtin_firings.into_iter().map(|(_, f)| f));
        out.firings.extend(shadow);
        out.firings.extend(deferred);
        if block.is_some() {
            override_for_block(&mut out);
            // only the throttle that blocked (or warned) keeps its outcome; nothing is committed
            tplan.outcomes.retain(|(_, _, oc)| oc.starts_with("over: "));
        }
        for (fi, ai, oc) in std::mem::take(&mut tplan.outcomes) {
            if let Some(slot) = out.firings.get_mut(fi).and_then(|f| f.action_outcomes.get_mut(ai)) {
                *slot = oc;
            }
        }
        // cooldown/once from the final outcomes (overridden or skipped actions start none)
        let undo = self.log_firings(&out.firings[..n_user.min(out.firings.len())], now, turn);
        if ctx.starts_turn {
            self.sticky.remove(run_id); // a new turn: the previous turn's sticky edits end here
        }
        if block.is_none() {
            for (rule_id, scope_key, at) in &tplan.commits {
                self.throttle.rate_commit(rule_id, scope_key, *at, now);
            }
            match tplan.slot.take() {
                Some(SlotPlan::Take) => self.throttle.take(root_id, &request_key, now),
                Some(SlotPlan::Queue(mut w)) => {
                    w.undo = undo;
                    w.sticky = ctx.starts_turn.then(|| (run_id.to_string(), ctx.turn_seq));
                    self.throttle.enqueue(root_id, w);
                }
                None => {}
            }
            if !tplan.view.notes.is_empty() || tplan.view.slot_wait {
                out.throttle = Some(std::mem::take(&mut tplan.view));
            }
            if ctx.starts_turn {
                // a turn start replaces the run's previous turn
                let keep = edit::sticky_edits(&out.edits);
                if keep.is_empty() {
                    self.sticky.remove(run_id);
                } else {
                    let t = TurnEdits { turn: ctx.turn_seq, conv: ctx.conv.clone(), client_model: ctx.model.clone(), edits: keep };
                    self.sticky.put(run_id.to_string(), t);
                }
            }
        }
        out.block = block_firing;

        let runaway = Self::runaway_step(&findings, block.as_ref(), session_usd, subagent_usd, day_usd, turns, est, next_warn);
        out.guard = Some(GuardView { findings, events, block, cache, runaway, at: now, quota });
        out
    }

    /// The workspace quota rule (SO9) over the host's input: `{"state": "off" | "allow" | "over" | "shadow" |
    /// "error", ...}` for the guard view. Over a quota an enforced rule adds a `workspace_quota` block finding (the
    /// host answers 429 with `Retry-After`); a shadow rule records what it would have refused. `error`: the input does
    /// not parse (the host applies `cost_rules_fail`).
    fn quota_step(&mut self, raw: &str, fs: &mut Vec<F>, shadow: &mut Vec<Firing>, now: f64) -> Value {
        let q = match builtin::parse_quota(raw) {
            Ok(q) => q,
            Err(code) => return json!({"state": "error", "error": code}),
        };
        let Some(i) = self.ix.quota.filter(|i| self.ix.rules[*i].enabled) else { return json!({"state": "off"}) };
        let (quota, retry_after) = match cc_scale::quota::check(&q.facts, &q.limits, q.streaming, now) {
            cc_scale::quota::Verdict::Allow => return json!({"state": "allow"}),
            cc_scale::quota::Verdict::Over { quota, retry_after } => (quota, retry_after),
        };
        let (name, metric, count, limit) = match quota {
            cc_scale::quota::Quota::Rpm => {
                ("rpm", builtin::QUOTA_RPM_METRIC, q.facts.workspace_requests_per_min, q.limits.rpm.unwrap_or(0))
            }
            cc_scale::quota::Quota::Streams => {
                ("streams", builtin::QUOTA_STREAMS_METRIC, q.facts.workspace_active_streams, q.limits.streams.unwrap_or(0))
            }
        };
        // one occurrence per window (rpm) or per second (streams): shadow records it once
        let at = if quota == cc_scale::quota::Quota::Rpm { (now / 60.0).floor() } else { now.floor() };
        let key = format!("{}:{}:{name}:{}", builtin::QUOTA_KIND, q.workspace, g(at));
        let enforce = self.ix.rules[i].mode == Mode::Enforce;
        if enforce {
            let msg = builtin::quota_message(&q.workspace, quota, count, limit, retry_after);
            fs.push(F { f: finding(builtin::QUOTA_KIND, "block", msg, 0.0, key), origin: Origin::Builtin(i, q.workspace.clone(), metric, count as f64) });
        } else {
            self.shadow_firing(i, &q.workspace, metric, json!(count), &key, shadow);
        }
        json!({"state": if enforce { "over" } else { "shadow" }, "quota": name, "retry_after": retry_after,
               "count": count, "limit": limit})
    }

    /// Throttle actions of the request's enforced firings: fixed waits (delay, rate windows), the subagent slot
    /// decision, and findings for throttles whose wait budget is spent. Nothing is committed here.
    fn plan_throttle(&mut self, out: &Outcome, fs: &mut Vec<F>, is_sub: bool, root_id: &str, request_key: &str, now: f64) -> ThrottlePlan {
        let mut p = ThrottlePlan::default();
        // (n, max_wait_s, over, firing index, action index) of the strictest subagent limit
        let mut conc: Option<(u32, u32, Over, usize, usize)> = None;
        for (fi, fr) in out.firings.iter().enumerate() {
            if fr.mode != Mode::Enforce {
                continue;
            }
            let Some(r) = self.ix.by_id.get(&fr.rule_id).map(|i| &self.ix.rules[*i]) else { continue };
            for (ai, (a, oc)) in fr.actions.iter().zip(&fr.action_outcomes).enumerate() {
                if oc != "done" || !a.is_throttle() {
                    continue;
                }
                let (wait, outcome) = match a {
                    Action::Delay { seconds } => {
                        let w = throttle::wait_ms(f64::from(*seconds));
                        (w, if w > 0 { format!("wait {w} ms") } else { "done".into() })
                    }
                    Action::RateLimit { per_min, max_wait_s, over } => {
                        let ws = self.throttle.rate_wait_s(&fr.rule_id, &fr.scope_key, *per_min, now);
                        if ws <= f64::from((*max_wait_s).min(60)) {
                            let w = throttle::wait_ms(ws);
                            p.commits.push((fr.rule_id.clone(), fr.scope_key.clone(), now + w as f64 / 1000.0));
                            (w, if w > 0 { format!("wait {w} ms") } else { "done".into() })
                        } else {
                            if *over == Over::Warn {
                                p.commits.push((fr.rule_id.clone(), fr.scope_key.clone(), now));
                            }
                            fs.push(throttle_finding(r, a, &fr.scope_key, *over, now));
                            (0, format!("over: {}", over_name(*over)))
                        }
                    }
                    Action::MaxConcurrentSubagents { n, max_wait_s, over } => {
                        if !is_sub {
                            (0, "skipped: not a subagent".into())
                        } else {
                            if conc.is_none_or(|c| *n < c.0) {
                                conc = Some((*n, *max_wait_s, *over, fi, ai));
                            }
                            continue;
                        }
                    }
                    _ => continue,
                };
                p.view.wait_ms = p.view.wait_ms.max(wait);
                p.view.notes.push(ThrottleNote { rule_id: fr.rule_id.clone(), action: a.name().into(), wait_ms: wait, outcome: outcome.clone() });
                p.outcomes.push((fi, ai, outcome));
            }
        }
        if is_sub && self.ix.concurrency {
            let (inflight, queued) = self.throttle.slot_counts(root_id, now);
            p.slot = Some(SlotPlan::Take);
            if let Some((n, max_wait_s, over, fi, ai)) = conc {
                let fr = &out.firings[fi];
                let a = &fr.actions[ai];
                let r = self.ix.by_id.get(&fr.rule_id).map(|i| &self.ix.rules[*i]);
                let outcome = if self.throttle.fits(root_id, inflight + queued, n) {
                    "done".to_string()
                } else if max_wait_s == 0 {
                    if let Some(r) = r {
                        fs.push(throttle_finding(r, a, &fr.scope_key, over, now));
                    }
                    if over == Over::Block {
                        p.slot = None;
                    }
                    format!("over: {}", over_name(over))
                } else {
                    p.slot = Some(SlotPlan::Queue(Waiter {
                        request_id: request_key.to_string(),
                        n,
                        deadline: now + f64::from(max_wait_s.min(60)),
                        over,
                        rule_id: fr.rule_id.clone(),
                        message: r.map(|r| throttle_message(r, a)).unwrap_or_default(),
                        undo: Vec::new(),
                        sticky: None,
                    }));
                    p.view.slot_wait = true;
                    "queued".to_string()
                };
                p.view.notes.push(ThrottleNote { rule_id: fr.rule_id.clone(), action: a.name().into(), wait_ms: 0, outcome: outcome.clone() });
                p.outcomes.push((fi, ai, outcome));
            }
        }
        p
    }

    /// `_level` over a kind's warn and block rules (enabled, filters matching); shadow rules that would fire are
    /// recorded once per occurrence key. Returns (level, threshold, rule index).
    #[allow(clippy::too_many_arguments)]
    fn level(
        &mut self,
        k: usize,
        x: f64,
        block_ok: bool,
        who: &Who,
        shadow: &mut Vec<Firing>,
        key: &dyn Fn(&str, f64) -> String,
        scope_key: &str,
    ) -> Option<(&'static str, f64, usize)> {
        let live = |slot: Option<(usize, f64)>| {
            let (i, t) = slot?;
            let r = &self.ix.rules[i];
            (r.enabled && filters_match(r, who)).then_some((i, t, r.mode))
        };
        let (b, w) = (live(self.ix.block[k]), live(self.ix.warn[k]));
        let mut hits = Vec::new();
        let mut lv = None;
        if let Some((i, t, mode)) = b {
            if block_ok && x >= t {
                if mode == Mode::Enforce {
                    lv = Some(("block", t, i));
                } else {
                    hits.push(("block", t, i));
                }
            }
        }
        if lv.is_none() {
            if let Some((i, t, mode)) = w {
                if x >= t {
                    if mode == Mode::Enforce {
                        lv = Some(("warn", t, i));
                    } else {
                        hits.push(("warn", t, i));
                    }
                }
            }
        }
        for (l, t, i) in hits {
            let v = num(x).unwrap_or(Value::Null);
            self.shadow_firing(i, scope_key, builtin::metric(k), v, &key(l, t), shadow);
        }
        lv
    }

    fn shadow_firing(&mut self, i: usize, scope_key: &str, metric: &str, value: Value, key: &str, out: &mut Vec<Firing>) {
        let dedupe = format!("shadow:{key}");
        if self.emitted.contains_key(&dedupe) {
            return;
        }
        self.emitted.put(dedupe, ());
        let r = &self.ix.rules[i];
        let mut matched = Map::new();
        matched.insert(metric.to_string(), value);
        out.push(Firing {
            rule_id: r.id.clone(),
            rule_version: r.version,
            rule_digest: self.revision_refs.get(&r.id).cloned(),
            mode: Mode::Shadow,
            trigger: Trigger::BeforeRequest,
            scope_key: scope_key.to_string(),
            matched,
            actions: r.then.clone(),
            action_outcomes: vec!["shadow".to_string(); r.then.len()],
            outcome: "shadow".into(),
        });
    }

    /// `_expiry_once`: at most one cache-expiry warning per session per 30 minutes.
    fn expiry_once(&mut self, fs: &mut Vec<F>, cache: &mut Value, root_id: &str, now: f64) {
        let Some(pos) = fs.iter().position(|x| x.f.kind == "cache_loss_usd" && x.f.action == "warn") else { return };
        let expired = cache["detail"]["cause"].as_str().is_some_and(|c| c.starts_with(CAUSE_EXPIRED));
        if !expired {
            return;
        }
        if let Some(last) = self.expiry_warned.get(root_id) {
            let since = now - last;
            if (0.0..builtin::EXPIRY_WARN_EVERY_S).contains(&since) {
                let f = fs.remove(pos).f;
                cache["action"] = json!("passed");
                cache["note"] = json!(format!(
                    "{} (not shown: an expiry warning was already shown for this session in the last {} min)",
                    f.message.strip_prefix(PREFIX).unwrap_or(&f.message),
                    (builtin::EXPIRY_WARN_EVERY_S as i64) / 60
                ));
                return;
            }
        }
        self.expiry_warned.put(root_id.to_string(), now);
    }

    /// `_settle`: one-shot downgrades, the reported block and deduplicated events (with built-in firings).
    #[allow(clippy::type_complexity)]
    fn settle(&mut self, fs: &mut [F], run_id: &str, root_id: &str, request_id: &str) -> (Option<Finding>, Vec<GuardEvent>, Vec<(String, Firing)>) {
        for x in fs.iter_mut() {
            let f = &mut x.f;
            if f.action == "block" && builtin::ONE_SHOT.contains(&f.kind.as_str()) && self.released.contains_key(&f.key) {
                f.action = "warn".into();
                f.key.push_str(":released");
                self.emitted.put(f.key.clone(), ());
            }
        }
        let mut chosen: Option<usize> = None;
        for (i, x) in fs.iter().enumerate() {
            if x.f.action == "block" && chosen.is_none_or(|c| builtin::priority(&x.f.kind) < builtin::priority(&fs[c].f.kind)) {
                chosen = Some(i);
            }
        }
        let block = chosen.map(|i| fs[i].f.clone());
        let mut events = Vec::new();
        let mut firings = Vec::new();
        for (i, x) in fs.iter().enumerate() {
            let f = &x.f;
            if f.action == "block" {
                if Some(i) != chosen {
                    continue;
                }
                if builtin::ONE_SHOT.contains(&f.kind.as_str()) {
                    self.released.put(f.key.clone(), ());
                }
            }
            if f.action == "warn" {
                if self.emitted.contains_key(&f.key) {
                    continue;
                }
                self.emitted.put(f.key.clone(), ());
            }
            events.push(GuardEvent {
                run_id: run_id.to_string(),
                root_run_id: root_id.to_string(),
                request_id: request_id.to_string(),
                kind: f.kind.clone(),
                action: f.action.clone(),
                message: f.message.clone(),
                usd: py_round(f.usd, 6),
            });
            let mut c = self.counts.get(root_id).copied().unwrap_or([0, 0]);
            c[usize::from(f.action != "warn")] += 1;
            self.counts.put(root_id.to_string(), c);
            if let Origin::Builtin(ri, scope_key, metric, value) = &x.origin {
                let r = &self.ix.rules[*ri];
                let mut matched = Map::new();
                matched.insert(metric.to_string(), num(*value).unwrap_or(Value::Null));
                firings.push((
                    f.key.clone(),
                    Firing {
                        rule_id: r.id.clone(),
                        rule_version: r.version,
                        rule_digest: self.revision_refs.get(&r.id).cloned(),
                        mode: Mode::Enforce,
                        trigger: Trigger::BeforeRequest,
                        scope_key: scope_key.clone(),
                        matched,
                        actions: r.then.clone(),
                        action_outcomes: vec!["done".to_string(); r.then.len()],
                        outcome: "done".into(),
                    },
                ));
            }
        }
        (block, events, firings)
    }

    /// `_runaway_step`.
    #[allow(clippy::too_many_arguments)]
    fn runaway_step(
        findings: &[Finding],
        block: Option<&Finding>,
        session_usd: f64,
        subagent_usd: Option<f64>,
        day_usd: f64,
        turns: i64,
        est: f64,
        next_warn: Map<String, Value>,
    ) -> Value {
        let mut detail = Map::new();
        // crossing repeats: where each spend warning speaks next (the number stays visible between warnings)
        let next_note: Vec<String> = KINDS
            .iter()
            .filter_map(|k| next_warn.get(*k).map(|v| (*k, v)))
            .filter_map(|(k, v)| {
                let at = v["next_at"].as_f64()?;
                let what = match k {
                    "session_usd" => "session",
                    "subagent_usd" => "subagent",
                    "day_usd" => "today",
                    "session_turns" => return Some(format!("turns at {}", fixed(at, 0))),
                    other => other,
                };
                Some(format!("{what} at ${}", fixed(at, 2)))
            })
            .collect();
        if !next_warn.is_empty() {
            detail.insert("next_warn".into(), Value::Object(next_warn));
        }
        detail.insert("session_usd".into(), json!(py_round(session_usd, 4)));
        if let Some(s) = subagent_usd {
            detail.insert("subagent_usd".into(), json!(py_round(s, 4)));
        }
        detail.insert("day_usd".into(), json!(py_round(day_usd, 4)));
        detail.insert("session_turns".into(), json!(turns));
        detail.insert("est_usd".into(), json!(py_round(est, 4)));
        if let Some(b) = block.filter(|b| b.kind != "cache_loss_usd") {
            detail.insert("kind".into(), json!(b.kind));
            return json!({"action": "blocked", "note": b.message, "detail": detail});
        }
        let mine: Vec<&Finding> = findings.iter().filter(|f| f.kind != "cache_loss_usd").collect();
        if !mine.is_empty() {
            let note = mine.iter().map(|f| f.message.strip_prefix(PREFIX).unwrap_or(&f.message)).collect::<Vec<_>>().join("; ");
            detail.insert("kinds".into(), json!(mine.iter().map(|f| f.kind.as_str()).collect::<Vec<_>>()));
            return json!({"action": "warned", "note": note, "detail": detail});
        }
        let mut note = format!("session ${}, {} turns, today ${}", fixed(session_usd, 2), turns, fixed(day_usd, 2));
        if let Some(s) = subagent_usd {
            note.push_str(&format!(", subagent ${}", fixed(s, 2)));
        }
        if !next_note.is_empty() {
            note.push_str(&format!("; next warning: {}", next_note.join(", ")));
        }
        json!({"action": "passed", "note": note, "detail": detail})
    }

    // ------------------------------------------------------------ other events

    fn after_response(&mut self, ctx: &UsageCtx) -> Outcome {
        let run_id = ctx.run_id.as_str();
        if run_id.is_empty() || !ctx.usage.is_object() {
            return Outcome::default();
        }
        let now = ctx.now;
        let root_id = if ctx.root_run_id.is_empty() { run_id } else { ctx.root_run_id.as_str() };
        let row = ctx.family.map_or_else(|| UsageRow::from_usage(&ctx.usage), |f| UsageRow::from_usage_family(f, &ctx.usage));
        let model = ctx.model.as_str();
        let parts = self.prices.cost_parts(model, &row);
        let cost = self.prices.cost(model, &row);
        let in_cost = parts[0] + parts[1] + parts[2];
        let in_tok = row.in_tokens();
        self.roll_day(now);
        self.ensure_run(root_id, root_id, now);
        if run_id != root_id {
            self.ensure_run(run_id, root_id, now);
        }
        if let Some(run) = self.runs.get_mut(run_id) {
            run.cost += cost;
            run.in_cost += in_cost;
            run.in_tokens += in_tok;
            run.last_check = None;
        }
        if let Some(root) = self.runs.get_mut(root_id) {
            root.family += cost;
        }
        self.day.live += cost;
        self.global_cost += cost;
        self.touch_activity(run_id, root_id, now);

        let mut resolution = None;
        if let Some(conv) = &ctx.conv {
            let key = (ctx.workspace.clone(), run_id.to_string(), conv.clone());
            let known = self.convs.contains_key(&key);
            let mut st = self.convs.remove(&key).unwrap_or_else(|| Conv { root: root_id.to_string(), ..Conv::default() });
            if let Some(p) = st.pending.take().filter(|p| p.request_id == ctx.request_id) {
                resolution = Some(cache_resolution(&p, &row));
            }
            st.workspace.clone_from(&ctx.workspace);
            if let Some(r) = self.restored.remove(&(ctx.workspace.clone(), conv.clone())) {
                // The first response of a restored conversation: did the provider read the restored prefix?
                if !known && ctx.fingerprint.is_some() {
                    if row.cache_read == 0 && row.cache_write > 0 {
                        self.restored_misses += 1;
                        self.last_restored_miss = Some(CAUSE_RESTORED_MISS.to_string());
                    } else if row.cache_read > 0 {
                        self.restored_hits += 1;
                    }
                }
                if r.uses_1h && st.ttl != Ttl::OneHour {
                    st.ttl = Ttl::OneHour;
                }
            }
            let wrote5 = wrote_5m(&ctx.usage);
            let sent_at = match ctx.guard_at {
                Some(t) if t != 0.0 && !t.is_nan() => t,
                _ => now,
            };
            let full_hit = st.at != 0.0
                && st.prefix > 0
                && (row.cache_read as f64) >= builtin::FULL_HIT * st.prefix as f64
                && sent_at - st.at > builtin::SHORT_GAP_S;
            if row.cache_write_1h > 0 || (full_hit && !wrote5) {
                st.ttl = Ttl::OneHour;
            } else if st.ttl != Ttl::OneHour && wrote5 {
                st.ttl = Ttl::FiveMin;
            }
            st.claude_code = st.claude_code || ctx.client == builtin::CLAUDE_CODE;
            st.model = model.to_string();
            st.fp.clone_from(&ctx.fingerprint);
            st.at = now;
            st.prefix = row.cache_read + row.cache_write;
            st.in_tokens = in_tok;
            st.body_bytes = ctx.body_bytes;
            self.convs.put(key, st);
        }

        if self.ix.by_trigger[tix(Trigger::AfterResponse)].is_empty() {
            return Outcome { cache_resolution: resolution, ..Outcome::default() };
        }
        let who = Who { client: ctx.client.clone(), model: ctx.model.clone(), subagent_type: self.who_of(run_id).subagent_type };
        let metrics = Metrics {
            req: Some(ReqM {
                model: ctx.model.clone(),
                client: ctx.client.clone(),
                is_subagent: run_id != root_id,
                tokens: in_tok as f64,
                est: cost,
                ..ReqM::default()
            }),
            session: self.session_m(root_id, now),
            subagent: self.subagent_m(run_id, now),
            day: self.day_m(now),
            global: Some(self.global_m(now)),
            tool: None,
        };
        // Request-scoped rules on other triggers act on the run's next request.
        let keys = Self::keys(run_id, root_id, &self.day.key.clone(), run_id);
        let turn = self.root_turn(root_id);
        let out = self.run_rules(Trigger::AfterResponse, &[(who, metrics, keys)], now, Some((root_id, turn)));
        Outcome { cache_resolution: resolution, ..self.defer_block(out) }
    }

    fn tool_call(&mut self, run_id: &str, tool_use_id: &str, name: &str, ihash: &str, now: f64) -> Outcome {
        if run_id.is_empty() || tool_use_id.is_empty() {
            return Outcome::default();
        }
        let Some(run) = self.runs.get_mut(run_id) else { return Outcome::default() };
        if run.pending.contains_key(tool_use_id) {
            return Outcome::default();
        }
        let call = (name.chars().take(64).collect::<String>(), ihash.to_string());
        let gone = (run.calls.len() == builtin::LOOP_WINDOW).then(|| run.calls[0].clone());
        run.calls.push_back(call.clone());
        while run.calls.len() > builtin::LOOP_WINDOW {
            run.calls.pop_front();
        }
        if let Some(gone) = gone {
            if !run.calls.contains(&gone) {
                let n = run.loop_occ.get(&gone).copied().unwrap_or(0) + 1;
                run.loop_occ.put(gone, n);
            }
        }
        run.pending.put(tool_use_id.to_string(), (call.0.clone(), now));
        let repeats = run.calls.iter().filter(|c| **c == call).count();
        let errors = run.errors;
        let root_id = run.root.clone();
        self.touch_activity(run_id, &root_id, now);
        if self.ix.by_trigger[tix(Trigger::ToolCall)].is_empty() {
            return Outcome::default();
        }
        let metrics = Metrics {
            tool: Some(ToolM { name: Some(call.0), loop_repeats: Some(repeats as f64), errors: Some(errors as f64), duration: None }),
            ..self.scope_metrics(run_id, &root_id, now)
        };
        let keys = Self::keys(run_id, &root_id, &self.day.key.clone(), run_id);
        let turn = self.root_turn(&root_id);
        let out = self.run_rules(Trigger::ToolCall, &[(self.who_of(run_id), metrics, keys)], now, Some((&root_id, turn)));
        self.defer_block(out)
    }

    fn tool_result(&mut self, run_id: &str, tool_use_id: &str, is_error: bool, now: f64) -> Outcome {
        if !tool_use_id.is_empty() {
            if let Some(child) = self.spawns.remove(tool_use_id) {
                if let Some(c) = self.runs.get_mut(child.as_str()) {
                    c.done = true;
                }
            }
        }
        let Some(run) = self.runs.get_mut(run_id) else { return Outcome::default() };
        let Some((name, issued)) = run.pending.remove(tool_use_id) else { return Outcome::default() };
        if is_error {
            if run.errors == 0 {
                run.streak += 1;
            }
            run.errors += 1;
        } else {
            run.errors = 0;
        }
        let errors = run.errors;
        let root_id = run.root.clone();
        self.touch_activity(run_id, &root_id, now);
        if self.ix.by_trigger[tix(Trigger::ToolResult)].is_empty() {
            return Outcome::default();
        }
        let metrics = Metrics {
            tool: Some(ToolM { name: Some(name), loop_repeats: None, errors: Some(errors as f64), duration: Some((now - issued).max(0.0)) }),
            ..self.scope_metrics(run_id, &root_id, now)
        };
        let keys = Self::keys(run_id, &root_id, &self.day.key.clone(), run_id);
        let turn = self.root_turn(&root_id);
        let out = self.run_rules(Trigger::ToolResult, &[(self.who_of(run_id), metrics, keys)], now, Some((&root_id, turn)));
        self.defer_block(out)
    }

    fn scope_metrics(&self, run_id: &str, root_id: &str, now: f64) -> Metrics {
        Metrics {
            session: self.session_m(root_id, now),
            subagent: self.subagent_m(run_id, now),
            day: self.day_m(now),
            global: Some(self.global_m(now)),
            ..Metrics::default()
        }
    }

    fn tick(&mut self, now: f64) -> Outcome {
        self.roll_day(now);
        let tick_rules = &self.ix.by_trigger[tix(Trigger::Tick)];
        if tick_rules.is_empty() {
            return Outcome::default();
        }
        let scopes: HashSet<Scope> = tick_rules.iter().map(|i| self.ix.rules[*i].scope).collect();
        let day_key = self.day.key.clone();
        let warm = self.warm(now);
        let mut evals: Vec<(Who, Metrics, [String; 5])> = Vec::new();
        if scopes.contains(&Scope::Session) {
            let mut roots: Vec<&str> = Vec::new();
            for w in &warm {
                if !roots.contains(&w.root.as_str()) {
                    roots.push(&w.root);
                }
            }
            for root in roots {
                let m = Metrics { subagent: None, ..self.scope_metrics(root, root, now) };
                // only session-scoped rules see this evaluation
                evals.push((self.who_of(root), m, [String::new(), String::new(), root.to_string(), String::new(), String::new()]));
            }
        }
        if scopes.contains(&Scope::Subagent) {
            for w in warm.iter().filter(|w| w.run_id != w.root) {
                let m = self.scope_metrics(&w.run_id, &w.root, now);
                evals.push((self.who_of(&w.run_id), m, [String::new(), w.run_id.clone(), String::new(), String::new(), String::new()]));
            }
        }
        let others = [Scope::Request, Scope::Day, Scope::Global];
        if others.iter().any(|s| scopes.contains(s)) {
            let m = Metrics { day: self.day_m(now), global: Some(self.global_m(now)), ..Metrics::default() };
            evals.push((Who::default(), m, ["tick".into(), String::new(), String::new(), day_key, "global".into()]));
        }
        // An evaluation is only for the scopes whose key it carries.
        let mut matches_out = Outcome::default();
        let mut all = Vec::new();
        let mut held: Vec<(Rule, String)> = Vec::new();
        for &i in &self.ix.by_trigger[tix(Trigger::Tick)] {
            let r = &self.ix.rules[i];
            for (who, m, keys) in &evals {
                let key = match r.scope {
                    Scope::Request => &keys[0],
                    Scope::Subagent => &keys[1],
                    Scope::Session => &keys[2],
                    Scope::Day => &keys[3],
                    Scope::Global => &keys[4],
                };
                if key.is_empty() || !filters_match(r, who) || !eval(&r.when, m) {
                    continue;
                }
                let turn = self.turn_of_scope(r.scope, key);
                let (_, t, x) = watched_value(r, |k| m.get(k));
                if !self.gate(r, key, turn.as_ref().map(|(a, n)| (a.as_str(), *n)), x, t).fire {
                    if let Some(h) = held_rule(r) {
                        held.push((r.clone(), key.clone()));
                        all.push(Match { rule: h, matched: matched_values(r, m), scope_key: key.clone() });
                    }
                    continue;
                }
                all.push(Match { rule: r.clone(), matched: matched_values(r, m), scope_key: key.clone() });
            }
        }
        if !all.is_empty() {
            matches_out = resolve(all, &LogView { log: &self.firings, shadow: &self.ix.shadow }, now);
            self.stamp_outcome(&mut matches_out);
            expand_held(&mut matches_out, &held);
            for f in &matches_out.firings {
                let acted = !is_held(f) && (f.mode == Mode::Shadow || f.action_outcomes.iter().any(|o| o == "done"));
                if acted {
                    self.firings.put((f.rule_id.clone(), f.scope_key.clone(), f.mode == Mode::Shadow), now);
                    let scope = self.ix.by_id.get(&f.rule_id).map(|i| self.ix.rules[*i].scope).unwrap_or_default();
                    let turn = self.turn_of_scope(scope, &f.scope_key);
                    self.commit_firing(f, turn.as_ref().map(|(a, n)| (a.as_str(), *n)));
                }
            }
        }
        self.defer_block(matches_out)
    }

    // ------------------------------------------------------------ status

    /// Warm main conversations (per run its largest warm prefix; no finished subagent), in table order.
    fn warm(&self, now: f64) -> Vec<Warm> {
        let mut main: Vec<Warm> = Vec::new();
        let mut pos: HashMap<&str, usize> = HashMap::new();
        for ((_, run_id, conv), st) in self.convs.iter() {
            if self.runs.get(run_id.as_str()).is_some_and(|r| r.done) {
                continue;
            }
            if st.prefix <= 0 || st.expires_at() <= now {
                continue;
            }
            let w = Warm {
                run_id: run_id.clone(),
                conv: conv.clone(),
                root: st.root.clone(),
                model: st.model.clone(),
                at: st.at,
                prefix: st.prefix,
                uses_1h: st.uses_1h(),
            };
            match pos.get(run_id.as_str()) {
                None => {
                    pos.insert(run_id, main.len());
                    main.push(w);
                }
                Some(&i) => {
                    let cur = &main[i];
                    if (st.prefix, st.at) > (cur.prefix, cur.at) {
                        main[i] = w;
                    }
                }
            }
        }
        main
    }

    fn active(&self, now: f64) -> Vec<Value> {
        let mut out: Vec<(f64, Value)> = Vec::new();
        for w in self.warm(now) {
            let left = w.at + cache_ttl(w.uses_1h) as f64 - now;
            if left > 0.0 {
                let usd = py_round(self.prices.recache_usd(&w.model, w.prefix, w.uses_1h), 4);
                out.push((
                    usd,
                    json!({"run_id": w.run_id, "root_run_id": w.root, "conversation": w.conv, "model": w.model,
                           "prefix_tokens": w.prefix, "expires_in_s": left.trunc() as i64, "recache_usd": usd}),
                ));
            }
        }
        out.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        out.into_iter().map(|(_, v)| v).collect()
    }

    fn status(&self, session: Option<&str>, now: f64, checkpoint: Option<CheckpointHealth>) -> Value {
        let active = self.active(now);
        let mut roots: Vec<&str> = Vec::new();
        let mut total = 0.0;
        for a in &active {
            let r = a["root_run_id"].as_str().unwrap_or("");
            if !roots.contains(&r) {
                roots.push(r);
            }
            total += a["recache_usd"].as_f64().unwrap_or(0.0);
        }
        let recoverable = checkpoint.is_some_and(|c| c.state() == "recoverable");
        let mut out = json!({"safe_to_restart": active.is_empty() || recoverable, "active_sessions": roots.len(),
                             "recache_usd": py_round(total, 4), "active": active.iter().take(50).cloned().collect::<Vec<_>>()});
        if let Some(c) = checkpoint {
            out["checkpoint"] = json!({"state": c.state(), "flushed_age_s": c.flushed_age_s.map(|a| py_round(a, 1)),
                                       "restored": self.restored.len(), "restored_hits": self.restored_hits,
                                       "restored_misses": self.restored_misses,
                                       "last_restored_miss": self.last_restored_miss});
        }
        if let Some(session) = session {
            let info = self.runs.get(session).map(|run| {
                let is_root = run.root == session;
                let root = if is_root { run } else { self.runs.get(run.root.as_str()).unwrap_or(run) };
                let cost = if is_root { run.base_family + run.family } else { run.base_cost + run.cost };
                let turns = root.base_turns.max(root.turn);
                let counts = self.counts.get(run.root.as_str()).copied().unwrap_or([0, 0]);
                (cost, turns, counts, is_root)
            });
            out["session"] = match info {
                None => Value::Null,
                Some((cost, turns, counts, is_root)) => {
                    let field = if is_root { "root_run_id" } else { "run_id" };
                    let warm = active.iter().filter(|a| a[field] == session).filter_map(|a| a["expires_in_s"].as_i64()).max().unwrap_or(0);
                    let mut v = json!({"run_id": session, "cost_usd": py_round(cost, 4), "turns": turns, "warnings": counts[0],
                           "blocks": counts[1], "cache_warm_s": warm});
                    // crossing repeats: the spend vs the limit and where the next warning is
                    let (k, key) = if is_root { (kind::SESSION_USD, session) } else { (kind::SUBAGENT_USD, session) };
                    let mut next = Map::new();
                    if let Some(n) = self.next_warn(k, key, cost) {
                        next.insert(KINDS[k].to_string(), n);
                    }
                    if !self.day.key.is_empty() {
                        if let Some(n) = self.next_warn(kind::DAY_USD, &self.day.key, self.day.base + self.day.live) {
                            next.insert(KINDS[kind::DAY_USD].to_string(), n);
                        }
                    }
                    if !next.is_empty() {
                        v["next_warn"] = Value::Object(next);
                    }
                    v
                }
            };
        }
        out
    }
}

/// How a predicted cache miss turned out, from the response's usage (content-free): `cache_hit` when the response
/// read at least [`builtin::RESOLVED_HIT_SHARE`] of the previous cached prefix (no loss: the predicted USD was never
/// spent), else `cache_missed` with the USD the writes beyond the cached prefix cost at the predicted rate.
fn cache_resolution(p: &PendingMiss, row: &UsageRow) -> Value {
    let hit = p.prefix > 0 && (row.cache_read as f64) >= builtin::RESOLVED_HIT_SHARE * p.prefix as f64;
    let actual = if hit || p.tokens <= 0 {
        0.0
    } else {
        // the predicted rate per re-written token, on what was actually not read from the previous prefix
        let lost = (p.prefix - row.cache_read).clamp(0, p.prefix);
        p.usd * lost as f64 / p.tokens as f64
    };
    json!({"request_id": p.request_id, "resolution": if hit { "cache_hit" } else { "cache_missed" },
           "predicted_usd": py_round(p.usd, 4), "actual_usd": py_round(actual, 4), "predicted_tokens": p.tokens,
           "prev_prefix_tokens": p.prefix, "cache_read_tokens": row.cache_read, "cache_write_tokens": row.cache_write,
           "warned": p.warned})
}

struct Warm {
    run_id: String,
    conv: String,
    root: String,
    model: String,
    at: f64,
    prefix: i64,
    uses_1h: bool,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn engine_keeps_working_after_a_panic_under_its_lock() {
        let eng = RuleEngine::new(100);
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| eng.debug_panic_in_lock()));
        assert!(r.is_err());
        let ctx = RequestCtx { run_id: "r".into(), conv: "c".into(), model: "m".into(), now: 1.0, ..Default::default() };
        let out = eng.before_request(&ctx, &mut Value::Null);
        assert!(out.guard.is_some());
        assert_eq!(eng.table_sizes()["runs"], 1);
    }

    #[test]
    fn engine_is_send_and_sync() {
        fn check<T: Send + Sync>() {}
        check::<RuleEngine>();
    }
}
