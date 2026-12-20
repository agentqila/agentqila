//! Node.js binding of debug mode (`cc-debug`): glue only. JSON text crosses the boundary and every decision is made in
//! Rust. A panic answers `{"ok": false, "error": "engine_error"}`, which a host treats as "refuse the request" (fail
//! closed); the engine's lock recovers from poisoning, so it keeps working after a caught panic.
use crate::catalog::CatalogSnapshot;
use cc_debug::JsonDebugger;
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// The debugger of one process: breakpoints, sessions and held requests behind one lock.
#[napi(js_name = "NativeDebugger")]
pub struct NativeDebugger {
    inner: JsonDebugger,
}

#[napi]
impl NativeDebugger {
    /// A debugger with the default settings (off).
    #[napi(constructor)]
    pub fn new() -> Self {
        NativeDebugger { inner: JsonDebugger::new() }
    }

    /// Replaces the settings (`{"enabled", "timeout_s", "on_timeout", "max_paused"}` JSON); answers the settings.
    #[napi]
    pub fn configure(&self, config_json: String, actor: String, reason: String, now: f64) -> String {
        guarded(|| self.inner.configure(&config_json, &actor, &reason, now))
    }

    /// The settings.
    #[napi]
    pub fn config(&self) -> String {
        guarded(|| self.inner.config())
    }

    /// Validates breakpoints and names the targets to authorise before they are set.
    #[napi]
    pub fn plan_breakpoints(&self, breakpoints_json: String, clear_stop_json: String) -> String {
        guarded(|| self.inner.plan_breakpoints(&breakpoints_json, &clear_stop_json))
    }

    /// Replaces the breakpoints; clears the stop of the `clear_stop` sessions.
    #[napi]
    pub fn set_breakpoints(&self, breakpoints_json: String, clear_stop_json: String, actor: String, reason: String, now: f64) -> String {
        guarded(|| self.inner.set_breakpoints(&breakpoints_json, &clear_stop_json, &actor, &reason, now))
    }

    /// The breakpoints.
    #[napi]
    pub fn breakpoints(&self) -> String {
        guarded(|| self.inner.breakpoints())
    }

    /// Decides whether a request may leave: pass, hold or reject.
    #[napi]
    pub fn admit(&self, facts_json: String, ctx_json: String, now: f64) -> String {
        guarded(|| self.inner.admit(&facts_json, &ctx_json, now))
    }

    /// Waits for a held request: waiting, released or gone.
    #[napi]
    pub fn poll(&self, id: String, now: f64) -> String {
        guarded(|| self.inner.poll(&id, now))
    }

    /// Whom to ask before resolving or reading one held request.
    #[napi]
    pub fn target_of(&self, id: String) -> String {
        guarded(|| self.inner.target_of(&id))
    }

    /// Every held request with the target to authorise it against.
    #[napi]
    pub fn held_targets(&self) -> String {
        guarded(|| self.inner.held_targets())
    }

    /// The held requests as content-free views.
    #[napi]
    pub fn list(&self, now: f64, include_content: Option<bool>, only_ids_json: Option<String>) -> String {
        guarded(|| self.inner.list(now, include_content.unwrap_or(false), only_ids_json.as_deref()))
    }

    /// Resolves a held request with the caller's authorisation JSON.
    #[napi]
    pub fn resolve(&self, id: String, action: String, actor: String, authz_json: String, now: f64) -> String {
        guarded(|| self.inner.resolve(&id, &action, &actor, &authz_json, now))
    }

    /// Records a denial decided before a held request was reached.
    #[napi]
    pub fn record_denied(&self, actor: String, what: String, reason: String, now: f64) {
        let _ = catch_unwind(AssertUnwindSafe(|| self.inner.record_denied(&actor, &what, &reason, now)));
    }

    /// The handoff checkpoint a stop asked for (once): `{ok, draft, session, run_id}`.
    #[napi]
    pub fn take_checkpoint(&self, id: String) -> String {
        guarded(|| self.inner.take_checkpoint(&id))
    }

    /// Records how the checkpoint went (`code` empty: sealed as `package_id`).
    #[napi]
    #[allow(clippy::too_many_arguments)]
    pub fn record_checkpoint(&self, held_id: String, session: String, run_id: String, actor: String, package_id: String, code: String, now: f64) {
        let _ = catch_unwind(AssertUnwindSafe(|| self.inner.record_checkpoint(&held_id, &session, &run_id, &actor, &package_id, &code, now)));
    }

    /// The audit events since the last call (JSON array).
    #[napi]
    pub fn drain_events(&self) -> String {
        guarded(|| self.inner.drain_events())
    }

    /// One session's state.
    #[napi]
    pub fn session(&self, key: String) -> String {
        guarded(|| self.inner.session(&key))
    }
}

impl Default for NativeDebugger {
    fn default() -> Self {
        Self::new()
    }
}

/// May this chain do this on the debugger? `requestJson` is `{"action": "read_paused"|"read_content"|"change",
/// "workspace", "namespace"?, "owner"?, "chain": [principal2]}`, decided by `cc-catalog` against the snapshot.
#[napi]
pub fn debug_authorize(snapshot: &CatalogSnapshot, request_json: String) -> String {
    let snap = snapshot.snapshot();
    guarded(|| cc_debug::host::authorize_json(&snap, &request_json))
}
