//! Per-connector audit events. Every create, update, enable, disable, test and delete writes `cc_audit_log` FIRST and
//! refuses when the write fails (the judges rule); a dead letter writes one too. The detail is content-free: the kind,
//! the connector id and the NAMES of the fields that changed, never a value.
use serde_json::{json, Value};

/// The closed set of audit action ids.
pub const ACTIONS: [&str; 9] = [
    "connector.create", "connector.update", "connector.enable", "connector.disable", "connector.test", "connector.delete", "connector.dead_letter", "connector.backfill", "connector.pull",
];

/// The audit action id of an operation (`create`, `update`, `enable`, `disable`, `test`, `delete`, `dead_letter`).
pub fn action_id(op: &str) -> Option<&'static str> {
    ACTIONS.iter().find(|a| a.strip_prefix("connector.") == Some(op)).copied()
}

/// Names of top-level config fields whose value differs (sorted).
pub fn changed_value(old: &Value, new: &Value) -> Value {
    let mut names = std::collections::BTreeSet::new();
    let (o, n) = (old.as_object(), new.as_object());
    for k in o.iter().flat_map(|m| m.keys()).chain(n.iter().flat_map(|m| m.keys())) {
        if o.and_then(|m| m.get(k)) != n.and_then(|m| m.get(k)) {
            names.insert(k.clone());
        }
    }
    json!(names)
}

/// `{action, detail}` for one operation; the detail is a JSON string of ids and names only.
pub fn audit_value(op: &str, kind: &str, connector_id: &str, changed: &Value) -> Result<Value, String> {
    let Some(action) = action_id(op) else { return Err("unknown connector operation".into()) };
    let names: Vec<String> = changed
        .as_array()
        .map(|a| a.iter().filter_map(Value::as_str).filter(|s| s.len() <= 64 && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')).map(str::to_string).collect())
        .unwrap_or_default();
    let detail = json!({"kind": kind.chars().take(64).collect::<String>(), "connector_id": connector_id.chars().take(80).collect::<String>(), "changed": names});
    Ok(json!({"action": action, "detail": detail.to_string()}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn actions_are_the_closed_set() {
        for op in ["create", "update", "enable", "disable", "test", "delete", "dead_letter", "backfill"] {
            assert!(action_id(op).is_some_and(|a| a == format!("connector.{op}")));
        }
        assert_eq!(action_id("drop_table"), None);
        assert!(audit_value("nope", "k", "c", &Value::Null).is_err());
    }

    #[test]
    fn detail_carries_field_names_never_values() {
        let ch = changed_value(&json!({"url": "https://a", "format": "json"}), &json!({"url": "https://b", "format": "json", "headers": {}}));
        assert_eq!(ch, json!(["headers", "url"]));
        let a = audit_value("update", "alert_webhook", "c1", &ch).unwrap();
        assert_eq!(a["action"], "connector.update");
        assert!(!a["detail"].as_str().unwrap().contains("https://"));
    }
}
