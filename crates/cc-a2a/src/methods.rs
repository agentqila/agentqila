//! The A2A version check and the method allow-list (AG3, AG17), and the refusal shape (AG30).
//!
//! [`check`] reads one caller request (JSON-RPC 2.0 text) and the `A2A-Version` value the host read (header or query
//! parameter) and decides, in this order:
//! 1. over 4 MiB → `-32600 request_too_large`;
//! 2. not JSON → `-32700 parse_error`; an object that repeats a key anywhere → `-32600 duplicate_key`;
//! 3. a JSON array (a batch) → `-32600 batch_not_supported`; anything but an object → `-32600 invalid_request`;
//! 4. a member other than `jsonrpc`, `id`, `method`, `params`; `jsonrpc` not `"2.0"`; an `id` that is missing, null
//!    (a notification), not a string (≤ 256 bytes) or an integer; `method` not a string → `-32600 invalid_request`;
//! 5. `params` present and not an object → `-32602 invalid_params`;
//! 6. a version other than `1.0` (an empty or missing value means 0.3, A2A §3.6) → `-32009 version_not_supported`;
//! 7. a method off the allow-list → `-32601` (`a2a_0_3_method` for the 0.3 names, else `method_not_found`).
//!
//! Allowed methods are forwarded after the gate ([`FORWARDED`]) or answered by the gateway itself ([`ANSWERED`]).
//! Refusals never echo the request beyond a valid `id`.

use crate::json::{self, JsonError};
use serde_json::{json, Map, Value};

/// Forwarded upstream after the gate.
pub const FORWARDED: [&str; 5] = [
    "SendMessage",
    "SendStreamingMessage",
    "GetTask",
    "CancelTask",
    "SubscribeToTask",
];
/// Answered by the gateway (never reach the upstream as such).
pub const ANSWERED: [&str; 6] = [
    "ListTasks",
    "GetExtendedAgentCard",
    "CreateTaskPushNotificationConfig",
    "GetTaskPushNotificationConfig",
    "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig",
];
/// A2A 0.3 method names: refused (no translation layer, AG3).
pub const LEGACY: [&str; 10] = [
    "message/send",
    "message/stream",
    "tasks/get",
    "tasks/cancel",
    "tasks/resubscribe",
    "tasks/pushNotificationConfig/set",
    "tasks/pushNotificationConfig/get",
    "tasks/pushNotificationConfig/list",
    "tasks/pushNotificationConfig/delete",
    "agent/getAuthenticatedExtendedCard",
];
/// The only A2A version spoken.
pub const VERSION: &str = "1.0";
/// Most bytes of one caller request (AG31).
pub const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;
/// Most bytes of a string id.
pub const MAX_RPC_ID_BYTES: usize = 256;

pub const PARSE_ERROR: i64 = -32700;
pub const INVALID_REQUEST: i64 = -32600;
pub const METHOD_NOT_FOUND: i64 = -32601;
pub const INVALID_PARAMS: i64 = -32602;
pub const REFUSED: i64 = -32000;
pub const TASK_NOT_FOUND: i64 = -32001;
pub const PUSH_NOT_SUPPORTED: i64 = -32003;
pub const UNSUPPORTED_OPERATION: i64 = -32004;
pub const EXTENDED_CARD_NOT_CONFIGURED: i64 = -32007;
pub const VERSION_NOT_SUPPORTED: i64 = -32009;

/// The fixed message for a code (never input).
pub fn message_for(code: i64) -> &'static str {
    match code {
        PARSE_ERROR => "Parse error",
        INVALID_REQUEST => "Invalid request",
        METHOD_NOT_FOUND => "Method not found",
        INVALID_PARAMS => "Invalid params",
        -32603 => "Internal error",
        -32002 => "Task not cancelable",
        -32005 => "Content type not supported",
        -32006 => "Invalid agent response",
        REFUSED => "Refused by AgentQila policy",
        TASK_NOT_FOUND => "Task not found",
        PUSH_NOT_SUPPORTED => "Push notifications not supported",
        UNSUPPORTED_OPERATION => "Unsupported operation",
        EXTENDED_CARD_NOT_CONFIGURED => "Extended agent card not configured",
        VERSION_NOT_SUPPORTED => "Version not supported",
        _ => "Error",
    }
}

/// A JSON-RPC error answer (AG30): fixed message, `error.data` one `google.rpc.ErrorInfo` with the reason code.
pub fn rpc_error(id: &Value, code: i64, reason: &str) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {
        "code": code, "message": message_for(code),
        "data": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                  "domain": "contextcompiler.dev"}]}})
}

/// A refused request: the code, the reason and the id to answer with (null when the request had no valid id).
#[derive(Clone, Debug, PartialEq)]
pub struct Refusal {
    pub code: i64,
    pub reason: &'static str,
    pub id: Value,
}

impl Refusal {
    fn new(code: i64, reason: &'static str, id: Value) -> Self {
        Refusal { code, reason, id }
    }
    /// The JSON-RPC error answer.
    pub fn answer(&self) -> Value {
        rpc_error(&self.id, self.code, self.reason)
    }
}

/// Who acts on an allowed method.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    /// The gate decides the content, then the request goes upstream.
    Forward,
    /// The gateway answers it itself.
    Answer,
}

impl Action {
    pub fn as_str(self) -> &'static str {
        match self {
            Action::Forward => "forward",
            Action::Answer => "answer",
        }
    }
}

/// An allowed request.
#[derive(Clone, Debug, PartialEq)]
pub struct Checked {
    pub id: Value,
    pub method: &'static str,
    pub action: Action,
    /// The params object (empty when absent).
    pub params: Map<String, Value>,
}

/// Whether the `A2A-Version` value names 1.0 (surrounding whitespace ignored; empty or missing means 0.3).
pub fn version_ok(version: Option<&str>) -> bool {
    version.map(str::trim) == Some(VERSION)
}

/// A valid JSON-RPC id: a string of at most 256 bytes or an integer.
fn valid_id(id: &Value) -> bool {
    match id {
        Value::String(s) => s.len() <= MAX_RPC_ID_BYTES,
        Value::Number(n) => n.is_i64() || n.is_u64(),
        _ => false,
    }
}

/// Decides one caller request (see the module documentation).
pub fn check(text: &str, version: Option<&str>) -> Result<Checked, Refusal> {
    if text.len() > MAX_REQUEST_BYTES {
        return Err(Refusal::new(
            INVALID_REQUEST,
            "request_too_large",
            Value::Null,
        ));
    }
    let v = match json::parse(text) {
        Ok(v) => v,
        Err(JsonError::NotJson) => {
            return Err(Refusal::new(PARSE_ERROR, "parse_error", Value::Null))
        }
        Err(JsonError::DuplicateKey) => {
            return Err(Refusal::new(INVALID_REQUEST, "duplicate_key", Value::Null))
        }
    };
    check_value(v, version)
}

/// As [`check`], for a request already parsed strictly.
pub fn check_value(v: Value, version: Option<&str>) -> Result<Checked, Refusal> {
    let mut o = match v {
        Value::Object(o) => o,
        Value::Array(_) => {
            return Err(Refusal::new(
                INVALID_REQUEST,
                "batch_not_supported",
                Value::Null,
            ))
        }
        _ => {
            return Err(Refusal::new(
                INVALID_REQUEST,
                "invalid_request",
                Value::Null,
            ))
        }
    };
    let id = o
        .get("id")
        .filter(|i| valid_id(i))
        .cloned()
        .unwrap_or(Value::Null);
    let invalid = |id: &Value| Refusal::new(INVALID_REQUEST, "invalid_request", id.clone());
    if o.keys()
        .any(|k| !matches!(k.as_str(), "jsonrpc" | "id" | "method" | "params"))
        || o.get("jsonrpc").and_then(Value::as_str) != Some("2.0")
        || id.is_null()
    {
        return Err(invalid(&id));
    }
    let method = match o.get("method") {
        Some(Value::String(m)) => m.clone(),
        _ => return Err(invalid(&id)),
    };
    let params = match o.remove("params") {
        None => Map::new(),
        Some(Value::Object(p)) => p,
        Some(_) => return Err(Refusal::new(INVALID_PARAMS, "invalid_params", id)),
    };
    if !version_ok(version) {
        return Err(Refusal::new(
            VERSION_NOT_SUPPORTED,
            "version_not_supported",
            id,
        ));
    }
    if let Some(m) = FORWARDED.iter().find(|m| **m == method) {
        return Ok(Checked {
            id,
            method: m,
            action: Action::Forward,
            params,
        });
    }
    if let Some(m) = ANSWERED.iter().find(|m| **m == method) {
        return Ok(Checked {
            id,
            method: m,
            action: Action::Answer,
            params,
        });
    }
    let reason = if LEGACY.contains(&method.as_str()) {
        "a2a_0_3_method"
    } else {
        "method_not_found"
    };
    Err(Refusal::new(METHOD_NOT_FOUND, reason, id))
}

#[cfg(test)]
mod tests {
    use super::*;

    const REQ: &str = r#"{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{}}"#;

    #[test]
    fn allowed_methods() {
        let c = check(REQ, Some("1.0")).unwrap();
        assert_eq!((c.method, c.action), ("SendMessage", Action::Forward));
        let c = check(
            r#"{"jsonrpc":"2.0","id":"x","method":"ListTasks"}"#,
            Some(" 1.0 "),
        )
        .unwrap();
        assert_eq!(c.action, Action::Answer);
    }

    #[test]
    fn refusals() {
        let r = |t: &str, v: Option<&str>| check(t, v).unwrap_err();
        assert_eq!(r(REQ, None).code, VERSION_NOT_SUPPORTED);
        assert_eq!(r(REQ, Some("0.3")).code, VERSION_NOT_SUPPORTED);
        assert_eq!(r("[]", Some("1.0")).reason, "batch_not_supported");
        assert_eq!(r("{", Some("1.0")).code, PARSE_ERROR);
        let dup = r#"{"jsonrpc":"2.0","id":1,"method":"GetTask","method":"SendMessage"}"#;
        assert_eq!(r(dup, Some("1.0")).reason, "duplicate_key");
        let legacy = r#"{"jsonrpc":"2.0","id":1,"method":"message/send"}"#;
        assert_eq!(r(legacy, Some("1.0")).reason, "a2a_0_3_method");
        let note = r#"{"jsonrpc":"2.0","method":"SendMessage"}"#;
        assert_eq!(r(note, Some("1.0")).reason, "invalid_request");
        let big = format!(
            r#"{{"jsonrpc":"2.0","id":"{}","method":"GetTask"}}"#,
            "x".repeat(300)
        );
        assert_eq!(r(&big, Some("1.0")).id, Value::Null);
    }
}
