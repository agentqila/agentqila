//! Node.js binding of the A2A gateway decisions (`cc-a2a`): glue only, for conformance (no Node host serves A2A).
//! JSON text crosses the boundary; `sdk/nodejs/a2a.js` turns it into objects.
//!
//! Fail closed: every call runs under catch_unwind. A panic inside the gate answers `{"ok": false, "error":
//! "engine_error"}` (a refusal) and poisons the gate, so every later call answers the same.
use napi::{Error, Result, Status};
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;
/// The token `armTestPanic` needs (tests only).
const TEST_PANIC_TOKEN: &str = "cc-a2a: panic on the next gate call (tests only)";

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

fn code_error(code: &str) -> Error {
    Error::new(Status::InvalidArg, code.to_string())
}

/// One contract 1 request (`cc_a2a::handle`) -> its JSON answer.
#[napi(js_name = "a2aHandle")]
pub fn a2a_handle(request: String) -> String {
    guarded(|| cc_a2a::handle(&request))
}

/// The contract versions `a2aHandle` answers.
#[napi(js_name = "a2aContracts")]
pub fn a2a_contracts() -> Vec<u32> {
    cc_a2a::api::SUPPORTED_CONTRACTS
        .iter()
        .map(|&v| v as u32)
        .collect()
}

/// The A2A gate of one gateway request (`cc_a2a::A2aGate`): JSON text in and out, a mutex inside.
#[napi(js_name = "A2aGate")]
pub struct NodeA2aGate {
    inner: Mutex<cc_a2a::A2aGate>,
    test_panic: AtomicBool,
}

impl NodeA2aGate {
    fn wrap(g: std::result::Result<cc_a2a::A2aGate, &'static str>) -> Result<Self> {
        let g = g.map_err(code_error)?;
        Ok(NodeA2aGate {
            inner: Mutex::new(g),
            test_panic: AtomicBool::new(false),
        })
    }

    fn call(&self, f: impl FnOnce(&mut cc_a2a::A2aGate) -> String) -> String {
        guarded(|| {
            let Ok(mut g) = self.inner.lock() else {
                return ENGINE_ERROR.to_string();
            };
            if self.test_panic.swap(false, Ordering::SeqCst) {
                panic!("cc-a2a: test panic inside the gate");
            }
            f(&mut g)
        })
    }
}

#[napi]
impl NodeA2aGate {
    /// `new A2aGate(stateJson)`. Throws `invalid_state`.
    #[napi(constructor)]
    pub fn new(state_json: String) -> Result<Self> {
        Self::wrap(
            catch_unwind(AssertUnwindSafe(|| cc_a2a::A2aGate::new(&state_json)))
                .unwrap_or(Err("engine_error")),
        )
    }

    /// Tests and fixtures only (`A2aGate._seeded`): ids and push tokens drawn from `seed` (deterministic, never
    /// secret); needs the exact test token, else throws `not_a_test`.
    #[napi(factory, js_name = "_seeded")]
    pub fn seeded(state_json: String, seed: u32, token: String) -> Result<Self> {
        Self::wrap(
            catch_unwind(AssertUnwindSafe(|| {
                cc_a2a::A2aGate::seeded(&state_json, u64::from(seed), &token)
            }))
            .unwrap_or(Err("engine_error")),
        )
    }

    /// Tests only: the next gate call panics inside the gate's lock. Needs the exact token.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(code_error("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// The caller's request and its headers (JSON object) -> `{"ok", "action": "lookup" | "answer", ...}`.
    #[napi]
    pub fn prepare(&self, message: String, headers_json: String) -> String {
        self.call(|g| g.prepare(&message, &headers_json))
    }

    /// A forwarded method with the host's lookups and the task's counters (JSON, or "null").
    #[napi]
    pub fn decide(&self, lookups_json: String, counters_json: String) -> String {
        self.call(|g| g.decide(&lookups_json, &counters_json))
    }

    /// The import results of the reported packages.
    #[napi]
    pub fn apply_packages(&self, results_json: String) -> String {
        self.call(|g| g.apply_packages(&results_json))
    }

    /// `ListTasks` from the caller's task rows.
    #[napi]
    pub fn list_tasks(&self, rows_json: String) -> String {
        self.call(|g| g.list_tasks(&rows_json))
    }

    /// The push-config methods with the host's lookups.
    #[napi]
    pub fn push_config(&self, lookups_json: String) -> String {
        self.call(|g| g.push_config(&lookups_json))
    }

    /// `GetExtendedAgentCard` from the approved snapshot, republished at `gatewayUrl`.
    #[napi]
    pub fn extended_card(&self, snapshot_json: String, gateway_url: String) -> String {
        self.call(|g| g.extended_card(&snapshot_json, &gateway_url))
    }

    /// The upstream's JSON answer -> `{"ok", "message", "created", "states", "records"}`.
    #[napi]
    pub fn server(&self, message: String) -> String {
        self.call(|g| g.server(&message))
    }

    /// One SSE event's data -> `{"ok", "action", "data", "before", "created", "states", "records"}`.
    #[napi]
    pub fn event(&self, data: String) -> String {
        self.call(|g| g.event(&data))
    }

    /// The end of the stream -> `{"ok", "events", "records"}`.
    #[napi]
    pub fn finish(&self) -> String {
        self.call(|g| g.finish())
    }
}
