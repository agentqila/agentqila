//! Client-reported tool events: a machine (a hook, a wrapper) says a tool ran, independent of the proxy's inference
//! from the next request's `tool_result` ([`crate::classify`]). Audit and gap checking, best effort, not signed.
//!
//! The record is content free. Allowed fields only (anything else, such as `command`, `args`, `path` or `output`, is
//! refused, never dropped silently): `client`, `client_version`, `session_id`, `tool_use_id`, `tool`,
//! `command_class`, `phase`, `duration_ms`, `ts_ms`. The client's own session id is stored only as a digest
//! (`s_` + 16 hex of SHA-256), never raw. The tool leaves through [`crate::guard::bounded_tool`], the command class
//! must be one of [`crate::catalog::command_classes`].
//!
//! Not part of the OpenTelemetry export: these records go to the local database only, so the export data sheet is
//! unchanged. A change to this vocabulary is a change to `docs/client-tool-events.md`.
use crate::catalog::command_classes;
use crate::guard::bounded_tool;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

/// Clients a record may name (a bounded vocabulary; anything else reports as `other`).
pub const CLIENT_EVENT_CLIENTS: [&str; 4] = ["claude_code", "codex", "cursor", "other"];
/// Lifecycle phases.
pub const CLIENT_EVENT_PHASES: [&str; 5] = ["started", "succeeded", "failed", "denied", "interrupted"];
/// The only fields a record may carry.
pub const CLIENT_EVENT_FIELDS: [&str; 9] =
    ["client", "client_version", "session_id", "tool_use_id", "tool", "command_class", "phase", "duration_ms", "ts_ms"];
/// Most records in one batch.
pub const MAX_BATCH: usize = 50;
/// Longest raw session id accepted (it is digested, never stored).
pub const MAX_SESSION_ID: usize = 128;
/// Longest tool_use_id accepted.
pub const MAX_TOOL_USE_ID: usize = 64;
/// Longest tool name accepted before bounding.
pub const MAX_TOOL: usize = 128;
/// Longest duration accepted (24 hours).
pub const MAX_DURATION_MS: u64 = 86_400_000;

fn word(s: &str, max: usize, allow: impl Fn(char) -> bool) -> bool {
    !s.is_empty() && s.len() <= max && s.chars().all(allow)
}

/// Digest of a client session id as stored: `s_` + the first 16 hex characters of its SHA-256.
pub fn session_digest(session_id: &str) -> String {
    let h = Sha256::digest(session_id.as_bytes());
    let mut out = String::from("s_");
    for b in &h[..8] {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn str_field<'a>(m: &'a Map<String, Value>, k: &str) -> Result<Option<&'a str>, String> {
    match m.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.as_str())),
        Some(_) => Err(format!("{k} must be a string")),
    }
}

fn int_field(m: &Map<String, Value>, k: &str) -> Result<Option<u64>, String> {
    match m.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v.as_u64().map(Some).ok_or_else(|| format!("{k} must be a non-negative integer")),
    }
}

/// Validates one record and returns its normalized, storable form:
/// `{client, client_version, session_id (digest), tool_use_id, tool, command_class, phase, duration_ms|null, ts_ms|null}`.
/// Errors are fixed messages naming the field, never the value.
pub fn validate(rec: &Value) -> Result<Value, String> {
    let m = rec.as_object().ok_or("a record must be an object")?;
    for k in m.keys() {
        if !CLIENT_EVENT_FIELDS.contains(&k.as_str()) {
            return Err(format!("unknown field {}", if k.len() <= 32 { k.as_str() } else { "(too long)" }));
        }
    }
    let client = str_field(m, "client")?.ok_or("client is required")?;
    if !CLIENT_EVENT_CLIENTS.contains(&client) {
        return Err("client is not in the vocabulary".into());
    }
    let version = str_field(m, "client_version")?.unwrap_or("");
    if !version.is_empty() && !word(version, 32, |c| c.is_ascii_alphanumeric() || ".-+".contains(c)) {
        return Err("client_version is malformed or too long".into());
    }
    let session = str_field(m, "session_id")?.unwrap_or("");
    if session.len() > MAX_SESSION_ID || session.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err("session_id is malformed or too long".into());
    }
    let tuid = str_field(m, "tool_use_id")?.unwrap_or("");
    if !tuid.is_empty() && !word(tuid, MAX_TOOL_USE_ID, |c| c.is_ascii_alphanumeric() || "_-:.".contains(c)) {
        return Err("tool_use_id is malformed or too long".into());
    }
    let tool = str_field(m, "tool")?.ok_or("tool is required")?;
    if tool.is_empty() || tool.len() > MAX_TOOL || tool.chars().any(|c| c.is_control()) {
        return Err("tool is empty, malformed or too long".into());
    }
    let class = str_field(m, "command_class")?.unwrap_or("");
    if !class.is_empty() && !command_classes().iter().any(|c| c == class) {
        return Err("command_class is not in the vocabulary".into());
    }
    let phase = str_field(m, "phase")?.ok_or("phase is required")?;
    if !CLIENT_EVENT_PHASES.contains(&phase) {
        return Err("phase is not in the vocabulary".into());
    }
    let duration = int_field(m, "duration_ms")?;
    if duration.is_some_and(|d| d > MAX_DURATION_MS) {
        return Err("duration_ms is out of range".into());
    }
    let ts = int_field(m, "ts_ms")?;
    // a command class only describes a shell tool; for any other tool it is refused rather than guessed
    let bounded = bounded_tool(tool);
    if !class.is_empty() && !matches!(bounded.as_str(), "Bash" | "shell" | "local_shell") {
        return Err("command_class is only valid for a shell tool".into());
    }
    Ok(json!({
        "client": client, "client_version": version,
        "session_id": if session.is_empty() { String::new() } else { session_digest(session) },
        "tool_use_id": tuid, "tool": bounded, "command_class": class, "phase": phase,
        "duration_ms": duration, "ts_ms": ts,
    }))
}

/// Validates a request body: one record (an object) or a batch (an array of at most [`MAX_BATCH`]).
/// Returns `{"records": [normalized...], "errors": [{"index", "error"}...]}`; a body that is neither, an empty batch
/// or a batch over the limit is `Err`.
pub fn validate_body(body: &Value) -> Result<Value, String> {
    let items: Vec<&Value> = match body {
        Value::Array(a) => {
            if a.is_empty() {
                return Err("empty batch".into());
            }
            if a.len() > MAX_BATCH {
                return Err(format!("batch over {MAX_BATCH} records"));
            }
            a.iter().collect()
        }
        Value::Object(_) => vec![body],
        _ => return Err("expected an object or an array of objects".into()),
    };
    let (mut ok, mut errors) = (Vec::new(), Vec::new());
    for (i, r) in items.into_iter().enumerate() {
        match validate(r) {
            Ok(v) => ok.push(v),
            Err(e) => errors.push(json!({"index": i, "error": e})),
        }
    }
    Ok(json!({"records": ok, "errors": errors}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base() -> Value {
        json!({"client": "claude_code", "client_version": "2.1.0", "session_id": "abc-123", "tool_use_id": "toolu_01A",
               "tool": "Bash", "command_class": "git status", "phase": "succeeded", "duration_ms": 120})
    }

    #[test]
    fn a_valid_record_is_normalized_and_the_session_is_digested() {
        let v = validate(&base()).unwrap();
        assert_eq!(v["tool"], "Bash");
        assert_eq!(v["command_class"], "git status");
        let s = v["session_id"].as_str().unwrap();
        assert!(s.starts_with("s_") && s.len() == 18 && !s.contains("abc"), "{s}");
        assert_eq!(s, session_digest("abc-123"));
        assert!(v["ts_ms"].is_null());
    }

    #[test]
    fn content_fields_are_refused_not_dropped() {
        for k in ["command", "args", "path", "output", "tool_input", "tool_response", "cwd", "extra"] {
            let mut r = base();
            r[k] = json!("secret text");
            let e = validate(&r).unwrap_err();
            assert!(e.starts_with("unknown field"), "{k}: {e}");
            assert!(!e.contains("secret text"));
        }
    }

    #[test]
    fn vocabularies_and_sizes_are_enforced() {
        let bad = |k: &str, v: Value| {
            let mut r = base();
            r[k] = v;
            validate(&r).is_err()
        };
        assert!(bad("client", json!("vim")));
        assert!(bad("phase", json!("done")));
        assert!(bad("command_class", json!("rm -rf /")));
        assert!(bad("client_version", json!("1.0 beta")));
        assert!(bad("session_id", json!("x".repeat(129))));
        assert!(bad("session_id", json!("a b")));
        assert!(bad("tool_use_id", json!("a".repeat(65))));
        assert!(bad("tool_use_id", json!("has space")));
        assert!(bad("tool", json!("T".repeat(129))));
        assert!(bad("duration_ms", json!(MAX_DURATION_MS + 1)));
        assert!(bad("duration_ms", json!(-1)));
        assert!(bad("duration_ms", json!("5")));
        assert!(validate(&json!({"client": "codex", "phase": "started"})).is_err());
        assert!(validate(&json!([1])).is_err());
    }

    #[test]
    fn a_command_class_needs_a_shell_tool_and_tools_are_bounded() {
        let mut r = base();
        r["tool"] = json!("Read");
        assert!(validate(&r).is_err());
        let mut r = base();
        r["tool"] = json!("mcp__github__create_issue");
        r["command_class"] = json!("");
        assert_eq!(validate(&r).unwrap()["tool"], "mcp:github");
        let mut r = base();
        r["tool"] = json!("my_private_tool");
        r["command_class"] = json!("");
        assert_eq!(validate(&r).unwrap()["tool"], "other");
        let mut r = base();
        r["tool"] = json!("shell");
        r["client"] = json!("codex");
        assert!(validate(&r).is_ok());
    }

    #[test]
    fn a_batch_keeps_good_records_reports_bad_ones_and_is_capped() {
        let mut bad = base();
        bad["phase"] = json!("nope");
        let out = validate_body(&json!([base(), bad])).unwrap();
        assert_eq!(out["records"].as_array().unwrap().len(), 1);
        assert_eq!(out["errors"][0]["index"], 1);
        let big: Vec<Value> = (0..51).map(|_| base()).collect();
        assert!(validate_body(&Value::Array(big)).is_err());
        assert!(validate_body(&json!([])).is_err());
        assert!(validate_body(&json!("x")).is_err());
        assert_eq!(validate_body(&base()).unwrap()["records"].as_array().unwrap().len(), 1);
    }
}
