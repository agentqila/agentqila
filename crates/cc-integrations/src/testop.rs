//! The Test operation, content-free. Rust plans it (which marker event to send, whether the target is allowed) and
//! classifies the host's result (ok, latency bucket, error class). The host sends one synthetic marker event and reads
//! only the status code back: never the destination's data.
use crate::{egress, envelope, retry::Outcome};
use serde_json::{json, Value};

/// The latency bucket for a measured time.
pub fn latency_bucket(ms: u64) -> &'static str {
    match ms {
        0..=99 => "lt_100ms",
        100..=499 => "lt_500ms",
        500..=1999 => "lt_2s",
        _ => "gte_2s",
    }
}

/// `{ok, target, envelope?, error_class?}`: the synthetic event for this kind, or why it cannot be sent. `config` must
/// already be validated. A secret-reference URL (`webhook_url`) cannot be checked here: the host resolves it and then
/// calls `check_target`; `needs_url_ref` names the field.
pub fn plan_value(kind_id: &str, config: &Value, shared: bool) -> Value {
    let Some(kind) = crate::kind::find(kind_id) else { return json!({"ok": false, "error_class": "unknown_kind"}) };
    if kind_id == "otlp_export" {
        // the exporter has no per-event envelope; the host sends an empty OTLP logs request to the endpoint
        let url = config.get("endpoint").and_then(Value::as_str).unwrap_or("");
        return match egress::check_target(url, shared) {
            egress::Target::Refused(r) => json!({"ok": false, "error_class": "refused", "reason": r}),
            _ => {
                // a bare endpoint is the receiver's base: probe its logs path with an empty request
                let bare = url.split_once("://").is_some_and(|(_, r)| !r.trim_end_matches('/').contains('/'));
                let probe = if bare { format!("{}/v1/logs", url.trim_end_matches('/')) } else { url.to_string() };
                json!({"ok": true, "mode": "otlp_probe", "url": probe})
            }
        };
    }
    let marker = "cc-test";
    let env = match envelope::envelope_value(kind.id, config, &json!({"class": "test", "marker": marker})) {
        Ok(e) => e,
        Err(_) => return json!({"ok": false, "error_class": "no_envelope"}),
    };
    if let Some(url) = config.get("url").and_then(Value::as_str) {
        return match egress::check_target(url, shared) {
            egress::Target::Refused(r) => json!({"ok": false, "error_class": "refused", "reason": r}),
            _ => json!({"ok": true, "mode": "post", "url": url, "envelope": env}),
        };
    }
    json!({"ok": true, "mode": "post", "needs_url_ref": "webhook_url", "envelope": env})
}

/// Classify what the host saw: `{outcome: "http:200"|"timeout"|..., latency_ms}` -> `{ok, latency_bucket, error_class}`.
pub fn classify_value(v: &Value) -> Value {
    let outcome = Outcome::parse(v.get("outcome").and_then(Value::as_str).unwrap_or("network"));
    let ms = v.get("latency_ms").and_then(Value::as_u64).unwrap_or(0);
    json!({"ok": outcome == Outcome::Ok, "latency_bucket": latency_bucket(ms), "error_class": outcome.error_class()})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn latency_buckets() {
        assert_eq!(latency_bucket(0), "lt_100ms");
        assert_eq!(latency_bucket(99), "lt_100ms");
        assert_eq!(latency_bucket(100), "lt_500ms");
        assert_eq!(latency_bucket(1999), "lt_2s");
        assert_eq!(latency_bucket(2000), "gte_2s");
    }

    #[test]
    fn classification_is_content_free() {
        let r = classify_value(&json!({"outcome": "http:200", "latency_ms": 40}));
        assert_eq!(r, json!({"ok": true, "latency_bucket": "lt_100ms", "error_class": ""}));
        let r = classify_value(&json!({"outcome": "http:403", "latency_ms": 700}));
        assert_eq!(r, json!({"ok": false, "latency_bucket": "lt_2s", "error_class": "auth"}));
        assert_eq!(classify_value(&json!({"outcome": "timeout", "latency_ms": 9000}))["error_class"], "timeout");
    }

    #[test]
    fn plan_refuses_a_forbidden_target_and_marks_ref_urls() {
        let p = plan_value("alert_webhook", &json!({"url": "http://169.254.169.254/"}), false);
        assert_eq!(p["ok"], false);
        let p = plan_value("alert_webhook", &json!({"url": "http://127.0.0.1:9/h"}), false);
        assert_eq!(p["ok"], true);
        let p = plan_value("alert_slack", &json!({"webhook_url": "env:X"}), true);
        assert_eq!(p["needs_url_ref"], "webhook_url");
        assert_eq!(plan_value("otlp_export", &json!({"endpoint": "https://10.0.0.1"}), true)["ok"], false);
    }
}
