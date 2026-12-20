//! The workspace's `responses` policy in the embedded runtime (C3 R4 Task 8, RA12 / RA14 / RA15 / RA17, RM11 policy
//! half): `server_history: refuse` refuses 100 % of requests that rely on history the provider holds, `allow` forwards
//! them and records `history: server_held`; `store: no_store` refuses an explicit `store: true` and forces
//! `"store": false` when absent; `background: true` is refused under every policy; a bundle whose policy does not
//! parse is refused, never run on allow.
use cc_embed::api::handle;
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;

fn runtime(policy: Option<Value>) -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["vault"]["enabled"] = json!(false);
    if let Some(policy) = policy {
        b["body"]["responses"] = policy;
    }
    let facts = parse(&b.to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

fn call(rt: &Runtime) -> Call {
    rt.call(CallOptions { request_id: "req-1".into(), now: NOW, run_id: None }).unwrap()
}

struct Out {
    refused: Option<(u16, String, String)>,
    sent: Value,
    steps: Vec<(String, String)>,
}

fn run(policy: Option<Value>, path: &str, body: &Value) -> Out {
    let rt = runtime(policy);
    let mut c = call(&rt);
    let bytes = serde_json::to_vec(body).unwrap();
    let a = c.pre(path, &[], &bytes).unwrap();
    let refused = a.refuse.as_ref().map(|r| (r.status, r.code.unwrap_or("").to_string(), r.component.to_string()));
    if refused.is_none() {
        assert_eq!(a.action, Action::Forward);
    }
    let sent = a.body.map_or_else(|| body.clone(), |b| serde_json::from_slice(&b).unwrap());
    let steps = c.close().unwrap().steps.into_iter().map(|s| (s.component.to_string(), s.action)).collect();
    Out { refused, sent, steps }
}

fn base() -> Value {
    json!({"model": "gpt-4o", "input": "hi"})
}

fn with(extra: Value) -> Value {
    let mut b = base();
    for (k, v) in extra.as_object().unwrap() {
        b[k] = v.clone();
    }
    b
}

/// Every way a request relies on state the provider holds.
fn server_held() -> Vec<(&'static str, Value)> {
    vec![
        ("previous_response_id", with(json!({"previous_response_id": "resp_abc"}))),
        ("conversation string", with(json!({"conversation": "conv_abc"}))),
        ("conversation object", with(json!({"conversation": {"id": "conv_abc"}}))),
        ("item_reference", with(json!({"input": [{"type": "item_reference", "id": "msg_1"}, {"role": "user", "content": "hi"}]}))),
        ("stored prompt", with(json!({"prompt": {"id": "pmpt_1", "variables": {"a": "b"}}}))),
    ]
}

fn has(steps: &[(String, String)], component: &str, action: &str) -> bool {
    steps.iter().any(|(c, a)| c == component && a == action)
}

#[test]
fn refuse_refuses_every_server_held_form_before_forwarding() {
    let refuse = Some(json!({"v": 1, "server_history": "refuse"}));
    for (name, body) in server_held() {
        let o = run(refuse.clone(), "/v1/responses", &body);
        assert_eq!(o.refused, Some((400, "responses_server_history_refused".into(), "provider_policy".into())), "{name}");
        // the count route relies on the same state
        let o = run(refuse.clone(), "/v1/responses/input_tokens", &body);
        assert_eq!(o.refused.map(|r| r.1), Some("responses_server_history_refused".to_string()), "{name} count");
    }
    // stateless requests are untouched
    let o = run(refuse, "/v1/responses", &base());
    assert_eq!(o.refused, None);
    assert_eq!(o.steps.iter().filter(|(c, _)| c == "secret_guard").count(), 1);
}

#[test]
fn allow_and_the_default_forward_and_record_server_held() {
    for policy in [None, Some(json!({"v": 1})), Some(json!({"v": 1, "server_history": "allow", "store": "allow"}))] {
        for (name, body) in server_held() {
            let o = run(policy.clone(), "/v1/responses", &body);
            assert_eq!(o.refused, None, "{name}");
            // the history is noted on the scan's own row (the runtime unit test reads the detail)
            assert_eq!(o.steps.iter().filter(|(c, _)| c == "secret_guard").count(), 1, "{name}: {:?}", o.steps);
            assert!(has(&o.steps, "responses_store", "applied"), "{name}");
            assert_eq!(o.sent, body, "{name}: forwarded unchanged");
        }
    }
}

#[test]
fn no_store_refuses_explicit_true_and_forces_false_when_absent() {
    let no_store = Some(json!({"v": 1, "store": "no_store"}));
    for bad in [json!(true), json!("true"), json!(1)] {
        let o = run(no_store.clone(), "/v1/responses", &with(json!({"store": bad})));
        assert_eq!(o.refused, Some((400, "responses_store_refused".into(), "provider_policy".into())));
    }
    let o = run(no_store.clone(), "/v1/responses", &base());
    assert_eq!(o.refused, None);
    assert_eq!(o.sent["store"], json!(false));
    assert_eq!(o.sent["input"], json!("hi"));
    assert!(has(&o.steps, "responses_store", "applied"));
    // null counts as absent; an explicit false is kept as is
    assert_eq!(run(no_store.clone(), "/v1/responses", &with(json!({"store": null}))).sent["store"], json!(false));
    let o = run(no_store.clone(), "/v1/responses", &with(json!({"store": false})));
    assert_eq!((o.refused, o.sent["store"].clone()), (None, json!(false)));
    // allow never touches the body
    let o = run(None, "/v1/responses", &base());
    assert!(o.sent.get("store").is_none());
    // a count request has no `store`: never added, never refused
    let o = run(no_store, "/v1/responses/input_tokens", &base());
    assert_eq!(o.refused, None);
    assert!(o.sent.get("store").is_none());
    assert!(!o.steps.iter().any(|(c, _)| c == "responses_store"));
}

#[test]
fn background_is_refused_under_every_policy() {
    let policies = [
        None,
        Some(json!({"v": 1, "server_history": "refuse", "store": "no_store"})),
        Some(json!({"v": 1, "server_history": "allow", "store": "allow"})),
    ];
    for policy in policies {
        for bg in [json!(true), json!("true"), json!(1)] {
            let o = run(policy.clone(), "/v1/responses", &with(json!({"background": bg})));
            assert_eq!(o.refused, Some((400, "responses_background_unsupported".into(), "provider_policy".into())));
        }
        assert_eq!(run(policy.clone(), "/v1/responses", &with(json!({"background": false}))).refused, None);
    }
}

#[test]
fn a_policy_that_does_not_parse_is_refused_at_load() {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    for bad in [
        json!({"server_history": "refuse"}),
        json!({"v": 2, "server_history": "refuse"}),
        json!({"v": 1, "server_history": "deny"}),
        json!({"v": 1, "store": true}),
        json!({"v": 1, "extra": "allow"}),
        json!("refuse"),
    ] {
        let mut b = w["bundle"].clone();
        b["body"]["responses"] = bad.clone();
        assert!(parse(&b.to_string()).is_err(), "{bad}");
    }
}

fn compile(edit: impl FnOnce(&mut Value)) -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/bundle/01-compile-single-link.json");
    let case: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut req = case["in"].clone();
    edit(&mut req["workspace_facts"]["settings"]["workspaces"][0]);
    req["v"] = json!(1);
    req["op"] = json!("bundle_compile");
    serde_json::from_str(&handle(&req.to_string())).unwrap()
}

#[test]
fn the_policy_travels_in_the_bundle_and_an_old_bundle_means_allow() {
    let sent = json!({"v": 1, "server_history": "refuse", "store": "no_store"});
    let out = compile(|s| s["responses"] = sent.clone());
    assert_eq!(out["ok"], json!(true), "{out}");
    assert_eq!(out["payload"]["body"]["responses"], sent);
    let text = cc_identity::runtime_sign::canonical(&out["payload"]).unwrap();
    assert_eq!(parse(&text).unwrap().responses, Some(json!({"server_history": "refuse", "store": "no_store"})));
    let out = compile(|_| {});
    assert!(out["payload"]["body"].get("responses").is_none());
    assert_eq!(parse(&cc_identity::runtime_sign::canonical(&out["payload"]).unwrap()).unwrap().responses, None);
    for bad in [json!({"server_history": "refuse"}), json!({"v": 1, "store": "never"}), json!({"v": 1, "x": 1})] {
        let out = compile(|s| s["responses"] = bad.clone());
        assert_eq!(out["ok"], json!(false), "{bad}");
    }
}

#[test]
fn refuse_also_refuses_conversation_writes_but_not_reads_or_deletes() {
    let refuse = Some(json!({"v": 1, "server_history": "refuse"}));
    let items = json!({"items": [{"type": "message", "role": "user", "content": "hi"}]});
    for (path, body) in [("/v1/conversations", json!({})), ("/v1/conversations", items.clone()), ("/v1/conversations/c/items", items.clone()),
                         ("/v1/conversations/c", json!({"metadata": {"a": "b"}}))] {
        let o = run(refuse.clone(), path, &body);
        assert_eq!(o.refused, Some((400, "responses_server_history_refused".into(), "provider_policy".into())), "{path}");
    }
    for path in ["/v1/conversations/c", "/v1/conversations/c/items", "/v1/conversations/c/items/i"] {
        assert_eq!(run(refuse.clone(), path, &json!({})).refused, None, "{path}");
    }
    for policy in [None, Some(json!({"v": 1, "server_history": "allow"}))] {
        assert_eq!(run(policy, "/v1/conversations", &items).refused, None);
    }
}
