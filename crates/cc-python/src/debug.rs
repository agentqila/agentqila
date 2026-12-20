//! Python binding for debug mode (`cc-debug`): glue only. JSON text crosses the boundary and every decision is made
//! in Rust. A panic answers `{"ok": false, "error": "engine_error"}`, which the proxy treats as "refuse the request"
//! (fail closed); the engine's lock recovers from poisoning, so it keeps working after a caught panic.
#![allow(clippy::useless_conversion)]

use crate::catalog::PyCatalogSnapshot;
use cc_debug::JsonDebugger;
use pyo3::prelude::*;
use std::panic::{catch_unwind, AssertUnwindSafe};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// The debugger of one proxy: breakpoints, sessions and held requests behind one lock.
#[pyclass(name = "DebugEngine", frozen)]
pub struct PyDebugEngine {
    inner: JsonDebugger,
}

#[pymethods]
impl PyDebugEngine {
    #[new]
    fn new() -> Self {
        PyDebugEngine { inner: JsonDebugger::new() }
    }

    /// Replaces the settings (`{"enabled", "timeout_s", "on_timeout", "max_paused"}` JSON); answers the settings.
    fn configure(&self, config_json: &str, actor: &str, reason: &str, now: f64) -> String {
        guarded(|| self.inner.configure(config_json, actor, reason, now))
    }

    /// The settings.
    fn config(&self) -> String {
        guarded(|| self.inner.config())
    }

    /// Validates breakpoints and names the targets to authorise before they are set.
    fn plan_breakpoints(&self, breakpoints_json: &str, clear_stop_json: &str) -> String {
        guarded(|| self.inner.plan_breakpoints(breakpoints_json, clear_stop_json))
    }

    /// Replaces the breakpoints; clears the stop of the `clear_stop` sessions.
    fn set_breakpoints(&self, breakpoints_json: &str, clear_stop_json: &str, actor: &str, reason: &str, now: f64) -> String {
        guarded(|| self.inner.set_breakpoints(breakpoints_json, clear_stop_json, actor, reason, now))
    }

    /// The breakpoints.
    fn breakpoints(&self) -> String {
        guarded(|| self.inner.breakpoints())
    }

    /// Decides whether a request may leave: pass, hold or reject.
    fn admit(&self, facts_json: &str, ctx_json: &str, now: f64) -> String {
        guarded(|| self.inner.admit(facts_json, ctx_json, now))
    }

    /// Waits for a held request: waiting, released or gone.
    fn poll(&self, id: &str, now: f64) -> String {
        guarded(|| self.inner.poll(id, now))
    }

    /// Whom to ask before resolving or reading one held request.
    fn target_of(&self, id: &str) -> String {
        guarded(|| self.inner.target_of(id))
    }

    /// Every held request with the target to authorise it against.
    fn held_targets(&self) -> String {
        guarded(|| self.inner.held_targets())
    }

    /// The held requests as content-free views.
    #[pyo3(signature = (now, include_content=false, only_ids_json=None))]
    fn list(&self, now: f64, include_content: bool, only_ids_json: Option<String>) -> String {
        guarded(|| self.inner.list(now, include_content, only_ids_json.as_deref()))
    }

    /// Resolves a held request with the caller's authorisation JSON.
    fn resolve(&self, id: &str, action: &str, actor: &str, authz_json: &str, now: f64) -> String {
        guarded(|| self.inner.resolve(id, action, actor, authz_json, now))
    }

    /// Records a denial decided before a held request was reached.
    fn record_denied(&self, actor: &str, what: &str, reason: &str, now: f64) {
        let _ = catch_unwind(AssertUnwindSafe(|| self.inner.record_denied(actor, what, reason, now)));
    }

    /// The handoff checkpoint a stop asked for (once): `{ok, draft, session, run_id}`.
    fn take_checkpoint(&self, id: &str) -> String {
        guarded(|| self.inner.take_checkpoint(id))
    }

    /// Records how the checkpoint went (`code` empty: sealed as `package_id`).
    #[allow(clippy::too_many_arguments)]
    fn record_checkpoint(&self, held_id: &str, session: &str, run_id: &str, actor: &str, package_id: &str, code: &str, now: f64) {
        let _ = catch_unwind(AssertUnwindSafe(|| self.inner.record_checkpoint(held_id, session, run_id, actor, package_id, code, now)));
    }

    /// The audit events since the last call (JSON array).
    fn drain_events(&self) -> String {
        guarded(|| self.inner.drain_events())
    }

    /// One session's state.
    fn session(&self, key: &str) -> String {
        guarded(|| self.inner.session(key))
    }
}

/// May this chain do this on the debugger? `request_json` is `{"action": "read_paused"|"read_content"|"change",
/// "workspace", "namespace"?, "owner"?, "chain": [principal2]}`, decided by `cc-catalog` against the snapshot.
#[pyfunction]
pub fn debug_authorize(py: Python<'_>, snapshot: &PyCatalogSnapshot, request_json: String) -> String {
    let snap = snapshot.snapshot();
    py.detach(move || guarded(|| cc_debug::host::authorize_json(&snap, &request_json)))
}

/// Add the debug mode functions and classes to `_core`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyDebugEngine>()?;
    m.add_function(wrap_pyfunction!(debug_authorize, m)?)?;
    Ok(())
}
