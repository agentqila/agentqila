//! The Responses state facts (C3 R4 Task 8, RA10 / RA14): `request.server_history`, `request.item_references`,
//! `request.stored_prompt`, `request.response_stored` and `request.responses_unknown_fields` come from the same
//! function in every host, are counts and booleans only, and are false / zero on any other API.
use cc_compiler::request::{context_facts_json, context_summary};
use cc_rules::ContextFacts;
use cc_shape::Family;
use serde_json::{json, Value};

fn facts(family: &str, body: &Value) -> Value {
    serde_json::from_str(&context_facts_json(family, &body.to_string(), "").unwrap()).unwrap()
}

#[test]
fn a_responses_request_reports_what_the_provider_holds() {
    let body = json!({"model": "gpt-4o", "previous_response_id": "resp_secret_looking_id", "prompt": {"id": "pmpt_1"},
        "input": [{"type": "item_reference", "id": "msg_1"}, {"role": "user", "content": "hi"}], "weird": 1});
    let f = facts("openai_responses", &body);
    assert_eq!(f["server_history"], json!(true));
    assert_eq!(f["item_references"], json!(1));
    assert_eq!(f["stored_prompt"], json!(true));
    assert_eq!(f["response_stored"], json!(true));
    assert_eq!(f["responses_unknown_fields"], json!(1));
    // content-free: no id, no prompt text anywhere in the facts
    assert!(!f.to_string().contains("resp_secret_looking_id") && !f.to_string().contains("pmpt_1"));
    let engine = ContextFacts::from_value(&f).unwrap();
    assert!(engine.server_history && engine.stored_prompt && engine.response_stored);
    assert_eq!((engine.item_references, engine.responses_unknown_fields), (1, 1));
}

#[test]
fn a_stateless_request_and_other_apis_report_nothing_held() {
    let f = facts("openai_responses", &json!({"model": "m", "input": "hi", "store": false}));
    assert_eq!((f["server_history"].clone(), f["response_stored"].clone()), (json!(false), json!(false)));
    let chat = json!({"model": "m", "messages": [{"role": "user", "content": "hi"}], "previous_response_id": "x"});
    assert!(facts("openai_chat", &chat).get("server_history").is_none());
    assert!(context_summary(Family::OpenaiChat, &chat, None).responses.is_none());
    let e = ContextFacts::from_value(&facts("openai_chat", &chat)).unwrap();
    assert!(!e.server_history && !e.response_stored);
}

#[test]
fn the_catalogue_names_the_facts() {
    for m in ["server_history", "item_references", "stored_prompt", "response_stored", "responses_unknown_fields"] {
        assert!(cc_rules::catalogue::metric(&format!("request.{m}")).is_some(), "{m}");
    }
}
