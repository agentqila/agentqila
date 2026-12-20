//! Python bindings for the policy engine.

use pyo3::prelude::*;
use std::sync::Arc;
use cc_safety::policy::PolicyEngine as RustEngine;
use cc_safety::policy::PolicyCheck as RustCheck;

/// Result of scoring a response against all configured policies.
#[pyclass(name = "PolicyCheckResult")]
pub struct PyPolicyCheckResult {
    #[pyo3(get)]
    score: f32,
    #[pyo3(get)]
    violations: Vec<PyPolicyViolation>,
}

/// One violation found by `PolicyEngine::check`.
#[pyclass(name = "PolicyViolation")]
#[derive(Clone)]
pub struct PyPolicyViolation {
    #[pyo3(get)]
    rule_name: String,
    #[pyo3(get)]
    matched_text: String,
    #[pyo3(get)]
    severity: String,
}

/// Compiled policy engine — YAML-driven, scores responses against custom
/// business rules.
#[pyclass(name = "PolicyEngine")]
pub struct PyPolicyEngine {
    // Shared via `Arc`, same pattern as `PyGuardrailEngine`, so the engine
    // can be placed into an owned `cc_observe::cbe::EvalConfig`.
    inner: Arc<RustEngine>,
}

#[pymethods]
impl PyPolicyEngine {
    /// An engine with no rules — `check` always returns score 1.0, no violations.
    #[staticmethod]
    fn empty() -> Self {
        Self { inner: Arc::new(RustEngine::empty()) }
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

    /// Score `text` against every configured policy rule.
    fn check(&self, py: Python<'_>, text: &str) -> PyPolicyCheckResult {
        let result = py.detach(|| self.inner.check(text));
        convert_check(result)
    }
}

impl PyPolicyEngine {
    /// A shared handle to the wrapped `PolicyEngine` (a cheap `Arc` clone,
    /// not a deep clone), for placing into an owned `EvalConfig`.
    #[allow(dead_code)]
    pub(crate) fn inner_arc(&self) -> Arc<RustEngine> {
        self.inner.clone()
    }
}

fn convert_check(r: RustCheck) -> PyPolicyCheckResult {
    PyPolicyCheckResult {
        score: r.score,
        violations: r.violations.into_iter().map(|v| PyPolicyViolation {
            rule_name: v.rule_name,
            matched_text: v.matched_text,
            severity: v.severity,
        }).collect(),
    }
}
