//! Whole-reply scanning (C3 R3 Task 3, CT9 / CT14): every text a non-streamed reply carries back is scanned, both
//! families. A secret in a text slot (Anthropic text block; OpenAI content string or text part, refusal) becomes the
//! guard's marker; a secret in a tool call's input replaces the whole input with moderation's withheld-input object
//! (reason `secret`), so the call stays well formed. Warn mode forwards and records; a clean reply keeps its bytes.
//! The `response_scan` step reads `blocked` only when bytes were withheld, and its detail counts the slots scanned.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;
const MARKER: &str = "[BLOCKED by guardrail 'secrets/detected']";

fn key() -> String {
    ["AKIA", "IOSFODNN7", "EXAMPLE"].concat()
}

fn rt_with(secrets: &str) -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["provider"]["on_secrets"] = json!(secrets);
    let facts = parse(&b.to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

fn call(rt: &Runtime) -> Call {
    rt.call(CallOptions { request_id: "req-1".into(), now: NOW, run_id: None }).unwrap()
}

/// (client bytes, unchanged?, response_scan action); the step's detail is checked in the runtime's unit tests
fn reply(rt: &Runtime, openai: bool, raw: &Value) -> (Value, bool, String) {
    let mut c = call(rt);
    let (path, body) = if openai {
        ("/v1/chat/completions", json!({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    } else {
        ("/v1/messages", json!({"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}))
    };
    let body = serde_json::to_vec(&body).unwrap();
    let a = c.pre(path, &[], &body).unwrap();
    assert_eq!(a.action, Action::Forward);
    let sent = a.body.unwrap_or_else(|| body.clone());
    c.admit(&sent).unwrap();
    let raw = serde_json::to_vec(raw).unwrap();
    let r = c.reply(200, &raw).unwrap();
    let unchanged = r.body.is_none();
    let out = r.body.unwrap_or(raw);
    let steps = c.close().unwrap().steps;
    let s = steps.iter().find(|s| s.component == "response_scan").expect("response_scan step");
    (serde_json::from_slice(&out).unwrap(), unchanged, s.action.clone())
}

fn anth(content: Value) -> Value {
    json!({"type": "message", "role": "assistant", "content": content, "usage": {"input_tokens": 3, "output_tokens": 4}})
}

fn oai(message: Value) -> Value {
    json!({"id": "c1", "object": "chat.completion", "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
           "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}})
}

fn withheld() -> Value {
    json!({"withheld_by_content_moderation": "secret"})
}

const WITHHELD_ARGS: &str = r#"{"withheld_by_content_moderation":"secret"}"#;

#[test]
fn anthropic_text_and_tool_input() {
    let rt = rt_with("block");
    let k = key();
    let raw = anth(json!([
        {"type": "text", "text": format!("key {k}")},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": format!("export K={k}"), "n": 3}},
        {"type": "tool_use", "id": "t2", "name": "Read", "input": {"path": "/tmp/a"}},
    ]));
    let (out, unchanged, action) = reply(&rt, false, &raw);
    assert!(!unchanged);
    assert!(!out.to_string().contains(&k), "no secret byte reaches the client");
    assert_eq!(out["content"][0]["text"], MARKER);
    assert_eq!(out["content"][1]["input"], withheld());
    assert_eq!(out["content"][1]["id"], "t1", "the call stays well formed");
    assert_eq!(out["content"][2]["input"], json!({"path": "/tmp/a"}));
    assert_eq!(action, "blocked");
}

#[test]
fn openai_content_refusal_parts_and_arguments_each_choice() {
    let rt = rt_with("block");
    let k = key();
    let mut raw = oai(json!({"role": "assistant", "content": format!("key {k}"), "refusal": format!("no {k}"),
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "sh", "arguments": format!(r#"{{"cmd":"echo {k}","n":1}}"#)}},
            {"id": "c2", "type": "function", "function": {"name": "ls", "arguments": r#"{"dir": "/tmp"}"#}},
            {"id": "c3", "type": "function", "function": {"name": "raw", "arguments": format!("not json {k}")}},
        ]}));
    raw["choices"].as_array_mut().unwrap().push(json!({"index": 1, "finish_reason": "stop",
        "message": {"role": "assistant", "content": [{"type": "text", "text": format!("part {k}")}, {"type": "text", "text": "fine"}]}}));
    let (out, unchanged, action) = reply(&rt, true, &raw);
    assert!(!unchanged);
    assert!(!out.to_string().contains(&k), "no secret byte reaches the client");
    let m = &out["choices"][0]["message"];
    assert_eq!(m["content"], MARKER);
    assert_eq!(m["refusal"], MARKER);
    assert_eq!(m["tool_calls"][0]["function"]["arguments"], WITHHELD_ARGS);
    assert_eq!(m["tool_calls"][0]["function"]["name"], "sh");
    assert_eq!(m["tool_calls"][1]["function"]["arguments"], r#"{"dir": "/tmp"}"#, "an untouched call keeps its bytes");
    assert_eq!(m["tool_calls"][2]["function"]["arguments"], WITHHELD_ARGS);
    let parts = &out["choices"][1]["message"]["content"];
    assert_eq!(parts[0]["text"], MARKER);
    assert_eq!(parts[1]["text"], "fine");
    assert_eq!(action, "blocked");
}

#[test]
fn openai_custom_and_legacy_function_call_inputs_are_withheld() {
    let rt = rt_with("block");
    let k = key();
    let raw = oai(json!({"role": "assistant", "content": null,
        "tool_calls": [{"id": "c1", "type": "custom", "custom": {"name": "x", "input": format!("run {k}")}}],
        "function_call": {"name": "f", "arguments": format!(r#"{{"a":"{k}"}}"#)}}));
    let (out, _, action) = reply(&rt, true, &raw);
    assert!(!out.to_string().contains(&k));
    let m = &out["choices"][0]["message"];
    assert_eq!(m["tool_calls"][0]["custom"]["input"], WITHHELD_ARGS);
    assert_eq!(m["function_call"]["arguments"], WITHHELD_ARGS);
    assert_eq!(action, "blocked");
}

#[test]
fn warn_mode_forwards_and_records() {
    let rt = rt_with("warn");
    let k = key();
    for (openai, raw) in [
        (false, anth(json!([{"type": "text", "text": format!("key {k}")},
                             {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"c": k.clone()}}]))),
        (true, oai(json!({"role": "assistant", "content": format!("key {k}"), "refusal": k.clone(),
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "sh", "arguments": format!(r#"{{"c":"{k}"}}"#)}}]}))),
    ] {
        let (out, unchanged, action) = reply(&rt, openai, &raw);
        assert!(unchanged, "warn mode forwards the reply bytes");
        assert_eq!(out, raw);
        assert_eq!(action, "warned");
    }
}

#[test]
fn a_clean_reply_keeps_its_bytes() {
    let rt = rt_with("block");
    for (openai, raw) in [
        (false, anth(json!([{"type": "text", "text": "all clear"},
                             {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"c": "ls"}}]))),
        (true, oai(json!({"role": "assistant", "content": "all clear",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "sh", "arguments": r#"{"c": "ls"}"#}}]}))),
    ] {
        let (out, unchanged, action) = reply(&rt, openai, &raw);
        assert!(unchanged);
        assert_eq!(out, raw);
        assert_eq!(action, "passed");
    }
}

// ── OpenAI Responses (C3 R4 Task 5: RA18 - RA21) ────────────────────────────────────────────────────────────────

const EMAIL: &str = "alice@example.com";

struct Out {
    body: Value,
    unchanged: bool,
    scan: String,
    steps: Vec<(String, String)>,
}

fn responses(rt: &Runtime, request: &Value, reply_for: impl Fn(&Value) -> Value) -> Out {
    let mut c = call(rt);
    let body = serde_json::to_vec(request).unwrap();
    let a = c.pre("/v1/responses", &[], &body).unwrap();
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    let sent = a.body.unwrap_or_else(|| body.clone());
    c.admit(&sent).unwrap();
    let raw = serde_json::to_vec(&reply_for(&serde_json::from_slice(&sent).unwrap())).unwrap();
    let r = c.reply(200, &raw).unwrap();
    let unchanged = r.body.is_none();
    let out = r.body.unwrap_or(raw);
    let steps = c.close().unwrap().steps;
    let s = steps.iter().find(|s| s.component == "response_scan").expect("response_scan step");
    let scan = s.action.clone();
    let steps = steps.iter().map(|s| (s.component.to_string(), s.action.clone())).collect();
    Out { body: serde_json::from_slice(&out).unwrap(), unchanged, scan, steps }
}

fn resp(output: Value) -> Value {
    json!({"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o", "output": output,
           "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}})
}

fn plain_request() -> Value {
    json!({"model": "gpt-4o", "input": "hi"})
}

fn msg(text: &str) -> Value {
    json!({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]})
}

#[test]
fn responses_a_secret_in_every_placement_is_marked_or_withheld() {
    let rt = rt_with("block");
    let k = key();
    let raw = resp(json!([
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": format!("key {k}"), "annotations": []},
            {"type": "refusal", "refusal": format!("no {k}")}]},
        {"type": "function_call", "call_id": "c1", "name": "sh", "arguments": format!(r#"{{"cmd":"echo {k}","n":1}}"#)},
        {"type": "function_call", "call_id": "c2", "name": "ls", "arguments": r#"{"dir": "/tmp"}"#},
        {"type": "reasoning", "id": "rs1", "summary": [{"type": "summary_text", "text": format!("think {k}")}]},
        {"type": "local_shell_call", "call_id": "c3", "action": {"type": "exec", "command": ["echo", k.clone()]}},
        {"type": "hologram", "payload": k.clone()},
    ]));
    let o = responses(&rt, &plain_request(), |_| raw.clone());
    assert!(!o.body.to_string().contains(&k), "no secret byte reaches the client: {}", o.body);
    let out = &o.body["output"];
    assert_eq!(out[0]["content"][0]["text"], MARKER);
    assert_eq!(out[0]["content"][1]["refusal"], MARKER);
    assert_eq!(out[1]["arguments"], WITHHELD_ARGS);
    assert_eq!(out[1]["name"], "sh", "the call stays well formed");
    assert_eq!(out[2]["arguments"], r#"{"dir": "/tmp"}"#, "an untouched call keeps its bytes");
    assert_eq!(out[3]["summary"][0]["text"], MARKER);
    assert_eq!(out[4]["action"]["command"][0], "echo");
    assert_eq!(out[4]["action"]["command"][1], WITHHELD_ARGS);
    assert_eq!(out[5], cc_shape::reply_ops::notice_item("hologram"));
    assert_eq!(o.scan, "blocked");
}

#[test]
fn responses_provider_executed_places_are_scanned_and_marked() {
    let rt = rt_with("block");
    let k = key();
    let raw = resp(json!([
        {"type": "file_search_call", "id": "f1", "queries": ["a"], "results": [{"text": format!("doc {k}")}]},
        {"type": "code_interpreter_call", "id": "ci", "code": "print(1)", "outputs": [{"type": "logs", "logs": format!("log {k}")}]},
        {"type": "apply_patch_call", "call_id": "p1", "operation": {"type": "update_file", "path": "a", "diff": format!("+{k}")}},
    ]));
    let o = responses(&rt, &plain_request(), |_| raw.clone());
    assert!(!o.body.to_string().contains(&k), "{}", o.body);
    assert_eq!(o.body["output"][0]["results"][0]["text"], MARKER);
    assert_eq!(o.body["output"][1]["outputs"][0]["logs"], MARKER);
    assert_eq!(o.body["output"][2]["operation"]["diff"], WITHHELD_ARGS);
    assert_eq!(o.scan, "blocked");
}

#[test]
fn responses_warn_forwards_and_records() {
    let rt = rt_with("warn");
    let k = key();
    let raw = resp(json!([msg(&format!("key {k}")),
        {"type": "function_call", "call_id": "c1", "name": "sh", "arguments": format!(r#"{{"c":"{k}"}}"#)}]));
    let o = responses(&rt, &plain_request(), |_| raw.clone());
    assert!(o.unchanged, "warn mode forwards the reply bytes");
    assert_eq!(o.body, raw);
    assert_eq!(o.scan, "warned");
}

#[test]
fn responses_a_clean_reply_keeps_its_bytes() {
    let rt = rt_with("block");
    let raw = resp(json!([msg("all clear"),
        {"type": "function_call", "call_id": "c1", "name": "sh", "arguments": r#"{"c": "ls"}"#},
        {"type": "web_search_call", "id": "w", "status": "completed", "action": {"type": "search", "query": "rust"}}]));
    let o = responses(&rt, &plain_request(), |_| raw.clone());
    assert!(o.unchanged);
    assert_eq!(o.body, raw);
    assert_eq!(o.scan, "passed");
}

#[test]
fn responses_an_echoed_instructions_text_is_restored() {
    let rt = rt_with("block");
    let request = json!({"model": "gpt-4o", "instructions": format!("write to {EMAIL}"), "input": [
        {"role": "user", "content": [{"type": "input_text", "text": format!("mail {EMAIL}")}]}]});
    let o = responses(&rt, &request, |sent| {
        let mut r = resp(json!([msg("ok")]));
        r["instructions"] = sent["instructions"].clone();
        assert!(!sent["instructions"].as_str().unwrap().contains(EMAIL));
        r
    });
    assert_eq!(o.body["instructions"], format!("write to {EMAIL}"));
    assert_eq!(o.scan, "passed");
}

#[test]
fn responses_vault_tokens_are_restored_everywhere_and_annotations_follow_their_text() {
    let rt = rt_with("block");
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/responses_annotations.json");
    let fixture: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    let recorded = fixture["reply"]["output"][1]["content"][0].clone();
    let request = json!({"model": "gpt-4o", "instructions": format!("write to {EMAIL}"), "input": [
        {"role": "user", "content": [{"type": "input_text", "text": format!("mail {EMAIL}")}]}]});
    let o = responses(&rt, &request, |sent| {
        let token = sent["input"][0]["content"][0]["text"].as_str().unwrap().trim_start_matches("mail ").to_string();
        assert_ne!(token, EMAIL);
        let lead = format!("Mail {token} first. ");
        let shift = lead.chars().count() as u64;
        let anns: Vec<Value> = recorded["annotations"]
            .as_array()
            .unwrap()
            .iter()
            .map(|a| {
                let mut a = a.clone();
                a["start_index"] = json!(a["start_index"].as_u64().unwrap() + shift);
                a["end_index"] = json!(a["end_index"].as_u64().unwrap() + shift);
                a
            })
            .collect();
        let text = format!("{lead}{}", recorded["text"].as_str().unwrap());
        let mut r = resp(json!([
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": anns},
                                                                  {"type": "refusal", "refusal": format!("no {token}")}]},
            {"type": "function_call", "call_id": "c1", "name": "send", "arguments": format!(r#"{{"to":"{token}","n":2}}"#)},
            {"type": "reasoning", "id": "r", "summary": [{"type": "summary_text", "text": format!("tell {token}")}]},
            {"type": "local_shell_call", "call_id": "c3", "action": {"type": "exec", "command": ["mail", token.clone()]}},
        ]));
        r["instructions"] = sent["instructions"].clone();
        r
    });
    let out = &o.body;
    assert!(!out.to_string().contains("[EMAIL"), "{out}");
    assert_eq!(out["instructions"], format!("write to {EMAIL}"));
    let part = &out["output"][0]["content"][0];
    assert!(part["text"].as_str().unwrap().starts_with(&format!("Mail {EMAIL} first. ")));
    assert_eq!(out["output"][0]["content"][1]["refusal"], format!("no {EMAIL}"));
    assert_eq!(out["output"][1]["arguments"], format!(r#"{{"to":"{EMAIL}","n":2}}"#));
    assert_eq!(out["output"][2]["summary"][0]["text"], format!("tell {EMAIL}"));
    assert_eq!(out["output"][3]["action"]["command"][1], EMAIL);
    // each citation still points at the words it cited (Unicode code points, end exclusive)
    let chars: Vec<char> = part["text"].as_str().unwrap().chars().collect();
    let cited: Vec<String> = fixture["cited"].as_array().unwrap().iter().map(|c| c.as_str().unwrap().to_string()).collect();
    let anns = part["annotations"].as_array().unwrap();
    assert_eq!(anns.len(), cited.len());
    for (a, want) in anns.iter().zip(&cited) {
        let (s, e) = (a["start_index"].as_u64().unwrap() as usize, a["end_index"].as_u64().unwrap() as usize);
        assert_eq!(&chars[s..e].iter().collect::<String>(), want);
        assert!(a["url"].as_str().unwrap().starts_with("https://"));
    }
    assert!(o.steps.iter().any(|(c, a)| c == "vault_restore" && a == "applied"));
}

#[test]
fn responses_a_citation_over_withheld_text_is_dropped() {
    let rt = rt_with("block");
    let k = key();
    let text = format!("before {k} after");
    let n = text.chars().count();
    let raw = resp(json!([{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text,
        "annotations": [{"type": "url_citation", "start_index": 7, "end_index": 7 + k.chars().count(), "url": "https://e.example", "title": "t"},
                        {"type": "url_citation", "start_index": 0, "end_index": n, "url": "https://e.example", "title": "t"}]}]}]));
    let o = responses(&rt, &plain_request(), |_| raw.clone());
    assert_eq!(o.body["output"][0]["content"][0]["text"], MARKER);
    assert_eq!(o.body["output"][0]["content"][0]["annotations"], json!([]));
}

// ── stored responses (C3 R4 Task 6: RA16 / RA17) ────────────────────────────────────────────────────────────────

fn stored(rt: &Runtime, path: &str, reply: &Value) -> (Value, Vec<(String, String)>) {
    let mut c = call(rt);
    let a = c.pre(path, &[], b"").unwrap();
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    c.admit(b"").unwrap();
    let raw = serde_json::to_vec(reply).unwrap();
    let r = c.reply(200, &raw).unwrap();
    let out = r.body.unwrap_or(raw);
    let steps = c.close().unwrap().steps.iter().map(|s| (s.component.to_string(), s.action.clone())).collect();
    (serde_json::from_slice(&out).unwrap(), steps)
}

#[test]
fn a_retrieve_and_its_input_items_are_scanned_and_never_recorded() {
    let rt = rt_with("block");
    let k = key();
    let reply = resp(json!([{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": format!("key {k}"), "annotations": []}]}]));
    let (out, steps) = stored(&rt, "/v1/responses/resp_1", &reply);
    assert!(!out.to_string().contains(&k));
    // never charged: as the proxy, a stored-response call records no usage step at all (Task 13 golden r21)
    assert!(!steps.iter().any(|(c, _)| c == "usage_record" || c == "decision_summary"), "{steps:?}");
    let items = json!({"object": "list", "data": [{"type": "function_call_output", "call_id": "c", "output": format!("out {k}")}]});
    let (out, _) = stored(&rt, "/v1/responses/resp_1/input_items", &items);
    assert!(!out.to_string().contains(&k) && out["data"][0]["output"] == MARKER);
}

#[test]
fn stored_calls_refuse_a_resume_a_stream_a_body_and_conversations() {
    let rt = rt_with("block");
    for (path, body, status, code) in [
        ("/v1/responses/r?starting_after=1", &b""[..], 400, "responses_resume_unsupported"),
        ("/v1/responses/r?stream=true&starting_after=1", &b""[..], 400, "responses_resume_unsupported"),
        ("/v1/responses/r", &br#"{"input":"x"}"#[..], 400, "invalid_body"),
        ("/v1/conversations/x/items/y/z", &b"{}"[..], 400, "responses_path_unsupported"),
        ("/v1/conversations/c/foo", &b""[..], 400, "responses_path_unsupported"),
        ("/v1/conversations/c/items/i", &br#"{"items":[]}"#[..], 400, "invalid_body"),
    ] {
        let a = call(&rt).pre(path, &[], body).unwrap();
        assert_eq!(a.action, Action::Refuse, "{path}");
        let r = a.refuse.unwrap();
        assert_eq!((r.status, r.code), (status, Some(code)), "{path}");
    }
    // Task 7: a streamed retrieve is no longer refused; the Responses observer holds it (RA22-RA27)
    assert_eq!(call(&rt).pre("/v1/responses/r?stream=true", &[], b"").unwrap().action, Action::Forward);
}

// ── the Conversations API (C3 R4 Task 12) ────────────────────────────────────────────────────────────────────────

fn conv_write(rt: &Runtime, path: &str, body: &Value) -> (Action, Value, Vec<(String, String)>) {
    let mut c = call(rt);
    let bytes = serde_json::to_vec(body).unwrap();
    let a = c.pre(path, &[], &bytes).unwrap();
    let sent = a.body.clone().map(|b| serde_json::from_slice(&b).unwrap()).unwrap_or_else(|| body.clone());
    let steps = a.steps.iter().map(|s| (s.component.to_string(), s.action.clone())).collect();
    (a.action, sent, steps)
}

#[test]
fn a_secret_in_a_conversation_item_is_blocked_before_forwarding_and_unknown_types_are_refused() {
    let rt = rt_with("block");
    let k = key();
    for path in ["/v1/conversations", "/v1/conversations/c/items"] {
        let body = json!({"items": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": format!("key {k}")}]}]});
        let (action, sent, _) = conv_write(&rt, path, &body);
        assert_eq!(action, Action::Forward);
        assert!(!sent.to_string().contains(&k), "{path}");
        assert!(sent.to_string().contains("BLOCKED by guardrail"), "{path}");
        let body = json!({"items": [{"type": "message", "role": "user", "content": "x"}, {"type": "mystery_call"}]});
        let a = call(&rt).pre(path, &[], &serde_json::to_vec(&body).unwrap()).unwrap();
        assert_eq!(a.action, Action::Refuse);
        let r = a.refuse.unwrap();
        assert_eq!((r.status, r.code), (400, Some("responses_item_unsupported")), "{path}");
    }
    // a PII item is tokenized by the vault and restored in the reply the add returns
    let mut c = call(&rt);
    let body = serde_json::to_vec(&json!({"items": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": format!("mail {EMAIL}")}]}]})).unwrap();
    let a = c.pre("/v1/conversations/c/items", &[], &body).unwrap();
    let sent: Value = serde_json::from_slice(&a.body.expect("tokenized")).unwrap();
    let tokenized = sent["items"][0]["content"][0]["text"].as_str().unwrap().to_string();
    assert!(!tokenized.contains(EMAIL));
    c.admit(&body).unwrap();
    let echo = json!({"object": "list", "data": [{"type": "message", "role": "user", "id": "msg_1", "content": [{"type": "input_text", "text": tokenized}]}]});
    let raw = serde_json::to_vec(&echo).unwrap();
    let out: Value = serde_json::from_slice(&c.reply(200, &raw).unwrap().body.expect("restored")).unwrap();
    assert_eq!(out["data"][0]["content"][0]["text"], format!("mail {EMAIL}"));
}

#[test]
fn conversation_items_read_back_are_scanned_one_item_or_a_list_and_nothing_is_recorded() {
    let rt = rt_with("block");
    let k = key();
    let item = json!({"type": "message", "role": "assistant", "id": "msg_1", "content": [{"type": "output_text", "text": format!("key {k}"), "annotations": []}]});
    let (out, steps) = stored(&rt, "/v1/conversations/c/items/msg_1", &item);
    assert!(!out.to_string().contains(&k) && out["id"] == "msg_1" && out.get("data").is_none(), "{out}");
    assert!(steps.contains(&("usage_record".into(), "skipped".into())));
    let list = json!({"object": "list", "data": [item.clone(), {"type": "mystery_call", "id": "x"}], "has_more": false});
    let (out, _) = stored(&rt, "/v1/conversations/c/items", &list);
    assert!(!out.to_string().contains(&k) && out["data"].as_array().unwrap().len() == 2 && out["has_more"] == false);
    assert!(!out["data"][1].to_string().contains("mystery_call") || out["data"][1]["type"] != "mystery_call");
    // the conversation object and its delete are forwarded (nothing to scan)
    let (out, _) = stored(&rt, "/v1/conversations/c", &json!({"id": "c", "object": "conversation", "metadata": {}}));
    assert_eq!(out["id"], "c");
}

// ── remote compaction v2 (Codex 0.167): one opaque compaction item passes through unchanged ─────────────────────

const COMPACTION_TYPES: [&str; 3] = ["compaction", "compaction_summary", "context_compaction"];

fn compaction_item(kind: &str) -> Value {
    json!({"type": kind, "id": "cmp_stub", "encrypted_content": "gAAAAABpZ2xvYmFsX3N0dWJfb3BhcXVl+/=="})
}

fn compaction_request() -> Value {
    json!({"model": "gpt-4o", "input": [{"role": "user", "content": "history"}, {"type": "compaction_trigger"}]})
}

#[test]
fn responses_a_compaction_reply_keeps_its_one_item_unchanged() {
    let rt = rt_with("block");
    for kind in COMPACTION_TYPES {
        let raw = resp(json!([compaction_item(kind)]));
        let o = responses(&rt, &compaction_request(), |_| raw.clone());
        assert_eq!(o.body["output"], json!([compaction_item(kind)]), "{kind}");
        assert!(o.unchanged, "{kind}: byte-identical");
    }
}

#[test]
fn responses_a_compaction_item_without_ciphertext_or_an_unknown_item_is_withheld() {
    let rt = rt_with("block");
    for (bad, kind) in [(json!({"type": "compaction", "id": "c", "summary": "plain"}), "compaction"),
                        (json!({"type": "context_compaction"}), "context_compaction"),
                        (json!({"type": "hologram", "encrypted_content": "x"}), "hologram")] {
        let o = responses(&rt, &compaction_request(), |_| resp(json!([bad.clone()])));
        assert_eq!(o.body["output"], json!([cc_shape::reply_ops::notice_item(kind)]), "{bad}");
    }
}

#[test]
fn responses_a_streamed_compaction_reply_keeps_its_one_item_unchanged() {
    use cc_embed::stream_guard::StreamGuard;
    use cc_safety::moderation::Moderator;
    for kind in COMPACTION_TYPES {
        let item = compaction_item(kind);
        let base = json!({"id": "resp_1", "object": "response", "model": "gpt-4o"});
        let mut done = base.clone();
        done["status"] = json!("completed");
        done["output"] = json!([item]);
        let mut created = base.clone();
        created["status"] = json!("in_progress");
        created["output"] = json!([]);
        let events = [json!({"type": "response.created", "sequence_number": 0, "response": created}),
                      json!({"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": item}),
                      json!({"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": item}),
                      json!({"type": "response.completed", "sequence_number": 3, "response": done})];
        let mut g = StreamGuard::new("openai_responses", None, false, Moderator::builtin(), None).unwrap();
        let mut out = Vec::new();
        for e in &events {
            out.extend(g.feed(&e.to_string(), None));
        }
        let out: Vec<Value> = out.iter().filter_map(|s| serde_json::from_str(s).ok()).collect();
        let items: Vec<&Value> = out.iter().filter(|e| e["type"].as_str().is_some_and(|t| t.starts_with("response.output_item."))).map(|e| &e["item"]).collect();
        assert_eq!(items, vec![&item, &item], "{kind}");
        let fin: Vec<&Value> = out.iter().filter(|e| e["type"] == "response.completed").collect();
        assert_eq!(fin.len(), 1);
        assert_eq!(fin[0]["response"]["output"], json!([item]), "{kind}");
    }
}

/// The streamed compaction events with `added` as the opening copy (and `in_progress` carrying it too).
fn compaction_stream(added: &Value, done: &Value) -> Vec<Value> {
    use cc_embed::stream_guard::StreamGuard;
    use cc_safety::moderation::Moderator;
    let events = [
        json!({"type": "response.created", "sequence_number": 0, "response": {"id": "r", "status": "in_progress", "output": []}}),
        json!({"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": added}),
        json!({"type": "response.in_progress", "sequence_number": 2, "response": {"id": "r", "status": "in_progress", "output": [added]}}),
        json!({"type": "response.output_item.done", "sequence_number": 3, "output_index": 0, "item": done}),
        json!({"type": "response.completed", "sequence_number": 4, "response": {"id": "r", "status": "completed", "output": [done]}}),
    ];
    let mut g = StreamGuard::new("openai_responses", None, false, Moderator::builtin(), None).unwrap();
    let mut out = Vec::new();
    for e in &events {
        out.extend(g.feed(&e.to_string(), None));
    }
    out.iter().filter_map(|s| serde_json::from_str(s).ok()).collect()
}

#[test]
fn responses_a_streamed_compaction_opening_without_ciphertext_still_delivers_the_item() {
    // the provider's `output_item.added` carries the item before its ciphertext: before this fix the opening copy
    // marked the output index unknown and every later copy became a notice message (Codex: "got 0 from 1")
    for kind in COMPACTION_TYPES {
        let done = compaction_item(kind);
        for added in [json!({"type": kind, "id": "cmp_stub"}), json!({"type": kind, "id": "cmp_stub", "encrypted_content": null})] {
            let out = compaction_stream(&added, &done);
            let by = |t: &str| out.iter().find(|e| e["type"] == t).cloned().unwrap();
            assert_eq!(by("response.output_item.added")["item"], added, "{kind}");
            assert_eq!(by("response.in_progress")["response"]["output"], json!([added]), "{kind}");
            assert_eq!(by("response.output_item.done")["item"], done, "{kind}");
            assert_eq!(by("response.completed")["response"]["output"], json!([done]), "{kind}");
        }
    }
}

#[test]
fn responses_a_streamed_compaction_that_never_gets_its_ciphertext_is_withheld() {
    let bare = json!({"type": "compaction", "id": "cmp_stub"});
    let out = compaction_stream(&bare, &bare);
    let done = out.iter().find(|e| e["type"] == "response.output_item.done").unwrap();
    assert_eq!(done["item"], cc_shape::reply_ops::notice_item("compaction"));
    let fin = out.iter().find(|e| e["type"] == "response.completed").unwrap();
    assert_eq!(fin["response"]["output"], json!([cc_shape::reply_ops::notice_item("compaction")]));
    // an unknown type is withheld from its opening copy on
    let odd = json!({"type": "hologram", "text": "t"});
    let out = compaction_stream(&odd, &odd);
    assert!(out.iter().filter(|e| e.get("item").is_some()).all(|e| e["item"] == cc_shape::reply_ops::notice_item("hologram")));
}

// ── the real Codex 0.167 compaction stream (captured 2026-11-12 by the proxy's responses_item_diag) ─────────────

fn real_compaction_item() -> Value {
    json!({"type": "compaction", "id": "cmp_0a1b2c", "encrypted_content": format!("gAAAAABp{}==", "Q2xvc2VkU3RhdGU".repeat(60)),
           "metadata": {"source": "remote_compaction", "version": 2},
           "internal_chat_message_metadata_passthrough": {"turn": 3, "kind": "summary"}})
}

fn feed_all(events: &[Value]) -> Vec<Value> {
    use cc_embed::stream_guard::StreamGuard;
    use cc_safety::moderation::Moderator;
    let mut g = StreamGuard::new("openai_responses", None, false, Moderator::builtin(), None).unwrap();
    let mut out = Vec::new();
    for e in events {
        out.extend(g.feed(&e.to_string(), None));
    }
    out.extend(g.finish(None));
    out.iter().filter_map(|s| serde_json::from_str(s).ok()).collect()
}

fn real_events(added: &Value, item: &Value) -> Vec<Value> {
    let base = json!({"id": "r", "object": "response", "status": "in_progress", "output": []});
    let mut done = base.clone();
    done["status"] = json!("completed");
    done["output"] = json!([item]);
    let mut v = vec![
        json!({"type": "response.created", "response": base}),
        json!({"type": "response.in_progress", "response": base}),
        json!({"type": "response.output_item.added", "output_index": 0, "item": added}),
        json!({"type": "response.compaction.compacting", "output_index": 0, "item_id": "cmp_0a1b2c"}),
        json!({"type": "keepalive"}),
        json!({"type": "response.compaction.compacting", "output_index": 0, "item_id": "cmp_0a1b2c"}),
        json!({"type": "response.metadata", "metadata": {"model_slug": "x"}}),
        json!({"type": "response.output_item.done", "output_index": 0, "item": item}),
        json!({"type": "response.completed", "response": done}),
    ];
    for (i, e) in v.iter_mut().enumerate() {
        e["sequence_number"] = json!(i);
    }
    v
}

#[test]
fn responses_the_real_codex_compaction_stream_delivers_its_item_byte_identical() {
    // before: `response.compaction.compacting` (an event type the guard did not know, naming output 0) marked the
    // item unknown, so `.done` and `response.completed` carried the notice message (Codex: "got 0 from 1")
    let item = real_compaction_item();
    let mut bare = item.clone();
    bare.as_object_mut().unwrap().remove("encrypted_content");
    for added in [item.clone(), bare] {
        let out = feed_all(&real_events(&added, &item));
        let of = |t: &str| out.iter().filter(|e| e["type"] == t).cloned().collect::<Vec<_>>();
        assert_eq!(of("response.output_item.added")[0]["item"], added);
        assert_eq!(of("response.output_item.done")[0]["item"], item);
        assert_eq!(of("response.completed")[0]["response"]["output"], json!([item]));
        assert_eq!(of("response.compaction.compacting").len(), 2, "content-free progress events are forwarded");
        assert_eq!(of("response.compaction.compacting")[0]["item_id"], "cmp_0a1b2c");
        assert_eq!(of("keepalive").len(), 1);
        assert!(of("response.metadata").is_empty(), "an unknown event with a payload field is not forwarded");
        for (i, e) in out.iter().enumerate() {
            assert_eq!(e["sequence_number"], json!(i), "renumbered without a gap");
        }
    }
}

#[test]
fn responses_the_real_compaction_whole_reply_is_byte_identical() {
    let rt = rt_with("block");
    let raw = resp(json!([real_compaction_item()]));
    let o = responses(&rt, &compaction_request(), |_| raw.clone());
    assert!(o.unchanged, "byte-identical");
    assert_eq!(o.body["output"], json!([real_compaction_item()]));
}

#[test]
fn responses_an_unknown_event_with_text_is_dropped_and_still_withholds_a_message_item() {
    let msg_item = json!({"type": "message", "id": "m", "role": "assistant", "content": []});
    let events = [
        json!({"type": "response.output_item.added", "output_index": 0, "item": msg_item}),
        json!({"type": "response.output_text.secret_side_channel", "output_index": 0, "text": "hidden words"}),
        json!({"type": "response.output_item.done", "output_index": 0, "item": msg_item}),
    ];
    let out = feed_all(&events);
    assert!(!out.iter().any(|e| e.to_string().contains("hidden words")));
    let done = out.iter().find(|e| e["type"] == "response.output_item.done").unwrap();
    assert_eq!(done["item"]["type"], "message");
    assert!(done["item"].to_string().contains("withheld"), "{done}");
    // a would-be content-free event with a free-text field is not forwarded either
    let out = feed_all(&[json!({"type": "keepalive", "note": "hidden words"})]);
    assert!(out.is_empty());
}
