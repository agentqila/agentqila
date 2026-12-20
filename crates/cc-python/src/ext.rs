//! Binding for `cc_ext`: extensions. No logic here; operation name plus JSON in, JSON out.
use pyo3::prelude::*;

/// The extension contract version a host checks.
#[pyfunction]
pub fn ext_contract() -> u32 {
    cc_ext::EXT_CONTRACT
}

/// An extension decision (`cc_ext::run_op`): schema, validate, classify, verify, seal, lifecycle, remote_* and conformance_*.
/// ValueError on an unknown operation or bad input.
#[pyfunction]
pub fn ext_op(op: String, payload: String) -> PyResult<String> {
    cc_ext::run_op(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}
