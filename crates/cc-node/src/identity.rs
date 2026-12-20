//! Node.js binding of C3 R3 identity decisions (`cc-identity`): glue only. JSON text crosses the boundary and every
//! decision is made in Rust.
//!
//! Fail closed: the call runs under catch_unwind. A panic inside a decision answers
//! `{"ok": false, "error": "engine_error"}`, which every caller treats as a refusal.
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// The contract versions this core answers (`cc_identity::api::SUPPORTED_CONTRACTS`), e.g. `[1]`.
#[napi]
pub fn identity_contracts() -> Vec<u32> {
    cc_identity::api::SUPPORTED_CONTRACTS.iter().map(|&v| u32::from(v)).collect()
}

/// One stateless request (`cc_identity::api::handle`). A JSON response string.
#[napi]
pub fn identity_handle(request: String) -> String {
    guarded(|| cc_identity::api::handle(&request))
}
