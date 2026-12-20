//! Judges, rules and metric collections (design 2026-11-21).
//!
//! Everything that decides is here: what a valid judge version is and its hash (`defs`), which runs a rule picks
//! (`rules`: scope, filters, stable sampling, dedupe), whether one more model call may be made (`exec`: kill switch,
//! per-call ceiling, rule cap, workspace cap, breaker) and how a collection expands and is judged (`collections`).
//! Python stores rows, asks these ops and makes the HTTP call; it never samples, caps or scores. Money safety is the
//! reason `exec::decide_spend` exists: the answer is computed from facts BEFORE any call, and the default is deny.

#![allow(missing_docs)]

pub mod collections;
pub mod config;
pub mod defs;
pub mod drift;
pub mod exec;
pub mod govern;
pub mod rules;

use serde_json::{json, Value};

/// Dispatch for `judge_op(op, payload)`: JSON in, JSON out, `Err` text for an unknown op or invalid input.
pub fn call_json(op: &str, input: &str) -> Result<String, String> {
    if input.len() > 4 << 20 {
        return Err("input larger than 4 MiB".into());
    }
    let v: Value = serde_json::from_str(input).map_err(|e| format!("invalid JSON: {e}"))?;
    let out = match op {
        "schema" => defs::schema(),
        "normalize_body" => json!({"body": config::normalize_body(v.get("body").ok_or("normalize_body needs a 'body'")?)}),
        "effective" => config::effective_op(&v)?,
        "check" => config::check_op(&v)?,
        "outcome" => config::outcome_op(&v)?,
        "applies" => config::applies_op(&v)?,
        "evidence_plan" => config::evidence_plan_op(&v)?,
        "redact" => config::redact_op(&v)?,
        "export" => config::export_op(&v)?,
        "import" => config::import_op(&v)?,
        "diff" => config::diff_op(&v)?,
        "lifecycle" => govern::lifecycle_op(&v)?,
        "effective_policy" => govern::effective_policy_op(&v)?,
        "check_policy" => govern::check_policy_op(&v)?,
        "validate_policy" => govern::validate_policy_op(&v)?,
        "can_shadow" => govern::can_shadow_op(&v)?,
        "usable" => govern::usable_op(&v)?,
        "forecast" => govern::forecast_op(&v)?,
        "calibration_quality" => govern::calibration_quality_op(&v)?,
        "disagreement" => govern::disagreement_op(&v)?,
        "breach" => govern::breach_op(&v)?,
        "audit_event" => govern::audit_event_op(&v)?,
        "validate_version" => defs::validate_op(&v)?,
        "hash_version" => defs::hash_op(&v)?,
        "validate_rule" => rules::validate_op(&v)?,
        "resolve" => rules::resolve_op(&v)?,
        "preview" => rules::preview_op(&v)?,
        "scope_visible" => rules::scope_visible_op(&v)?,
        "decide_spend" => exec::decide_op(&v)?,
        "breaker" => exec::breaker_op(&v)?,
        "retry" => exec::retry_op(&v)?,
        "estimate" => exec::estimate_op(&v)?,
        "drift" => drift::drift_op(&v)?,
        "validate_members" => collections::validate_op(&v)?,
        "expand" => collections::expand_op(&v)?,
        "verdict" => collections::verdict_op(&v)?,
        "gate_inputs" => collections::gate_inputs_op(&v)?,
        other => return Err(format!("unknown judge op '{other}'")),
    };
    Ok(out.to_string())
}

pub(crate) fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or("")
}

pub(crate) fn strs(v: &Value, k: &str) -> Vec<String> {
    v.get(k).and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect()).unwrap_or_default()
}

pub(crate) fn num(v: &Value, k: &str) -> Option<f64> {
    v.get(k).and_then(Value::as_f64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unknown_op_and_bad_json_are_errors() {
        assert!(call_json("nope", "{}").is_err());
        assert!(call_json("schema", "{").is_err());
        assert!(call_json("schema", "{}").is_ok());
    }
}
