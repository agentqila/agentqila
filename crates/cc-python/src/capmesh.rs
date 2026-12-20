//! Python binding for the CapMesh host ops (`cc_catalog::capmesh_host::handle`, which also answers the vendored
//! adapter ops of `cc_capmesh`): glue only. A JSON request string in, a JSON answer out; a panic answers
//! `{"ok": false, "error": "engine_error"}`.
use pyo3::prelude::*;
use std::panic::{catch_unwind, AssertUnwindSafe};

/// One request `{"contract": 1, "op": ..., ...}`: adapter ops (`asset`, `use_verdict`, `feed_apply`, `facts`, `peer`,
/// `approval_item`, `decision_request`) and host ops (`host_*`).
#[pyfunction]
pub fn capmesh_adapter(py: Python<'_>, request: String) -> String {
    py.detach(move || {
        catch_unwind(AssertUnwindSafe(|| cc_catalog::capmesh_host::handle(&request)))
            .unwrap_or_else(|_| r#"{"ok":false,"error":"engine_error"}"#.to_string())
    })
}

/// The adapter contract this core answers.
#[pyfunction]
pub fn capmesh_contract() -> u32 {
    cc_capmesh::CONTRACT
}
