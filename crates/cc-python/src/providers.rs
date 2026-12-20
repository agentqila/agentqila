//! Python binding of the provider profile registry (`cc_policy::providers`): glue only. Detection, validation, the
//! merge and the audit are Rust; these functions carry JSON text.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// What `target` (a base URL or a host) is, as JSON: `{"status": "profile"|"local"|"disabled"|"unknown"|"invalid", ...}`.
/// A caller forwards only `profile` and `local`; everything else is refused `unsupported_provider` (or
/// `provider_disabled`).
#[pyfunction]
pub fn providers_detect(target: &str) -> String {
    cc_policy::providers::detect_json(target)
}

/// The refusal code for a call to `target` (`unsupported_provider`, `provider_disabled`) or `None` when it may be
/// forwarded: a listed provider or a host that cannot leave the machine.
#[pyfunction]
pub fn providers_check(target: &str) -> Option<&'static str> {
    cc_policy::providers::check_target(target)
}

/// Offers an operator table (JSON or YAML text). Returns the content-free audit as JSON; the previous table stays in
/// force when `ok` is false.
#[pyfunction]
pub fn providers_load(py: Python<'_>, text: &str) -> String {
    py.detach(|| cc_policy::providers::load(text).to_json())
}

/// [`providers_load`] from a file path.
#[pyfunction]
pub fn providers_load_file(py: Python<'_>, path: &str) -> String {
    py.detach(|| cc_policy::providers::load_file(path).to_json())
}

/// The effective table (built-in plus operator rows, each with its source) as JSON.
#[pyfunction]
pub fn providers_effective() -> String {
    cc_policy::providers::effective_json()
}

/// The audit of the last load as JSON, or `None` when no operator table was ever offered.
#[pyfunction]
pub fn providers_audit() -> Option<String> {
    cc_policy::providers::last_audit().map(|a| a.to_json())
}

/// Back to the built-in table (tests).
#[pyfunction]
pub fn providers_reset() {
    cc_policy::providers::reset();
}

/// The `cc_llm_usage` row (JSON) of a usage object read through provider profile `profile`. Raises
/// `ValueError(bad_profile | bad_usage)`.
#[pyfunction]
pub fn usage_row_profile(py: Python<'_>, profile: &str, model: &str, usage_json: &str) -> PyResult<String> {
    py.detach(|| cc_rules::cost::usage_row_profile_json(profile, model, usage_json)).map_err(PyValueError::new_err)
}

/// Adds the functions to the module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(providers_detect, m)?)?;
    m.add_function(wrap_pyfunction!(providers_check, m)?)?;
    m.add_function(wrap_pyfunction!(providers_load, m)?)?;
    m.add_function(wrap_pyfunction!(providers_load_file, m)?)?;
    m.add_function(wrap_pyfunction!(providers_effective, m)?)?;
    m.add_function(wrap_pyfunction!(providers_audit, m)?)?;
    m.add_function(wrap_pyfunction!(providers_reset, m)?)?;
    m.add_function(wrap_pyfunction!(usage_row_profile, m)?)?;
    Ok(())
}
