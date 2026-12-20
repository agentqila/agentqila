//! Python binding for the guard rule engine (cc-rules).
//!
//! Request bodies are read in place through [`JsonView`] over the Python objects (no JSON round trip and no copy
//! of the 3 MB body on the request path): fingerprints, history digests and the request metrics the engine reads.
//! Small inputs (a response's `usage`) are converted with `runs::to_value`. Results come back as plain dicts and
//! lists; rule sets cross as JSON text (off the request path).
//!
//! Divergences from Python semantics, all for inputs a real request does not contain: text with lone surrogates
//! is digested lossily (each becomes U+FFFD); objects that are not JSON types are digested as their `str()`.

// pyo3 0.22's #[pyfunction]/#[pymethods] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use crate::runs::{display, lossy, to_value};
use cc_rules::validate::RuleError;
use cc_rules::edit::{self, EditOp};
use cc_rules::host::JsonEngine;
use cc_rules::{
    fingerprint_from_parts, fingerprint_head, history_digests_of, history_pieces_of, limits_from_rules,
    piece_digests, predict_cause, rules_from_limits, Piece, PieceKind, Edit, Fingerprint, JsonView, Key, Kind, Outcome,
    RequestCtx, RuleEngine, UsageCtx,
};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::intern;
use pyo3::prelude::*;
use crate::ToPyAny;
use pyo3::types::{PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyList, PyInt, PyString, PyTuple};
use serde_json::Value;
use std::borrow::Cow;
use std::collections::{BTreeMap, HashMap};
use std::panic::AssertUnwindSafe;
use std::sync::atomic::{AtomicBool, Ordering};

/// Runs Rust code with panics caught: a panic becomes `RuntimeError("cc-rules engine panic: ...")` (an `Exception`,
/// so the hosts' fail-open handlers catch it) instead of pyo3's `PanicException` (a `BaseException`, which they
/// don't). The engine's lock recovers from poisoning, so it keeps working after a caught panic.
fn guarded<T>(f: impl FnOnce() -> T) -> PyResult<T> {
    std::panic::catch_unwind(AssertUnwindSafe(f)).map_err(|e| {
        let msg = e
            .downcast_ref::<&str>()
            .map(|s| (*s).to_string())
            .or_else(|| e.downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "unknown panic".to_string());
        PyRuntimeError::new_err(format!("cc-rules engine panic: {msg}"))
    })
}

/// A Python object read as JSON (see the module docs).
pub(crate) struct PyNode<'py>(pub(crate) Bound<'py, PyAny>);

impl<'py> JsonView for PyNode<'py> {
    fn kind(&self) -> Kind<'_> {
        let o = &self.0;
        if let Ok(s) = o.cast::<PyString>() {
            return match s.to_str() {
                Ok(t) => Kind::Str(Cow::Borrowed(t)),
                Err(_) => Kind::Str(Cow::Owned(lossy(s))),
            };
        }
        if let Ok(d) = o.cast::<PyDict>() {
            return Kind::Object(d.len());
        }
        if let Ok(l) = o.cast::<PyList>() {
            return Kind::Array(l.len());
        }
        if o.is_none() {
            return Kind::Null;
        }
        // bool before int: Python's bool is an int subclass.
        if o.is_instance_of::<PyBool>() {
            return Kind::Bool(o.is_truthy().unwrap_or(false));
        }
        if o.is_instance_of::<PyInt>() {
            return Kind::Number(Cow::Owned(match o.extract::<i64>() {
                Ok(i) => i.to_string(),
                Err(_) => display(o),
            }));
        }
        if o.is_instance_of::<PyFloat>() {
            return Kind::Number(Cow::Owned(o.repr().map(|r| lossy(&r)).unwrap_or_default()));
        }
        if let Ok(t) = o.cast::<PyTuple>() {
            return Kind::Array(t.len());
        }
        Kind::Str(Cow::Owned(display(o)))
    }

    fn as_f64(&self) -> Option<f64> {
        let o = &self.0;
        if o.is_instance_of::<PyBool>() || !(o.is_instance_of::<PyInt>() || o.is_instance_of::<PyFloat>()) {
            return None;
        }
        o.extract::<f64>().ok()
    }

    fn field(&self, key: Key) -> Option<Self> {
        let d = self.0.cast::<PyDict>().ok()?;
        let py = d.py();
        let k = match key {
            Key::Model => intern!(py, "model"),
            Key::System => intern!(py, "system"),
            Key::Tools => intern!(py, "tools"),
            Key::Messages => intern!(py, "messages"),
            Key::Content => intern!(py, "content"),
            Key::Type => intern!(py, "type"),
            Key::Text => intern!(py, "text"),
            Key::MaxTokens => intern!(py, "max_tokens"),
            Key::Role => intern!(py, "role"),
            Key::Thinking => intern!(py, "thinking"),
            Key::OutputConfig => intern!(py, "output_config"),
            Key::Effort => intern!(py, "effort"),
            Key::BudgetTokens => intern!(py, "budget_tokens"),
            Key::Id => intern!(py, "id"),
            Key::Name => intern!(py, "name"),
            Key::Input => intern!(py, "input"),
            Key::Command => intern!(py, "command"),
            Key::ToolUseId => intern!(py, "tool_use_id"),
            Key::IsError => intern!(py, "is_error"),
            Key::MaxCompletionTokens => intern!(py, "max_completion_tokens"),
            Key::MaxOutputTokens => intern!(py, "max_output_tokens"),
        };
        d.get_item(k).ok().flatten().map(PyNode)
    }

    fn item(&self, index: usize) -> Option<Self> {
        if let Ok(l) = self.0.cast::<PyList>() {
            return l.get_item(index).ok().map(PyNode);
        }
        if let Ok(t) = self.0.cast::<PyTuple>() {
            return t.get_item(index).ok().map(PyNode);
        }
        None
    }

    fn each_item(&self, f: &mut dyn FnMut(&Self)) {
        if let Ok(l) = self.0.cast::<PyList>() {
            for x in l.iter() {
                f(&PyNode(x));
            }
        } else if let Ok(t) = self.0.cast::<PyTuple>() {
            for x in t.iter() {
                f(&PyNode(x));
            }
        }
    }

    fn each_entry(&self, f: &mut dyn FnMut(&str, &Self)) {
        if let Ok(d) = self.0.cast::<PyDict>() {
            for (k, v) in d.iter() {
                match k.cast::<PyString>().ok().and_then(|s| s.to_str().ok()) {
                    Some(key) => f(key, &PyNode(v)),
                    None => f(&display(&k), &PyNode(v)),
                }
            }
        }
    }

    fn display(&self) -> String {
        display(&self.0)
    }
}

/// A JSON value as Python objects.
pub(crate) fn to_py(py: Python<'_>, v: &Value) -> Py<PyAny> {
    match v {
        Value::Null => py.None(),
        Value::Bool(b) => b.to_pyany(py),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.to_pyany(py)
            } else if let Some(u) = n.as_u64() {
                u.to_pyany(py)
            } else {
                n.as_f64().unwrap_or(f64::NAN).to_pyany(py)
            }
        }
        Value::String(s) => s.to_pyany(py),
        Value::Array(a) => PyList::new(py, a.iter().map(|x| to_py(py, x))).map(|l| l.to_pyany(py)).unwrap_or_else(|_| py.None()),
        Value::Object(o) => {
            let d = PyDict::new(py);
            for (k, x) in o {
                let _ = d.set_item(k, to_py(py, x));
            }
            d.to_pyany(py)
        }
    }
}

fn outcome_to_py(py: Python<'_>, out: &Outcome) -> PyResult<Py<PyAny>> {
    let v = serde_json::to_value(out).map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(to_py(py, &v))
}

fn errors_to_py(py: Python<'_>, errs: &[RuleError]) -> Py<PyAny> {
    let v = serde_json::to_value(errs).unwrap_or(Value::Array(Vec::new()));
    to_py(py, &v)
}

/// Bytes of a hand-made fingerprint part: bytes as is, str as UTF-8, anything else as its `str()`.
fn part_bytes(o: &Bound<'_, PyAny>) -> Vec<u8> {
    if let Ok(b) = o.cast::<PyBytes>() {
        return b.as_bytes().to_vec();
    }
    if let Ok(b) = o.cast::<PyByteArray>() {
        return b.to_vec();
    }
    if let Ok(s) = o.cast::<PyString>() {
        return lossy(s).into_bytes();
    }
    display(o).into_bytes()
}

/// A request's cache-relevant shape as sent upstream (opaque digests, only meaningful inside this process).
#[pyclass(name = "RuleFingerprint", module = "context_compiler._core", frozen, eq, hash)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub struct PyFingerprint {
    inner: Fingerprint,
}

#[pymethods]
impl PyFingerprint {
    /// A fingerprint from raw parts (tests, replays): each of system, tools and the history items is digested as
    /// bytes (str as UTF-8, other objects as their `str()`).
    #[new]
    #[pyo3(signature = (model, system=None, tools=None, history=None))]
    fn new(
        model: &Bound<'_, PyAny>,
        system: Option<&Bound<'_, PyAny>>,
        tools: Option<&Bound<'_, PyAny>>,
        history: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Self> {
        let sys = system.map(part_bytes).unwrap_or_default();
        let tls = tools.map(part_bytes).unwrap_or_default();
        let mut hist: Vec<Vec<u8>> = Vec::new();
        if let Some(h) = history.filter(|h| !h.is_none()) {
            for x in h.try_iter()? {
                hist.push(part_bytes(&x?));
            }
        }
        let refs: Vec<&[u8]> = hist.iter().map(Vec::as_slice).collect();
        Ok(PyFingerprint { inner: fingerprint_from_parts(&display(model), &sys, &tls, &refs) })
    }

    /// Model name.
    #[getter]
    fn model(&self) -> &str {
        &self.inner.model
    }

    /// Digest of the system prompt.
    #[getter]
    fn system(&self) -> u64 {
        self.inner.system
    }

    /// Digest of the tools.
    #[getter]
    fn tools(&self) -> u64 {
        self.inner.tools
    }

    /// Ordered history digests.
    #[getter]
    fn history<'py>(&self, py: Python<'py>) -> Bound<'py, PyTuple> {
        PyTuple::new(py, &self.inner.history).expect("tuple of digests")
    }

    fn __repr__(&self) -> String {
        format!("RuleFingerprint(model={:?}, history={} pieces)", self.inner.model, self.inner.history.len())
    }
}

fn fp_of(o: Option<&Bound<'_, PyAny>>) -> PyResult<Option<Fingerprint>> {
    match o {
        None => Ok(None),
        Some(x) if x.is_none() => Ok(None),
        Some(x) => Ok(Some(x.cast::<PyFingerprint>()?.get().inner.clone())),
    }
}

/// `guard.fingerprint(data, pieces=None)`: model, system and tools of the body; history digests of the body's
/// messages, or of explicit (position, text) pieces when given (tests, replays — the two never compare equal).
#[pyfunction]
#[pyo3(signature = (data, pieces=None))]
pub fn rules_fingerprint(data: &Bound<'_, PyAny>, pieces: Option<&Bound<'_, PyAny>>) -> PyResult<PyFingerprint> {
    let node = PyNode(data.clone());
    let mut fp = guarded(|| fingerprint_head(&node))?;
    match pieces.filter(|p| !p.is_none()) {
        None => (fp.history, fp.pieces) = guarded(|| history_pieces_of(&node))?,
        Some(p) => {
            let mut items: Vec<(String, String)> = Vec::new();
            for it in p.try_iter()? {
                let it = it?;
                let pos = it.get_item(0)?;
                let text = it.get_item(1)?;
                items.push((display(&pos), display(&text)));
            }
            fp.history = guarded(|| piece_digests(&items))?;
            // sizes as fingerprint_of_pieces records them, so both price a changed history alike
            fp.pieces = items.iter().map(|(_, t)| Piece { bytes: u32::try_from(t.len()).unwrap_or(u32::MAX), kind: PieceKind::Other }).collect();
        }
    }
    Ok(PyFingerprint { inner: fp })
}

/// `guard.history_digests(data)`: per-piece digests of the body's history, in order.
#[pyfunction]
pub fn rules_history_digests<'py>(py: Python<'py>, data: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyTuple>> {
    let node = PyNode(data.clone());
    PyTuple::new(py, guarded(|| history_digests_of(&node))?)
}

/// `guard.predict_cause`: why `fp` misses what `prev` cached (`None`: predicted hit or no previous request).
#[pyfunction]
#[pyo3(signature = (prev, prev_at, uses_1h, fp, now))]
pub fn rules_predict_cause(
    prev: Option<&Bound<'_, PyAny>>,
    prev_at: f64,
    uses_1h: bool,
    fp: &Bound<'_, PyAny>,
    now: f64,
) -> PyResult<Option<String>> {
    let prev = fp_of(prev)?;
    let fp = fp_of(Some(fp))?.ok_or_else(|| PyValueError::new_err("fp is required"))?;
    guarded(|| predict_cause(prev.as_ref(), prev_at, uses_1h, &fp, now))
}

/// Validates a rule set (JSON array or `{"rules": [...]}`), built-in shape checks included:
/// `{"ok": bool, "errors": [{rule_id, field, message}], "count": n}`.
#[pyfunction]
pub fn rules_validate(py: Python<'_>, json: &str) -> PyResult<Py<PyAny>> {
    let v = guarded(|| cc_rules::api::validate(json))?;
    let d = PyDict::new(py);
    d.set_item("ok", v.ok)?;
    d.set_item("errors", errors_to_py(py, &v.errors))?;
    d.set_item("count", v.count)?;
    Ok(d.to_pyany(py))
}

/// Canonical exact rule plus its keyed revision reference, for encrypted host persistence only.
#[pyfunction]
pub fn rules_revision(secret: &[u8], rule_json: &str) -> PyResult<String> {
    let key: &[u8; 32] = secret.try_into().map_err(|_| PyValueError::new_err("rule_history_key_required"))?;
    if rule_json.len() > 1024 * 1024 { return Err(PyValueError::new_err("rule_history_too_large")); }
    let rule: cc_rules::rule::Rule = serde_json::from_str(rule_json)
        .map_err(|_| PyValueError::new_err("invalid_rule_revision"))?;
    Ok(serde_json::json!({"digest": cc_rules::history::digest(key, &rule),
        "canonical": cc_rules::history::canonical(&rule)}).to_string())
}

/// Prices aggregated cc_llm_usage groups (JSON list of cc_rules::spend::Group) with a price table (JSON):
/// `{key: Spend}` as JSON. The one place dashboard spend, misses and request counts are computed.
#[pyfunction]
pub fn spend_usage_cost(prices_json: &str, groups_json: &str) -> PyResult<String> {
    guarded(|| cc_rules::spend::usage_cost_json(prices_json, groups_json))?.map_err(PyValueError::new_err)
}

/// The cache-miss rule over calls in time order (JSON list of cc_rules::spend::Call): a JSON list of booleans.
#[pyfunction]
pub fn spend_misses(calls_json: &str) -> PyResult<String> {
    guarded(|| cc_rules::spend::misses_json(calls_json))?.map_err(PyValueError::new_err)
}

/// The SQL pieces of the spend rules: `{normalized, window, miss, approx, billed, split_recorded_from}`.
#[pyfunction]
pub fn spend_sql(py: Python<'_>) -> PyResult<Py<PyAny>> {
    use cc_rules::spend as sp;
    let d = PyDict::new(py);
    d.set_item("normalized", sp::NORMALIZED_COLUMNS_SQL)?;
    d.set_item("window", sp::MISS_WINDOW_SQL)?;
    d.set_item("miss", sp::MISS_SQL)?;
    d.set_item("approx", sp::APPROX_SQL)?;
    d.set_item("billed", sp::BILLED_SQL)?;
    d.set_item("split_recorded_from", sp::SPLIT_RECORDED_FROM)?;
    Ok(d.to_pyany(py))
}

/// The metric/action catalogue as JSON.
#[pyfunction]
pub fn rules_catalogue() -> PyResult<String> {
    guarded(cc_rules::api::catalogue_json)
}

/// One rule (JSON object) in plain words. ValueError with the error list if it does not validate.
#[pyfunction]
pub fn rules_describe(py: Python<'_>, rule_json: &str) -> PyResult<String> {
    match guarded(|| cc_rules::api::describe_rule(rule_json))? {
        Ok(t) => Ok(t),
        Err(errs) => Err(PyValueError::new_err(errors_to_py(py, &errs))),
    }
}

/// Per-rule firing activity buckets (24h hourly, 7d and 30d daily, capped at 24 rules): `rows_json` is `[[rule, hour_epoch, kind, n], ...]`
/// as the database counted them per UTC hour, `ids_json` the rules asked for. ValueError on a bad range or malformed input.
#[pyfunction]
pub fn rules_activity(rows_json: &str, ids_json: &str, range: &str, now: i64) -> PyResult<String> {
    guarded(|| cc_rules::activity::activity_json(rows_json, ids_json, range, now))?.map_err(PyValueError::new_err)
}

/// What a rule's `repeat` means at `value` of its watched metric (JSON: repeat, applies, metric, limit, level,
/// next_at). ValueError if the rule does not validate.
#[pyfunction]
pub fn rules_repeat_view(rule_json: &str, value: f64) -> PyResult<String> {
    guarded(|| cc_rules::api::repeat_view_json(rule_json, value))?.map_err(PyValueError::new_err)
}

/// The rule builder's templates as JSON: `[{id, title, blurb, rule}]`.
#[pyfunction]
pub fn rules_templates() -> PyResult<String> {
    guarded(cc_rules::api::templates_json)
}

/// Guard settings `{scope: [warn, block, enabled]}` (merged over the defaults) as the built-in rules (JSON).
#[pyfunction]
pub fn rules_from_settings(settings_json: &str) -> PyResult<String> {
    guarded(|| rules_from_limits(settings_json))?.map_err(PyValueError::new_err)
}

/// The content moderation rules at their defaults (JSON), `builtin.moderation.<category>`.
#[pyfunction]
pub fn moderation_default_rules() -> PyResult<String> {
    guarded(|| serde_json::to_string(&cc_rules::moderation::default_rules()).unwrap_or_else(|_| "[]".into()))
}

/// The inverse: `{scope: [warn, block, enabled]}` (JSON) from a rule list.
#[pyfunction]
pub fn rules_to_settings(rules_json: &str) -> PyResult<String> {
    guarded(|| limits_from_rules(rules_json))?.map_err(PyValueError::new_err)
}

/// Request edits (dicts as `Decision.edits` carries them) as [`Edit`]s.
fn edits_of(edits: &Bound<'_, PyAny>) -> PyResult<Vec<Edit>> {
    let mut out = Vec::new();
    for e in edits.try_iter()? {
        let v = to_value(&e?, 0);
        out.push(serde_json::from_value::<Edit>(v).map_err(|e| PyValueError::new_err(format!("bad edit: {e}")))?);
    }
    Ok(out)
}

/// `{"type": "text", "text": text}` as a dict (that key order, as clients send blocks).
fn text_block<'py>(py: Python<'py>, text: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item(intern!(py, "type"), intern!(py, "text"))?;
    d.set_item(intern!(py, "text"), text)?;
    Ok(d)
}

/// Applies one checked op to a Python body in place (the dict counterpart of `cc_rules::edit::apply_op`).
fn apply_op_py(py: Python<'_>, body: &Bound<'_, PyAny>, op: &EditOp) -> PyResult<()> {
    match op {
        EditOp::Set { path, value } => {
            let (last, parents) = path.split_last().ok_or_else(|| PyValueError::new_err("empty path"))?;
            let mut node = body.clone();
            for k in parents {
                node = node.get_item(k.as_str())?;
            }
            node.set_item(last.as_str(), to_py(py, value))
        }
        EditOp::AppendText { message, text } => {
            let msg = body.get_item(intern!(py, "messages"))?.get_item(*message)?;
            let content = msg.get_item(intern!(py, "content"))?;
            let note = text_block(py, &text.to_pyany(py).into_bound(py))?;
            if let Ok(st) = content.cast::<PyString>() {
                let blocks = PyList::empty(py);
                if st.len()? > 0 {
                    blocks.append(text_block(py, st.as_any())?)?;
                }
                blocks.append(note)?;
                msg.set_item(intern!(py, "content"), blocks)
            } else if let Ok(l) = content.cast::<PyList>() {
                l.append(note)
            } else {
                Err(PyValueError::new_err("unsupported message content"))
            }
        }
    }
}

/// Applies a request's `done` / `done (turn)` edits (`Decision.edits`) to the body dict in place, with the semantics of
/// `cc_rules::edit` (planned and checked in Rust over the dict; this only assigns): returns `[(rule_id, outcome)]`
/// per edit. All or nothing: when an edit cannot apply, the body is not touched and the `done` edits are `failed:
/// <why>`. A Python error while assigning (the body changed under us) raises; the caller then forwards the original
/// bytes.
#[pyfunction]
pub fn rules_apply_edits(py: Python<'_>, body: &Bound<'_, PyAny>, edits: &Bound<'_, PyAny>) -> PyResult<Vec<(String, String)>> {
    // all of it under guarded(): a Rust panic is a RuntimeError the host's fail-open handler catches
    guarded(|| {
        let edits = edits_of(edits)?;
        let (ops, outcomes) = edit::prepare(&PyNode(body.clone()), &edits);
        for op in &ops {
            apply_op_py(py, body, op)?;
        }
        Ok(outcomes)
    })?
}

/// The same edits applied through a JSON value (`cc_rules::apply_edits`, the path of hosts holding a value):
/// `(edited body JSON, [(rule_id, outcome)])`. For parity tests and replays; the proxy uses `rules_apply_edits`.
#[pyfunction]
pub fn rules_apply_edits_json(body_json: &str, edits: &Bound<'_, PyAny>) -> PyResult<(String, Vec<(String, String)>)> {
    guarded(|| {
        let edits = edits_of(edits)?;
        let mut body: Value = serde_json::from_str(body_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
        let outcomes = cc_rules::apply_edits(&mut body, &edits);
        Ok((body.to_string(), outcomes))
    })?
}

/// One notification's text and webhook body (`cc_rules::notify`): `{"text", "payload"}` as JSON.
#[pyfunction]
pub fn rules_notify_message(input_json: &str) -> PyResult<String> {
    guarded(|| cc_rules::notify::notify_message_json(input_json))?.map_err(PyValueError::new_err)
}

/// True when a streamed chat-completions request body does not ask for usage (`cc_rules::stream_usage::needs_usage`):
/// the host sets `stream_options.include_usage` and keeps the usage chunk from the client. False on bad JSON.
#[pyfunction]
pub fn rules_stream_usage_needed(body_json: &str) -> PyResult<bool> {
    guarded(|| cc_rules::stream_usage::needs_usage_json(body_json))
}

/// The request bytes with `stream_options.include_usage` set (`cc_rules::stream_usage::add_usage_bytes`): every other
/// byte as the client sent it. None when the body needs no change or is not JSON.
#[pyfunction]
pub fn rules_stream_usage_add<'py>(py: Python<'py>, body: &[u8]) -> PyResult<Option<Bound<'py, PyBytes>>> {
    Ok(guarded(|| cc_rules::stream_usage::add_usage_bytes(body))?.map(|b| PyBytes::new(py, &b)))
}

/// True for a chat-completions stream's usage-only chunk (`cc_rules::stream_usage::is_usage_chunk`).
#[pyfunction]
pub fn rules_stream_usage_chunk(chunk_json: &str) -> PyResult<bool> {
    guarded(|| cc_rules::stream_usage::is_usage_chunk_json(chunk_json))
}

/// A gateway reply's content-free facts (`cc_rules::reconcile::reply_facts_json`): JSON text.
#[pyfunction]
pub fn rules_reconcile_facts(kind: &str, headers_json: &str) -> PyResult<String> {
    guarded(|| cc_rules::api::reply_facts_json(kind, headers_json))?.map_err(PyValueError::new_err)
}

/// One page of a gateway's spend logs, allow-listed fields only (`cc_rules::reconcile::parse_logs_json`).
#[pyfunction]
pub fn rules_reconcile_parse(kind: &str, page: &str) -> PyResult<String> {
    guarded(|| cc_rules::api::parse_logs_json(kind, page))?.map_err(PyValueError::new_err)
}

/// One page of spend logs with each row marked against CC's own gateway keys (`keys_json`: their values, hashed in
/// Rust, never returned) (`cc_rules::reconcile::parse_logs_keyed_json`).
#[pyfunction]
pub fn rules_reconcile_parse_keyed(kind: &str, page: &str, keys_json: &str) -> PyResult<String> {
    guarded(|| cc_rules::api::parse_logs_keyed_json(kind, page, keys_json))?.map_err(PyValueError::new_err)
}

/// CC rows against gateway rows (`cc_rules::reconcile::reconcile_json`): the report as JSON text.
#[pyfunction]
pub fn rules_reconcile_run(cc_rows: &str, gw_rows: &str, prices: &str, params: &str) -> PyResult<String> {
    guarded(|| cc_rules::api::reconcile_json(cc_rows, gw_rows, prices, params))?.map_err(PyValueError::new_err)
}

/// The notification rate gate (`cc_rules::notify::NotifyGate`): one send per (rule, channel, scope instance) per
/// 60 s, a failed send's slot re-opening after 10 s. Used by `rule_actions.RuleActionRunner`.
#[pyclass(name = "NotifyGate", module = "context_compiler._core", frozen)]
pub struct PyNotifyGate {
    inner: cc_rules::notify::NotifyGate,
}

#[pymethods]
impl PyNotifyGate {
    #[new]
    fn new() -> Self {
        PyNotifyGate { inner: cc_rules::notify::NotifyGate::new() }
    }

    /// True: send now (the slot is taken at `now`); false: the outcome is "skipped: rate".
    fn take(&self, rule_id: &str, channel: &str, scope_key: &str, now: f64) -> PyResult<bool> {
        guarded(|| self.inner.take(rule_id, channel, scope_key, now))
    }

    /// The send allowed at `at` failed: its slot re-opens after the failure cooldown.
    fn failed(&self, rule_id: &str, channel: &str, scope_key: &str, at: f64) -> PyResult<()> {
        guarded(|| self.inner.failed(rule_id, channel, scope_key, at))
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }
}

/// The cache-miss guard (`cc_rules::cache_guard::CacheGuard`): predicts a prompt-cache miss before a request is
/// forwarded, names the cause, prices it and decides warn / block / revert. Results cross as JSON text (small,
/// numbers and codes only); bodies cross as bytes and are never kept.
#[pyclass(name = "CacheGuard", module = "context_compiler._core", frozen)]
pub struct PyCacheGuard {
    inner: std::sync::Mutex<cc_rules::cache_guard::CacheGuard>,
}

impl PyCacheGuard {
    fn with<T>(&self, f: impl FnOnce(&mut cc_rules::cache_guard::CacheGuard) -> T) -> PyResult<T> {
        guarded(|| {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            f(&mut g)
        })
    }
}

#[pymethods]
impl PyCacheGuard {
    /// `policy`: `warn`, `off` or `block_above_usd=N` (ValueError otherwise); `prices_json` defaults to the bundled table.
    #[new]
    #[pyo3(signature = (policy="warn", alert_usd=cc_rules::cache_guard::DEFAULT_ALERT_USD, prices_json=None))]
    fn new(policy: &str, alert_usd: f64, prices_json: Option<&str>) -> PyResult<Self> {
        let policy = cc_rules::cache_guard::Policy::parse(policy).map_err(PyValueError::new_err)?;
        let prices = cc_rules::Prices::from_json(prices_json.unwrap_or(cc_rules::cost::BUNDLED_PRICES)).map_err(PyValueError::new_err)?;
        Ok(PyCacheGuard { inner: std::sync::Mutex::new(cc_rules::cache_guard::CacheGuard::new(policy, alert_usd, prices)) })
    }

    /// The outcome (JSON text) for the request about to be forwarded: `sent` is its body, `orig` the body before
    /// compression (when it was rewritten), `can_revert` whether the host may send `orig` instead.
    #[pyo3(signature = (conv, now, sent, orig=None, confirmed=false, can_revert=false))]
    fn check(&self, conv: &str, now: f64, sent: &[u8], orig: Option<&[u8]>, confirmed: bool, can_revert: bool) -> PyResult<String> {
        self.with(|g| {
            let o = g.check(&cc_rules::cache_guard::CheckInput { conv, now, sent, orig, confirmed, can_revert });
            serde_json::to_string(&o).unwrap_or_else(|_| "{}".into())
        })
    }

    /// The cache state of the request body `body` about to be sent (read only), for the stale-result truncation step:
    /// a JSON text with state (cold / warm / unknown), cause, from_piece, prefix_tokens and the model's read and write
    /// prices. The one place that judges the cache; the step does not keep a tracker of its own.
    fn stale_signal(&self, conv: &str, body: &[u8], now: f64) -> PyResult<String> {
        self.with(|g| {
            let sig = match serde_json::from_slice::<serde_json::Value>(body) {
                Ok(v) => g.stale_signal(conv, &v, now),
                Err(_) => cc_rules::stale::Signal::unknown("no_body"),
            };
            cc_rules::stale::signal_json(&sig).to_string()
        })
    }

    /// The checked request is being forwarded: it becomes the conversation's fingerprint.
    fn commit(&self, conv: &str) -> PyResult<()> {
        self.with(|g| g.commit(conv))
    }

    /// The checked request is not sent after all.
    fn abandon(&self, conv: &str) -> PyResult<()> {
        self.with(|g| g.abandon(conv))
    }

    /// A response's usage; returns the unpredicted miss it showed (JSON text), if any.
    fn observe_usage(&self, conv: &str, model: &str, read: i64, write: i64, write_1h: i64) -> PyResult<Option<String>> {
        self.with(|g| g.observe_usage(conv, model, read, write, write_1h).and_then(|o| serde_json::to_string(&o).ok()))
    }

    /// Prediction counters against the usage (JSON text).
    fn stats(&self) -> PyResult<String> {
        self.with(|g| serde_json::to_string(&g.stats()).unwrap_or_else(|_| "{}".into()))
    }

    /// The policy in force, as text.
    fn policy(&self) -> PyResult<String> {
        self.with(|g| g.policy().text())
    }

    /// The same refusal text a block carries (cause code and numbers only).
    #[staticmethod]
    fn refusal_message(cause: &str, usd: f64, limit: f64) -> String {
        cc_rules::cache_guard::refusal_message(cause, usd, limit)
    }

    fn __len__(&self) -> usize {
        self.with(|g| g.len()).unwrap_or(0)
    }
}

/// Token for `RuleEngine._arm_test_panic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-rules: panic on the next engine call (tests only)";

/// The rule engine: the runaway guard's built-in rules and user rules on one state. Every method holds the GIL
/// (the work is microseconds), never calls back into Python while the engine's lock is held, and turns a Rust panic
/// into a RuntimeError (see [`guarded`]).
#[pyclass(name = "RuleEngine", module = "context_compiler._core", frozen)]
pub struct PyRuleEngine {
    inner: RuleEngine,
    test_panic: AtomicBool,
}

fn s(o: Option<&Bound<'_, PyAny>>) -> String {
    match o {
        None => String::new(),
        Some(x) if x.is_none() => String::new(),
        Some(x) => display(x),
    }
}

impl PyRuleEngine {
    /// One engine call, panics caught; an armed test hook panics first, inside the engine's lock.
    fn call<T>(&self, f: impl FnOnce(&RuleEngine) -> T) -> PyResult<T> {
        guarded(|| {
            if self.test_panic.swap(false, Ordering::SeqCst) {
                self.inner.debug_panic_in_lock();
            }
            f(&self.inner)
        })
    }
}

#[pymethods]
impl PyRuleEngine {
    #[new]
    #[pyo3(signature = (max_tracked=10_000))]
    fn new(max_tracked: usize) -> Self {
        PyRuleEngine { inner: RuleEngine::new(max_tracked), test_panic: AtomicBool::new(false) }
    }

    /// Tests only: the next engine call panics inside the engine's lock. Needs the exact token, so nothing arms it
    /// by accident.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// Validates and installs a rule set; returns the summary. ValueError(list of {rule_id, field, message}) and
    /// no change on any error.
    fn load_rules(&self, py: Python<'_>, json: &str) -> PyResult<Py<PyAny>> {
        match self.call(|e| e.load_rules(json))? {
            Ok(summary) => Ok(to_py(py, &serde_json::to_value(summary).unwrap_or(Value::Null))),
            Err(errs) => Err(PyValueError::new_err(errors_to_py(py, &errs))),
        }
    }

    /// The active rule set as JSON (built-ins first).
    fn rules(&self) -> PyResult<String> {
        self.call(|e| serde_json::to_string(&e.rules()).unwrap_or_else(|_| "[]".into()))
    }

    /// Installation key for exact rule revision references; never serialized.
    fn set_revision_key(&self, secret: &[u8]) -> PyResult<()> {
        let key: [u8; 32] = secret.try_into().map_err(|_| PyValueError::new_err("rule_history_key_required"))?;
        self.call(|e| e.set_revision_key(key))
    }

    /// The content moderation decision (JSON) for a `ModerationTally` report; `direction`: "request" or "reply".
    fn moderation_decide(&self, report_json: &str, direction: &str, scope_key: &str) -> PyResult<String> {
        self.call(|e| e.moderation_decide(report_json, direction, scope_key))?.map_err(PyValueError::new_err)
    }

    /// `{"redact": [...], "block": [...]}`: the enforced moderation categories a streamed reply acts on.
    fn moderation_policy(&self) -> PyResult<String> {
        self.call(|e| e.moderation_policy())
    }

    /// Installs the price table (JSON; see cc_rules::cost::Prices::from_json).
    fn set_prices(&self, json: &str) -> PyResult<()> {
        self.call(|e| e.set_prices(json))?.map_err(PyValueError::new_err)
    }

    /// (5-minute, 1-hour) cache write prices of a model.
    fn cache_write_prices(&self, model: &str) -> PyResult<(f64, f64)> {
        self.call(|e| e.cache_write_prices(model))
    }

    /// Replaces the stopped run ids.
    fn set_stops(&self, ids: Vec<String>) -> PyResult<()> {
        self.call(|e| e.set_stops(ids))
    }

    /// A root run's spend cap (C3 R4 AG20: an A2A task run's `spend_usd`); requests of that root are blocked
    /// (`task_spend_usd`) once its spend reaches it. Ignored when not a positive finite number.
    fn set_root_cap(&self, root_id: &str, usd: f64) -> PyResult<()> {
        self.call(|e| e.set_root_cap(root_id, usd))
    }

    /// The local UTC offset (seconds east) used for day keys.
    fn set_day_offset(&self, seconds: i64) -> PyResult<()> {
        self.call(|e| e.set_day_offset(seconds))
    }

    /// Pre-boot base of a known root (applied once per root).
    fn set_base(&self, root_id: &str, family_cost: f64, turns: i64, runs: HashMap<String, f64>) -> PyResult<()> {
        self.call(|e| e.set_base(root_id, family_cost, turns, runs))
    }

    /// C3 R3 SO14: the spend and turns every replica recorded for a root active here (see
    /// `RuleEngine::refresh_base`: each base becomes recorded − own live spend, and only grows).
    fn refresh_base(&self, root_id: &str, family_cost: f64, turns: i64, runs: HashMap<String, f64>) -> PyResult<()> {
        self.call(|e| e.refresh_base(root_id, family_cost, turns, runs))
    }

    /// Root runs with a request here in the last `within_s` seconds, most recent first.
    #[pyo3(signature = (now, within_s=60.0, limit=200))]
    fn active_roots(&self, now: f64, within_s: f64, limit: usize) -> PyResult<Vec<String>> {
        self.call(|e| e.active_roots(now, within_s, limit))
    }

    /// Spend of the current day before this process started (applied once, current day only).
    fn set_day_base(&self, day_key: &str, cost: f64) -> PyResult<()> {
        self.call(|e| e.set_day_base(day_key, cost))
    }

    #[pyo3(signature = (limit=50))]
    fn roots_needing_base(&self, limit: usize) -> PyResult<Vec<String>> {
        self.call(|e| e.roots_needing_base(limit))
    }

    fn day_needs_base(&self) -> PyResult<Option<(String, f64)>> {
        self.call(|e| e.day_needs_base())
    }

    fn forget_conversations(&self) -> PyResult<()> {
        self.call(|e| e.forget_conversations())
    }

    /// Entries per table (diagnostics).
    fn table_sizes(&self) -> PyResult<BTreeMap<String, usize>> {
        self.call(|e| e.table_sizes().into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }

    /// The check before a request is forwarded; the Outcome as a dict (with `guard`). `body` is read in place.
    #[pyo3(signature = (*, run_id, now, root_run_id=None, turn_seq=0, conv=None, model=None, client=None,
                        subagent_type=None, body_bytes=0, request_id=None, tool_use_id=None, starts_turn=false,
                        fingerprint=None, body=None, quota=None, workspace=None, context=None))]
    #[allow(clippy::too_many_arguments)]
    fn before_request(
        &self,
        py: Python<'_>,
        run_id: &Bound<'_, PyAny>,
        now: f64,
        root_run_id: Option<&Bound<'_, PyAny>>,
        turn_seq: i64,
        conv: Option<&Bound<'_, PyAny>>,
        model: Option<&Bound<'_, PyAny>>,
        client: Option<&Bound<'_, PyAny>>,
        subagent_type: Option<&Bound<'_, PyAny>>,
        body_bytes: i64,
        request_id: Option<&Bound<'_, PyAny>>,
        tool_use_id: Option<&Bound<'_, PyAny>>,
        starts_turn: bool,
        fingerprint: Option<&Bound<'_, PyAny>>,
        body: Option<&Bound<'_, PyAny>>,
        quota: Option<String>,
        workspace: Option<&Bound<'_, PyAny>>,
        context: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        let ctx = RequestCtx {
            run_id: s(Some(run_id)),
            root_run_id: s(root_run_id),
            turn_seq,
            conv: s(conv),
            workspace: s(workspace),
            model: s(model),
            client: s(client),
            subagent_type: s(subagent_type),
            body_bytes,
            request_id: s(request_id),
            tool_use_id: s(tool_use_id),
            now,
            starts_turn,
            fingerprint: fp_of(fingerprint)?,
            quota,
            context: context.as_deref().and_then(cc_rules::ContextFacts::from_json),
        };
        let body = PyNode(body.cloned().unwrap_or_else(|| py.None().into_bound(py)));
        let out = self.call(|e| e.before_request_view(&ctx, &body))?;
        outcome_to_py(py, &out)
    }

    /// One response's usage; the Outcome as a dict. `conv=None`: the request's check did not run (spend only).
    #[pyo3(signature = (*, run_id, usage, now, root_run_id=None, model=None, client=None, conv=None, body_bytes=0,
                        guard_at=None, fingerprint=None, request_id=None, workspace=None, family=None))]
    #[allow(clippy::too_many_arguments)]
    fn after_response(
        &self,
        py: Python<'_>,
        run_id: &Bound<'_, PyAny>,
        usage: &Bound<'_, PyAny>,
        now: f64,
        root_run_id: Option<&Bound<'_, PyAny>>,
        model: Option<&Bound<'_, PyAny>>,
        client: Option<&Bound<'_, PyAny>>,
        conv: Option<&Bound<'_, PyAny>>,
        body_bytes: i64,
        guard_at: Option<f64>,
        fingerprint: Option<&Bound<'_, PyAny>>,
        request_id: Option<&Bound<'_, PyAny>>,
        workspace: Option<&Bound<'_, PyAny>>,
        family: Option<&str>,
    ) -> PyResult<Py<PyAny>> {
        let ctx = UsageCtx {
            run_id: s(Some(run_id)),
            root_run_id: s(root_run_id),
            model: s(model),
            client: s(client),
            conv: conv.filter(|c| !c.is_none()).map(display),
            workspace: s(workspace),
            usage: to_value(usage, 0),
            body_bytes,
            guard_at,
            fingerprint: fp_of(fingerprint)?,
            request_id: s(request_id),
            now,
            // RA32: the usage family when the host knows it; an unknown name is detected by shape, as no family is
            family: family.and_then(cc_shape::Family::parse),
        };
        let out = self.call(|e| e.after_response(&ctx))?;
        outcome_to_py(py, &out)
    }

    /// A tool call the model issued; the Outcome as a dict.
    fn tool_call(
        &self,
        py: Python<'_>,
        run_id: &str,
        tool_use_id: &str,
        name: &str,
        input_hash: &str,
        now: f64,
    ) -> PyResult<Py<PyAny>> {
        let out = self.call(|e| e.tool_call(run_id, tool_use_id, name, input_hash, now))?;
        outcome_to_py(py, &out)
    }

    /// A tool result sent back; the Outcome as a dict.
    fn tool_result(&self, py: Python<'_>, run_id: &str, tool_use_id: &str, is_error: bool, now: f64) -> PyResult<Py<PyAny>> {
        let out = self.call(|e| e.tool_result(run_id, tool_use_id, is_error, now))?;
        outcome_to_py(py, &out)
    }

    /// Indirect-injection hits withheld from a reply of the run (C3 R4 RA29): a count.
    fn note_indirect_injection(&self, run_id: &str, count: u64) -> PyResult<()> {
        self.call(|e| e.note_indirect_injection(run_id, count))
    }

    /// The periodic tick; the Outcome as a dict.
    fn tick(&self, py: Python<'_>, now: f64) -> PyResult<Py<PyAny>> {
        let out = self.call(|e| e.tick(now))?;
        outcome_to_py(py, &out)
    }

    /// A request ended (every completion path): its subagent slot, or its place in the slot queue, is released.
    #[pyo3(signature = (run_id, root_run_id, request_id))]
    fn request_done(&self, run_id: &str, root_run_id: Option<&str>, request_id: &str) -> PyResult<()> {
        self.call(|e| e.request_done(run_id, root_run_id.unwrap_or(""), request_id))
    }

    /// Subagent requests of a root other live replicas have in flight (`others`), or while the shared counters are
    /// degraded `others` 0 and the replica count `live` for the local share (see `RuleEngine::set_remote_slots`).
    #[pyo3(signature = (root_run_id, others, live))]
    fn set_remote_slots(&self, root_run_id: &str, others: u32, live: u32) -> PyResult<()> {
        self.call(|e| e.set_remote_slots(root_run_id, others, live))
    }

    /// The workspace quota rule alone, for a request the guard does not check (`RuleEngine::quota_only`): the
    /// answer as JSON text.
    fn quota_only(&self, quota: &str, now: f64) -> PyResult<String> {
        self.call(|e| e.quota_only(quota, now).to_string())
    }

    /// A request queued for a subagent slot asks whether it may go: {state: go|wait|over, wait_ms, over?, rule_id?,
    /// message?}.
    #[pyo3(signature = (run_id, root_run_id, request_id, now))]
    fn slot_wait(&self, py: Python<'_>, run_id: &str, root_run_id: Option<&str>, request_id: &str, now: f64) -> PyResult<Py<PyAny>> {
        let poll = self.call(|e| e.slot_wait(run_id, root_run_id.unwrap_or(""), request_id, now))?;
        Ok(to_py(py, &serde_json::to_value(poll).unwrap_or(Value::Null)))
    }

    /// The host could not apply a request's edits: a turn start's sticky edits are dropped for the turn.
    fn edits_failed(&self, run_id: &str, turn_seq: i64) -> PyResult<()> {
        self.call(|e| e.edits_failed(run_id, turn_seq))
    }

    /// Warm main conversations, costliest re-cache first.
    fn active_conversations(&self, py: Python<'_>, now: f64) -> PyResult<Py<PyAny>> {
        Ok(to_py(py, &self.call(|e| e.active_conversations(now))?))
    }

    /// Restart-guard status, and one session's numbers when `session` is given. `checkpoint` (the compile
    /// checkpoint's health, CR17): `(healthy, flushed_age_s or None)`; a recoverable one makes a restart safe.
    #[pyo3(signature = (now, session=None, checkpoint=None))]
    fn status(&self, py: Python<'_>, now: f64, session: Option<&str>, checkpoint: Option<(bool, Option<f64>)>) -> PyResult<Py<PyAny>> {
        let health = checkpoint.map(|(healthy, flushed_age_s)| cc_rules::CheckpointHealth { healthy, flushed_age_s });
        Ok(to_py(py, &self.call(|e| e.status_with(session, now, health))?))
    }

    /// Register a conversation the compile checkpoint restored after a restart (CR17): its last call (epoch s),
    /// whether it writes the 1-hour cache, and its model.
    #[pyo3(signature = (conv, last_at, uses_1h, model, workspace=""))]
    fn restore_conversation(&self, conv: &str, last_at: f64, uses_1h: bool, model: &str, workspace: &str) -> PyResult<()> {
        self.call(|e| e.restore_conversation(workspace, conv, last_at, uses_1h, model))
    }

    /// Whether the conversation `(run_id, conv)` of `workspace` ("" in local mode) writes the 1-hour cache (None
    /// when not tracked).
    #[pyo3(signature = (run_id, conv, workspace=""))]
    fn conversation_uses_1h(&self, run_id: &str, conv: &str, workspace: &str) -> PyResult<Option<bool>> {
        self.call(|e| e.conversation_uses_1h_in(workspace, run_id, conv))
    }
}

/// The JSON host engine (`cc_rules::host::JsonEngine`) for in-app Python hosts (the runtime guard): contexts, bodies
/// and outcomes cross as JSON text, and the host chores (tool results read from the body, edits applied all or
/// nothing, pending checks, turn counting, the throttle wait policy) are done in Rust. Every call releases the GIL,
/// turns a Rust panic into a RuntimeError (see [`guarded`]) and an engine error into a ValueError.
#[pyclass(name = "JsonEngine", module = "context_compiler._core", frozen)]
pub struct PyJsonEngine {
    inner: JsonEngine,
    test_panic: AtomicBool,
}

impl PyJsonEngine {
    /// One engine call without the GIL, panics caught; an armed test hook panics first, inside the engine's lock.
    fn call<T: Send>(&self, py: Python<'_>, f: impl FnOnce(&JsonEngine) -> T + Send) -> PyResult<T> {
        py.detach(|| {
            guarded(|| {
                if self.test_panic.swap(false, Ordering::SeqCst) {
                    self.inner.debug_panic_in_lock();
                }
                f(&self.inner)
            })
        })
    }

    /// A call returning `Result<_, String>`: the error becomes a ValueError.
    fn call_r<T: Send>(&self, py: Python<'_>, f: impl FnOnce(&JsonEngine) -> Result<T, String> + Send) -> PyResult<T> {
        self.call(py, f)?.map_err(PyValueError::new_err)
    }
}

#[pymethods]
impl PyJsonEngine {
    #[new]
    #[pyo3(signature = (max_tracked=10_000))]
    fn new(max_tracked: usize) -> Self {
        PyJsonEngine { inner: JsonEngine::new(max_tracked), test_panic: AtomicBool::new(false) }
    }

    /// Tests only: the next engine call panics inside the engine's lock (needs the exact token).
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// Validates and installs a rule set: the summary as JSON. ValueError(errors as a JSON array) and no change on
    /// any error.
    fn load_rules(&self, py: Python<'_>, json: &str) -> PyResult<String> {
        self.call_r(py, |e| e.load_rules(json))
    }

    /// The active rule set as JSON (built-ins first).
    fn rules(&self, py: Python<'_>) -> PyResult<String> {
        self.call(py, |e| e.rules())
    }

    /// Replaces the price table (the bundled dashboard table is installed at construction).
    fn set_prices(&self, py: Python<'_>, json: &str) -> PyResult<()> {
        self.call_r(py, |e| e.set_prices(json))
    }

    /// Replaces the stopped run ids (a JSON array of strings).
    fn set_stops(&self, py: Python<'_>, ids_json: &str) -> PyResult<()> {
        self.call_r(py, |e| e.set_stops(ids_json))
    }

    /// Pre-boot base of a root run: `{"root_run_id", "family_cost", "turns", "runs": {run_id: usd}}`.
    fn set_base(&self, py: Python<'_>, base_json: &str) -> PyResult<()> {
        self.call_r(py, |e| e.set_base(base_json))
    }

    /// Spend of the current day before this process started.
    fn set_day_base(&self, py: Python<'_>, day_key: &str, cost: f64) -> PyResult<()> {
        self.call(py, |e| e.set_day_base(day_key, cost))
    }

    /// The local UTC offset (seconds east) for day keys.
    fn set_day_offset(&self, py: Python<'_>, seconds: i64) -> PyResult<()> {
        self.call(py, |e| e.set_day_offset(seconds))
    }

    /// The check before a request is sent (see `cc_rules::host::JsonEngine::before_request`).
    fn before_request(&self, py: Python<'_>, ctx_json: &str, body_json: &str) -> PyResult<String> {
        self.call_r(py, |e| e.before_request(ctx_json, body_json))
    }

    /// One response's usage (and its content's tool calls).
    fn after_response(&self, py: Python<'_>, ctx_json: &str) -> PyResult<String> {
        self.call_r(py, |e| e.after_response(ctx_json))
    }

    /// A tool call the model issued; `input_json` is its input as JSON text.
    fn tool_call(&self, py: Python<'_>, run_id: &str, tool_use_id: &str, name: &str, input_json: &str, now: f64) -> PyResult<String> {
        self.call_r(py, |e| e.tool_call(run_id, tool_use_id, name, input_json, now))
    }

    /// A tool result sent back (only for hosts passing `note_tool_results: false` to before_request).
    fn tool_result(&self, py: Python<'_>, run_id: &str, tool_use_id: &str, is_error: bool, now: f64) -> PyResult<String> {
        self.call_r(py, |e| e.tool_result(run_id, tool_use_id, is_error, now))
    }

    /// Indirect-injection hits withheld from a reply of the run (C3 R4 RA29): a count.
    fn note_indirect_injection(&self, py: Python<'_>, run_id: &str, count: u64) -> PyResult<()> {
        self.call(py, |e| e.note_indirect_injection(run_id, count))
    }

    /// The periodic tick (every 30 s).
    fn tick(&self, py: Python<'_>, now: f64) -> PyResult<String> {
        self.call_r(py, |e| e.tick(now))
    }

    /// The notification rate gate (see `NotifyGate.take`).
    fn notify_take(&self, py: Python<'_>, rule_id: &str, channel: &str, scope_key: &str, now: f64) -> PyResult<bool> {
        self.call(py, |e| e.notify_take(rule_id, channel, scope_key, now))
    }

    /// The send allowed at `at` failed (see `NotifyGate.failed`).
    fn notify_failed(&self, py: Python<'_>, rule_id: &str, channel: &str, scope_key: &str, at: f64) -> PyResult<()> {
        self.call(py, |e| e.notify_failed(rule_id, channel, scope_key, at))
    }

    /// A request ended (every completion path): its slot, pending check and wait are released.
    #[pyo3(signature = (run_id, root_run_id, request_id))]
    fn request_done(&self, py: Python<'_>, run_id: &str, root_run_id: Option<&str>, request_id: &str) -> PyResult<()> {
        self.call(py, |e| e.request_done(run_id, root_run_id.unwrap_or(""), request_id))
    }

    /// A request queued for a subagent slot asks whether it may go; the answer says how long to sleep, or how the
    /// wait ended with the request's final outcome (see `cc_rules::host::JsonEngine::slot_wait`).
    #[pyo3(signature = (run_id, root_run_id, request_id, now))]
    fn slot_wait(&self, py: Python<'_>, run_id: &str, root_run_id: Option<&str>, request_id: &str, now: f64) -> PyResult<String> {
        self.call_r(py, |e| e.slot_wait(run_id, root_run_id.unwrap_or(""), request_id, now))
    }

    /// Restart-guard status as JSON, and one session's numbers when `session` is given.
    #[pyo3(signature = (now, session=None))]
    fn status(&self, py: Python<'_>, now: f64, session: Option<&str>) -> PyResult<String> {
        self.call(py, |e| e.status(session, now))
    }

    /// Warm main conversations as JSON, costliest re-cache first.
    fn active_conversations(&self, py: Python<'_>, now: f64) -> PyResult<String> {
        self.call(py, |e| e.active_conversations(now))
    }
}

// ---- Workspace budgets (slice 4, spec §5.6) -------------------------------------------------------------------

/// What every budget call answers on a panic, and every later call on a poisoned book.
const BUDGET_ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;
/// Token for `BudgetBook._arm_test_panic` (tests only).
const BUDGET_TEST_PANIC_TOKEN: &str = "cc-rules: panic on the next budget book call (tests only)";

/// Runs `f` with panics caught: `None` on a panic.
fn caught<T>(f: impl FnOnce() -> T) -> Option<T> {
    std::panic::catch_unwind(AssertUnwindSafe(f)).ok()
}

/// One replica's budget book (`cc_rules::BudgetBook`): JSON text in and out, the GIL released on every call, a mutex
/// inside. A panic answers `engine_error` and poisons the book: every later call answers `engine_error` too (text
/// methods return `{"ok": false, "error": "engine_error"}`, the others raise RuntimeError("engine_error")), so a host
/// falls to its fail mode instead of trusting state a panic may have left half-updated.
#[pyclass(name = "BudgetBook", module = "context_compiler._core", frozen)]
pub struct PyBudgetBook {
    inner: cc_rules::BudgetBook,
    poisoned: AtomicBool,
    test_panic: AtomicBool,
}

impl PyBudgetBook {
    /// One book call without the GIL: `None` when the book is poisoned or `f` panics (which poisons it).
    fn call<T: Send>(&self, py: Python<'_>, f: impl FnOnce(&cc_rules::BudgetBook) -> T + Send) -> Option<T> {
        py.detach(|| {
            if self.poisoned.load(Ordering::SeqCst) {
                return None;
            }
            let out = caught(|| {
                if self.test_panic.swap(false, Ordering::SeqCst) {
                    panic!("cc-rules: test panic inside the budget book");
                }
                f(&self.inner)
            });
            if out.is_none() {
                self.poisoned.store(true, Ordering::SeqCst);
            }
            out
        })
    }

    /// A text call: `engine_error` JSON on a panic or a poisoned book.
    fn text(&self, py: Python<'_>, f: impl FnOnce(&cc_rules::BudgetBook) -> String + Send) -> String {
        self.call(py, f).unwrap_or_else(|| BUDGET_ENGINE_ERROR.to_string())
    }

    /// A fallible call: ValueError(message) on an error, RuntimeError("engine_error") on a panic or a poisoned book.
    fn fallible<T: Send>(&self, py: Python<'_>, f: impl FnOnce(&cc_rules::BudgetBook) -> Result<T, String> + Send) -> PyResult<T> {
        match self.call(py, f) {
            None => Err(PyRuntimeError::new_err("engine_error")),
            Some(r) => r.map_err(PyValueError::new_err),
        }
    }
}

#[pymethods]
impl PyBudgetBook {
    /// An empty book: no budgets (every check allows), fail open, the bundled price table, never synced.
    #[new]
    fn new() -> Self {
        PyBudgetBook { inner: cc_rules::BudgetBook::new(), poisoned: AtomicBool::new(false), test_panic: AtomicBool::new(false) }
    }

    /// Tests only: the next book call panics (and poisons the book). Needs the exact token.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != BUDGET_TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// Replaces the budgets and fail mode (`{"version"?, "fail", "budgets": [...]}`); the number of budgets.
    /// ValueError and no change on any invalid entry.
    fn load(&self, py: Python<'_>, book_json: String) -> PyResult<usize> {
        self.fallible(py, move |b| b.load(&book_json))
    }

    /// Replaces the price table (`spend.prices_json()`). ValueError on an invalid table.
    fn set_prices(&self, py: Python<'_>, prices_json: String) -> PyResult<()> {
        self.fallible(py, move |b| b.set_prices(&prices_json))
    }

    /// Prices one reply's usage and adds it to `(workspace, period_of(now))`'s unflushed delta; the micro-dollars.
    /// `family` (RA32): `anthropic`, `openai_chat`, `openai_responses`, or empty to detect the usage shape.
    #[pyo3(signature = (workspace, model, usage_json, now, family=String::new()))]
    fn charge(&self, py: Python<'_>, workspace: String, model: String, usage_json: String, now: f64, family: String) -> PyResult<i64> {
        self.fallible(py, move |b| b.charge_family(&workspace, &model, &family, &usage_json, now))
    }

    /// The unflushed deltas for a flush, JSON `[{workspace, period, micros, requests}]`.
    fn take_deltas(&self, py: Python<'_>) -> String {
        self.text(py, |b| b.take_deltas())
    }

    /// Puts deltas back after a failed flush. ValueError on invalid deltas.
    fn restore_deltas(&self, py: Python<'_>, deltas_json: String) -> PyResult<()> {
        self.fallible(py, move |b| b.restore_deltas(&deltas_json))
    }

    /// Replaces the shared totals with the read that follows a successful flush. ValueError on an invalid read.
    fn set_shared(&self, py: Python<'_>, shared_json: String, now: f64) -> PyResult<()> {
        self.fallible(py, move |b| b.set_shared(&shared_json, now))
    }

    /// The verdict for one request of `workspace`, JSON.
    fn check(&self, py: Python<'_>, workspace: String, now: f64) -> String {
        self.text(py, move |b| cc_rules::budget::verdict_json(&b.check(&workspace, now)))
    }

    /// The status for pages (no side effect), JSON.
    fn status(&self, py: Python<'_>, workspace: String, now: f64) -> String {
        self.text(py, move |b| b.status(&workspace, now))
    }
}

/// The budget period (UTC calendar month) containing `now`: JSON `{key, start_s, end_s}`; `engine_error` JSON on a
/// panic.
#[pyfunction]
pub fn budget_period_of(py: Python<'_>, now: f64) -> String {
    py.detach(move || {
        caught(|| serde_json::to_string(&cc_rules::budget::period_of(now)).unwrap_or_else(|_| BUDGET_ENGINE_ERROR.to_string()))
            .unwrap_or_else(|| BUDGET_ENGINE_ERROR.to_string())
    })
}

/// Status for pages from a database total: `def_json` is one budget entry or `"null"`, `fail` is `"open"` or
/// `"closed"`. ValueError on an invalid entry or fail mode; `engine_error` JSON on a panic.
#[pyfunction]
pub fn budget_status_of(py: Python<'_>, def_json: String, spent_micros: i64, now: f64, fail: &str, stale: bool) -> PyResult<String> {
    let fail = match fail {
        "open" => cc_rules::budget::FailMode::Open,
        "closed" => cc_rules::budget::FailMode::Closed,
        _ => return Err(PyValueError::new_err("invalid fail mode")),
    };
    match py.detach(move || caught(|| cc_rules::budget::status_of(&def_json, spent_micros, now, fail, stale))) {
        None => Ok(BUDGET_ENGINE_ERROR.to_string()),
        Some(r) => r.map_err(PyValueError::new_err),
    }
}

/// The linear run-rate forecast to the end of `now`'s period, micro-dollars. ValueError("invalid time") for a `now`
/// that is not a finite number; RuntimeError("engine_error") on a panic.
#[pyfunction]
pub fn budget_forecast_of(py: Python<'_>, spent_micros: i64, now: f64) -> PyResult<i64> {
    match py.detach(move || caught(|| cc_rules::budget::forecast_of(spent_micros, now))) {
        None => Err(PyRuntimeError::new_err("engine_error")),
        Some(r) => r.map_err(PyValueError::new_err),
    }
}

/// The client-facing message for a verdict (JSON from `check` or `status`) and the workspace's display name.
/// ValueError("invalid verdict") on a verdict that does not parse; RuntimeError("engine_error") on a panic.
#[pyfunction]
pub fn budget_refusal_message(py: Python<'_>, verdict_json: String, workspace_name: String) -> PyResult<String> {
    match py.detach(move || caught(|| cc_rules::budget::refusal_message_json(&verdict_json, &workspace_name))) {
        None => Err(PyRuntimeError::new_err("engine_error")),
        Some(r) => r.map_err(PyValueError::new_err),
    }
}

/// A decimal dollar amount (`"500.00"`, at most 2 decimals, 0 < amount ≤ $10,000,000) as micro-dollars.
/// ValueError with a fixed message (the input is never echoed); RuntimeError("engine_error") on a panic.
#[pyfunction]
pub fn budget_usd_to_micros(py: Python<'_>, usd: String) -> PyResult<i64> {
    match py.detach(move || caught(|| cc_rules::budget::usd_to_micros(&usd))) {
        None => Err(PyRuntimeError::new_err("engine_error")),
        Some(r) => r.map_err(PyValueError::new_err),
    }
}

/// Add the budget class and functions to `_core`.
pub fn register_budget(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyBudgetBook>()?;
    m.add_function(wrap_pyfunction!(budget_period_of, m)?)?;
    m.add_function(wrap_pyfunction!(budget_status_of, m)?)?;
    m.add_function(wrap_pyfunction!(budget_forecast_of, m)?)?;
    m.add_function(wrap_pyfunction!(budget_refusal_message, m)?)?;
    m.add_function(wrap_pyfunction!(budget_usd_to_micros, m)?)?;
    m.add("BUDGET_TEST_PANIC_TOKEN", BUDGET_TEST_PANIC_TOKEN)?;
    Ok(())
}
