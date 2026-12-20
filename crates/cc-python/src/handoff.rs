//! Python binding for agent handoff reports.

use cc_handoff::analysis::{build_report, report_json, Prices};
use cc_handoff::transcript::load_session;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Load a Claude Code session transcript (plus its subagents) and return the
/// handoff report as JSON, the same document as `cc-handoff replay --json`.
#[pyfunction]
pub fn handoff_report(py: Python<'_>, path: &str) -> PyResult<String> {
    let path = path.to_string();
    py.detach(move || {
        let session = load_session(std::path::Path::new(&path))
            .map_err(|e| PyValueError::new_err(format!("{path}: {e}")))?;
        let report = build_report(&session, &Prices::anthropic_opus());
        let v = report_json(&session, &report).map_err(|e| PyValueError::new_err(e.to_string()))?;
        serde_json::to_string(&v)
            .map_err(|e| PyValueError::new_err(e.to_string()))
    })
}
