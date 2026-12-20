//! Observe-only sources (Bedrock trace import, OTLP ingest; spec 2026-12-03): ids, limits, the label, and the content
//! filter. Model calls of these sources run outside AgentQila, so they are only ever observed after the fact.
//!
//! Run and request ids are UUIDv5 over `ws:<workspace>/<source>/<key>` in the same namespaces as the control plane's
//! `/api/runtime/records` writer (source `""` gives `ws:<workspace>/<key>`, the writer's own derivation).
use cc_safety::SafetyScanner;
use serde_json::{Map, Value};
use std::sync::LazyLock;
use uuid::Uuid;

/// The label every run from an observe-only source carries.
pub const SOURCE_LABEL: &str = "observe_only";
/// Most spans one request may carry.
pub const MAX_SPANS: usize = 10_000;
/// Most attributes kept per span.
pub const MAX_ATTRS: usize = 128;
/// Largest decoded body, in bytes.
pub const MAX_BODY: usize = 4 * 1024 * 1024;

const RUN_NS: Uuid = Uuid::from_u128(0x6f1c2a3e_6d1b_5c7a_9b1e_0c3e7a5d2f10);
const REQUEST_NS: Uuid = Uuid::from_u128(0x2a9d4e1f_3b7c_5e8a_8d2c_1f4b6a9e0c37);

static SCANNER: LazyLock<SafetyScanner> = LazyLock::new(SafetyScanner::new);

fn name(workspace: &str, source: &str, key: &str) -> String {
    if source.is_empty() {
        format!("ws:{workspace}/{key}")
    } else {
        format!("ws:{workspace}/{source}/{key}")
    }
}

/// The `cc_runs` id of a run: UUIDv5 over `ws:<workspace>/<source>/<key>`. Scoped by workspace.
pub fn run_uuid(workspace: &str, source: &str, key: &str) -> String {
    Uuid::new_v5(&RUN_NS, name(workspace, source, key).as_bytes()).to_string()
}

/// The request id of a model call: UUIDv5 over `ws:<workspace>/<source>/<key>`. Scoped by workspace.
pub fn request_uuid(workspace: &str, source: &str, key: &str) -> String {
    Uuid::new_v5(&REQUEST_NS, name(workspace, source, key).as_bytes()).to_string()
}

fn under(key: &str, prefix: &str) -> bool {
    key.strip_prefix(prefix).is_some_and(|rest| rest.is_empty() || rest.starts_with('.'))
}

/// Whether an attribute key carries content (prompt, completion, tool argument or result text).
pub fn is_content_key(key: &str) -> bool {
    key.starts_with("gen_ai.content.")
        || [
            "gen_ai.prompt",
            "gen_ai.completion",
            "gen_ai.input.messages",
            "gen_ai.output.messages",
            "gen_ai.system_instructions",
            "gen_ai.tool.call.arguments",
            "gen_ai.tool.call.result",
        ]
        .iter()
        .any(|p| under(key, p))
}

/// What a workspace allows to be stored.
pub struct ContentPolicy {
    /// The workspace content setting: text may be stored (redacted) only when true.
    pub store_content: bool,
}

/// Removes every content attribute unless the policy stores content, in which case string content is redacted with the
/// existing secret and PII redaction. Returns how many attributes were removed. Numeric and other attributes are never
/// touched.
pub fn filter_attrs(attrs: &mut Map<String, Value>, p: &ContentPolicy) -> u32 {
    let keys: Vec<String> = attrs.keys().filter(|k| is_content_key(k)).cloned().collect();
    if p.store_content {
        for k in keys {
            if let Some(v) = attrs.get_mut(&k) {
                redact_value(v);
            }
        }
        return 0;
    }
    for k in &keys {
        attrs.remove(k);
    }
    keys.len() as u32
}

fn redact_value(v: &mut Value) {
    match v {
        Value::String(s) => *s = SCANNER.scan_and_redact(s).0,
        Value::Array(a) => a.iter_mut().for_each(redact_value),
        Value::Object(o) => o.values_mut().for_each(redact_value),
        _ => {}
    }
}

// --- shared record builders (crate-private): the records format `ingest::check` accepts ------------------------------

/// The first `n` lowercase hex characters of the SHA-256 of `s` (stable, content-free ids).
pub(crate) fn short_hex(s: &str, n: usize) -> String {
    use sha2::{Digest, Sha256};
    let d = Sha256::digest(s.as_bytes());
    d.iter().map(|b| format!("{b:02x}")).collect::<String>().chars().take(n).collect()
}

/// `s` as a label (`ingest::is_label`): control characters and whitespace runs become one space, trimmed, cut to 128
/// bytes; `fallback` when nothing is left.
pub(crate) fn label(s: &str, fallback: &str) -> String {
    let mut out = String::new();
    for w in s.split(|c: char| c.is_control() || c.is_whitespace()).filter(|w| !w.is_empty()) {
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(w);
    }
    while out.len() > crate::ingest::MAX_ID_BYTES {
        out.pop();
    }
    let out = out.trim_end().to_string();
    if out.is_empty() { fallback.to_string() } else { out }
}

/// `s` as a model name (`ingest::is_model`), else `unknown`.
pub(crate) fn model_name(s: &str) -> String {
    if crate::ingest::is_model(s) { s.to_string() } else { "unknown".into() }
}

/// The record rows of one mapping and, per row, the index of the span key it belongs to.
#[derive(Default)]
pub(crate) struct Rows {
    pub rows: Vec<Value>,
    pub row_span: Vec<Option<usize>>,
    pub keys: Vec<(String, String)>,
}

impl Rows {
    /// Registers a span key, returning its index.
    pub fn key(&mut self, trace: String, span: String) -> usize {
        self.keys.push((trace, span));
        self.keys.len() - 1
    }
    /// Adds one row belonging to span `span` (or to none: run-level).
    pub fn push(&mut self, row: Value, span: Option<usize>) {
        self.rows.push(row);
        self.row_span.push(span);
    }
}

pub(crate) fn run_begin(run: &str, ts: u64, client: &str) -> Value {
    serde_json::json!({"kind": "run_begin", "run_id": run, "ts": ts, "client": label(client, "observe_only")})
}

pub(crate) fn run_end(run: &str, ts: u64, outcome: &str, requests: u64) -> Value {
    serde_json::json!({"kind": "run_end", "run_id": run, "ts": ts, "outcome": outcome, "requests": requests})
}

/// A token-count usage row; the server prices it (no cost field exists).
pub(crate) fn usage(run: &str, request: &str, ts: u64, model: &str, input: u64, output: u64, family: Option<&str>) -> Value {
    let mut v = serde_json::json!({"kind": "usage", "request_id": request, "run_id": run, "ts": ts,
        "model": model_name(model), "input_tokens": input.min(crate::ingest::MAX_COUNT),
        "output_tokens": output.min(crate::ingest::MAX_COUNT)});
    if let Some(f) = family {
        v["family"] = f.into();
    }
    v
}

pub(crate) fn step(run: &str, request: &str, ts: u64, component: &str, action: &str) -> Value {
    serde_json::json!({"kind": "step", "request_id": request, "run_id": run, "ts": ts,
        "component": label(component, "unknown"), "action": label(action, "unknown")})
}

/// One execution lifecycle row (`type` model_call, tool, agent or custom; `phase` succeeded or failed).
#[allow(clippy::too_many_arguments)]
pub(crate) fn exec(run: &str, event: &str, exec_id: &str, parent: Option<&str>, ts: u64, ty: &str, phase: &str,
                   name: &str, request: Option<&str>) -> Value {
    let mut v = serde_json::json!({"kind": "exec", "v": 1, "event_id": event, "run_id": run, "ts": ts,
        "exec_id": exec_id, "type": ty, "phase": phase, "label": label(name, "unknown"), "basis": "observed"});
    if let Some(p) = parent.filter(|p| *p != exec_id) {
        v["parent_exec_id"] = p.into();
    }
    if let Some(r) = request {
        v["request_id"] = r.into();
    }
    if ty == "tool" && crate::ingest::is_id(name) {
        v["tool"] = name.into();
    }
    v
}

/// `content` rows for the content attributes left in `attrs` (after [`filter_attrs`]): one per string value, in key
/// order, text cut to the ingest limit.
pub(crate) fn content_rows(run: &str, request: &str, ts: u64, attrs: &Map<String, Value>, rows: &mut Rows, span: usize) {
    let mut seq = 0u64;
    for (k, v) in attrs.iter().filter(|(k, _)| is_content_key(k)) {
        let mut text = match v {
            Value::String(s) => s.clone(),
            other => other.to_string(),
        };
        let truncated = text.len() > crate::ingest::MAX_CONTENT_BYTES;
        while text.len() > crate::ingest::MAX_CONTENT_BYTES {
            text.pop();
        }
        let text: String = text.chars().map(|c| if c.is_control() && !matches!(c, '\n' | '\t' | '\r') { ' ' } else { c }).collect();
        let role = if k.starts_with("gen_ai.completion") || k.starts_with("gen_ai.output") { "assistant" }
            else if k.starts_with("gen_ai.system") { "system" }
            else if k.starts_with("gen_ai.tool") { "tool" } else { "user" };
        let mut row = serde_json::json!({"kind": "content", "request_id": request, "run_id": run, "ts": ts, "seq": seq,
            "role": role, "text": text, "slot": label(k, "content")});
        if truncated {
            row["truncated"] = true.into();
        }
        rows.push(row, Some(span));
        seq += 1;
    }
}
