//! Responses request moderation and the PII vault (C3 R4 Task 4, RA8 / RA9), through the embedded runtime: an email in
//! `instructions`, a user part, a `function_call_output` and `function_call.arguments` reaches the provider as one
//! token; moderation warn / redact-with-notice / floor refusal on the golden lexicon.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Admission, Call, CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;
const EMAIL: &str = "alice@example.com";
const WARN: &str = "cc-golden-warn-marker";
const FLOOR: &str = "cc-golden-floor-marker";

fn rt() -> Runtime {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime");
    let w: Value = serde_json::from_str(&fs::read_to_string(dir.join("world.json")).unwrap()).unwrap();
    let facts = parse(&w["bundle"].to_string()).expect("bundle");
    let mut cfg = Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap());
    cfg.lexicon = Some(fs::read_to_string(dir.join("lexicon.tsv")).unwrap());
    Runtime::new(facts, None, cfg).expect("runtime")
}

fn args(to: &str) -> String {
    format!(r#"{{"to":"{to}","n":2,"cc":["{to}"]}}"#)
}

fn request() -> Value {
    json!({"model": "gpt-4o", "instructions": format!("be brief, reply to {EMAIL}"), "input": [
        {"role": "user", "content": [{"type": "input_text", "text": format!("mail {EMAIL} please")}]},
        {"type": "function_call", "call_id": "c1", "name": "send", "arguments": args(EMAIL)},
        {"type": "function_call_output", "call_id": "c1", "output": format!("sent to {EMAIL}")},
        {"role": "user", "content": "did it work?"}]})
}

fn steps(c: &mut Call) -> Vec<(String, String)> {
    c.close().unwrap().steps.into_iter().map(|s| (s.component.to_string(), s.action)).collect()
}

fn step(s: &[(String, String)], component: &str) -> String {
    s.iter().find(|(c, _)| c == component).map(|(_, a)| a.clone()).unwrap_or_else(|| panic!("no {component}"))
}

fn go(rt: &Runtime, path: &str, body: &Value) -> (Call, Admission) {
    let mut c = rt.call(CallOptions { request_id: "req-r".into(), now: NOW, run_id: None }).unwrap();
    let raw = serde_json::to_vec(body).unwrap();
    let a = c.pre(path, &[], &raw).unwrap();
    (c, a)
}

#[test]
fn the_provider_sees_tokens_in_every_place() {
    let rt = rt();
    for path in ["/v1/responses", "/v1/responses/input_tokens"] {
        let (mut c, a) = go(&rt, path, &request());
        assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
        let sent: Value = serde_json::from_slice(&a.body.expect("changed")).unwrap();
        assert!(!sent.to_string().contains(EMAIL), "PII reached the provider: {sent}");
        let t = sent["input"][2]["output"].as_str().unwrap().trim_start_matches("sent to ").to_string();
        assert!(!t.is_empty() && t != EMAIL && !t.contains("[EMAIL"), "{t}");
        assert_eq!(sent["instructions"], format!("be brief, reply to {t}"));
        assert_eq!(sent["input"][0]["content"][0]["text"], format!("mail {t} please"));
        // the arguments string keeps its key order and numbers; only the values changed
        assert_eq!(sent["input"][1]["arguments"], args(&t));
        assert_eq!(sent["input"][3]["content"], "did it work?");
        assert_eq!(step(&steps(&mut c), "pii_vault"), "applied");
    }
}

#[test]
fn a_string_input_is_tokenized_too() {
    let rt = rt();
    let (_c, a) = go(&rt, "/v1/responses", &json!({"model": "gpt-4o", "input": format!("mail {EMAIL}")}));
    let sent: Value = serde_json::from_slice(&a.body.expect("changed")).unwrap();
    assert!(!sent.to_string().contains(EMAIL));
}

#[test]
fn a_warn_forwards_the_same_bytes_and_records() {
    let rt = rt();
    let body = json!({"model": "gpt-4o", "input": [{"role": "user", "content": [{"type": "input_text", "text": format!("about {WARN} today")}]}]});
    let (mut c, a) = go(&rt, "/v1/responses", &body);
    assert_eq!(a.action, Action::Forward);
    assert!(a.body.is_none(), "a warn forwards the exact bytes");
    assert_eq!(step(&steps(&mut c), "content_moderation"), "warned");
}

#[test]
fn a_blocking_match_in_tool_output_is_redacted_with_the_notice() {
    let rt = rt();
    let body = json!({"model": "gpt-4o", "input": [
        {"role": "user", "content": "look it up"},
        {"type": "function_call", "call_id": "c1", "name": "find", "arguments": format!(r#"{{"q":"{FLOOR}","n":1}}"#)},
        {"type": "function_call_output", "call_id": "c1", "output": format!("found {FLOOR} here")},
        {"role": "user", "content": "and?"}]});
    let (mut c, a) = go(&rt, "/v1/responses", &body);
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    let sent: Value = serde_json::from_slice(&a.body.unwrap()).unwrap();
    assert!(!sent.to_string().contains(FLOOR));
    assert_eq!(sent["input"][2]["output"], "found [moderated: sexual_minors] here");
    assert_eq!(sent["input"][1]["arguments"], r#"{"q":"[moderated: sexual_minors]","n":1}"#);
    let parts = sent["input"][3]["content"].as_array().unwrap();
    assert_eq!(parts[0], json!({"type": "input_text", "text": "and?"}));
    assert!(parts[1]["text"].as_str().unwrap().starts_with("[AgentQila]") && parts[1]["type"] == "input_text");
    assert_eq!(step(&steps(&mut c), "content_moderation"), "applied");
}

#[test]
fn a_floor_match_the_user_typed_is_refused_in_the_openai_shape() {
    let rt = rt();
    for body in [
        json!({"model": "gpt-4o", "input": format!("x {FLOOR}")}),
        json!({"model": "gpt-4o", "input": [{"role": "user", "content": [{"type": "input_text", "text": format!("x {FLOOR}")}]}]}),
    ] {
        let (mut c, a) = go(&rt, "/v1/responses", &body);
        assert_eq!(a.action, Action::Refuse);
        let r = a.refuse.unwrap();
        assert_eq!(r.status, 400);
        let v = r.body.clone();
        assert_eq!(v["error"]["type"], "invalid_request_error");
        assert_eq!(v["error"]["code"], "content_moderation");
        assert!(!v.to_string().contains(FLOOR));
        assert_eq!(step(&steps(&mut c), "content_moderation"), "blocked");
    }
}

#[test]
fn instructions_are_not_moderated() {
    let rt = rt();
    let body = json!({"model": "gpt-4o", "instructions": format!("never say {FLOOR}"), "input": "hi"});
    let (_c, a) = go(&rt, "/v1/responses", &body);
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
}
