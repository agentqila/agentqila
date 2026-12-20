//! Binding for `cc_safety::features`: the features switchboard catalog. No logic here.
use cc_safety::features as f;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

/// Every switchable feature: id, group, title, on, off, cost, setting (name or None), link (route or None), shared_only.
#[pyfunction]
pub fn feature_catalog<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for d in f::catalog() {
        let m = PyDict::new(py);
        m.set_item("id", d.id)?;
        m.set_item("group", d.group)?;
        m.set_item("title", d.title)?;
        m.set_item("on", d.on)?;
        m.set_item("off", d.off)?;
        m.set_item("cost", d.cost)?;
        m.set_item("setting", d.setting)?;
        m.set_item("link", d.link)?;
        m.set_item("shared_only", d.shared_only)?;
        out.append(m)?;
    }
    Ok(out)
}

/// The plain-language note on what the environment variable means for this setting.
#[pyfunction]
pub fn feature_env_note(name: &str, locked: bool) -> String {
    f::env_note(name, locked)
}

/// The Feature Map table as JSON (`cc_policy::features::map_json`).
#[pyfunction]
pub fn feature_map_json() -> String {
    cc_policy::features::map_json()
}

/// The state of every row (or just `feature_id`) for the input JSON: `{"states": [...]}`.
#[pyfunction]
#[pyo3(signature = (input_json, feature_id=None))]
pub fn feature_state_json(input_json: &str, feature_id: Option<&str>) -> String {
    cc_policy::features::state_json(input_json, feature_id)
}

/// One row with its plain-words text, state and dependents, as JSON.
#[pyfunction]
pub fn feature_explain_json(feature_id: &str, input_json: &str) -> String {
    cc_policy::features::explain_json(feature_id, input_json)
}

/// The generated reference page `docs-site/docs/reference/features.md`.
#[pyfunction]
pub fn feature_docs_markdown() -> String {
    cc_policy::features::docs_markdown()
}

/// The plan for one admin switch (`cc_policy::feature_control::plan_json`): cascade, blocks, writes, risk.
#[pyfunction]
pub fn feature_plan_json(input_json: &str) -> String {
    cc_policy::feature_control::plan_json(input_json)
}

/// How each row is switched here (kind, scopes, env lock, kill): the schema the Admin page renders.
#[pyfunction]
pub fn feature_controls_json(input_json: &str) -> String {
    cc_policy::feature_control::controls_json(input_json)
}

/// The separation-of-duties decision for a risky switch.
#[pyfunction]
pub fn feature_approval_json(input_json: &str) -> String {
    cc_policy::feature_control::approval_json(input_json)
}

/// Resolves the `cc_feature_state` rows that apply to a caller into the narrowings in force (highest level wins).
#[pyfunction]
pub fn feature_narrowing_resolve_json(input_json: &str) -> String {
    cc_policy::feature_control::narrowing_resolve_json(input_json)
}

/// Which workspaces the incident detector's tick runs for, and which it skips because the feature is off there.
#[pyfunction]
pub fn feature_detector_pass_json(input_json: &str) -> String {
    cc_policy::feature_control::detector_pass_json(input_json)
}

/// The department and workspace overrides in force and those that no longer apply, per feature.
#[pyfunction]
pub fn feature_overrides_json(input_json: &str) -> String {
    cc_policy::feature_control::overrides_json(input_json)
}

/// What changing how far down an organization lets a feature be overridden would do.
#[pyfunction]
pub fn feature_override_plan_json(input_json: &str) -> String {
    cc_policy::feature_control::override_plan_json(input_json)
}

/// Whether a request path is refused because its feature is narrowed for the caller's scope.
#[pyfunction]
pub fn feature_scope_gate_json(input_json: &str) -> String {
    cc_policy::feature_control::scope_gate_json(input_json)
}

/// The rows and nav keys the caller's narrowings hide.
#[pyfunction]
pub fn feature_scope_hidden_json(input_json: &str) -> String {
    cc_policy::feature_control::scope_hidden_json(input_json)
}

/// The System map (`cc_policy::system_map::build_json`): layers, nodes, edges and gaps from the state input plus `facts`.
#[pyfunction]
pub fn system_map_json(input_json: &str) -> String {
    cc_policy::system_map::build_json(input_json)
}

/// The Admin console guide (`cc_policy::admin_flow::guide_json`): the recommended setup order and what each page depends on and feeds.
#[pyfunction]
pub fn admin_flow_json() -> String {
    cc_policy::admin_flow::guide_json()
}

/// The Get started checklist for a viewer (`cc_policy::onboarding::evaluate_json`): input `{admin, facts, progress, can_save}`.
#[pyfunction]
pub fn onboarding_json(input_json: &str) -> String {
    cc_policy::onboarding::evaluate_json(input_json)
}

/// Apply one checklist action to a person's saved progress (`cc_policy::onboarding::apply_json`): input `{admin, progress, request}`.
#[pyfunction]
pub fn onboarding_apply_json(input_json: &str) -> String {
    cc_policy::onboarding::apply_json(input_json)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(feature_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(feature_env_note, m)?)?;
    m.add_function(wrap_pyfunction!(feature_map_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_state_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_explain_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_docs_markdown, m)?)?;
    m.add_function(wrap_pyfunction!(feature_plan_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_controls_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_approval_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_narrowing_resolve_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_detector_pass_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_overrides_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_override_plan_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_scope_gate_json, m)?)?;
    m.add_function(wrap_pyfunction!(feature_scope_hidden_json, m)?)?;
    m.add_function(wrap_pyfunction!(system_map_json, m)?)?;
    m.add_function(wrap_pyfunction!(admin_flow_json, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_json, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_apply_json, m)?)?;
    Ok(())
}
