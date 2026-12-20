//! The OUT-OF-PROCESS contract, version 1 (tier C): an extension is a small HTTP server of its own; this install calls it.
//! Everything that DECIDES lives here: the signed request, the per-kind response schema, the egress check, and what a
//! failure does. The host does the I/O (it opens the socket, reads the clock, reads the secret).
//!
//! Endpoints under the manifest `remote.endpoint` (all POST except health; JSON; UTF-8):
//!   GET  /v1/health  -> `{"ok": true, "contract": 1}`
//!   POST /v1/event   (kind connector: sink, alert, audit_stream) -> `{"ok": true}` or `{"ok": false, "retry": bool, "error": "..."}`
//!   POST /v1/judge   (kind judge)      -> `{"ok": true, "score": 0..1, "label"?: "...", "reason"?: "..."}`
//!   POST /v1/enrich  (kind enrichment) -> `{"ok": true, "fields": {"key": scalar, ...}}`
//! Request body: `{"contract": 1, "kind", "call_id", "ts", "extension", "group", "data": {...}}`. `data` is METADATA only: content-like
//! keys are removed unless `content.read` is granted, and a group the extension has no `data.read:<group>` for is refused.
//! Headers: `X-CC-Contract`, `X-CC-Timestamp` (unix seconds), `X-CC-Call-Id`, `X-CC-Signature: v1=<hex HMAC-SHA256(secret, "{ts}.{call_id}.{body}")>`.
//! An extension MUST reject a missing or wrong signature (401) and a timestamp more than 300 seconds off (401).
use crate::integrity::hex;
use crate::manifest::CONTRACT;
use crate::perm::{self, Perm};
use cc_integrations::egress::{check_target, split, Target};
use cc_integrations::retry::{retry_plan, Next, Outcome, Policy};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

/// Largest response body accepted.
pub const MAX_RESPONSE: usize = 64 * 1024;
/// Allowed clock skew for a signed call.
pub const TOLERANCE_S: u64 = 300;
/// Default call timeout.
pub const DEFAULT_TIMEOUT_MS: u64 = 2000;
const CONTENT_KEYS: &[&str] = &["prompt", "completion", "messages", "content", "text", "input", "output", "response", "system", "body"];

/// HMAC-SHA256 (RFC 2104) over sha2.
pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        k[..32].copy_from_slice(&Sha256::digest(key));
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let mut ipad = [0x36u8; 64];
    let mut opad = [0x5cu8; 64];
    for i in 0..64 {
        ipad[i] ^= k[i];
        opad[i] ^= k[i];
    }
    let mut h = Sha256::new();
    h.update(ipad);
    h.update(msg);
    let inner = h.finalize();
    let mut o = Sha256::new();
    o.update(opad);
    o.update(inner);
    o.finalize().into()
}

fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |d, (x, y)| d | (x ^ y)) == 0
}

/// The signature header value for a call.
pub fn signature(secret: &str, ts: u64, call_id: &str, body: &str) -> String {
    format!("v1={}", hex(&hmac_sha256(secret.as_bytes(), format!("{ts}.{call_id}.{body}").as_bytes())))
}

/// The headers a host sends: `{X-CC-Contract, X-CC-Timestamp, X-CC-Call-Id, X-CC-Signature}`.
pub fn headers_value(secret: &str, ts: u64, call_id: &str, body: &str) -> Value {
    json!({"X-CC-Contract": CONTRACT.to_string(), "X-CC-Timestamp": ts.to_string(), "X-CC-Call-Id": call_id,
           "X-CC-Signature": signature(secret, ts, call_id, body)})
}

/// What an extension (or the conformance harness) runs to verify an incoming call. `Err(code)`: `missing_header`,
/// `bad_timestamp`, `stale_timestamp`, `bad_signature`.
pub fn verify_call(secret: &str, ts: &str, call_id: &str, sig: &str, body: &str, now: u64) -> Result<(), &'static str> {
    if ts.is_empty() || call_id.is_empty() || sig.is_empty() {
        return Err("missing_header");
    }
    let t: u64 = ts.parse().map_err(|_| "bad_timestamp")?;
    if now.abs_diff(t) > TOLERANCE_S {
        return Err("stale_timestamp");
    }
    let want = signature(secret, t, call_id, body);
    if ct_eq(want.as_bytes(), sig.as_bytes()) { Ok(()) } else { Err("bad_signature") }
}

fn strip_content(v: &Value) -> Value {
    match v {
        Value::Object(m) => Value::Object(m.iter().filter(|(k, _)| !CONTENT_KEYS.contains(&k.to_ascii_lowercase().as_str())).map(|(k, x)| (k.clone(), strip_content(x))).collect()),
        Value::Array(a) => Value::Array(a.iter().map(strip_content).collect()),
        other => other.clone(),
    }
}

/// The path of a kind's call.
pub fn path_for(kind: &str) -> Option<&'static str> {
    match kind {
        "connector" => Some("/v1/event"),
        "judge" => Some("/v1/judge"),
        "enrichment" => Some("/v1/enrich"),
        _ => None,
    }
}

/// Build the call body for `{kind, extension, call_id, ts, group, data, permissions[]}`; `Err` is a stable code. Data minimisation:
/// the group must be granted (`data.read:<group>`), and content-like keys are removed unless `content.read` is granted.
pub fn prepare_value(v: &Value) -> Result<Value, &'static str> {
    let g = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("");
    let plist: Vec<String> = v.get("permissions").and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default();
    let perms = perm::parse_all(&plist).map_err(|(_, c)| c)?;
    if path_for(g("kind")).is_none() {
        return Err("bad_kind");
    }
    let group = g("group");
    if !perms.contains(&Perm::DataRead(group.to_string())) {
        return Err("group_not_granted");
    }
    let data = v.get("data").cloned().unwrap_or(json!({}));
    let data = if perms.contains(&Perm::ContentRead) && v.get("content_allowed").and_then(Value::as_bool).unwrap_or(false) { data } else { strip_content(&data) };
    Ok(json!({"contract": CONTRACT, "kind": g("kind"), "call_id": g("call_id"), "ts": v.get("ts").and_then(Value::as_u64).unwrap_or(0),
              "extension": g("extension"), "group": group, "data": data}))
}

fn bad(code: &str, msg: &str) -> Value {
    json!({"code": code, "message": msg})
}

/// Validate a response. `kind` is `health`, `connector`, `judge` or `enrichment`. Output `{ok, errors[], retry, result}`: `ok` is
/// true only for a schema-valid success; `retry` is true for a schema-valid `ok: false` the extension marked retryable.
pub fn response_value(kind: &str, status: u64, body: &str, extension_id: &str) -> Value {
    let mut errors: Vec<Value> = Vec::new();
    if !(200..300).contains(&status) {
        return json!({"ok": false, "errors": [bad("http_status", "the extension answered with an error status")], "retry": status >= 500 || status == 429, "result": null});
    }
    if body.len() > MAX_RESPONSE {
        return json!({"ok": false, "errors": [bad("too_large", "the response is larger than 64 KiB")], "retry": false, "result": null});
    }
    let Ok(Value::Object(o)) = serde_json::from_str::<Value>(body) else {
        return json!({"ok": false, "errors": [bad("not_json_object", "the response must be a JSON object")], "retry": false, "result": null});
    };
    let Some(success) = o.get("ok").and_then(Value::as_bool) else {
        return json!({"ok": false, "errors": [bad("missing_ok", "the response needs a boolean `ok`")], "retry": false, "result": null});
    };
    if !success {
        let err_ok = o.get("error").is_none_or(|e| e.as_str().is_some_and(|s| s.len() <= 200));
        if !err_ok {
            errors.push(bad("bad_error", "`error` is a text of at most 200 characters"));
        }
        return json!({"ok": false, "errors": errors, "retry": o.get("retry").and_then(Value::as_bool).unwrap_or(false), "result": null, "declared_failure": true});
    }
    let mut result = Value::Null;
    match kind {
        "health" => {
            if o.get("contract").and_then(Value::as_u64) != Some(CONTRACT) {
                errors.push(bad("contract_mismatch", "health must report contract 1"));
            }
        }
        "connector" => {}
        "judge" => {
            match o.get("score").and_then(Value::as_f64) {
                Some(s) if (0.0..=1.0).contains(&s) => {
                    let mut r = Map::new();
                    r.insert("score".into(), json!(s));
                    for (k, max) in [("label", 60usize), ("reason", 500)] {
                        match o.get(k) {
                            None => {}
                            Some(Value::String(t)) if t.len() <= max => {
                                r.insert(k.into(), json!(t));
                            }
                            Some(_) => errors.push(bad("bad_field", &format!("`{k}` is a text of at most {max} characters"))),
                        }
                    }
                    result = Value::Object(r);
                }
                _ => errors.push(bad("bad_score", "`score` is a number from 0 to 1")),
            }
        }
        "enrichment" => match o.get("fields").and_then(Value::as_object) {
            Some(f) if f.len() <= 20 => {
                let mut r = Map::new();
                for (k, x) in f {
                    let key_ok = k.len() <= 40 && k.starts_with(|c: char| c.is_ascii_lowercase()) && k.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_');
                    let val_ok = match x {
                        Value::String(s) => s.len() <= 200,
                        Value::Number(_) | Value::Bool(_) => true,
                        _ => false,
                    };
                    if key_ok && val_ok {
                        r.insert(format!("ext.{extension_id}.{k}"), x.clone());
                    } else {
                        errors.push(bad("bad_field", "fields are lower_snake keys with a short text, number or boolean value"));
                    }
                }
                result = Value::Object(r);
            }
            _ => errors.push(bad("bad_fields", "`fields` is an object of at most 20 entries")),
        },
        _ => errors.push(bad("bad_kind", "unknown kind")),
    }
    json!({"ok": errors.is_empty(), "errors": errors, "retry": false, "result": if errors.is_empty() { result } else { Value::Null }})
}

/// The egress verdict for a call or a redirect hop: the host must be one the manifest declared (`hosts`), then the connector
/// egress rules apply (metadata, link-local, private ranges in shared mode...). `{ok, reason}`.
pub fn egress_value(hosts: &[String], url: &str, shared: bool) -> Value {
    let Some((_, host, _)) = split(url) else { return json!({"ok": false, "reason": "bad_url"}) };
    if !hosts.iter().any(|h| h.eq_ignore_ascii_case(&host)) {
        return json!({"ok": false, "reason": "egress_undeclared"});
    }
    match check_target(url, shared) {
        Target::Refused(r) => json!({"ok": false, "reason": r}),
        Target::Connect(ip) => json!({"ok": true, "plan": "connect", "ip": ip}),
        Target::Resolve { loopback_only } => json!({"ok": true, "plan": "resolve", "loopback_only": loopback_only}),
    }
}

/// What a failed (or successful) call does to the request path. Input `{kind: connector|judge|enrichment, failure_mode: open|closed,
/// outcome: ok|timeout|network|refused|http:N|bad_response, attempt, first_at_ms, now_ms, jitter_seed}`. Output
/// `{action: proceed|skip|block|retry|dead_letter, at_ms?, delay_ms?, reason, error_class}`.
/// Fail-open (the default): the request is NEVER blocked; a judge or enrichment is skipped; a sink is retried then dead-lettered.
/// Fail-closed exists for audit sinks only and blocks the audited action when the event cannot be delivered.
pub fn failure_value(v: &Value) -> Value {
    let g = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("");
    let n = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let raw = g("outcome");
    let outcome = if raw == "bad_response" { Outcome::Http(502) } else { Outcome::parse(raw) };
    let class = if raw == "bad_response" { "bad_response" } else { outcome.error_class() };
    if outcome == Outcome::Ok {
        return json!({"action": "proceed", "reason": "ok", "error_class": ""});
    }
    let closed = g("failure_mode") == "closed" && g("kind") == "connector";
    let is_sink = g("kind") == "connector";
    if is_sink {
        match retry_plan(&Policy::default(), n("attempt").max(1) as u32, outcome, n("first_at_ms"), n("now_ms"), n("jitter_seed")) {
            Next::Retry { at_ms, delay_ms } => return json!({"action": "retry", "at_ms": at_ms, "delay_ms": delay_ms, "reason": "retrying", "error_class": class}),
            Next::DeadLetter(r) => {
                let action = if closed { "block" } else { "dead_letter" };
                return json!({"action": action, "reason": r, "error_class": class});
            }
            Next::Done => return json!({"action": "proceed", "reason": "ok", "error_class": ""}),
        }
    }
    // judge and enrichment are inline: no retry on the request path
    json!({"action": "skip", "reason": "failed_open", "error_class": class})
}
