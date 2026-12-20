//! Binding for `cc_trust`: invoice reconciliation, trust labels and the shadow-run gate. No logic here.
use pyo3::prelude::*;

/// One trust op (`schema`, `parse`, `compare`, `label`, `label_catalog`, `shadow_decide`, `shadow_estimate`,
/// `shadow_measure`) over a JSON payload; a JSON answer. An error is a short fixed message that never echoes input.
#[pyfunction]
pub fn trust_op(py: Python<'_>, op: String, payload: String) -> PyResult<String> {
    py.detach(move || cc_trust::call(&op, &payload)).map_err(pyo3::exceptions::PyValueError::new_err)
}
