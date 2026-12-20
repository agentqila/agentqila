//! Python binding for C3 R3 identity decisions (`cc-identity`): glue only. A JSON string crosses the boundary and
//! every decision is made in Rust. The GIL is released around the call (the argument is an owned Rust string by then).
//!
//! Fail closed: a panic inside a decision returns `{"ok": false, "error": "engine_error"}`, which every caller treats
//! as a refusal.

use pyo3::prelude::*;
use std::panic::{catch_unwind, AssertUnwindSafe};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// One stateless request (`cc_identity::api::handle`). A JSON response string.
#[pyfunction]
pub fn identity_handle(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_identity::api::handle(&request)))
}

/// The contract versions this core answers (`cc_identity::api::SUPPORTED_CONTRACTS`), e.g. `[1]`.
#[pyfunction]
pub fn identity_contracts() -> Vec<u16> {
    cc_identity::api::SUPPORTED_CONTRACTS.iter().map(|&v| u16::from(v)).collect()
}

/// Purpose-bound attestation and isolated replay decisions. Host-held seeds are separate from JSON payloads.
#[pyfunction]
#[pyo3(signature = (request, secret=None))]
pub fn assurance_handle(py: Python<'_>, request: String, secret: Option<Vec<u8>>) -> String {
    py.detach(move || guarded(|| {
        let size=request.len();
        // Bounded, host-assembled production inventories can contain 80,000
        // receipts. Signed bodies and all other operations keep the smaller cap.
        if size>128*1024*1024 {return r#"{"ok":false,"error":"assurance_payload_limit"}"#.to_string();}
        let result=serde_json::from_str(&request).map_err(|_|"invalid_assurance_json")
            .and_then(|value:serde_json::Value| {
                if size>8*1024*1024 && !matches!(value["op"].as_str(),Some("production_evaluate"|"rollout_transition")) {
                    return Err("assurance_payload_limit");
                }
                cc_identity::assurance::call(&value,secret.as_deref())
            });
        match result {
            Ok(value)=>serde_json::json!({"ok":true,"result":value}).to_string(),
            Err(code)=>serde_json::json!({"ok":false,"error":code}).to_string(),
        }
    }))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(identity_handle, m)?)?;
    m.add_function(wrap_pyfunction!(identity_contracts, m)?)?;
    m.add_function(wrap_pyfunction!(assurance_handle, m)?)?;
    Ok(())
}
