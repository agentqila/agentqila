//! Bindings for the context units and the context diff (workbench M2a, `cc_manifest::context_units`). Thin: JSON in,
//! JSON out; all logic is in the crate.

use cc_manifest::context_units::{diff, record, turn_references, RequestUnits, UnitInput, UnitKey};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Records one request's units. `secret`: the 32-byte installation secret, or empty/None for no key (then no
/// fingerprints and position ids). `units_json`: `[{position, source, name, reference?, before, after}]`;
/// `referenced_json`: `[raw reference]`. Returns `RequestUnits` JSON (metadata only, never the text).
#[pyfunction]
#[pyo3(signature = (secret, workspace, units_json, referenced_json="[]"))]
pub fn context_units_record(secret: Option<&[u8]>, workspace: &str, units_json: &str, referenced_json: &str) -> PyResult<String> {
    let inputs: Vec<UnitInput> = serde_json::from_str(units_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let refs: Vec<String> = serde_json::from_str(referenced_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let key = secret.and_then(|s| <[u8; 32]>::try_from(s).ok()).map(|k| UnitKey::new(&k));
    Ok(serde_json::to_string(&record(key.as_ref(), workspace, &inputs, &refs)).expect("serializable"))
}

/// The context diff of two recorded requests (`RequestUnits` JSON each; A = baseline, B = the turn under suspicion).
#[pyfunction]
pub fn context_units_diff(a_json: &str, b_json: &str) -> PyResult<String> {
    let a: RequestUnits = serde_json::from_str(a_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let b: RequestUnits = serde_json::from_str(b_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(serde_json::to_string(&diff(&a, &b)).expect("serializable"))
}

/// Raw references the current turn of an Anthropic Messages body points at (JSON list); `[]` for other shapes or
/// unparseable input.
#[pyfunction]
pub fn context_units_turn_refs(body_json: &str) -> String {
    let refs = serde_json::from_str(body_json).map(|v| turn_references(&v)).unwrap_or_default();
    serde_json::to_string(&refs).expect("serializable")
}

/// Registers the functions.
#[pyfunction]
#[pyo3(signature = (request_id, workspace="", tool_call_id=None, secret=None, run_id=None))]
pub fn context_correlation(request_id: &str, workspace: &str, tool_call_id: Option<&str>, secret: Option<&[u8]>, run_id: Option<&str>) -> String {
    let key = secret.and_then(|s| <&[u8;32]>::try_from(s).ok());
    serde_json::to_string(&cc_manifest::correlation::identify(request_id, workspace, tool_call_id, key, run_id)).expect("serializable")
}

/// Registers the functions.
#[pyfunction]
pub fn workbench_op(op: &str, payload: &str, secret: &[u8]) -> PyResult<String> {
    let key: &[u8; 32] = secret.try_into().map_err(|_| PyValueError::new_err("workbench_key_required"))?;
    if payload.len() > 4 * 1024 * 1024 { return Err(PyValueError::new_err("workbench_payload_too_large")); }
    let value = serde_json::from_str(payload).map_err(|_| PyValueError::new_err("invalid_workbench_json"))?;
    let out = if let Some(op) = op.strip_prefix("workflow_") {
        cc_manifest::workflow::call(op, &value, key)
    } else {
        cc_manifest::workbench::call(op, &value, key)
    }.map_err(PyValueError::new_err)?;
    serde_json::to_string(&out).map_err(|_| PyValueError::new_err("workbench_serialization_failed"))
}

/// Registers the functions.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(context_units_record, m)?)?;
    m.add_function(wrap_pyfunction!(context_correlation, m)?)?;
    m.add_function(wrap_pyfunction!(context_units_diff, m)?)?;
    m.add_function(wrap_pyfunction!(context_units_turn_refs, m)?)?;
    m.add_function(wrap_pyfunction!(workbench_op, m)?)?;
    m.add_function(wrap_pyfunction!(flight_record, m)?)?;
    m.add_function(wrap_pyfunction!(flight_build, m)?)?;
    Ok(())
}

#[pyfunction]
pub fn flight_record(payload: &str, secret: Option<&[u8]>) -> PyResult<String> {
    if payload.len()>128*1024 { return Err(PyValueError::new_err("flight_payload_limit")); }
    let value=serde_json::from_str(payload).map_err(|_| PyValueError::new_err("flight_invalid_json"))?;
    let key=secret.and_then(|s| <&[u8;32]>::try_from(s).ok());
    cc_manifest::flight::record(&value,key).map(|v|v.to_string()).map_err(PyValueError::new_err)
}

#[pyfunction]
pub fn flight_build(payload: &str) -> PyResult<String> {
    if payload.len()>16*1024*1024 { return Err(PyValueError::new_err("flight_payload_limit")); }
    let value=serde_json::from_str(payload).map_err(|_| PyValueError::new_err("flight_invalid_json"))?;
    cc_manifest::flight::build(&value).map(|v|v.to_string()).map_err(PyValueError::new_err)
}
