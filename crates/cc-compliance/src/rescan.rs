//! The scheduled rescan decision. The host reads two settings (`CC_COMPLIANCE_RESCAN`, `CC_COMPLIANCE_RESCAN_INTERVAL_S`) and the time of
//! the newest scan of one (framework, scope); this says whether a rescan is due. Off unless the setting is exactly `on`.
use serde_json::{json, Value};

/// Interval used when the setting is blank or not a number (daily).
pub const DEFAULT_INTERVAL_S: i64 = 86_400;
/// Shortest interval allowed (one hour); a shorter value is raised to it.
pub const MIN_INTERVAL_S: i64 = 3_600;
/// Longest interval allowed (thirty days); a longer value is lowered to it.
pub const MAX_INTERVAL_S: i64 = 30 * 86_400;

/// The effective interval for a raw setting value.
pub fn interval(raw: &Value) -> i64 {
    let n = match raw {
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
        Value::String(t) => t.trim().parse::<i64>().ok(),
        _ => None,
    };
    n.map(|n| n.clamp(MIN_INTERVAL_S, MAX_INTERVAL_S)).unwrap_or(DEFAULT_INTERVAL_S)
}

/// `{setting, interval_s, last_scan_at?, now}` to `{enabled, interval_s, due}`. A scope never scanned is due at once; a clock that went
/// backwards (last scan in the future) is not due until the interval has passed from that time.
pub fn due(v: &Value) -> Value {
    let enabled = v.get("setting").and_then(Value::as_str).map(|s| s.trim().eq_ignore_ascii_case("on")).unwrap_or(false);
    let every = interval(v.get("interval_s").unwrap_or(&Value::Null));
    let now = v.get("now").and_then(Value::as_i64).unwrap_or(0);
    let due = enabled && match v.get("last_scan_at").and_then(Value::as_i64) {
        None => true,
        Some(last) => now - last >= every,
    };
    json!({"enabled": enabled, "interval_s": every, "due": due})
}
