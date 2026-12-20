//! Binding for `cc_models`: model connections and roles. No logic here; operation name plus JSON in, JSON out.
use pyo3::prelude::*;

/// Model connections and roles (`cc_models`): schema, connection validation, role binding verdicts, the data-handling
/// guard, fallback resolution, spend gate, cost estimates, recommendations, discovery parsing, the content-free Test,
/// `slm_worth_it` and the effective bindings of the existing settings. ValueError on an unknown operation or bad input.
#[pyfunction]
pub fn models_op(op: String, payload: String) -> PyResult<String> {
    cc_models::call_json(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}
