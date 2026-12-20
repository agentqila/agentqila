//! Content moderation rules through the engine: loading, the fixed limits, the decision JSON.
use cc_rules::RuleEngine;
use serde_json::{json, Value};

fn moderation_rule(category: &str, then: Value) -> Value {
    json!({"id": format!("builtin.moderation.{category}"), "on": "before_request", "scope": "request",
           "when": {"metric": format!("moderation.{category}"), "op": ">", "value": 0}, "then": then})
}

#[test]
fn an_edited_moderation_rule_loads_and_changes_the_decision() {
    let e = RuleEngine::new(10);
    let rules = json!([moderation_rule("hate", json!([{"action": "redact"}, {"action": "notify", "channel": "ops"}]))]);
    e.load_rules(&rules.to_string()).unwrap();
    let d: Value = serde_json::from_str(&e.moderation_decide(r#"{"hate":{"new":1,"all":1}}"#, "request", "req").unwrap()).unwrap();
    assert_eq!(d["redact"], json!(["hate"]));
    assert_eq!(d["trace_action"], "applied");
    assert_eq!(d["firings"][0]["rule_id"], "builtin.moderation.hate");
    assert_eq!(d["firings"][0]["action_outcomes"], json!(["done", "done"]));
    let p: Value = serde_json::from_str(&e.moderation_policy()).unwrap();
    assert_eq!(p, json!({"redact": ["hate"], "block": ["sexual_minors"]}));
}

#[test]
fn the_floor_and_the_self_harm_ceiling_are_load_errors() {
    let e = RuleEngine::new(10);
    let floor = json!([moderation_rule("sexual_minors", json!([{"action": "warn"}]))]);
    assert_eq!(e.load_rules(&floor.to_string()).unwrap_err()[0].field, "then[0]");
    let off = json!([{"id": "builtin.moderation.sexual_minors", "enabled": false, "on": "before_request", "scope": "request",
                      "when": {"metric": "moderation.sexual_minors", "op": ">", "value": 0}, "then": [{"action": "block"}]}]);
    assert!(e.load_rules(&off.to_string()).is_err());
    let sh = json!([moderation_rule("self_harm", json!([{"action": "block"}]))]);
    assert!(e.load_rules(&sh.to_string()).unwrap_err()[0].message.contains("never blocked"));
}

#[test]
fn user_rules_cannot_read_moderation_metrics_or_redact() {
    let e = RuleEngine::new(10);
    let m = json!([{"id": "mine", "on": "before_request", "when": {"metric": "moderation.hate", "op": ">", "value": 0},
                    "then": [{"action": "warn"}]}]);
    assert_eq!(e.load_rules(&m.to_string()).unwrap_err()[0].field, "when");
    let r = json!([{"id": "mine", "on": "before_request", "when": {"metric": "session.turns", "op": ">", "value": 1},
                    "then": [{"action": "redact"}]}]);
    assert_eq!(e.load_rules(&r.to_string()).unwrap_err()[0].field, "then[0].action");
}

#[test]
fn moderation_rules_are_listed_with_the_built_ins() {
    let e = RuleEngine::new(10);
    let ids: Vec<String> = e.rules().into_iter().map(|r| r.id).filter(|i| i.starts_with("builtin.moderation.")).collect();
    assert_eq!(ids.len(), 9);
    assert!(e.moderation_decide("not json", "request", "r").is_err());
}

#[test]
fn a_floor_match_only_in_resent_history_blocks_with_the_rewind_message() {
    let e = RuleEngine::new(10);
    let fresh: Value = serde_json::from_str(&e.moderation_decide(r#"{"sexual_minors":{"new":1,"all":1}}"#, "request", "r").unwrap()).unwrap();
    assert!(fresh["block_message"].as_str().unwrap().contains("content moderation"));
    let old: Value = serde_json::from_str(&e.moderation_decide(r#"{"sexual_minors":{"new":0,"all":1}}"#, "request", "r").unwrap()).unwrap();
    assert_eq!(old["block"], "sexual_minors");
    assert_eq!(
        old["block_message"],
        "An earlier message in this conversation is blocked by the content policy. Press Esc twice (/rewind) to remove it, or /clear to start over."
    );
}

#[test]
fn a_floor_match_only_in_tool_content_is_redacted_and_noticed_once() {
    let e = RuleEngine::new(10);
    let decide = |r: &str| -> Value { serde_json::from_str(&e.moderation_decide(r, "request", "r").unwrap()).unwrap() };
    let fresh = decide(r#"{"sexual_minors":{"new":1,"all":1,"typed":0,"typed_new":0}}"#);
    assert_eq!(fresh["block"], Value::Null);
    assert_eq!(fresh["redact"], json!(["sexual_minors"]));
    assert!(fresh["notice"].as_str().unwrap().contains("matching sexual_minors from tool output"));
    let old = decide(r#"{"sexual_minors":{"new":0,"all":1,"typed":0,"typed_new":0}}"#);
    assert_eq!(old["block"], Value::Null, "resent tool content does not halt the session");
    assert_eq!((old["redact"].clone(), old["notice"].clone()), (json!(["sexual_minors"]), Value::Null));
}

#[test]
fn the_floor_fallback_needs_no_engine_and_ignores_other_categories() {
    let (c, m) = cc_rules::moderation::floor_fallback(r#"{"sexual_minors":{"new":2,"all":2},"hate":{"new":1,"all":1}}"#).unwrap();
    assert_eq!(c, "sexual_minors");
    assert!(m.contains("content moderation"));
    assert!(cc_rules::moderation::floor_fallback(r#"{"hate":{"new":1,"all":1}}"#).is_none());
    assert!(cc_rules::moderation::floor_fallback("not json").is_none());
}

#[test]
fn moderation_rules_take_no_filters() {
    let e = RuleEngine::new(10);
    let mut r = moderation_rule("hate", json!([{"action": "warn"}]));
    r["filters"] = json!({"client": ["claude-code"]});
    let errs = e.load_rules(&json!([r]).to_string()).unwrap_err();
    assert!(errs.iter().any(|x| x.field == "filters"));
}

#[test]
fn moderation_rules_reject_a_non_default_repeat() {
    let e = RuleEngine::new(10);
    let mut r = moderation_rule("hate", json!([{"action": "warn"}]));
    r["repeat"] = json!("per_turn");
    let errs = e.load_rules(&json!([r]).to_string()).unwrap_err();
    assert!(errs.iter().any(|x| x.field == "repeat"), "{errs:?}");
    let mut ok = moderation_rule("hate", json!([{"action": "warn"}]));
    ok["repeat"] = json!("every_request");
    e.load_rules(&json!([ok]).to_string()).unwrap();
}
