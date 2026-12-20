//! OTLP/HTTP JSON spans to execution-trace steps (`cc_trace_steps` columns), for the span SDK and any OpenTelemetry
//! exporter that wants its non-LLM steps in the trace viewer.
//!
//! A span with a `gen_ai.*` attribute becomes an `llm_ext` step (input tokens in `tokens_before` and `tokens_after`), any other span an `app` step. Ids derive from the workspace and the trace and span ids (UUIDv5),
//! so a replay maps to the same rows and one workspace never shares a request id with another. Privacy: content
//! attributes (prompts, completions, messages, tool arguments and results, SQL, bodies, exception text) are always
//! dropped. When the workspace does not store content only an allowlist of attributes is kept ([`is_allowed_key`]:
//! model, usage, finish reason, operation and system names, the error type and the SDK's own non-argument `app.*`
//! keys); everything else (`traceloop.entity.*`, URLs, user and header fields, unknown keys) is dropped and counted.
//! When it does, `app.arg.*` (opt-in argument capture of the SDK) is kept except arguments named like a credential, and
//! every other non-content attribute is kept. Every kept value is a bounded scalar. Errors are fixed codes; they never
//! carry input text. Each row carries its start time (`detail.start_unix_nano`): the order of a trace is
//! `(start, span id)` ([`step_order`]), so spans of one trace exported in several bodies keep it; `seq` is the rank
//! inside one body only (it is a SMALLINT, too small for a time).
use serde::Serialize;
use serde_json::{json, Map, Value};
use uuid::Uuid;

/// The most request body bytes one call accepts.
pub const MAX_BODY_BYTES: usize = 1024 * 1024;
/// The most spans one call accepts (a body with more is refused whole).
pub const MAX_SPANS: usize = 512;
const MAX_ATTRS: usize = 32;
const MAX_VALUE_CHARS: usize = 200;
const MAX_NAME_CHARS: usize = 120;

/// The UUIDv5 namespace of the ids this module derives (a constant: a change would orphan every stored row).
pub const SPAN_NS: Uuid = Uuid::from_u128(0x6f1c0a52_3b7e_5c1d_9a42_0d8e7b3c4f10);

/// One trace step, shaped as the columns of `cc_trace_steps`.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct StepRow {
    /// The trace's request id (UUIDv5 over the workspace and the OTLP trace id).
    pub request_id: String,
    /// The span's id (UUIDv5 over the workspace, trace id and span id).
    pub span_id: String,
    /// Order within the trace, by start time, from 1.
    pub seq: i16,
    /// `app` or `llm_ext`.
    pub component: String,
    /// `applied` or `error`.
    pub action: String,
    /// The span name (bounded) and, for an error, the exception type.
    pub decision: String,
    /// `gen_ai.usage.input_tokens` (or `prompt_tokens`).
    pub tokens_before: i32,
    /// Equal to `tokens_before`: an external call is not compression, so no saving is ever read from it (the output
    /// token count stays in `detail.attrs`).
    pub tokens_after: i32,
    /// End minus start, milliseconds.
    pub duration_ms: f64,
    /// Scrubbed attributes and the span's OTLP ids, as a JSON object.
    pub detail: Value,
    /// OTLP trace id (32 hex), the span-claim key with `otlp_span_id`.
    pub otlp_trace_id: String,
    /// OTLP span id (16 hex).
    pub otlp_span_id: String,
}

/// Mapped rows and how many spans were refused for a bad id.
#[derive(Debug, Clone, PartialEq)]
pub struct Mapped {
    /// The rows, in trace then step order.
    pub rows: Vec<StepRow>,
    /// Spans with an invalid trace or span id.
    pub rejected: u32,
}

fn hex_id(v: Option<&Value>, len: usize) -> Option<String> {
    let s = v?.as_str()?;
    let ok = s.len() == len && s.bytes().all(|b| b.is_ascii_hexdigit()) && s.bytes().any(|b| b != b'0');
    ok.then(|| s.to_ascii_lowercase())
}

fn nanos(v: Option<&Value>) -> u64 {
    match v {
        Some(Value::Number(n)) => n.as_u64().unwrap_or(0),
        Some(Value::String(s)) => s.parse().unwrap_or(0),
        _ => 0,
    }
}

/// Whether an attribute key carries content or a credential: dropped whatever the workspace's content setting.
pub fn is_content_key(key: &str) -> bool {
    let k = key.to_ascii_lowercase();
    const PARTS: [&str; 20] = [
        "prompt", "completion", "messages", "content", "arguments", "input.value", "output.value", "db.statement",
        "db.query", "request.body", "response.body", "exception.message", "exception.stacktrace", "system_instructions",
        "tool.call.result", "password", "secret", "api_key", "authorization", "cookie",
    ];
    PARTS.iter().any(|p| k.contains(p))
}

/// The attributes kept when the workspace does not store content: names of the model, usage counts, finish reason,
/// operation and provider, the error type, and the SDK's own `app.*` keys that are not arguments.
pub fn is_allowed_key(key: &str) -> bool {
    let k = key.to_ascii_lowercase();
    if is_content_key(&k) {
        return false;
    }
    matches!(
        k.as_str(),
        "gen_ai.system" | "gen_ai.provider.name" | "gen_ai.operation.name" | "gen_ai.request.model" | "gen_ai.response.model"
            | "gen_ai.response.finish_reason" | "gen_ai.response.finish_reasons" | "error.type"
    ) || k.starts_with("gen_ai.usage.")
        || (k.starts_with("app.") && !k.starts_with("app.arg."))
}

/// Whether an `app.arg.<name>` attribute is named like a credential: never kept, whatever the content setting.
fn is_credential_arg(key: &str) -> bool {
    let k = key.to_ascii_lowercase();
    ["password", "passwd", "api_key", "apikey", "token", "secret", "authorization", "credential", "cookie"].iter().any(|p| k.contains(p))
}

/// The order of a trace's steps: start time, then span id. Rows exported in different bodies sort by this.
pub fn step_order(r: &StepRow) -> (u64, &str) {
    let start = r.detail.get("start_unix_nano").and_then(Value::as_str).and_then(|s| s.parse().ok()).unwrap_or(0);
    (start, r.otlp_span_id.as_str())
}

fn scalar(v: &Value) -> Option<Value> {
    let o = v.as_object()?;
    if let Some(s) = o.get("stringValue").and_then(Value::as_str) {
        return Some(Value::String(s.chars().take(MAX_VALUE_CHARS).collect()));
    }
    if let Some(b) = o.get("boolValue").and_then(Value::as_bool) {
        return Some(Value::Bool(b));
    }
    if let Some(i) = o.get("intValue") {
        let n = match i {
            Value::Number(n) => n.as_i64(),
            Value::String(s) => s.parse::<i64>().ok(),
            _ => None,
        };
        return n.map(|n| Value::Number(n.into()));
    }
    if let Some(d) = o.get("doubleValue") {
        let f = match d {
            Value::Number(n) => n.as_f64(),
            Value::String(s) => s.parse().ok(),
            _ => None,
        };
        return f.and_then(serde_json::Number::from_f64).map(Value::Number);
    }
    None // arrays, maps and bytes are never kept
}

fn attrs_of(span: &Value, store_content: bool) -> (Map<String, Value>, u32) {
    let mut out = Map::new();
    let mut dropped = 0u32;
    for kv in span.get("attributes").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default() {
        let Some(key) = kv.get("key").and_then(Value::as_str).filter(|k| !k.is_empty()) else { continue };
        let arg = key.starts_with("app.arg.");
        let keep = if !store_content {
            is_allowed_key(key)
        } else if arg {
            !is_credential_arg(key)
        } else {
            !is_content_key(key)
        };
        let val = if keep { kv.get("value").and_then(scalar) } else { None };
        match val {
            Some(v) if out.len() < MAX_ATTRS || out.contains_key(key) => {
                out.insert(key.chars().take(100).collect(), v);
            }
            _ => dropped = dropped.saturating_add(1),
        }
    }
    (out, dropped)
}

fn count(attrs: &Map<String, Value>, keys: &[&str]) -> i32 {
    keys.iter()
        .find_map(|k| attrs.get(*k).and_then(Value::as_i64))
        .map(|n| n.clamp(0, i32::MAX as i64) as i32)
        .unwrap_or(0)
}

fn is_error(span: &Value) -> bool {
    match span.pointer("/status/code") {
        Some(Value::Number(n)) => n.as_i64() == Some(2),
        Some(Value::String(s)) => s == "STATUS_CODE_ERROR" || s == "2",
        _ => false,
    }
}

fn exception_type(span: &Value) -> Option<String> {
    for ev in span.get("events").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default() {
        if ev.get("name").and_then(Value::as_str) != Some("exception") {
            continue;
        }
        for kv in ev.get("attributes").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default() {
            if kv.get("key").and_then(Value::as_str) == Some("exception.type") {
                if let Some(Value::String(s)) = kv.get("value").and_then(scalar) {
                    return Some(s.chars().take(80).collect());
                }
            }
        }
    }
    None
}

/// The request id of one trace in one workspace.
pub fn request_id(workspace: &str, trace_id: &str) -> String {
    Uuid::new_v5(&SPAN_NS, format!("ws:{workspace}/otlp-steps/{trace_id}").as_bytes()).to_string()
}

/// The span id of one span in one workspace.
pub fn span_uuid(workspace: &str, trace_id: &str, span_id: &str) -> String {
    Uuid::new_v5(&SPAN_NS, format!("ws:{workspace}/otlp-steps/{trace_id}/{span_id}").as_bytes()).to_string()
}

/// Maps an OTLP/HTTP JSON `ExportTraceServiceRequest` to trace steps. Err is a fixed code: `bad_body` (not an OTLP
/// traces document) or `too_many_spans` (more than [`MAX_SPANS`]). A span with an invalid id is counted in
/// `rejected`, not an error.
pub fn map_otlp(v: &Value, workspace: &str, store_content: bool) -> Result<Mapped, String> {
    let resources = v.get("resourceSpans").and_then(Value::as_array).ok_or("bad_body")?;
    let mut spans: Vec<(&Value, String)> = Vec::new(); // (span, service)
    for rs in resources {
        let service = rs
            .pointer("/resource/attributes")
            .and_then(Value::as_array)
            .and_then(|a| a.iter().find(|kv| kv.get("key").and_then(Value::as_str) == Some("service.name")))
            .and_then(|kv| kv.get("value").and_then(scalar))
            .and_then(|v| v.as_str().map(|s| s.chars().take(80).collect::<String>()))
            .unwrap_or_default();
        for ss in rs.get("scopeSpans").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default() {
            for s in ss.get("spans").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default() {
                if spans.len() >= MAX_SPANS {
                    return Err("too_many_spans".into());
                }
                spans.push((s, service.clone()));
            }
        }
    }
    let mut rejected = 0u32;
    // (trace, start_ns, span hex, row) so a trace's rows can be numbered by start time
    let mut staged: Vec<(String, u64, String, StepRow)> = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for (s, service) in spans {
        let (Some(tid), Some(sid)) = (hex_id(s.get("traceId"), 32), hex_id(s.get("spanId"), 16)) else {
            rejected += 1;
            continue;
        };
        if !seen.insert((tid.clone(), sid.clone())) {
            continue; // a span id repeated inside one body is mapped once
        }
        let start = nanos(s.get("startTimeUnixNano"));
        let end = nanos(s.get("endTimeUnixNano")).max(start);
        let (attrs, attrs_dropped) = attrs_of(s, store_content);
        let llm = s
            .get("attributes")
            .and_then(Value::as_array)
            .is_some_and(|a| a.iter().any(|kv| kv.get("key").and_then(Value::as_str).is_some_and(|k| k.starts_with("gen_ai."))));
        let error = is_error(s);
        let name: String = s.get("name").and_then(Value::as_str).unwrap_or("span").chars().take(MAX_NAME_CHARS).collect();
        let decision = match (error, exception_type(s)) {
            (true, Some(t)) => format!("{name} (error: {t})"),
            (true, None) => format!("{name} (error)"),
            _ => name,
        };
        let parent = hex_id(s.get("parentSpanId"), 16);
        let tokens_in = count(&attrs, &["gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens"]);
        let mut detail = json!({
            "source": "otlp", "trace_id": tid, "span_id": sid, "service": service, "start_unix_nano": start.to_string(),
            "attrs": Value::Object(attrs.clone()), "attrs_dropped": attrs_dropped,
        });
        if let Some(p) = parent {
            detail["parent_span_id"] = Value::String(p);
        }
        let row = StepRow {
            request_id: request_id(workspace, &tid),
            span_id: span_uuid(workspace, &tid, &sid),
            seq: 0,
            component: if llm { "llm_ext" } else { "app" }.into(),
            action: if error { "error" } else { "applied" }.into(),
            decision,
            tokens_before: tokens_in,
            tokens_after: tokens_in,
            duration_ms: ((end - start) as f64 / 1_000_000.0 * 1000.0).round() / 1000.0,
            detail,
            otlp_trace_id: tid.clone(),
            otlp_span_id: sid.clone(),
        };
        staged.push((tid, start, sid, row));
    }
    staged.sort_by(|a, b| (&a.0, a.1, &a.2).cmp(&(&b.0, b.1, &b.2)));
    let mut rows = Vec::with_capacity(staged.len());
    let mut last: Option<String> = None;
    let mut n = 0i16;
    for (tid, _, _, mut row) in staged {
        if last.as_deref() != Some(tid.as_str()) {
            n = 0;
            last = Some(tid);
        }
        n += 1;
        row.seq = n;
        rows.push(row);
    }
    Ok(Mapped { rows, rejected })
}

/// The body-level entry: size cap, JSON parse, mapping. Answers `{"rows", "rejected"}` or `{"error": code}`, the
/// codes being `too_large`, `bad_json`, `bad_body`, `too_many_spans`. Never raises.
pub fn map_body_json(workspace: &str, body: &[u8], store_content: bool) -> String {
    let out = if body.len() > MAX_BODY_BYTES {
        json!({"error": "too_large"})
    } else {
        match serde_json::from_slice::<Value>(body) {
            Err(_) => json!({"error": "bad_json"}),
            Ok(v) => match map_otlp(&v, workspace, store_content) {
                Ok(m) => json!({"rows": m.rows, "rejected": m.rejected}),
                Err(code) => json!({"error": code}),
            },
        }
    };
    out.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    const T: &str = "0af7651916cd43dd8448eb211c80319c";

    fn attr(k: &str, v: Value) -> Value {
        json!({"key": k, "value": v})
    }

    fn doc(spans: Vec<Value>) -> Value {
        json!({"resourceSpans": [{"resource": {"attributes": [attr("service.name", json!({"stringValue": "svc"}))]},
                                  "scopeSpans": [{"spans": spans}]}]})
    }

    fn span(id: &str, parent: Option<&str>, name: &str, start: u64, end: u64, attrs: Vec<Value>) -> Value {
        let mut s = json!({"traceId": T, "spanId": id, "name": name, "startTimeUnixNano": start.to_string(),
                           "endTimeUnixNano": end.to_string(), "attributes": attrs});
        if let Some(p) = parent {
            s["parentSpanId"] = json!(p);
        }
        s
    }

    #[test]
    fn genai_span_maps_to_llm_ext_with_tokens() {
        let d = doc(vec![span("00f067aa0ba902b7", None, "chat", 1_000_000_000, 1_250_000_000, vec![
            attr("gen_ai.usage.input_tokens", json!({"intValue": "120"})),
            attr("gen_ai.usage.output_tokens", json!({"intValue": 30})),
            attr("gen_ai.request.model", json!({"stringValue": "m1"})),
        ])]);
        let m = map_otlp(&d, "w1", false).unwrap();
        let r = &m.rows[0];
        assert_eq!((r.component.as_str(), r.action.as_str()), ("llm_ext", "applied"));
        assert_eq!((r.tokens_before, r.tokens_after), (120, 120));
        assert_eq!(r.detail["attrs"]["gen_ai.usage.output_tokens"], 30);
        assert_eq!(r.duration_ms, 250.0);
        assert_eq!(r.detail["attrs"]["gen_ai.request.model"], "m1");
    }

    #[test]
    fn plain_span_is_app_and_error_status_sets_action() {
        let mut s = span("00f067aa0ba902b7", None, "load", 1, 2_000_001, vec![]);
        s["status"] = json!({"code": 2});
        s["events"] = json!([{"name": "exception", "attributes": [
            attr("exception.type", json!({"stringValue": "ValueError"})),
            attr("exception.message", json!({"stringValue": "SECRET_MARKER"}))]}]);
        let m = map_otlp(&doc(vec![s]), "w1", true).unwrap();
        assert_eq!((m.rows[0].component.as_str(), m.rows[0].action.as_str()), ("app", "error"));
        assert_eq!(m.rows[0].decision, "load (error: ValueError)");
        assert!(!m.rows[0].detail.to_string().contains("SECRET_MARKER"));
    }

    #[test]
    fn trace_id_maps_via_uuid5_constant() {
        let d = doc(vec![span("00f067aa0ba902b7", None, "a", 1, 2, vec![])]);
        let m = map_otlp(&d, "w1", false).unwrap();
        let want = Uuid::new_v5(&SPAN_NS, format!("ws:w1/otlp-steps/{T}").as_bytes()).to_string();
        assert_eq!(m.rows[0].request_id, want);
        assert_eq!(SPAN_NS.to_string(), "6f1c0a52-3b7e-5c1d-9a42-0d8e7b3c4f10");
        // the same trace in another workspace is another request
        assert_ne!(map_otlp(&d, "w2", false).unwrap().rows[0].request_id, want);
        assert_eq!(map_otlp(&d, "w1", false).unwrap(), m);
    }

    #[test]
    fn parent_and_seq_by_start_time() {
        let d = doc(vec![
            span("0000000000000002", Some("0000000000000001"), "inner", 20, 30, vec![]),
            span("0000000000000001", None, "outer", 10, 40, vec![]),
        ]);
        let m = map_otlp(&d, "w", false).unwrap();
        assert_eq!(m.rows[0].decision, "outer");
        assert_eq!((m.rows[0].seq, m.rows[1].seq), (1, 2));
        assert_eq!(m.rows[1].detail["parent_span_id"], "0000000000000001");
    }

    #[test]
    fn content_attributes_are_dropped_and_args_follow_the_content_tier() {
        let attrs = || vec![
            attr("gen_ai.prompt.0.content", json!({"stringValue": "SECRET_MARKER"})),
            attr("gen_ai.completion", json!({"stringValue": "SECRET_MARKER"})),
            attr("db.statement", json!({"stringValue": "SELECT SECRET_MARKER"})),
            attr("app.arg.x", json!({"stringValue": "SECRET_MARKER"})),
            attr("gen_ai.system", json!({"stringValue": "anthropic"})),
            attr("list", json!({"arrayValue": {"values": []}})),
        ];
        let off = map_otlp(&doc(vec![span("00f067aa0ba902b7", None, "a", 1, 2, attrs())]), "w", false).unwrap();
        let text = off.rows[0].detail.to_string();
        assert!(!text.contains("SECRET_MARKER") && text.contains("gen_ai.system"), "{text}");
        let on = map_otlp(&doc(vec![span("00f067aa0ba902b7", None, "a", 1, 2, attrs())]), "w", true).unwrap();
        let text = on.rows[0].detail.to_string();
        assert!(text.contains("app.arg.x") && !text.contains("db.statement") && !text.contains("completion"), "{text}");
    }

    #[test]
    fn with_content_off_only_the_allowlist_is_kept() {
        let attrs = vec![
            attr("gen_ai.system", json!({"stringValue": "anthropic"})),
            attr("gen_ai.request.model", json!({"stringValue": "m1"})),
            attr("gen_ai.response.model", json!({"stringValue": "m1-2"})),
            attr("gen_ai.operation.name", json!({"stringValue": "chat"})),
            attr("gen_ai.response.finish_reason", json!({"stringValue": "stop"})),
            attr("gen_ai.usage.input_tokens", json!({"intValue": 5})),
            attr("gen_ai.usage.output_tokens", json!({"intValue": 6})),
            attr("error.type", json!({"stringValue": "Timeout"})),
            attr("app.step.kind", json!({"stringValue": "retrieve"})),
            attr("app.arg.q", json!({"stringValue": "ARG_MARKER"})),
            attr("traceloop.entity.input", json!({"stringValue": "ENTITY_MARKER"})),
            attr("traceloop.entity.output", json!({"stringValue": "ENTITY_MARKER"})),
            attr("url.full", json!({"stringValue": "https://x.example/p?email=ENTITY_MARKER"})),
            attr("http.url", json!({"stringValue": "https://x.example/p?email=ENTITY_MARKER"})),
            attr("user.email", json!({"stringValue": "ENTITY_MARKER"})),
            attr("enduser.id", json!({"stringValue": "ENTITY_MARKER"})),
            attr("http.request.header.x", json!({"stringValue": "ENTITY_MARKER"})),
            attr("http.method", json!({"stringValue": "GET"})),
            attr("anything.else", json!({"stringValue": "ENTITY_MARKER"})),
            attr("gen_ai.request.seed_text", json!({"stringValue": "ENTITY_MARKER"})),
        ];
        let off = map_otlp(&doc(vec![span("00f067aa0ba902b7", None, "a", 1, 2, attrs.clone())]), "w", false).unwrap();
        let kept = off.rows[0].detail["attrs"].as_object().unwrap();
        let mut keys: Vec<&str> = kept.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(keys, vec![
            "app.step.kind", "error.type", "gen_ai.operation.name", "gen_ai.request.model", "gen_ai.response.finish_reason",
            "gen_ai.response.model", "gen_ai.system", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
        ]);
        assert!(!off.rows[0].detail.to_string().contains("MARKER"));
        // the dropped ones are counted, not silently lost
        assert_eq!(off.rows[0].detail["attrs_dropped"], 11);
        // with content on the denylist applies again, so unknown benign keys are kept
        let on = map_otlp(&doc(vec![span("00f067aa0ba902b7", None, "a", 1, 2, attrs)]), "w", true).unwrap();
        let t = on.rows[0].detail.to_string();
        assert!(t.contains("anything.else") && t.contains("http.method") && t.contains("app.arg.q"), "{t}");
    }

    #[test]
    fn credential_named_args_are_dropped_even_when_content_is_stored() {
        let attrs = vec![
            attr("app.arg.query", json!({"stringValue": "fine"})),
            attr("app.arg.password", json!({"stringValue": "PW_MARKER"})),
            attr("app.arg.API_KEY", json!({"stringValue": "PW_MARKER"})),
            attr("app.arg.access_token", json!({"stringValue": "PW_MARKER"})),
            attr("app.arg.client_secret", json!({"stringValue": "PW_MARKER"})),
            attr("app.arg.authorization", json!({"stringValue": "PW_MARKER"})),
        ];
        let on = map_otlp(&doc(vec![span("00f067aa0ba902b7", None, "a", 1, 2, attrs)]), "w", true).unwrap();
        let t = on.rows[0].detail.to_string();
        assert!(t.contains("app.arg.query") && !t.contains("PW_MARKER"), "{t}");
        assert_eq!(on.rows[0].detail["attrs_dropped"], 5);
    }

    #[test]
    fn steps_split_across_bodies_keep_their_order_by_start_time_then_span_id() {
        // body 1: the child (flushed first); body 2: the parent that started earlier, plus a tie on start time
        let b1 = doc(vec![span("0000000000000002", Some("0000000000000001"), "child", 20, 30, vec![])]);
        let b2 = doc(vec![
            span("0000000000000001", None, "parent", 10, 40, vec![]),
            span("0000000000000004", Some("0000000000000001"), "tie-b", 20, 25, vec![]),
        ]);
        let mut all: Vec<StepRow> = map_otlp(&b1, "w", false).unwrap().rows;
        all.extend(map_otlp(&b2, "w", false).unwrap().rows);
        all.sort_by(|a, b| step_order(a).cmp(&step_order(b)));
        let names: Vec<&str> = all.iter().map(|r| r.decision.as_str()).collect();
        assert_eq!(names, vec!["parent", "child", "tie-b"]);
        // every row of one trace shares the request id, and the start is carried in the row
        assert!(all.iter().all(|r| r.request_id == all[0].request_id));
        assert_eq!(all[0].detail["start_unix_nano"], "10");
        // seq is a start-time rank inside a body and never restarts a trace's order backwards within it
        let two = map_otlp(&b2, "w", false).unwrap().rows;
        assert_eq!((two[0].seq, two[1].seq), (1, 2));
    }

    #[test]
    fn bad_ids_are_rejected_and_caps_refuse_whole() {
        let bad = json!({"traceId": "zz", "spanId": "00f067aa0ba902b7", "name": "x"});
        let m = map_otlp(&doc(vec![bad]), "w", false).unwrap();
        assert_eq!((m.rows.len(), m.rejected), (0, 1));
        let many: Vec<Value> = (0..=MAX_SPANS).map(|i| span(&format!("{:016x}", i + 1), None, "s", 1, 2, vec![])).collect();
        assert_eq!(map_otlp(&doc(many), "w", false).unwrap_err(), "too_many_spans");
        assert_eq!(map_otlp(&json!({"x": 1}), "w", false).unwrap_err(), "bad_body");
    }

    #[test]
    fn body_entry_has_fixed_error_codes() {
        let big = vec![b' '; MAX_BODY_BYTES + 1];
        assert!(map_body_json("w", &big, false).contains("too_large"));
        assert!(map_body_json("w", b"{nope SECRET_MARKER", false).contains("bad_json"));
        assert!(!map_body_json("w", b"{nope SECRET_MARKER", false).contains("SECRET_MARKER"));
    }
}
