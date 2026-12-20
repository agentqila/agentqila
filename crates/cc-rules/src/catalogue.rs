//! The fixed catalogue of metrics, operators and actions, exported so UIs can list and validate them.
use crate::rule::{Op, Trigger, ACTION_NAMES};
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::OnceLock;

/// The type of a metric's value.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum ValueType {
    /// A number.
    Number,
    /// A string.
    String,
    /// A boolean.
    Bool,
}

impl ValueType {
    /// Lower-case name.
    pub fn as_str(self) -> &'static str {
        match self {
            ValueType::Number => "number",
            ValueType::String => "string",
            ValueType::Bool => "bool",
        }
    }
}

/// One metric of the catalogue.
#[derive(Debug, Clone)]
pub struct MetricDef {
    /// Full name, e.g. `session.cost_usd`.
    pub name: String,
    /// Value type.
    pub ty: ValueType,
    /// Unit: usd, usd_per_hour, tokens, count, s, per_min or "".
    pub unit: &'static str,
    /// Human label.
    pub label: String,
    /// Triggers the metric is available on.
    pub triggers: Vec<Trigger>,
}

const ALL_T: [Trigger; 5] = Trigger::ALL;
const REQ_T: [Trigger; 2] = [Trigger::BeforeRequest, Trigger::AfterResponse];
const TOOL_T: [Trigger; 2] = [Trigger::ToolCall, Trigger::ToolResult];
const TOOL_ERR_T: [Trigger; 3] = [Trigger::BeforeRequest, Trigger::ToolCall, Trigger::ToolResult];

/// The context kinds the compiler reports (`cc_compiler::content_type::KINDS`; cc-rules does not depend on the
/// compiler; `cc-compiler/tests/kinds.rs` checks the two lists agree).
pub const CONTEXT_KINDS: [&str; 9] = ["json", "html", "code", "diff", "table", "document", "logs", "yaml", "text"];

fn build() -> Vec<MetricDef> {
    use ValueType::*;
    let mut v = Vec::new();
    let mut add = |name: &str, ty, unit, label: &str, trig: &[Trigger]| {
        v.push(MetricDef { name: name.to_string(), ty, unit, label: label.to_string(), triggers: trig.to_vec() });
    };
    add("request.model", String, "", "Request model", &REQ_T);
    add("request.input_tokens_est", Number, "tokens", "Estimated input tokens", &REQ_T);
    add("request.est_cost_usd", Number, "usd", "Estimated request cost", &REQ_T);
    add("request.max_tokens", Number, "tokens", "Request max_tokens", &REQ_T);
    add("request.tools_count", Number, "count", "Tools in request", &REQ_T);
    add("request.is_subagent", Bool, "", "Request is from a subagent", &REQ_T);
    add("request.client", String, "", "Client", &REQ_T);
    add("request.cache_hit_predicted", Bool, "", "Cache hit predicted", &REQ_T);
    add("request.cache_loss_usd", Number, "usd", "Predicted cache loss", &REQ_T);
    add("request.cache_loss_cause", String, "", "Cache loss cause", &REQ_T);
    add("request.stopped", Bool, "", "Run or session stopped from the dashboard", &[Trigger::BeforeRequest]);
    // The compiler's kind facts (C3 R3 CT27, CT28): content-free counts per context kind.
    for kind in CONTEXT_KINDS {
        add(&format!("request.context_items_{kind}"), Number, "count", &format!("Context items: {kind}"), &[Trigger::BeforeRequest]);
        add(&format!("request.context_tokens_{kind}"), Number, "tokens", &format!("Context tokens: {kind}"), &[Trigger::BeforeRequest]);
    }
    add("request.document_binary", Number, "count", "Binary documents in the request (counted, never changed)", &[Trigger::BeforeRequest]);
    add("request.tool_outputs_ungranted", Number, "count", "Tool outputs from tools not granted to the workspace", &[Trigger::BeforeRequest]);
    // The Responses facts (C3 R4 RA10, RA14): content-free; false / 0 on any other API.
    add("request.server_history", Bool, "", "Responses request relies on history the provider holds (previous_response_id, conversation, item_reference or stored prompt)", &[Trigger::BeforeRequest]);
    add("request.item_references", Number, "count", "Responses item_reference items in the request", &[Trigger::BeforeRequest]);
    add("request.stored_prompt", Bool, "", "Responses request uses a stored prompt template", &[Trigger::BeforeRequest]);
    add("request.response_stored", Bool, "", "Responses request lets the provider store the response", &[Trigger::BeforeRequest]);
    add("request.responses_unknown_fields", Number, "count", "Unknown top-level fields in a Responses request (forwarded unchanged)", &[Trigger::BeforeRequest]);
    // Built-in tools as indirect-injection sources (C3 R4 RA29, RA31, RA35): counts and booleans, content-free.
    add("request.indirect_injection", Number, "count", "Indirect-injection hits withheld from this run's replies so far", &[Trigger::BeforeRequest]);
    add("request.mcp_authorization_present", Bool, "", "A Responses mcp tool carries authorization or headers (never read)", &[Trigger::BeforeRequest]);
    add("request.mcp_server_ungoverned", Number, "count", "Responses mcp tools that are not routes of a CC MCP gateway", &[Trigger::BeforeRequest]);
    for tool in cc_shape::responses::BUILTIN_TOOLS {
        add(&format!("request.builtin_calls_{tool}"), Number, "count", &format!("Built-in tool calls in the Responses request: {tool}"), &[Trigger::BeforeRequest]);
    }
    for (scope, cap) in [("session", "Session"), ("subagent", "Subagent"), ("day", "Day"), ("global", "Global")] {
        let per = [
            ("cost_usd", Number, "usd", "cost"),
            ("turns", Number, "count", "turns"),
            ("requests", Number, "count", "requests"),
            ("subagents", Number, "count", "subagents"),
            ("cache_misses", Number, "count", "cache misses"),
            ("retries", Number, "count", "retries"),
            ("duration_s", Number, "s", "duration"),
            ("idle_s", Number, "s", "idle time"),
            ("requests_per_min", Number, "per_min", "requests per minute"),
            ("cost_per_hour_usd", Number, "usd_per_hour", "cost per hour"),
        ];
        for (base, ty, unit, label) in per {
            add(&format!("{scope}.{base}"), ty, unit, &format!("{cap} {label}"), &ALL_T);
        }
    }
    add("tool.name", String, "", "Tool name", &TOOL_T);
    // On before_request the tool metrics describe the run's current window and failure streak (built-in loop and
    // no-progress rules); on tool events, the call or result at hand.
    add("tool.loop_repeats", Number, "count", "Repeats of the same call in the last 10", &[Trigger::BeforeRequest, Trigger::ToolCall]);
    add("tool.consecutive_errors", Number, "count", "Consecutive tool errors", &TOOL_ERR_T);
    add("tool.duration_s", Number, "s", "Tool duration", &[Trigger::ToolResult]);
    // Read only by the built-in content moderation rules (crate::moderation); user rules cannot use them.
    for (c, label, _) in crate::moderation::CATEGORIES {
        add(&crate::moderation::metric(c), Number, "count", &format!("Moderation matches: {label}"), &[Trigger::BeforeRequest]);
    }
    // Read only by the built-in workspace quota rule (crate::builtin::QUOTA_ID): the shared counters' counts before
    // this request, compared with the workspace's quotas.
    add(crate::builtin::QUOTA_RPM_METRIC, Number, "per_min", "Workspace requests this minute (all replicas)", &[Trigger::BeforeRequest]);
    add(crate::builtin::QUOTA_STREAMS_METRIC, Number, "count", "Workspace streams open now (all replicas)", &[Trigger::BeforeRequest]);
    v
}

fn table() -> &'static (Vec<MetricDef>, HashMap<String, usize>) {
    static T: OnceLock<(Vec<MetricDef>, HashMap<String, usize>)> = OnceLock::new();
    T.get_or_init(|| {
        let v = build();
        let m = v.iter().enumerate().map(|(i, d)| (d.name.clone(), i)).collect();
        (v, m)
    })
}

/// Metrics only built-in rules read: the moderation counts and the workspace quota facts.
pub fn builtin_only(metric: &str) -> bool {
    metric.starts_with("moderation.")
        || metric == crate::builtin::QUOTA_RPM_METRIC
        || metric == crate::builtin::QUOTA_STREAMS_METRIC
}

/// All metrics in catalogue order.
pub fn metrics() -> &'static [MetricDef] {
    &table().0
}

/// Looks a metric up by full name.
pub fn metric(name: &str) -> Option<&'static MetricDef> {
    let t = table();
    t.1.get(name).map(|i| &t.0[*i])
}

/// Operators valid for a value type.
pub fn ops_for(ty: ValueType) -> &'static [Op] {
    match ty {
        ValueType::Number => &[Op::Gt, Op::Ge, Op::Lt, Op::Le, Op::Eq, Op::Ne, Op::In],
        ValueType::String => &[Op::Eq, Op::Ne, Op::In, Op::StartsWith, Op::Contains, Op::Matches],
        ValueType::Bool => &[Op::Eq, Op::Ne],
    }
}

/// A parameter's default value.
#[derive(Clone, Copy)]
enum ParamDefault {
    None,
    Int(u32),
    Str(&'static str),
}

/// One action parameter: what a UI needs to build its form (the same bounds `validate` enforces).
#[derive(Clone, Copy)]
struct ParamDef {
    name: &'static str,
    ty: &'static str,
    required: bool,
    default: ParamDefault,
    min: Option<u32>,
    max: Option<u32>,
    values: &'static [&'static str],
    max_len: Option<u32>,
}

const fn p(name: &'static str, ty: &'static str, required: bool) -> ParamDef {
    ParamDef { name, ty, required, default: ParamDefault::None, min: None, max: None, values: &[], max_len: None }
}

const fn range(mut d: ParamDef, min: u32, max: Option<u32>) -> ParamDef {
    d.min = Some(min);
    d.max = max;
    d
}

const fn int_default(mut d: ParamDef, v: u32) -> ParamDef {
    d.default = ParamDefault::Int(v);
    d
}

const fn max_len(mut d: ParamDef, n: u32) -> ParamDef {
    d.max_len = Some(n);
    d
}

const WAIT: u32 = crate::validate::MAX_WAIT_S;
const NOTE: u32 = crate::validate::MAX_NOTE_CHARS as u32;
const OVER: ParamDef = ParamDef {
    name: "over",
    ty: "warn|block",
    required: false,
    default: ParamDefault::Str("warn"),
    min: None,
    max: None,
    values: &["warn", "block"],
    max_len: None,
};
const MAX_WAIT: ParamDef = int_default(range(p("max_wait_s", "integer", false), 0, Some(WAIT)), 10);

/// (name, label, kind, params, cache_cost_warning)
type ActionDef = (&'static str, &'static str, &'static str, &'static [ParamDef], bool);

const ACTIONS: [ActionDef; 17] = [
    ("warn", "Warn", "control", &[p("message", "string", false)], false),
    ("block", "Block the request", "control", &[p("message", "string", false)], false),
    ("stop_session", "Stop the session", "control", &[p("note", "string", false)], false),
    ("switch_model", "Switch model", "change_request", &[p("to", "string", true)], true),
    ("cap_max_tokens", "Cap max_tokens", "change_request", &[range(p("max", "integer", true), 1, None)], false),
    ("set_effort", "Set effort", "change_request", &[p("effort", "string", true)], true),
    ("disable_thinking", "Disable thinking", "change_request", &[], true),
    ("compress_more", "Compress harder", "change_request", &[range(p("level", "integer", true), 1, Some(3))], true),
    ("add_note", "Add a note to the last message", "change_request", &[max_len(p("text", "string", true), NOTE)], false),
    ("notify", "Notify", "notify", &[p("channel", "string", true), p("template", "string", false)], false),
    ("delay", "Delay", "throttle", &[range(p("seconds", "integer", true), 1, Some(WAIT))], false),
    ("rate_limit", "Rate limit", "throttle", &[range(p("per_min", "integer", true), 1, None), MAX_WAIT, OVER], false),
    (
        "max_concurrent_subagents",
        "Limit concurrent subagents",
        "throttle",
        &[range(p("n", "integer", true), 1, None), MAX_WAIT, OVER],
        false,
    ),
    ("tag", "Tag the run", "record", &[max_len(p("label", "string", true), 100)], false),
    ("advisor_note", "Advisor note", "record", &[p("text", "string", true)], false),
    ("audit", "Audit record", "record", &[], false),
    ("redact", "Redact the matched text", "control", &[], false),
];

/// A parameter as catalogue JSON: name, type, required, default (null when none), min / max (integers; null when
/// unbounded), values (the allowed values; empty when free) and max_len (strings; null when unbounded).
fn param_json(d: &ParamDef) -> Value {
    let default = match d.default {
        ParamDefault::None => Value::Null,
        ParamDefault::Int(v) => json!(v),
        ParamDefault::Str(s) => json!(s),
    };
    json!({"name": d.name, "type": d.ty, "required": d.required, "default": default, "min": d.min, "max": d.max,
           "values": d.values, "max_len": d.max_len})
}

/// The catalogue as JSON: `{triggers, scopes, metrics, ops, actions}`.
pub fn catalogue() -> Value {
    let metrics: Vec<Value> = metrics()
        .iter()
        .map(|m| {
            json!({
                "name": m.name, "type": m.ty.as_str(), "unit": m.unit, "label": m.label,
                "builtin_only": builtin_only(&m.name),
                "scopes": crate::rule::Scope::ALL.iter().map(|s| s.as_str()).collect::<Vec<_>>(),
                "triggers": m.triggers.iter().map(|t| t.as_str()).collect::<Vec<_>>(),
            })
        })
        .collect();
    let ops = |t: ValueType| ops_for(t).iter().map(|o| o.as_str()).collect::<Vec<_>>();
    let actions: Vec<Value> = ACTIONS
        .iter()
        .map(|(name, label, kind, params, cache)| {
            let changes = *kind == "change_request";
            let triggers: Vec<&str> = if changes || *kind == "throttle" {
                vec!["before_request"]
            } else {
                Trigger::ALL.iter().map(|t| t.as_str()).collect()
            };
            json!({
                "name": name, "label": label, "kind": kind,
                "params": params.iter().map(param_json).collect::<Vec<_>>(),
                "triggers": triggers, "changes_request": changes, "cache_cost_warning": cache,
            })
        })
        .collect();
    debug_assert_eq!(ACTIONS.len(), ACTION_NAMES.len());
    json!({
        "triggers": Trigger::ALL.iter().map(|t| t.as_str()).collect::<Vec<_>>(),
        "scopes": crate::rule::Scope::ALL.iter().map(|s| s.as_str()).collect::<Vec<_>>(),
        "metrics": metrics,
        "ops": {"number": ops(ValueType::Number), "string": ops(ValueType::String), "bool": ops(ValueType::Bool)},
        "actions": actions,
        "repeat": {
            "modes": [
                {"mode": "crossing", "label": "On crossing", "steps": ["double", "+<amount>"], "default_step": "double"},
                {"mode": "per_turn", "label": "Once per turn"},
                {"mode": "every_request", "label": "Every request"},
            ],
            "default": "every_request",
            "crossing_default_rules": crate::repeat::crossing_default_ids(),
            "never_held": "blocks, stops, request changes and throttles act on every match",
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn action_table_matches_action_names() {
        for (i, a) in ACTIONS.iter().enumerate() {
            assert_eq!(a.0, ACTION_NAMES[i]);
        }
    }
}
