//! Python bindings for ContextCompiler.

use pyo3::prelude::*;
use cc_compiler::ContextCompiler as RustCompiler;
use cc_types::{CompilerConfig, OptLevel};
use cc_types::source::{SourceId, SourceInput};
use crate::types::PyCompileResult;
use crate::manifest::PyCompilationManifest;
use crate::safety::PyHotList;

/// The AgentQila -- compress, protect, and evaluate LLM context.
#[pyclass(name = "ContextCompiler")]
pub struct PyContextCompiler {
    inner: RustCompiler,
    min_quality: f32,
    auto_mode: bool,
}

#[pymethods]
impl PyContextCompiler {
    /// Create a new ContextCompiler.
    #[new]
    #[pyo3(signature = (level="O2", budget=None, min_quality=None, safety=true, redact_pii=false, hotlist=None))]
    fn new(
        level: &str,
        budget: Option<u32>,
        min_quality: Option<f32>,
        safety: bool,
        redact_pii: bool,
        hotlist: Option<&PyHotList>,
    ) -> PyResult<Self> {
        let opt_level = match level {
            "O0" => OptLevel::O0,
            "O1" => OptLevel::O1,
            "O2" => OptLevel::O2,
            _ => return Err(pyo3::exceptions::PyValueError::new_err(
                format!("Invalid level '{}'. Use 'O0', 'O1', or 'O2'", level)
            )),
        };

        let auto_mode = budget.is_none();
        let effective_budget = budget.unwrap_or(u32::MAX);

        let config = CompilerConfig {
            level: opt_level,
            safety,
            redact_pii,
            ..Default::default()
        };

        let inner = if let Some(hl) = hotlist {
            RustCompiler::with_hotlist(config, effective_budget, hl.inner.clone())
                .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?
        } else {
            RustCompiler::new(config, effective_budget)
        };

        let min_quality = min_quality.unwrap_or_else(|| cc_compiler::config::current().min_quality);
        Ok(Self { inner, min_quality, auto_mode })
    }

    /// Compile input text, optionally with a task for relevance scoring.
    #[pyo3(signature = (input, task=None))]
    fn compile(&self, py: Python<'_>, input: &str, task: Option<&str>) -> PyResult<PyCompileResult> {
        let result = py.detach(|| {
            if self.auto_mode {
                self.inner.compile_auto(input, task, self.min_quality)
            } else if task.is_some() {
                self.inner.compile_with_task(input, task)
            } else {
                self.inner.compile(input)
            }
        }).map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;

        Ok(PyCompileResult::from_rust(result))
    }

    /// Compile with explicit quality floor (auto mode).
    #[pyo3(signature = (input, task=None, min_quality=None))]
    fn compile_auto(&self, py: Python<'_>, input: &str, task: Option<&str>, min_quality: Option<f32>) -> PyResult<PyCompileResult> {
        let min_quality = min_quality.unwrap_or_else(|| cc_compiler::config::current().min_quality);
        let result = py.detach(|| {
            self.inner.compile_auto(input, task, min_quality)
        }).map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;

        Ok(PyCompileResult::from_rust(result))
    }

    /// Compile with manifest generation for restore/inspect.
    #[pyo3(signature = (input))]
    fn compile_with_manifest(&self, py: Python<'_>, input: &str) -> PyResult<(PyCompileResult, PyCompilationManifest)> {
        let result = py.detach(|| {
            self.inner.compile_with_manifest(input)
        }).map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;

        let (compile_result, manifest) = result;
        Ok((PyCompileResult::from_rust(compile_result), PyCompilationManifest::from_rust(manifest)))
    }

    /// Compile multiple sources with cross-source deduplication.
    ///
    /// Each source is a dict with keys: id (int), label (str), content (str),
    /// and optionally url (str) and retrieved_at (str).
    ///
    /// Example:
    ///   compiler.compile_sources([
    ///       {"id": 0, "label": "Wikipedia", "content": "...", "url": "https://..."},
    ///       {"id": 1, "label": "Blog", "content": "..."},
    ///   ], task="summarize the topic")
    #[pyo3(signature = (sources, task=None))]
    fn compile_sources(
        &self,
        py: Python<'_>,
        sources: Vec<PySourceInput>,
        task: Option<&str>,
    ) -> PyResult<PyCompileResult> {
        let rust_sources: Vec<SourceInput> = sources
            .into_iter()
            .map(|s| s.into_rust())
            .collect();

        let result = py.detach(|| {
            self.inner.compile_sources(&rust_sources, task)
        }).map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;

        Ok(PyCompileResult::from_rust(result))
    }
}

/// A source input for multi-source compilation.
#[pyclass(name = "SourceInput", from_py_object)]
#[derive(Clone)]
pub struct PySourceInput {
    #[pyo3(get, set)]
    pub id: u32,
    #[pyo3(get, set)]
    pub label: String,
    #[pyo3(get, set)]
    pub content: String,
    #[pyo3(get, set)]
    pub url: Option<String>,
    #[pyo3(get, set)]
    pub retrieved_at: Option<String>,
}

#[pymethods]
impl PySourceInput {
    #[new]
    #[pyo3(signature = (id, label, content, url=None, retrieved_at=None))]
    fn new(
        id: u32,
        label: String,
        content: String,
        url: Option<String>,
        retrieved_at: Option<String>,
    ) -> Self {
        Self { id, label, content, url, retrieved_at }
    }
}

impl PySourceInput {
    fn into_rust(self) -> SourceInput {
        SourceInput {
            id: SourceId(self.id),
            label: self.label,
            content: self.content,
            url: self.url,
            retrieved_at: self.retrieved_at,
        }
    }
}

/// Compresses every compression slot of a request body (`cc_compiler::request::compress_body`, C3 R3 CT21): the
/// embedded hosts' compressor. `family`: `anthropic` or `openai_chat`; `opts`: JSON `{level, reuse_scope, workspace,
/// model, dict, safety}` (all optional). Answers JSON `{body, slots, changed, tokens_before, tokens_after, error}`;
/// `body` null means forward the original bytes. ValueError `bad_family` / `bad_opts`. The GIL is released.
#[pyfunction]
#[pyo3(signature = (family, body, opts=""))]
pub fn compress_body(py: Python<'_>, family: &str, body: &str, opts: &str) -> PyResult<String> {
    py.detach(|| cc_compiler::request::compress_body_json(family, body, opts))
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The content-free facts a rule can read about a request body as sent (`cc_compiler::request::context_facts_json`,
/// C3 R3 CT27 / CT28): JSON `{kinds: {kind: {items, tokens}}, tool_outputs_ungranted, ungranted_tools}`.
/// `withheld`: a JSON array of the tool keys the tool gate withheld, or empty for no gate in force (then nothing is
/// ungranted; with a gate, a tool output whose tool cannot be resolved is ungranted too). `gateways`: a JSON array of
/// the base URLs of the CC MCP gateway routes (Responses `mcp_server_ungoverned`). ValueError `bad_family` /
/// `bad_body` / `bad_withheld` / `bad_gateways`. The GIL is released.
#[pyfunction]
#[pyo3(signature = (family, body, withheld="", gateways=""))]
pub fn context_facts(py: Python<'_>, family: &str, body: &str, withheld: &str, gateways: &str) -> PyResult<String> {
    py.detach(|| cc_compiler::request::context_facts_json_with(family, body, withheld, gateways))
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The compression slots of a request body in the proxy loop's order, with the interceptor's names
/// (`cc_compiler::request::items`, C3 R3 CT4 / CT20): JSON `{items: [{path, source, role, name, task, position}],
/// task}`. ValueError `bad_family` / `bad_body`.
#[pyfunction]
pub fn compress_items(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| cc_compiler::request::items_json(family, body))
        .map_err(pyo3::exceptions::PyValueError::new_err)
}
