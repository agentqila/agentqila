//! Dead letters are METADATA ONLY: the connector, an event id, the event class, an error class, the attempt count and a
//! time. There is no field that can hold payload content: input is parsed with unknown fields denied, ids are limited
//! to a safe alphabet and length, and the error class comes from a closed set.
use serde::Deserialize;
use serde_json::{json, Value};

/// The error classes a dead letter may carry.
pub const ERROR_CLASSES: [&str; 10] = ["auth", "rate_limited", "server_error", "rejected", "timeout", "network", "refused", "unknown", "bad_response", "secret_unavailable"];
/// Why an event was dead-lettered.
pub const REASONS: [&str; 7] = ["attempts_exhausted", "not_retryable", "expired", "refused", "retry_after_too_long", "bad_response", "too_many_pages"];
const EVENT_CLASSES: [&str; 8] = ["alert", "test", "trace", "metric", "log", "audit", "guard", "usage_pull"];

/// What a host reports for a failed event. Unknown fields are an error, so payload content cannot ride along.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Report {
    /// The connector instance.
    pub connector_id: String,
    /// The event's id (an audit row id, a run id).
    pub event_id: String,
    /// The event class.
    pub event_class: String,
    /// The error class.
    pub error_class: String,
    /// The reason.
    pub reason: String,
    /// Attempts made.
    pub attempts: u32,
    /// When (epoch milliseconds).
    pub at_ms: u64,
}

/// The stored record: exactly these fields.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeadLetter {
    /// The connector instance.
    pub connector_id: String,
    /// Safe event id.
    pub event_id: String,
    /// Event class from the closed set.
    pub event_class: String,
    /// Error class from the closed set.
    pub error_class: String,
    /// Reason from the closed set.
    pub reason: String,
    /// Attempts made.
    pub attempts: u32,
    /// When.
    pub at_ms: u64,
}

fn safe_id(s: &str) -> String {
    let ok = !s.is_empty() && s.len() <= 80 && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | ':' | '-'));
    if ok { s.to_string() } else { "unsafe-id".to_string() }
}

/// Build the record from a report: ids and classes are forced into their safe forms.
pub fn build(r: &Report) -> DeadLetter {
    let pick = |v: &str, set: &[&str], d: &str| if set.contains(&v) { v.to_string() } else { d.to_string() };
    DeadLetter {
        connector_id: safe_id(&r.connector_id),
        event_id: safe_id(&r.event_id),
        event_class: pick(&r.event_class, &EVENT_CLASSES, "alert"),
        error_class: pick(&r.error_class, &ERROR_CLASSES, "unknown"),
        reason: pick(&r.reason, &REASONS, "attempts_exhausted"),
        attempts: r.attempts.min(1000),
        at_ms: r.at_ms,
    }
}

/// JSON entry.
pub fn build_value(v: &Value) -> Result<Value, String> {
    let r: Report = serde_json::from_value(v.clone()).map_err(|_| "a dead letter holds metadata only: connector_id, event_id, event_class, error_class, reason, attempts, at_ms".to_string())?;
    let d = build(&r);
    Ok(json!({"connector_id": d.connector_id, "event_id": d.event_id, "event_class": d.event_class, "error_class": d.error_class,
              "reason": d.reason, "attempts": d.attempts, "at_ms": d.at_ms}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dead_letter_metadata_only() {
        let ok = json!({"connector_id": "c1", "event_id": "evt-1", "event_class": "alert", "error_class": "timeout", "reason": "attempts_exhausted", "attempts": 4, "at_ms": 5});
        let out = build_value(&ok).unwrap();
        let mut keys: Vec<_> = out.as_object().unwrap().keys().cloned().collect();
        keys.sort();
        assert_eq!(keys, ["at_ms", "attempts", "connector_id", "error_class", "event_class", "event_id", "reason"]);
        // a payload, a body or any extra field is refused outright
        for extra in ["payload", "body", "message", "text", "prompt"] {
            let mut bad = ok.clone();
            bad[extra] = json!("customer data");
            assert!(build_value(&bad).is_err(), "{extra}");
        }
        // content smuggled through an id or a class is neutralised
        let mut sneaky = ok.clone();
        sneaky["event_id"] = json!("the customer said: my password is hunter2");
        sneaky["error_class"] = json!("HTTP 500: body contained secret");
        let out = build_value(&sneaky).unwrap();
        assert_eq!(out["event_id"], "unsafe-id");
        assert_eq!(out["error_class"], "unknown");
        assert!(!out.to_string().contains("hunter2"));
    }
}
