//! OTLP/HTTP traces (spec 2026-12-03, rulings 5, 8, 10-13): decoding of the JSON and protobuf encodings into one
//! [`Span`] list, and the GenAI semantic-convention mapping of those spans to the records format
//! [`crate::ingest::check`] accepts. Protobuf decoding is in [`crate::otlp_pb`]; both give identical spans.
use crate::observe_only::MAX_ATTRS;
use serde_json::{Map, Number, Value};

/// One span, decoded.
#[derive(Debug, Clone, PartialEq)]
pub struct Span {
    /// 32 lowercase hex characters.
    pub trace_id: String,
    /// 16 lowercase hex characters.
    pub span_id: String,
    /// The parent span id (16 lowercase hex characters), `None` for a root.
    pub parent: Option<String>,
    /// The span name.
    pub name: String,
    /// Start, nanoseconds since the Unix epoch.
    pub start_ns: u64,
    /// End, nanoseconds since the Unix epoch.
    pub end_ns: u64,
    /// The status code is error.
    pub status_error: bool,
    /// The resource's `service.name` (`unknown_service` when absent).
    pub service: String,
    /// The span's attributes, at most [`MAX_ATTRS`]: any-values as JSON (ints as numbers, bytes as base64 text).
    pub attrs: Map<String, Value>,
    /// How many attributes past [`MAX_ATTRS`] were cut.
    pub attrs_dropped: u32,
}

pub(crate) const MAX_DEPTH: usize = 8;

pub(crate) fn hex_id(s: &str, len: usize) -> Option<String> {
    let ok = s.len() == len && s.bytes().all(|b| b.is_ascii_hexdigit()) && s.bytes().any(|b| b != b'0');
    ok.then(|| s.to_ascii_lowercase())
}

fn int_of(v: &Value) -> Option<i64> {
    match v {
        // an int above i64::MAX (not an OTLP int64) is clamped to i64::MAX, never wrapped
        Value::Number(n) => n.as_i64().or_else(|| n.as_u64().map(|_| i64::MAX)),
        Value::String(s) => s.parse::<i64>().ok().or_else(|| s.parse::<u64>().ok().map(|_| i64::MAX)),
        _ => None,
    }
}

fn nanos(v: Option<&Value>) -> u64 {
    match v {
        Some(Value::Number(n)) => n.as_u64().unwrap_or(0),
        Some(Value::String(s)) => s.parse().unwrap_or(0),
        _ => 0,
    }
}

fn any_value(v: &Value, depth: usize) -> Value {
    if depth > MAX_DEPTH {
        return Value::Null;
    }
    let Some(o) = v.as_object() else { return Value::Null };
    if let Some(s) = o.get("stringValue").and_then(Value::as_str) {
        return Value::String(s.to_string());
    }
    if let Some(b) = o.get("boolValue").and_then(Value::as_bool) {
        return Value::Bool(b);
    }
    if let Some(i) = o.get("intValue").and_then(int_of) {
        return Value::Number(i.into());
    }
    if let Some(d) = o.get("doubleValue") {
        let f = match d {
            Value::Number(n) => n.as_f64(),
            Value::String(s) => s.parse().ok(),
            _ => None,
        };
        return f.and_then(Number::from_f64).map(Value::Number).unwrap_or(Value::Null);
    }
    if let Some(a) = o.get("arrayValue") {
        let vals = a.get("values").and_then(Value::as_array).map(|v| v.as_slice()).unwrap_or_default();
        return Value::Array(vals.iter().map(|x| any_value(x, depth + 1)).collect());
    }
    if let Some(k) = o.get("kvlistValue") {
        let vals = k.get("values").and_then(Value::as_array).map(|v| v.as_slice()).unwrap_or_default();
        let mut m = Map::new();
        for kv in vals {
            if let Some(key) = kv.get("key").and_then(Value::as_str).filter(|k| !k.is_empty()) {
                m.insert(key.to_string(), any_value(kv.get("value").unwrap_or(&Value::Null), depth + 1));
            }
        }
        return Value::Object(m);
    }
    if let Some(b) = o.get("bytesValue").and_then(Value::as_str) {
        return Value::String(b.to_string());
    }
    Value::Null
}

/// Attributes of a `KeyValue` list: later duplicates win; at most [`MAX_ATTRS`] kept, the rest counted.
pub(crate) fn attrs_of(list: &[Value]) -> (Map<String, Value>, u32) {
    let mut m = Map::new();
    let mut dropped = 0u32;
    for kv in list {
        let Some(k) = kv.get("key").and_then(Value::as_str).filter(|k| !k.is_empty()) else { continue };
        if m.len() >= MAX_ATTRS && !m.contains_key(k) {
            dropped = dropped.saturating_add(1);
            continue;
        }
        m.insert(k.to_string(), any_value(kv.get("value").unwrap_or(&Value::Null), 0));
    }
    (m, dropped)
}

pub(crate) fn service_of(resource_attrs: &[Value]) -> String {
    resource_attrs
        .iter()
        .find(|kv| kv.get("key").and_then(Value::as_str) == Some("service.name"))
        .and_then(|kv| kv.pointer("/value/stringValue").and_then(Value::as_str))
        .filter(|s| !s.is_empty())
        .unwrap_or("unknown_service")
        .to_string()
}

/// Decodes an OTLP/HTTP JSON `ExportTraceServiceRequest`. Errors (fixed codes): `too_large` (over
/// [`crate::observe_only::MAX_BODY`]), `bad_json`, `too_many_spans` (over [`crate::observe_only::MAX_SPANS`]),
/// `bad_trace_id`, `bad_span_id`.
pub fn decode_json(body: &[u8]) -> Result<Vec<Span>, &'static str> {
    if body.len() > crate::observe_only::MAX_BODY {
        return Err("too_large");
    }
    let doc: Value = serde_json::from_slice(body).map_err(|_| "bad_json")?;
    let none: Vec<Value> = Vec::new();
    let arr = |v: Option<&Value>| v.and_then(Value::as_array).map(|a| a.as_slice()).unwrap_or(none.as_slice()).to_vec();
    let mut out = Vec::new();
    for rs in arr(doc.get("resourceSpans")) {
        let service = service_of(&arr(rs.pointer("/resource/attributes")));
        for ss in arr(rs.get("scopeSpans")) {
            for s in arr(ss.get("spans")) {
                if out.len() >= crate::observe_only::MAX_SPANS {
                    return Err("too_many_spans");
                }
                let text = |k: &str| s.get(k).and_then(Value::as_str).unwrap_or("");
                let trace_id = hex_id(text("traceId"), 32).ok_or("bad_trace_id")?;
                let span_id = hex_id(text("spanId"), 16).ok_or("bad_span_id")?;
                let parent = match text("parentSpanId") {
                    "" => None,
                    p => Some(hex_id(p, 16).ok_or("bad_span_id")?),
                };
                let code = s.pointer("/status/code");
                let status_error = matches!(code, Some(Value::Number(n)) if n.as_i64() == Some(2))
                    || code.and_then(Value::as_str).is_some_and(|c| c == "STATUS_CODE_ERROR" || c == "2");
                let (attrs, attrs_dropped) = attrs_of(&arr(s.get("attributes")));
                out.push(Span {
                    trace_id,
                    span_id,
                    parent,
                    name: text("name").to_string(),
                    start_ns: nanos(s.get("startTimeUnixNano")),
                    end_ns: nanos(s.get("endTimeUnixNano")),
                    status_error,
                    service: service.clone(),
                    attrs,
                    attrs_dropped,
                });
            }
        }
    }
    Ok(out)
}

// --- GenAI semantic-convention mapping ------------------------------------------------------------------------------

use crate::bedrock_trace::MapOutput;
use crate::observe_only::{self as oo, filter_attrs, ContentPolicy, Rows};
use std::collections::HashMap;

/// What one mapping is for.
pub struct OtlpMapInput<'a> {
    /// The credential's workspace.
    pub workspace: &'a str,
    /// What the workspace allows to be stored.
    pub content: ContentPolicy,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Class {
    Model,
    Tool,
    Agent,
    Other,
}

fn class(s: &Span) -> Class {
    match s.attrs.get("gen_ai.operation.name").and_then(Value::as_str) {
        Some("chat" | "text_completion" | "generate_content") => Class::Model,
        Some("execute_tool") => Class::Tool,
        Some("invoke_agent" | "create_agent") => Class::Agent,
        _ => Class::Other,
    }
}

fn text<'a>(s: &'a Span, k: &str) -> Option<&'a str> {
    s.attrs.get(k).and_then(Value::as_str).filter(|v| !v.is_empty())
}

fn count(s: &Span, keys: &[&str]) -> Option<u64> {
    keys.iter().find_map(|k| match s.attrs.get(*k)? {
        Value::Number(n) => n.as_u64().or_else(|| n.as_f64().filter(|f| *f >= 0.0).map(|f| f as u64)),
        Value::String(v) => v.parse().ok(),
        _ => None,
    })
}

fn family(provider: &str) -> Option<&'static str> {
    match provider {
        "anthropic" => Some("anthropic"),
        "openai" | "azure.ai.openai" | "az.ai.openai" => Some("openai"),
        "aws.bedrock" | "bedrock" => Some("bedrock"),
        "gcp.gemini" | "gcp.vertex_ai" | "gcp.gen_ai" | "gemini" | "google" | "vertex_ai" => Some("gemini"),
        "cohere" => Some("cohere"),
        _ => None,
    }
}

fn ms(ns: u64) -> u64 {
    (ns / 1_000_000).min(crate::ingest::MAX_TS_MS)
}

/// Maps decoded spans to the records format ([`crate::ingest::check`]). A trace with no GenAI span is dropped whole;
/// inside a trace with one, GenAI spans become the run (`invoke_agent`, client `otlp:<service>`, agent
/// `gen_ai.agent.name`), model calls (`chat`, ...: model, token counts; cost attributes are never read) and tool events
/// (`execute_tool`); another span becomes an `exec` step when its parent chain reaches a GenAI span, else it is dropped
/// and counted. Content attributes are filtered in this function ([`filter_attrs`]) and become `content` records only
/// when the workspace allows it. Ids derive from the workspace and the trace and span ids, so a replay maps to the same
/// rows.
pub fn map_spans(spans: Vec<Span>, input: &OtlpMapInput) -> MapOutput {
    let ws = input.workspace;
    let mut order: Vec<String> = Vec::new();
    let mut by_trace: HashMap<String, Vec<Span>> = HashMap::new();
    for s in spans {
        if !by_trace.contains_key(&s.trace_id) {
            order.push(s.trace_id.clone());
        }
        by_trace.entry(s.trace_id.clone()).or_default().push(s);
    }
    let mut rows = Rows::default();
    let mut dropped = 0u32;
    for tid in order {
        let spans = by_trace.remove(&tid).unwrap_or_default();
        if spans.iter().all(|s| class(s) == Class::Other) {
            dropped = dropped.saturating_add(spans.len() as u32);
            continue;
        }
        dropped = dropped.saturating_add(map_trace_spans(ws, &tid, spans, input, &mut rows));
    }
    MapOutput { batch: Value::Array(rows.rows), span_keys: rows.keys, record_span: rows.row_span, refusals: Vec::new(), dropped }
}

/// One trace that has at least one GenAI span; returns how many of its spans were dropped.
fn map_trace_spans(ws: &str, tid: &str, spans: Vec<Span>, input: &OtlpMapInput, rows: &mut Rows) -> u32 {
    // a span id seen twice in a trace (a bad exporter) is mapped once, the repeats dropped and counted, so no id repeats
    let total = spans.len();
    let mut seen = std::collections::HashSet::new();
    let spans: Vec<Span> = spans.into_iter().filter(|s| seen.insert(s.span_id.clone())).collect();
    let repeats = (total - spans.len()) as u32;
    let run = oo::run_uuid(ws, "otlp", tid);
    let id_of = |span: &str| oo::request_uuid(ws, "otlp", &format!("{tid}/{span}"));
    let index: HashMap<String, usize> = spans.iter().enumerate().map(|(i, s)| (s.span_id.clone(), i)).collect();
    let classes: Vec<Class> = spans.iter().map(class).collect();
    let reaches_genai = |mut i: usize| {
        for _ in 0..64 {
            match spans[i].parent.as_ref().and_then(|p| index.get(p)) {
                Some(&p) if classes[p] != Class::Other => return true,
                Some(&p) => i = p,
                None => return false,
            }
        }
        false
    };
    // spans that get a record: the first agent span is the run's agent; another agent span is dropped
    let agent_span = spans.iter().position(|s| class(s) == Class::Agent);
    let emitted: Vec<bool> = (0..spans.len())
        .map(|i| match classes[i] {
            Class::Agent => Some(i) == agent_span,
            Class::Other => reaches_genai(i),
            _ => true,
        })
        .collect();
    let service = spans.iter().find(|s| class(s) == Class::Agent).unwrap_or(&spans[0]).service.clone();
    let agent_name = spans.iter().filter(|s| class(s) == Class::Agent).find_map(|s| text(s, "gen_ai.agent.name").map(str::to_string))
        .unwrap_or_else(|| service.clone());
    let first = spans.iter().map(|s| ms(s.start_ns)).min().unwrap_or(0);
    let last = spans.iter().map(|s| ms(s.end_ns.max(s.start_ns))).max().unwrap_or(0);
    let agent_exec = match agent_span {
        Some(i) => id_of(&spans[i].span_id),
        None => oo::request_uuid(ws, "otlp", &format!("{tid}/agent")),
    };
    let errored = spans.iter().zip(&classes).any(|(s, c)| s.status_error && (*c == Class::Agent || s.parent.is_none()));

    rows.push(oo::run_begin(&run, first, &format!("otlp:{service}")), None);
    rows.push(oo::step(&run, &oo::request_uuid(ws, "otlp", &format!("{tid}/source")), first, "observe_only", "imported"), None);
    let agent_key = agent_span.map(|i| rows.key(tid.to_string(), spans[i].span_id.clone()));
    rows.push(
        oo::exec(&run, &oo::request_uuid(ws, "otlp", &format!("{tid}/agent/event")), &agent_exec, None,
                 agent_span.map(|i| ms(spans[i].start_ns)).unwrap_or(first), "agent", if errored { "failed" } else { "succeeded" }, &agent_name, None),
        agent_key,
    );
    if let (Some(i), Some(key)) = (agent_span, agent_key) {
        let mut attrs = spans[i].attrs.clone();
        filter_attrs(&mut attrs, &input.content);
        oo::content_rows(&run, &id_of(&spans[i].span_id), ms(spans[i].start_ns), &attrs, rows, key);
    }
    let mut calls = 0u64;
    let mut dropped = repeats;
    for i in 0..spans.len() {
        let c = classes[i];
        if c == Class::Agent && Some(i) == agent_span {
            continue;
        }
        if !emitted[i] {
            dropped += 1;
            continue;
        }
        let s = &spans[i];
        let ts = ms(s.start_ns);
        let request = id_of(&s.span_id);
        let event = oo::request_uuid(ws, "otlp", &format!("{tid}/{}/event", s.span_id));
        let parent = s.parent.as_ref().filter(|p| index.get(*p).is_some_and(|&j| emitted[j])).map(|p| id_of(p)).unwrap_or_else(|| agent_exec.clone());
        let phase = if s.status_error { "failed" } else { "succeeded" };
        let key = rows.key(tid.to_string(), s.span_id.clone());
        let mut attrs = s.attrs.clone();
        filter_attrs(&mut attrs, &input.content);
        match c {
            Class::Model => {
                calls += 1;
                let model = text(s, "gen_ai.response.model").or_else(|| text(s, "gen_ai.request.model")).unwrap_or("unknown");
                let fam = text(s, "gen_ai.provider.name").or_else(|| text(s, "gen_ai.system")).and_then(family);
                rows.push(oo::exec(&run, &event, &request, Some(&parent), ts, "model_call", phase, model, Some(&request)), Some(key));
                let input_t = count(s, &["gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens"]);
                let output_t = count(s, &["gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens"]);
                if input_t.is_some() || output_t.is_some() {
                    rows.push(oo::usage(&run, &request, ts, model, input_t.unwrap_or(0), output_t.unwrap_or(0), fam), Some(key));
                }
            }
            Class::Tool => {
                let name = text(s, "gen_ai.tool.name").unwrap_or(&s.name);
                rows.push(oo::exec(&run, &event, &request, Some(&parent), ts, "tool", phase, name, None), Some(key));
            }
            _ => {
                let method = ["http.request.method", "http.method"].iter().find_map(|k| text(s, k)).unwrap_or("span").to_ascii_lowercase();
                rows.push(oo::step(&run, &request, ts, "exec", &method), Some(key));
            }
        }
        oo::content_rows(&run, &request, ts, &attrs, rows, key);
    }
    rows.push(oo::run_end(&run, last, if errored { "error" } else { "completed" }, calls), None);
    dropped
}
