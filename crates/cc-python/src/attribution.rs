//! Binding for `cc_catalog::attribution` (local-mode traffic attribution, L4). No logic here.
use cc_catalog::attribution as at;
use pyo3::prelude::*;
use pyo3::types::PyDict;

/// `{allowed, workspace, via, status, reason}` for one request: the token's workspace (if any), the request's
/// client profile (if any), the admin mappings `[(client, workspace)]`, the active workspace ids and the enforcement word.
#[pyfunction]
#[pyo3(signature = (token_workspace, client, mappings, active, enforcement))]
pub fn attribution_decide<'py>(
    py: Python<'py>,
    token_workspace: Option<String>,
    client: Option<String>,
    mappings: Vec<(String, String)>,
    active: Vec<String>,
    enforcement: String,
) -> PyResult<Bound<'py, PyDict>> {
    let maps: Vec<at::Mapping> = mappings.into_iter().map(|(client, workspace)| at::Mapping { client, workspace }).collect();
    let d = at::decide(token_workspace.as_deref(), client.as_deref(), &maps, &active, &enforcement);
    let m = PyDict::new(py);
    m.set_item("allowed", d.allowed)?;
    m.set_item("workspace", d.workspace)?;
    m.set_item("via", d.via)?;
    m.set_item("status", d.status)?;
    m.set_item("reason", d.reason)?;
    Ok(m)
}

/// `(ok, reason)`: the reason is `""` when the mapping is valid, else `unknown_client` or `unknown_workspace`.
#[pyfunction]
pub fn attribution_validate_mapping(client: &str, workspace: &str, clients: Vec<String>, active: Vec<String>) -> (bool, String) {
    match at::validate_mapping(client, workspace, &clients, &active) {
        Ok(()) => (true, String::new()),
        Err(e) => (false, e.to_string()),
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(attribution_decide, m)?)?;
    m.add_function(wrap_pyfunction!(attribution_validate_mapping, m)?)?;
    Ok(())
}
