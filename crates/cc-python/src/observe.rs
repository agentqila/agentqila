//! Python bindings for CBE (Compression-Based Evaluation).

use pyo3::prelude::*;
use cc_observe::cbe::{RollingManifest as RustManifest, ContextSource, EvalConfig, TraceContext};
use cc_observe::cbe::types::ToolCallRecord;

/// Accumulates compilation manifests across turns, sources, and agents —
/// used for entity provenance lookups by CBE's groundedness/hallucination
/// signals.
#[pyclass(name = "RollingManifest")]
#[derive(Default)]
pub struct PyRollingManifest {
    inner: RustManifest,
}

#[pymethods]
impl PyRollingManifest {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    /// Add a layer. `kind`/`provider` build a `ContextSource`. `manifest` is
    /// a `context_compiler.CompilationManifest` already produced by a prior
    /// `compile()` call.
    #[pyo3(signature = (kind, provider, turn, agent_id, manifest, metadata = None))]
    fn add_layer(
        &mut self,
        kind: &str,
        provider: &str,
        turn: u32,
        agent_id: &str,
        manifest: &crate::manifest::PyCompilationManifest,
        metadata: Option<std::collections::HashMap<String, String>>,
    ) {
        let source = ContextSource::with_metadata(kind, provider, metadata.unwrap_or_default());
        self.inner.add_layer(source, turn, agent_id, manifest.inner().clone());
    }
}

impl PyRollingManifest {
    /// Access the wrapped `RollingManifest` — used by `cbe_evaluate`.
    pub(crate) fn inner(&self) -> &RustManifest {
        &self.inner
    }
}

/// Complete CBE evaluation result — core content-quality signals, plus
/// optional behavioral/safety signals when their inputs were supplied.
#[pyclass(name = "CbeEvaluation")]
pub struct PyCbeEvaluation {
    inner: cc_observe::cbe::CbeEvaluation,
}

#[pymethods]
impl PyCbeEvaluation {
    #[getter]
    fn groundedness_score(&self) -> f32 {
        self.inner.groundedness.score
    }

    #[getter]
    fn hallucination_score(&self) -> Option<f32> {
        self.inner.hallucination.measured.then_some(self.inner.hallucination.score)
    }

    #[getter]
    fn relevancy_score(&self) -> f32 {
        self.inner.relevancy.score
    }

    #[getter]
    fn overall_score(&self) -> f32 {
        self.inner.overall_score
    }

    #[getter]
    fn signal_count(&self) -> u32 {
        self.inner.signal_count
    }

    #[getter]
    fn latency_us(&self) -> u64 {
        self.inner.latency_us
    }

    /// Full breakdown (all computed categories/signals) as a JSON string.
    /// Parse this on the Python side for anything beyond the scalar
    /// getters above.
    fn to_json(&self) -> PyResult<String> {
        serde_json::to_string(&self.inner)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))
    }

    /// The breakdown with nothing derived from the evaluated text (scores, counts, flags and labels only), as a
    /// JSON string: `cc_observe::cbe::content_free_breakdown`. Stored when content storage is off.
    fn to_json_content_free(&self) -> String {
        cc_observe::cbe::content_free_breakdown(&self.inner).to_string()
    }
}

/// Run CBE evaluation (content-quality + optionally behavioral/safety).
///
/// `tool_calls_json` is a JSON array of `{"tool": ..., "args_json": ...,
/// "result_text": ..., "status": "Success"|"Error", "timestamp": ...}`
/// objects (or `None`/empty for no tool calls). `guardrail_engine`, if
/// supplied, enables safety signals (prompt injection/jailbreak detection).
///
/// Builds a `cc_observe::cbe::EvalConfig` and delegates to the shared
/// `cc_observe::cbe::evaluate_cbe_full`, so category dispatch and the
/// `signal_count`/`overall_score` aggregation are the exact same logic the
/// Rust API uses (no duplicated formula here). The guardrail engine is
/// shared into the config via a cheap `Arc` clone. Behavioral signals are
/// enabled when `tool_calls_json` is supplied; safety signals when
/// `guardrail_engine` is supplied. The evaluation itself runs with the GIL
/// released. `latency_us` on the result covers this entire call (JSON
/// parsing, config setup, and evaluation).
#[pyfunction]
#[pyo3(signature = (manifest, context, task, response, tool_calls_json = None, allowed_tools = None, guardrail_engine = None))]
#[allow(clippy::too_many_arguments)]
pub fn cbe_evaluate(
    py: Python<'_>,
    manifest: &PyRollingManifest,
    context: &str,
    task: &str,
    response: &str,
    tool_calls_json: Option<&str>,
    allowed_tools: Option<Vec<String>>,
    guardrail_engine: Option<&crate::guardrails::PyGuardrailEngine>,
) -> PyResult<PyCbeEvaluation> {
    let start = std::time::Instant::now();

    let tool_calls: Vec<ToolCallRecord> = match tool_calls_json {
        Some(json) => serde_json::from_str(json)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?,
        None => Vec::new(),
    };

    let config = EvalConfig {
        allowed_tools: allowed_tools.unwrap_or_default(),
        enable_behavioral: tool_calls_json.is_some(),
        enable_safety: guardrail_engine.is_some(),
        guardrail_engine: guardrail_engine.map(|e| e.inner_arc()),
        ..Default::default()
    };

    let trace = TraceContext::new("", 0, "", ContextSource::user());
    let rust_manifest = manifest.inner();
    let mut result = py.detach(|| {
        cc_observe::cbe::evaluate_cbe_full(
            rust_manifest,
            context,
            task,
            response,
            &tool_calls,
            trace,
            &config,
        )
    });

    // Full-call timing, overriding the Rust-side value so it also includes
    // this binding's parsing/setup work.
    result.latency_us = start.elapsed().as_micros() as u64;

    Ok(PyCbeEvaluation { inner: result })
}

/// Overview tile states (`cc_observe::overview_tiles`): JSON in, JSON out. ValueError on invalid input.
#[pyfunction]
pub fn overview_tile_states(input: String) -> PyResult<String> {
    cc_observe::overview_tiles::tile_states_json(&input).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The shared headline-figure definitions (`cc_observe::metric_defs`) as a JSON array.
#[pyfunction]
pub fn metric_definitions() -> String {
    cc_observe::metric_defs::all_json()
}

/// What the widget editor and validator offer (`cc_observe::widgets`): metrics with dimensions, filters and chart
/// types, widget kinds, size bounds, the panel registry, windows. JSON object.
#[pyfunction]
pub fn widget_schema() -> String {
    cc_observe::widgets::schema_json()
}

/// Validate one widget spec (JSON text) for an optional page: `{ok, errors: [{field, message}], spec}`.
#[pyfunction]
#[pyo3(signature = (spec_json, page=None))]
pub fn widget_validate(spec_json: String, page: Option<String>) -> String {
    cc_observe::widgets::widget_validate_json(&spec_json, page.as_deref())
}

/// Validate a whole dashboard spec (JSON text) of a page: `{ok, errors, spec}` with the normalised spec.
#[pyfunction]
pub fn dashboard_validate(spec_json: String, page: String) -> String {
    cc_observe::widgets::dashboard_validate_json(&spec_json, &page)
}

/// The curated dashboards (overview, control_tower, cost) as a JSON array. Constants, never database rows.
#[pyfunction]
pub fn curated_dashboards() -> String {
    cc_observe::widgets::curated_json()
}

/// Compression-quality A/B harness maths (`cc_observe::quality_ab`): operation name plus JSON in, JSON out.
/// ValueError on an unknown operation or invalid input.
#[pyfunction]
pub fn quality_ab(op: String, input: String) -> PyResult<String> {
    cc_observe::quality_ab::call_json(&op, &input).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Outcome-evaluation maths (`cc_observe::eval`): dataset hashes, rubric parsing, aggregates, paired
/// comparison and gate. Operation name plus JSON in, JSON out. ValueError on an unknown operation or invalid input.
#[pyfunction]
pub fn eval_op(op: String, payload: String) -> PyResult<String> {
    cc_observe::eval::call_json(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Judges, rules and metric collections (`cc_observe::eval::judges`): judge-version validation and hash, rule
/// resolution and sampling, the spend gate (kill switch, caps), collection expansion and verdicts. Operation name
/// plus JSON in, JSON out. ValueError on an unknown operation or invalid input. Nothing here makes a model call.
#[pyfunction]
pub fn judge_op(op: String, payload: String) -> PyResult<String> {
    cc_observe::eval::judges::call_json(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Enforcement coverage (governance plan G-D): `schema`, `classify` (aggregated node counts to daily bucket rows),
/// `compute` (the report: coverage, attested, trend, targets, honest `no_traffic` and `not_measured`) and `alert`
/// (hysteresis state machine, clock passed in). JSON in, JSON out; ValueError on bad input.
#[pyfunction]
pub fn coverage_op(op: String, payload: String) -> PyResult<String> {
    cc_observe::coverage::call_json(&op, &payload).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// An OTLP/HTTP JSON traces body mapped to execution-trace steps (`cc_observe::spans`): size cap, parse, privacy
/// scrub, ids. Answers `{"rows", "rejected"}` or `{"error": code}`; never raises.
#[pyfunction]
pub fn otlp_map(workspace: String, body: Vec<u8>, store_content: bool) -> String {
    std::panic::catch_unwind(|| cc_observe::spans::map_body_json(&workspace, &body, store_content))
        .unwrap_or_else(|_| "{\"error\":\"core_panic\"}".to_string())
}
