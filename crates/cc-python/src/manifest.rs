//! Python bindings for CompilationManifest.

use pyo3::prelude::*;
use cc_manifest::CompilationManifest;

/// A compilation manifest for restore/inspect.
#[pyclass(name = "CompilationManifest")]
pub struct PyCompilationManifest {
    inner: CompilationManifest,
}

impl PyCompilationManifest {
    pub fn from_rust(m: CompilationManifest) -> Self {
        Self { inner: m }
    }

    /// Access the wrapped `CompilationManifest` — used by `observe.rs` to
    /// build a `RollingManifest` layer from an already-wrapped manifest.
    pub(crate) fn inner(&self) -> &CompilationManifest {
        &self.inner
    }
}

#[pymethods]
impl PyCompilationManifest {
    /// Restore the original uncompressed input.
    fn restore(&self) -> String {
        self.inner.restore()
    }

    /// Expand a specific section to its original content.
    fn expand(&self, section: &str) -> Option<String> {
        self.inner.expand(section)
    }

    /// Get a summary of what the compilation did.
    fn summary(&self) -> PyManifestSummary {
        let s = self.inner.summary();
        PyManifestSummary {
            nodes_kept: s.nodes_kept,
            nodes_summarized: s.nodes_summarized,
            nodes_pruned: s.nodes_pruned,
            nodes_merged: s.nodes_merged,
            tokens_before: s.tokens_before,
            tokens_after: s.tokens_after,
            compression_ratio: s.compression_ratio,
        }
    }
}

/// Summary of compilation actions.
#[pyclass(name = "ManifestSummary")]
#[derive(Clone)]
pub struct PyManifestSummary {
    #[pyo3(get)]
    pub nodes_kept: u32,
    #[pyo3(get)]
    pub nodes_summarized: u32,
    #[pyo3(get)]
    pub nodes_pruned: u32,
    #[pyo3(get)]
    pub nodes_merged: u32,
    #[pyo3(get)]
    pub tokens_before: u32,
    #[pyo3(get)]
    pub tokens_after: u32,
    #[pyo3(get)]
    pub compression_ratio: f32,
}
