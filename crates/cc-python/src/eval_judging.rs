//! Binding for `cc_safety::eval_judging`: the evaluation judging switch registry. No logic here; JSON in, JSON out.
use cc_safety::eval_judging as ej;
use pyo3::prelude::*;
use serde_json::{json, Value};
use std::collections::BTreeMap;

fn map(s: &str) -> BTreeMap<String, String> {
    serde_json::from_str::<BTreeMap<String, Value>>(s)
        .map(|m| m.into_iter().map(|(k, v)| (k, match v { Value::String(s) => s, Value::Null => String::new(), o => o.to_string() })).collect())
        .unwrap_or_default()
}

fn ctx(s: &str) -> ej::Context {
    let v: Value = serde_json::from_str(s).unwrap_or(Value::Null);
    ej::Context {
        privacy_mode: v["privacy_mode"].as_str().unwrap_or("").to_string(),
        store_content: v["store_content"].as_bool(),
        ceiling: v["ceiling"].as_str().unwrap_or("content").to_string(),
        key_set: v["key_set"].as_bool().unwrap_or(false),
    }
}

/// The registry as JSON: name, label, env, kind, options, min, max, default.
#[pyfunction]
pub fn eval_judging_defs() -> String {
    let rows: Vec<Value> = ej::registry().iter().map(|d| {
        let (kind, options, min, max): (&str, Vec<&str>, Option<f64>, Option<f64>) = match d.kind {
            ej::Kind::Choice(o) => ("choice", o.to_vec(), None, None),
            ej::Kind::Multi(o) => ("multi", o.to_vec(), None, None),
            ej::Kind::Text { max } => ("text", vec![], None, Some(max as f64)),
            ej::Kind::Url => ("url", vec![], None, None),
            ej::Kind::EnvName => ("env_name", vec![], None, None),
            ej::Kind::Decimal { min, max } => ("decimal", vec![], Some(min), Some(max)),
        };
        json!({"name": d.name, "label": d.label, "env": d.env, "kind": kind, "options": options, "min": min, "max": max, "default": d.default})
    }).collect();
    Value::Array(rows).to_string()
}

/// `(ok, canonical value or reason)`.
#[pyfunction]
pub fn eval_judging_validate(name: &str, raw: &str) -> (bool, String) {
    match ej::validate(name, raw) { Ok(v) => (true, v), Err(e) => (false, e) }
}

/// Resolve every setting (env > stored > default, org ceiling applied) as a JSON list.
#[pyfunction]
pub fn eval_judging_resolve(env_json: &str, stored_json: &str, ceiling: &str) -> String {
    let rows: Vec<Value> = ej::resolve_all(&map(env_json), &map(stored_json), ceiling).into_iter()
        .map(|r| json!({"name": r.name, "value": r.value, "source": r.source, "locked": r.locked, "clamped": r.clamped})).collect();
    Value::Array(rows).to_string()
}

/// `(ok, canonical value or reason)` for a change, given the current values and the context.
#[pyfunction]
pub fn eval_judging_check_change(name: &str, raw: &str, current_json: &str, ctx_json: &str) -> (bool, String) {
    match ej::check_change(name, raw, &map(current_json), &ctx(ctx_json)) { Ok(v) => (true, v), Err(e) => (false, e) }
}

/// The reasons content judging is blocked, as a JSON list of strings.
#[pyfunction]
pub fn eval_judging_blockers(values_json: &str, ctx_json: &str) -> String {
    json!(ej::content_blockers(&map(values_json), &ctx(ctx_json))).to_string()
}

/// `{mode, reasons}`: the mode in force, lowered to metadata (with the reasons) when content cannot run.
#[pyfunction]
pub fn eval_judging_effective(values_json: &str, ctx_json: &str) -> String {
    let (mode, reasons) = ej::effective_mode(&map(values_json), &ctx(ctx_json));
    json!({"mode": mode, "reasons": reasons}).to_string()
}

/// `(in, out)` USD per million tokens, or None when the price is not known.
#[pyfunction]
#[pyo3(signature = (provider, model, price_in=None, price_out=None))]
pub fn eval_judging_price(provider: &str, model: &str, price_in: Option<f64>, price_out: Option<f64>) -> Option<(f64, f64)> {
    ej::price(provider, model, price_in, price_out)
}

/// The Anthropic models with a known price.
#[pyfunction]
pub fn eval_judging_known_models() -> Vec<String> {
    ej::known_models().into_iter().map(String::from).collect()
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(eval_judging_defs, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_validate, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_check_change, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_blockers, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_effective, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_price, m)?)?;
    m.add_function(wrap_pyfunction!(eval_judging_known_models, m)?)?;
    Ok(())
}
