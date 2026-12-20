//! The workspace's context budgets in the bundle (C3 R3 CT25, Task 14): a versioned optional field. An old bundle
//! without it means the defaults; a field that does not parse is refused (at compile, and at load), never run on the
//! defaults; facts carry the normalized budgets to the hosts.
use cc_embed::api::handle;
use cc_embed::bundle::parse;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn request(edit: impl FnOnce(&mut Value)) -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/bundle/01-compile-single-link.json");
    let case: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut req = case["in"].clone();
    edit(&mut req["workspace_facts"]["settings"]["workspaces"][0]);
    req["v"] = json!(1);
    req["op"] = json!("bundle_compile");
    serde_json::from_str(&handle(&req.to_string())).unwrap()
}

fn payload_text(p: &Value) -> String {
    cc_identity::runtime_sign::canonical(p).unwrap()
}

#[test]
fn budgets_travel_in_the_bundle_and_in_the_facts() {
    let sent = json!({"v": 1, "tool": {"*": 3000, "Bash": 500, "Read": null}, "code": 1200, "table": 800});
    let out = request(|s| s["context_budgets"] = sent.clone());
    assert_eq!(out["ok"], json!(true), "{out}");
    assert_eq!(out["payload"]["body"]["context_budgets"], sent);
    let facts = parse(&payload_text(&out["payload"])).unwrap();
    assert_eq!(
        facts.context_budgets,
        Some(json!({"tool": {"*": 3000, "Bash": 500, "Read": null}, "code": 1200, "table": 800}))
    );
}

#[test]
fn a_bundle_without_the_field_means_the_defaults() {
    let out = request(|_| {});
    assert_eq!(out["ok"], json!(true), "{out}");
    assert!(out["payload"]["body"].get("context_budgets").is_none());
    assert_eq!(parse(&payload_text(&out["payload"])).unwrap().context_budgets, None);
}

#[test]
fn an_unparseable_field_is_refused_at_compile() {
    let long = "x".repeat(129);
    for bad in [
        json!({"v": 2, "code": 1000}),
        json!({"code": 1000}),
        json!({"v": 1, "code": 199}),
        json!({"v": 1, "code": 200_001}),
        json!({"v": 1, "code": "1000"}),
        json!({"v": 1, "code": 1000.5}),
        json!({"v": 1, "pdf": 1000}),
        json!({"v": 1, "tool": {"": 1000}}),
        json!({"v": 1, "tool": {long: 1000}}),
        json!({"v": 1, "tool": {"a\nb": 1000}}),
        json!({"v": 1, "tool": [1000]}),
        json!("code"),
    ] {
        let out = request(|s| s["context_budgets"] = bad.clone());
        assert_eq!(out["ok"], json!(false), "{bad}");
    }
}

#[test]
fn an_unparseable_field_in_a_signed_bundle_is_refused_at_load() {
    let out = request(|s| s["context_budgets"] = json!({"v": 1, "code": 1000}));
    for bad in [json!({"v": 1, "code": 5}), json!({"v": 9}), json!({"v": 1, "tool": {"": 300}}), json!(7), json!(null)] {
        let mut payload = out["payload"].clone();
        payload["body"]["context_budgets"] = bad.clone();
        if bad.is_null() {
            // an explicit null is the absent field
            assert!(parse(&payload_text(&payload)).unwrap().context_budgets.is_none());
        } else {
            assert_eq!(parse(&payload_text(&payload)).err(), Some("invalid_bundle"), "{bad}");
        }
    }
}
