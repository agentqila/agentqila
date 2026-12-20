//! cc_rules::notify reproduces the Python formatting recorded in python/tests/fixtures/notify_vectors.json.
use cc_rules::notify::{notify_message, notify_message_json, render, NotifyInput};
use serde_json::{json, Map, Value};

#[test]
fn notify_matches_the_recorded_python_vectors() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/notify_vectors.json");
    let v: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut bad = Vec::new();
    for (i, c) in v["cases"].as_array().unwrap().iter().enumerate() {
        let input: NotifyInput = serde_json::from_value(c["input"].clone()).unwrap();
        let got = notify_message(&input);
        if got != c["expect"] {
            bad.push(format!("case {i}:\n  want {}\n  got  {}", c["expect"], got));
        }
    }
    assert!(bad.is_empty(), "{}", bad.join("\n"));
}

#[test]
fn secrets_never_reach_a_message() {
    let input = serde_json::json!({"rule_id": "r", "message": format!("key {}{}", "sk-ant-api03-", "B".repeat(30)), "format": "json"});
    let out = notify_message_json(&input.to_string()).unwrap();
    assert!(!out.contains(&"B".repeat(30)), "{out}");
    assert!(out.contains("[REDACTED:anthropic]"));
}

#[test]
fn bad_input_is_an_error() {
    assert!(notify_message_json("[]").is_err());
}

// Moved from python/tests/test_rule_actions.py::test_render_substitutes_known_fields_only.
#[test]
fn render_substitutes_known_fields_only() {
    let fields: Map<String, Value> = json!({"rule": "R", "run_url": "u"}).as_object().unwrap().clone();
    assert_eq!(render("{rule}: {x} {run_url}", &fields), "R: {x} u");
    let fields: Map<String, Value> = json!({"rule": "R"}).as_object().unwrap().clone();
    assert_eq!(render("{rule.__class__}", &fields), "{rule.__class__}");
}
