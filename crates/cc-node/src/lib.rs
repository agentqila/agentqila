//! Node.js binding of the guard rule engine: `NativeRuleEngine` and the stateless helpers, JSON text in and out.
//! Thin: every call goes to `cc_rules::host::JsonEngine` or `cc_rules::api`. Every call runs under catch_unwind:
//! a Rust panic becomes `Error("cc-rules engine panic: ...")`, which the JS host treats as "fail open".
//!
//! The C3 catalog (`cc-catalog` contracts 1-3, tokens, the failure limiter and the tool gate) is in `catalog`, in the
//! same addon; it fails closed instead. Governed handoffs (`cc-handoff-gov`) are in `handoff_gov` and fail closed too;
//! governed telemetry (`cc-telemetry`) is in `telemetry` and answers the export-nothing default on a panic. Workspace
//! budgets (`cc_rules::budget`) are in `budget`: a panic answers `engine_error` and poisons the book. The scale-out
//! decisions (`cc-scale`: counters, gauges, the freshness gate, single-use, quota facts) are in `scale`. The request and
//! reply slot walkers (`cc-shape`) are in `shape`. The A2A gateway decisions (`cc-a2a`: contract 1
//! and the gate) are in `a2a` and fail closed.
// `#[napi]` registers the exports only outside test builds, so `clippy --all-targets` would see them as unused.
#![cfg_attr(test, allow(dead_code))]

mod a2a;
mod budget;
mod catalog;
mod debug;
mod compiler;
mod embed;
mod identity;
mod scale;
mod providers;
mod capabilities;
mod shape;
mod secret_guard;
mod handoff_gov;
mod telemetry;

use cc_rules::api;
use cc_rules::host::JsonEngine;
use napi::{Error, Result, Status};
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};

/// Token for `armTestPanic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-rules: panic on the next engine call (tests only)";

fn guarded<T>(f: impl FnOnce() -> std::result::Result<T, String>) -> Result<T> {
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(Ok(v)) => Ok(v),
        Ok(Err(msg)) => Err(Error::new(Status::InvalidArg, msg)),
        Err(p) => {
            let msg = p
                .downcast_ref::<&str>()
                .map(|s| (*s).to_string())
                .or_else(|| p.downcast_ref::<String>().cloned())
                .unwrap_or_else(|| "unknown panic".to_string());
            Err(Error::new(Status::GenericFailure, format!("cc-rules engine panic: {msg}")))
        }
    }
}

/// The rule engine (see `cc_rules::host::JsonEngine`).
#[napi]
pub struct NativeRuleEngine {
    inner: JsonEngine,
    test_panic: AtomicBool,
}

impl NativeRuleEngine {
    fn call<T>(&self, f: impl FnOnce(&JsonEngine) -> std::result::Result<T, String>) -> Result<T> {
        guarded(|| {
            if self.test_panic.swap(false, Ordering::SeqCst) {
                self.inner.debug_panic_in_lock();
            }
            f(&self.inner)
        })
    }
}

#[napi]
impl NativeRuleEngine {
    /// A new engine with the default built-in rules and the bundled price table.
    #[napi(constructor)]
    pub fn new(max_tracked: Option<u32>) -> Self {
        NativeRuleEngine { inner: JsonEngine::new(max_tracked.unwrap_or(10_000) as usize), test_panic: AtomicBool::new(false) }
    }
    /// Tests only: the next engine call panics inside the engine's lock.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(Error::new(Status::InvalidArg, "not a test".to_string()));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }
    #[napi]
    pub fn load_rules(&self, json: String) -> Result<String> {
        self.call(|e| e.load_rules(&json))
    }
    #[napi]
    pub fn rules(&self) -> Result<String> {
        self.call(|e| Ok(e.rules()))
    }
    #[napi]
    pub fn set_prices(&self, json: String) -> Result<()> {
        self.call(|e| e.set_prices(&json))
    }
    #[napi]
    pub fn set_stops(&self, ids_json: String) -> Result<()> {
        self.call(|e| e.set_stops(&ids_json))
    }
    #[napi]
    pub fn set_base(&self, base_json: String) -> Result<()> {
        self.call(|e| e.set_base(&base_json))
    }
    #[napi]
    pub fn set_day_base(&self, day_key: String, cost: f64) -> Result<()> {
        self.call(|e| {
            e.set_day_base(&day_key, cost);
            Ok(())
        })
    }
    #[napi]
    pub fn set_day_offset(&self, seconds: i64) -> Result<()> {
        self.call(|e| {
            e.set_day_offset(seconds);
            Ok(())
        })
    }
    #[napi]
    pub fn before_request(&self, ctx_json: String, body_json: String) -> Result<String> {
        self.call(|e| e.before_request(&ctx_json, &body_json))
    }
    #[napi]
    pub fn after_response(&self, ctx_json: String) -> Result<String> {
        self.call(|e| e.after_response(&ctx_json))
    }
    #[napi]
    pub fn tool_call(&self, run_id: String, tool_use_id: String, name: String, input_json: String, now: f64) -> Result<String> {
        self.call(|e| e.tool_call(&run_id, &tool_use_id, &name, &input_json, now))
    }
    #[napi]
    pub fn tool_result(&self, run_id: String, tool_use_id: String, is_error: bool, now: f64) -> Result<String> {
        self.call(|e| e.tool_result(&run_id, &tool_use_id, is_error, now))
    }
    #[napi]
    pub fn note_indirect_injection(&self, run_id: String, count: u32) -> Result<()> {
        self.call(|e| {
            e.note_indirect_injection(&run_id, u64::from(count));
            Ok(())
        })
    }
    #[napi]
    pub fn tick(&self, now: f64) -> Result<String> {
        self.call(|e| e.tick(now))
    }
    #[napi]
    pub fn request_done(&self, run_id: String, root_run_id: String, request_id: String) -> Result<()> {
        self.call(|e| {
            e.request_done(&run_id, &root_run_id, &request_id);
            Ok(())
        })
    }
    #[napi]
    pub fn slot_wait(&self, run_id: String, root_run_id: String, request_id: String, now: f64) -> Result<String> {
        self.call(|e| e.slot_wait(&run_id, &root_run_id, &request_id, now))
    }
    /// The notification rate gate (`JsonEngine::notify_take`): false means record "skipped: rate", send nothing.
    #[napi]
    pub fn notify_take(&self, rule_id: String, channel: String, scope_key: String, now: f64) -> Result<bool> {
        self.call(|e| Ok(e.notify_take(&rule_id, &channel, &scope_key, now)))
    }
    /// The send allowed at `at` failed: its slot re-opens after the failure cooldown.
    #[napi]
    pub fn notify_failed(&self, rule_id: String, channel: String, scope_key: String, at: f64) -> Result<()> {
        self.call(|e| {
            e.notify_failed(&rule_id, &channel, &scope_key, at);
            Ok(())
        })
    }
    #[napi]
    pub fn status(&self, session: Option<String>, now: f64) -> Result<String> {
        self.call(|e| Ok(e.status(session.as_deref(), now)))
    }
    #[napi]
    pub fn active_conversations(&self, now: f64) -> Result<String> {
        self.call(|e| Ok(e.active_conversations(now)))
    }
}

/// Validates a rule set: `{"ok", "errors", "count"}` as JSON.
#[napi]
pub fn rules_validate(json: String) -> Result<String> {
    guarded(|| Ok(api::validate_json(&json)))
}

/// One rule in plain words; throws with the errors JSON array as the message when invalid.
#[napi]
pub fn rules_describe(rule_json: String) -> Result<String> {
    guarded(|| api::describe_rule(&rule_json).map_err(|errs| api::errors_json(&errs)))
}

/// The catalogue as JSON.
#[napi]
pub fn rules_catalogue() -> Result<String> {
    guarded(|| Ok(api::catalogue_json()))
}

/// What a rule's `repeat` means at `value` of its watched metric (JSON); throws with the errors when invalid.
#[napi]
pub fn rules_repeat_view(rule_json: String, value: f64) -> Result<String> {
    guarded(|| api::repeat_view_json(&rule_json, value))
}

/// The builder templates as JSON.
#[napi]
pub fn rules_templates() -> Result<String> {
    guarded(|| Ok(api::templates_json()))
}

/// One notification's text and webhook body (`cc_rules::notify`): `{"text", "payload"}` as JSON.
#[napi]
pub fn rules_notify_message(input_json: String) -> Result<String> {
    guarded(|| cc_rules::notify::notify_message_json(&input_json))
}

/// A gateway reply's content-free facts (`cc_rules::reconcile`): JSON text.
#[napi]
pub fn rules_reconcile_facts(kind: String, headers_json: String) -> Result<String> {
    guarded(|| api::reply_facts_json(&kind, &headers_json))
}

/// One page of a gateway's spend logs, allow-listed fields only (`cc_rules::reconcile`).
#[napi]
pub fn rules_reconcile_parse(kind: String, page: String) -> Result<String> {
    guarded(|| api::parse_logs_json(&kind, &page))
}

/// One page of spend logs with each row marked against CC's own gateway keys (`cc_rules::reconcile`).
#[napi]
pub fn rules_reconcile_parse_keyed(kind: String, page: String, keys_json: String) -> Result<String> {
    guarded(|| api::parse_logs_keyed_json(&kind, &page, &keys_json))
}

/// CC rows against gateway rows (`cc_rules::reconcile`): the report as JSON text.
#[napi]
pub fn rules_reconcile_run(cc_rows: String, gw_rows: String, prices: String, params: String) -> Result<String> {
    guarded(|| api::reconcile_json(&cc_rows, &gw_rows, &prices, &params))
}
