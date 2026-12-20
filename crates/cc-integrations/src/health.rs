//! Per-connector health: the counters a host keeps and the state Rust derives from them. Counters copy the OTel exporter
//! accounting (`cc.otel.dropped` style): queued, dropped, dead-lettered, delivered, last ok, last error class.
use serde_json::{json, Value};

/// The counters.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Counters {
    /// The connector is enabled.
    pub enabled: bool,
    /// Events waiting.
    pub queued: u64,
    /// Events dropped (fail-open full buffer).
    pub dropped: u64,
    /// Events dead-lettered.
    pub dead_lettered: u64,
    /// Events delivered.
    pub delivered: u64,
    /// Last success (epoch ms).
    pub last_ok_ms: Option<u64>,
    /// Last failure (epoch ms).
    pub last_error_ms: Option<u64>,
    /// Last failure class (never a message).
    pub last_error_class: String,
}

/// `disabled`, `idle` (enabled, nothing sent yet), `healthy`, `degraded` (drops or dead letters, but the last attempt
/// worked) or `failing` (the last attempt failed).
pub fn state(c: &Counters) -> &'static str {
    if !c.enabled {
        return "disabled";
    }
    let failing = match (c.last_error_ms, c.last_ok_ms) {
        (Some(e), Some(o)) => e > o,
        (Some(_), None) => true,
        _ => false,
    };
    if failing {
        "failing"
    } else if c.dropped > 0 || c.dead_lettered > 0 {
        "degraded"
    } else if c.last_ok_ms.is_none() && c.delivered == 0 {
        "idle"
    } else {
        "healthy"
    }
}

/// JSON entry: counters in, `{state, queued, dropped, dead_lettered, delivered, last_ok_ms, last_error_ms, last_error_class}` out.
pub fn health_value(v: &Value) -> Value {
    let n = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let o = |k: &str| v.get(k).and_then(Value::as_u64);
    let c = Counters {
        enabled: v.get("enabled").and_then(Value::as_bool).unwrap_or(false),
        queued: n("queued"), dropped: n("dropped"), dead_lettered: n("dead_lettered"), delivered: n("delivered"),
        last_ok_ms: o("last_ok_ms"), last_error_ms: o("last_error_ms"),
        last_error_class: crate::deadletter::ERROR_CLASSES.iter().find(|e| Some(**e) == v.get("last_error_class").and_then(Value::as_str)).map_or("", |e| *e).to_string(),
    };
    json!({"state": state(&c), "queued": c.queued, "dropped": c.dropped, "dead_lettered": c.dead_lettered, "delivered": c.delivered,
           "last_ok_ms": c.last_ok_ms, "last_error_ms": c.last_error_ms, "last_error_class": c.last_error_class,
           "evidence_may_be_lost": c.dropped > 0})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn health_states() {
        let mut c = Counters { enabled: false, ..Default::default() };
        assert_eq!(state(&c), "disabled");
        c.enabled = true;
        assert_eq!(state(&c), "idle");
        c.delivered = 3;
        c.last_ok_ms = Some(10);
        assert_eq!(state(&c), "healthy");
        c.dropped = 1;
        assert_eq!(state(&c), "degraded");
        c.last_error_ms = Some(20);
        assert_eq!(state(&c), "failing");
        c.last_ok_ms = Some(30);
        assert_eq!(state(&c), "degraded");
    }

    #[test]
    fn error_class_is_from_the_closed_set() {
        let h = health_value(&json!({"enabled": true, "last_error_ms": 5, "last_error_class": "secret in message"}));
        assert_eq!(h["last_error_class"], "");
        assert_eq!(h["state"], "failing");
    }
}
