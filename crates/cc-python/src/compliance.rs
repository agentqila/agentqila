//! Binding for `cc_compliance`: the compliance scanner. No logic here; operation name plus JSON in, JSON out.
use pyo3::prelude::*;

/// A compliance decision (`cc_compliance::run_op`): frameworks, pack, evidence_catalog, scan, check_attestation, csv.
/// ValueError on an unknown operation, an unknown or unavailable framework, or bad input.
#[pyfunction]
pub fn compliance_op(op: String, payload: String) -> PyResult<String> {
    cc_compliance::run_op(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}
