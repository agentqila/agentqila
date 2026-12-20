//! Python bindings for safety scanner and hot list.

use pyo3::prelude::*;
use cc_safety::HotList;

/// A configurable hot list for PII, secret, block, and flag rules.
#[pyclass(name = "HotList")]
#[derive(Clone)]
pub struct PyHotList {
    pub inner: HotList,
}

#[pymethods]
impl PyHotList {
    /// Create an empty hot list.
    #[new]
    fn new() -> Self {
        Self { inner: HotList::default() }
    }

    /// Create a hot list from a YAML string.
    #[staticmethod]
    fn from_yaml(yaml: &str) -> PyResult<Self> {
        let hl = HotList::from_yaml(yaml)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
        Ok(Self { inner: hl })
    }

    /// Create a hot list from a YAML file.
    #[staticmethod]
    fn from_file(path: &str) -> PyResult<Self> {
        let hl = HotList::from_file(path)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
        Ok(Self { inner: hl })
    }

    /// Add a PII detection pattern.
    fn add_pii(&mut self, name: &str, pattern: &str) {
        self.inner.add_pii(name, pattern);
    }

    /// Add a secret detection pattern.
    fn add_secret(&mut self, name: &str, pattern: &str) {
        self.inner.add_secret(name, pattern);
    }

    /// Add a block rule.
    #[pyo3(signature = (name, pattern=None, keywords=None))]
    fn add_block(&mut self, name: &str, pattern: Option<&str>, keywords: Option<Vec<String>>) {
        self.inner.add_block(name, pattern, keywords.unwrap_or_default());
    }

    /// Add a flag rule.
    #[pyo3(signature = (name, pattern=None, keywords=None))]
    fn add_flag(&mut self, name: &str, pattern: Option<&str>, keywords: Option<Vec<String>>) {
        self.inner.add_flag(name, pattern, keywords.unwrap_or_default());
    }
}
