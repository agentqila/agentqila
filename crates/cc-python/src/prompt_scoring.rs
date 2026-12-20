//! Thin Python bindings over `cc_observe::prompt_scoring`. Results are JSON strings.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn encode<T: serde::Serialize>(value: &T) -> PyResult<String> {
    serde_json::to_string(value).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// Split a raw Messages request body into system / domain / user prompts.
#[pyfunction]
pub fn prompt_extract(body: &[u8]) -> PyResult<String> {
    let p = cc_observe::prompt_scoring::extract_prompts(body).map_err(PyValueError::new_err)?;
    encode(&p)
}

/// Hash and token count for one prompt of the given kind.
#[pyfunction]
pub fn prompt_version(kind: &str, text: &str) -> PyResult<String> {
    encode(&cc_observe::prompt_scoring::version(kind, text))
}

/// Rule-based scores for one prompt: cost & cache, compressibility, and
/// duplicate findings that feed the clarity dimension.
#[pyfunction]
pub fn prompt_score_rules(kind: &str, text: &str, other: &str, other_kind: &str, context_window: u32, churn: u32) -> PyResult<String> {
    use cc_observe::prompt_scoring as ps;
    let out = serde_json::json!({
        "dimensions": [ps::cost_cache(kind, text, context_window, churn), ps::compressibility(text, other, other_kind)],
        "clarity_findings": ps::duplicate_findings(text),
    });
    encode(&out)
}

/// Task readiness local checks (cc_rules::readiness): `Input` JSON in, `{"results": [...], "verdict": ...}` out.
/// Deterministic, no model call.
#[pyfunction]
pub fn readiness_local_checks(input: &str) -> PyResult<String> {
    cc_rules::readiness::run_json(input).map_err(PyValueError::new_err)
}

/// Task readiness evaluator reply -> strict JSON (cc_rules::readiness::parse_reply_json); never raises.
#[pyfunction]
pub fn readiness_parse_reply(raw: &str) -> String {
    cc_rules::readiness::parse_reply_json(raw)
}

/// Task readiness effective mode (cc_rules::readiness::resolve_mode_json): JSON in, JSON out; never raises.
#[pyfunction]
pub fn readiness_resolve_mode(input: &str) -> String {
    cc_rules::readiness::resolve_mode_json(input)
}

/// Task readiness Runs chips (cc_rules::readiness::chip_json): `[[status, verdict], ...]` -> `[chip or null, ...]`.
#[pyfunction]
pub fn readiness_chips(rows: &str) -> String {
    cc_rules::readiness::chip_json(rows)
}

/// Review refusal message (cc_rules::readiness::review_refusal_text): questions JSON list in, text out.
#[pyfunction]
pub fn readiness_review_refusal(questions: &str) -> String {
    let qs: Vec<String> = serde_json::from_str(questions).unwrap_or_default();
    cc_rules::readiness::review_refusal_text(&qs)
}

/// Evaluator data-block text (cc_rules::readiness::escape_data): a JSON string with angle brackets and & escaped.
#[pyfunction]
pub fn readiness_escape_data(text: &str) -> String {
    cc_rules::readiness::escape_data(text)
}

/// Evaluator context fields per privacy profile (cc_rules::readiness::context_fields): JSON, or "null" for none.
#[pyfunction]
pub fn readiness_context_fields(privacy_mode: &str, instruction_chars: usize, has_prev: bool, store_content: bool) -> String {
    serde_json::to_string(&cc_rules::readiness::context_fields(privacy_mode, instruction_chars, has_prev, store_content))
        .unwrap_or_else(|_| "null".into())
}
