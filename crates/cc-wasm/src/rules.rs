//! Guard rule engine exports (feature `rules`). Thin: every function calls `cc_rules::api` (and, from Task 7,
//! `cc_rules::host`); no rule logic here.
use cc_rules::api;
use wasm_bindgen::prelude::*;

/// Validates a rule set (array, `{"rules": [...]}` or one rule): `{"ok", "errors", "count"}` as JSON.
#[wasm_bindgen]
pub fn rules_validate(json: &str) -> String {
    api::validate_json(json)
}

/// One rule in plain words. Throws an `Error` whose message is the JSON array of errors when the rule is invalid.
#[wasm_bindgen]
pub fn rules_describe(rule_json: &str) -> Result<String, JsError> {
    api::describe_rule(rule_json).map_err(|errs| JsError::new(&api::errors_json(&errs)))
}

/// The metric/action catalogue as JSON.
#[wasm_bindgen]
pub fn rules_catalogue() -> String {
    api::catalogue_json()
}

/// What a rule's `repeat` means at `value` of its watched metric (JSON: repeat, applies, metric, limit, level,
/// next_at). Throws with the errors JSON array as the message when the rule is invalid.
#[wasm_bindgen]
pub fn rules_repeat_view(rule_json: &str, value: f64) -> Result<String, JsError> {
    api::repeat_view_json(rule_json, value).map_err(|e| JsError::new(&e))
}

/// The builder templates as JSON.
#[wasm_bindgen]
pub fn rules_templates() -> String {
    api::templates_json()
}

/// One notification's text and webhook body (`cc_rules::notify`): `{"text", "payload"}` as JSON. Throws on input
/// that is not a JSON object.
#[wasm_bindgen]
pub fn rules_notify_message(input_json: &str) -> Result<String, JsError> {
    cc_rules::notify::notify_message_json(input_json).map_err(|e| JsError::new(&e))
}

use cc_rules::host::JsonEngine;

fn js(r: Result<String, String>) -> Result<String, JsError> {
    r.map_err(|e| JsError::new(&e))
}

fn js_unit(r: Result<(), String>) -> Result<(), JsError> {
    r.map_err(|e| JsError::new(&e))
}

/// The rule engine for edge workers, Deno and the browser: JSON text in and out, all behaviour in
/// `cc_rules::host::JsonEngine` (this class only marshals). The host passes the time (`now`, epoch seconds).
///
/// Host loop for one request:
/// 1. `beforeRequest(ctx, body)`. If `block` is set, the request is refused (record the outcome, call `requestDone`).
/// 2. Unless `ctx.advisory` is true, sleep `throttle.wait_ms` (already capped at 60 s).
/// 3. If `throttle.slot_wait` is set the request is queued for a subagent slot: `request` is `null` and its edits are
///    still `done` (planned, not applied). Keep calling `slotWait` (sleeping `wait_ms` between calls while `state` is
///    `"wait"`); the final answer carries `outcome` (the finalised `beforeRequest` output, with the edits applied) and
///    `block` / `over` / `events`. Record that `outcome` instead of the first one, and send its `request`, or the
///    original body when that is `null`.
/// 4. Otherwise send `request`, or the original body when it is `null`.
/// 5. On every completion path call `requestDone`; on a response call `afterResponse` with the usage.
///
/// Errors are thrown `Error`s whose message is the error text (for `loadRules`, the JSON array of rule errors).
/// A WebAssembly trap (`WebAssembly.RuntimeError`, e.g. an engine bug or out-of-memory) poisons the instance:
/// callers must discard the engine and create a new one (its counters start from zero; replay `setPrices`,
/// `setDayOffset`, `setStops`, `setBase`, `setDayBase` and `loadRules`).
#[wasm_bindgen]
pub struct RuleEngine {
    inner: JsonEngine,
}

#[wasm_bindgen]
impl RuleEngine {
    /// A new engine with the default built-in rules and the bundled price table. `maxTracked` bounds the tracked
    /// runs, requests and tool calls (default 10000).
    #[wasm_bindgen(constructor)]
    pub fn new(max_tracked: Option<u32>) -> RuleEngine {
        RuleEngine { inner: JsonEngine::new(max_tracked.unwrap_or(10_000) as usize) }
    }
    /// Validates and installs a rule set; returns the summary JSON. Throws the errors JSON array and keeps the
    /// previous set on any error.
    #[wasm_bindgen(js_name = loadRules)]
    pub fn load_rules(&self, json: &str) -> Result<String, JsError> {
        js(self.inner.load_rules(json))
    }
    /// The active rule set as JSON.
    pub fn rules(&self) -> String {
        self.inner.rules()
    }
    /// Replaces the price table (JSON).
    #[wasm_bindgen(js_name = setPrices)]
    pub fn set_prices(&self, json: &str) -> Result<(), JsError> {
        js_unit(self.inner.set_prices(json))
    }
    /// Replaces the stopped run ids (JSON array of strings).
    #[wasm_bindgen(js_name = setStops)]
    pub fn set_stops(&self, ids_json: &str) -> Result<(), JsError> {
        js_unit(self.inner.set_stops(ids_json))
    }
    /// Pre-boot base of a root run (JSON `{root_run_id, family_cost?, turns?, runs?}`).
    #[wasm_bindgen(js_name = setBase)]
    pub fn set_base(&self, base_json: &str) -> Result<(), JsError> {
        js_unit(self.inner.set_base(base_json))
    }
    /// Spend of the current day before this process started.
    #[wasm_bindgen(js_name = setDayBase)]
    pub fn set_day_base(&self, day_key: &str, cost: f64) {
        self.inner.set_day_base(day_key, cost)
    }
    /// The local UTC offset in seconds east.
    #[wasm_bindgen(js_name = setDayOffset)]
    pub fn set_day_offset(&self, seconds: i32) {
        self.inner.set_day_offset(seconds as i64)
    }
    /// The check before a request. `ctxJson`: `{run_id, root_run_id?, turn_seq?, starts_turn?, conv?, model?,
    /// client?, subagent_type?, request_id?, tool_use_id?, now, note_tool_results?, advisory?}`; `bodyJson`: the raw
    /// request. Returns the outcome JSON plus `request` (edited body or `null` when unchanged, always `null` while
    /// queued for a slot), `request_id`, `turn_seq`, `starts_turn` and `tool_results` (one outcome per tool_result
    /// block of the body).
    #[wasm_bindgen(js_name = beforeRequest)]
    pub fn before_request(&self, ctx_json: &str, body_json: &str) -> Result<String, JsError> {
        js(self.inner.before_request(ctx_json, body_json))
    }
    /// One response's usage. `ctxJson`: `{run_id, root_run_id?, request_id, model?, client?, usage, content?, now}`.
    /// Returns the outcome JSON plus `tool_calls` (one outcome per `tool_use` block of `content`).
    #[wasm_bindgen(js_name = afterResponse)]
    pub fn after_response(&self, ctx_json: &str) -> Result<String, JsError> {
        js(self.inner.after_response(ctx_json))
    }
    /// A tool call the model issued (`inputJson` is the tool input as JSON).
    #[wasm_bindgen(js_name = toolCall)]
    pub fn tool_call(&self, run_id: &str, tool_use_id: &str, name: &str, input_json: &str, now: f64) -> Result<String, JsError> {
        js(self.inner.tool_call(run_id, tool_use_id, name, input_json, now))
    }
    /// A tool result sent back.
    #[wasm_bindgen(js_name = toolResult)]
    pub fn tool_result(&self, run_id: &str, tool_use_id: &str, is_error: bool, now: f64) -> Result<String, JsError> {
        js(self.inner.tool_result(run_id, tool_use_id, is_error, now))
    }
    /// The periodic tick.
    pub fn tick(&self, now: f64) -> Result<String, JsError> {
        js(self.inner.tick(now))
    }
    /// Indirect-injection hits withheld from a reply of the run (a count): the run's fact `request.indirect_injection`.
    #[wasm_bindgen(js_name = noteIndirectInjection)]
    pub fn note_indirect_injection(&self, run_id: &str, count: u32) {
        self.inner.note_indirect_injection(run_id, u64::from(count))
    }
    /// A request ended (call on every completion path, including blocked ones).
    #[wasm_bindgen(js_name = requestDone)]
    pub fn request_done(&self, run_id: &str, root_run_id: &str, request_id: &str) {
        self.inner.request_done(run_id, root_run_id, request_id)
    }
    /// A request queued for a subagent slot asks whether it may go: `{state: "wait"|"go"|"over", wait_ms, over?,
    /// message?, timed_out, block, events, outcome}`. Sleep `wait_ms` while `state` is `"wait"`; the final answer's
    /// `outcome` (when not `null`) replaces the `beforeRequest` output and its `request` (or the original body when
    /// `null`) is what to send.
    #[wasm_bindgen(js_name = slotWait)]
    pub fn slot_wait(&self, run_id: &str, root_run_id: &str, request_id: &str, now: f64) -> Result<String, JsError> {
        js(self.inner.slot_wait(run_id, root_run_id, request_id, now))
    }
    /// The notification rate gate: `false` means record the outcome "skipped: rate" and send nothing.
    #[wasm_bindgen(js_name = notifyTake)]
    pub fn notify_take(&self, rule_id: &str, channel: &str, scope_key: &str, now: f64) -> bool {
        self.inner.notify_take(rule_id, channel, scope_key, now)
    }
    /// The send `notifyTake` allowed at `at` failed: its slot re-opens after the failure cooldown (10 s).
    #[wasm_bindgen(js_name = notifyFailed)]
    pub fn notify_failed(&self, rule_id: &str, channel: &str, scope_key: &str, at: f64) {
        self.inner.notify_failed(rule_id, channel, scope_key, at)
    }
    /// Restart-guard status (JSON) for a session, or for all when `session` is undefined.
    pub fn status(&self, session: Option<String>, now: f64) -> String {
        self.inner.status(session.as_deref(), now)
    }
    /// Warm main conversations (JSON).
    #[wasm_bindgen(js_name = activeConversations)]
    pub fn active_conversations(&self, now: f64) -> String {
        self.inner.active_conversations(now)
    }
}
