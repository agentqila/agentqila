//! Runs, turns, the chain map and the runaway guard for Responses in the embedded runtime (C3 R4 Task 9, RA36-RA38):
//! the run of a create keys on the conversation key (header > `conversation` id > chain map > first user text), a
//! reply's `id` joins its conversation's chain (hashed, in memory, per workspace), the guard runs on a create, and
//! `cap_max_tokens` edits `max_output_tokens`.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;

fn runtime(rules: Value, workspace: &str) -> Runtime {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime");
    let w: Value = serde_json::from_str(&fs::read_to_string(dir.join("world.json")).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["vault"]["enabled"] = json!(false);
    b["body"]["guard"]["rules"] = Value::String(rules.to_string());
    let mut facts = parse(&b.to_string()).expect("bundle");
    facts.workspace = workspace.to_string();
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

struct Done {
    run_id: String,
    refused: Option<(u16, String)>,
    sent: Value,
}

/// One create through pre, admit, a 200 reply carrying `reply_id`, and close; the run its records name.
fn exec(rt: &Runtime, n: usize, body: &Value, headers: &[(&str, &str)], reply_id: &str) -> Done {
    let mut c = rt.call(CallOptions { request_id: format!("req-{n}"), now: NOW + n as f64, run_id: None }).unwrap();
    let headers: Vec<(String, String)> = headers.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
    let bytes = serde_json::to_vec(body).unwrap();
    let pre = c.pre("/v1/responses", &headers, &bytes).unwrap();
    let mut refused = pre.refuse.as_ref().map(|r| (r.status, r.component.to_string()));
    let mut sent = pre.body.map_or_else(|| body.clone(), |b| serde_json::from_slice(&b).unwrap());
    if refused.is_none() {
        let sent_bytes = serde_json::to_vec(&sent).unwrap();
        let adm = c.admit(&sent_bytes).unwrap();
        refused = adm.refuse.as_ref().map(|r| (r.status, r.component.to_string()));
        if let Some(b) = adm.body {
            sent = serde_json::from_slice(&b).unwrap();
        }
        if refused.is_none() {
            assert_eq!(adm.action, Action::Forward);
            let reply = json!({"id": reply_id, "object": "response", "status": "completed", "output": [],
                               "usage": {"input_tokens": 5, "output_tokens": 5}});
            c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
        }
    }
    let closed = c.close().unwrap();
    let run_id = closed
        .records
        .iter()
        .find_map(|r| r.get("run_id").and_then(Value::as_str).map(str::to_string))
        .expect("a record names the run");
    Done { run_id, refused, sent }
}

fn user(text: &str) -> Value {
    json!({"type": "message", "role": "user", "content": text})
}

#[test]
fn the_run_keys_on_header_then_conversation_then_chain_then_first_user_text() {
    let rt = runtime(json!([]), "ws_runs_a");
    // stateless: the same first user text is one run; a different one is another
    let s1 = exec(&rt, 1, &json!({"model": "gpt-4o", "input": [user("plan the trip")]}), &[], "resp_s1");
    let s2 = exec(
        &rt,
        2,
        &json!({"model": "gpt-4o", "input": [user("plan the trip"), user("and book it")]}),
        &[],
        "resp_s2",
    );
    let other = exec(&rt, 3, &json!({"model": "gpt-4o", "input": "something else"}), &[], "resp_o1");
    assert_eq!(s1.run_id, s2.run_id, "history resent statelessly continues its run");
    assert_ne!(s1.run_id, other.run_id);
    // chained: the second turn carries only previous_response_id and joins the first's run through the chain map
    let c1 = exec(&rt, 4, &json!({"model": "gpt-4o", "input": "chain start"}), &[], "resp_c1");
    let c2 = exec(
        &rt,
        5,
        &json!({"model": "gpt-4o", "input": "next", "previous_response_id": "resp_c1"}),
        &[],
        "resp_c2",
    );
    let c3 = exec(
        &rt,
        6,
        &json!({"model": "gpt-4o", "input": "again", "previous_response_id": "resp_c2"}),
        &[],
        "resp_c3",
    );
    assert_eq!(c1.run_id, c2.run_id);
    assert_eq!(c1.run_id, c3.run_id, "a chain of three is one run");
    // an unknown previous_response_id keys on its hash; its own follow-up chains to it
    let u1 = exec(
        &rt,
        7,
        &json!({"model": "gpt-4o", "input": "hello", "previous_response_id": "resp_elsewhere"}),
        &[],
        "resp_u1",
    );
    let u2 = exec(
        &rt,
        8,
        &json!({"model": "gpt-4o", "input": "more", "previous_response_id": "resp_u1"}),
        &[],
        "resp_u2",
    );
    let u3 = exec(
        &rt,
        9,
        &json!({"model": "gpt-4o", "input": "hello", "previous_response_id": "resp_elsewhere"}),
        &[],
        "resp_u3",
    );
    assert_ne!(u1.run_id, c1.run_id);
    assert_eq!(u1.run_id, u2.run_id);
    assert_eq!(u1.run_id, u3.run_id, "the same unknown id is the same key");
    // a conversation id (string or object) keys the run
    let k1 = exec(&rt, 10, &json!({"model": "gpt-4o", "input": "a", "conversation": "conv_1"}), &[], "resp_k1");
    let k2 = exec(&rt, 11, &json!({"model": "gpt-4o", "input": "b", "conversation": {"id": "conv_1"}}), &[], "resp_k2");
    assert_eq!(k1.run_id, k2.run_id);
    // X-CC-Conversation overrides all of them
    let h1 = exec(
        &rt,
        12,
        &json!({"model": "gpt-4o", "input": "a", "conversation": "conv_1"}),
        &[("X-CC-Conversation", "team-thread")],
        "resp_h1",
    );
    let h2 = exec(
        &rt,
        13,
        &json!({"model": "gpt-4o", "input": "zzz", "previous_response_id": "resp_c1"}),
        &[("x-cc-conversation", "team-thread")],
        "resp_h2",
    );
    assert_eq!(h1.run_id, h2.run_id);
    assert_ne!(h1.run_id, k1.run_id);
    assert_ne!(h2.run_id, c1.run_id);
}

#[test]
fn the_chain_map_is_per_workspace() {
    let a = runtime(json!([]), "ws_runs_b1");
    let b = runtime(json!([]), "ws_runs_b2");
    let a1 = exec(&a, 1, &json!({"model": "gpt-4o", "input": "same words"}), &[], "resp_shared_id");
    let a2 = exec(&a, 2, &json!({"model": "gpt-4o", "input": "x", "previous_response_id": "resp_shared_id"}), &[], "ra2");
    assert_eq!(a1.run_id, a2.run_id);
    // the other workspace never saw that id: it keys on the id's hash, not on the first conversation
    let b2 = exec(&b, 3, &json!({"model": "gpt-4o", "input": "x", "previous_response_id": "resp_shared_id"}), &[], "rb2");
    assert_ne!(b2.run_id, a1.run_id);
}

#[test]
fn the_guard_runs_on_a_create_and_a_rule_on_it_blocks() {
    let block = json!([{"id": "big", "on": "before_request", "scope": "request",
        "when": {"all": [{"metric": "request.max_tokens", "op": ">", "value": 1000}]}, "then": [{"action": "block"}]}]);
    let rt = runtime(block, "ws_runs_c");
    let big = exec(&rt, 1, &json!({"model": "gpt-4o", "input": "hi", "max_output_tokens": 4096}), &[], "r1");
    assert_eq!(big.refused, Some((400, "runaway_guard".to_string())));
    let small = exec(&rt, 2, &json!({"model": "gpt-4o", "input": "hi", "max_output_tokens": 100}), &[], "r2");
    assert_eq!(small.refused, None);
}

#[test]
fn cap_max_tokens_edits_max_output_tokens() {
    let cap = json!([{"id": "cap", "on": "before_request", "scope": "request",
        "when": {"all": [{"metric": "request.max_tokens", "op": ">", "value": 1000}]},
        "then": [{"action": "cap_max_tokens", "max": 500}]}]);
    let rt = runtime(cap, "ws_runs_d");
    let d = exec(&rt, 1, &json!({"model": "gpt-4o", "input": "hi", "max_output_tokens": 4096}), &[], "r1");
    assert_eq!(d.refused, None);
    assert_eq!(d.sent["max_output_tokens"], 500, "{}", d.sent);
    assert!(d.sent.get("max_tokens").is_none() && d.sent.get("max_completion_tokens").is_none());
}

#[test]
fn a_count_call_is_not_a_run() {
    let rt = runtime(json!([]), "ws_runs_e");
    let mut c = rt.call(CallOptions { request_id: "req-count".into(), now: NOW, run_id: None }).unwrap();
    let body = serde_json::to_vec(&json!({"model": "gpt-4o", "input": "hi"})).unwrap();
    c.pre("/v1/responses/input_tokens", &[], &body).unwrap();
    let adm = c.admit(&body).unwrap();
    assert!(adm.refuse.is_none());
    let closed = c.close().unwrap();
    let run = closed.records.iter().find_map(|r| r.get("run_id").and_then(Value::as_str)).unwrap();
    assert_eq!(run, "req-count", "a count call keeps the call's own id");
}
