//! Python binding for the connector framework (`cc_integrations`): one operation name plus JSON in, JSON out.
//! ValueError on an unknown operation or invalid input (the message never carries the input).
use pyo3::prelude::*;

/// The connector contract this core answers.
#[pyfunction]
pub fn integrations_contract() -> u32 {
    cc_integrations::CONNECTOR_CONTRACT
}

/// A connector decision (`cc_integrations::run_op`): schema, validate, check_target, resolve_ref, envelope, retry_plan,
/// accept, dead_letter, health, test_plan, test_result, audit, changed_fields, flag_on. Nothing here does network I/O.
#[pyfunction]
pub fn integrations_op(op: String, payload: String) -> PyResult<String> {
    cc_integrations::run_op(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The audit log hash chain (`cc_integrations::audit_chain::run_op`): genesis, hash, verify, head_check, export. JSON
/// in, JSON out; the canonical encoding and the verification walk live in Rust. ValueError never carries the input.
#[pyfunction]
pub fn audit_chain_op(op: String, payload: String) -> PyResult<String> {
    cc_integrations::audit_chain::run_op(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(integrations_contract, m)?)?;
    m.add_function(wrap_pyfunction!(integrations_op, m)?)?;
    m.add_function(wrap_pyfunction!(audit_chain_op, m)?)?;
    Ok(())
}
