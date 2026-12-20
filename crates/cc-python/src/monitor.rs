//! Python bindings for the configurable monitoring policy.

use pyo3::prelude::*;
use cc_safety::monitor::{MonitorConfig, SourcePolicy, SpanPolicy};

/// Per-source monitoring policy exposed to Python.
#[pyclass(name = "SourcePolicy")]
#[derive(Clone)]
pub struct PySourcePolicy {
    #[pyo3(get)]
    pub compress: bool,
    #[pyo3(get)]
    pub min_tokens: u32,
    #[pyo3(get)]
    pub scan_pii: bool,
    #[pyo3(get)]
    pub guardrails: bool,
    #[pyo3(get)]
    pub log_content: bool,
    #[pyo3(get)]
    pub log_metrics: bool,
}

impl From<SourcePolicy> for PySourcePolicy {
    fn from(p: SourcePolicy) -> Self {
        Self {
            compress: p.compress,
            min_tokens: p.min_tokens,
            scan_pii: p.scan_pii,
            guardrails: p.guardrails,
            log_content: p.log_content,
            log_metrics: p.log_metrics,
        }
    }
}

/// Per-span monitoring policy exposed to Python.
#[pyclass(name = "SpanPolicy")]
#[derive(Clone)]
pub struct PySpanPolicy {
    #[pyo3(get)]
    pub budget_limit: u32,
    #[pyo3(get)]
    pub max_tool_calls: u32,
    #[pyo3(get)]
    pub alert_on_pii: bool,
    #[pyo3(get)]
    pub log_content: Option<bool>,
}

impl From<SpanPolicy> for PySpanPolicy {
    fn from(p: SpanPolicy) -> Self {
        Self {
            budget_limit: p.budget_limit,
            max_tool_calls: p.max_tool_calls,
            alert_on_pii: p.alert_on_pii,
            log_content: p.log_content,
        }
    }
}

/// Configurable monitoring policy — controls what CC does per source type.
///
/// Defines per-source policies for compression, PII scanning, guardrails,
/// content logging, and metrics emission. Can be loaded from YAML.
///
/// Example::
///
///     config = MonitorConfig()
///     config.should_compress("tool", 100)   # True
///     config.should_compress("user_message", 100)  # False
///
///     config = MonitorConfig.from_yaml('''
///     sources:
///       tool:
///         compress: true
///         min_tokens: 200
///     ''')
#[pyclass(name = "MonitorConfig")]
pub struct PyMonitorConfig {
    pub inner: MonitorConfig,
}

#[pymethods]
impl PyMonitorConfig {
    /// Create a MonitorConfig with built-in defaults.
    #[new]
    fn new() -> Self {
        Self {
            inner: MonitorConfig::default(),
        }
    }

    /// Load a MonitorConfig from a YAML string.
    #[staticmethod]
    fn from_yaml(yaml: &str) -> PyResult<Self> {
        let config = MonitorConfig::from_yaml(yaml)
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
        Ok(Self { inner: config })
    }

    /// Load a MonitorConfig from a YAML file path.
    #[staticmethod]
    fn from_file(path: &str) -> PyResult<Self> {
        let config = MonitorConfig::from_file(path)
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
        Ok(Self { inner: config })
    }

    /// Check if compression should run for this source and token count.
    fn should_compress(&self, source: &str, token_count: u32) -> bool {
        self.inner.should_compress(source, token_count)
    }

    /// Check if PII scanning should run for this source.
    fn should_scan_pii(&self, source: &str) -> bool {
        self.inner.should_scan_pii(source)
    }

    /// Check if guardrails should run for this source.
    fn should_run_guardrails(&self, source: &str) -> bool {
        self.inner.should_run_guardrails(source)
    }

    /// Check if content should be logged for this source.
    ///
    /// If span_name is provided, span-level log_content override takes precedence.
    #[pyo3(signature = (source, span_name = None))]
    fn should_log_content(&self, source: &str, span_name: Option<&str>) -> bool {
        self.inner.should_log_content(source, span_name)
    }

    /// Check if metrics should be logged for this source.
    fn should_log_metrics(&self, source: &str) -> bool {
        self.inner.should_log_metrics(source)
    }

    /// Get the full SourcePolicy for a source type.
    ///
    /// Falls back to a permissive default for unknown sources.
    fn policy_for(&self, source: &str) -> PySourcePolicy {
        self.inner.policy_for(source).into()
    }

    /// Get the SpanPolicy for a span name.
    ///
    /// Falls back to the "default" span policy, then SpanPolicy defaults.
    fn span_policy(&self, span_name: &str) -> PySpanPolicy {
        self.inner.span_policy(span_name).into()
    }
}
