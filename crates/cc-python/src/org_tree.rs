//! Binding for `cc_policy::org_tree`: the organization tree, its pages, search and tabs. No logic here.
use pyo3::prelude::*;

/// The tree, a children page, a search, a selection or a tab for the viewer's facts (`cc_policy::org_tree::tree_json`).
#[pyfunction]
pub fn org_tree_json(input_json: &str) -> String {
    cc_policy::org_tree::tree_json(input_json)
}

/// Validate a new organization name (`cc_policy::org_tree::org_name_check_json`).
#[pyfunction]
pub fn org_name_check_json(name: &str) -> String {
    cc_policy::org_tree::org_name_check_json(name)
}

/// The node ids the viewer may open, for the scope-tree preferences (`cc_policy::org_tree::visible_nodes_json`).
#[pyfunction]
pub fn org_tree_visible_nodes_json(facts_json: &str) -> String {
    cc_policy::org_tree::visible_nodes_json(facts_json)
}

/// Normalize a person's scope-tree preferences document (`cc_policy::scope_prefs::normalize_json`).
#[pyfunction]
pub fn scope_prefs_normalize_json(input_json: &str) -> String {
    cc_policy::scope_prefs::normalize_json(input_json)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(org_tree_visible_nodes_json, m)?)?;
    m.add_function(wrap_pyfunction!(scope_prefs_normalize_json, m)?)?;
    m.add_function(wrap_pyfunction!(org_tree_json, m)?)?;
    m.add_function(wrap_pyfunction!(org_name_check_json, m)?)?;
    Ok(())
}
