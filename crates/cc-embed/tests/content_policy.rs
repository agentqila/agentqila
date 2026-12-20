//! The content policy in the bundle (embedded content capture, D1): `{v: 1, store, mode}`. Absent, or anything the
//! host cannot read, means no capture (fail closed); a bundle is never refused for it at load.
use cc_embed::api::handle;
use cc_embed::bundle::{parse, ContentMode};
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

fn text(p: &Value) -> String {
    cc_identity::runtime_sign::canonical(p).unwrap()
}

#[test]
fn absent_means_off() {
    let out = request(|_| {});
    assert_eq!(out["ok"], json!(true), "{out}");
    assert!(out["payload"]["body"].get("content").is_none());
    let f = parse(&text(&out["payload"])).unwrap();
    assert!(!f.content.store);
}

#[test]
fn the_policy_travels_in_the_bundle_and_the_facts() {
    for (mode, want) in [("standard", ContentMode::Standard), ("encrypted", ContentMode::Encrypted), ("sealed", ContentMode::Sealed)] {
        let sent = json!({"v": 1, "store": true, "mode": mode});
        let out = request(|s| s["content"] = sent.clone());
        assert_eq!(out["ok"], json!(true), "{out}");
        assert_eq!(out["payload"]["body"]["content"], sent);
        let f = parse(&text(&out["payload"])).unwrap();
        assert!(f.content.store);
        assert_eq!(f.content.mode, want);
    }
}

#[test]
fn a_bad_field_is_refused_at_compile() {
    for bad in [
        json!({"v": 2, "store": true, "mode": "standard"}),
        json!({"v": 1, "store": "yes", "mode": "standard"}),
        json!({"v": 1, "store": true, "mode": "raw"}),
        json!({"v": 1, "store": true}),
        json!({"v": 1, "store": true, "mode": "standard", "x": 1}),
        json!("on"),
    ] {
        let out = request(|s| s["content"] = bad.clone());
        assert_eq!(out["ok"], json!(false), "{bad}");
    }
}

#[test]
fn an_unreadable_field_in_a_signed_bundle_means_off_not_a_refusal() {
    let out = request(|s| s["content"] = json!({"v": 1, "store": true, "mode": "standard"}));
    for bad in [json!({"v": 1, "store": true, "mode": "raw"}), json!({"v": 9}), json!(7), json!({"store": true, "mode": "standard"})] {
        let mut payload = out["payload"].clone();
        payload["body"]["content"] = bad.clone();
        let f = parse(&text(&payload)).unwrap();
        assert!(!f.content.store, "{bad}");
    }
}
