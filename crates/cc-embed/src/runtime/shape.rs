//! What the proxy decides in `proxy/cc_proxy.py` around the Rust gates and the runtime needs too: the client-shaped
//! refusal bodies, the request's tool fields and the repeated-field check, the request text moderation reads and the
//! text the vault tokenizes, the conversation id shape and the moderation labels. Each function names the proxy
//! function it carries over; the goldens (Task 1) prove the two agree. The request walkers moved to `cc-shape`
//! (C3 R3 CT3) and are re-exported here unchanged.
pub(crate) use cc_shape::anthropic::{
    moderation_pieces, vault_slots,
};
pub(crate) use cc_shape::path::{at, at_mut, py_dumps, string_slots};
use serde::de::{self, IgnoredAny, MapAccess, Visitor};
use serde_json::{json, Map, Value};
use std::fmt;

/// `_TOOL_FIELDS`: the request fields the tool gate reads.
pub(crate) const TOOL_FIELDS: [&str; 5] = ["tools", "tool_choice", "functions", "function_call", "mcp_servers"];
/// `_TOOL_MARKERS`: bytes that may spell a tool field in a body that does not parse.
const TOOL_MARKERS: [&[u8]; 4] = [b"tool", b"function", b"mcp", b"\\u"];

/// `MODERATION_LABELS`: a category as the withheld-text marker names it.
pub(crate) fn moderation_label(category: &str) -> &str {
    match category {
        "moderation_error" => "a moderation failure",
        "hate" => "hate",
        "harassment" => "harassment",
        "sexual" => "sexual content",
        "sexual_minors" => "sexual content involving minors",
        "violence" => "violence or threats",
        "self_harm" => "self-harm",
        "extremism" => "violent extremism",
        "weapons" => "weapons",
        "drugs" => "illegal drugs",
        other => other,
    }
}

/// `project_store.CONVERSATION_RE`: `[A-Za-z0-9_.:-]{1,64}`.
pub(crate) fn conversation_valid(s: &str) -> bool {
    (1..=64).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

/// The one plain sentence per refusal code (`proxy/cc_proxy.py` `_REFUSAL_TEXT`; a test fails if the two differ).
const REFUSAL_TEXT: &[(&str, &str)] = &[
    ("credential_required", "This request has no AgentQila credential; send your workspace token as the API key."),
    ("invalid_credential", "The credential on this request is not valid; check the token and send a current one."),
    ("client_provider_key", "This request carries a provider key where an AgentQila token is required; send your workspace token instead."),
    ("forwarded_identity_not_permitted", "This credential may not act for another identity; send the request with its own token."),
    ("gateway_identity_required", "This gateway call needs an identified caller; send your workspace token."),
    ("gateway_not_configured", "No outbound gateway is configured for this request; ask an admin to set one up, then retry."),
    ("attribution_unavailable", "The proxy could not look up who is calling right now; retry in a moment."),
    ("application_unavailable", "The proxy could not look up this application right now; retry in a moment."),
    ("provider_key_missing", "No provider key is set for this workspace; ask an admin to add one, then retry."),
    ("invalid_conversation", "The conversation or run id on this request cannot be used; start a new session."),
    ("project_not_permitted", "This token may not use that project; use a project you have access to."),
    ("project_archived", "That project is archived; use an active project."),
    ("run_in_another_workspace", "This run belongs to another workspace; start a new session in your own."),
    ("workspace_not_permitted", "This token may not use that workspace; use a token for your own workspace."),
    ("workspace_archived", "This workspace is archived; ask an admin to restore it."),
    ("token_expired", "This token has expired; create a new one and retry."),
    ("token_revoked", "This token was revoked; create a new one and retry."),
    ("principal_disabled", "This user is disabled; ask an admin to enable it."),
    ("workspace_quota", "This workspace has used its request quota; wait for the Retry-After time and retry."),
    ("workspace_quota_unavailable", "The proxy could not check the workspace quota right now; retry in a moment."),
    ("budget_exhausted", "A spend budget has been used up; raise the budget or wait for it to reset."),
    ("department_budget_exceeded", "The department's spend budget has been used up; raise it or wait for it to reset."),
    ("budget_unavailable", "The proxy could not check the spend budget right now; retry in a moment."),
    ("secret_guard_unavailable", "The proxy could not scan this exchange for secrets and so did not send it; retry in a moment."),
    ("stream_guard_unavailable", "The proxy could not guard this stream and so did not start it; retry in a moment."),
    ("tool_not_permitted", "A tool in this request is not permitted for this workspace; remove it or ask an admin to allow it."),
    ("invalid_tools", "The tool fields of this request could not be checked; send plain JSON with valid tools."),
    ("tool_filtering_unsupported_path", "Tools cannot be filtered on this path, so it is refused; use /v1/messages or /v1/chat/completions."),
    ("tool_policy_unavailable", "The tool policy could not be read right now; retry in a moment."),
    ("tool_gate_error", "The proxy could not check the tools in the reply and did not forward it; retry the request."),
    ("client_tools_denied", "This workspace does not allow client-supplied tools; remove them from the request."),
    ("responses_path_unsupported", "This /v1/responses path is not supported by the proxy; use POST /v1/responses."),
    ("responses_resume_unsupported", "Resuming a stored response is not supported through the proxy; send the full request again."),
    ("responses_policy_unavailable", "The proxy could not check the response policy right now; retry in a moment."),
    ("invalid_body", "The request body is not valid for this route; send a JSON body in the shape the API expects."),
    ("stale_truncate_risk", "This request would drop cached context and cost more; send it again with the cache-miss confirmation or shorten the session."),
    ("unsupported_transport", "Protocol upgrades such as WebSocket are not supported; use plain HTTP with server-sent events."),
    ("unsupported_provider", "The proxy does not support this provider; point CC_UPSTREAM at a supported one."),
    ("replica_not_ready", "This proxy replica is still starting; retry in a moment."),
    ("replica_misconfigured", "This proxy replica's keys differ from the other replicas'; ask an admin to fix the shared keys."),
    ("metrics_unauthorized", "The metrics route needs its bearer token; send it in the Authorization header."),
    ("metrics_loopback_only", "The metrics route is open only to the local machine; query it from there or set its token."),
];

/// The sentence for a refusal whose code has none, by status class (`_REFUSAL_BY_STATUS`).
const REFUSAL_BY_STATUS: &[(u16, &str)] = &[
    (400, "The request could not be accepted; check it and retry."),
    (401, "This request is not authenticated; send a valid credential."),
    (403, "This request is not permitted; ask an admin for access."),
    (409, "This request needs confirmation before it is sent; confirm it or change it."),
    (422, "This request was refused before it was sent; change it and retry."),
    (429, "Too many requests; wait for the Retry-After time and retry."),
    (503, "The proxy cannot take this request right now; retry in a moment."),
];

/// `_refusal_payload`'s message rule: a caller's own message stays (a budget's, a guard rule's); none, or the bare
/// `AgentQila: <code>`, becomes the code's sentence, else its status class's.
fn refusal_message(code: &str, status: u16, message: Option<&str>) -> String {
    if let Some(m) = message {
        if m != format!("AgentQila: {code}") {
            return m.to_string();
        }
    }
    if let Some((_, text)) = REFUSAL_TEXT.iter().find(|(c, _)| *c == code) {
        return (*text).to_string();
    }
    let class = |s: u16| REFUSAL_BY_STATUS.iter().find(|(c, _)| *c == s).map(|(_, t)| (*t).to_string());
    class(if status == 0 { 400 } else { status }).or_else(|| class(400)).unwrap_or_default()
}

/// `_refusal_type`: the error type follows the status (the OpenAI shape says `server_error` for a 5xx).
fn refusal_type(openai: bool, status: u16, code: &str) -> &'static str {
    match status {
        401 => "authentication_error",
        403 => "permission_error",
        429 => "rate_limit_error",
        s if s >= 500 => {
            if openai {
                "server_error"
            } else if matches!(code, "replica_not_ready" | "proxy_busy") {
                "overloaded_error"
            } else {
                "api_error"
            }
        }
        _ => "invalid_request_error",
    }
}

/// `_refusal_payload`: the one body every refusal carries, `{"error": {type, code, message, request_id}}` (Anthropic
/// keeps its top-level `type: error`). `message` replaces the code's sentence; `request_id` is the call's.
pub(crate) fn refusal_body(openai: bool, code: &str, status: u16, message: Option<&str>, request_id: &str) -> Value {
    let error = json!({"type": refusal_type(openai, status, code), "code": code,
                       "message": refusal_message(code, status, message), "request_id": request_id});
    if openai {
        json!({"error": error})
    } else {
        json!({"type": "error", "error": error})
    }
}

/// A refusal in Cohere's error shape (`{"message": ...}`, which the `cohere` / `cohere-ai` SDKs read into their status
/// errors). `message` replaces the default text (`AgentQila: <code>`).
pub(crate) fn cohere_refusal_body(code: &str, message: Option<&str>) -> Value {
    json!({"message": message.map_or_else(|| format!("AgentQila: {code}"), str::to_string)})
}

/// A refusal in Gemini's error shape (`{"error": {"code", "message", "status"}}`, what google-genai and
/// @google/genai read).
pub(crate) fn gemini_refusal_body(code: &str, status: u16, message: Option<&str>, request_id: &str) -> Value {
    let message = refusal_message(code, status, message);
    let kind = match status {
        400 => "INVALID_ARGUMENT",
        401 => "UNAUTHENTICATED",
        403 => "PERMISSION_DENIED",
        404 => "NOT_FOUND",
        429 => "RESOURCE_EXHAUSTED",
        500 => "INTERNAL",
        _ => "UNAVAILABLE",
    };
    json!({"error": {"code": status, "message": message, "status": kind, "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": code, "domain": "contextcompiler"}], "request_id": request_id}})
}

/// `_guard_block_body`: what a guard or moderation block answers (400; the SDKs do not retry it).
pub(crate) fn guard_block_body(message: &str, component: &str, request_id: &str) -> Value {
    json!({"type": "error", "error": {"type": "invalid_request_error", "code": component, "message": message,
                                      "request_id": request_id}})
}

/// The Gemini request fields the tool gate reads (both JSON spellings of the config).
pub(crate) const GEMINI_TOOL_FIELDS: [&str; 3] = ["tools", "toolConfig", "tool_config"];

/// `_tool_fields`: the request's tool fields (top level), in `TOOL_FIELDS` order (`GEMINI_TOOL_FIELDS` for Gemini).
pub(crate) fn tool_fields(data: &Map<String, Value>, gemini: bool) -> Map<String, Value> {
    let mut out = Map::new();
    for f in if gemini { &GEMINI_TOOL_FIELDS[..] } else { &TOOL_FIELDS[..] } {
        if let Some(v) = data.get(*f) {
            out.insert(f.to_string(), v.clone());
        }
    }
    if !gemini && data.get("input").and_then(Value::as_array).is_some_and(|items| {
        items.iter().any(|item| item.get("type").and_then(Value::as_str) == Some("additional_tools"))
    }) {
        out.insert("input".to_owned(), data["input"].clone());
    }
    out
}

/// The Bedrock request's tool fields in the names the gate reads: `toolConfig.tools` as `tools` and
/// `toolConfig.toolChoice` as `tool_choice`.
pub(crate) fn bedrock_tool_fields(data: &Map<String, Value>) -> Map<String, Value> {
    let mut out = Map::new();
    if let Some(tc) = data.get("toolConfig") {
        match tc.as_object() {
            Some(o) => {
                if let Some(v) = o.get("tools") {
                    out.insert("tools".into(), v.clone());
                }
                if let Some(v) = o.get("toolChoice") {
                    out.insert("tool_choice".into(), v.clone());
                }
            }
            // a toolConfig that is not an object cannot be read by the gate: it is a tool list that is not a list
            None => {
                out.insert("tools".into(), tc.clone());
            }
        }
    }
    out
}

/// Whether a body that does not parse may still spell a tool field (`_TOOL_MARKERS`).
pub(crate) fn has_tool_marker(body: &[u8]) -> bool {
    TOOL_MARKERS.iter().any(|m| body.windows(m.len()).any(|w| w == *m))
}

struct TopKeys;

impl<'de> Visitor<'de> for TopKeys {
    type Value = Vec<String>;

    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a JSON object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let mut keys = Vec::new();
        while let Some(k) = map.next_key::<String>()? {
            map.next_value::<IgnoredAny>()?;
            keys.push(k);
        }
        Ok(keys)
    }
}

/// `_duplicate_tool_field`: the top-level object names a tool field more than once (in any spelling: keys are
/// compared decoded). A body whose keys cannot be read is a repeat (refused).
pub(crate) fn duplicate_tool_field(body: &[u8], gemini: bool) -> bool {
    duplicate_field_of(body, if gemini { &GEMINI_TOOL_FIELDS[..] } else { &TOOL_FIELDS[..] })
}

/// [`duplicate_tool_field`] for Bedrock: the top-level `toolConfig` named more than once.
pub(crate) fn duplicate_bedrock_tool_field(body: &[u8]) -> bool {
    duplicate_field_of(body, &["toolConfig"])
}

fn duplicate_field_of(body: &[u8], fields: &[&str]) -> bool {
    let mut de = serde_json::Deserializer::from_slice(body);
    let keys = match de::Deserializer::deserialize_map(&mut de, TopKeys) {
        Ok(k) => k,
        Err(_) => return true,
    };
    fields.iter().any(|f| keys.iter().filter(|k| k == f).count() > 1)
}

/// `_stop_of`: the stop reason(s) an Anthropic message / event or an OpenAI reply / chunk carries (trace only).
pub(crate) fn stop_of(obj: &Value) -> Value {
    if let Some(choices) = obj.get("choices").and_then(Value::as_array) {
        return Value::Array(
            choices.iter().filter(|c| c.is_object()).map(|c| c.get("finish_reason").cloned().unwrap_or(Value::Null)).collect(),
        );
    }
    if let Some(s) = obj.get("messageStop").and_then(|m| m.get("stopReason")).or_else(|| obj.get("stopReason")) {
        return s.clone();
    }
    if let Some(c) = obj.get("candidates").and_then(Value::as_array) {
        return Value::Array(c.iter().filter(|c| c.is_object()).map(|c| c.get("finishReason").cloned().unwrap_or(Value::Null)).collect());
    }
    for o in [Some(obj), obj.get("delta"), obj.get("message")].into_iter().flatten() {
        if let Some(m) = o.as_object() {
            if let Some(s) = m.get("stop_reason") {
                return s.clone();
            }
        }
    }
    Value::Null
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_fields_are_found_in_any_spelling() {
        assert!(!duplicate_tool_field(br#"{"tools": [], "model": "m"}"#, false));
        assert!(duplicate_tool_field(br#"{"tools": [], "tools": []}"#, false));
        assert!(duplicate_tool_field(br#"{"tools": [], "tools": []}"#, false));
        assert!(duplicate_tool_field(b"not json", false));
        assert!(!duplicate_tool_field(br#"{"a": {"tools": 1, "tools": 2}}"#, false));
    }

    #[test]
    fn conversation_ids() {
        assert!(conversation_valid("conv-1:a.b_c"));
        assert!(!conversation_valid(""));
        assert!(!conversation_valid("a b"));
        assert!(!conversation_valid(&"a".repeat(65)));
    }

    #[test]
    fn refusal_bodies_take_the_client_shape() {
        let a = refusal_body(false, "tool_not_permitted", 403, None, "rq1");
        assert_eq!(a["type"], "error");
        assert_eq!(a["error"]["type"], "permission_error");
        assert_eq!(a["error"]["code"], "tool_not_permitted");
        assert_eq!(a["error"]["request_id"], "rq1");
        assert_eq!(a["error"]["message"], "A tool in this request is not permitted for this workspace; remove it or ask an admin to allow it.");
        let a = refusal_body(false, "tool_policy_unavailable", 503, None, "rq1");
        assert_eq!(a["error"]["type"], "api_error");
        let o = refusal_body(true, "budget_unavailable", 503, Some("m"), "rq2");
        assert_eq!(o, json!({"error": {"message": "m", "type": "server_error", "code": "budget_unavailable", "request_id": "rq2"}}));
        // the bare `AgentQila: <code>` is the code's sentence; a code without one takes its status class's
        let o = refusal_body(true, "token_expired", 401, Some("AgentQila: token_expired"), "rq3");
        assert_eq!(o["error"]["message"], "This token has expired; create a new one and retry.");
        assert_eq!(o["error"]["type"], "authentication_error");
        let o = refusal_body(true, "runaway_guard", 400, None, "rq4");
        assert_eq!(o["error"]["message"], "The request could not be accepted; check it and retry.");
        let g = gemini_refusal_body("invalid_body", 400, None, "rq5");
        assert_eq!(g["error"]["request_id"], "rq5");
        assert_eq!(g["error"]["status"], "INVALID_ARGUMENT");
    }

    /// The proxy's table is the source; this copy fails when the two differ.
    #[test]
    fn the_sentence_tables_are_the_proxys() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../proxy/cc_proxy.py");
        let src = std::fs::read_to_string(path).unwrap().replace("\r\n", "\n");
        let block = |name: &str, close: &str| -> Vec<(String, String)> {
            let from = src.find(&format!("{name} = {{")).unwrap_or_else(|| panic!("{name} not found"));
            let rest = &src[from + name.len() + 4..];
            let body = &rest[..rest.find(close).unwrap()];
            let mut out = Vec::new();
            for part in body.split(",\n").flat_map(|p| p.split("\",\n")) {
                let part = part.trim().trim_start_matches('{');
                let Some((k, v)) = part.split_once(": \"") else { continue };
                out.push((k.trim().trim_matches('"').to_string(), v.trim_end_matches([',', '"']).to_string()));
            }
            out
        };
        let want = block("_REFUSAL_TEXT", "\n}");
        let got: Vec<_> = REFUSAL_TEXT.iter().map(|(c, t)| ((*c).to_string(), (*t).to_string())).collect();
        assert_eq!(got, want, "REFUSAL_TEXT differs from proxy/cc_proxy.py _REFUSAL_TEXT");
        let want = block("_REFUSAL_BY_STATUS", "}");
        let got: Vec<_> = REFUSAL_BY_STATUS.iter().map(|(c, t)| (c.to_string(), (*t).to_string())).collect();
        assert_eq!(got, want, "REFUSAL_BY_STATUS differs from proxy/cc_proxy.py _REFUSAL_BY_STATUS");
    }
}
