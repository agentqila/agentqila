//! Python binding for the embedded SDK (`cc-embed`): glue only. A JSON string (or bytes) crosses the boundary and
//! every decision is made in Rust (`cc_embed::api` for the stateless ops, `cc_embed::json_host` for the runtime and
//! its per-call sequence).
//!
//! Fail closed: a panic inside a decision answers `{"ok": false, "error": "engine_error"}`; a call that panicked is
//! poisoned and answers it for every later method. A runtime that cannot start raises `ValueError` whose message is the
//! error answer (JSON text).
use crate::response_safety::{moderator, PyReplyModerator, PyRequestVault};
use cc_embed::json_host::{JsonCall, JsonRuntime, Out, ENGINE_ERROR};
use cc_embed::stream_guard::StreamGuard;
use cc_safety::moderation::ReplyModerator;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use cc_embed::runtime::Turns;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::panic::{catch_unwind, AssertUnwindSafe};

/// One stateless request (`cc_embed::api::handle`): bundle, ingest and lease ops. A JSON response string.
#[pyfunction]
pub fn embed_handle(py: Python<'_>, request: String) -> String {
    py.detach(move || catch_unwind(AssertUnwindSafe(|| cc_embed::api::handle(&request))).unwrap_or_else(|_| ENGINE_ERROR.to_string()))
}

/// The contract versions this core answers (`cc_embed::api::SUPPORTED_CONTRACTS`), e.g. `[1]`.
#[pyfunction]
pub fn embed_contracts() -> Vec<u16> {
    cc_embed::api::SUPPORTED_CONTRACTS.to_vec()
}

fn raise(answer: String) -> PyErr {
    PyValueError::new_err(answer)
}

fn out(py: Python<'_>, o: Out) -> (String, Option<Py<PyAny>>) {
    (o.meta, o.body.map(|b| PyBytes::new(py, &b).into_any().unbind()))
}

/// A host runtime's turn book (`cc_embed::runtime::Turns`): pass it to every bundle runtime the host opens, so a run's
/// turn count survives bundle refreshes and person switches. Dropped with its last holder.
#[pyclass(name = "EmbedTurns")]
pub struct PyEmbedTurns {
    inner: Turns,
}

#[pymethods]
impl PyEmbedTurns {
    #[new]
    #[pyo3(signature = (cap=10000))]
    fn new(cap: usize) -> Self {
        Self { inner: Turns::new(cap.max(1)) }
    }
}

/// The embedded runtime of one bundle (`cc_embed::json_host::JsonRuntime`).
#[pyclass(name = "EmbedRuntime")]
pub struct PyEmbedRuntime {
    inner: JsonRuntime,
    ttl_s: Option<u64>,
}

#[pymethods]
impl PyEmbedRuntime {
    /// From a verified bundle's canonical payload text, a config JSON and the current lease JSON (or None).
    #[new]
    #[pyo3(signature = (payload, config, lease=None, turns=None))]
    fn new(payload: &str, config: &str, lease: Option<&str>, turns: Option<PyRef<'_, PyEmbedTurns>>) -> PyResult<Self> {
        JsonRuntime::from_payload(payload, config, lease, turns.as_ref().map(|t| &t.inner)).map(|inner| Self { inner, ttl_s: None }).map_err(raise)
    }

    /// Verify a bundle token (`{token, keys, iss, aud, now_server?}` JSON) and start from it; `ttl_s()` is its lifetime.
    #[staticmethod]
    #[pyo3(signature = (request, config, lease=None, turns=None))]
    fn open(request: &str, config: &str, lease: Option<&str>, turns: Option<PyRef<'_, PyEmbedTurns>>) -> PyResult<Self> {
        JsonRuntime::open(request, config, lease, turns.as_ref().map(|t| &t.inner)).map(|(inner, ttl)| Self { inner, ttl_s: Some(ttl) }).map_err(raise)
    }

    /// The verified token's lifetime in seconds (None when built from a payload).
    fn ttl_s(&self) -> Option<u64> {
        self.ttl_s
    }

    /// A summary of the bundle's facts (JSON).
    fn facts(&self) -> String {
        self.inner.facts()
    }

    /// Replace the lease (None: none). A JSON answer.
    #[pyo3(signature = (lease=None))]
    fn set_lease(&self, lease: Option<&str>) -> String {
        self.inner.set_lease(lease)
    }

    /// Take over `other`'s lease (a newer bundle replacing `other`; one book, its debits carried over). A JSON answer.
    fn adopt_lease(&self, other: PyRef<'_, Self>) -> String {
        self.inner.adopt_lease(&other.inner)
    }

    /// The lease's verdict at `now` without spending (JSON).
    fn lease_status(&self, now: f64) -> String {
        self.inner.lease_status(now)
    }

    /// The verdict for running one tool now, from this bundle (JSON: `outcome`, `reason`, `records`). No lease needed.
    /// `agent`: the registered agent the call is for (its use-list narrowing applies).
    #[pyo3(signature = (request_id, now, key, run_id=None, server=None, agent=None))]
    #[allow(clippy::too_many_arguments)]
    fn tool_execute(&self, py: Python<'_>, request_id: &str, now: f64, key: &str, run_id: Option<&str>, server: Option<&str>, agent: Option<&str>) -> String {
        py.detach(|| self.inner.tool_execute_as(request_id, now, run_id, key, server, agent))
    }

    /// A framework thread id's conversation id under this runtime's vault key (JSON: `conversation`).
    fn conversation_id(&self, framework: &str, thread: &str) -> String {
        self.inner.conversation_id(framework, thread)
    }

    /// A new call (raises ValueError with the error answer for a bad request id).
    #[pyo3(signature = (request_id, now, run_id=None))]
    fn call(&self, request_id: &str, now: f64, run_id: Option<&str>) -> PyResult<PyEmbedCall> {
        self.inner.call(request_id, now, run_id).map(|inner| PyEmbedCall { inner }).map_err(raise)
    }
}

/// One call's per-call sequence (`pre -> admit -> reply | event.. finish -> usage -> close`).
#[pyclass(name = "EmbedCall")]
pub struct PyEmbedCall {
    inner: JsonCall,
}

#[pymethods]
impl PyEmbedCall {
    /// The run's client: an explicit `client` wins over the wrapping adapter's id (validated in Rust; invalid is empty).
    #[pyo3(signature = (client=None, adapter=None))]
    fn set_client(&mut self, client: Option<&str>, adapter: Option<&str>) {
        self.inner.set_client(client, adapter)
    }

    /// The agent framework that produced the run (an adopter id; invalid is ignored): tagged `framework:<id>` on the run.
    #[pyo3(signature = (framework=None))]
    fn set_framework(&mut self, framework: Option<&str>) {
        self.inner.set_framework(framework)
    }

    /// What the host's body compressor did (its JSON answer): one trace step per compression stage and the totals.
    fn note_compression(&mut self, stats: &str) {
        self.inner.note_compression(stats)
    }

    /// Attribution, provider policy, tool filter, budget, moderation and the vault. `headers` is a JSON list of
    /// `[name, value]`. Returns (answer JSON, the changed body or None).
    fn pre(&mut self, py: Python<'_>, path: &str, headers: &str, body: &[u8]) -> (String, Option<Py<PyAny>>) {
        out(py, self.inner.pre(path, headers, body))
    }

    /// The guard, after the host's compression.
    fn admit(&mut self, py: Python<'_>, body: &[u8]) -> (String, Option<Py<PyAny>>) {
        out(py, self.inner.admit(body))
    }

    /// A whole provider reply.
    fn reply(&mut self, py: Python<'_>, status: u16, body: &[u8]) -> (String, Option<Py<PyAny>>) {
        out(py, self.inner.reply(status, body))
    }

    /// One provider SSE frame; the frames to send on (JSON).
    #[pyo3(signature = (event, data))]
    fn event(&mut self, event: Option<&str>, data: &str) -> String {
        self.inner.event(event, data)
    }

    /// The end of a stream; the frames still held (JSON).
    fn finish(&mut self) -> String {
        self.inner.finish()
    }

    /// CT13: the frames that end an OpenAI chat stream the host could not run through `event` (JSON); answered even
    /// after a panic poisoned the call.
    fn abort(&mut self) -> String {
        self.inner.abort()
    }

    /// The host's usage report (JSON); the provider's own figure takes precedence.
    fn usage(&mut self, usage: &str, now: f64) -> String {
        self.inner.usage(usage, now)
    }

    /// The decision summary, the content-free records and the steps (JSON).
    fn close(&mut self) -> String {
        self.inner.close()
    }
}

/// The OpenAI chat stream observer for the proxy (`cc_embed::stream_guard::StreamGuard`, C3 R3 CT11-CT13): the
/// secret guard, `moderation` (the stream's `ReplyModerator`, whose counts stay on it) and `vault`'s restorers. Glue
/// only. Any failure raises `RuntimeError("stream_guard_error")`; the host then calls `abort()`.
#[pyclass(name = "StreamGuard", module = "context_compiler._core")]
pub struct PyStreamGuard {
    inner: StreamGuard,
    moderation: Option<Py<PyReplyModerator>>,
}

fn guard_error() -> PyErr {
    PyRuntimeError::new_err("stream_guard_error")
}

impl PyStreamGuard {
    /// `f` with the moderator taken out of its Python object (the GIL released), then put back.
    fn with_moderator(&mut self, py: Python<'_>, f: impl FnOnce(&mut StreamGuard, Option<&mut ReplyModerator>) -> Vec<String> + Send) -> PyResult<Vec<String>> {
        let mut taken = self
            .moderation
            .as_ref()
            .map(|m| std::mem::replace(&mut m.borrow_mut(py).inner, ReplyModerator::new(vec![], vec![])));
        let inner = &mut self.inner;
        let out = py.detach(|| catch_unwind(AssertUnwindSafe(|| f(inner, taken.as_mut()))));
        if let (Some(m), Some(r)) = (self.moderation.as_ref(), taken) {
            m.borrow_mut(py).inner = r;
        }
        out.map_err(|_| guard_error())
    }
}

#[pymethods]
impl PyStreamGuard {
    /// `family`: `openai_chat` or `openai_responses` (C3 R4 RA22-RA27; ValueError otherwise); `on_secrets`: the request's secrets action (None: block).
    #[new]
    #[pyo3(signature = (family, on_secrets=None, moderation=None, vault=None, redact_pii=false))]
    fn new(family: &str, on_secrets: Option<&str>, moderation: Option<Py<PyReplyModerator>>,
           vault: Option<PyRefMut<'_, PyRequestVault>>, redact_pii: bool) -> PyResult<Self> {
        let restorers = match vault {
            Some(mut v) if v.minted() > 0 => Some((v.restorer(false)?.clone(), v.restorer(true)?.clone())),
            _ => None,
        };
        let inner = StreamGuard::new(family, on_secrets, redact_pii, moderator(), restorers).map_err(PyValueError::new_err)?;
        Ok(Self { inner, moderation })
    }

    /// One `data:` payload: the payloads to send instead (`[data]`: the frame unchanged).
    fn feed(&mut self, py: Python<'_>, data: &str) -> PyResult<Vec<String>> {
        let data = data.to_string();
        self.with_moderator(py, move |g, m| g.feed(&data, m))
    }

    /// The end of the stream: the payloads still held.
    fn finish(&mut self, py: Python<'_>) -> PyResult<Vec<String>> {
        self.with_moderator(py, |g, m| g.finish(m))
    }

    /// The payloads that end the stream (the marker for every open choice, finish "stop", `[DONE]`).
    fn abort(&mut self, py: Python<'_>) -> PyResult<Vec<String>> {
        self.with_moderator(py, |g, _| g.abort())
    }

    /// `{scans, blocked, warned, error, moderation_blocked, restored, unresolved, blocks}` (JSON).
    fn stats(&self) -> String {
        self.inner.stats().to_string()
    }
}

/// The egress tripwire's decision (`cc_embed::egress::decide`): `not_provider`, `governed`, `record` or `block`.
#[pyfunction]
pub fn embed_egress_decide(host: &str, governed: bool, strict: bool, extra: Vec<String>) -> String {
    catch_unwind(|| cc_embed::egress::decide(host, governed, strict, &extra).as_str().to_string())
        .unwrap_or_else(|_| "block".to_string())
}

/// The content-free label of a recorded bypass (`cc_embed::egress::bypass_label`).
#[pyfunction]
pub fn embed_egress_label(host: &str, path: &str, framework: &str) -> String {
    catch_unwind(|| cc_embed::egress::bypass_label(host, path, framework)).unwrap_or_else(|_| "bypass:unknown".to_string())
}

/// The body family the host compressor handles at `path` (`cc_embed::runtime::compress_family`), or None.
#[pyfunction]
pub fn embedded_compress_family(path: &str) -> Option<&'static str> {
    catch_unwind(|| cc_embed::runtime::compress_family(path).map(|f| f.as_str())).unwrap_or(None)
}

fn map_answer(out: cc_embed::bedrock_trace::MapOutput) -> String {
    let refusals: Vec<serde_json::Value> =
        out.refusals.iter().map(|(i, c)| serde_json::json!({"index": i, "code": c})).collect();
    let keys: Vec<serde_json::Value> = out.span_keys.iter().map(|(t, s)| serde_json::json!([t, s])).collect();
    serde_json::json!({"batch": out.batch, "span_keys": keys, "record_span": out.record_span,
                       "refusals": refusals, "dropped": out.dropped})
    .to_string()
}

fn error_answer(code: &str) -> String {
    serde_json::json!({"error": code}).to_string()
}

/// One Bedrock action-group tool check (`cc_embed::managed_tool`): `bundle_json` is a compiled bundle payload, `event_json`
/// the Lambda event, `agent` the registered agent (or None). Answers `{"allowed", "code", "tool", "text", "response"}`
/// (`response`: the Bedrock refusal for a denied call, else null) or `{"error": code}`. Fails closed.
#[pyfunction]
pub fn embed_bedrock_tool_check(bundle_json: &str, event_json: &str, agent: Option<&str>) -> String {
    catch_unwind(|| {
        let call = match cc_embed::managed_tool::parse_action_event(event_json) {
            Ok(c) => c,
            Err(code) => return error_answer(code),
        };
        let facts = match cc_embed::bundle::parse(bundle_json) {
            Ok(f) => f,
            Err(code) => return error_answer(code),
        };
        let v = cc_embed::managed_tool::decide(&facts, agent, &call);
        let response = if v.allowed {
            serde_json::Value::Null
        } else {
            match cc_embed::managed_tool::deny_response(event_json, &v) {
                Ok(r) => serde_json::from_str(&r).unwrap_or(serde_json::Value::Null),
                Err(code) => return error_answer(code),
            }
        };
        serde_json::json!({"allowed": v.allowed, "code": v.code, "tool": v.tool, "text": v.text, "response": response})
            .to_string()
    })
    .unwrap_or_else(|_| error_answer("core_panic"))
}

/// A Bedrock `trace` array mapped to the records format (`cc_embed::bedrock_trace::map_trace`). `trace_json` is the array
/// or an object `{"trace": [...], "ts": <ms>}` (Bedrock events carry no time: the caller passes the server's).
/// Answers `{"batch", "span_keys", "record_span", "refusals", "dropped"}` or `{"error": code}`.
#[pyfunction]
pub fn embed_bedrock_trace_map(workspace: &str, agent_id: &str, session_id: &str, trace_json: &str, store_content: bool) -> String {
    catch_unwind(|| {
        let input = cc_embed::bedrock_trace::MapInput {
            workspace,
            agent_id,
            session_id,
            content: cc_embed::observe_only::ContentPolicy { store_content },
        };
        match cc_embed::bedrock_trace::map_trace(trace_json, &input) {
            Ok(out) => map_answer(out),
            Err(code) => error_answer(code),
        }
    })
    .unwrap_or_else(|_| error_answer("core_panic"))
}

/// An OTLP/HTTP traces body (JSON or protobuf by `content_type`) mapped to the records format (`cc_embed::otlp`).
/// Answers `{"batch", "span_keys", "record_span", "refusals", "dropped"}` or `{"error": code}` (`unsupported_media`,
/// `too_large`, `too_many_spans`, `bad_trace_id`, `bad_span_id`, `bad_json`, `bad_protobuf`, ...).
#[pyfunction]
pub fn embed_otlp_map(workspace: &str, body: &[u8], content_type: &str, store_content: bool) -> String {
    catch_unwind(|| {
        let media = content_type.split(';').next().unwrap_or("").trim().to_ascii_lowercase();
        let spans = match media.as_str() {
            "application/json" => cc_embed::otlp::decode_json(body),
            "application/x-protobuf" | "application/protobuf" => cc_embed::otlp_pb::decode_protobuf(body),
            _ => return error_answer("unsupported_media"),
        };
        match spans {
            Ok(spans) => {
                let input = cc_embed::otlp::OtlpMapInput {
                    workspace,
                    content: cc_embed::observe_only::ContentPolicy { store_content },
                };
                map_answer(cc_embed::otlp::map_spans(spans, &input))
            }
            Err(code) => error_answer(code),
        }
    })
    .unwrap_or_else(|_| error_answer("core_panic"))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(embedded_compress_family, m)?)?;
    m.add_function(wrap_pyfunction!(embed_bedrock_tool_check, m)?)?;
    m.add_function(wrap_pyfunction!(embed_bedrock_trace_map, m)?)?;
    m.add_function(wrap_pyfunction!(embed_otlp_map, m)?)?;
    m.add_function(wrap_pyfunction!(embed_egress_decide, m)?)?;
    m.add_function(wrap_pyfunction!(embed_egress_label, m)?)?;
    m.add_class::<PyStreamGuard>()?;
    m.add_function(wrap_pyfunction!(embed_handle, m)?)?;
    m.add_function(wrap_pyfunction!(embed_contracts, m)?)?;
    m.add_class::<PyEmbedTurns>()?;
    m.add_class::<PyEmbedRuntime>()?;
    m.add_class::<PyEmbedCall>()?;
    Ok(())
}
