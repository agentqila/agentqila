//! Built-in tool facts of a Responses body (C3 R4 RA29, RA31, RA35): calls per tool, MCP authorization present,
//! MCP servers that are not routes of a CC MCP gateway. Booleans and counts only.
use cc_shape::responses::{builtin_facts, mcp_url_governed};
use serde_json::json;

fn gw() -> Vec<String> {
    vec!["http://127.0.0.1:8760/mcp/".to_string()]
}

#[test]
fn gateway_routes_are_exactly_workspace_and_server() {
    let g = gw();
    assert!(mcp_url_governed("http://127.0.0.1:8760/mcp/ws_1/docs", &g));
    assert!(mcp_url_governed("http://127.0.0.1:8760/mcp/ws_1/docs/", &g));
    for bad in [
        "http://127.0.0.1:8760/mcp/ws_1",
        "http://127.0.0.1:8760/mcp/ws_1/docs/extra",
        "http://127.0.0.1:8760/mcp//docs",
        "http://127.0.0.1:8760/mcp/ws-1/docs",
        "http://127.0.0.1:8760.evil.test/mcp/ws_1/docs",
        "https://127.0.0.1:8760/mcp/ws_1/docs",
        "",
    ] {
        assert!(!mcp_url_governed(bad, &g), "{bad}");
    }
    assert!(!mcp_url_governed("http://127.0.0.1:8760/mcp/ws_1/docs", &[]), "no gateway: nothing is governed");
    assert!(!mcp_url_governed("http://127.0.0.1:8760/mcp/ws_1/docs", &["".to_string()]));
}

#[test]
fn calls_are_counted_per_tool_in_input_and_output_and_outputs_are_not_calls() {
    let body = json!({"input": [
        {"type": "message", "role": "user", "content": "x"},
        {"type": "web_search_call", "id": "1"}, {"type": "web_search_call", "id": "2"},
        {"type": "mcp_call", "id": "3"}, {"type": "mcp_list_tools", "id": "4"},
        {"type": "function_call", "name": "f"}, {"type": "function_call_output", "call_id": "x", "output": "y"},
        {"type": "computer_call_output", "call_id": "z"}, {"type": "shell_call", "id": "5"}
    ], "output": [{"type": "code_interpreter_call", "id": "6"}]});
    let f = builtin_facts(&body, &[]);
    let got: Vec<(&str, u64)> = f.calls.iter().map(|(k, v)| (*k, *v)).collect();
    assert_eq!(got, vec![("code_interpreter", 1), ("mcp", 1), ("shell", 1), ("web_search", 2)]);
    assert!(!f.mcp_authorization_present && f.mcp_server_ungoverned == 0);
}

#[test]
fn mcp_tools_authorization_headers_and_governance() {
    let g = gw();
    let tools = |t: serde_json::Value| json!({"tools": t});
    let f = builtin_facts(&tools(json!([{"type": "mcp", "server_label": "a", "server_url": "http://127.0.0.1:8760/mcp/w/s"}])), &g);
    assert_eq!((f.mcp_authorization_present, f.mcp_server_ungoverned), (false, 0));
    let f = builtin_facts(&tools(json!([
        {"type": "mcp", "server_label": "a", "server_url": "https://x.test/sse", "authorization": "Bearer t"},
        {"type": "mcp", "server_label": "b", "connector_id": "connector_gmail"},
        {"type": "web_search"},
    ])), &g);
    assert_eq!((f.mcp_authorization_present, f.mcp_server_ungoverned), (true, 2), "a connector has no server_url: ungoverned");
    for (k, v) in [("headers", json!({"X": "y"})), ("authorization", json!("t"))] {
        let f = builtin_facts(&tools(json!([{"type": "mcp", "server_label": "a", "server_url": "http://127.0.0.1:8760/mcp/w/s", k: v}])), &g);
        assert!(f.mcp_authorization_present, "{k}");
    }
    for (k, v) in [("headers", json!({})), ("authorization", json!("")), ("authorization", json!(null))] {
        let f = builtin_facts(&tools(json!([{"type": "mcp", "server_label": "a", "server_url": "http://127.0.0.1:8760/mcp/w/s", k: v}])), &g);
        assert!(!f.mcp_authorization_present);
    }
    // nothing of the credentials is in the facts
    assert!(!format!("{:?}", builtin_facts(&tools(json!([{"type": "mcp", "authorization": "SENTINEL-SECRET"}])), &g)).contains("SENTINEL"));
}

// ── the Conversations API paths (C3 R4 Task 12) ─────────────────────────────────────────────────────────────────

#[test]
fn conversation_paths_are_told_by_shape_and_the_items_are_walked_as_an_input() {
    use cc_shape::responses::{conversation_items_back, conversation_path, conversation_view, ConversationPath as C};
    for (path, want) in [
        ("/v1/conversations", Some(C::Collection)),
        ("/openai/v1/Conversations/", Some(C::Collection)),
        ("/v1/conversations/c_1", Some(C::Object)),
        ("/v1/conversations/c_1/items", Some(C::Items)),
        ("/v1/conversations/c_1/items?limit=2", Some(C::Items)),
        ("/v1/conversations/c_1/items/i_1", Some(C::Item)),
        ("/v1/conversations/c_1/items/i_1/x", None),
        ("/v1/conversations/c_1/other", None),
        ("/v1/conversations/%63_1/items", Some(C::Items)),
        ("/v1/responses/r", None),
    ] {
        assert_eq!(conversation_path(path), want, "{path}");
    }
    let mut body = serde_json::json!({"items": [{"type": "message", "role": "user", "content": "hi"}], "metadata": {"a": "b"}});
    let mut view = conversation_view(&body).unwrap().unwrap();
    assert_eq!(view, serde_json::json!({"input": body["items"].clone()}));
    view["input"][0]["content"] = serde_json::json!("changed");
    conversation_items_back(&mut body, &view);
    assert_eq!(body["items"][0]["content"], "changed");
    assert_eq!(body["metadata"], serde_json::json!({"a": "b"}));
    assert!(conversation_view(&serde_json::json!({"metadata": {}})).unwrap().is_none());
    assert!(conversation_view(&serde_json::json!({"items": "x"})).is_err());
}

/// C3 R4 Task 13 (fail closed): a Conversations write's every string position is a slot or refused.
#[test]
fn a_conversation_write_view_scans_metadata_and_refuses_every_other_field() {
    use cc_shape::responses::{conversation_items_back, conversation_write_view, ConversationPath as C, Refusal};
    use serde_json::json;
    let refused = |k: C, b: serde_json::Value| conversation_write_view(k, &b).unwrap_err();
    assert_eq!(refused(C::Collection, json!({"input": "x"})), Refusal::UnknownItem { kind: "input".into() });
    assert_eq!(refused(C::Items, json!({"items": [], "metadata": {"k": "v"}})), Refusal::UnknownItem { kind: "metadata".into() });
    assert_eq!(refused(C::Object, json!({"items": []})), Refusal::UnknownItem { kind: "items".into() });
    assert_eq!(refused(C::Collection, json!({"metadata": {"a key": "v"}})), Refusal::InvalidBody);
    assert_eq!(refused(C::Collection, json!({"metadata": {"k": 1}})), Refusal::InvalidBody);
    assert_eq!(refused(C::Collection, json!({"metadata": "x"})), Refusal::InvalidBody);
    let mut body = json!({"items": [{"type": "message", "role": "user", "content": "hi"}], "metadata": {"topic": "t"}});
    let mut view = conversation_write_view(C::Collection, &body).unwrap().unwrap();
    let slots = cc_shape::slots(cc_shape::Family::OpenaiResponses, &view);
    let texts: Vec<_> = cc_shape::slot_texts(&view, &slots).into_iter().flatten().collect();
    assert!(texts.contains(&"hi".to_string()) && texts.contains(&"t".to_string()), "{texts:?}");
    view["metadata"]["topic"] = json!("[guarded]");
    conversation_items_back(&mut body, &view);
    assert_eq!(body["metadata"]["topic"], "[guarded]");
    let update = conversation_write_view(C::Object, &json!({"metadata": {"k": "v"}})).unwrap().unwrap();
    assert_eq!(update, json!({"input": [], "metadata": {"k": "v"}}));
    assert!(conversation_write_view(C::Object, &json!({})).unwrap().is_none());
}
