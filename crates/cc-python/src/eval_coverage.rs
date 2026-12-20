//! Binding for `cc_safety::eval_coverage` (async evaluation pipeline, phase E8). No logic here; JSON in, JSON out.
use cc_safety::eval_coverage as ec;
use cc_safety::eval_coverage::run as er;
use pyo3::prelude::*;
use serde_json::{json, Value};
use std::collections::BTreeMap;

fn map(s: &str) -> BTreeMap<String, String> {
    serde_json::from_str::<BTreeMap<String, Value>>(s)
        .map(|m| m.into_iter().map(|(k, v)| (k, match v { Value::String(s) => s, Value::Null => String::new(), o => o.to_string() })).collect())
        .unwrap_or_default()
}

fn val(s: &str) -> Value {
    serde_json::from_str(s).unwrap_or(Value::Null)
}

fn text(v: &Value, k: &str) -> String {
    v[k].as_str().unwrap_or("").to_string()
}

/// The settings registry as JSON.
#[pyfunction]
pub fn eval_coverage_defs() -> String {
    let rows: Vec<Value> = ec::registry().iter().map(|d| {
        let (kind, options, min, max): (&str, Vec<&str>, Option<f64>, Option<f64>) = match d.kind {
            ec::Kind::Choice(o) => ("choice", o.to_vec(), None, None),
            ec::Kind::Multi(o) => ("multi", o.to_vec(), None, None),
            ec::Kind::Int { min, max } => ("int", vec![], Some(min as f64), Some(max as f64)),
            ec::Kind::Decimal { min, max, .. } => ("decimal", vec![], Some(min), Some(max)),
            ec::Kind::Overrides => ("overrides", vec![], None, None),
        };
        json!({"name": d.name, "label": d.label, "env": d.env, "kind": kind, "options": options, "min": min, "max": max, "default": d.default})
    }).collect();
    Value::Array(rows).to_string()
}

/// The selectable metrics, their evidence requirement and cost shape.
#[pyfunction]
pub fn eval_coverage_metrics() -> String {
    let rows: Vec<Value> = ec::metrics().iter()
        .map(|m| json!({"id": m.id, "label": m.label, "unit": m.unit, "needs": m.needs, "calls": m.calls, "rubric_chars": m.rubric_chars, "note": m.note}))
        .collect();
    json!({"metrics": rows, "modes": ec::MODES, "override_modes": ec::OVERRIDE_MODES, "priorities": ec::PRIORITIES,
           "max_prompt_tokens": ec::MAX_PROMPT_TOKENS, "visibility_timeout_s": ec::VISIBILITY_TIMEOUT_S}).to_string()
}

/// `(ok, canonical value or reason)`.
#[pyfunction]
pub fn eval_coverage_validate(name: &str, raw: &str) -> (bool, String) {
    match ec::validate(name, raw) { Ok(v) => (true, v), Err(e) => (false, e) }
}

/// Resolve every setting (env > stored > default) as a JSON list.
#[pyfunction]
pub fn eval_coverage_resolve(env_json: &str, stored_json: &str) -> String {
    let rows: Vec<Value> = ec::resolve_all(&map(env_json), &map(stored_json)).into_iter()
        .map(|r| json!({"name": r.name, "value": r.value, "source": r.source, "locked": r.locked})).collect();
    Value::Array(rows).to_string()
}

/// Trace viewer (E7): span categories, the spans each metric's evidence came from, and whether text may be shown.
/// `{spans:[{id,kind,name}], metrics:[id], viewer:{privacy_mode, store_content, can_read_text}}` in, JSON out.
#[pyfunction]
pub fn eval_trace_view(input_json: &str) -> String {
    cc_safety::eval_trace_view::view(&val(input_json)).to_string()
}

/// Every reason the values are refused, as a JSON list of strings. `ctx` is `{price_known, estimate_usd_per_day}`.
#[pyfunction]
pub fn eval_coverage_check(values_json: &str, ctx_json: &str) -> String {
    let c = val(ctx_json);
    let ctx = ec::CheckContext { price_known: c["price_known"].as_bool().unwrap_or(false), estimate_usd_per_day: c["estimate_usd_per_day"].as_f64() };
    json!(ec::check(&map(values_json), &ctx)).to_string()
}

/// The effective `(mode, sample rate)` of one metric.
#[pyfunction]
pub fn eval_coverage_for(values_json: &str, metric: &str) -> (String, f64) {
    er::coverage_for(&map(values_json), metric)
}

/// The cost estimate as JSON, or `{error}`. `facts` is `{runs_per_day, avg_evidence_chars, failed_share, price_in, price_out}`.
#[pyfunction]
pub fn eval_coverage_estimate(values_json: &str, facts_json: &str) -> String {
    let f = val(facts_json);
    let price = match (f["price_in"].as_f64(), f["price_out"].as_f64()) { (Some(i), Some(o)) => Some((i, o)), _ => None };
    let facts = er::EstimateFacts {
        runs_per_day: f["runs_per_day"].as_f64().unwrap_or(0.0), avg_evidence_chars: f["avg_evidence_chars"].as_f64().unwrap_or(0.0),
        failed_share: f["failed_share"].as_f64().unwrap_or(0.0), price,
    };
    match er::estimate(&map(values_json), &facts) {
        Ok(e) => json!({"lines": e.lines.iter().map(|l| json!({"metric": l.metric, "fraction": l.fraction, "calls": l.calls,
                "usd_per_run": l.usd_per_run, "usd_per_day": l.usd_per_day, "coverage": l.coverage})).collect::<Vec<_>>(),
            "usd_per_day": e.usd_per_day, "usd_per_day_capped": e.usd_per_day_capped, "capped": e.capped, "jobs_per_day": e.jobs_per_day,
            "headline": e.headline}).to_string(),
        Err(e) => json!({"error": e}).to_string(),
    }
}

/// Units to queue for a finished run. `facts` is `{run_id, agent, failed, agent_enqueued_today}`.
#[pyfunction]
pub fn eval_coverage_plan(values_json: &str, facts_json: &str) -> String {
    let f = val(facts_json);
    let facts = er::RunFacts { run_id: text(&f, "run_id"), agent: text(&f, "agent"), failed: f["failed"].as_bool().unwrap_or(false),
                               agent_enqueued_today: f["agent_enqueued_today"].as_u64().unwrap_or(0) as u32 };
    let rows: Vec<Value> = er::plan_enqueue(&map(values_json), &facts).into_iter()
        .map(|p| json!({"unit": p.unit, "metrics": p.metrics, "priority": p.priority, "why": p.why})).collect();
    Value::Array(rows).to_string()
}

/// The gate of one job. `facts` mirrors `GateFacts`; returns `{run, state, reason}`.
#[pyfunction]
pub fn eval_coverage_gate(facts_json: &str) -> String {
    let f = val(facts_json);
    let evidence: BTreeMap<String, bool> = f["evidence"].as_object()
        .map(|o| o.iter().map(|(k, v)| (k.clone(), v.as_bool().unwrap_or(false))).collect()).unwrap_or_default();
    let facts = er::GateFacts {
        coverage_mode: text(&f, "coverage_mode"), effective_mode: text(&f, "effective_mode"), effective_reason: text(&f, "effective_reason"),
        privacy_mode: text(&f, "privacy_mode"), client_store_content: f["client_store_content"].as_bool(),
        content_readable: f["content_readable"].as_bool().unwrap_or(false), evidence, unit: text(&f, "unit"),
        prompt_tokens: f["prompt_tokens"].as_u64().unwrap_or(0),
    };
    let g = er::gate(&facts);
    json!({"run": g.run, "state": g.state, "reason": g.reason}).to_string()
}

/// The spend reservation: `(allowed, reason)`. `facts` is `{spent_today, held_today, spent_month, held_month, daily, monthly, request}`.
#[pyfunction]
pub fn eval_coverage_reserve(facts_json: &str) -> (bool, String) {
    let f = val(facts_json);
    let n = |k: &str| f[k].as_f64().unwrap_or(0.0);
    let (ok, why) = er::reserve(&er::ReserveFacts {
        spent_today: n("spent_today"), held_today: n("held_today"), spent_month: n("spent_month"), held_month: n("held_month"),
        daily: f["daily"].as_f64(), monthly: f["monthly"].as_f64(), request: n("request"),
    });
    (ok, why.to_string())
}

/// `{state, delay_s, outage}` for a failed attempt.
#[pyfunction]
pub fn eval_coverage_retry(attempt: u32, max_attempts: u32, error: &str, job_key: &str) -> String {
    let r = er::retry(attempt, max_attempts, error, job_key);
    json!({"state": r.state, "delay_s": r.delay_s, "outage": r.outage}).to_string()
}

/// Ids of the queued jobs to skip under backpressure. `jobs` is `[{id, priority, age_s}]`.
#[pyfunction]
pub fn eval_coverage_backpressure(jobs_json: &str, max_age_s: u64) -> Vec<i64> {
    let jobs: Vec<er::QueuedJob> = val(jobs_json).as_array().map(|a| a.iter().map(|j| er::QueuedJob {
        id: j["id"].as_i64().unwrap_or(0), priority: j["priority"].as_i64().unwrap_or(0) as i32, age_s: j["age_s"].as_u64().unwrap_or(0),
    }).collect()).unwrap_or_default();
    er::backpressure(&jobs, max_age_s)
}

/// Seconds to pause after this many judge outages in a row.
#[pyfunction]
pub fn eval_coverage_pause_s(consecutive_outages: u32) -> u64 {
    er::pause_s(consecutive_outages)
}

/// Estimated prompt tokens of one call.
#[pyfunction]
pub fn eval_coverage_prompt_tokens(evidence_chars: u64, rubric_chars: u64) -> u64 {
    er::prompt_tokens(evidence_chars, rubric_chars)
}

/// `(in, out)` price at a prompt size (the long-prompt tier above 100K tokens), or None.
#[pyfunction]
#[pyo3(signature = (provider, model, price_in=None, price_out=None, prompt_tokens=0))]
pub fn eval_coverage_price_at(provider: &str, model: &str, price_in: Option<f64>, price_out: Option<f64>, prompt_tokens: u64) -> Option<(f64, f64)> {
    er::price_at(provider, model, price_in, price_out, prompt_tokens)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(eval_coverage_defs, m)?)?;
    m.add_function(wrap_pyfunction!(eval_trace_view, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_validate, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_check, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_for, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_estimate, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_plan, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_gate, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_reserve, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_retry, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_backpressure, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_pause_s, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_prompt_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(eval_coverage_price_at, m)?)?;
    Ok(())
}
