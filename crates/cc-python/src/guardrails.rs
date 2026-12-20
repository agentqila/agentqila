//! Python bindings for the guardrail engine.

use pyo3::prelude::*;
use std::sync::Arc;
use cc_safety::guardrails::GuardrailEngine as RustEngine;
use cc_safety::types::GuardrailResult as RustResult;

/// Result of a guardrail check.
#[pyclass(name = "GuardrailCheckResult")]
pub struct PyGuardrailCheckResult {
    #[pyo3(get)]
    passed: bool,
    #[pyo3(get)]
    action: String,
    #[pyo3(get)]
    triggered: Vec<PyGuardrailTrigger>,
}

/// A single guardrail rule that fired.
#[pyclass(name = "GuardrailTrigger")]
#[derive(Clone)]
pub struct PyGuardrailTrigger {
    #[pyo3(get)]
    rule_name: String,
    #[pyo3(get)]
    action: String,
    #[pyo3(get)]
    severity: String,
    #[pyo3(get)]
    matched_preview: String,
    #[pyo3(get)]
    description: String,
}

/// Compiled guardrail engine — YAML-driven rules for prompt injection,
/// indirect injection, data exfiltration, and custom threats.
#[pyclass(name = "GuardrailEngine")]
pub struct PyGuardrailEngine {
    // Shared via `Arc` so `cbe_evaluate` can hand the same engine to an owned
    // `cc_observe::cbe::EvalConfig` without cloning it (`GuardrailEngine`
    // has no `Clone` impl).
    inner: Arc<RustEngine>,
}

#[pymethods]
impl PyGuardrailEngine {
    /// Create with built-in default presets (prompt injection, indirect injection, etc.).
    #[staticmethod]
    fn default_presets() -> Self {
        Self { inner: Arc::new(RustEngine::default_presets()) }
    }

    /// Create from a YAML configuration string.
    #[staticmethod]
    fn from_yaml(yaml: &str) -> PyResult<Self> {
        let engine = RustEngine::from_yaml(yaml)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
        Ok(Self { inner: Arc::new(engine) })
    }

    /// Create from a YAML file path.
    #[staticmethod]
    fn from_file(path: &str) -> PyResult<Self> {
        let engine = RustEngine::from_file(path)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
        Ok(Self { inner: Arc::new(engine) })
    }

    /// Check content against all guardrails.
    ///
    /// `source` controls which rules fire (e.g. "user_message", "tool", "mcp",
    /// "rag", "memory", "llm_response", "system_prompt").
    /// Rules with an empty sources list fire on ALL sources.
    #[pyo3(signature = (content, source = "user_message"))]
    fn check(&self, py: Python<'_>, content: &str, source: &str) -> PyGuardrailCheckResult {
        let result = py.detach(|| self.inner.check(content, source));
        convert_result(result)
    }

    /// Check content with PII and secret counts from SafetyScanner.
    #[pyo3(signature = (content, source, pii_count = 0, secrets_count = 0))]
    fn check_with_safety(
        &self,
        py: Python<'_>,
        content: &str,
        source: &str,
        pii_count: usize,
        secrets_count: usize,
    ) -> PyGuardrailCheckResult {
        let result = py.detach(|| {
            self.inner.check_with_safety(content, source, pii_count, secrets_count)
        });
        convert_result(result)
    }

    /// Like `check_with_safety`, knowing the tool name: a local-read tool's injection match warns instead of
    /// blocking (the rule's `local_read_action`).
    #[pyo3(signature = (content, source, source_name, pii_count = 0, secrets_count = 0))]
    fn check_named(
        &self,
        py: Python<'_>,
        content: &str,
        source: &str,
        source_name: &str,
        pii_count: usize,
        secrets_count: usize,
    ) -> PyGuardrailCheckResult {
        let result = py.detach(|| {
            self.inner.check_named(content, source, source_name, pii_count, secrets_count)
        });
        convert_result(result)
    }

    /// Number of compiled regex rules.
    #[getter]
    fn rule_count(&self) -> usize {
        self.inner.rule_count()
    }
}

impl PyGuardrailEngine {
    /// Borrow the wrapped `GuardrailEngine`.
    #[allow(dead_code)]
    pub(crate) fn inner(&self) -> &RustEngine {
        &self.inner
    }

    /// A shared handle to the wrapped `GuardrailEngine` (a cheap `Arc`
    /// clone, not a deep clone) — used by `observe.rs`'s `cbe_evaluate` to
    /// place the engine into an owned `EvalConfig`.
    pub(crate) fn inner_arc(&self) -> Arc<RustEngine> {
        self.inner.clone()
    }
}

fn convert_result(r: RustResult) -> PyGuardrailCheckResult {
    PyGuardrailCheckResult {
        passed: r.passed,
        action: r.action.to_string(),
        triggered: r.triggered.into_iter().map(|t| PyGuardrailTrigger {
            rule_name: t.rule_name,
            action: t.action.to_string(),
            severity: format!("{:?}", t.severity).to_lowercase(),
            matched_preview: t.matched_preview,
            description: t.description,
        }).collect(),
    }
}

fn event_rows(rows_json: &str) -> PyResult<Vec<cc_safety::injection_report::EventRow>> {
    serde_json::from_str(rows_json).map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))
}

/// The built-in local-read tool names (one list, in Rust).
#[pyfunction]
pub fn guard_local_read_tools() -> Vec<String> {
    cc_safety::guardrails::LOCAL_READ_TOOLS.iter().map(|s| s.to_string()).collect()
}

/// `external`, `local_read` or `user` for a source type and name (built-in tool list).
#[pyfunction]
pub fn guard_source_class(source: &str, name: &str) -> &'static str {
    cc_safety::guardrails::classify_source(source, name).as_str()
}

/// JSON summary of one run's guardrail event rows (a JSON list): counts and the newest events, never text.
#[pyfunction]
pub fn injection_summary(rows_json: &str) -> PyResult<String> {
    Ok(cc_safety::injection_report::summarize(&event_rows(rows_json)?, None).to_string())
}

/// JSON list of producer-shaped findings (`guard_false_positive`, `injection_external`) over event rows.
#[pyfunction]
pub fn injection_findings(rows_json: &str, owner_scope: &str) -> PyResult<String> {
    let f = cc_safety::injection_report::findings(&event_rows(rows_json)?, owner_scope, None);
    serde_json::to_string(&f).map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))
}
