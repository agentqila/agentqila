//! JSON-in / JSON-out wrapper over [`Debugger`], shared by every binding (Python, Node): one mutex, text in, text out.
//! Bindings call these and add nothing but type conversion and panic handling.
use crate::auth::{authorize, AuthRequest};
use crate::breakpoint::parse;
use crate::debugger::{Action, Admission, Authz, Config, Debugger, HoldCtx, Poll, Release, ResolveError};
use crate::facts::RequestFacts;
use cc_catalog::Snapshot;
use serde_json::{json, Value};
use std::sync::{Mutex, MutexGuard};

/// A [`Debugger`] behind a lock with a JSON interface. Errors are `{"ok": false, "error": code, ...}`.
#[derive(Debug, Default)]
pub struct JsonDebugger {
    inner: Mutex<Debugger>,
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn ok(mut v: Value) -> String {
    if let Some(o) = v.as_object_mut() {
        o.insert("ok".into(), json!(true));
    }
    v.to_string()
}

impl JsonDebugger {
    /// A debugger with the default settings (off).
    pub fn new() -> Self {
        Self::default()
    }

    fn lock(&self) -> MutexGuard<'_, Debugger> {
        // a panic in another call must not turn every later call into a panic: the state is plain data
        self.inner.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Replaces the settings (`{"enabled", "timeout_s", "on_timeout": "reject"|"release", "max_paused"}`; absent
    /// fields keep their defaults). Answers the settings.
    pub fn configure(&self, config_json: &str, actor: &str, reason: &str, now: f64) -> String {
        let Ok(cfg) = serde_json::from_str::<Config>(config_json) else { return err("invalid_config") };
        if !(cfg.timeout_s.is_finite() && (0.0..=3600.0).contains(&cfg.timeout_s)) || cfg.max_paused == 0 || cfg.max_paused > 1024 {
            return err("invalid_config");
        }
        self.lock().set_config(cfg.clone(), actor, reason, now);
        ok(json!({"config": cfg}))
    }

    /// The settings.
    pub fn config(&self) -> String {
        ok(json!({"config": self.lock().config()}))
    }

    /// Validates a breakpoint list and says whom to ask before it is set: `{"ok", "targets": [{workspace, namespace,
    /// owner}]}`, or `{"ok": false, "error": "invalid_breakpoints", "errors": [...]}`.
    pub fn plan_breakpoints(&self, breakpoints_json: &str, clear_stop_json: &str) -> String {
        let list = match parse(breakpoints_json) {
            Ok(l) => l,
            Err(errors) => return json!({"ok": false, "error": "invalid_breakpoints", "errors": errors}).to_string(),
        };
        let Ok(clear) = serde_json::from_str::<Vec<String>>(clear_stop_json) else { return err("invalid_request") };
        ok(json!({"targets": self.lock().breakpoint_targets(&list, &clear)}))
    }

    /// Replaces the breakpoints (validated again) and clears the stop of the `clear_stop` sessions. The caller
    /// has been authorised for every target `plan_breakpoints` named.
    pub fn set_breakpoints(&self, breakpoints_json: &str, clear_stop_json: &str, actor: &str, reason: &str, now: f64) -> String {
        let list = match parse(breakpoints_json) {
            Ok(l) => l,
            Err(errors) => return json!({"ok": false, "error": "invalid_breakpoints", "errors": errors}).to_string(),
        };
        let Ok(clear) = serde_json::from_str::<Vec<String>>(clear_stop_json) else { return err("invalid_request") };
        let n = list.len();
        self.lock().set_breakpoints(list, &clear, actor, reason, now);
        ok(json!({"count": n}))
    }

    /// The breakpoints as JSON.
    pub fn breakpoints(&self) -> String {
        ok(json!({"breakpoints": self.lock().breakpoints()}))
    }

    /// Decides whether a request may leave: `{"ok", "decision": "pass"}`, `{"decision": "hold", "id", "reason"}` or
    /// `{"decision": "reject", "code", "message"}`. An engine problem is `{"ok": false}`: the host must refuse.
    pub fn admit(&self, facts_json: &str, ctx_json: &str, now: f64) -> String {
        let Ok(facts) = serde_json::from_str::<RequestFacts>(facts_json) else { return err("invalid_facts") };
        let Ok(ctx) = serde_json::from_str::<HoldCtx>(ctx_json) else { return err("invalid_ctx") };
        match self.lock().admit(&facts, &ctx, now) {
            Admission::Pass => ok(json!({"decision": "pass"})),
            Admission::Hold { id, reason } => ok(json!({"decision": "hold", "id": id, "reason": reason})),
            Admission::Reject { code, message } => ok(json!({
                "decision": "reject", "code": code, "message": message,
                "trace": {"component": "debug_hold", "action": "blocked", "decision": format!("refused: {code}"),
                          "duration_ms": 0.0, "detail": {"code": code}},
            })),
        }
    }

    /// Waits for a held request: `{"state": "waiting", "remaining_s"}`, `{"state": "released", "action": "forward",
    /// "edited", "trace"}`, `{"state": "released", "action": "reject", "code", "message", "trace"}` or `{"state":
    /// "gone"}`. `trace` is the `debug_hold` trace step (`component`, `action`, `decision`, `duration_ms`, `detail`).
    pub fn poll(&self, id: &str, now: f64) -> String {
        let mut d = self.lock();
        let mut out = match d.poll(id, now) {
            Poll::Waiting { remaining_s } => return ok(json!({"state": "waiting", "remaining_s": remaining_s})),
            Poll::Released(Release::Forward { edited }) => json!({"state": "released", "action": "forward", "edited": edited}),
            Poll::Released(Release::Reject { code, message }) => json!({"state": "released", "action": "reject", "code": code, "message": message}),
            Poll::Gone => return ok(json!({"state": "gone"})),
        };
        if let (Some(step), Some(o)) = (d.take_trace_step(id), out.as_object_mut()) {
            o.insert("trace".into(), step);
        }
        ok(out)
    }

    /// The handoff checkpoint a stop of this held id asked for, once: `{"ok", "draft", "session", "run_id"}` (the
    /// draft is a `cc-handoff-gov` `PackageDraft`) or `not_found`.
    pub fn take_checkpoint(&self, id: &str) -> String {
        match self.lock().take_checkpoint_draft(id) {
            Some(v) => ok(v),
            None => err("not_found"),
        }
    }

    /// Records how the checkpoint went: `code` empty = sealed and stored as `package_id`, else why not.
    #[allow(clippy::too_many_arguments)]
    pub fn record_checkpoint(&self, held_id: &str, session: &str, run_id: &str, actor: &str, package_id: &str, code: &str, now: f64) {
        self.lock().record_checkpoint(held_id, session, run_id, actor, package_id, code, now);
    }

    /// Whom to ask before resolving or reading one held request: `{"ok", "target": {...}}` or `not_found`.
    pub fn target_of(&self, id: &str) -> String {
        match self.lock().target_of(id) {
            Some(t) => ok(json!({"target": t})),
            None => err("not_found"),
        }
    }

    /// Every held request with the person to ask for it: `{"ok", "held": [{"id", "target"}]}`.
    pub fn held_targets(&self) -> String {
        let held: Vec<Value> = self.lock().held_targets().into_iter().map(|(id, t)| json!({"id": id, "target": t})).collect();
        ok(json!({"held": held}))
    }

    /// The held requests, oldest first, as content-free views. `only_ids_json` (a JSON array of ids) limits the list
    /// to what the caller may read; `include_content` adds the recorded text where the host recorded it.
    pub fn list(&self, now: f64, include_content: bool, only_ids_json: Option<&str>) -> String {
        let only: Option<Vec<String>> = match only_ids_json {
            Some(j) => match serde_json::from_str(j) {
                Ok(v) => Some(v),
                Err(_) => return err("invalid_request"),
            },
            None => None,
        };
        let views: Vec<Value> = self
            .lock()
            .list(now, include_content)
            .into_iter()
            .filter(|v| only.as_ref().is_none_or(|ids| ids.iter().any(|i| v["id"] == *i)))
            .collect();
        ok(json!({"paused": views}))
    }

    /// Resolves a held request with the caller's authorisation (`{"allowed", "reason"}` from [`authorize`]):
    /// `{"ok": true}`, `{"ok": false, "error": "not_found"}` or `{"ok": false, "error": "unauthorised", "reason"}`.
    pub fn resolve(&self, id: &str, action: &str, actor: &str, authz_json: &str, now: f64) -> String {
        let Ok(action) = serde_json::from_value::<Action>(json!(action)) else { return err("invalid_action") };
        let Ok(authz) = serde_json::from_str::<Authz>(authz_json) else { return err("invalid_authz") };
        match self.lock().resolve(id, action, actor, &authz, now) {
            Ok(()) => ok(json!({})),
            Err(ResolveError::NotFound) => err("not_found"),
            Err(ResolveError::Unauthorised(reason)) => json!({"ok": false, "error": "unauthorised", "reason": reason}).to_string(),
        }
    }

    /// Records a denial decided before a held request was reached (a breakpoint change, a read).
    pub fn record_denied(&self, actor: &str, what: &str, reason: &str, now: f64) {
        self.lock().record_denied(actor, what, reason, now);
    }

    /// The audit events since the last call, as a JSON array.
    pub fn drain_events(&self) -> String {
        serde_json::to_string(&self.lock().drain_events()).unwrap_or_else(|_| "[]".into())
    }

    /// A session's state, or `{"ok": false, "error": "not_found"}`.
    pub fn session(&self, key: &str) -> String {
        match self.lock().session(key) {
            Some(s) => ok(json!({"session": s})),
            None => err("not_found"),
        }
    }
}

/// [`authorize`] with JSON in and out: the request is an [`AuthRequest`]; the answer `{"ok", "allowed", "reason",
/// "needs", "chain_failed"}`. Any problem with the request is a denial (`allowed: false`), never a pass.
pub fn authorize_json(snap: &Snapshot, request_json: &str) -> String {
    match serde_json::from_str::<AuthRequest>(request_json) {
        Ok(req) => {
            let d = authorize(snap, &req);
            ok(json!({"allowed": d.allowed, "reason": d.reason, "needs": d.needs, "chain_failed": d.chain_failed}))
        }
        Err(_) => json!({"ok": false, "allowed": false, "reason": "invalid_request", "error": "invalid_request"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse_out(s: String) -> Value {
        serde_json::from_str(&s).unwrap()
    }

    fn facts(turn: i64) -> String {
        json!({"run_id": "r1", "session": "s1", "model": "claude-opus-5", "turn": turn, "bytes_original": 100, "bytes_sent": 80}).to_string()
    }

    const ALL: &str = r#"[{"id":"all","scope":"all","on":"every_request"}]"#;
    const GRANT: &str = r#"{"allowed":true,"reason":"grant"}"#;

    #[test]
    fn json_round_trip_pass_hold_step_continue() {
        let d = JsonDebugger::new();
        assert_eq!(parse_out(d.admit(&facts(1), "{}", 1.0))["decision"], "pass", "off by default");
        d.configure(r#"{"enabled":true}"#, "a", "grant", 0.0);
        assert_eq!(parse_out(d.set_breakpoints(ALL, "[]", "a", "grant", 0.0))["count"], 1);
        let held = parse_out(d.admit(&facts(1), r#"{"owner":"ann","workspace":"ws_fin","namespace":"ns_pay"}"#, 1.0));
        assert_eq!(held["decision"], "hold");
        let id = held["id"].as_str().unwrap().to_string();
        assert_eq!(parse_out(d.poll(&id, 2.0))["state"], "waiting");
        assert_eq!(parse_out(d.target_of(&id))["target"]["namespace"], "ns_pay");
        let list = parse_out(d.list(2.0, false, None));
        assert_eq!(list["paused"][0]["id"], id.as_str());
        assert_eq!(parse_out(d.list(2.0, false, Some("[]")))["paused"].as_array().unwrap().len(), 0);
        assert_eq!(parse_out(d.resolve(&id, "step", "ann", GRANT, 3.0))["ok"], true);
        let rel = parse_out(d.poll(&id, 3.0));
        assert_eq!((rel["state"].as_str(), rel["action"].as_str()), (Some("released"), Some("forward")));
        assert_eq!(parse_out(d.admit(&facts(2), "{}", 4.0))["decision"], "hold");
        let kinds: Vec<String> = parse_out(format!("{{\"e\":{}}}", d.drain_events()))["e"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| e["kind"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(kinds, ["config", "breakpoints", "pause", "step", "pause"]);
    }

    #[test]
    fn bad_input_is_an_error_not_a_pass() {
        let d = JsonDebugger::new();
        for out in [
            d.configure("nope", "a", "r", 0.0),
            d.configure(r#"{"timeout_s": -1}"#, "a", "r", 0.0),
            d.configure(r#"{"max_paused": 0}"#, "a", "r", 0.0),
            d.admit("nope", "{}", 0.0),
            d.admit("{}", "nope", 0.0),
            d.resolve("dbg_1", "explode", "a", GRANT, 0.0),
            d.resolve("dbg_1", "step", "a", "nope", 0.0),
        ] {
            assert_eq!(parse_out(out)["ok"], false);
        }
        let bad = parse_out(d.plan_breakpoints(r#"[{"id":"x","scope":"all","on":"when"}]"#, "[]"));
        assert_eq!((bad["ok"].clone(), bad["error"].clone()), (json!(false), json!("invalid_breakpoints")));
        assert!(bad["errors"][0].as_str().unwrap().contains("needs a condition"));
    }

    #[test]
    fn plan_names_the_people_to_ask() {
        let d = JsonDebugger::new();
        d.configure(r#"{"enabled":true}"#, "a", "r", 0.0);
        let planned = parse_out(d.plan_breakpoints(ALL, "[]"));
        assert_eq!(planned["targets"][0]["namespace"], Value::Null);
    }

    #[test]
    fn unauthorised_resolve_is_reported_with_the_reason() {
        let d = JsonDebugger::new();
        d.configure(r#"{"enabled":true}"#, "a", "r", 0.0);
        d.set_breakpoints(ALL, "[]", "a", "r", 0.0);
        let id = parse_out(d.admit(&facts(1), "{}", 1.0))["id"].as_str().unwrap().to_string();
        let r = parse_out(d.resolve(&id, "continue", "eve", r#"{"allowed":false,"reason":"no_grant"}"#, 2.0));
        assert_eq!((r["error"].clone(), r["reason"].clone()), (json!("unauthorised"), json!("no_grant")));
        assert_eq!(parse_out(d.poll(&id, 2.0))["state"], "waiting");
    }

    #[test]
    fn authorize_json_denies_what_it_cannot_read() {
        let snap = Snapshot::from_json("shared", r#"[{"id":"org_default","name":"A"}]"#, 1).unwrap();
        let r = parse_out(authorize_json(&snap, "garbage"));
        assert_eq!((r["allowed"].clone(), r["reason"].clone()), (json!(false), json!("invalid_request")));
        let r = parse_out(authorize_json(&snap, r#"{"action":"change","chain":[{"sub":"adm","role":"admin"}]}"#));
        assert_eq!((r["allowed"].clone(), r["reason"].clone()), (json!(true), json!("role_admin")));
    }
}
