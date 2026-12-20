//! The secret / PII policy a bundle carries is the proxy's effective one (fix round 1, I-1): secrets blocked in
//! requests and replies and PII redacted unless the vault is on. Relaxations are capped at what the proxy can reach
//! (Task 4b): its per-client relaxation stops at secrets warned on and PII not redacted, so a workspace `pass` compiles
//! to `warn`, `redact` (which the proxy never does to a secret) to `block`, and PII redaction is off while the vault
//! tokenizes (the proxy never runs both). Every bundle now runs: the scanners are in Rust.
use cc_embed::api::handle;
use cc_embed::bundle::parse;
use cc_embed::runtime::{Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn compile(edit: impl FnOnce(&mut Value)) -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/bundle/01-compile-single-link.json");
    let case: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut req = case["in"].clone();
    edit(&mut req["workspace_facts"]["settings"]["workspaces"][0]);
    req["v"] = json!(1);
    req["op"] = json!("bundle_compile");
    let out: Value = serde_json::from_str(&handle(&req.to_string())).unwrap();
    assert_eq!(out["ok"], json!(true), "{out}");
    out["payload"].clone()
}

fn unset(s: &mut Value) {
    let o = s.as_object_mut().unwrap();
    o.remove("redact_pii");
    o.remove("on_secrets");
}

#[test]
fn defaults_are_the_proxys_effective_policy() {
    let p = compile(unset);
    assert_eq!(p["body"]["provider"], json!({"redact_pii": false, "on_secrets": "block"}), "vault on: no redaction");
    let p = compile(|s| {
        unset(s);
        s["vault"]["enabled"] = json!(false);
    });
    assert_eq!(p["body"]["provider"], json!({"redact_pii": true, "on_secrets": "block"}), "vault off: PII redacted");
    let p = compile(|s| {
        s["redact_pii"] = json!(false);
        s["on_secrets"] = json!("warn");
        s["vault"]["enabled"] = json!(false);
    });
    assert_eq!(p["body"]["provider"], json!({"redact_pii": false, "on_secrets": "warn"}), "the proxy's relaxation");
}

#[test]
fn relaxations_are_capped_at_what_the_proxy_reaches() {
    for (redact, vault, secrets, want) in [
        (false, false, "pass", json!({"redact_pii": false, "on_secrets": "warn"})),
        (true, false, "redact", json!({"redact_pii": true, "on_secrets": "block"})),
        (true, true, "block", json!({"redact_pii": false, "on_secrets": "block"})),
    ] {
        let p = compile(|s| {
            s["redact_pii"] = json!(redact);
            s["on_secrets"] = json!(secrets);
            s["vault"]["enabled"] = json!(vault);
        });
        assert_eq!(p["body"]["provider"], want, "{redact} {vault} {secrets}");
    }
}

fn runtime(edit: impl FnOnce(&mut Value)) -> Result<Runtime, &'static str> {
    let payload = compile(edit);
    let facts = parse(&payload.to_string()).unwrap();
    Runtime::new(facts, None, Config::new([1; 32]))
}

#[test]
fn every_policy_runs() {
    assert!(runtime(unset).is_ok(), "the default blocks secrets, in Rust");
    for (redact, secrets) in [(true, "pass"), (false, "warn"), (false, "redact"), (false, "block"), (false, "pass")] {
        let r = runtime(|s| {
            s["redact_pii"] = json!(redact);
            s["on_secrets"] = json!(secrets);
        });
        assert!(r.is_ok(), "{redact} {secrets}");
    }
}

#[test]
fn a_signed_bundle_beyond_the_cap_is_capped_at_load() {
    // a bundle signed before the cap (or by another compiler) saying pass / redact: the runtime acts as warn / block
    let mut payload = compile(unset);
    payload["body"]["provider"] = json!({"redact_pii": true, "on_secrets": "pass"});
    let facts = parse(&payload.to_string()).unwrap();
    let (redact, action) = facts.provider.effective(facts.vault.enabled);
    assert_eq!((redact, action), (false, Some("warn")), "vault on: no redaction; pass acts as warn");
    payload["body"]["provider"]["on_secrets"] = json!("redact");
    let facts = parse(&payload.to_string()).unwrap();
    assert_eq!(facts.provider.effective(false), (true, None), "redact acts as the engine's block");
}

/// Task 7 (Task 4 gap 6): the control plane may send the workspace's display name; the bundle carries it, parse keeps
/// it, and a name with a control character (or an empty one) refuses the compile; without one the body has no key.
#[test]
fn the_workspace_name_travels_in_the_bundle() {
    let p = compile(|s| s["name"] = json!("Fin team"));
    assert_eq!(p["body"]["workspace_name"], json!("Fin team"));
    let payload = cc_identity::runtime_sign::canonical(&p).unwrap();
    assert_eq!(parse(&payload).unwrap().workspace_name.as_deref(), Some("Fin team"));
    assert!(compile(|_| {})["body"].get("workspace_name").is_none());
    for bad in ["", "a\nb", "a\u{7f}"] {
        let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/bundle/01-compile-single-link.json");
        let case: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
        let mut req = case["in"].clone();
        req["workspace_facts"]["settings"]["workspaces"][0]["name"] = json!(bad);
        req["v"] = json!(1);
        req["op"] = json!("bundle_compile");
        let out: Value = serde_json::from_str(&handle(&req.to_string())).unwrap();
        assert_eq!(out["ok"], json!(false), "{bad:?}");
    }
}
