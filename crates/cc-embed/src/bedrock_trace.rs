//! Bedrock Agents step traces (the `trace` events an `InvokeAgent` caller receives with `enableTrace=true`) mapped to the
//! records format [`crate::ingest::check`] accepts (spec 2026-12-03, rulings 4, 8, 9, 10, 14).
//!
//! The mapping is content free: only ids, model names, token counts and tool names leave it. Prompt and completion text
//! becomes a `content` record only when the workspace content setting allows it, redacted ([`filter_attrs`]); the
//! rationale, observation text, parameters and failure reasons are never read. No cost field is written: the server
//! prices the tokens. Model calls run inside AWS, so every run carries the `observe_only` step.
use crate::observe_only::{self as oo, filter_attrs, ContentPolicy, Rows};
use serde_json::{Map, Value};
use std::collections::HashMap;

/// The largest trace document, in bytes.
pub const MAX_TRACE_BYTES: usize = 1024 * 1024;

/// What one mapping is for.
pub struct MapInput<'a> {
    /// The credential's workspace.
    pub workspace: &'a str,
    /// The Bedrock agent id.
    pub agent_id: &'a str,
    /// The agent session id.
    pub session_id: &'a str,
    /// What the workspace allows to be stored.
    pub content: ContentPolicy,
}

/// The mapped batch.
pub struct MapOutput {
    /// The records, in the format `ingest::check` accepts (a JSON array).
    pub batch: Value,
    /// `(trace_id, span or part id)` of every mapped span, 32 lowercase hex characters each (stable digests).
    pub span_keys: Vec<(String, String)>,
    /// For each record of `batch`, the index into `span_keys` of the span it belongs to (`None`: run level).
    pub record_span: Vec<Option<usize>>,
    /// Elements refused as a whole: `(element index, code)`.
    pub refusals: Vec<(usize, &'static str)>,
    /// Parts of a kind this mapping does not know, counted and not stored.
    pub dropped: u32,
}

enum Kind {
    Model { model: String, tokens: Option<(u64, u64)>, attrs: Map<String, Value> },
    Action(String),
    Kb(String),
    Guardrail(String),
    Failure,
    Other,
}

struct Part {
    id: String,
    ts: u64,
    kind: Kind,
}

/// The model of a Bedrock `foundationModel`: an inference-profile or foundation-model ARN is reduced to its model id
/// (account and region never kept; a geography prefix of a system profile such as `us.` is dropped).
pub fn model_id(raw: &str) -> String {
    let last = raw.rsplit('/').next().unwrap_or(raw);
    let mut m = last;
    for p in ["us-gov.", "us.", "eu.", "apac.", "global.", "au.", "jp."] {
        if let Some(rest) = m.strip_prefix(p) {
            m = rest;
            break;
        }
    }
    oo::model_name(m)
}

fn num(v: Option<&Value>) -> Option<u64> {
    v.and_then(Value::as_u64)
}

/// A timestamp in ms, clamped to the ingest limit (never a reason to reject the batch).
fn ts_of(v: Option<&Value>) -> Option<u64> {
    num(v).map(|t| t.min(crate::ingest::MAX_TS_MS))
}

fn str_of<'a>(v: &'a Value, k: &str) -> Option<&'a str> {
    v.get(k).and_then(Value::as_str)
}

struct Collect {
    parts: Vec<Part>,
    by_id: HashMap<String, usize>,
    dropped: u32,
}

impl Collect {
    fn part(&mut self, id: Option<&str>, ts: u64, fallback: String) -> &mut Part {
        let id = id.filter(|s| !s.is_empty() && s.len() <= 256).map(str::to_string).unwrap_or(fallback);
        let i = *self.by_id.entry(id.clone()).or_insert_with(|| {
            self.parts.push(Part { id, ts, kind: Kind::Other });
            self.parts.len() - 1
        });
        &mut self.parts[i]
    }

    fn model_family(&mut self, t: &Value, ts: u64, ev: usize, fam: &str) {
        let Some(o) = t.as_object() else { return };
        for (k, v) in o {
            let fallback = format!("{ev}.{fam}.{k}");
            match k.as_str() {
                "modelInvocationInput" => {
                    let model = str_of(v, "foundationModel").map(model_id).unwrap_or_else(|| "unknown".into());
                    let mut attrs = Map::new();
                    if let Some(t) = str_of(v, "text") {
                        attrs.insert("gen_ai.prompt".into(), t.into());
                    }
                    let p = self.part(str_of(v, "traceId"), ts, fallback);
                    match &mut p.kind {
                        Kind::Model { model: m, attrs: a, .. } => {
                            if m == "unknown" {
                                *m = model;
                            }
                            a.extend(attrs);
                        }
                        _ => p.kind = Kind::Model { model, tokens: None, attrs },
                    }
                }
                "modelInvocationOutput" => {
                    let u = v.pointer("/metadata/usage");
                    let tokens = (num(u.and_then(|u| u.get("inputTokens"))).unwrap_or(0), num(u.and_then(|u| u.get("outputTokens"))).unwrap_or(0));
                    let mut attrs = Map::new();
                    if let Some(c) = v.pointer("/rawResponse/content").and_then(Value::as_str) {
                        attrs.insert("gen_ai.completion".into(), c.into());
                    }
                    let p = self.part(str_of(v, "traceId"), ts, fallback);
                    match &mut p.kind {
                        Kind::Model { tokens: t, attrs: a, .. } => {
                            *t = Some(tokens);
                            a.extend(attrs);
                        }
                        _ => p.kind = Kind::Model { model: "unknown".into(), tokens: Some(tokens), attrs },
                    }
                }
                "invocationInput" => {
                    let kind = if let Some(a) = v.get("actionGroupInvocationInput") {
                        let group = str_of(a, "actionGroupName").unwrap_or("");
                        let op = str_of(a, "apiPath").or_else(|| str_of(a, "function")).unwrap_or("");
                        (!group.is_empty() && !op.is_empty()).then(|| Kind::Action(format!("{group}.{op}")))
                    } else if let Some(k) = v.get("knowledgeBaseLookupInput") {
                        str_of(k, "knowledgeBaseId").filter(|s| !s.is_empty()).map(|s| Kind::Kb(format!("kb:{s}")))
                    } else {
                        None
                    };
                    match kind {
                        Some(kind) => self.part(str_of(v, "traceId"), ts, fallback).kind = kind,
                        None => self.dropped += 1,
                    }
                }
                // the observation closes a part the input opened; its text is never read
                "observation" | "rationale" => {}
                _ => self.dropped += 1,
            }
        }
    }
}

/// Maps a Bedrock trace to the records format. `trace_json` is the array of trace events, or an object holding it as
/// `trace` (and optionally a default `ts` in ms; each event may carry its own `ts`). Errors (fixed codes): `too_large`,
/// `bad_trace` (not JSON or no event array, too many events), `bad_input` (agent or session id not id-shaped).
pub fn map_trace(trace_json: &str, input: &MapInput) -> Result<MapOutput, &'static str> {
    if trace_json.len() > MAX_TRACE_BYTES {
        return Err("too_large");
    }
    if !crate::ingest::is_id(input.agent_id) || !crate::ingest::is_id(input.session_id) || !crate::ingest::is_id(input.workspace) {
        return Err("bad_input");
    }
    let doc: Value = serde_json::from_str(trace_json).map_err(|_| "bad_trace")?;
    let default_ts = ts_of(doc.get("ts")).unwrap_or(0);
    let events = match &doc {
        Value::Array(a) => a,
        Value::Object(o) => o.get("trace").and_then(Value::as_array).ok_or("bad_trace")?,
        _ => return Err("bad_trace"),
    };
    if events.len() > oo::MAX_SPANS {
        return Err("bad_trace");
    }
    let mut c = Collect { parts: Vec::new(), by_id: HashMap::new(), dropped: 0 };
    let mut refusals = Vec::new();
    let mut failed = false;
    for (i, ev) in events.iter().enumerate() {
        let Some(eo) = ev.as_object() else {
            refusals.push((i, "bad_event"));
            continue;
        };
        let ts = ts_of(eo.get("ts")).unwrap_or(default_ts);
        let t = eo.get("trace").unwrap_or(ev);
        let Some(t) = t.as_object() else {
            refusals.push((i, "bad_event"));
            continue;
        };
        for (k, v) in t {
            match k.as_str() {
                "orchestrationTrace" | "preProcessingTrace" | "postProcessingTrace" | "routingClassifierTrace" => {
                    c.model_family(v, ts, i, k)
                }
                "guardrailTrace" => {
                    let action = str_of(v, "action").unwrap_or("none").to_ascii_lowercase();
                    c.part(str_of(v, "traceId"), ts, format!("{i}.guardrail")).kind = Kind::Guardrail(action);
                }
                "failureTrace" => {
                    failed = true;
                    c.part(str_of(v, "traceId"), ts, format!("{i}.failure")).kind = Kind::Failure;
                }
                "agentId" | "agentAliasId" | "agentVersion" | "sessionId" | "callerChain" | "collaboratorName" | "eventTime" | "ts" => {}
                _ => c.dropped += 1,
            }
        }
    }
    Ok(build(c, failed, refusals, input))
}

fn build(c: Collect, failed: bool, refusals: Vec<(usize, &'static str)>, input: &MapInput) -> MapOutput {
    let ws = input.workspace;
    let base = format!("{}/{}", input.agent_id, input.session_id);
    let run = oo::run_uuid(ws, "bedrock", &base);
    let trace_id = oo::short_hex(&base, 32);
    let agent_exec = oo::request_uuid(ws, "bedrock", &format!("{base}/agent"));
    let first_ts = c.parts.iter().map(|p| p.ts).min().unwrap_or(0);
    let last_ts = c.parts.iter().map(|p| p.ts).max().unwrap_or(0);
    let mut rows = Rows::default();
    rows.push(oo::run_begin(&run, first_ts, "bedrock_agent"), None);
    rows.push(oo::step(&run, &oo::request_uuid(ws, "bedrock", &format!("{base}/source")), first_ts, "observe_only", "imported"), None);
    rows.push(oo::exec(&run, &oo::request_uuid(ws, "bedrock", &format!("{base}/agent/event")), &agent_exec, None, first_ts,
                       "agent", if failed { "failed" } else { "succeeded" }, input.agent_id, None), None);
    let mut calls = 0u64;
    for p in c.parts {
        let key = rows.key(trace_id.clone(), oo::short_hex(&p.id, 32));
        let pid = format!("{base}/{}", p.id);
        let request = oo::request_uuid(ws, "bedrock", &pid);
        let event = oo::request_uuid(ws, "bedrock", &format!("{pid}/exec"));
        let exec = |ty: &str, phase: &str, name: &str, req: Option<&str>| {
            oo::exec(&run, &event, &request, Some(&agent_exec), p.ts, ty, phase, name, req)
        };
        match p.kind {
            Kind::Model { model, tokens, mut attrs } => {
                calls += 1;
                rows.push(exec("model_call", if tokens.is_some() { "succeeded" } else { "incomplete" }, &model, Some(&request)), Some(key));
                if let Some((i, o)) = tokens {
                    rows.push(oo::usage(&run, &request, p.ts, &model, i, o, Some("bedrock")), Some(key));
                }
                filter_attrs(&mut attrs, &input.content);
                oo::content_rows(&run, &request, p.ts, &attrs, &mut rows, key);
            }
            Kind::Action(name) | Kind::Kb(name) => rows.push(exec("tool", "succeeded", &name, None), Some(key)),
            Kind::Guardrail(action) => rows.push(oo::step(&run, &request, p.ts, "aws_guardrail", &action), Some(key)),
            Kind::Failure => rows.push(exec("custom", "failed", "failure", None), Some(key)),
            Kind::Other => {}
        }
    }
    rows.push(oo::run_end(&run, last_ts, if failed { "error" } else { "completed" }, calls), None);
    MapOutput { batch: Value::Array(rows.rows), span_keys: rows.keys, record_span: rows.row_span, refusals, dropped: c.dropped }
}

