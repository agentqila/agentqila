//! Model connections and model roles (master plan 4A).
//!
//! A **model connection** is one place a model can be reached (provider, endpoint, a credential REFERENCE, data
//! class, cost table). A **model role** (Upstream, Judge, Compressor, Classifier, Router, Embedder) is one job a model
//! does; each binds to one connection and model, with a fallback, a spend cap and a data-handling guard. Everything that
//! decides lives here: Python stores rows, makes the HTTP call and resolves the credential; it never decides what a
//! model may see, what it costs, or whether a small model is worth keeping.
//!
//! JSON in, JSON out through [`call_json`] (the same shape as `judge_op`). Nothing in this crate makes a network call.

pub mod conn;
pub mod cost;
pub mod discovery;
pub mod endpoint;
pub mod guard;
pub mod presets;
pub mod recommend;
pub mod roles;
pub mod slm;
pub mod wrap;

use serde_json::Value;

/// Dispatch for `models_op(op, payload)`.
pub fn call_json(op: &str, input: &str) -> Result<String, String> {
    if input.len() > 1 << 20 {
        return Err("input larger than 1 MiB".into());
    }
    let v: Value = serde_json::from_str(input).map_err(|e| format!("invalid JSON: {e}"))?;
    let out = match op {
        "schema" => presets::schema(),
        "validate_connection" => conn::validate_op(&v),
        "credential_plan" => conn::credential_plan_op(&v),
        "secret_ref_plan" => conn::secret_ref_plan_op(&v),
        "endpoint_plan" => endpoint::plan_op(&v),
        "endpoint_pick" => endpoint::pick_op(&v),
        "validate_binding" => roles::validate_binding_op(&v),
        "role_bind" => roles::role_bind_op(&v),
        "data_guard" => guard::guard_op(&v),
        "scope_policy" => guard::scope_policy_op(&v),
        "resolve_attempt" => roles::resolve_attempt_op(&v),
        "resolve_role" => roles::resolve_role_op(&v),
        "spend_decision" => cost::spend_op(&v),
        "cost_estimate" => cost::estimate_op(&v),
        "recommend" => recommend::recommend_op(&v),
        "parse_discovery" => discovery::parse_op(&v)?,
        "test_plan" => discovery::test_plan_op(&v),
        "classify_test" => discovery::classify_test_op(&v),
        "slm_worth_it" => slm::worth_it_op(&v),
        "effective_bindings" => wrap::effective_op(&v),
        "explain" => wrap::explain_op(&v),
        other => return Err(format!("unknown models op '{other}'")),
    };
    Ok(out.to_string())
}

pub(crate) fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or("")
}

pub(crate) fn num(v: &Value, k: &str) -> Option<f64> {
    v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite())
}

/// One field error, content-free: the field, a stable code, a plain message.
pub(crate) fn err(field: &str, code: &str, message: &str) -> Value {
    serde_json::json!({"field": field, "code": code, "message": message})
}
