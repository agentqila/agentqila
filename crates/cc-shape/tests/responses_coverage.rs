//! Every string position of a rich Responses body is a slot or on the published never-text list (the property RM3
//! checks across generated bodies; here over one body that has an item of every known type), and the infallible
//! walk and the refusing walk agree on what they accept.
#![recursion_limit = "512"]
use cc_shape::responses::{is_configuration_field, try_slots, KNOWN_FIELDS, NEVER_TEXT};
use cc_shape::{slots, Family, PathPart};
use serde_json::{json, Value};

fn rich() -> Value {
    json!({
        "model": "gpt-5", "instructions": "ins", "store": false, "user": "u", "safety_identifier": "s",
        "previous_response_id": "resp_0", "conversation": "conv_0", "tool_choice": "auto",
        "tools": [{"type": "function", "name": "f", "description": "d", "parameters": {"type": "object"}}],
        "prompt": {"id": "pmpt_1", "version": "1", "variables": {
            "a": "va", "b": {"type": "input_text", "text": "vb"}, "c": {"type": "input_image", "image_url": "u", "detail": "auto"},
            "d": {"type": "input_file", "file_id": "f", "filename": "n", "file_data": "x", "file_url": "u"}}},
        "metadata": {"k": "v"},
        "input": [
            {"type": "message", "id": "m", "status": "completed", "role": "user", "content": [
                {"type": "input_text", "text": "t"}, {"type": "input_image", "image_url": "i", "file_id": "f", "detail": "low"},
                {"type": "input_file", "file_id": "f", "filename": "n", "file_data": "d", "file_url": "u"},
                {"type": "input_audio", "input_audio": {"data": "d", "format": "wav"}}]},
            {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "o", "annotations": [{"type": "url_citation", "url": "u", "title": "t"}],
                 "logprobs": [{"token": "o", "logprob": -1.0}]}, {"type": "refusal", "refusal": "r"}]},
            {"type": "reasoning", "id": "rs", "encrypted_content": "enc", "status": "completed",
             "summary": [{"type": "summary_text", "text": "s"}], "content": [{"type": "reasoning_text", "text": "c"}]},
            {"type": "function_call", "id": "fc", "call_id": "c1", "name": "f", "status": "completed", "arguments": "{\"a\": \"b\"}"},
            {"type": "function_call_output", "id": "fo", "call_id": "c1", "status": "completed", "output": [
                {"type": "input_text", "text": "o"}, {"type": "input_image", "image_url": "i", "detail": "low"},
                {"type": "input_file", "file_id": "f", "filename": "n", "file_data": "d"}]},
            {"type": "custom_tool_call", "id": "ct", "call_id": "c2", "name": "n", "input": "i"},
            {"type": "custom_tool_call_output", "id": "cto", "call_id": "c2", "output": "o"},
            {"type": "web_search_call", "id": "ws", "status": "completed", "action": {
                "type": "search", "query": "q", "queries": ["q"], "sources": [{"type": "url", "url": "u"}]}},
            {"type": "file_search_call", "id": "fs", "status": "completed", "queries": ["q"], "results": [
                {"file_id": "f", "filename": "n", "score": 1, "attributes": {"k": "v"}, "text": "t"}]},
            {"type": "code_interpreter_call", "id": "ci", "container_id": "c", "status": "completed", "code": "c", "outputs": [
                {"type": "logs", "logs": "l"}, {"type": "image", "url": "u"}]},
            {"type": "computer_call", "id": "cc", "call_id": "c3", "status": "completed",
             "action": {"type": "type", "text": "t", "x": 1, "y": 2, "keys": ["a"], "button": "left", "path": [{"x": 1, "y": 2}]},
             "pending_safety_checks": [{"id": "sc", "code": "k", "message": "m"}]},
            {"type": "computer_call_output", "id": "cco", "call_id": "c3", "status": "completed",
             "output": {"type": "computer_screenshot", "image_url": "u", "file_id": "f"},
             "acknowledged_safety_checks": [{"id": "sc", "code": "k", "message": "m"}]},
            {"type": "local_shell_call", "id": "ls", "call_id": "c4", "status": "completed", "action": {
                "type": "exec", "command": ["a"], "env": {"K": "v"}, "timeout_ms": 1, "user": "root", "working_directory": "/"}},
            {"type": "local_shell_call_output", "id": "lso", "status": "completed", "output": "o"},
            {"type": "shell_call", "id": "sh", "call_id": "c5", "status": "completed", "action": {"commands": ["a"], "timeout_ms": 1}},
            {"type": "shell_call_output", "id": "sho", "call_id": "c5", "output": [
                {"stdout": "o", "stderr": "e", "outcome": {"type": "exit", "exit_code": 0}}]},
            {"type": "apply_patch_call", "id": "ap", "call_id": "c6", "status": "completed",
             "operation": {"type": "update_file", "path": "p", "diff": "d"}},
            {"type": "apply_patch_call_output", "id": "apo", "call_id": "c6", "status": "completed", "output": "o"},
            {"type": "mcp_list_tools", "id": "ml", "server_label": "s", "tools": [
                {"name": "n", "description": "d", "input_schema": {"type": "object"}, "annotations": {"k": "v"}}]},
            {"type": "mcp_call", "id": "mc", "server_label": "s", "name": "n", "arguments": "{\"a\": \"b\"}", "output": "o", "error": "e"},
            {"type": "mcp_approval_request", "id": "mar", "server_label": "s", "name": "n", "arguments": "{\"a\": \"b\"}"},
            {"type": "mcp_approval_response", "id": "mre", "approval_request_id": "mar", "approve": true, "reason": "r"},
            {"type": "image_generation_call", "id": "ig", "status": "completed", "result": "AAAA", "revised_prompt": "p"},
            {"type": "item_reference", "id": "msg_1"}
        ]
    })
}

fn strings(v: &Value, path: &mut Vec<PathPart>, out: &mut Vec<Vec<PathPart>>) {
    match v {
        Value::String(_) => out.push(path.clone()),
        Value::Array(a) => {
            for (i, x) in a.iter().enumerate() {
                path.push(PathPart::Index(i));
                strings(x, path, out);
                path.pop();
            }
        }
        Value::Object(m) => {
            for (k, x) in m {
                path.push(PathPart::Owned(k.clone()));
                strings(x, path, out);
                path.pop();
            }
        }
        _ => {}
    }
}

/// A listed place covers everything below it.
fn pattern_matches(pattern: &str, path: &[PathPart]) -> bool {
    let shape: Vec<String> = path
        .iter()
        .map(|p| match p {
            PathPart::Index(_) => "[]".to_string(),
            other => other.key().unwrap_or("").to_string(),
        })
        .collect();
    // "input[].type" is ["input", "[]", "type"]
    let want: Vec<String> = pattern.replace("[]", ".[].").split('.').filter(|s| !s.is_empty()).map(str::to_string).collect();
    want.len() <= shape.len() && want.iter().zip(&shape).all(|(w, s)| w == "*" || w == s)
}

#[test]
fn every_string_position_is_a_slot_or_never_text() {
    let body = rich();
    let slot_paths: Vec<Vec<PathPart>> = slots(Family::OpenaiResponses, &body).into_iter().map(|s| s.path).collect();
    let mut all = Vec::new();
    strings(&body, &mut Vec::new(), &mut all);
    let mut uncovered = Vec::new();
    for p in &all {
        let top = p.first().and_then(PathPart::key).unwrap_or("");
        let covered = slot_paths.contains(p)
            || (p.len() == 1 && is_configuration_field(top))
            || NEVER_TEXT.iter().any(|pat| pattern_matches(pat, p))
            // configuration objects (`tools`, `reasoning`, `text`, ...) are wholly configuration
            || (is_configuration_field(top) && p.len() > 1);
        if !covered {
            uncovered.push(cc_shape::path::path_to_json(p).to_string());
        }
    }
    assert!(uncovered.is_empty(), "string positions that are neither a slot nor never-text: {uncovered:?}");
    // and the slots exist: a body with a string in each read place has many
    assert!(slot_paths.len() >= 35, "only {} slots", slot_paths.len());
}

#[test]
fn the_rich_body_is_accepted_and_the_two_walks_agree() {
    let body = rich();
    let fallible = try_slots(&body).expect("every item type in the body is known");
    assert_eq!(fallible, slots(Family::OpenaiResponses, &body));
    assert!(KNOWN_FIELDS.contains(&"input"));
}

#[test]
fn slot_order_is_the_same_on_every_walk() {
    let body = rich();
    let first = slots(Family::OpenaiResponses, &body);
    for _ in 0..5 {
        assert_eq!(slots(Family::OpenaiResponses, &body), first);
    }
}

// ---- request facts and the workspace policy (C3 R4 Task 8: RA10, RA12, RA14, RA15, RA17) ----

mod policy {
    use cc_shape::responses::{check, request_facts, Policy, BACKGROUND_REFUSED, HISTORY_REFUSED, STORE_REFUSED};
    use serde_json::json;

    #[test]
    fn facts_count_what_the_provider_holds_and_nothing_else() {
        let f = request_facts(&json!({"model": "m", "input": [{"type": "item_reference", "id": "a"}, {"type": "item_reference", "id": "b"},
            {"role": "user", "content": "x"}], "previous_response_id": "resp_1", "prompt": {"id": "p"}, "mystery": 1, "store": true}));
        assert!(f.previous_response && f.stored_prompt && f.response_stored && f.server_history());
        assert_eq!((f.item_references, f.unknown_fields), (2, 1));
        assert!(!f.conversation && !f.background);
        let none = request_facts(&json!({"model": "m", "input": "hi", "previous_response_id": null, "conversation": null, "prompt": {"variables": {}}}));
        assert!(!none.server_history() && none.response_stored);
        assert!(!request_facts(&json!({"input": "hi", "store": false})).response_stored);
        assert!(request_facts(&json!({"conversation": {"id": "c"}})).server_history());
    }

    #[test]
    fn the_verdict_follows_the_policy_in_order() {
        let strict = Policy { refuse_server_history: true, no_store: true };
        let b = json!({"input": "hi", "background": true, "previous_response_id": "r", "store": true});
        assert_eq!(check(&b, &strict, false).refuse, Some(BACKGROUND_REFUSED));
        assert_eq!(check(&b, &Policy::default(), false).refuse, Some(BACKGROUND_REFUSED));
        assert_eq!(check(&b, &Policy::default(), true).refuse, None);
        let h = json!({"input": "hi", "previous_response_id": "r", "store": true});
        assert_eq!(check(&h, &strict, false).refuse, Some(HISTORY_REFUSED));
        assert_eq!(check(&h, &Policy { no_store: true, ..Default::default() }, false).refuse, Some(STORE_REFUSED));
        assert_eq!(check(&h, &Policy::default(), false).refuse, None);
        let v = check(&json!({"input": "hi"}), &strict, false);
        assert_eq!((v.refuse, v.force_store_off), (None, true));
        assert!(!check(&json!({"input": "hi"}), &strict, true).force_store_off);
        assert!(!check(&json!({"input": "hi", "store": false}), &strict, false).force_store_off);
    }

    #[test]
    fn the_policy_reads_only_known_values() {
        assert_eq!(Policy::from_value(&json!({})), Some(Policy::default()));
        assert_eq!(
            Policy::from_value(&json!({"v": 1, "server_history": "refuse", "store": "no_store"})),
            Some(Policy { refuse_server_history: true, no_store: true })
        );
        for bad in [json!({"server_history": "no"}), json!({"store": 1}), json!({"x": "allow"}), json!("allow"), json!(null)] {
            assert_eq!(Policy::from_value(&bad), None, "{bad}");
        }
    }
}

#[test]
fn remote_compaction_v2_items_are_opaque_and_need_their_ciphertext() {
    use cc_shape::responses::{is_compaction_item, unknown_output_items};
    for kind in ["compaction", "compaction_summary", "context_compaction"] {
        let ok = serde_json::json!({"type": kind, "id": "cmp", "encrypted_content": "gAAAA+/=="});
        assert!(is_compaction_item(&ok));
        let reply = serde_json::json!({"object": "response", "output": [ok]});
        assert!(unknown_output_items(&reply).is_empty(), "{kind} is known");
        assert!(cc_shape::reply_slots(cc_shape::Family::OpenaiResponses, &reply).is_empty(), "{kind} has no slot");
        let bare = serde_json::json!({"object": "response", "output": [{"type": kind, "summary": "text"}]});
        assert_eq!(unknown_output_items(&bare), vec![(0, kind.to_string())], "{kind} without ciphertext is withheld");
    }
    let unknown = serde_json::json!({"object": "response", "output": [{"type": "hologram", "encrypted_content": "x"}]});
    assert_eq!(unknown_output_items(&unknown).len(), 1);
}

#[test]
fn a_compaction_opening_copy_may_lack_its_ciphertext() {
    use cc_shape::responses::{is_compaction_item, is_compaction_skeleton};
    let open = serde_json::json!({"type": "compaction", "id": "c"});
    assert!(is_compaction_skeleton(&open) && !is_compaction_item(&open));
    assert!(is_compaction_skeleton(&serde_json::json!({"type": "context_compaction", "encrypted_content": null})));
    assert!(!is_compaction_skeleton(&serde_json::json!({"type": "compaction", "encrypted_content": ["x"]})));
    assert!(!is_compaction_skeleton(&serde_json::json!({"type": "message", "id": "c"})));
}
