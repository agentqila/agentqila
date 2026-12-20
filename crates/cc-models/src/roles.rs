//! The six model roles, binding validation, `role_bind` and the fail-open resolution.

use crate::presets::provider;
use crate::{conn, err, guard, num, s};
use serde_json::{json, Value};

pub const HANDLING_BY_RANK: [&str; 3] = ["metadata_only", "redacted", "full"];

pub fn handling_rank(h: &str) -> Option<usize> {
    HANDLING_BY_RANK.iter().position(|x| *x == h)
}

/// One role.
pub struct RoleSpec {
    pub id: &'static str,
    pub label: &'static str,
    pub summary: &'static str,
    /// The least handling the role needs to do its job.
    pub needs: &'static str,
    /// Carries the application's own traffic: the guard does not decide it.
    pub exempt: bool,
    /// What happens when the model cannot be used: `deterministic` (fail open to the deterministic path), `skip` (no
    /// result this time) or `error` (the caller sees the failure).
    pub fail_mode: &'static str,
    /// Off until an admin turns it on.
    pub default_off: bool,
    pub default_timeout_s: f64,
}

pub static ROLES: [RoleSpec; 7] = [
    RoleSpec { id: "upstream", label: "Upstream", summary: "The agent's own model traffic.", needs: "full", exempt: true, fail_mode: "error", default_off: false, default_timeout_s: 120.0 },
    RoleSpec { id: "judge", label: "Judge", summary: "Scores sessions for evaluation.", needs: "redacted", exempt: false, fail_mode: "skip", default_off: false, default_timeout_s: 60.0 },
    RoleSpec { id: "compressor", label: "Compressor", summary: "A small model that summarises content to save tokens.", needs: "full", exempt: false, fail_mode: "deterministic", default_off: true, default_timeout_s: 20.0 },
    RoleSpec { id: "classifier", label: "Classifier", summary: "Tells what kind of content a block is (includes the Jev model).", needs: "full", exempt: false, fail_mode: "deterministic", default_off: false, default_timeout_s: 120.0 },
    RoleSpec { id: "router", label: "Router", summary: "Chooses a model or a compression level per request.", needs: "metadata_only", exempt: false, fail_mode: "deterministic", default_off: true, default_timeout_s: 5.0 },
    RoleSpec { id: "embedder", label: "Embedder", summary: "Turns text into vectors for similarity.", needs: "full", exempt: false, fail_mode: "deterministic", default_off: true, default_timeout_s: 20.0 },
    RoleSpec { id: "shadow", label: "Shadow run", summary: "Re-sends a sampled request uncompressed to measure the real saving (spends money; off).", needs: "full", exempt: false, fail_mode: "skip", default_off: true, default_timeout_s: 120.0 },
];

pub fn role_spec(id: &str) -> Option<&'static RoleSpec> {
    ROLES.iter().find(|r| r.id == id)
}

pub fn role_table() -> Value {
    Value::Array(
        ROLES
            .iter()
            .map(|r| {
                json!({"id": r.id, "label": r.label, "summary": r.summary, "needs_handling": r.needs, "guard_exempt": r.exempt,
                       "fail_mode": r.fail_mode, "default_off": r.default_off, "default_timeout_s": r.default_timeout_s,
                       "has_fallback": true})
            })
            .collect(),
    )
}

fn push(v: &mut Vec<Value>, field: &str, code: &str, msg: &str) {
    v.push(err(field, code, msg));
}

/// Shape of a binding (no connection needed): role, model, caps, timeout, fallback reference.
pub fn validate_binding(b: &Value) -> Value {
    let mut errors = vec![];
    let role = s(b, "role");
    if role_spec(role).is_none() {
        push(&mut errors, "role", "bad_role", "Pick a role from the list.");
    }
    if s(b, "connection_id").trim().is_empty() {
        push(&mut errors, "connection_id", "connection_required", "Pick a model connection.");
    }
    let model = s(b, "model").trim();
    if model.is_empty() || model.chars().count() > 200 {
        push(&mut errors, "model", "model_required", "Pick or enter a model.");
    }
    if conn::looks_secret(model) {
        push(&mut errors, "model", "secret_value_not_allowed", "That looks like a secret value.");
    }
    if let Some(h) = b.get("handling").and_then(Value::as_str) {
        if handling_rank(h).is_none() {
            push(&mut errors, "handling", "bad_handling", "Pick metadata only, redacted or full.");
        }
    }
    if let Some(v) = b.get("spend_cap_usd_day") {
        if !v.is_null() && !v.as_f64().map_or(false, |f| f.is_finite() && (0.0..=10000.0).contains(&f)) {
            push(&mut errors, "spend_cap_usd_day", "bad_spend_cap", "A daily cap is 0 to 10000 USD, or blank for none.");
        }
    }
    if let Some(v) = b.get("timeout_s") {
        if !v.is_null() && !v.as_f64().map_or(false, |f| (1.0..=600.0).contains(&f)) {
            push(&mut errors, "timeout_s", "bad_timeout", "A timeout is 1 to 600 seconds.");
        }
    }
    if let Some(f) = b.get("fallback").filter(|f| !f.is_null()) {
        if s(f, "connection_id").is_empty() || s(f, "model").trim().is_empty() {
            push(&mut errors, "fallback", "bad_fallback", "A fallback names a connection and a model, or is none.");
        } else if s(f, "connection_id") == s(b, "connection_id") && s(f, "model") == s(b, "model") {
            push(&mut errors, "fallback", "fallback_same_as_primary", "The fallback must differ from the primary.");
        }
    }
    json!({"valid": errors.is_empty(), "errors": errors})
}

pub fn validate_binding_op(v: &Value) -> Value {
    validate_binding(v.get("binding").unwrap_or(v))
}

/// Checks that apply to one `(connection, model)` serving a role. Returns `(deny_code, reason, handling, warnings)`.
fn check_target(role: &'static RoleSpec, c: &Value, model: &str, requested: Option<&str>, policy: &Value) -> Result<(String, Vec<Value>), (String, String)> {
    let cv = conn::validate(c);
    if cv["valid"] != true {
        return Err(("connection_invalid".into(), "The model connection is not valid.".into()));
    }
    let n = &cv["normalized"];
    if n["enabled"] == false {
        return Err(("connection_disabled".into(), "The model connection is turned off.".into()));
    }
    let pid = s(n, "provider");
    if provider(pid).map_or(false, |p| p.lacks.contains(&role.id)) {
        return Err(("provider_lacks_role".into(), format!("{pid} has no API for the {} role.", role.label)));
    }
    if model.trim().is_empty() {
        return Err(("model_required".into(), "A model is required.".into()));
    }
    let mut warnings = vec![];
    let models: Vec<&str> = n["models"].as_array().map(|a| a.iter().filter_map(Value::as_str).collect()).unwrap_or_default();
    if models.is_empty() {
        warnings.push(err("model", "model_not_checked", "The connection lists no models, so the name was not checked."));
    } else if !models.contains(&model) {
        return Err(("model_not_in_connection".into(), "That model is not in the connection's list.".into()));
    }
    let class = s(n, "data_class");
    let g = guard::decide(role.id, class, requested, &guard::with_connection(policy, n));
    if g["allow"] != true {
        return Err((s(&g, "code").to_string(), s(&g, "reason").to_string()));
    }
    if !role.exempt && class != "local" && conn::price(n, model).is_none() {
        if role.id == "judge" || role.id == "shadow" {
            return Err(("price_required".into(), "A hosted judge or shadow run needs a known price so its spend can be capped.".into()));
        }
        warnings.push(err("cost_table", "price_unknown", "The price of this model is unknown, so its cost is shown as unknown and spend cannot be capped."));
    }
    Ok((s(&g, "handling").to_string(), warnings))
}

/// May this role be bound to this connection and model for this scope, and at what handling?
pub fn role_bind(v: &Value) -> Value {
    let b = v.get("binding").unwrap_or(&Value::Null);
    let shape = validate_binding(b);
    if shape["valid"] != true {
        let first = &shape["errors"][0];
        return json!({"allow": false, "code": first["code"], "reason": first["message"], "errors": shape["errors"], "warnings": [], "handling": "metadata_only"});
    }
    let role = role_spec(s(b, "role")).expect("validated");
    let policy = v.get("policy").unwrap_or(&Value::Null);
    let requested = b.get("handling").and_then(Value::as_str);
    let c = v.get("connection").unwrap_or(&Value::Null);
    let (handling, mut warnings) = match check_target(role, c, s(b, "model"), requested, policy) {
        Ok(x) => x,
        Err((code, reason)) => return json!({"allow": false, "code": code, "reason": reason, "errors": [], "warnings": [], "handling": "metadata_only"}),
    };
    if let Some(f) = b.get("fallback").filter(|f| !f.is_null()) {
        let fc = v.get("fallback_connection").unwrap_or(&Value::Null);
        match check_target(role, fc, s(f, "model"), requested, policy) {
            Ok((_, w)) => warnings.extend(w),
            Err((code, reason)) => {
                return json!({"allow": false, "code": format!("fallback_{code}"), "reason": format!("Fallback: {reason}"), "errors": [], "warnings": [], "handling": "metadata_only"})
            }
        }
    }
    let cap = num(b, "spend_cap_usd_day");
    let class = conn::validate(c)["normalized"]["data_class"].as_str().unwrap_or("").to_string();
    if !role.exempt && cap.is_none() && class == "third_party" {
        warnings.push(err("spend_cap_usd_day", "no_spend_cap", "No daily spend cap is set for a third party model."));
    }
    json!({"allow": true, "code": "ok", "reason": "Allowed.", "errors": [], "warnings": warnings, "handling": handling,
           "fail_mode": role.fail_mode, "timeout_s": num(b, "timeout_s").unwrap_or(role.default_timeout_s)})
}

pub fn role_bind_op(v: &Value) -> Value {
    role_bind(v)
}

fn scope_rank(k: &str) -> u8 {
    match k {
        "agent" => 0,
        "application" => 1,
        "workspace" => 2,
        "department" => 3,
        "org" => 4,
        _ => 5,
    }
}

fn target_view(c: &Value, model: &str) -> Value {
    let n = conn::validate(c);
    let n = if n["valid"] == true { &n["normalized"] } else { c };
    let (pi, po) = conn::price(c, model).map(|(i, o)| (json!(i), json!(o))).unwrap_or((Value::Null, Value::Null));
    json!({"connection_id": s(c, "connection_id"), "provider": s(n, "provider"), "model": model, "endpoint": conn::effective_endpoint(n),
           "credential_ref": if s(n, "credential").is_empty() { s(c, "credential_ref") } else { s(n, "credential") }, "data_class": s(n, "data_class"), "content_allowed": s(n, "content_allowed"),
           "price_in": pi, "price_out": po})
}

/// Which model serves a role for the caller's scope chain? `bindings` are stored rows (role, scope_kind, connection_id, model, fallback,
/// handling, enabled, caps), `connections` the rows they point at. The narrowest enabled binding whose connection exists and is on wins.
/// A role is the ONLY way a judge names a model: no binding means `{found: false}` and the caller does not call anything.
pub fn resolve_role(v: &Value) -> Value {
    let role = s(v, "role");
    let conns = v.get("connections").and_then(Value::as_array).cloned().unwrap_or_default();
    let by_id = |id: &str| conns.iter().find(|c| s(c, "connection_id") == id).cloned();
    let mut cands: Vec<&Value> = v.get("bindings").and_then(Value::as_array).map(|a| a.iter().filter(|b| s(b, "role") == role && b["enabled"] != false).collect()).unwrap_or_default();
    cands.sort_by_key(|b| scope_rank(s(b, "scope_kind")));
    for b in cands {
        let Some(c) = by_id(s(b, "connection_id")) else { continue };
        if c["enabled"] == false {
            continue;
        }
        let mut out = target_view(&c, s(b, "model"));
        let o = out.as_object_mut().unwrap();
        o.insert("found".into(), json!(true));
        o.insert("binding_id".into(), b.get("binding_id").cloned().unwrap_or(Value::Null));
        o.insert("scope_kind".into(), b.get("scope_kind").cloned().unwrap_or(Value::Null));
        o.insert("handling".into(), json!(b.get("handling").and_then(Value::as_str).unwrap_or("metadata_only")));
        o.insert("spend_cap_usd_day".into(), b.get("spend_cap_usd_day").cloned().unwrap_or(Value::Null));
        o.insert("timeout_s".into(), b.get("timeout_s").cloned().unwrap_or(Value::Null));
        let fb = b.get("fallback").filter(|f| f.is_object()).and_then(|f| by_id(s(f, "connection_id")).filter(|fc| fc["enabled"] != false).map(|fc| target_view(&fc, s(&b["fallback"], "model"))));
        o.insert("fallback".into(), fb.unwrap_or(Value::Null));
        return out;
    }
    json!({"found": false, "code": "no_binding", "reason": format!("No model is bound to the {role} role. Set one in Model connections.")})
}

pub fn resolve_role_op(v: &Value) -> Value {
    resolve_role(v)
}

/// At call time: which model serves this request, given the health of the primary and the fallback?
/// Statuses: `ok`, `timeout`, `error`, `unhealthy`, `over_budget`, `guard_denied`, `none` (no fallback).
pub fn resolve_attempt(role: &str, primary: &str, fallback: &str) -> Value {
    let Some(spec) = role_spec(role) else {
        return json!({"action": "error", "reason": "bad_role", "counted": true});
    };
    if primary == "ok" {
        return json!({"action": "use_primary", "reason": "ok", "counted": false});
    }
    if fallback == "ok" {
        return json!({"action": "use_fallback", "reason": primary, "counted": true});
    }
    let action = match spec.fail_mode {
        "deterministic" => "fail_open_deterministic",
        "skip" => "skip",
        _ => "error",
    };
    json!({"action": action, "reason": primary, "counted": true})
}

pub fn resolve_attempt_op(v: &Value) -> Value {
    let f = s(v, "fallback");
    resolve_attempt(s(v, "role"), s(v, "primary"), if f.is_empty() { "none" } else { f })
}

#[cfg(test)]
mod resolve_role_tests {
    use super::*;

    fn conn(id: &str, on: bool) -> Value {
        json!({"connection_id": id, "provider": "anthropic", "data_class": "third_party", "content_allowed": "redacted", "enabled": on,
               "credential_ref": "env:K", "models": ["m1"], "cost_table": {"m1": {"price_in": 3.0, "price_out": 15.0}}})
    }

    #[test]
    fn narrowest_enabled_binding_wins_and_carries_price() {
        let v = json!({"role": "judge", "connections": [conn("a", true), conn("b", true)], "bindings": [
            {"role": "judge", "scope_kind": "org", "connection_id": "a", "model": "m1", "handling": "redacted"},
            {"role": "judge", "scope_kind": "workspace", "connection_id": "b", "model": "m1", "handling": "redacted",
             "fallback": {"connection_id": "a", "model": "m1"}},
            {"role": "compressor", "scope_kind": "agent", "connection_id": "a", "model": "m1"}]});
        let r = resolve_role(&v);
        assert_eq!(r["found"], true);
        assert_eq!(r["connection_id"], "b");
        assert_eq!(r["price_in"], 3.0);
        assert_eq!(r["fallback"]["connection_id"], "a");
    }

    #[test]
    fn disabled_or_missing_is_skipped_and_none_is_not_found() {
        let v = json!({"role": "judge", "connections": [conn("a", false), conn("b", true)], "bindings": [
            {"role": "judge", "scope_kind": "workspace", "connection_id": "a", "model": "m1"},
            {"role": "judge", "scope_kind": "workspace", "connection_id": "gone", "model": "m1"},
            {"role": "judge", "scope_kind": "org", "connection_id": "b", "model": "m1", "enabled": true}]});
        assert_eq!(resolve_role(&v)["connection_id"], "b");
        let none = resolve_role(&json!({"role": "judge", "connections": [], "bindings": []}));
        assert_eq!(none["found"], false);
        assert_eq!(none["code"], "no_binding");
    }
}
