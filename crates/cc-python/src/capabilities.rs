//! Python binding of the capabilities switchboard (`cc_policy::capabilities`): glue only. Evaluation, validation and
//! the id registry are Rust; these functions carry JSON text.
use pyo3::prelude::*;

fn refusal(r: Option<cc_policy::capabilities::Refusal>) -> Option<String> {
    r.map(|r| r.to_json())
}

/// Offers one level's section (`install`, `org` or `workspace`) as JSON or YAML text. Returns the content-free audit
/// as JSON; the previous set stays in force when `ok` is false.
#[pyfunction]
pub fn capabilities_load(py: Python<'_>, level: &str, text: &str) -> String {
    py.detach(|| cc_policy::capabilities::load(level, text).to_json())
}

/// [`capabilities_load`] from a file path.
#[pyfunction]
pub fn capabilities_load_file(py: Python<'_>, level: &str, path: &str) -> String {
    py.detach(|| cc_policy::capabilities::load_file(level, path).to_json())
}

/// Offers all three levels at once: `{"install": {...}, "org": {...}, "workspace": {...}}` (each optional).
#[pyfunction]
pub fn capabilities_set_levels(py: Python<'_>, levels_json: &str) -> String {
    py.detach(|| cc_policy::capabilities::set_levels(levels_json).to_json())
}

/// Clears one level.
#[pyfunction]
pub fn capabilities_clear(level: &str) {
    cc_policy::capabilities::clear(level);
}

/// Back to zero config and no plugins (tests).
#[pyfunction]
pub fn capabilities_reset() {
    cc_policy::capabilities::reset();
}

/// The audit of the last offer as JSON, or `None`.
#[pyfunction]
pub fn capabilities_audit() -> Option<String> {
    cc_policy::capabilities::last_audit().map(|a| a.to_json())
}

/// Stateless evaluation for the conformance fixture: `{"ok", "audit", "decisions"}` as JSON.
#[pyfunction]
pub fn capabilities_evaluate(levels_json: &str, ids_json: &str) -> String {
    cc_policy::capabilities::evaluate_json(levels_json, ids_json)
}

/// The refusal (JSON: `code`, `capability`, `level`, `rule`) for capability `id`, or `None` when it is on.
#[pyfunction]
pub fn capabilities_check(id: &str) -> Option<String> {
    refusal(cc_policy::capabilities::check(id))
}

/// The capability refusal for a call to `target` (a URL or host), or `None`.
#[pyfunction]
pub fn capabilities_check_provider(target: &str) -> Option<String> {
    refusal(cc_policy::capabilities::check_provider_target(target))
}

/// The refusal for attaching framework helper `name`, or `None`.
#[pyfunction]
pub fn capabilities_check_framework(name: &str) -> Option<String> {
    refusal(cc_policy::capabilities::check_framework(name))
}

/// The refusal for gateway `name` (its protocol too), or `None`.
#[pyfunction]
pub fn capabilities_check_gateway(name: &str) -> Option<String> {
    refusal(cc_policy::capabilities::check_gateway(name))
}

/// The refusal for dashboard page `name`, or `None`.
#[pyfunction]
pub fn capabilities_check_ui(name: &str) -> Option<String> {
    refusal(cc_policy::capabilities::check_ui(name))
}

/// The refusal for connector `kind`, or `None`.
#[pyfunction]
pub fn capabilities_check_connector(kind: &str) -> Option<String> {
    refusal(cc_policy::capabilities::check_connector(kind))
}

/// Every id with its state and deciding level, as JSON.
#[pyfunction]
pub fn capabilities_list() -> String {
    cc_policy::capabilities::list_json()
}

/// The decision for `id` with the rule that made it, as JSON.
#[pyfunction]
pub fn capabilities_explain(id: &str) -> String {
    cc_policy::capabilities::explain_json(id)
}

/// Registers a plugin manifest (JSON). Returns the content-free audit as JSON.
#[pyfunction]
pub fn capabilities_register_plugin(manifest_json: &str) -> String {
    cc_policy::capabilities::register_plugin(manifest_json).to_json()
}

/// Adds the functions to the module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(capabilities_load, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_load_file, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_set_levels, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_clear, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_reset, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_audit, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_evaluate, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_check, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_check_provider, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_check_framework, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_check_gateway, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_check_ui, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_check_connector, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_list, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_explain, m)?)?;
    m.add_function(wrap_pyfunction!(capabilities_register_plugin, m)?)?;
    Ok(())
}
