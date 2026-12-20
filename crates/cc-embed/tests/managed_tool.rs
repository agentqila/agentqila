//! Bedrock action-group event -> tool key, verdict and deny response.
use cc_embed::managed_tool::*;

fn fixture(name: &str) -> String {
    std::fs::read_to_string(format!("{}/tests/fixtures/managed/{name}", env!("CARGO_MANIFEST_DIR"))).unwrap()
}

#[test]
fn api_path_event_maps_to_group_dot_path() {
    let c = parse_action_event(&fixture("bedrock_action_event.json")).unwrap();
    assert_eq!(c.key, "orders./orders/{id}");
    assert_eq!(c.op, "GET");
    assert_eq!((c.action_group.as_str(), c.session_id.as_str(), c.agent_id.as_str()), ("orders", "sess-0001", "AGENT12345"));
}

#[test]
fn function_event_maps_to_group_dot_function() {
    let c = parse_action_event(&fixture("bedrock_function_event.json")).unwrap();
    assert_eq!(c.key, "orders.cancel_order");
    assert_eq!(c.op, "cancel_order");
}

#[test]
fn missing_action_group_is_refused() {
    assert_eq!(parse_action_event(r#"{"apiPath":"/x","httpMethod":"GET"}"#), Err("bad_event"));
    assert_eq!(parse_action_event(r#"{"actionGroup":"g"}"#), Err("bad_event"));
    assert_eq!(parse_action_event("not json"), Err("bad_event"));
    assert_eq!(parse_action_event(r#"{"actionGroup":"g","function":"f","sessionId":"a b"}"#), Err("bad_event"));
}

#[test]
fn over_256k_is_refused() {
    let big = format!(r#"{{"actionGroup":"g","function":"f","pad":"{}"}}"#, "x".repeat(256 * 1024));
    assert_eq!(parse_action_event(&big), Err("too_large"));
}

#[test]
fn parameters_are_never_in_the_key() {
    for f in ["bedrock_action_event.json", "bedrock_function_event.json"] {
        let c = parse_action_event(&fixture(f)).unwrap();
        let all = format!("{c:?}");
        assert!(!all.contains("SECRET_MARKER_7f3a"), "{all}");
    }
}

// --- verdict and response ----------------------------------------------------------------------------------------

use cc_embed::bundle::{self, BundleFacts, CompileInput};
use serde_json::{json, Value};

fn facts(list: Value) -> BundleFacts {
    facts_with(Some(list), "allow")
}

fn facts_with(list: Option<Value>, unregistered: &str) -> BundleFacts {
    let app = json!({"sub": "sp_app", "kind": "service_principal", "role": "operator", "grants": [],
                     "memberships": [{"workspace": "ws_a"}]});
    let mut req = json!({
        "workspace": "ws_a", "org": "org_a", "chain": [app],
        "issue": {"iss": "inst", "aud": ["tok_app"], "credential_id": "tok_app", "iat": 1, "policy_version": 1, "auth_epoch": 1},
        "workspace_facts": {
            "catalog": {"nodes": [{"id": "org_a", "name": "Org"}],
                        "workspaces": {"workspaces": [{"id": "ws_a", "name": "A"}], "bindings": []},
                        "tools": {"registry": [], "unregistered": unregistered}},
            "settings": {"workspaces": [{"workspace": "ws_a", "placement": "proxy_or_embedded"}]}},
    });
    if let Some(l) = list {
        req["use_list"] = l;
        req["config_version"] = json!(12);
    }
    let input: CompileInput = serde_json::from_str(&req.to_string()).unwrap();
    let payload = bundle::compile(&input).expect("compiles");
    bundle::parse(&cc_identity::runtime_sign::canonical(&payload).unwrap()).expect("parses")
}

fn list(require_agent: bool) -> Value {
    json!({"application": "app_1", "workspace": "ws_a", "org": "org_a", "mode": "enforce", "version": 4, "grants_version": 9,
           "require_agent": require_agent,
           "grants": [{"kind": "tool", "name": "orders.cancel_order", "workspace": "ws_a", "org": "org_a"}],
           "agents": {}})
}

#[test]
fn listed_tool_is_allowed() {
    let c = parse_action_event(&fixture("bedrock_function_event.json")).unwrap();
    let v = decide(&facts(list(false)), None, &c);
    assert!(v.allowed, "{v:?}");
    assert_eq!((v.tool.as_str(), v.text), ("orders.cancel_order", None));
}

#[test]
fn unlisted_tool_is_denied_with_use_list_code() {
    let c = parse_action_event(&fixture("bedrock_action_event.json")).unwrap();
    let v = decide(&facts(list(false)), None, &c);
    // an API-path key is not a tool key: withheld, never decided in a sanitised form
    assert_eq!((v.allowed, v.code.as_str()), (false, "invalid_tool"));
    assert_eq!(v.text.as_deref(), Some("AgentQila refused this tool call (invalid_tool)."));
    assert_eq!(v.tool, "orders._orders__id_");
    // a valid but unlisted key is the use list's verdict
    let f = parse_action_event(&fixture("bedrock_function_event.json")).unwrap();
    let f = BedrockToolCall { key: "orders.other".into(), ..f };
    assert_eq!(decide(&facts(list(false)), None, &f).code, "not_in_use_list");
}

fn call(key: &str) -> BedrockToolCall {
    BedrockToolCall { key: key.into(), action_group: "g".into(), op: "o".into(), session_id: String::new(), agent_id: String::new() }
}

#[test]
fn sanitised_collisions_never_ride_a_grant() {
    let l = json!({"application": "app_1", "workspace": "ws_a", "org": "org_a", "mode": "enforce", "version": 4, "grants_version": 9,
                   "require_agent": false, "agents": {},
                   "grants": [{"kind": "tool", "name": "g._x", "workspace": "ws_a", "org": "org_a"}]});
    let f = facts(l);
    assert!(decide(&f, None, &call("g._x")).allowed);
    for k in ["g./x", "g.{x}", "g.//x", "g./{x}"] {
        let v = decide(&f, None, &call(k));
        assert_eq!((v.allowed, v.code.as_str()), (false, "invalid_tool"), "{k}");
        assert!(v.text.is_some());
    }
}

#[test]
fn without_a_use_list_the_unregistered_policy_decides() {
    let c = call("g.unknown_tool");
    let w = decide(&facts_with(None, "withhold"), None, &c);
    assert_eq!((w.allowed, w.code.as_str()), (false, "unregistered"));
    assert!(w.text.is_some());
    assert!(decide(&facts_with(None, "allow"), None, &c).allowed);
    // an invalid key is withheld under either policy
    assert!(!decide(&facts_with(None, "allow"), None, &call("g./x")).allowed);
}

#[test]
fn require_agent_without_agent_is_denied() {
    let c = parse_action_event(&fixture("bedrock_function_event.json")).unwrap();
    let f = facts(list(true));
    let v = decide(&f, None, &c);
    assert_eq!((v.allowed, v.code.as_str()), (false, "agent_required"));
    assert!(decide(&f, Some("order_agent"), &c).allowed);
}

#[test]
fn deny_response_has_failure_state_and_echoes_action_group_and_api_path() {
    let ev = fixture("bedrock_action_event.json");
    let c = parse_action_event(&ev).unwrap();
    let v = decide(&facts(list(false)), None, &c);
    let out = deny_response(&ev, &v).unwrap();
    let r: Value = serde_json::from_str(&out).unwrap();
    assert_eq!(r["messageVersion"], "1.0");
    assert_eq!(r["response"]["responseState"], "FAILURE");
    assert_eq!((r["response"]["actionGroup"].as_str(), r["response"]["apiPath"].as_str()), (Some("orders"), Some("/orders/{id}")));
    assert_eq!(r["response"]["httpMethod"], "GET");
    assert_eq!(r["response"]["responseBody"]["application/json"]["body"].as_str(), v.text.as_deref());
    assert!(!out.contains("SECRET_MARKER_7f3a") && !out.contains("order-agent"), "{out}");
}

#[test]
fn function_deny_response_uses_function_shape() {
    let ev = fixture("bedrock_function_event.json");
    let v = ManagedVerdict { allowed: false, code: "no_grant".into(), tool: "orders.cancel_order".into(), text: Some("AgentQila refused this tool call (no_grant).".into()) };
    let r: Value = serde_json::from_str(&deny_response(&ev, &v).unwrap()).unwrap();
    assert_eq!(r["response"]["function"], "cancel_order");
    assert_eq!(r["response"]["functionResponse"]["responseState"], "FAILURE");
    assert_eq!(r["response"]["functionResponse"]["responseBody"]["TEXT"]["body"], "AgentQila refused this tool call (no_grant).");
    assert!(r["response"].get("responseState").is_none());
    assert_eq!(deny_response("{}", &v), Err("bad_event"));
}
