//! Export records: what one finished request, or one batch of guard firings, contributes to OpenTelemetry, after
//! the export guard. Hosts map them onto their SDK; these records are exactly what can leave. Levels decide
//! volume (the spec's "Levels" table); the guard decides sensitivity.
use crate::catalog::OBSERVE_COMPONENTS;
use crate::guard::{bounded_tool, ExportGuard, Scope};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// One trace step (a cc_trace_steps row).
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Step {
    /// Component id.
    pub component: String,
    /// Action.
    pub action: String,
    /// Decision text (read for the upstream status only; never exported).
    pub decision: String,
    /// Exception type of an `error` step, from its detail (the host extracts it).
    pub error_type: Option<String>,
    /// Pieces with secret-looking content (secret_guard steps).
    pub secret_items: Option<i64>,
    /// Tokens before.
    pub tokens_before: i64,
    /// Tokens after.
    pub tokens_after: i64,
    /// Duration, ms.
    pub duration_ms: f64,
}

/// Provider usage of the request.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Usage {
    /// Uncached input tokens.
    pub input_tokens: i64,
    /// Output tokens.
    pub output_tokens: i64,
    /// Cache read tokens.
    pub cache_read_tokens: i64,
    /// Cache write tokens.
    pub cache_write_tokens: i64,
}

/// One tool decision of the request.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Decision {
    /// Raw tool name (bounded before export).
    pub tool: String,
    /// Bash command class or "".
    pub command_class: String,
    /// Outcome.
    pub outcome: String,
    /// Interrupted turn.
    pub interrupted: bool,
    /// Gap, ms.
    pub gap_ms: Option<i64>,
    /// Client version.
    pub client_version: String,
}

/// A finished request, as the host reads it from its trace.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct RequestFacts {
    /// Client id.
    pub client: String,
    /// Provider.
    pub provider: String,
    /// Model.
    pub model: String,
    /// Arrival, epoch seconds.
    pub started_at: f64,
    /// Timing marks: ms since arrival per mark (send, headers, first_byte, last_byte, done).
    pub marks: BTreeMap<String, f64>,
    /// Streamed response.
    pub streamed: Option<bool>,
    /// Run id.
    pub run_id: Option<String>,
    /// Request id.
    pub request_id: Option<String>,
    /// Conversation key.
    pub conversation_id: Option<String>,
    /// Turn number.
    pub turn_seq: Option<i64>,
    /// Trace steps.
    pub steps: Vec<Step>,
    /// Usage, when the response reported it.
    pub usage: Option<Usage>,
    /// Cost in USD (the host's cost_of).
    pub cost_usd: Option<f64>,
    /// Tokens CC removed.
    pub tokens_saved: i64,
    /// Tool decisions.
    pub decisions: Vec<Decision>,
    /// The model that answered, when the provider reported one.
    pub response_model: Option<String>,
    /// Why the response ended (the semantic-convention words), when reported.
    pub finish_reason: Option<String>,
}

/// A span.
#[derive(Debug, Clone, Serialize)]
pub struct SpanData {
    /// Name.
    pub name: String,
    /// client | internal.
    pub kind: &'static str,
    /// Start, ns.
    pub start_ns: i64,
    /// End, ns.
    pub end_ns: i64,
    /// Attributes (filtered).
    pub attrs: Map<String, Value>,
    /// Status ERROR.
    pub error: bool,
    /// Events: name, ts_ns, attrs.
    pub events: Vec<(String, i64, Map<String, Value>)>,
    /// Child spans.
    pub children: Vec<SpanData>,
}

/// A metric point.
#[derive(Debug, Clone, Serialize)]
pub struct MetricPoint {
    /// Metric name.
    pub name: &'static str,
    /// Value.
    pub value: f64,
    /// Attributes (filtered).
    pub attrs: Map<String, Value>,
}

/// A log record.
#[derive(Debug, Clone, Serialize)]
pub struct LogData {
    /// `event.name`.
    pub event: &'static str,
    /// ERROR | WARN | INFO | DEBUG.
    pub severity: &'static str,
    /// Timestamp, ns.
    pub ts_ns: i64,
    /// Attributes (filtered).
    pub attrs: Map<String, Value>,
}

/// Records of one request or one batch of firings.
#[derive(Debug, Clone, Default, Serialize)]
pub struct Records {
    /// Spans.
    pub spans: Vec<SpanData>,
    /// Metric points.
    pub metrics: Vec<MetricPoint>,
    /// Log records.
    pub logs: Vec<LogData>,
}

fn severity(level: &str) -> &'static str {
    match level {
        "error" => "ERROR",
        "warn" => "WARN",
        "info" => "INFO",
        _ => "DEBUG",
    }
}

fn obj(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// Upstream HTTP status from the `forward` step's decision (`HTTP 200 ...`).
pub fn http_status(steps: &[Step]) -> Option<i64> {
    steps.iter().filter(|s| s.component == "forward").find_map(|s| {
        let rest = s.decision.strip_prefix("HTTP ")?;
        let code = rest.get(..3)?;
        code.parse().ok()
    })
}

/// The request outcome: blocked > error (or upstream >= 500) > warned > ok. Observe-only components
/// ([`OBSERVE_COMPONENTS`]: a user refusing a tool) never change it.
pub fn request_outcome(steps: &[Step], status: Option<i64>) -> &'static str {
    let has = |a: &str| steps.iter().any(|s| s.action == a && !OBSERVE_COMPONENTS.contains(&s.component.as_str()));
    if has("blocked") {
        "blocked"
    } else if has("error") || status.unwrap_or(0) >= 500 {
        "error"
    } else if has("warned") {
        "warned"
    } else {
        "ok"
    }
}

fn outcome_rank(o: &str) -> Option<u8> {
    match o {
        "rejected_user" | "denied_rule" | "denied_hook" => Some(0),
        "interrupted" => Some(1),
        "failed" => Some(2),
        "approved" => Some(3),
        _ => None,
    }
}

/// The most significant outcome of a request's decisions (refusals first).
pub fn strongest_outcome(ds: &[Decision]) -> Option<String> {
    ds.iter().filter_map(|d| outcome_rank(&d.outcome).map(|r| (r, d.outcome.clone()))).min_by_key(|p| p.0).map(|p| p.1)
}

const TOKEN_TYPES: [&str; 4] = ["input", "output", "cache_read", "cache_write"];

fn tokens(u: &Usage) -> [i64; 4] {
    [u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens].map(|t| t.max(0))
}

fn push_dropped(g: &ExportGuard, out: &mut Records) {
    for (signal, name, reason, n) in g.take_dropped() {
        let attrs = g.filter("metric_attr", &obj(json!({"cc.signal": signal, "cc.field": name, "cc.reason": reason})));
        out.metrics.push(MetricPoint { name: "cc.otel.dropped", value: n as f64, attrs });
    }
}

/// What a host returns when a builder panicked: no records, only the drop counts (this panic counted against
/// `signal` as [`crate::catalog::RECORDS_FIELD`] / `panic`, plus whatever the guard had counted before).
pub fn panicked(g: &ExportGuard, signal: &str) -> Records {
    g.count_panic(signal);
    let mut out = Records::default();
    push_dropped(g, &mut out);
    out
}

/// Who a batch of records belongs to, for the workspace's telemetry schema profile (`cc.client` comes from the
/// facts; no scope = the installation floor only, exactly [`ExportGuard::filter`]).
#[derive(Debug, Clone, Copy)]
pub struct RecordScope<'a> {
    /// Workspace id.
    pub workspace: &'a str,
    /// Principal id, for user overrides.
    pub user: Option<&'a str>,
    /// Record time, Unix ms.
    pub at_ms: u64,
}

/// `signal` attrs filtered under `scope` (and `client`), or by the plain guard filter without a scope.
fn scoped(g: &ExportGuard, scope: Option<&RecordScope>, client: Option<&str>, signal: &str, attrs: &Map<String, Value>) -> Map<String, Value> {
    match scope {
        Some(s) => g.filter_for(signal, attrs, &Scope { workspace: s.workspace, client, user: s.user, at_ms: s.at_ms }),
        None => g.filter(signal, attrs),
    }
}

/// The records of one finished request.
pub fn build_request(g: &ExportGuard, f: &RequestFacts) -> Records {
    build_request_for(g, f, None)
}

/// [`build_request`] under the telemetry schema profile of `scope.workspace` (its client is the request's client).
pub fn build_request_for(g: &ExportGuard, f: &RequestFacts, scope: Option<&RecordScope>) -> Records {
    let mut out = Records::default();
    let client = if f.client.is_empty() { "unknown" } else { &f.client };
    let flt = |signal: &str, attrs: &Map<String, Value>| scoped(g, scope, Some(client), signal, attrs);
    let provider = if f.provider.is_empty() { "generic" } else { &f.provider };
    let model = if f.model.is_empty() { Value::Null } else { Value::from(f.model.clone()) };
    let start_ns = (f.started_at * 1e9) as i64;
    let last = f.marks.get("done").copied().unwrap_or_else(|| f.marks.values().copied().fold(0.0, f64::max));
    let end_ns = start_ns + (last * 1e6) as i64;
    let status = http_status(&f.steps);
    let outcome = request_outcome(&f.steps, status);
    let tok = f.usage.as_ref().map(tokens);
    let ids = json!({"cc.run.id": f.run_id, "cc.request.id": f.request_id,
                     "gen_ai.conversation.id": f.conversation_id.clone().filter(|c| !c.is_empty())});

    // metrics: every level
    let common = flt("metric_attr", &obj(json!({"cc.client": client, "gen_ai.provider.name": provider,
                                                      "gen_ai.request.model": model})));
    let metric = |out: &mut Records, name: &'static str, value: f64, extra: Value| {
        let mut attrs = common.clone();
        attrs.extend(flt("metric_attr", &obj(extra)));
        out.metrics.push(MetricPoint { name, value, attrs });
    };
    metric(&mut out, "cc.requests", 1.0, json!({"cc.outcome": outcome}));
    if let Some(t) = tok {
        for (i, ty) in TOKEN_TYPES.iter().enumerate() {
            metric(&mut out, "gen_ai.client.token.usage", t[i] as f64,
                   json!({"gen_ai.operation.name": "chat", "gen_ai.token.type": ty}));
        }
        if let Some(c) = f.cost_usd {
            metric(&mut out, "cc.cost.usd", c, json!({}));
        }
    }
    if f.tokens_saved > 0 {
        metric(&mut out, "cc.compression.tokens_saved", f.tokens_saved as f64, json!({}));
    }
    if let Some(done) = f.marks.get("done") {
        metric(&mut out, "gen_ai.client.operation.duration", done / 1000.0, json!({"gen_ai.operation.name": "chat"}));
    }
    if let Some(send) = f.marks.get("send") {
        metric(&mut out, "cc.proxy.overhead", *send, json!({}));
    }
    for s in &f.steps {
        metric(&mut out, "cc.component.actions", 1.0, json!({"cc.component": s.component, "cc.action": s.action}));
    }
    for d in &f.decisions {
        let cls = if d.command_class.is_empty() { Value::Null } else { Value::from(d.command_class.clone()) };
        metric(&mut out, "cc.tool.decisions", 1.0,
               json!({"cc.tool": bounded_tool(&d.tool), "cc.command_class": cls, "cc.tool.outcome": d.outcome}));
    }
    if let Some(gap) = f.decisions.iter().find_map(|d| d.gap_ms) {
        // one value per request: its decisions share one wait
        metric(&mut out, "cc.tool.decision_gap", gap as f64, json!({"cc.tool.outcome": strongest_outcome(&f.decisions)}));
    }

    // traces: warn (flagged requests only), info (every request), debug (+ children and step events)
    if g.allows_level("info") || (g.allows_level("warn") && outcome != "ok") {
        let mut a = json!({
            "gen_ai.operation.name": "chat", "gen_ai.provider.name": provider, "gen_ai.request.model": model,
            "cc.client": client, "cc.outcome": outcome, "cc.cost.usd": f.cost_usd,
            "cc.compression.tokens_saved": f.tokens_saved, "cc.proxy.overhead_ms": f.marks.get("send"),
            "http.response.status_code": status, "cc.streamed": f.streamed,
        });
        if let Some(t) = tok {
            a["gen_ai.usage.input_tokens"] = t[0].into();
            a["gen_ai.usage.output_tokens"] = t[1].into();
            a["cc.usage.cache_read_tokens"] = t[2].into();
            a["cc.usage.cache_write_tokens"] = t[3].into();
            a["gen_ai.usage.cache_read.input_tokens"] = t[2].into();
            a["gen_ai.usage.cache_creation.input_tokens"] = t[3].into();
        }
        if let Some(m) = f.response_model.as_ref().filter(|m| !m.is_empty()) {
            a["gen_ai.response.model"] = m.clone().into();
        }
        if let Some(r) = f.finish_reason.as_ref().filter(|r| !r.is_empty()) {
            a["gen_ai.response.finish_reasons"] = json!([r]);
        }
        let mut a = obj(a);
        a.extend(obj(ids.clone()));
        let attrs = flt("span", &a);
        let name = match attrs.get("gen_ai.request.model").and_then(Value::as_str) {
            Some(m) => format!("chat {m}"),
            None => "chat".into(),
        };
        let mut span = SpanData { name, kind: "client", start_ns, end_ns: end_ns.max(start_ns), attrs,
                                  error: matches!(outcome, "blocked" | "error"), events: vec![], children: vec![] };
        if g.allows_level("info") {
            // one span per tool call decision (GenAI `execute_tool`): the decision has no clock of its own, so the span
            // is a point at the end of the request that carried it
            for d in &f.decisions {
                let tool = bounded_tool(&d.tool);
                let ty = if tool.starts_with("mcp:") { "extension" } else { "function" };
                let attrs = flt("span", &obj(json!({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": d.tool, "gen_ai.tool.type": ty, "cc.tool.outcome": d.outcome})));
                span.children.push(SpanData { name: format!("execute_tool {tool}"), kind: "internal", start_ns: end_ns.max(start_ns), end_ns: end_ns.max(start_ns), attrs,
                                              error: matches!(d.outcome.as_str(), "failed" | "denied_rule" | "denied_hook"), events: vec![], children: vec![] });
            }
        }
        if g.allows_level("debug") {
            for s in &f.steps {
                // component steps record a duration, not a start time: events, not spans
                let ev = flt("event", &obj(json!({"cc.component": s.component, "cc.action": s.action,
                    "cc.tokens_before": s.tokens_before.max(0), "cc.tokens_after": s.tokens_after.max(0),
                    "cc.duration_ms": s.duration_ms})));
                span.events.push(("cc.step".into(), start_ns, ev));
            }
            if let Some(send) = f.marks.get("send") {
                let send_ns = start_ns + (send * 1e6) as i64;
                span.children.push(SpanData { name: "cc.preprocess".into(), kind: "internal", start_ns, end_ns: send_ns,
                                              attrs: Map::new(), error: false, events: vec![], children: vec![] });
                if let Some(up) = f.marks.get("last_byte").or_else(|| f.marks.get("headers")) {
                    if up >= send {
                        span.children.push(SpanData { name: "upstream".into(), kind: "client", start_ns: send_ns,
                            end_ns: start_ns + (up * 1e6) as i64, attrs: Map::new(), error: false, events: vec![],
                            children: vec![] });
                    }
                }
            }
        }
        out.spans.push(span);
    }

    // logs
    let log = |out: &mut Records, event: &'static str, level: &str, attrs: Value| {
        if g.allows_level(level) {
            let mut a = obj(json!({"event.name": event}));
            a.extend(obj(ids.clone()));
            a.extend(obj(attrs));
            out.logs.push(LogData { event, severity: severity(level), ts_ns: end_ns, attrs: flt("log_attr", &a) });
        }
    };
    for s in &f.steps {
        if s.action == "error" {
            log(&mut out, "cc.component.error", "error", json!({"cc.component": s.component, "error.type": s.error_type}));
        }
        if s.component == "secret_guard" && (s.action == "warned" || s.action == "blocked") {
            let ev = if s.action == "blocked" { "cc.secret.blocked" } else { "cc.secret.warned" };
            log(&mut out, ev, "warn", json!({"cc.secret.items": s.secret_items.unwrap_or(1).max(1)}));
        }
    }
    for d in &f.decisions {
        let level = if d.outcome == "approved" { "debug" } else { "warn" };
        let cls = if d.command_class.is_empty() { Value::Null } else { Value::from(d.command_class.clone()) };
        let ver = if d.client_version.is_empty() { Value::Null } else { Value::from(d.client_version.clone()) };
        log(&mut out, "cc.tool.decision", level, json!({"cc.tool": bounded_tool(&d.tool), "cc.command_class": cls,
            "cc.tool.outcome": d.outcome, "cc.tool.interrupted": d.interrupted, "cc.tool.gap_ms": d.gap_ms,
            "cc.client": client, "cc.client.version": ver}));
    }
    if let Some(t) = tok {
        log(&mut out, "cc.turn.summary", "info", json!({"cc.turn.seq": f.turn_seq, "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": t[0], "gen_ai.usage.output_tokens": t[1], "cc.cost.usd": f.cost_usd,
            "cc.compression.tokens_saved": f.tokens_saved, "cc.outcome": outcome, "cc.client": client}));
    }
    push_dropped(g, &mut out);
    out
}

/// An action outcome, normalised to the closed `ACTION_OUTCOMES` set.
pub fn action_outcome(raw: &str) -> &'static str {
    match raw {
        "done" | "done (turn)" => "done",
        "shadow" => "shadow",
        "overridden" => "overridden",
        "queued" => "queued",
        "over: warn" => "over_warn",
        "over: block" => "over_block",
        r if r.starts_with("skipped") => "skipped",
        r if r.starts_with("wait ") => "wait",
        _ => "other",
    }
}

/// A firing's exported outcome: its own `outcome`, except that an enforced firing whose every action ended
/// `overridden` (the proxy dropped its edits because a throttle blocked the request) is `overridden`: none of its
/// actions happened. Hosts rewrite only `action_outcomes`, so the rule lives here, once.
pub fn firing_outcome(f: &Value) -> &str {
    let outcome = f.get("outcome").and_then(Value::as_str).unwrap_or("");
    let all_overridden = f.get("action_outcomes").and_then(Value::as_array)
        .is_some_and(|a| !a.is_empty() && a.iter().all(|x| x.as_str() == Some("overridden")));
    if outcome == "done" && f.get("mode").and_then(Value::as_str) == Some("enforce") && all_overridden {
        "overridden"
    } else {
        outcome
    }
}

/// The records of a batch of guard firings (an engine Outcome's / Decision's `firings`, as JSON objects), from the
/// one path every firing passes (the proxy's `_rule_record` -> `RuleActionRunner`). One `cc.guard.fired` log and
/// one `cc.guard.firings` point per firing; one `cc.guard.actions` point per action. Firings with outcome
/// `applied` (a deferred block taking effect, already exported when it fired) are skipped. `ids`: the run and
/// request the firings belong to (pseudonymized by the guard).
pub fn build_firings(g: &ExportGuard, firings: &[Value], at: f64, ids: &Value) -> Records {
    build_firings_for(g, firings, at, ids, None, None)
}

/// [`build_firings`] under the telemetry schema profile of `scope.workspace`, for `client` when known.
pub fn build_firings_for(g: &ExportGuard, firings: &[Value], at: f64, ids: &Value, scope: Option<&RecordScope>,
                         client: Option<&str>) -> Records {
    let flt = |signal: &str, attrs: &Map<String, Value>| scoped(g, scope, client, signal, attrs);
    let mut out = Records::default();
    let ts_ns = (at * 1e9) as i64;
    // A missing label is a fact the export should have had: "" fails its enum and is counted as `kind`.
    let label = |f: &Value, k: &str| f.get(k).filter(|v| !v.is_null()).cloned().unwrap_or_else(|| Value::from(""));
    for f in firings {
        let outcome = firing_outcome(f);
        if outcome == "applied" {
            continue;
        }
        let rule = f.get("rule_id").and_then(Value::as_str).unwrap_or("");
        let raw: &[Value] = f.get("actions").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]);
        let outs: &[Value] = f.get("action_outcomes").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]);
        // Pair each action with its outcome by position first, then leave out malformed entries (counted), so a
        // malformed action never shifts the outcomes of the actions after it.
        let mut actions: Vec<(&str, &str)> = Vec::with_capacity(raw.len());
        for (i, x) in raw.iter().enumerate() {
            match x.get("action").and_then(Value::as_str) {
                Some(a) => actions.push((a, outs.get(i).and_then(Value::as_str).unwrap_or(""))),
                None => g.drop_field("metric_attr", "cc.guard.action", "kind"),
            }
        }
        let base = json!({"cc.guard.rule": rule, "cc.guard.trigger": label(f, "trigger"),
                          "cc.guard.mode": label(f, "mode"), "cc.guard.outcome": outcome,
                          "cc.guard.action": actions.first().map(|a| a.0)});
        out.metrics.push(MetricPoint { name: "cc.guard.firings", value: 1.0, attrs: flt("metric_attr", &obj(base.clone())) });
        for (a, oc) in &actions {
            let attrs = flt("metric_attr", &obj(json!({"cc.guard.rule": rule,
                "cc.guard.action": a, "cc.guard.action_outcome": action_outcome(oc)})));
            out.metrics.push(MetricPoint { name: "cc.guard.actions", value: 1.0, attrs });
        }
        if g.allows_level("warn") {
            let mut a = obj(base);
            a.insert("event.name".into(), "cc.guard.fired".into());
            a.insert("cc.guard.actions".into(), (actions.len() as i64).into());
            a.extend(obj(ids.clone()));
            out.logs.push(LogData { event: "cc.guard.fired", severity: "WARN", ts_ns, attrs: flt("log_attr", &a) });
        }
    }
    push_dropped(g, &mut out);
    out
}
