//! Node.js binding of the proxy's secret guard (`cc_safety::secret_guard`), the same decisions the Python binding
//! exposes (`secret_guard_*`): glue only. The embedded runtime already runs the guard inside `cc-embed`; these are for
//! hosts that run the engine themselves. Arguments and answers are JSON text.
use cc_safety::secret_guard::{self as sg, Decision, Trigger};
use napi_derive::napi;
use serde_json::{json, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

fn decision(d: &Decision) -> String {
    json!({"ok": true, "passed": d.passed, "action": d.action, "rule": d.rule, "blocked": d.blocked,
           "secret_action": d.secret_action, "marker": d.marker()})
    .to_string()
}

fn texts(json: &str) -> Option<Vec<String>> {
    serde_json::from_str::<Vec<String>>(json).ok()
}

fn bad() -> String {
    json!({"ok": false, "error": "invalid_request"}).to_string()
}

/// The guard's decision for one piece. `triggers_json` is the engine's `[[rule, action], ...]` or `null` for an engine
/// that cannot check with the counts (fails strict); `onSecrets` is this call's secret action (undefined: the engine's).
/// `{ok, passed, action, rule, blocked, secret_action, marker}`.
#[napi]
pub fn secret_guard_decide(triggers_json: String, passed: bool, secrets_count: u32, on_secrets: Option<String>) -> String {
    guarded(|| {
        let Ok(v) = serde_json::from_str::<Value>(&triggers_json) else { return bad() };
        let triggers: Option<Vec<Trigger>> = match v {
            Value::Null => None,
            Value::Array(items) => {
                let mut out = Vec::with_capacity(items.len());
                for i in &items {
                    match i.as_array().map(Vec::as_slice) {
                        Some([Value::String(rule), Value::String(action)]) => out.push(Trigger { rule: rule.clone(), action: action.clone() }),
                        _ => return bad(),
                    }
                }
                Some(out)
            }
            _ => return bad(),
        };
        decision(&sg::decide(triggers.as_deref().map(|t| (t, passed)), secrets_count as usize, on_secrets.as_deref()))
    })
}

/// The decision when the engine failed: a secret blocks unless `onSecrets` relaxes it.
#[napi]
pub fn secret_guard_fail_strict(secrets_count: u32, on_secrets: Option<String>) -> String {
    guarded(|| decision(&sg::fail_strict(secrets_count as usize, on_secrets.as_deref())))
}

/// A piece's `secret_guard` trace outcome, `{ok, action, decision}`.
#[napi]
pub fn secret_guard_outcome(blocked: bool, rule: String, secrets_count: u32, secret_action: String, secret_types_json: String) -> String {
    guarded(|| {
        let Some(types) = texts(&secret_types_json) else { return bad() };
        let (action, text) = sg::outcome(blocked, &rule, secrets_count as usize, &secret_action, &types);
        json!({"ok": true, "action": action, "decision": text}).to_string()
    })
}

/// A piece's `pii_vault` trace outcome, `{ok, action, decision}`.
#[napi]
pub fn secret_guard_pii_outcome(pii_count: u32, pii_redacted: bool) -> String {
    guarded(|| {
        let (action, text) = sg::pii_outcome(pii_count as usize, pii_redacted);
        json!({"ok": true, "action": action, "decision": text}).to_string()
    })
}

/// Whether a reply's guarded text is a block (`false` on a failure would allow, so a failure answers `true`).
#[napi]
pub fn secret_guard_reply_blocked(guarded_text: String) -> bool {
    catch_unwind(AssertUnwindSafe(|| sg::reply_blocked(&guarded_text))).unwrap_or(true)
}

/// The warn finding of a reply's scan: `{ok, finding: null | {count, types}}`.
#[napi]
pub fn secret_guard_reply_finding(secret_action: String, secrets_count: u32, secret_types_json: String) -> String {
    guarded(|| {
        let Some(types) = texts(&secret_types_json) else { return bad() };
        let finding = sg::reply_finding(&secret_action, secrets_count as usize, &types).map(|(count, names)| json!({"count": count, "types": names}));
        json!({"ok": true, "finding": finding}).to_string()
    })
}
