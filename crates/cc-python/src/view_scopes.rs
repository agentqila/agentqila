//! Binding for `cc_policy::view_scopes`: the page-by-level matrix and the resolver. No logic here.
use pyo3::prelude::*;

/// The whole page-by-level matrix as JSON (`cc_policy::view_scopes::matrix_json`).
#[pyfunction]
pub fn view_scopes_matrix_json() -> String {
    cc_policy::view_scopes::matrix_json()
}

/// The viewer's options on a page and the set a requested level covers (`cc_policy::view_scopes::resolve_json`).
#[pyfunction]
pub fn view_scopes_resolve_json(input_json: &str) -> String {
    cc_policy::view_scopes::resolve_json(input_json)
}

/// The facts an administrator would have in a chosen role, for a read-only preview (`cc_policy::view_scopes::view_as_json`).
#[pyfunction]
pub fn view_scopes_view_as_json(input_json: &str) -> String {
    cc_policy::view_scopes::view_as_json(input_json)
}

/// The level each person's grants sit at (`cc_policy::view_scopes::principal_levels_json`).
#[pyfunction]
pub fn view_scopes_principal_levels_json(input_json: &str) -> String {
    cc_policy::view_scopes::principal_levels_json(input_json)
}

/// Workspace / department / owner scope, chips, filter and roll-up of an admin list's rows (`cc_policy::view_scopes::row_scopes_json`).
#[pyfunction]
pub fn view_scopes_row_scopes_json(input_json: &str) -> String {
    cc_policy::view_scopes::row_scopes_json(input_json)
}

/// Owner decisions of service accounts and agents (`cc_policy::ownership::call_json`): `which` is `assign`, `chip`,
/// `backfill` or `summary`.
#[pyfunction]
pub fn ownership_json(which: &str, input_json: &str) -> String {
    cc_policy::ownership::call_json(which, input_json)
}

/// The sample organization's dataset (`cc_policy::sample_org::dataset_json`).
#[pyfunction]
pub fn sample_org_dataset_json() -> String {
    cc_policy::sample_org::dataset_json()
}

/// Whether the sample may be loaded, from counts Python gathered (`cc_policy::sample_org::plan_json`).
#[pyfunction]
pub fn sample_org_plan_json(input_json: &str) -> String {
    cc_policy::sample_org::plan_json(input_json)
}

/// The sample's status answer (`cc_policy::sample_org::status_json`).
#[pyfunction]
pub fn sample_org_status_json(input_json: &str) -> String {
    cc_policy::sample_org::status_json(input_json)
}

/// The plan for splitting a workspace by client (`cc_policy::split_workspaces::plan_json`).
#[pyfunction]
pub fn split_workspaces_plan_json(input_json: &str) -> String {
    cc_policy::split_workspaces::plan_json(input_json)
}

/// Whether an undo manifest is ours and well formed (`cc_policy::split_workspaces::manifest_check_json`).
#[pyfunction]
pub fn split_workspaces_manifest_check_json(input_json: &str) -> String {
    cc_policy::split_workspaces::manifest_check_json(input_json)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(split_workspaces_plan_json, m)?)?;
    m.add_function(wrap_pyfunction!(split_workspaces_manifest_check_json, m)?)?;
    m.add_function(wrap_pyfunction!(view_scopes_view_as_json, m)?)?;
    m.add_function(wrap_pyfunction!(view_scopes_matrix_json, m)?)?;
    m.add_function(wrap_pyfunction!(view_scopes_principal_levels_json, m)?)?;
    m.add_function(wrap_pyfunction!(view_scopes_resolve_json, m)?)?;
    m.add_function(wrap_pyfunction!(view_scopes_row_scopes_json, m)?)?;
    m.add_function(wrap_pyfunction!(ownership_json, m)?)?;
    m.add_function(wrap_pyfunction!(sample_org_dataset_json, m)?)?;
    m.add_function(wrap_pyfunction!(sample_org_plan_json, m)?)?;
    m.add_function(wrap_pyfunction!(sample_org_status_json, m)?)?;
    Ok(())
}
