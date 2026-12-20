//! Capability governance G1 wiring: the tool gate and the MCP gate over a snapshot carrying governance facts.
//! Legacy (or no table) answers byte for byte as before; observe allows and reports would-deny; enforce withholds.
use cc_catalog::mcp_gate::{McpGate, McpSnapshot};
use cc_catalog::tool_gate::{Shape, SnapshotDecider, ToolGate};
use cc_catalog::{Principal2, Snapshot};
use serde_json::{json, Value};

fn base() -> Snapshot {
    let nodes = json!([
        {"id": "org_default", "name": "Acme"},
        {"id": "cat_ops", "parent": "org_default", "name": "Ops"},
        {"id": "ns_tools", "parent": "cat_ops", "name": "Tools"}
    ]);
    let parts = json!({"workspaces": [{"id": "ws_ops", "name": "Ops", "status": "active"}],
                       "bindings": [{"workspace": "ws_ops", "catalog": "cat_ops", "access": "read_write"}]});
    let tools = json!({"registry": [
        {"asset_id": "asset_search", "kind": "tool", "name": "search", "namespace": "ns_tools"},
        {"asset_id": "asset_srv", "kind": "mcp_server", "name": "srv", "namespace": "ns_tools"}],
        "unregistered": "allow"});
    let assets = json!({"assets": [{"id": "asset_search", "namespace": "ns_tools"},
                                   {"id": "asset_srv", "namespace": "ns_tools"}]});
    Snapshot::from_parts_v5("shared", &nodes.to_string(), &parts.to_string(), 1, Some(&tools.to_string()), None,
                            Some(&assets.to_string()))
    .unwrap()
}

fn gov(mode: &str, status: &str, env: &str) -> String {
    json!({"mode": mode,
           "assets": [{"id": "asset_search", "status": status, "environment": env},
                      {"id": "asset_srv", "status": status, "environment": env}],
           "principals": {"alice": "prod"}, "credentials": {"tok_dev": "dev"}})
    .to_string()
}

fn alice() -> Vec<Principal2> {
    vec![serde_json::from_value(json!({"sub": "alice", "kind": "user", "role": "operator", "groups": [],
        "grants": [{"scope": "ns_tools", "privilege": "read", "via": null}],
        "memberships": [{"workspace": "ws_ops", "ws_role": "user", "via": null}]}))
    .unwrap()]
}

fn filter(snap: &Snapshot, credential: Option<&str>) -> Value {
    let d = SnapshotDecider::new(snap, "ws_ops", alice()).with_credential(credential);
    let mut g = ToolGate::new(d, Shape::AnthropicMessages);
    let fields = json!({"tools": [{"name": "search"}, {"name": "other"}]});
    serde_json::from_str(&g.filter_request(&fields.to_string())).unwrap()
}

fn raw_filter(snap: &Snapshot) -> String {
    let mut g = ToolGate::new(SnapshotDecider::new(snap, "ws_ops", alice()), Shape::AnthropicMessages);
    g.filter_request(&json!({"tools": [{"name": "search"}, {"name": "other"}]}).to_string())
}

fn withheld(v: &Value) -> Vec<(String, String)> {
    v["report"]["withheld"].as_array().unwrap().iter()
        .map(|w| (w["key"].as_str().unwrap().to_owned(), w["reason"].as_str().unwrap().to_owned()))
        .collect()
}

#[test]
fn legacy_table_answers_byte_for_byte_as_no_table() {
    let plain = raw_filter(&base());
    let legacy = base().with_governance(&gov("legacy", "legacy_allowed", "prod")).unwrap();
    assert!(legacy.governance().is_none());
    assert_eq!(raw_filter(&legacy), plain);
    assert!(!plain.contains("observed"));
}

#[test]
fn enforce_withholds_legacy_allowed_and_unregistered() {
    let s = base().with_governance(&gov("enforce", "legacy_allowed", "*")).unwrap();
    let v = filter(&s, None);
    assert_eq!(withheld(&v), vec![("search".into(), "legacy_not_approved".into()),
                                  ("other".into(), "unregistered".into())]);
}

#[test]
fn enforce_allows_approved_matching_environment_and_refuses_dev_credential() {
    let s = base().with_governance(&gov("enforce", "approved", "prod")).unwrap();
    let v = filter(&s, None);
    assert_eq!(withheld(&v), vec![("other".into(), "unregistered".into())]);
    let v = filter(&s, Some("tok_dev"));
    assert_eq!(withheld(&v)[0], ("search".into(), "environment_mismatch".into()));
}

#[test]
fn observe_allows_and_reports_would_deny() {
    let s = base().with_governance(&gov("observe", "legacy_allowed", "*")).unwrap();
    let v = filter(&s, None);
    assert!(withheld(&v).is_empty(), "{v}");
    let obs: Vec<(String, String)> = v["observed"].as_array().unwrap().iter()
        .map(|w| (w["key"].as_str().unwrap().to_owned(), w["reason"].as_str().unwrap().to_owned()))
        .collect();
    assert_eq!(obs, vec![("search".into(), "legacy_not_approved".into()), ("other".into(), "unregistered".into())]);
    assert_eq!(v["observed"][0]["asset_id"], "asset_search");
}

fn mcp_call(snap: &Snapshot) -> Value {
    let ms = McpSnapshot::build(None, Some(&json!([{"name": "t", "inputSchema": {"type": "object"}}])), None).unwrap();
    let state = json!({"status": "approved", "observed_digest": ms.digest(),
                       "approved": {"digest": ms.digest(), "tools": ms.tool_names(), "prompts": ms.prompt_names()}});
    let d = SnapshotDecider::new(snap, "ws_ops", alice());
    let mut g = McpGate::new(d, "srv", &state.to_string()).unwrap();
    let call = r#"{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"t","arguments":{}}}"#;
    serde_json::from_str(&g.client(call)).unwrap()
}

#[test]
fn mcp_gate_follows_the_mode() {
    let plain = mcp_call(&base());
    assert_eq!(plain["action"], "forward");
    assert_eq!(plain["records"], json!([]));
    let o = mcp_call(&base().with_governance(&gov("observe", "legacy_allowed", "*")).unwrap());
    assert_eq!(o["action"], "forward");
    assert_eq!(o["records"][0]["outcome"], "would_deny");
    assert_eq!(o["records"][0]["reason"], "legacy_not_approved");
    let e = mcp_call(&base().with_governance(&gov("enforce", "legacy_allowed", "*")).unwrap());
    assert_ne!(e["action"], "forward");
    assert_eq!(e["records"][0]["reason"], "legacy_not_approved");
}

#[test]
fn a_bad_table_refuses_the_snapshot() {
    assert_eq!(base().with_governance(r#"{"mode":"enforce","principals":{"a":"production"}}"#).err(),
               Some("invalid_governance_environment"));
}

fn dup_snap(bindings: Value, mode: &str) -> Snapshot {
    let nodes = json!([
        {"id": "org_default", "name": "Acme"},
        {"id": "cat_ops", "parent": "org_default", "name": "Ops"},
        {"id": "ns_tools", "parent": "cat_ops", "name": "Tools"},
        {"id": "ns_b", "parent": "cat_ops", "name": "B"}
    ]);
    let parts = json!({"workspaces": [{"id": "ws_ops", "name": "Ops", "status": "active"}],
                       "bindings": [{"workspace": "ws_ops", "catalog": "cat_ops", "access": "read_write"}]});
    let tools = json!({"registry": [
        {"asset_id": "asset_search", "kind": "tool", "name": "search", "namespace": "ns_tools"},
        {"asset_id": "asset_search2", "kind": "tool", "name": "search", "namespace": "ns_b"}],
        "unregistered": "allow"});
    let assets = json!({"assets": [{"id": "asset_search", "namespace": "ns_tools"},
                                   {"id": "asset_search2", "namespace": "ns_b"}]});
    let s = Snapshot::from_parts_v5("shared", &nodes.to_string(), &parts.to_string(), 1, Some(&tools.to_string()),
                                    None, Some(&assets.to_string())).unwrap();
    s.with_governance(&json!({"mode": mode,
        "assets": [{"id": "asset_search", "status": "approved", "environment": "*"},
                   {"id": "asset_search2", "status": if mode == "observe" { "legacy_allowed" } else { "approved" },
                    "environment": "*"}],
        "principals": {"alice": "prod"}, "bindings": bindings}).to_string()).unwrap()
}

fn alice_cat() -> Vec<Principal2> {
    vec![serde_json::from_value(json!({"sub": "alice", "kind": "user", "role": "operator", "groups": [],
        "grants": [{"scope": "cat_ops", "privilege": "read", "via": null}],
        "memberships": [{"workspace": "ws_ops", "ws_role": "user", "via": null}]}))
    .unwrap()]
}

#[test]
fn a_bound_duplicate_reports_the_bound_registration() {
    use cc_catalog::tool_gate::ToolDecider;
    let s = dup_snap(json!({"tool:search": "asset_search2"}), "enforce");
    let v = SnapshotDecider::new(&s, "ws_ops", alice_cat()).decide("search");
    assert!(v.allowed, "{v:?}");
    assert_eq!(v.asset_id.as_deref(), Some("asset_search2"));
    // observe: the would-deny names the bound (legacy) registration, not the grant verdict's
    let s = dup_snap(json!({"tool:search": "asset_search2"}), "observe");
    let v = SnapshotDecider::new(&s, "ws_ops", alice_cat()).decide("search");
    assert_eq!((v.allowed, v.would_deny, v.asset_id.as_deref()),
               (true, Some("legacy_not_approved"), Some("asset_search2")));
}
