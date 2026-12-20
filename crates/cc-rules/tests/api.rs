//! JSON entry points shared by the bindings, and the builder templates.
use cc_rules::{api, catalogue, rules_from_limits};
use serde_json::{json, Value};

fn spend_rule() -> Value {
    json!({"id": "spend", "on": "before_request", "scope": "session",
           "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 5}]}, "then": [{"action": "warn"}]})
}

#[test]
fn validate_accepts_an_array_a_wrapper_and_a_single_rule() {
    for text in [json!([spend_rule()]).to_string(), json!({"rules": [spend_rule()]}).to_string(), spend_rule().to_string()] {
        let v = api::validate(&text);
        assert!(v.ok, "{text}: {:?}", v.errors);
        assert_eq!(v.count, 1);
    }
}

#[test]
fn validate_names_the_rule_and_field() {
    let mut r = spend_rule();
    r["when"]["all"][0] = json!({"metric": "request.model", "op": "matches", "value": "(unclosed"});
    let v = api::validate(&r.to_string());
    assert!(!v.ok);
    assert_eq!(v.count, 0);
    assert_eq!(v.errors[0].rule_id, "spend");
    assert_eq!(v.errors[0].field, "when.all[0].value");
    let parsed: Value = serde_json::from_str(&api::validate_json(&r.to_string())).unwrap();
    assert_eq!(parsed["errors"][0]["field"], "when.all[0].value");
    assert_eq!(parsed["ok"], false);
}

#[test]
fn validate_rejects_a_non_canonical_builtin() {
    let builtins: Value = serde_json::from_str(&rules_from_limits("{}").unwrap()).unwrap();
    let mut session = builtins.as_array().unwrap().iter().find(|r| r["id"] == "builtin.session_usd").unwrap().clone();
    assert!(api::validate(&session.to_string()).ok, "canonical built-in validates");
    session["when"]["metric"] = json!("session.turns");
    assert!(!api::validate(&session.to_string()).ok, "a built-in moved to another metric is refused");
}

#[test]
fn describe_rule_returns_words_or_the_errors() {
    assert_eq!(api::describe_rule(&spend_rule().to_string()).unwrap(),
               "Before each request, if the session has cost more than $5, warn.");
    let mut bad = spend_rule();
    bad["then"] = json!([{"action": "explode"}]);
    let errs = api::describe_rule(&bad.to_string()).unwrap_err();
    assert_eq!(errs[0].field, "then[0].action");
    let as_json: Value = serde_json::from_str(&api::errors_json(&errs)).unwrap();
    assert_eq!(as_json[0]["rule_id"], "spend");
}

#[test]
fn catalogue_json_is_the_catalogue() {
    let v: Value = serde_json::from_str(&api::catalogue_json()).unwrap();
    assert_eq!(v, catalogue());
}

#[test]
fn templates_are_valid_described_and_safe_by_default() {
    let t: Value = serde_json::from_str(&api::templates_json()).unwrap();
    let list = t.as_array().unwrap();
    assert_eq!(list.len(), 8);
    let cat = catalogue();
    let kind_of = |name: &str| -> String {
        cat["actions"].as_array().unwrap().iter().find(|a| a["name"] == name).unwrap()["kind"].as_str().unwrap().to_string()
    };
    let mut ids = std::collections::HashSet::new();
    for item in list {
        let id = item["id"].as_str().unwrap();
        assert!(ids.insert(id.to_string()), "duplicate template {id}");
        assert!(!item["title"].as_str().unwrap().is_empty() && !item["blurb"].as_str().unwrap().is_empty());
        let rule = &item["rule"];
        assert_eq!(rule["id"], item["id"], "a template's rule id is its id");
        let v = api::validate(&rule.to_string());
        assert!(v.ok, "{id}: {:?}", v.errors);
        assert!(!api::describe_rule(&rule.to_string()).unwrap().is_empty());
        let risky = rule["then"].as_array().unwrap().iter().any(|a| {
            let name = a["action"].as_str().unwrap();
            matches!(kind_of(name).as_str(), "change_request" | "throttle") || name == "block" || name == "stop_session"
        });
        if risky {
            assert_eq!(rule["mode"], "shadow", "{id} blocks, changes or throttles requests: it must start in shadow");
        }
    }
}
