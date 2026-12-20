//! The application use list in the embedded bundle: compiled on the control plane (digested), verified on the host,
//! and decided there with the same rule as the proxy (`cc_catalog::use_list`). The shared fixtures
//! (`fixtures/use_list/cases.json`) are replayed through a compiled bundle; the cross-workspace / cross-org cases are
//! skipped (a bundle is for its own workspace and org, so they cannot be expressed).
use cc_catalog::tool_gate::ToolDecider;
use cc_catalog::use_list::{use_decide, UseKind, UseList, UseVerdict};
use cc_embed::bundle::{self, BundleDecider, CompileInput};
use serde_json::{json, Value};
use std::path::Path;

fn fixture() -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../fixtures/use_list/cases.json");
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn input(use_list: Option<Value>) -> CompileInput {
    let app = json!({"sub": "sp_app", "kind": "service_principal", "role": "operator", "grants": [],
                     "memberships": [{"workspace": "ws_a"}]});
    let mut req = json!({
        "workspace": "ws_a", "org": "org_a", "chain": [app],
        "issue": {"iss": "inst", "aud": ["tok_app"], "credential_id": "tok_app", "iat": 1, "policy_version": 1,
                  "auth_epoch": 1},
        "workspace_facts": {
            "catalog": {"nodes": [{"id": "org_a", "name": "Org"}],
                        "workspaces": {"workspaces": [{"id": "ws_a", "name": "A"}], "bindings": []},
                        "tools": {"registry": [], "unregistered": "allow"}},
            "settings": {"workspaces": [{"workspace": "ws_a", "placement": "proxy_or_embedded"}]}},
    });
    if let Some(l) = use_list {
        req["use_list"] = l;
        req["config_version"] = json!(12);
    }
    serde_json::from_str(&req.to_string()).unwrap()
}

fn host(use_list: Option<Value>) -> (Value, bundle::BundleFacts) {
    let payload = bundle::compile(&input(use_list)).expect("compiles");
    let text = cc_identity::runtime_sign::canonical(&payload).unwrap();
    (payload, bundle::parse(&text).expect("parses"))
}

fn case_list(doc: &Value, c: &Value) -> Value {
    let mut list = doc["list"].clone();
    if let Some(m) = c.get("mode") {
        list["mode"] = m.clone();
    }
    if c.get("empty") == Some(&json!(true)) {
        list["grants"] = json!([]);
    }
    if c.get("unavailable") == Some(&json!(true)) {
        list["facts_unavailable"] = json!(true);
    }
    if c.get("require_agent") == Some(&json!(true)) {
        list["require_agent"] = json!(true);
    }
    list
}

#[test]
fn the_shared_fixtures_decide_the_same_through_a_bundle() {
    let doc = fixture();
    let mut replayed = 0;
    for c in doc["cases"].as_array().unwrap() {
        if c.get("workspace").is_some() || c.get("org").is_some() || c.get("capabilities").is_some() {
            continue;
        }
        let list_v = case_list(&doc, c);
        let list: UseList = serde_json::from_value(list_v.clone()).unwrap();
        let (_, facts) = host(Some(list_v));
        let u = facts.use_list.as_ref().expect("the bundle carries the list");
        let agent = c.get("agent").and_then(Value::as_str);
        let kind = c.get("kind").and_then(Value::as_str).and_then(UseKind::parse);
        let key = c["key"].as_str().unwrap();
        let got = u.decide(agent, kind, key);
        assert_eq!(got.verdict, use_decide(&list, "ws_a", "org_a", agent, kind, key).verdict, "{}", c["name"]);
        let (verdict, reason) = match got.verdict {
            UseVerdict::Allow => ("allow", None),
            UseVerdict::Deny(r) => ("deny", Some(r)),
            UseVerdict::WouldDeny(r) => ("would_deny", Some(r)),
        };
        assert_eq!(json!([verdict, reason]), c["expect"], "{}", c["name"]);
        if kind.is_none() {
            // the host's tool decider (what tool_execute and the request gate use) applies it after the tool verdict
            let d = BundleDecider::new(&facts).for_agent(agent).decide(key);
            match got.verdict {
                UseVerdict::Allow => assert!(d.allowed && d.would_deny.is_none(), "{}", c["name"]),
                UseVerdict::Deny(r) => assert!(!d.allowed && d.reason == r, "{}", c["name"]),
                UseVerdict::WouldDeny(r) => assert!(d.allowed && d.would_deny == Some(r), "{}", c["name"]),
            }
        }
        replayed += 1;
    }
    assert!(replayed >= 17, "{replayed}");
}

#[test]
fn a_credential_without_an_application_compiles_as_before() {
    let (payload, facts) = host(None);
    assert!(payload["body"].get("use_list").is_none());
    assert_eq!(payload["body"]["tools"]["in_force"], json!(false));
    assert!(facts.use_list.is_none());
    assert!(BundleDecider::new(&facts).decide("anything").allowed);
}

#[test]
fn the_bundle_holds_digests_versions_and_turns_the_gate_on_in_enforce() {
    let doc = fixture();
    let (payload, facts) = host(Some(doc["list"].clone()));
    let u = &payload["body"]["use_list"];
    let text = u.to_string();
    for name in ["search", "github", "summarise", "foreign"] {
        assert!(!text.contains(name), "{name} in the bundle");
    }
    // the grant of another org is not counted, so not carried
    assert_eq!(u["granted"].as_array().unwrap().len(), 3);
    assert_eq!(u["agents"]["triager"].as_array().unwrap().len(), 1);
    assert_eq!(u["agents"]["mute"].as_array().unwrap().len(), 0);
    assert_eq!((u["mode"].as_str(), u["version"].as_u64(), u["config_version"].as_u64()), (Some("enforce"), Some(4), Some(12)));
    assert_eq!(payload["body"]["tools"]["in_force"], json!(true));
    let s = facts.use_list.as_ref().unwrap().summary();
    assert_eq!((s["granted"].as_u64(), s["config_version"].as_u64()), (Some(3), Some(12)));
    // observe leaves the gate's force as the registry has it
    let mut l = doc["list"].clone();
    l["mode"] = json!("observe");
    assert_eq!(host(Some(l)).0["body"]["tools"]["in_force"], json!(false));
}

#[test]
fn a_list_of_another_workspace_or_a_widened_agent_is_refused() {
    let mut l = fixture()["list"].clone();
    l["workspace"] = json!("ws_b");
    assert_eq!(bundle::compile(&input(Some(l))).err(), Some(bundle::Refusal::InvalidFacts));
    // a tampered payload whose agent set is not within the application's is not a bundle
    let (mut payload, _) = host(Some(fixture()["list"].clone()));
    payload["body"]["use_list"]["agents"]["triager"] = json!(["0123456789abcdef0123456789abcdef"]);
    let text = cc_identity::runtime_sign::canonical(&payload).unwrap();
    assert_eq!(bundle::parse(&text).err(), Some("invalid_bundle"));
}

#[test]
fn tool_execute_carries_would_deny_and_the_agent() {
    let mut l = fixture()["list"].clone();
    l["mode"] = json!("observe");
    let (payload, _) = host(Some(l));
    let text = cc_identity::runtime_sign::canonical(&payload).unwrap();
    let run = |key: &str, agent: Option<&str>| -> Value {
        let mut req = json!({"v": 1, "op": "tool_execute", "payload": text, "request_id": "r1", "key": key, "now": 2.0});
        if let Some(a) = agent {
            req["agent"] = json!(a);
        }
        serde_json::from_str(&cc_embed::api::handle(&req.to_string())).unwrap()
    };
    let out = run("delete_repo", None);
    assert_eq!((out["outcome"].as_str(), out["records"][0]["would_deny"].as_str()), (Some("allowed"), Some("not_in_use_list")), "{out}");
    let out = run("search", Some("triager"));
    assert_eq!(out["records"][0]["would_deny"], "agent_narrowed");
    assert_eq!(out["records"][0]["agent"], "triager");
    let out = run("search", None);
    assert!(out["records"][0].get("would_deny").is_none());
    // the record passes the control plane's ingest check
    let rec = run("search", Some("triager"))["records"][0].clone();
    let req = json!({"v": 1, "op": "ingest_check", "batch": [rec.clone()],
                     "facts": {"org": "org_a", "workspace": "ws_a", "principal": "sp_app", "chain": ["sp_app"]}});
    let ans: Value = serde_json::from_str(&cc_embed::api::handle(&req.to_string())).unwrap();
    assert_eq!(ans["refused"], json!([]), "{ans}");
    assert_eq!(rec["kind"], "tool_decision");
    // enforce withholds
    let (payload, _) = host(Some(fixture()["list"].clone()));
    let text = cc_identity::runtime_sign::canonical(&payload).unwrap();
    let req = json!({"v": 1, "op": "tool_execute", "payload": text, "request_id": "r1", "key": "search", "now": 2.0,
                     "agent": "triager"});
    let out: Value = serde_json::from_str(&cc_embed::api::handle(&req.to_string())).unwrap();
    assert_eq!((out["outcome"].as_str(), out["reason"].as_str()), (Some("withheld"), Some("agent_narrowed")));
}

#[test]
fn require_agent_applies_to_tool_checks_not_to_the_model_call_gate() {
    let mut l = fixture()["list"].clone();
    l["require_agent"] = json!(true);
    let (payload, facts) = host(Some(l));
    assert_eq!(payload["body"]["use_list"]["require_agent"], json!(true));
    let gate = BundleDecider::new(&facts);
    assert!(gate.decide("search").allowed, "the model-call gate decides with the application's list");
    let check = gate.for_agent(None).decide("search");
    assert_eq!((check.allowed, check.reason), (false, "agent_required"));
    assert!(gate.for_agent(Some("other")).decide("search").allowed);
}
