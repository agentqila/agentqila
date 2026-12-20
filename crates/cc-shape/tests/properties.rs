//! RM3 (C3 R4 Task 3): a property test over Responses request bodies generated from a schema list of every input item
//! type and content part type of the OpenAI Responses API reference (kept here, written from the API reference and
//! not from `responses.rs`). A distinct marker goes into every string position of each generated body; every
//! position is a slot (the marker is in the slot's text) or on `NEVER_TEXT` / is a configuration field. Every item
//! or part type outside the list is refused (`responses_item_unsupported`), whatever the container.
#![recursion_limit = "1024"]
use cc_shape::responses::{is_configuration_field, try_slots, NEVER_TEXT};
use cc_shape::{slot_texts, slots, Family, PathPart, Refusal};
use serde_json::{json, Value};

/// Every input item type of the API reference, with one value in each of its string fields (the reference's examples,
/// not the walker's idea of them).
fn items() -> Vec<(&'static str, Value)> {
    vec![
        ("message", json!({"type": "message", "id": "msg_1", "status": "completed", "role": "user", "content": "plain"})),
        ("message", json!({"role": "developer", "content": [{"type": "input_text", "text": "dev"}]})),
        ("message", json!({"type": "message", "role": "assistant", "id": "msg_2", "status": "completed", "content": [
            {"type": "output_text", "text": "out", "annotations": [{"type": "url_citation", "url": "https://e.test", "title": "T", "start_index": 0, "end_index": 1},
                {"type": "file_citation", "file_id": "f", "filename": "n", "index": 0}], "logprobs": [{"token": "o", "logprob": -0.1, "bytes": [111], "top_logprobs": [{"token": "o", "logprob": -0.1, "bytes": [111]}]}]},
            {"type": "refusal", "refusal": "no"}]})),
        ("message", json!({"role": "user", "content": [
            {"type": "input_text", "text": "hello"},
            {"type": "input_image", "image_url": "https://e.test/a.png", "file_id": "file_1", "detail": "high"},
            {"type": "input_file", "file_id": "file_2", "file_url": "https://e.test/f.pdf", "file_data": "JVBERi0=", "filename": "f.pdf"},
            {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}]})),
        ("item_reference", json!({"type": "item_reference", "id": "msg_9"})),
        ("function_call", json!({"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "get", "arguments": "{\"city\":\"Paris\"}", "status": "completed"})),
        ("function_call_output", json!({"type": "function_call_output", "id": "fco_1", "call_id": "call_1", "status": "completed", "output": "sunny"})),
        ("function_call_output", json!({"type": "function_call_output", "call_id": "call_1", "output": [
            {"type": "input_text", "text": "sunny"}, {"type": "input_image", "image_url": "u", "detail": "low"},
            {"type": "input_file", "file_id": "f", "filename": "n", "file_url": "u", "file_data": "d"}]})),
        ("custom_tool_call", json!({"type": "custom_tool_call", "id": "ctc_1", "call_id": "call_2", "name": "patch", "input": "free text"})),
        ("custom_tool_call_output", json!({"type": "custom_tool_call_output", "id": "ctco_1", "call_id": "call_2", "output": "done"})),
        ("custom_tool_call_output", json!({"type": "custom_tool_call_output", "call_id": "call_2", "output": [{"type": "input_text", "text": "done"}]})),
        ("reasoning", json!({"type": "reasoning", "id": "rs_1", "status": "completed", "encrypted_content": "gAAAA",
            "summary": [{"type": "summary_text", "text": "thinking"}], "content": [{"type": "reasoning_text", "text": "raw"}]})),
        ("web_search_call", json!({"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "q", "queries": ["a", "b"],
            "sources": [{"type": "url", "url": "https://e.test"}]}})),
        ("web_search_call", json!({"type": "web_search_call", "id": "ws_2", "status": "completed", "action": {"type": "open_page", "url": "https://e.test"}})),
        ("web_search_call", json!({"type": "web_search_call", "id": "ws_3", "status": "completed", "action": {"type": "find_in_page", "url": "https://e.test", "pattern": "needle"}})),
        ("file_search_call", json!({"type": "file_search_call", "id": "fs_1", "status": "completed", "queries": ["alpha", "beta"],
            "results": [{"file_id": "f", "filename": "n.txt", "score": 0.9, "attributes": {"k": "v"}, "text": "chunk"}]})),
        ("code_interpreter_call", json!({"type": "code_interpreter_call", "id": "ci_1", "status": "completed", "container_id": "cntr_1", "code": "print(1)",
            "outputs": [{"type": "logs", "logs": "1"}, {"type": "image", "url": "https://e.test/o.png"}]})),
        ("computer_call", json!({"type": "computer_call", "id": "cu_1", "call_id": "call_3", "status": "completed",
            "action": {"type": "type", "text": "typed", "x": 1, "y": 2, "button": "left", "keys": ["CTRL"], "path": [{"x": 1, "y": 2}], "scroll_x": 0, "scroll_y": 1},
            "pending_safety_checks": [{"id": "sc_1", "code": "malicious", "message": "careful"}]})),
        ("computer_call_output", json!({"type": "computer_call_output", "id": "cuo_1", "call_id": "call_3", "status": "completed",
            "output": {"type": "computer_screenshot", "image_url": "https://e.test/s.png", "file_id": "file_3"},
            "acknowledged_safety_checks": [{"id": "sc_1", "code": "malicious", "message": "ok"}]})),
        ("local_shell_call", json!({"type": "local_shell_call", "id": "lsh_1", "call_id": "call_4", "status": "completed",
            "action": {"type": "exec", "command": ["ls", "-l"], "env": {"HOME": "/h"}, "timeout_ms": 10, "user": "root", "working_directory": "/tmp"}})),
        ("local_shell_call_output", json!({"type": "local_shell_call_output", "id": "lsho_1", "status": "completed", "output": "total 0"})),
        ("shell_call", json!({"type": "shell_call", "id": "sh_1", "call_id": "call_5", "status": "completed",
            "action": {"commands": ["ls"], "timeout_ms": 10, "max_output_length": 100}})),
        ("shell_call_output", json!({"type": "shell_call_output", "id": "sho_1", "call_id": "call_5", "status": "completed", "max_output_length": 100,
            "output": [{"stdout": "out", "stderr": "err", "outcome": {"type": "exit", "exit_code": 0}}]})),
        ("apply_patch_call", json!({"type": "apply_patch_call", "id": "ap_1", "call_id": "call_6", "status": "completed",
            "operation": {"type": "update_file", "path": "a.txt", "diff": "@@ -1 +1 @@"}})),
        ("apply_patch_call_output", json!({"type": "apply_patch_call_output", "id": "apo_1", "call_id": "call_6", "status": "completed", "output": "applied"})),
        ("mcp_list_tools", json!({"type": "mcp_list_tools", "id": "mcpl_1", "server_label": "srv", "error": "none",
            "tools": [{"name": "t", "description": "does t", "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}}, "annotations": {"read_only": true}}]})),
        ("mcp_call", json!({"type": "mcp_call", "id": "mcp_1", "server_label": "srv", "name": "t", "arguments": "{\"a\":\"b\"}", "output": "res", "error": "err",
            "status": "completed", "approval_request_id": "mcpr_1"})),
        ("mcp_approval_request", json!({"type": "mcp_approval_request", "id": "mcpr_1", "server_label": "srv", "name": "t", "arguments": "{\"a\":\"b\"}"})),
        ("mcp_approval_response", json!({"type": "mcp_approval_response", "id": "mcpar_1", "approval_request_id": "mcpr_1", "approve": true, "reason": "fine"})),
        ("image_generation_call", json!({"type": "image_generation_call", "id": "ig_1", "status": "completed", "result": "iVBORw0KGgo=", "revised_prompt": "a cat"})),
    ]
}

/// Every string position of `v`.
fn positions(v: &Value, path: &mut Vec<PathPart>, out: &mut Vec<Vec<PathPart>>) {
    match v {
        Value::String(_) => out.push(path.clone()),
        Value::Array(a) => {
            for (i, x) in a.iter().enumerate() {
                path.push(PathPart::Index(i));
                positions(x, path, out);
                path.pop();
            }
        }
        Value::Object(m) => {
            for (k, x) in m {
                path.push(PathPart::Owned(k.clone()));
                positions(x, path, out);
                path.pop();
            }
        }
        _ => {}
    }
}

fn set_at(v: &mut Value, path: &[PathPart], text: &str) {
    let mut cur = v;
    for p in path {
        cur = match p {
            PathPart::Index(i) => &mut cur[*i],
            other => &mut cur[other.key().unwrap_or("")],
        };
    }
    *cur = Value::String(text.to_string());
}

/// A listed place covers everything below it (`[]` any index, `*` any key).
fn covered_by(pattern: &str, path: &[PathPart]) -> bool {
    let shape: Vec<String> = path
        .iter()
        .map(|p| match p {
            PathPart::Index(_) => "[]".to_string(),
            other => other.key().unwrap_or("").to_string(),
        })
        .collect();
    let want: Vec<String> = pattern.replace("[]", ".[].").split('.').filter(|s| !s.is_empty()).map(str::to_string).collect();
    want.len() <= shape.len() && want.iter().zip(&shape).all(|(w, s)| w == "*" || w == s)
}

/// A small deterministic generator (xorshift): which items a body holds, in which order.
struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
}

/// A body of 1..=6 items drawn from the schema list, a user message last, with the other fields the reference lists.
fn generated(rng: &mut Rng, all: &[(&'static str, Value)]) -> Value {
    let n = 1 + rng.below(6);
    let mut input: Vec<Value> = (0..n).map(|_| all[rng.below(all.len())].1.clone()).collect();
    input.push(json!({"role": "user", "content": "next"}));
    let mut body = json!({"model": "gpt-5", "input": input, "store": false, "temperature": 0.2, "metadata": {"k": "v"},
        "tools": [{"type": "function", "name": "f", "description": "d", "parameters": {"type": "object"}}], "tool_choice": "auto"});
    if rng.below(2) == 0 {
        body["instructions"] = json!("be brief");
    }
    if rng.below(3) == 0 {
        body["prompt"] = json!({"id": "pmpt_1", "version": "2", "variables": {"a": "va", "b": {"type": "input_text", "text": "vb"}}});
    }
    body
}

fn check(body: &Value, what: &str) {
    let found = slots(Family::OpenaiResponses, body);
    let mut all = Vec::new();
    positions(body, &mut Vec::new(), &mut all);
    assert!(!all.is_empty());
    let mut bad = Vec::new();
    for (n, p) in all.iter().enumerate() {
        let marker = format!("MARK{n}MARK");
        let mut b = body.clone();
        set_at(&mut b, p, &marker);
        let slots_now = slots(Family::OpenaiResponses, &b);
        let texts = slot_texts(&b, &slots_now);
        let in_slot = slots_now.iter().zip(&texts).any(|(s, t)| s.path == *p && t.as_deref().is_some_and(|t| t.contains(&marker)));
        let top = p.first().and_then(PathPart::key).unwrap_or("");
        let never = NEVER_TEXT.iter().any(|pat| covered_by(pat, p))
            || is_configuration_field(top)
            || (top == "tools" || top == "text" || top == "reasoning");
        if !in_slot && !never {
            bad.push(cc_shape::path::path_to_json(p).to_string());
        }
    }
    assert!(bad.is_empty(), "{what}: string positions that are neither a slot nor never-text: {bad:?}");
    assert!(!found.is_empty(), "{what}: no slots at all");
}

#[test]
fn every_string_position_of_every_item_type_is_a_slot_or_never_text() {
    let all = items();
    // each item type alone, as a stateless history and as the last item before the user's turn
    for (name, item) in &all {
        let body = json!({"model": "gpt-5", "input": [item.clone(), {"role": "user", "content": "go"}]});
        assert!(try_slots(&body).is_ok(), "{name} must be accepted");
        check(&body, name);
    }
}

#[test]
fn generated_bodies_have_no_uncovered_position() {
    let all = items();
    let mut rng = Rng(0x9E37_79B9_7F4A_7C15);
    for case in 0..300 {
        let body = generated(&mut rng, &all);
        assert!(try_slots(&body).is_ok(), "case {case}");
        check(&body, &format!("case {case}"));
    }
}

#[test]
fn an_input_that_is_a_string_is_one_slot() {
    let body = json!({"model": "gpt-5", "input": "a question"});
    let s = slots(Family::OpenaiResponses, &body);
    assert_eq!(s.len(), 1);
    assert_eq!(s[0].path, vec![PathPart::Key("input")]);
}

#[test]
fn every_unknown_item_or_part_type_is_refused() {
    let known: Vec<&str> = items().iter().map(|(n, _)| *n).collect();
    assert!(known.len() >= 20);
    let unknown_types = ["quantum_call", "input_hologram", "x", "", "MESSAGE", "message ", "mcp_call2", "output_text_v2"];
    for ty in unknown_types {
        // as an item (a message item may omit its type, so an empty or absent one is a message and is not refused here)
        let item = json!({"type": ty, "text": "hidden"});
        let body = json!({"model": "gpt-5", "input": [{"role": "user", "content": "hi"}, item]});
        let r = try_slots(&body);
        if ty.is_empty() {
            continue;
        }
        assert!(matches!(r, Err(Refusal::UnknownItem { .. })), "item type {ty:?}: {r:?}");
        // as a content part of a user message, of an assistant message and of a tool output
        for container in [
            json!({"role": "user", "content": [{"type": ty, "text": "hidden"}]}),
            json!({"role": "assistant", "content": [{"type": ty, "text": "hidden"}]}),
            json!({"type": "function_call_output", "call_id": "c", "output": [{"type": ty, "text": "hidden"}]}),
            json!({"type": "custom_tool_call_output", "call_id": "c", "output": [{"type": ty, "text": "hidden"}]}),
        ] {
            let body = json!({"model": "gpt-5", "input": [container.clone()]});
            let r = try_slots(&body);
            assert!(matches!(r, Err(Refusal::UnknownItem { .. })), "part type {ty:?} in {container}: {r:?}");
        }
    }
    // a non-object item, and an input that is neither a string nor a list, are refused too
    assert!(try_slots(&json!({"input": ["bare string"]})).is_err());
    assert_eq!(try_slots(&json!({"input": 7})), Err(Refusal::InvalidBody));
    assert_eq!(try_slots(&json!({"input": {"type": "message"}})), Err(Refusal::InvalidBody));
}
