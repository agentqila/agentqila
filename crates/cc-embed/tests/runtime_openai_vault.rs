//! OpenAI chat request moderation and the PII vault with restore (C3 R3 Task 5, CT15 / CT16), through the embedded
//! runtime: every CT6 slot is tokenized (user parts, tool messages, tool-call argument values), the provider sees
//! tokens and the client gets the originals back in whole replies and streams (content, refusal, tool-call
//! arguments); request moderation reads user text (typed), tool messages and assistant tool-call argument values: a
//! warn forwards, a blocking match in tool output is redacted and the notice part appended to the last user message,
//! a floor match the user typed is refused 400 in the OpenAI error shape; a reply tool call moderation blocks is
//! replaced by the withheld-input object.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Frame, Runtime};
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

/// An email in a user text part, an assistant tool call's arguments, a tool message and the last user string.
fn request(stream: bool) -> Value {
    json!({"model": "gpt-4o", "stream": stream, "messages": [
        {"role": "user", "content": [{"type": "text", "text": format!("mail {EMAIL} please")}]},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "send", "arguments": args(EMAIL)}}]},
        {"role": "tool", "tool_call_id": "c1", "content": format!("sent to {EMAIL}")},
        {"role": "user", "content": format!("did {EMAIL} get it?")}]})
}

/// (the call after admit, the forwarded body)
fn start(rt: &Runtime, body: &Value) -> (Call, Value) {
    let mut c = rt.call(CallOptions { request_id: "req-v".into(), now: NOW, run_id: None }).unwrap();
    let raw = serde_json::to_vec(body).unwrap();
    let a = c.pre("/v1/chat/completions", &[], &raw).unwrap();
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    let sent = a.body.unwrap_or(raw);
    c.admit(&sent).unwrap();
    (c, serde_json::from_slice(&sent).unwrap())
}

fn step(c: &mut Call, component: &str) -> String {
    let steps = c.close().unwrap().steps;
    let s = steps.iter().find(|s| s.component == component).unwrap_or_else(|| panic!("no {component} step"));
    s.action.clone()
}

/// The token the vault put in place of EMAIL (read from the forwarded tool message).
fn token(sent: &Value) -> String {
    sent["messages"][2]["content"].as_str().unwrap().trim_start_matches("sent to ").to_string()
}

#[test]
fn the_provider_sees_tokens_in_every_slot() {
    let rt = rt();
    let (mut c, sent) = start(&rt, &request(false));
    let flat = sent.to_string();
    assert!(!flat.contains(EMAIL), "PII reached the provider: {flat}");
    let t = token(&sent);
    assert!(!t.is_empty() && t != EMAIL);
    let m = &sent["messages"];
    assert_eq!(m[0]["content"][0]["text"], format!("mail {t} please"));
    assert_eq!(m[3]["content"], format!("did {t} get it?"));
    // the arguments string keeps its key order and numbers; only the values changed
    assert_eq!(m[1]["tool_calls"][0]["function"]["arguments"], args(&t));
    assert_eq!(step(&mut c, "pii_vault"), "applied");
}

#[test]
fn the_client_gets_the_originals_in_a_whole_reply() {
    let rt = rt();
    let (mut c, sent) = start(&rt, &request(false));
    let t = token(&sent);
    let reply = json!({"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": format!("sent to {t}"), "refusal": format!("not {t}"),
                                 "tool_calls": [{"id": "c2", "type": "function",
                                                 "function": {"name": "send", "arguments": args(&t)}}]},
         "finish_reason": "tool_calls"},
        {"index": 1, "message": {"role": "assistant", "content": [{"type": "text", "text": format!("{t}!")}]},
         "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}});
    let r = c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let out: Value = serde_json::from_slice(&r.body.expect("restored")).unwrap();
    let msg = &out["choices"][0]["message"];
    assert_eq!(msg["content"], format!("sent to {EMAIL}"));
    assert_eq!(msg["refusal"], format!("not {EMAIL}"));
    let a: Value = serde_json::from_str(msg["tool_calls"][0]["function"]["arguments"].as_str().unwrap()).unwrap();
    assert_eq!(a, json!({"to": EMAIL, "n": 2, "cc": [EMAIL]}));
    assert_eq!(out["choices"][1]["message"]["content"][0]["text"], format!("{EMAIL}!"));
    assert!(!out.to_string().contains(&t));
    assert_eq!(step(&mut c, "vault_restore"), "applied");
}

#[test]
fn the_client_gets_the_originals_in_a_stream() {
    let rt = rt();
    let (mut c, sent) = start(&rt, &request(true));
    let t = token(&sent);
    let chunk = |delta: Value, finish: Value| {
        json!({"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 7, "model": "gpt-4o",
               "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
        .to_string()
    };
    let text = format!("{} sent to {t} ok", "lorem ipsum ".repeat(30));
    let cut = text.find(&t).unwrap() + 4;
    let a = args(&t);
    let mut provider = vec![
        chunk(json!({"role": "assistant", "content": ""}), Value::Null),
        chunk(json!({"content": &text[..cut]}), Value::Null),
        chunk(json!({"content": &text[cut..]}), Value::Null),
        chunk(json!({"tool_calls": [{"index": 0, "id": "c2", "type": "function",
                                     "function": {"name": "send", "arguments": &a[..9]}}]}), Value::Null),
        chunk(json!({"tool_calls": [{"index": 0, "function": {"arguments": &a[9..]}}]}), Value::Null),
        chunk(json!({}), json!("tool_calls")),
    ];
    provider.push("[DONE]".to_string());
    let mut out = Vec::new();
    for d in provider {
        out.extend(c.event(Frame { event: None, data: d }).unwrap().into_iter().map(|f| f.data));
    }
    out.extend(c.finish().unwrap().into_iter().map(|f| f.data));
    let (mut content, mut arguments) = (String::new(), String::new());
    for d in out.iter().filter(|d| *d != "[DONE]") {
        let v: Value = serde_json::from_str(d).unwrap();
        let delta = &v["choices"][0]["delta"];
        content.push_str(delta["content"].as_str().unwrap_or(""));
        for tc in delta["tool_calls"].as_array().into_iter().flatten() {
            arguments.push_str(tc["function"]["arguments"].as_str().unwrap_or(""));
        }
    }
    assert_eq!(content, text.replace(&t, EMAIL));
    assert_eq!(serde_json::from_str::<Value>(&arguments).unwrap(), json!({"to": EMAIL, "n": 2, "cc": [EMAIL]}));
    assert!(!out.concat().contains(&t));
    assert_eq!(step(&mut c, "vault_restore"), "applied");
}

fn body(messages: Value) -> Value {
    json!({"model": "gpt-4o", "messages": messages})
}

#[test]
fn moderation_warns_and_forwards() {
    let rt = rt();
    let (mut c, sent) = start(&rt, &body(json!([{"role": "user", "content": format!("about {WARN} today")}])));
    assert_eq!(sent["messages"][0]["content"], format!("about {WARN} today"));
    assert_eq!(step(&mut c, "content_moderation"), "warned");
}

#[test]
fn a_floor_match_in_tool_output_is_redacted_and_the_notice_part_appended() {
    let rt = rt();
    let b = body(json!([
        {"role": "user", "content": "look it up"},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "find", "arguments": format!(r#"{{"q":"{FLOOR}","n":1}}"#)}}]},
        {"role": "tool", "tool_call_id": "c1", "content": format!("found {FLOOR} here")},
        {"role": "user", "content": "and?"}]));
    let (mut c, sent) = start(&rt, &b);
    let flat = sent.to_string();
    assert!(!flat.contains(FLOOR), "{flat}");
    let m = &sent["messages"];
    assert_eq!(m[2]["content"], "found [moderated: sexual_minors] here");
    // an argument value is redacted inside the string, which stays valid JSON in its key order
    assert_eq!(m[1]["tool_calls"][0]["function"]["arguments"], r#"{"q":"[moderated: sexual_minors]","n":1}"#);
    // the last user message's string became text parts, the notice the last one
    let parts = m[3]["content"].as_array().expect("parts");
    assert_eq!(parts[0], json!({"type": "text", "text": "and?"}));
    let notice = parts[1]["text"].as_str().unwrap();
    assert!(parts.len() == 2 && parts[1]["type"] == "text" && notice.starts_with("[AgentQila]"));
    assert_eq!(step(&mut c, "content_moderation"), "applied");
}

#[test]
fn a_floor_match_the_user_typed_is_refused_in_the_openai_shape() {
    let rt = rt();
    let mut c = rt.call(CallOptions { request_id: "req-f".into(), now: NOW, run_id: None }).unwrap();
    let raw = serde_json::to_vec(&body(json!([{"role": "user", "content": [{"type": "text", "text": FLOOR}]}]))).unwrap();
    let a = c.pre("/v1/chat/completions", &[], &raw).unwrap();
    assert_eq!(a.action, Action::Refuse);
    let r = a.refuse.unwrap();
    assert_eq!(r.status, 400);
    assert_eq!(r.component, "content_moderation");
    let err = &r.body["error"];
    assert_eq!(err["type"], "invalid_request_error");
    assert_eq!(err["code"], "content_moderation");
    assert!(err["message"].as_str().is_some_and(|m| !m.is_empty() && !m.contains(FLOOR)));
    assert!(r.body.get("type").is_none(), "not the Anthropic shape");
}

#[test]
fn a_reply_tool_call_moderation_blocks_is_withheld() {
    let rt = rt();
    let (mut c, _) = start(&rt, &body(json!([{"role": "user", "content": "hi"}])));
    let reply = json!({"id": "chatcmpl-1", "object": "chat.completion", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": format!("ok {FLOOR} then"), "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "find", "arguments": format!(r#"{{"q":"{FLOOR}"}}"#)}},
            {"id": "c3", "type": "function", "function": {"name": "find", "arguments": r#"{"q": "fine"}"#}}]},
         "finish_reason": "tool_calls"}]});
    let r = c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let out: Value = serde_json::from_slice(&r.body.expect("moderated")).unwrap();
    let msg = &out["choices"][0]["message"];
    assert!(!out.to_string().contains(FLOOR));
    assert_eq!(
        msg["content"],
        "ok [AgentQila: the rest of this reply was withheld by content moderation (sexual content involving minors)]"
    );
    assert_eq!(
        msg["tool_calls"][0]["function"]["arguments"],
        r#"{"withheld_by_content_moderation":"sexual content involving minors"}"#
    );
    assert_eq!(msg["tool_calls"][1]["function"]["arguments"], r#"{"q": "fine"}"#, "an untouched call keeps its bytes");
    assert_eq!(step(&mut c, "reply_moderation"), "blocked");
}
