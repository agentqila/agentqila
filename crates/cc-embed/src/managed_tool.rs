//! Bedrock Agents action-group tool check (spec 2026-12-03): the Lambda event of an action group, reduced to the tool's
//! key. The key is the action group and the API path (or function name) alone; parameters, request body, input text
//! and session attributes are never read into anything this module returns.
use serde_json::Value;

/// The largest event this module reads, in bytes.
pub const MAX_EVENT: usize = 256 * 1024;

/// The tool a Bedrock action-group event asks to run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BedrockToolCall {
    /// `<actionGroup>.<apiPath>` or `<actionGroup>.<function>`.
    pub key: String,
    /// The action group's name.
    pub action_group: String,
    /// The HTTP method of an API-path call, the function name of a function call.
    pub op: String,
    /// The agent session id (empty when the event has none).
    pub session_id: String,
    /// The agent id (empty when the event has none).
    pub agent_id: String,
}

fn text<'a>(v: &'a Value, k: &str) -> Option<&'a str> {
    v.get(k).and_then(Value::as_str).filter(|s| !s.is_empty() && s.len() <= 512)
}

fn ident(v: Option<&str>) -> Result<String, &'static str> {
    match v {
        None => Ok(String::new()),
        Some(s) if crate::ingest::is_id(s) => Ok(s.to_string()),
        Some(_) => Err("bad_event"),
    }
}

/// The tool call of a Bedrock action-group Lambda event. Errors (fixed codes): `too_large` (over 256 KiB), `bad_event`
/// (not JSON, no action group, neither an API path nor a function, an id that is not id-shaped).
pub fn parse_action_event(event_json: &str) -> Result<BedrockToolCall, &'static str> {
    if event_json.len() > MAX_EVENT {
        return Err("too_large");
    }
    let v: Value = serde_json::from_str(event_json).map_err(|_| "bad_event")?;
    let group = text(&v, "actionGroup").ok_or("bad_event")?;
    let (key, op) = match (text(&v, "apiPath"), text(&v, "function")) {
        (Some(path), _) => (format!("{group}.{path}"), text(&v, "httpMethod").unwrap_or("").to_string()),
        (None, Some(f)) => (format!("{group}.{f}"), f.to_string()),
        (None, None) => return Err("bad_event"),
    };
    Ok(BedrockToolCall {
        key,
        action_group: group.to_string(),
        op,
        session_id: ident(text(&v, "sessionId"))?,
        agent_id: ident(v.get("agent").and_then(|a| text(a, "id")))?,
    })
}

/// The answer to one tool check.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ManagedVerdict {
    /// Whether the tool may run.
    pub allowed: bool,
    /// The verdict's reason code (`grant`, `not_in_use_list`, `agent_required`, `invalid_tool`, ...).
    pub code: String,
    /// The key recorded: the call's key, with every byte a tool key cannot hold replaced by `_` (such a key is withheld
    /// `invalid_tool`, never decided in that form).
    pub tool: String,
    /// The refusal text; `None` when allowed.
    pub text: Option<String>,
}

/// The refusal text for a code: the same sentence the embedded SDK's tool hook returns.
pub fn refusal_text(code: &str) -> String {
    let ok = !code.is_empty() && code.len() <= 64 && code.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_');
    format!("AgentQila refused this tool call ({}).", if ok { code } else { "refused" })
}

/// A tool key holds `[A-Za-z0-9_.:-]` only; an API path holds `/`, `{` and `}`: each such byte is shown as `_` in the
/// recorded label only.
fn decision_key(key: &str) -> String {
    key.chars().map(|c| if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | ':' | '-') { c } else { '_' }).collect()
}

/// The verdict for running a Bedrock action-group tool: the bundle's tool decider (registry verdicts, then the
/// application use list narrowed to `agent`; an explicit tool check, so `require_agent` applies). Never panics; a
/// key the decider cannot read is withheld.
pub fn decide(facts: &crate::bundle::BundleFacts, agent: Option<&str>, call: &BedrockToolCall) -> ManagedVerdict {
    let tool = decision_key(&call.key);
    // a key a tool key cannot hold is never decided on its sanitised form (distinct tools would collapse into one and
    // could ride another's grant): withheld `invalid_tool`, the sanitised label kept only so the decision is recordable
    if !cc_catalog::tool_key_valid(&call.key) {
        return ManagedVerdict { allowed: false, code: "invalid_tool".into(), text: Some(refusal_text("invalid_tool")), tool };
    }
    let v = crate::bundle::BundleDecider::new(facts).for_agent(agent);
    let v = cc_catalog::tool_gate::ToolDecider::decide(&v, &tool);
    let text = (!v.allowed).then(|| refusal_text(v.reason));
    ManagedVerdict { allowed: v.allowed, code: v.reason.to_string(), tool, text }
}

/// The Bedrock action-group Lambda response for a denied call: the event's action group and API path (or function),
/// `responseState: "FAILURE"` and the refusal text. Nothing else of the event (parameters, body, attributes) is
/// echoed. Errors as [`parse_action_event`].
pub fn deny_response(event_json: &str, v: &ManagedVerdict) -> Result<String, &'static str> {
    if event_json.len() > MAX_EVENT {
        return Err("too_large");
    }
    let e: Value = serde_json::from_str(event_json).map_err(|_| "bad_event")?;
    let group = text(&e, "actionGroup").ok_or("bad_event")?;
    let body = v.text.clone().unwrap_or_else(|| refusal_text(&v.code));
    let out = match (text(&e, "apiPath"), text(&e, "function")) {
        (Some(path), _) => serde_json::json!({"messageVersion": "1.0", "response": {
            "actionGroup": group, "apiPath": path, "httpMethod": text(&e, "httpMethod").unwrap_or("GET"),
            "httpStatusCode": 403, "responseState": "FAILURE",
            "responseBody": {"application/json": {"body": body}}}}),
        (None, Some(f)) => serde_json::json!({"messageVersion": "1.0", "response": {
            "actionGroup": group, "function": f,
            "functionResponse": {"responseState": "FAILURE", "responseBody": {"TEXT": {"body": body}}}}}),
        (None, None) => return Err("bad_event"),
    };
    Ok(out.to_string())
}
