//! Python binding of the OBO token-exchange core (`cc_identity::obo`): glue only. JSON text crosses the boundary.
use pyo3::prelude::*;

/// The exchange request as JSON `{"ok":true,"url","content_type","body"}` or `{"ok":false,"code"}`.
#[pyfunction]
pub fn obo_build_request(py: Python<'_>, config_json: String, subject_token: String, client_secret: String) -> String {
    py.detach(move || cc_identity::obo::build_request_json(&config_json, &subject_token, &client_secret))
}

/// The gateway's own client-credentials request as JSON (same shape as `obo_build_request`).
#[pyfunction]
pub fn obo_build_client_credentials_request(py: Python<'_>, config_json: String, client_secret: String) -> String {
    py.detach(move || cc_identity::obo::build_client_credentials_request_json(&config_json, &client_secret))
}

/// The validated answer as JSON `{"ok":true,"access_token","expires_at"}` or `{"ok":false,"code"}`.
#[pyfunction]
pub fn obo_read_answer(py: Python<'_>, config_json: String, status: u16, body: String, now: u64) -> String {
    py.detach(move || cc_identity::obo::read_answer_json(&config_json, status, &body, now))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(obo_build_request, m)?)?;
    m.add_function(wrap_pyfunction!(obo_build_client_credentials_request, m)?)?;
    m.add_function(wrap_pyfunction!(obo_read_answer, m)?)?;
    Ok(())
}
