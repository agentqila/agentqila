//! A JSON host API over [`RuleEngine`] for hosts that hold JSON text (Node, WASM, the Python in-app runtime):
//! contexts, bodies and outcomes cross as JSON strings. The host chores the Python proxy (`proxy/cc_proxy.py`) does
//! around the engine are done here, in Rust, so every JSON host behaves the same:
//!
//! - the tool results in the request's trailing user messages are noted (`tool_result`) before the check (OpenAI
//!   chat, `family: "openai_chat"`: every `tool` message through `cc_shape::tool_events`, a result counted once);
//! - the request fingerprint (before edits for the check, after edits for the cache state);
//! - the planned edits applied all or nothing (`compress_more` is skipped: these hosts have no compressor);
//! - each request's check remembered until its usage arrives (conversation, cache state, bytes and model sent);
//! - the turn-start test and turn counting when the host does not track turns; generated request ids;
//! - tool-input hashing, and the tool calls in a response's content noted after its usage (OpenAI chat: the
//!   `tool_calls` of the reply's choices, their `arguments` parsed);
//! - the throttle wait policy: the total wait budget (60 s), how long to sleep between slot polls, when to give
//!   up, and the request's final outcome once its wait ends (an `over` outcome on the firing, edits overridden when
//!   a throttle blocks it). Hosts only sleep and call back.
use crate::api;
use crate::cache::{fingerprint_of, piece_digests, Fingerprint, JsonView, Key, Kind};
use crate::cost::BUNDLED_PRICES;
use crate::edit::{applies, apply_edits};
use crate::engine::{RequestCtx, RuleEngine, UsageCtx};
use crate::notify::NotifyGate;
use crate::outcome::{Firing, GuardEvent, Outcome};
use crate::rule::Mode;
use crate::state::Lru;
use crate::throttle::MAX_WAIT_MS;
use cc_shape::{Family, ToolEvent};
use serde::{Deserialize, Deserializer};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard};

/// A `compress_more` edit on a host without a compressor (the proxy reports the same text).
pub const COMPRESS_MORE_SKIPPED: &str = "skipped: compressor has no level";

/// Longest sleep between two slot polls (milliseconds), as the proxy sleeps.
const POLL_SLEEP_MAX_MS: u64 = 1000;

/// `null` (or a missing field) reads as the type's default.
fn nullable<'de, D: Deserializer<'de>, T: Default + Deserialize<'de>>(d: D) -> Result<T, D::Error> {
    Ok(Option::<T>::deserialize(d)?.unwrap_or_default())
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
struct ReqIn {
    #[serde(deserialize_with = "nullable")]
    run_id: String,
    root_run_id: Option<String>,
    turn_seq: Option<i64>,
    starts_turn: Option<bool>,
    conv: Option<String>,
    model: Option<String>,
    #[serde(deserialize_with = "nullable")]
    client: String,
    #[serde(deserialize_with = "nullable")]
    subagent_type: String,
    request_id: Option<String>,
    #[serde(deserialize_with = "nullable")]
    tool_use_id: String,
    #[serde(deserialize_with = "nullable")]
    now: f64,
    /// `false`: the host notes tool results itself (default: they are read from the body here).
    note_tool_results: Option<bool>,
    /// The host does not wait (throttles are advisory): the request is sent right away.
    #[serde(deserialize_with = "nullable")]
    advisory: bool,
    /// The workspace quota input (`builtin::QuotaInput`); absent or null: no quota applies.
    quota: Option<Value>,
    /// The compiler's kind facts (`engine::ContextFacts::from_value`); absent or null: none.
    context: Option<Value>,
    /// `anthropic` (absent or null) or `openai_chat`: how the body's turn start and tool results are read.
    #[serde(deserialize_with = "nullable")]
    family: Option<Family>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
struct UsageIn {
    #[serde(deserialize_with = "nullable")]
    run_id: String,
    root_run_id: Option<String>,
    #[serde(deserialize_with = "nullable")]
    request_id: String,
    model: Option<String>,
    #[serde(deserialize_with = "nullable")]
    client: String,
    #[serde(deserialize_with = "nullable")]
    usage: Value,
    /// The response's content blocks: its `tool_use` blocks are noted as tool calls after the usage. OpenAI chat
    /// (`family: "openai_chat"`): the reply's `choices`, whose `message.tool_calls` are noted.
    #[serde(deserialize_with = "nullable")]
    content: Value,
    /// `anthropic` (absent or null) or `openai_chat`: how `content` is read.
    #[serde(deserialize_with = "nullable")]
    family: Option<Family>,
    #[serde(deserialize_with = "nullable")]
    now: f64,
}

#[derive(Debug, Deserialize)]
struct BaseIn {
    root_run_id: String,
    #[serde(default, deserialize_with = "nullable")]
    family_cost: f64,
    #[serde(default, deserialize_with = "nullable")]
    turns: i64,
    #[serde(default, deserialize_with = "nullable")]
    runs: HashMap<String, f64>,
}

/// What `after_response` needs from the request's check.
struct Pending {
    conv: String,
    fp: Fingerprint,
    guard_at: Option<f64>,
    body_bytes: i64,
    model: String,
}

/// A request waiting for a subagent slot: its outcome, finalised when the wait ends.
struct Waiting {
    out: Outcome,
    extra: Extra,
    /// When the check ran (the wait budget counts from here).
    started: f64,
    /// The request, its edits not applied yet (the proxy waits first, then edits).
    sending: Sending,
}

/// A request about to be sent: what applying its edits and remembering its check need.
struct Sending {
    body: Value,
    body_len: usize,
    run_id: String,
    turn_seq: i64,
    starts: bool,
    conv: String,
    model: String,
}

/// The fields `before_request` adds to the outcome.
#[derive(Clone)]
struct Extra {
    request: Value,
    request_id: String,
    turn_seq: i64,
    starts_turn: bool,
    tool_results: Vec<Value>,
}

/// The JSON host API (Send + Sync). See the module docs.
pub struct JsonEngine {
    engine: RuleEngine,
    pending: Mutex<Lru<String, Pending>>,
    waiting: Mutex<Lru<String, Waiting>>,
    turns: Mutex<Lru<String, i64>>,
    seq: AtomicU64,
    /// Random per engine: generated request ids never repeat across engines or collide with a host's ids.
    nonce: u64,
    /// The notification rate gate (state, not configuration: a re-created engine starts with an open gate).
    gate: NotifyGate,
}

/// Engines made in this process (mixed into each engine's nonce).
static ENGINES: AtomicU64 = AtomicU64::new(0);

fn nonce() -> u64 {
    use std::hash::{BuildHasher, Hasher};
    let mut h = std::collections::hash_map::RandomState::new().build_hasher();
    h.write_u64(ENGINES.fetch_add(1, Ordering::Relaxed));
    h.finish()
}

/// Streamed tool input longer than this (in characters) is hashed as raw text, not parsed (`guard.INPUT_PARSE_MAX`).
pub const INPUT_PARSE_MAX: usize = 65_536;

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

fn present(v: Option<String>) -> Option<String> {
    v.filter(|s| !s.is_empty())
}

fn to_json<T: serde::Serialize>(v: &T) -> Result<String, String> {
    serde_json::to_string(v).map_err(|e| e.to_string())
}

/// The request starts a turn: its last message is a user message with text and no tool results.
pub fn starts_turn(body: &Value) -> bool {
    let Some(last) = body.get("messages").and_then(Value::as_array).and_then(|m| m.last()) else { return false };
    if last.get("role").and_then(Value::as_str) != Some("user") {
        return false;
    }
    match last.get("content") {
        Some(Value::String(s)) => !s.trim().is_empty(),
        Some(Value::Array(blocks)) => {
            let ty = |b: &Value| b.get("type").and_then(Value::as_str).map(str::to_string);
            !blocks.iter().any(|b| ty(b).as_deref() == Some("tool_result"))
                && blocks.iter().any(|b| ty(b).as_deref() == Some("text"))
        }
        _ => false,
    }
}

/// The request's trailing user turn: the user messages at the end of `messages` and the assistant message just
/// before them (the one whose `tool_use` blocks the turn's `tool_result`s answer). `skip_trailing_non_chat`: trailing
/// messages that are neither user nor assistant (Claude Code 2.x ends with a `system` message) are skipped first;
/// without it the turn is empty when the last message is not a user message. One walk shared by the guard
/// ([`trailing_tool_results`]) and the telemetry classifier (cc-telemetry `classify`).
pub struct UserTurn<J> {
    /// The turn's messages, in order.
    pub messages: Vec<J>,
    /// The assistant message right before the turn, if any.
    pub prev_assistant: Option<J>,
}

fn role_of<J: JsonView>(m: &J) -> Option<String> {
    m.field(Key::Role).and_then(|r| match r.kind() {
        Kind::Str(s) => Some(s.into_owned()),
        _ => None,
    })
}

/// See [`UserTurn`].
pub fn trailing_user_turn<J: JsonView>(messages: &J, skip_trailing_non_chat: bool) -> UserTurn<J> {
    let n = match messages.kind() {
        Kind::Array(n) => n,
        _ => return UserTurn { messages: Vec::new(), prev_assistant: None },
    };
    let role = |i: usize| messages.item(i).and_then(|m| role_of(&m));
    let mut end = n;
    if skip_trailing_non_chat {
        while end > 0 && !matches!(role(end - 1).as_deref(), Some("user") | Some("assistant")) {
            end -= 1;
        }
    }
    let mut start = end;
    while start > 0 && role(start - 1).as_deref() == Some("user") {
        start -= 1;
    }
    let prev_assistant =
        if start > 0 && role(start - 1).as_deref() == Some("assistant") { messages.item(start - 1) } else { None };
    UserTurn { messages: (start..end).filter_map(|i| messages.item(i)).collect(), prev_assistant }
}

/// The request's tool results to note before the check, in order: `(tool_use_id, is_error)`. Anthropic: the
/// trailing user messages' ([`trailing_tool_results`]). OpenAI chat: the `tool` messages after the last assistant
/// message (`cc_shape::tool_events`; never an error, OpenAI has no flag).
pub fn tool_results_of(family: Family, body: &Value) -> Vec<(String, bool)> {
    match family {
        Family::Anthropic => trailing_tool_results(body),
        Family::OpenaiResponses => cc_shape::tool_events(family, body)
            .into_iter()
            .filter_map(|e| match e {
                ToolEvent::Result { id, is_error, .. } => Some((id, is_error)),
                ToolEvent::Start { .. } => None,
            })
            .collect(),
        Family::Gemini => {
            let list = body.get("contents").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default();
            let after = list.iter().rposition(|m| m.get("role").and_then(Value::as_str) == Some("model"));
            cc_shape::tool_events(family, body)
                .into_iter()
                .filter_map(|e| match e {
                    ToolEvent::Result { message, id, is_error } if after.is_none_or(|a| message > a) => Some((id, is_error)),
                    _ => None,
                })
                .collect()
        }
        Family::OpenaiChat | Family::CohereChat | Family::BedrockConverse => {
            let msgs = body.get("messages").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default();
            let after = msgs.iter().rposition(|m| m.get("role").and_then(Value::as_str) == Some("assistant"));
            cc_shape::tool_events(family, body)
                .into_iter()
                .filter_map(|e| match e {
                    ToolEvent::Result { message, id, is_error } if after.is_none_or(|a| message > a) => {
                        Some((id, is_error))
                    }
                    _ => None,
                })
                .collect()
        }
    }
}

/// The tool calls of a whole OpenAI chat reply's `choices`, in order: `(id, name, input)`, the input the parsed
/// `function.arguments` (the raw string when they do not parse, `{}` when absent).
pub fn openai_reply_tool_calls(choices: &Value) -> Vec<(String, String, Value)> {
    let mut out = Vec::new();
    for c in choices.as_array().map(Vec::as_slice).unwrap_or_default() {
        let calls = c.get("message").and_then(|m| m.get("tool_calls")).and_then(Value::as_array);
        for tc in calls.map(Vec::as_slice).unwrap_or_default() {
            let s = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or("").to_string();
            let f = tc.get("function");
            let input = match f.and_then(|f| f.get("arguments")) {
                Some(Value::String(t)) => tool_input(t),
                Some(other) => other.clone(),
                None => json!({}),
            };
            out.push((s(tc.get("id")), s(f.and_then(|f| f.get("name"))), input));
        }
    }
    out
}

/// The tool results in the request's trailing user messages, in order: `(tool_use_id, is_error)`. Only a literal
/// `is_error: true` counts as a failure (the proxy's `_guard_results`).
pub fn trailing_tool_results(body: &Value) -> Vec<(String, bool)> {
    let Some(msgs) = body.get("messages") else { return Vec::new() };
    let mut out = Vec::new();
    for m in trailing_user_turn(&msgs, false).messages {
        let Some(blocks) = m.get("content").and_then(Value::as_array) else { continue };
        for b in blocks {
            if b.get("type").and_then(Value::as_str) == Some("tool_result") {
                let id = match b.get("tool_use_id") {
                    Some(Value::String(s)) => s.clone(),
                    None | Some(Value::Null) => String::new(),
                    Some(other) => other.to_string(),
                };
                out.push((id, b.get("is_error") == Some(&Value::Bool(true))));
            }
        }
    }
    out
}

fn canonical(v: &Value, out: &mut String) {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            out.push('{');
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&Value::String((*k).clone()).to_string());
                out.push(':');
                canonical(&m[k.as_str()], out);
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                canonical(x, out);
            }
            out.push(']');
        }
        other => out.push_str(&other.to_string()),
    }
}

/// Hash of one tool call's input: equal inputs (whatever their key order or formatting) give equal hashes.
///
/// The values are engine-local (per-process digests): they are not the hex digests Python's `guard.input_hash`
/// gives, and must never be compared across hosts or processes, or stored.
pub fn input_hash(input: &Value) -> String {
    let mut s = String::new();
    canonical(input, &mut s);
    format!("{:016x}", piece_digests(&[("tool_input", s.as_str())])[0])
}

/// A tool call's input text as hashed: parsed JSON when it is at most [`INPUT_PARSE_MAX`] characters (formatting
/// does not matter), else (or when it is not JSON) the raw text as a string (`guard.input_hash`).
fn tool_input(input_json: &str) -> Value {
    let raw = || Value::String(input_json.to_string());
    if input_json.len() > INPUT_PARSE_MAX && input_json.chars().count() > INPUT_PARSE_MAX {
        return raw();
    }
    serde_json::from_str(input_json).unwrap_or_else(|_| raw())
}

/// Records an action's final outcome on its rule's enforced firing (the proxy's `_set_action_outcome`).
fn set_action_outcome(firings: &mut [Firing], rule_id: &str, index: usize, oc: &str) {
    if let Some(f) = firings.iter_mut().find(|f| f.rule_id == rule_id && f.mode == Mode::Enforce) {
        if let Some(slot) = f.action_outcomes.get_mut(index) {
            *slot = oc.to_string();
        }
    }
}

/// Index of a rule's `max_concurrent_subagents` action in its firing (the proxy's `_throttle_index`).
fn throttle_index(firings: &[Firing], rule_id: &str) -> Option<usize> {
    firings
        .iter()
        .find(|f| f.rule_id == rule_id)
        .and_then(|f| f.actions.iter().position(|a| a.name() == "max_concurrent_subagents"))
}

fn render(out: &Outcome, x: &Extra) -> Result<Value, String> {
    let mut v = serde_json::to_value(out).map_err(|e| e.to_string())?;
    v["request"] = x.request.clone();
    v["request_id"] = json!(x.request_id);
    v["turn_seq"] = json!(x.turn_seq);
    v["starts_turn"] = json!(x.starts_turn);
    v["tool_results"] = Value::Array(x.tool_results.clone());
    Ok(v)
}

impl JsonEngine {
    /// A new engine (default built-in rules, the bundled price table); every table holds at most `max_tracked`.
    pub fn new(max_tracked: usize) -> JsonEngine {
        let engine = RuleEngine::new(max_tracked);
        let _ = engine.set_prices(BUNDLED_PRICES); // tests pin that the bundled table parses
        let cap = max_tracked.max(1);
        JsonEngine {
            engine,
            pending: Mutex::new(Lru::new(cap)),
            waiting: Mutex::new(Lru::new(cap)),
            turns: Mutex::new(Lru::new(cap)),
            seq: AtomicU64::new(0),
            nonce: nonce(),
            gate: NotifyGate::new(),
        }
    }

    /// The underlying engine.
    pub fn engine(&self) -> &RuleEngine {
        &self.engine
    }

    /// Validates and installs a rule set: the summary as JSON, or the errors as a JSON array (nothing changes).
    pub fn load_rules(&self, json: &str) -> Result<String, String> {
        match self.engine.load_rules(json) {
            Ok(s) => to_json(&s),
            Err(errs) => Err(api::errors_json(&errs)),
        }
    }

    /// The active rule set as JSON (built-ins first).
    pub fn rules(&self) -> String {
        to_json(&self.engine.rules()).unwrap_or_else(|_| "[]".into())
    }

    /// Replaces the price table.
    pub fn set_prices(&self, json: &str) -> Result<(), String> {
        self.engine.set_prices(json)
    }

    /// Replaces the stopped run ids (a JSON array of strings).
    pub fn set_stops(&self, ids_json: &str) -> Result<(), String> {
        let ids: Vec<String> =
            serde_json::from_str(ids_json).map_err(|e| format!("stops must be a JSON array of ids: {e}"))?;
        self.engine.set_stops(ids);
        Ok(())
    }

    /// Pre-boot base of a root run: `{"root_run_id", "family_cost", "turns", "runs": {run_id: usd}}`.
    pub fn set_base(&self, base_json: &str) -> Result<(), String> {
        let b: BaseIn = serde_json::from_str(base_json).map_err(|e| format!("invalid base: {e}"))?;
        self.engine.set_base(&b.root_run_id, b.family_cost, b.turns, b.runs);
        Ok(())
    }

    /// Spend of the current day before this process started.
    pub fn set_day_base(&self, day_key: &str, cost: f64) {
        self.engine.set_day_base(day_key, cost);
    }

    /// The local UTC offset (seconds east) for day keys.
    pub fn set_day_offset(&self, seconds: i64) {
        self.engine.set_day_offset(seconds);
    }

    fn next_turn(&self, run_id: &str, starts: bool) -> i64 {
        let mut t = lock(&self.turns);
        let cur = t.get(run_id).copied().unwrap_or(0);
        let n = if starts { cur + 1 } else { cur };
        t.put(run_id.to_string(), n);
        n
    }

    /// Applies the outcome's `done` edits to `body` (all or nothing, the proxy's `_rule_edits`); returns whether the
    /// body changed.
    fn apply(&self, out: &mut Outcome, body: &mut Value, run_id: &str, turn_seq: i64, starts: bool) -> bool {
        if out.block.is_some() {
            return false;
        }
        let Outcome { edits, firings, .. } = out;
        for e in edits.iter_mut() {
            if e.action == "compress_more" && applies(&e.outcome) {
                e.outcome = COMPRESS_MORE_SKIPPED.to_string();
                set_action_outcome(firings, &e.rule_id, e.action_index, COMPRESS_MORE_SKIPPED);
            }
        }
        if !edits.iter().any(|e| applies(&e.outcome)) {
            return false;
        }
        let results = apply_edits(body, edits);
        let (mut changed, mut failed) = (false, false);
        for (e, (_, oc)) in edits.iter_mut().zip(results) {
            if applies(&e.outcome) && oc != e.outcome {
                set_action_outcome(firings, &e.rule_id, e.action_index, &oc);
                e.outcome = oc.clone();
            }
            if applies(&oc) {
                changed = true;
            } else if oc.starts_with("failed") {
                failed = true;
            }
        }
        // a turn start's edits that could not be applied: its turn-sticky copy is dropped (`_edits_failed`)
        if failed && !changed && starts {
            self.engine.edits_failed(run_id, turn_seq);
        }
        changed
    }

    /// The check before a request is sent. `ctx_json`: `{run_id, root_run_id?, turn_seq?, starts_turn?, conv?,
    /// model?, client?, subagent_type?, request_id?, tool_use_id?, now, note_tool_results?, advisory?, family?}` (`null` reads
    /// as absent). Output: the [`Outcome`] plus `request` (the edited body, or `null` when unchanged),
    /// `request_id`, `turn_seq`, `starts_turn` and `tool_results` (the outcome of each tool result noted from the
    /// body). When `throttle.slot_wait` is set (a subagent queued for a concurrency slot), `request` is `null`
    /// here — the edits are applied only once the slot is granted — and the host polls [`JsonEngine::slot_wait`],
    /// records the outcome that call finally returns instead of this one, and sends that answer's
    /// `outcome.request`, or the original body when it is `null`.
    pub fn before_request(&self, ctx_json: &str, body_json: &str) -> Result<String, String> {
        let c: ReqIn = serde_json::from_str(ctx_json).map_err(|e| format!("invalid request context: {e}"))?;
        if c.run_id.is_empty() {
            return Err("run_id is required".into());
        }
        let mut body: Value = serde_json::from_str(body_json).map_err(|e| format!("invalid request body: {e}"))?;
        let family = c.family.unwrap_or(Family::Anthropic);
        let starts = c.starts_turn.unwrap_or_else(|| match family {
            Family::Anthropic => starts_turn(&body),
            Family::OpenaiChat | Family::OpenaiResponses | Family::CohereChat | Family::BedrockConverse | Family::Gemini => cc_shape::starts_turn(family, &body),
        });
        let root = present(c.root_run_id).unwrap_or_else(|| c.run_id.clone());
        let is_sub = root != c.run_id;
        let turn_seq = c.turn_seq.unwrap_or_else(|| self.next_turn(&c.run_id, starts));
        let request_id =
            present(c.request_id).unwrap_or_else(|| format!("ccje-{:016x}-{}", self.nonce, self.seq.fetch_add(1, Ordering::Relaxed) + 1));
        let model =
            present(c.model).unwrap_or_else(|| body.get("model").and_then(Value::as_str).unwrap_or("").to_string());
        let conv = present(c.conv).unwrap_or_else(|| "main".to_string());
        let mut tool_results = Vec::new();
        if c.note_tool_results != Some(false) {
            for (id, is_error) in tool_results_of(family, &body) {
                let o = self.engine.tool_result(&c.run_id, &id, is_error, c.now);
                tool_results.push(serde_json::to_value(&o).map_err(|e| e.to_string())?);
            }
        }
        let ctx = RequestCtx {
            run_id: c.run_id.clone(),
            root_run_id: root.clone(),
            turn_seq,
            conv: conv.clone(),
            // the embedded host has no workspaces (and no checkpoint restore)
            workspace: String::new(),
            model: model.clone(),
            client: c.client,
            // the proxy passes these for subagent runs only
            subagent_type: if is_sub { c.subagent_type } else { String::new() },
            body_bytes: body_json.len() as i64,
            request_id: request_id.clone(),
            tool_use_id: if is_sub { c.tool_use_id } else { String::new() },
            now: c.now,
            starts_turn: starts,
            fingerprint: Some(fingerprint_of(&body)),
            quota: c.quota.as_ref().filter(|v| !v.is_null()).map(Value::to_string),
            context: c.context.as_ref().and_then(crate::engine::ContextFacts::from_value),
        };
        let mut out = self.engine.before_request(&ctx, &mut body);
        let throttle = out.throttle.clone().unwrap_or_default();
        // a request queued for a subagent slot is edited only once its wait ends (the proxy's order: `_rule_wait`,
        // then `_rule_edits`), so a throttle block leaves every planned edit `overridden`
        let defer = out.block.is_none() && throttle.slot_wait && !c.advisory;
        let sending = Sending { body, body_len: body_json.len(), run_id: c.run_id, turn_seq, starts, conv, model };
        let mut extra =
            Extra { request: Value::Null, request_id: request_id.clone(), turn_seq, starts_turn: starts, tool_results };
        if defer {
            let v = render(&out, &extra)?;
            lock(&self.waiting).put(request_id, Waiting { out, extra, started: c.now, sending });
            return Ok(v.to_string());
        }
        if out.block.is_none() {
            // the request starts upstream after its fixed wait: TTL evidence measures idle from there
            let shift = if c.advisory { 0.0 } else { throttle.wait_ms as f64 / 1000.0 };
            let guard_at = out.guard.as_ref().map(|g| g.at + shift);
            extra.request = self.send(&mut out, sending, &request_id, guard_at);
        }
        Ok(render(&out, &extra)?.to_string())
    }

    /// Applies a request's edits and remembers its check until its usage arrives; returns the edited body, or
    /// `null` when it is sent unchanged.
    fn send(&self, out: &mut Outcome, s: Sending, request_id: &str, guard_at: Option<f64>) -> Value {
        let Sending { mut body, body_len, run_id, turn_seq, starts, conv, model } = s;
        let changed = self.apply(out, &mut body, &run_id, turn_seq, starts);
        let sent_bytes = if changed { body.to_string().len() as i64 } else { body_len as i64 };
        let sent_model = body.get("model").and_then(Value::as_str).map(str::to_string).unwrap_or(model);
        let pending = Pending { conv, fp: fingerprint_of(&body), guard_at, body_bytes: sent_bytes, model: sent_model };
        lock(&self.pending).put(request_id.to_string(), pending);
        if changed {
            body
        } else {
            Value::Null
        }
    }

    /// One response's usage. `ctx_json`: `{run_id, root_run_id?, request_id, model?, client?, usage, content?, now,
    /// family?}` (OpenAI chat: `content` is the reply's `choices`).
    /// The request's check (by `request_id`) supplies its conversation, cache state, bytes and model sent; an
    /// unknown request id counts spend only. Output: the [`Outcome`] plus `tool_calls` (the outcome of each
    /// `tool_use` block of `content`, noted after the usage, in order).
    pub fn after_response(&self, ctx_json: &str) -> Result<String, String> {
        let c: UsageIn = serde_json::from_str(ctx_json).map_err(|e| format!("invalid usage context: {e}"))?;
        if c.run_id.is_empty() {
            return Err("run_id is required".into());
        }
        let p = lock(&self.pending).remove(&c.request_id);
        let model = present(c.model).or_else(|| p.as_ref().map(|p| p.model.clone())).unwrap_or_default();
        let ctx = UsageCtx {
            run_id: c.run_id.clone(),
            root_run_id: present(c.root_run_id).unwrap_or_else(|| c.run_id.clone()),
            model,
            client: c.client,
            conv: p.as_ref().map(|p| p.conv.clone()),
            workspace: String::new(),
            usage: c.usage,
            body_bytes: p.as_ref().map_or(0, |p| p.body_bytes),
            guard_at: p.as_ref().and_then(|p| p.guard_at),
            fingerprint: p.map(|p| p.fp),
            request_id: c.request_id,
            now: c.now,
            family: c.family,
        };
        let out = self.engine.after_response(&ctx);
        let issued: Vec<(String, String, Value)> = match c.family.unwrap_or(Family::Anthropic) {
            Family::OpenaiChat => openai_reply_tool_calls(&c.content),
            // `content` is the whole reply: the calls are in its `message`
            Family::CohereChat => openai_reply_tool_calls(&json!([{"message": c.content.get("message").cloned().unwrap_or(Value::Null)}])),
            Family::Gemini => cc_shape::gemini::reply_tool_calls(&c.content),
            // `content` is the Response object; client-executed calls and provider built-ins are the starts
            Family::OpenaiResponses => cc_shape::responses::reply_tool_events(&c.content)
                .into_iter()
                .filter_map(|e| match e {
                    ToolEvent::Start { id, name, input, .. } => Some((id, name, input)),
                    ToolEvent::Result { .. } => None,
                })
                .collect(),
            // `content` is the reply's `output.message.content` blocks
            Family::BedrockConverse => c
                .content
                .as_array()
                .map(Vec::as_slice)
                .unwrap_or_default()
                .iter()
                .filter_map(|b| b.get("toolUse"))
                .map(|u| {
                    let s = |k: &str| u.get(k).and_then(Value::as_str).unwrap_or("").to_string();
                    (s("toolUseId"), s("name"), u.get("input").cloned().unwrap_or_else(|| json!({})))
                })
                .collect(),
            Family::Anthropic => c
                .content
                .as_array()
                .map(Vec::as_slice)
                .unwrap_or_default()
                .iter()
                .filter(|b| b.get("type").and_then(Value::as_str) == Some("tool_use"))
                .map(|b| {
                    let s = |k: &str| b.get(k).and_then(Value::as_str).unwrap_or("").to_string();
                    (s("id"), s("name"), b.get("input").cloned().unwrap_or_else(|| json!({})))
                })
                .collect(),
        };
        let mut calls = Vec::new();
        for (id, name, input) in issued {
            let o = self.engine.tool_call(&c.run_id, &id, &name, &input_hash(&input), c.now);
            calls.push(serde_json::to_value(&o).map_err(|e| e.to_string())?);
        }
        let mut v = serde_json::to_value(&out).map_err(|e| e.to_string())?;
        v["tool_calls"] = Value::Array(calls);
        Ok(v.to_string())
    }

    /// A tool call the model issued; `input_json` is its input (hashed with [`input_hash`]; text that is not JSON,
    /// or longer than [`INPUT_PARSE_MAX`] characters, is hashed as raw text).
    pub fn tool_call(&self, run_id: &str, tool_use_id: &str, name: &str, input_json: &str, now: f64) -> Result<String, String> {
        to_json(&self.engine.tool_call(run_id, tool_use_id, name, &input_hash(&tool_input(input_json)), now))
    }

    /// A tool result sent back (hosts that pass `note_tool_results: false` to `before_request`).
    pub fn tool_result(&self, run_id: &str, tool_use_id: &str, is_error: bool, now: f64) -> Result<String, String> {
        to_json(&self.engine.tool_result(run_id, tool_use_id, is_error, now))
    }

    /// Indirect-injection hits withheld from a reply of `run_id` (C3 R4 RA29): a count, nothing else.
    pub fn note_indirect_injection(&self, run_id: &str, count: u64) {
        self.engine.note_indirect_injection(run_id, count);
    }

    /// The periodic tick (hosts call it every 30 s).
    pub fn tick(&self, now: f64) -> Result<String, String> {
        to_json(&self.engine.tick(now))
    }

    /// A request ended (every completion path, including blocks): its subagent slot, its pending check and its
    /// wait are released.
    pub fn request_done(&self, run_id: &str, root_run_id: &str, request_id: &str) {
        lock(&self.pending).remove(request_id);
        lock(&self.waiting).remove(request_id);
        self.engine.request_done(run_id, root_run_id, request_id);
    }

    /// A request queued for a subagent slot (`throttle.slot_wait`) asks whether it may go. The wait policy is decided
    /// here (the proxy's `_rule_wait`): the whole wait, fixed wait included, never exceeds 60 s from the check.
    ///
    /// Output: `{"state": "wait", "wait_ms"}`: sleep `wait_ms`, then call again. Otherwise the wait is over:
    /// `{"state": "go" | "over", "wait_ms": 0, "over"?: "warn" | "block", "rule_id"?, "message"?, "timed_out": bool,
    /// "block": null | message, "events": [GuardEvent], "outcome": <before_request output, final> | null}`. `go`:
    /// forward (`timed_out`: the 60 s budget ran out first; the request is forwarded, as the proxy does); `over`
    /// with `block` set: do not forward, answer with the block message; `over: warn`: forward with `message` as a
    /// warning. `events` are new guard events (the `over` warning or block); `outcome` replaces the one
    /// `before_request` returned (the throttle's `over` outcome on its firing; edits `overridden` when blocked).
    pub fn slot_wait(&self, run_id: &str, root_run_id: &str, request_id: &str, now: f64) -> Result<String, String> {
        let poll = self.engine.slot_wait(run_id, root_run_id, request_id, now);
        let started = lock(&self.waiting).get(request_id).map(|w| w.started);
        let left_ms = started.map(|s| ((s + MAX_WAIT_MS as f64 / 1000.0 - now) * 1000.0).ceil());
        if poll.state == "wait" && left_ms.is_none_or(|l| l > 0.0) {
            let ms = poll.wait_ms.clamp(1, POLL_SLEEP_MAX_MS);
            let ms = left_ms.map_or(ms, |l| ms.min(l as u64).max(1));
            return Ok(json!({"state": "wait", "wait_ms": ms}).to_string());
        }
        let timed_out = poll.state == "wait";
        let over = (poll.state == "over").then(|| poll.over.clone().unwrap_or_default());
        let blocked = over.as_deref() == Some("block");
        let rid = poll.rule_id.clone().unwrap_or_default();
        let mut events = Vec::new();
        if over.is_some() {
            events.push(GuardEvent {
                run_id: run_id.to_string(),
                root_run_id: if root_run_id.is_empty() { run_id } else { root_run_id }.to_string(),
                request_id: request_id.to_string(),
                kind: rid.clone(),
                action: if blocked { "block".into() } else { "warn".into() },
                message: poll.message.clone().unwrap_or_default(),
                usd: 0.0,
            });
        }
        let w = lock(&self.waiting).remove(request_id);
        let outcome = match w {
            None => Value::Null,
            Some(mut w) => {
                if let Some(o) = &over {
                    if let Some(i) = throttle_index(&w.out.firings, &rid) {
                        set_action_outcome(&mut w.out.firings, &rid, i, &format!("over: {o}"));
                    }
                }
                if blocked {
                    // the request is not forwarded: its edits (still as planned) did not happen (`_drop_edits`)
                    let Outcome { edits, firings, .. } = &mut w.out;
                    for e in edits.iter_mut().filter(|e| applies(&e.outcome)) {
                        e.outcome = "overridden".into();
                        set_action_outcome(firings, &e.rule_id, e.action_index, "overridden");
                    }
                } else {
                    // the request starts upstream after the whole wait: TTL evidence measures idle from there
                    let guard_at = w.out.guard.as_ref().map(|g| g.at + (now - w.started).max(0.0));
                    w.extra.request = self.send(&mut w.out, w.sending, request_id, guard_at);
                }
                render(&w.out, &w.extra)?
            }
        };
        let mut v = serde_json::to_value(&poll).map_err(|e| e.to_string())?;
        if timed_out {
            v["state"] = json!("go");
        }
        v["wait_ms"] = json!(0);
        v["timed_out"] = json!(timed_out);
        v["block"] = if blocked { json!(poll.message.clone().unwrap_or_default()) } else { Value::Null };
        v["events"] = serde_json::to_value(&events).map_err(|e| e.to_string())?;
        v["outcome"] = outcome;
        Ok(v.to_string())
    }

    /// The notification rate gate ([`NotifyGate::take`]): true when the host may send this notification now; false:
    /// record the action outcome [`crate::notify::RATE_SKIPPED`] and send nothing.
    pub fn notify_take(&self, rule_id: &str, channel: &str, scope_key: &str, now: f64) -> bool {
        self.gate.take(rule_id, channel, scope_key, now)
    }

    /// The send that [`JsonEngine::notify_take`] allowed at `at` failed ([`NotifyGate::failed`]).
    pub fn notify_failed(&self, rule_id: &str, channel: &str, scope_key: &str, at: f64) {
        self.gate.failed(rule_id, channel, scope_key, at);
    }

    /// Restart-guard status, and one session's numbers when `session` is given.
    pub fn status(&self, session: Option<&str>, now: f64) -> String {
        self.engine.status(session, now).to_string()
    }

    /// Warm main conversations, costliest re-cache first.
    pub fn active_conversations(&self, now: f64) -> String {
        self.engine.active_conversations(now).to_string()
    }

    /// Test hook for the bindings' fail-open paths (see [`RuleEngine::debug_panic_in_lock`]).
    #[doc(hidden)]
    pub fn debug_panic_in_lock(&self) {
        self.engine.debug_panic_in_lock();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::edit::EditOp;
    use crate::outcome::Edit;

    const T0: f64 = 1_791_779_400.0;

    fn engine(rules: Value) -> JsonEngine {
        let e = JsonEngine::new(100);
        e.load_rules(&rules.to_string()).unwrap();
        e
    }

    fn before(e: &JsonEngine, ctx: Value, body: &Value) -> Value {
        serde_json::from_str(&e.before_request(&ctx.to_string(), &body.to_string()).unwrap()).unwrap()
    }

    fn opus(messages: Value) -> Value {
        json!({"model": "claude-opus-5-5", "max_tokens": 100, "messages": messages})
    }

    fn mid_loop() -> Value {
        opus(json!([{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]))
    }

    /// An edit that cannot be applied to any of these bodies (message 99 does not exist).
    fn failing_edit() -> Edit {
        Edit {
            action: "add_note".into(),
            field: "messages".into(),
            value: json!("x"),
            rule_id: "note".into(),
            outcome: "done".into(),
            action_index: 0,
            op: Some(EditOp::AppendText { message: 99, text: "x".into() }),
        }
    }

    /// Whether run `r`'s turn 1 still re-applies its turn-start model switch to a loop request.
    fn turn_switch_kept(e: &JsonEngine) -> bool {
        let out = before(e, json!({"run_id": "r", "turn_seq": 1, "starts_turn": false, "now": T0 + 5.0}), &mid_loop());
        out["edits"].as_array().unwrap().iter().any(|x| x["action"] == "switch_model" && x["outcome"] == "done (turn)")
    }

    #[test]
    fn failed_edits_drop_the_turn_switch_only_on_a_turn_start() {
        let rules = json!([{"id": "sw", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
            "then": [{"action": "switch_model", "to": "claude-sonnet-5-5"}]}]);
        for (starts, kept) in [(false, true), (true, false)] {
            let e = engine(rules.clone());
            let ctx = json!({"run_id": "r", "turn_seq": 1, "starts_turn": true, "now": T0});
            before(&e, ctx, &opus(json!([{"role": "user", "content": "hi"}])));
            let mut out = Outcome { edits: vec![failing_edit()], ..Outcome::default() };
            let mut body = mid_loop();
            assert!(!e.apply(&mut out, &mut body, "r", 1, starts));
            assert!(out.edits[0].outcome.starts_with("failed"), "{:?}", out.edits[0]);
            assert_eq!(turn_switch_kept(&e), kept, "starts={starts}");
        }
    }

    fn guard_at(e: &JsonEngine, request_id: &str) -> Option<f64> {
        lock(&e.pending).get(request_id).and_then(|p| p.guard_at)
    }

    #[test]
    fn the_fixed_wait_shifts_when_the_request_starts() {
        let e = engine(json!([{"id": "slow", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude"}]},
            "then": [{"action": "delay", "seconds": 10}]}]));
        let body = opus(json!([{"role": "user", "content": "hi"}]));
        let out = before(&e, json!({"run_id": "r", "request_id": "a", "now": T0}), &body);
        assert_eq!(out["throttle"]["wait_ms"], 10_000);
        let at = out["guard"]["at"].as_f64().unwrap();
        assert_eq!(guard_at(&e, "a"), Some(at + 10.0));
        before(&e, json!({"run_id": "r2", "request_id": "b", "now": T0, "advisory": true}), &body);
        assert_eq!(guard_at(&e, "b"), Some(T0), "an advisory host sends right away");
    }

    #[test]
    fn a_slot_wait_ending_moves_the_start_to_the_end_of_the_wait() {
        let e = engine(json!([{"id": "one-sub", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
            "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 30, "over": "block"}]}]));
        let body = opus(json!([{"role": "user", "content": "task"}]));
        before(&e, json!({"run_id": "s0", "root_run_id": "root", "request_id": "a", "now": T0}), &body);
        let q = before(&e, json!({"run_id": "s1", "root_run_id": "root", "request_id": "b", "now": T0}), &body);
        assert_eq!(q["throttle"]["slot_wait"], true);
        assert_eq!(guard_at(&e, "b"), None, "remembered only once the request goes");
        e.request_done("s0", "root", "a");
        let p: Value = serde_json::from_str(&e.slot_wait("s1", "root", "b", T0 + 4.0).unwrap()).unwrap();
        assert_eq!(p["state"], "go");
        assert_eq!(guard_at(&e, "b"), Some(q["guard"]["at"].as_f64().unwrap() + 4.0));
    }

    #[test]
    fn long_tool_input_is_hashed_as_raw_text() {
        let pad = "x".repeat(INPUT_PARSE_MAX);
        let a = format!("{{\"a\": \"{pad}\"}}");
        let b = format!("{{\"a\":\"{pad}\"}}");
        assert_eq!(tool_input(&a), Value::String(a.clone()));
        assert_ne!(input_hash(&tool_input(&a)), input_hash(&tool_input(&b)), "not parsed: formatting matters");
        assert_eq!(tool_input(r#"{"a": 1}"#), json!({"a": 1}));
        assert_eq!(tool_input("not json"), json!("not json"));
    }

    #[test]
    fn generated_request_ids_differ_across_engines() {
        let body = opus(json!([{"role": "user", "content": "hi"}]));
        let a = before(&JsonEngine::new(10), json!({"run_id": "r", "now": T0}), &body);
        let b = before(&JsonEngine::new(10), json!({"run_id": "r", "now": T0}), &body);
        assert!(a["request_id"].as_str().unwrap().starts_with("ccje-"));
        assert_ne!(a["request_id"], b["request_id"]);
    }
}
