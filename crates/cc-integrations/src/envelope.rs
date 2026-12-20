//! `envelope`: an internal event to the connector's wire format. The alert kinds WRAP the existing notification
//! formatter (`cc_rules::notify`, the same text and body the alert channels send today), so behaviour is unchanged.
//! Only allow-listed fields of the event are read; the formatter redacts secrets and cuts text. The OTLP exporter
//! builds its own records (governed by cc-telemetry), so it has no envelope here.
use crate::kind::find;
use cc_rules::notify::notify_message_json;
use serde_json::{json, Value};

/// The synthetic Test message (no run data in it).
pub const TEST_TEXT: &str = "AgentQila: connector test (marker {marker})";

/// The body format a kind sends: the kind fixes it, except the generic webhook which takes its `format` setting.
pub fn body_format(kind_id: &str, config: &Value) -> Option<String> {
    match kind_id {
        "alert_slack" => Some("slack".into()),
        "alert_teams" => Some("teams".into()),
        "alert_webhook" => Some(config.get("format").and_then(Value::as_str).filter(|f| !f.is_empty()).unwrap_or("json").to_string()),
        _ => None,
    }
}

/// Map an event to a delivery: `{content_type, body, text}`. An event of class `test` is the synthetic marker.
pub fn envelope_value(kind_id: &str, config: &Value, event: &Value) -> Result<Value, String> {
    let Some(kind) = find(kind_id) else { return Err("unknown connector kind".into()) };
    let Some(format) = body_format(kind_id, config) else { return Err("this connector builds its own records; it has no envelope".into()) };
    let class = event.get("class").and_then(Value::as_str).unwrap_or("alert");
    if !kind.event_classes.contains(&class) {
        return Err("this connector does not carry that event class".into());
    }
    let input = if class == "test" {
        let marker = event.get("marker").and_then(Value::as_str).unwrap_or("0").chars().filter(|c| c.is_ascii_alphanumeric() || *c == '-').take(40).collect::<String>();
        json!({"rule_id": "test", "rule_name": "Test", "message": TEST_TEXT.replace("{marker}", &marker), "template": "{message}",
               "format": format, "at": event.get("at").cloned().unwrap_or(json!(0))})
    } else {
        // allow-list: the notification fields only
        let mut m = serde_json::Map::new();
        for k in ["rule_id", "rule_name", "matched", "run_id", "root_run_id", "message", "template", "run_url", "at"] {
            if let Some(v) = event.get(k) {
                m.insert(k.into(), v.clone());
            }
        }
        m.insert("format".into(), json!(format));
        Value::Object(m)
    };
    let out = notify_message_json(&input.to_string())?;
    let v: Value = serde_json::from_str(&out).map_err(|_| "formatter error".to_string())?;
    Ok(json!({"content_type": "application/json", "body": v["payload"], "text": v["text"]}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn alert() -> Value {
        json!({"rule_id": "r1", "rule_name": "Budget", "matched": {"cost_usd": 12.5, "turns": 3}, "run_id": "run-1", "message": "over budget",
               "at": 100.0, "prompt": "SECRET PROMPT", "api_key": "sk-x"})
    }

    #[test]
    fn alert_kinds_match_the_existing_formatter_byte_for_byte() {
        for (kind, cfg, fmt) in [("alert_slack", json!({}), "slack"), ("alert_teams", json!({}), "teams"),
                                  ("alert_webhook", json!({"format": "json"}), "json"), ("alert_webhook", json!({"format": "teams"}), "teams"),
                                  ("alert_webhook", json!({}), "json")] {
            let got = envelope_value(kind, &cfg, &alert()).unwrap();
            let mut direct = alert();
            direct["format"] = json!(fmt);
            let want: Value = serde_json::from_str(&notify_message_json(&direct.to_string()).unwrap()).unwrap();
            assert_eq!(got["body"], want["payload"], "{kind} {fmt}");
            assert_eq!(got["text"], want["text"]);
        }
    }

    #[test]
    fn fields_outside_the_allow_list_never_reach_the_body() {
        let got = envelope_value("alert_webhook", &json!({}), &alert()).unwrap().to_string();
        assert!(!got.contains("SECRET PROMPT") && !got.contains("sk-x"));
    }

    #[test]
    fn test_event_is_a_marker_and_unsupported_cases_error() {
        let got = envelope_value("alert_slack", &json!({}), &json!({"class": "test", "marker": "abc-1"})).unwrap();
        assert!(got["text"].as_str().unwrap().contains("abc-1"));
        assert!(envelope_value("alert_slack", &json!({}), &json!({"class": "trace"})).is_err());
        assert!(envelope_value("otlp_export", &json!({}), &json!({})).is_err());
        assert!(envelope_value("nope", &json!({}), &json!({})).is_err());
    }
}
