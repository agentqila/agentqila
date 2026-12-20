//! JSON-in / JSON-out entry points shared by every binding (Python, Node, WASM): rule-set validation including the
//! built-in shape checks, plain-words descriptions, the catalogue and the builder templates. Bindings call these and
//! add nothing but type conversion.
use crate::validate::{self, RuleError};
use crate::{builtin, catalogue, describe, repeat, templates};
use serde::Serialize;
use serde_json::Value;

/// The verdict on a rule set.
#[derive(Debug, Clone, Serialize)]
pub struct Validation {
    /// No errors.
    pub ok: bool,
    /// Every error; each names its rule and field.
    pub errors: Vec<RuleError>,
    /// Rules that parsed (0 when the set did not load).
    pub count: usize,
}

/// One rule object (has `id`, no `rules`) becomes a one-rule array; anything else is passed on as is.
fn as_set(json: &str) -> String {
    match serde_json::from_str::<Value>(json) {
        Ok(Value::Object(o)) if o.contains_key("id") && !o.contains_key("rules") => {
            Value::Array(vec![Value::Object(o)]).to_string()
        }
        _ => json.to_string(),
    }
}

/// Validates a rule set: a JSON array, `{"rules": [...]}`, or one rule object. Built-in rules must keep their
/// canonical shape.
pub fn validate(json: &str) -> Validation {
    match validate::load(&as_set(json)) {
        Ok(set) => {
            let errors: Vec<RuleError> = set.rules.iter().filter(|r| r.builtin).flat_map(builtin::check).collect();
            Validation { ok: errors.is_empty(), errors, count: set.rules.len() }
        }
        Err(errors) => Validation { ok: false, errors, count: 0 },
    }
}

/// [`validate`] as JSON: `{"ok", "errors": [{rule_id, field, message}], "count"}`.
pub fn validate_json(json: &str) -> String {
    serde_json::to_string(&validate(json)).unwrap_or_else(|_| r#"{"ok":false,"errors":[],"count":0}"#.to_string())
}

/// One rule (a JSON object) in plain words, or its validation errors.
pub fn describe_rule(rule_json: &str) -> Result<String, Vec<RuleError>> {
    let set = validate::load(&format!("[{rule_json}]"))?;
    Ok(set.rules.first().map(describe).unwrap_or_default())
}

/// Errors as a JSON array of `{rule_id, field, message}`.
pub fn errors_json(errs: &[RuleError]) -> String {
    serde_json::to_string(errs).unwrap_or_else(|_| "[]".to_string())
}

/// The metric/action catalogue as JSON.
pub fn catalogue_json() -> String {
    catalogue().to_string()
}

/// The builder templates as JSON.
pub fn templates_json() -> String {
    templates::templates().to_string()
}

/// What a rule's `repeat` means at a value of its watched metric (the dashboard's "next warning at"): `{"repeat":
/// {mode, step?}, "applies": bool, "metric", "limit", "level", "next_at"}`. `level` is the crossing level `value`
/// has reached (-1 below the limit); `next_at` is where the next warning comes, assuming every level reached so far
/// was warned about (`limit` while below it; `null` for per_turn / every_request or no watched leaf). Errors: the
/// rule's validation errors as JSON.
pub fn repeat_view_json(rule_json: &str, value: f64) -> Result<String, String> {
    let set = validate::load(&as_set(rule_json)).map_err(|e| errors_json(&e))?;
    let rule = set.rules.first().ok_or_else(|| "no rule".to_string())?;
    let rep = repeat::effective(rule);
    let (metric, limit) = repeat::watched(&rule.when).map_or((None, None), |(m, t)| (Some(m), t));
    let (level, next) = match (rep, limit) {
        (repeat::Repeat::Crossing(step), Some(t)) => {
            let n = step.level_of(t, value);
            (n, Some(step.level_value(t, n + 1)))
        }
        _ => (-1, None),
    };
    let v = serde_json::json!({"repeat": rep.to_json(), "applies": repeat::applies(rule), "metric": metric,
                               "limit": limit, "level": level, "next_at": next});
    Ok(v.to_string())
}

/// Gateway reconciliation over JSON (C3 R3): reply facts, log-page parsing and the window reconciliation.
pub use crate::reconcile::{parse_logs_json, parse_logs_keyed_json, reconcile_json, reply_facts_json};
