//! Python binding of the A2A gateway decisions (`cc-a2a`): glue only. JSON text crosses the boundary and every
//! decision is made in Rust; the GIL is released around each call.
//!
//! - `a2a_handle(request)`: contract 1 (`cc_a2a::handle`: card snapshots, diffs, republishing, the method check, ids,
//!   parts, the push URL rule).
//! - `A2aGate(state_json)`: the gate of one gateway request (`cc_a2a::A2aGate`). A panic answers
//!   `{"ok": false, "error": "engine_error"}` (a refusal) and poisons the gate: every later call answers the same.

// pyo3 0.22's #[pymethods] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;
/// The token `_arm_test_panic` needs (tests only).
pub const A2A_TEST_PANIC_TOKEN: &str = "cc-a2a: panic on the next gate call (tests only)";

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// One contract 1 request (`cc_a2a::handle`) -> its JSON answer.
#[pyfunction]
pub fn a2a_handle(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_a2a::handle(&request)))
}

/// The contract versions `a2a_handle` answers.
#[pyfunction]
pub fn a2a_contracts() -> Vec<u64> {
    cc_a2a::api::SUPPORTED_CONTRACTS.to_vec()
}

/// The A2A gate of one gateway request: JSON text in and out, the GIL released, a mutex inside.
#[pyclass(name = "A2aGate", frozen)]
pub struct PyA2aGate {
    inner: Mutex<cc_a2a::A2aGate>,
    test_panic: AtomicBool,
}

impl PyA2aGate {
    fn wrap(g: Result<cc_a2a::A2aGate, &'static str>) -> PyResult<Self> {
        let g = g.map_err(PyValueError::new_err)?;
        Ok(PyA2aGate {
            inner: Mutex::new(g),
            test_panic: AtomicBool::new(false),
        })
    }

    fn call(
        &self,
        py: Python<'_>,
        f: impl FnOnce(&mut cc_a2a::A2aGate) -> String + Send,
    ) -> String {
        py.detach(|| {
            guarded(|| {
                let Ok(mut g) = self.inner.lock() else {
                    return ENGINE_ERROR.to_string();
                };
                if self.test_panic.swap(false, Ordering::SeqCst) {
                    panic!("cc-a2a: test panic inside the gate");
                }
                f(&mut g)
            })
        })
    }
}

#[pymethods]
impl PyA2aGate {
    /// `A2aGate(state_json)`. ValueError("invalid_state") otherwise.
    #[new]
    fn new(py: Python<'_>, state_json: String) -> PyResult<Self> {
        let g = py.detach(move || {
            catch_unwind(AssertUnwindSafe(|| cc_a2a::A2aGate::new(&state_json)))
                .unwrap_or(Err("engine_error"))
        });
        Self::wrap(g)
    }

    /// Tests and fixtures only: ids and push tokens drawn from `seed` (deterministic, never secret); needs the exact
    /// `A2A_TEST_IDS_TOKEN`, else ValueError("not_a_test").
    #[staticmethod]
    fn _seeded(state_json: &str, seed: u64, token: &str) -> PyResult<Self> {
        Self::wrap(
            catch_unwind(AssertUnwindSafe(|| {
                cc_a2a::A2aGate::seeded(state_json, seed, token)
            }))
            .unwrap_or(Err("engine_error")),
        )
    }

    /// Tests only: the next gate call panics inside the gate's lock. Needs the exact token.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != A2A_TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// The caller's request and its headers (JSON object) -> `{"ok", "action": "lookup" | "answer", ...}`.
    fn prepare(&self, py: Python<'_>, message: String, headers_json: String) -> String {
        self.call(py, move |g| g.prepare(&message, &headers_json))
    }

    /// A forwarded method with the host's lookups and the task's counters (JSON, or "null").
    fn decide(&self, py: Python<'_>, lookups_json: String, counters_json: String) -> String {
        self.call(py, move |g| g.decide(&lookups_json, &counters_json))
    }

    /// The import results of the reported packages.
    fn apply_packages(&self, py: Python<'_>, results_json: String) -> String {
        self.call(py, move |g| g.apply_packages(&results_json))
    }

    /// `ListTasks` from the caller's task rows.
    fn list_tasks(&self, py: Python<'_>, rows_json: String) -> String {
        self.call(py, move |g| g.list_tasks(&rows_json))
    }

    /// The push-config methods with the host's lookups.
    fn push_config(&self, py: Python<'_>, lookups_json: String) -> String {
        self.call(py, move |g| g.push_config(&lookups_json))
    }

    /// `GetExtendedAgentCard` from the approved snapshot, republished at `gateway_url`.
    fn extended_card(&self, py: Python<'_>, snapshot_json: String, gateway_url: String) -> String {
        self.call(py, move |g| g.extended_card(&snapshot_json, &gateway_url))
    }

    /// The upstream's JSON answer -> `{"ok", "message", "created", "states", "records"}`.
    fn server(&self, py: Python<'_>, message: String) -> String {
        self.call(py, move |g| g.server(&message))
    }

    /// One SSE event's data -> `{"ok", "action": "pass" | "drop", "data", "before", "created", "states", "records"}`.
    fn event(&self, py: Python<'_>, data: String) -> String {
        self.call(py, move |g| g.event(&data))
    }

    /// The end of the stream -> `{"ok", "events", "records"}`.
    fn finish(&self, py: Python<'_>) -> String {
        self.call(py, |g| g.finish())
    }
}

/// Add the A2A functions and classes to `_core`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(a2a_handle, m)?)?;
    m.add_function(wrap_pyfunction!(a2a_contracts, m)?)?;
    m.add("A2A_TEST_PANIC_TOKEN", A2A_TEST_PANIC_TOKEN)?;
    m.add("A2A_TEST_IDS_TOKEN", cc_a2a::gate::TEST_IDS_TOKEN)?;
    m.add_class::<PyA2aGate>()?;
    Ok(())
}
