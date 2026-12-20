//! Python wrapper types for compile results and stats.

use pyo3::prelude::*;
use cc_compiler::CompileResult;
use cc_compiler::CompileStats;
use cc_safety::ScanResult;

/// Result of a compilation.
#[pyclass(name = "CompileResult")]
pub struct PyCompileResult {
    /// The compressed output text.
    #[pyo3(get)]
    pub output: String,
    /// Compilation statistics.
    #[pyo3(get)]
    pub stats: PyCompileStats,
    /// Safety scan results.
    #[pyo3(get)]
    pub safety: PyScanResult,
}

impl PyCompileResult {
    pub fn from_rust(r: CompileResult) -> Self {
        Self {
            output: r.output.to_text(),
            stats: PyCompileStats::from_rust(&r.stats),
            safety: PyScanResult::from_rust(&r.safety),
        }
    }
}

/// Compilation statistics.
#[pyclass(name = "CompileStats")]
#[derive(Clone)]
pub struct PyCompileStats {
    #[pyo3(get)]
    pub input_tokens: u32,
    #[pyo3(get)]
    pub output_tokens: u32,
    #[pyo3(get)]
    pub compression_ratio: f32,
    #[pyo3(get)]
    pub quality_score: f32,
    #[pyo3(get)]
    pub passes_run: Vec<String>,
    #[pyo3(get)]
    pub latency_ms: f64,
}

impl PyCompileStats {
    pub fn from_rust(s: &CompileStats) -> Self {
        Self {
            input_tokens: s.input_tokens,
            output_tokens: s.output_tokens,
            compression_ratio: s.compression_ratio,
            quality_score: s.quality_score,
            passes_run: s.passes_run.clone(),
            latency_ms: s.latency_ms,
        }
    }
}

/// Safety scan results.
#[pyclass(name = "ScanResult")]
#[derive(Clone)]
pub struct PyScanResult {
    #[pyo3(get)]
    pub pii_count: usize,
    #[pyo3(get)]
    pub secrets_count: usize,
    #[pyo3(get)]
    pub flags_count: usize,
    #[pyo3(get)]
    pub is_blocked: bool,
    #[pyo3(get)]
    pub is_clean: bool,
    #[pyo3(get)]
    pub moderation_count: usize,
    #[pyo3(get)]
    pub safety_score: f32,
    moderation_categories: Vec<String>,
}

#[pymethods]
impl PyScanResult {
    /// List of flagged moderation categories (deduplicated).
    #[getter]
    fn moderation_categories(&self) -> Vec<String> {
        self.moderation_categories.clone()
    }
}

impl PyScanResult {
    pub fn from_rust(s: &ScanResult) -> Self {
        let mut cats: Vec<String> = s.moderation.iter()
            .map(|m| m.category.clone())
            .collect::<std::collections::HashSet<_>>()
            .into_iter()
            .collect();
        cats.sort();
        Self {
            pii_count: s.pii.len(),
            secrets_count: s.secrets.len(),
            flags_count: s.flags.len(),
            is_blocked: s.is_blocked(),
            is_clean: s.is_clean(),
            moderation_count: s.moderation.len(),
            safety_score: s.safety_score,
            moderation_categories: cats,
        }
    }
}
