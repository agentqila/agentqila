//! The `response.incomplete` that ends an aborted Responses stream (C3 R4 Task 13, carried from the Task 7 ruling M5,
//! RA23 / RA27), in the embedded runtime (`Call::abort`) and the standalone `StreamGuard`: its `sequence_number`
//! continues the numbering the client already saw: 0 with no frame sent, 1 after one frame, last + 1 after many, and
//! the frames the abort writes before it (the marker of an open part) are numbered in between, with no gap.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, CallOptions, Config, Frame, Runtime};
use cc_embed::stream_guard::StreamGuard;
use cc_safety::moderation::Moderator;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn runtime() -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let facts = parse(&w["bundle"].to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

/// `n` events of a Responses stream (created, in_progress, then a message whose text arrives in deltas), each
/// numbered from 0 as the provider numbers them.
fn events(n: usize) -> Vec<Value> {
    let resp = json!({"id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-4o", "status": "in_progress", "output": []});
    let mut all = vec![
        json!({"type": "response.created", "response": resp}),
        json!({"type": "response.in_progress", "response": resp}),
        json!({"type": "response.output_item.added", "output_index": 0,
               "item": {"type": "message", "id": "msg_1", "role": "assistant", "status": "in_progress", "content": []}}),
        json!({"type": "response.content_part.added", "item_id": "msg_1", "output_index": 0, "content_index": 0,
               "part": {"type": "output_text", "text": "", "annotations": []}}),
    ];
    let mut k = 0;
    while all.len() < n {
        all.push(json!({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0,
                        "delta": format!("word{k} and some more plain words to release. ")}));
        k += 1;
    }
    all.truncate(n);
    for (i, e) in all.iter_mut().enumerate() {
        e["sequence_number"] = json!(i);
    }
    all
}

/// The sent frames and the abort's frames, in order: every one numbered, contiguously from 0, and the last the
/// `response.incomplete` (reason `content_filter`). Returns that last number.
fn check(sent: &[Value], aborted: &[Value]) -> u64 {
    assert!(!aborted.is_empty(), "the abort ends the stream");
    let last = aborted.last().unwrap();
    assert_eq!(last["type"], "response.incomplete", "{last}");
    assert_eq!(last["response"]["incomplete_details"], json!({"reason": "content_filter"}));
    let all: Vec<&Value> = sent.iter().chain(aborted.iter()).collect();
    for (i, f) in all.iter().enumerate() {
        assert_eq!(f["sequence_number"], json!(i), "frame {i} of {}: {f}", all.len());
    }
    last["sequence_number"].as_u64().unwrap()
}

fn data(frames: &[Frame]) -> Vec<Value> {
    frames.iter().filter_map(|f| serde_json::from_str::<Value>(&f.data).ok()).collect()
}

/// The embedded runtime: `n` events in, then `Call::abort`.
fn embedded(n: usize) -> (Vec<Value>, Vec<Value>) {
    let rt = runtime();
    let mut c = rt.call(CallOptions { request_id: format!("req-abort-{n}"), now: 1793000000.0, run_id: None }).unwrap();
    let body = serde_json::to_vec(&json!({"model": "gpt-4o", "input": "hello", "stream": true})).unwrap();
    let pre = c.pre("/v1/responses", &[], &body).unwrap();
    assert_eq!(pre.action, Action::Forward);
    assert!(c.admit(&pre.body.unwrap_or(body)).unwrap().refuse.is_none());
    let mut sent = Vec::new();
    for e in events(n) {
        let ev = e["type"].as_str().map(str::to_string);
        sent.extend(c.event(Frame { event: ev, data: e.to_string() }).unwrap());
    }
    let aborted = c.abort().unwrap();
    let out = (data(&sent), data(&aborted));
    c.close().unwrap();
    out
}

/// The standalone guard: `n` payloads in, then `StreamGuard::abort`.
fn standalone(n: usize) -> (Vec<Value>, Vec<Value>) {
    let mut g = StreamGuard::new("openai_responses", None, false, Moderator::builtin(), None).unwrap();
    let mut sent = Vec::new();
    for e in events(n) {
        sent.extend(g.feed(&e.to_string(), None));
    }
    let parse = |v: Vec<String>| v.iter().filter_map(|s| serde_json::from_str::<Value>(s).ok()).collect::<Vec<_>>();
    (parse(sent), parse(g.abort()))
}

#[test]
fn with_no_frame_sent_the_incomplete_is_number_zero() {
    for (sent, aborted) in [embedded(0), standalone(0)] {
        assert!(sent.is_empty());
        assert_eq!(check(&sent, &aborted), 0);
    }
}

#[test]
fn after_one_frame_the_incomplete_is_number_one() {
    for (sent, aborted) in [embedded(1), standalone(1)] {
        assert_eq!(sent.len(), 1, "the created event is released at once");
        assert_eq!(check(&sent, &aborted), 1);
    }
}

#[test]
fn after_many_frames_the_incomplete_follows_the_last_one_sent() {
    for (sent, aborted) in [embedded(40), standalone(40)] {
        assert!(sent.len() > 4, "lifecycle events and released text were sent: {}", sent.len());
        let n = check(&sent, &aborted);
        assert!(n as usize >= sent.len(), "{n}");
    }
}

/// Task 13 review I2: an unknown input item next to an ungranted tool is a 400 `responses_item_unsupported`: the tool
/// filter never reads the body the walker rejected (no tool row, no 403), and the budget check reserves nothing.
#[test]
fn an_unknown_item_with_an_ungranted_tool_is_a_400_with_no_tool_rows() {
    let rt = runtime();
    let mut c = rt.call(CallOptions { request_id: "req-i2".into(), now: 1793000000.0, run_id: None }).unwrap();
    let body = json!({"model": "gpt-4o", "tools": [{"type": "function", "name": "delete_repo", "parameters": {"type": "object"}}],
                      "input": [{"type": "message", "role": "user", "content": "go"}, {"type": "golden_unknown_item"}]});
    let pre = c.pre("/v1/responses", &[], &serde_json::to_vec(&body).unwrap()).unwrap();
    assert_eq!(pre.action, Action::Refuse);
    let r = pre.refuse.unwrap();
    assert_eq!((r.status, r.code), (400, Some("responses_item_unsupported")));
    let closed = c.close().unwrap();
    assert!(!closed.steps.iter().any(|s| s.component == "tool_filter"), "the tool filter never ran");
    let records = serde_json::to_string(&closed.records).unwrap();
    assert!(!records.contains("tool_decision") && !records.contains("\"usage\""), "{records}");
}

/// C3 R4 Task 13 (fail closed): a Conversations write forwards no secret outside its slots: a field it does not take
/// is refused 400, a `metadata` value is scanned (block mode: the marker), clean metadata keeps its bytes.
#[test]
fn a_conversation_write_scans_metadata_and_refuses_other_fields() {
    let rt = runtime();
    let key = ["AKIA", "IOSFODNN7", "EXAMPLE"].concat();
    let pre = |path: &str, body: Value| {
        let mut c = rt.call(CallOptions { request_id: "req-cv".into(), now: 1793000000.0, run_id: None }).unwrap();
        let raw = serde_json::to_vec(&body).unwrap();
        let a = c.pre(path, &[], &raw).unwrap();
        let out = (a.action, a.refuse.map(|r| r.code), a.body.map(|b| String::from_utf8(b).unwrap()));
        c.close().unwrap();
        out
    };
    let (act, code, _) = pre("/v1/conversations", json!({"model": "gpt-4o", "input": format!("key {key}")}));
    assert_eq!((act, code), (Action::Refuse, Some(Some("responses_item_unsupported"))));
    let (act, _, body) = pre("/v1/conversations", json!({"items": [], "metadata": {"topic": format!("key {key}")}}));
    let body = body.expect("the metadata value was replaced");
    assert_eq!(act, Action::Forward);
    assert!(!body.contains(&key) && body.contains("[BLOCKED by guardrail 'secrets/detected']"), "{body}");
    let (act, _, body) = pre("/v1/conversations/conv_1", json!({"metadata": {"topic": format!("key {key}")}}));
    assert_eq!(act, Action::Forward);
    assert!(!body.expect("the update's metadata value was replaced").contains(&key), "an update's metadata is scanned");
    let (act, _, body) = pre("/v1/conversations/conv_1", json!({"metadata": {"topic": "release planning"}}));
    assert_eq!((act, body), (Action::Forward, None));
}
