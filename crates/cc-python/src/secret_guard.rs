//! Bindings for the proxy's secret guard (`cc_safety::secret_guard`): the interceptor's guardrail decision, its trace
//! outcomes, the reply verdict and a scan-only slot's detection. No logic here.
use cc_safety::secret_guard::{self as sg, Decision, Trigger};
use pyo3::prelude::*;
use pyo3::types::PyDict;

fn decision<'py>(py: Python<'py>, d: &Decision) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("passed", d.passed)?;
    out.set_item("action", &d.action)?;
    out.set_item("rule", &d.rule)?;
    out.set_item("blocked", d.blocked)?;
    out.set_item("secret_action", &d.secret_action)?;
    out.set_item("marker", d.marker())?;
    Ok(out)
}

/// The guard's decision for one piece: `triggers` is the engine's `[(rule, action), ...]` with its `passed`, or
/// `None` for an engine that cannot check with the counts (fails strict). `on_secrets`: this call's secret action
/// (`None`: the engine's). A dict: passed, action, rule, blocked, secret_action, marker (the block text or None).
#[pyfunction]
#[pyo3(signature = (triggers, passed, secrets_count, on_secrets=None))]
pub fn secret_guard_decide<'py>(
    py: Python<'py>,
    triggers: Option<Vec<(String, String)>>,
    passed: bool,
    secrets_count: usize,
    on_secrets: Option<&str>,
) -> PyResult<Bound<'py, PyDict>> {
    let t: Option<Vec<Trigger>> = triggers.map(|v| v.into_iter().map(|(rule, action)| Trigger { rule, action }).collect());
    decision(py, &sg::decide(t.as_deref().map(|t| (t, passed)), secrets_count, on_secrets))
}

/// The decision when the engine failed: a secret blocks unless `on_secrets` relaxes it.
#[pyfunction]
#[pyo3(signature = (secrets_count, on_secrets=None))]
pub fn secret_guard_fail_strict<'py>(py: Python<'py>, secrets_count: usize, on_secrets: Option<&str>) -> PyResult<Bound<'py, PyDict>> {
    decision(py, &sg::fail_strict(secrets_count, on_secrets))
}

/// A piece's `secret_guard` trace outcome: (action, decision).
#[pyfunction]
pub fn secret_guard_outcome(blocked: bool, rule: &str, secrets_count: usize, secret_action: &str, secret_types: Vec<String>) -> (&'static str, String) {
    sg::outcome(blocked, rule, secrets_count, secret_action, &secret_types)
}

/// A piece's `pii_vault` trace outcome: (action, decision).
#[pyfunction]
pub fn secret_guard_pii_outcome(pii_count: usize, pii_redacted: bool) -> (&'static str, String) {
    sg::pii_outcome(pii_count, pii_redacted)
}

/// A reply's guarded text is a block.
#[pyfunction]
pub fn secret_guard_reply_blocked(guarded: &str) -> bool {
    sg::reply_blocked(guarded)
}

/// The warn finding of a reply's scan: (count, pattern names), or None.
#[pyfunction]
pub fn secret_guard_reply_finding(secret_action: &str, secrets_count: usize, secret_types: Vec<String>) -> Option<(usize, Vec<String>)> {
    sg::reply_finding(secret_action, secrets_count, &secret_types)
}

/// PII redaction (when `redact_pii`) and the PII / secret counts of one text, as the request guard reads a slot it
/// does not compress (C3 R3 CT7 scan-only slots): a dict text, pii_count, pii_redacted, secrets_count, secret_types
/// (pattern names, never values), scanned (false above the scan ceiling: nothing was counted). Releases the GIL.
#[pyfunction]
#[pyo3(signature = (text, redact_pii=false))]
pub fn secret_guard_detect<'py>(py: Python<'py>, text: &str, redact_pii: bool) -> PyResult<Bound<'py, PyDict>> {
    let det = py.detach(|| sg::detect(&crate::SCANNER, text, redact_pii));
    let out = PyDict::new(py);
    out.set_item("text", det.text)?;
    out.set_item("pii_count", det.pii_count)?;
    out.set_item("pii_redacted", det.pii_redacted)?;
    out.set_item("secrets_count", det.secrets_count)?;
    out.set_item("secret_types", det.secret_types)?;
    out.set_item("scanned", det.scanned)?;
    Ok(out)
}

/// Register the functions.
/// `cc_safety::stream_hold::release_point` in characters: how much of a streamed reply text may be sent once all of it
/// was scanned (None: the hold behind an open secret prefix is over its limit, so it is withheld as a secret).
#[pyfunction]
pub fn stream_release_point(text: &str) -> Option<usize> {
    cc_safety::stream_hold::release_point(text).map(|b| text[..b].chars().count())
}

/// `cc_safety::stream_hold::unterminated_secret`: the text ends inside a quoted secret value that never closed.
#[pyfunction]
pub fn stream_unterminated_secret(text: &str) -> bool {
    cc_safety::stream_hold::unterminated_secret(text)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stream_release_point, m)?)?;
    m.add_function(wrap_pyfunction!(stream_unterminated_secret, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_decide, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_fail_strict, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_outcome, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_pii_outcome, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_reply_blocked, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_reply_finding, m)?)?;
    m.add_function(wrap_pyfunction!(secret_guard_detect, m)?)?;
    Ok(())
}
