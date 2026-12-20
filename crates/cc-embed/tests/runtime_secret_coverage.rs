//! Request secret guard and PII coverage for every text (C3 R3 wider context types, Task 2, CT6-CT8): the embedded
//! runtime scans every `cc_shape` slot of both families, the compression loop's places and the scan-only places
//! (list `system`, list tool_result content, text documents, earlier tool_use inputs, OpenAI tool call arguments,
//! refusals), writes the guard's marker into the one slot that holds a secret, keeps every other byte, and reads each
//! slot before any lossy pass (a stub fold run after `pre` can no longer hide a secret).
//!
//! The property test (review focus 1): random bodies of both families with a distinct marker in every JSON string
//! position; each marker sits in a slot or in a place on the documented never-text list.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Runtime};
use cc_shape::{slots, text_of, Family};
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;
const MARKER: &str = "[BLOCKED by guardrail 'secrets/detected']";

fn key() -> String {
    ["AKIA", "IOSFODNN7", "EXAMPLE"].concat()
}

fn email() -> String {
    ["fsfpu", "@", "lwkfkof.ksz"].concat()
}

fn rt_with(edit: impl FnOnce(&mut Value)) -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    edit(&mut b);
    let facts = parse(&b.to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

/// No vault; PII redacted one way (the proxy without the vault); secrets `on_secrets`.
fn redacting(on_secrets: &str) -> Runtime {
    let on = on_secrets.to_string();
    rt_with(move |b| {
        b["body"]["vault"]["enabled"] = json!(false);
        b["body"]["provider"]["redact_pii"] = json!(true);
        b["body"]["provider"]["on_secrets"] = json!(on);
    })
}

fn call(rt: &Runtime) -> Call {
    rt.call(CallOptions { request_id: "req-1".into(), now: NOW, run_id: None }).unwrap()
}

fn steps(c: &mut Call) -> Vec<(String, String)> {
    c.close().unwrap().steps.into_iter().map(|s| (s.component.to_string(), s.action)).collect()
}

fn step(steps: &[(String, String)], component: &str) -> Option<String> {
    steps.iter().find(|(c, _)| c == component).map(|(_, a)| a.clone())
}

/// `pre` on `body` at `path`: the bytes `pre` hands the host (None: forwarded as they came).
fn pre(c: &mut Call, path: &str, body: &[u8]) -> Option<Vec<u8>> {
    let a = c.pre(path, &[], body).unwrap();
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    a.body
}

fn anth(extra: Value) -> Value {
    let mut b = json!({"model": "claude-sonnet-4-5", "max_tokens": 64});
    for (k, v) in extra.as_object().unwrap() {
        b[k] = v.clone();
    }
    b
}

fn oai(messages: Value) -> Value {
    json!({"model": "gpt-4o", "messages": messages})
}

/// Every CT6 / CT7 place a text can sit in, with `{T}` where the text goes: (name, path, family, body).
fn places() -> Vec<(&'static str, &'static str, Value)> {
    let t = "{T}";
    vec![
        ("anth list system", "/v1/messages", anth(json!({"system": [{"type": "text", "text": t, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": "hi"}]}))),
        ("anth tool_result list text", "/v1/messages", anth(json!({"messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "a.txt"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": t}]}]}]}))),
        ("anth document text source", "/v1/messages", anth(json!({"messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": t}},
            {"type": "text", "text": "summarise"}]}]}))),
        ("anth document content source", "/v1/messages", anth(json!({"messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": t}]}},
            {"type": "text", "text": "summarise"}]}]}))),
        ("anth document in a tool_result", "/v1/messages", anth(json!({"messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Fetch", "input": {"url": "u"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": t}}]}]}]}))),
        ("anth tool_use input", "/v1/messages", anth(json!({"messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": t, "n": 3}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]}))),
        ("oai user string", "/v1/chat/completions", oai(json!([{"role": "user", "content": t}]))),
        ("oai system string", "/v1/chat/completions", oai(json!([{"role": "system", "content": t}, {"role": "user", "content": "hi"}]))),
        ("oai developer part", "/v1/chat/completions", oai(json!([{"role": "developer", "content": [{"type": "text", "text": t}]},
            {"role": "user", "content": "hi"}]))),
        ("oai user text part", "/v1/chat/completions", oai(json!([{"role": "user", "content": [{"type": "text", "text": t},
            {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}]}]))),
        ("oai assistant string", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"}, {"role": "assistant", "content": t},
            {"role": "user", "content": "more"}]))),
        ("oai assistant refusal", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"},
            {"role": "assistant", "content": null, "refusal": t}, {"role": "user", "content": "more"}]))),
        ("oai tool_calls arguments", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"},
            {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "type": "function",
                "function": {"name": "run", "arguments": format!("{{\"cmd\":\"{t}\",\"n\":2}}")}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]))),
        ("oai legacy function_call", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"},
            {"role": "assistant", "content": null, "function_call": {"name": "run", "arguments": format!("{{\"cmd\":\"{t}\"}}")}},
            {"role": "function", "name": "run", "content": "ok"}]))),
        ("oai tool message", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"},
            {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "type": "function",
                "function": {"name": "run", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": t}]))),
        // fix round 1 (I-3)
        ("anth search_result", "/v1/messages", anth(json!({"messages": [{"role": "user", "content": [
            {"type": "search_result", "source": "https://kb.example/a", "title": "KB", "content": [{"type": "text", "text": t}]},
            {"type": "text", "text": "use it"}]}]}))),
        ("anth web_fetch result", "/v1/messages", anth(json!({"messages": [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "web_fetch_tool_result", "tool_use_id": "s1", "content": {
                "type": "web_fetch_result", "url": "https://x.example", "content": {"type": "document",
                    "source": {"type": "text", "media_type": "text/plain", "data": t}}}}]},
            {"role": "user", "content": "thanks"}]}))),
        ("anth code_execution stdout", "/v1/messages", anth(json!({"messages": [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "code_execution_tool_result", "tool_use_id": "s2", "content": {
                "type": "code_execution_result", "stdout": t, "stderr": "", "return_code": 0, "content": []}}]},
            {"role": "user", "content": "thanks"}]}))),
        ("anth document title", "/v1/messages", anth(json!({"messages": [{"role": "user", "content": [
            {"type": "document", "title": t, "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}},
            {"type": "text", "text": "read"}]}]}))),
        ("anth tool description", "/v1/messages", anth(json!({"tools": [{"name": "get", "description": t, "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hi"}]}))),
        ("oai prediction", "/v1/chat/completions", json!({"model": "gpt-4o", "messages": [{"role": "user", "content": "edit"}],
            "prediction": {"type": "content", "content": t}})),
        ("oai refusal part", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "refusal", "refusal": t}]}, {"role": "user", "content": "more"}]))),
        ("oai custom tool call", "/v1/chat/completions", oai(json!([{"role": "user", "content": "hi"},
            {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "type": "custom", "custom": {"name": "p", "input": t}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]))),
        ("oai tool description", "/v1/chat/completions", json!({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "run", "description": t, "parameters": {"type": "object"}}}]})),
    ]
}

fn fill(body: &Value, text: &str) -> Vec<u8> {
    let s = serde_json::to_string(body).unwrap();
    // `{T}` sits inside a JSON string (or inside an arguments string, escaped once more there): keep it a valid string
    let enc = serde_json::to_string(text).unwrap();
    let inner = &enc[1..enc.len() - 1];
    s.replace("{T}", inner).into_bytes()
}

#[test]
fn a_secret_in_any_place_is_replaced_in_that_slot_only() {
    let rt = rt_with(|_| {});
    for (name, path, body) in places() {
        let mut c = call(&rt);
        let raw = fill(&body, &format!("use {} now", key()));
        let out = pre(&mut c, path, &raw).unwrap_or_else(|| panic!("{name}: not rewritten"));
        let text = String::from_utf8(out.clone()).unwrap();
        assert!(!text.contains(&key()), "{name}: {text}");
        assert!(text.contains("BLOCKED by guardrail"), "{name}: {text}");
        // only the secret's slot changed: put the original text back where the marker is, and the bodies agree
        let fwd: Value = serde_json::from_slice(&out).unwrap();
        let want: Value = serde_json::from_slice(&fill(&body, MARKER)).unwrap();
        if name.contains("arguments") || name.contains("function_call") {
            let args = |v: &Value| -> Value {
                let m = &v["messages"][1];
                let a = m.get("tool_calls").map(|t| &t[0]["function"]).unwrap_or(&m["function_call"]);
                serde_json::from_str(a["arguments"].as_str().unwrap()).unwrap()
            };
            assert_eq!(args(&fwd), args(&want), "{name}");
        } else {
            assert_eq!(fwd, want, "{name}");
        }
        let s = steps(&mut c);
        assert_eq!(step(&s, "secret_guard").as_deref(), Some("blocked"), "{name}");
    }
}

#[test]
fn pii_in_any_place_is_redacted_without_the_vault() {
    let rt = redacting("block");
    for (name, path, body) in places() {
        let mut c = call(&rt);
        let raw = fill(&body, &format!("mail {} today", email()));
        let out = pre(&mut c, path, &raw).unwrap_or_else(|| panic!("{name}: not rewritten"));
        let text = String::from_utf8(out).unwrap();
        assert!(!text.contains(&email()) && text.contains("[EMAIL_1]"), "{name}: {text}");
        assert_eq!(step(&steps(&mut c), "pii_vault").as_deref(), Some("applied"), "{name}");
    }
}

#[test]
fn anthropic_pii_in_a_document_is_tokenized_by_the_vault() {
    let rt = rt_with(|_| {});
    for (name, path, body) in places().into_iter().filter(|(n, _, _)| n.starts_with("anth")) {
        let mut c = call(&rt);
        let raw = fill(&body, &format!("mail {} today", email()));
        let out = pre(&mut c, path, &raw).unwrap_or_else(|| panic!("{name}: not rewritten"));
        assert!(!String::from_utf8(out).unwrap().contains(&email()), "{name}");
        assert_eq!(step(&steps(&mut c), "pii_vault").as_deref(), Some("applied"), "{name}");
    }
}

#[test]
fn warn_mode_forwards_and_records_warned() {
    let rt = redacting("warn");
    for (name, path, body) in places() {
        let mut c = call(&rt);
        let raw = fill(&body, &format!("use {} now", key()));
        assert_eq!(pre(&mut c, path, &raw), None, "{name}: forwarded as it came");
        assert_eq!(step(&steps(&mut c), "secret_guard").as_deref(), Some("warned"), "{name}");
    }
}

#[test]
fn clean_text_keeps_its_exact_bytes() {
    for rt in [rt_with(|_| {}), redacting("block")] {
        for (name, path, body) in places() {
            let mut c = call(&rt);
            // odd spacing and key order a re-serialisation would change
            let raw = fill(&body, "all good here").iter().flat_map(|b| if *b == b',' { b", ".to_vec() } else { vec![*b] }).collect::<Vec<u8>>();
            assert_eq!(pre(&mut c, path, &raw), None, "{name}");
            assert_eq!(step(&steps(&mut c), "secret_guard").as_deref(), Some("passed"), "{name}");
        }
    }
}

#[test]
fn a_clean_arguments_string_keeps_its_bytes_when_another_slot_changes() {
    let rt = rt_with(|_| {});
    let args = "{\"b\": 1,  \"a\": \"x\"}";
    let body = oai(json!([{"role": "user", "content": format!("use {} now", key())},
        {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": args}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"}]));
    let mut c = call(&rt);
    let out = pre(&mut c, "/v1/chat/completions", &serde_json::to_vec(&body).unwrap()).unwrap();
    let fwd: Value = serde_json::from_slice(&out).unwrap();
    assert_eq!(fwd["messages"][0]["content"], MARKER);
    assert_eq!(fwd["messages"][1]["tool_calls"][0]["function"]["arguments"], args);
}

#[test]
fn a_secret_inside_arguments_keeps_the_call_well_formed() {
    let rt = rt_with(|_| {});
    let args = format!("{{\"cmd\":\"echo {}\",\"n\":2}}", key());
    let body = oai(json!([{"role": "user", "content": "hi"},
        {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": args}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"}]));
    let mut c = call(&rt);
    let fwd: Value = serde_json::from_slice(&pre(&mut c, "/v1/chat/completions", &serde_json::to_vec(&body).unwrap()).unwrap()).unwrap();
    let a = fwd["messages"][1]["tool_calls"][0]["function"]["arguments"].as_str().unwrap();
    assert_eq!(a, format!("{{\"cmd\":\"{MARKER}\",\"n\":2}}"));
    let _: Value = serde_json::from_str(a).unwrap();
}

/// CT8: the guard reads each slot before any lossy pass. A stub fold (dropping every line between the first and the
/// last, as a code or diff fold would) runs on what `pre` hands the host; the secret in the dropped region was
/// already replaced, so the fold cannot hide it and the forwarded body has the marker.
#[test]
fn a_secret_in_a_region_a_later_fold_drops_is_still_blocked() {
    fn stub_fold(body: &mut Value) {
        fn walk(v: &mut Value) {
            match v {
                Value::String(s) if s.lines().count() > 2 => {
                    let lines: Vec<&str> = s.lines().collect();
                    *s = format!("{}\n[cc: {} lines folded]\n{}", lines[0], lines.len() - 2, lines[lines.len() - 1]);
                }
                Value::Array(a) => a.iter_mut().for_each(walk),
                Value::Object(o) => o.values_mut().for_each(walk),
                _ => {}
            }
        }
        walk(body)
    }
    let rt = rt_with(|_| {});
    let file = format!("fn main() {{\n    let a = 1;\n    let key = \"{}\";\n    let b = 2;\n}}", key());
    for (name, path, body) in places() {
        let mut c = call(&rt);
        let raw = fill(&body, &file);
        let sent = pre(&mut c, path, &raw).unwrap_or_else(|| panic!("{name}: the secret was not seen"));
        let mut folded: Value = serde_json::from_slice(&sent).unwrap();
        stub_fold(&mut folded);
        let text = folded.to_string();
        assert!(!text.contains(&key()), "{name}");
        assert!(text.contains("BLOCKED by guardrail"), "{name}: the fold hid the block: {text}");
        assert_eq!(step(&steps(&mut c), "secret_guard").as_deref(), Some("blocked"), "{name}");
    }
}

// ---- property test: every string position is a slot or on the never-text list ----

/// A tiny deterministic generator (no dependency): xorshift64*.
struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        self.0.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }
    fn pick<'a, T>(&mut self, xs: &'a [T]) -> &'a T {
        &xs[(self.next() % xs.len() as u64) as usize]
    }
    fn n(&mut self, k: u64) -> usize {
        (self.next() % k) as usize
    }
}

/// Distinct markers: each string position gets its own, so a slot found means that exact position is covered.
struct Marks(usize);

impl Marks {
    fn next(&mut self) -> String {
        self.0 += 1;
        format!("MK{:05}X", self.0)
    }
}

fn anth_block(r: &mut Rng, m: &mut Marks, role: &str, ids: &mut Vec<String>) -> Value {
    let kinds: &[&str] = if role == "assistant" {
        &["text", "tool_use", "thinking", "redacted_thinking", "server_tool_use", "web_fetch", "code_execution", "mcp_result", "web_search"]
    } else {
        &["text", "tool_result_str", "tool_result_list", "document_text", "document_content", "document_base64", "image", "search_result"]
    };
    match *r.pick(kinds) {
        "text" => json!({"type": "text", "text": m.next(), "cache_control": {"type": "ephemeral"}}),
        "tool_use" => {
            let id = m.next();
            ids.push(id.clone());
            let name = if r.n(4) == 0 { "Task".to_string() } else { m.next() };
            json!({"type": "tool_use", "id": id, "name": name, "input": {m.next(): m.next(), "list": [m.next(), {"deep": m.next()}], "n": 1}})
        }
        "thinking" => json!({"type": "thinking", "thinking": m.next(), "signature": m.next()}),
        "redacted_thinking" => json!({"type": "redacted_thinking", "data": m.next()}),
        "tool_result_str" => {
            let id = ids.last().cloned().unwrap_or_else(|| m.next());
            json!({"type": "tool_result", "tool_use_id": id, "content": m.next(), "is_error": false})
        }
        "tool_result_list" => {
            let id = ids.last().cloned().unwrap_or_else(|| m.next());
            json!({"type": "tool_result", "tool_use_id": id, "content": [
                {"type": "text", "text": m.next()},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": m.next()}},
                {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": m.next()}, "title": m.next()},
                {"type": "search_result", "source": m.next(), "title": m.next(), "content": [{"type": "text", "text": m.next()}]},
                {"type": "some_future_item", "text": m.next(), "id": m.next()}]})
        }
        "search_result" => json!({"type": "search_result", "source": m.next(), "title": m.next(),
            "content": [{"type": "text", "text": m.next()}, {"type": "text", "text": m.next()}], "citations": {"enabled": true}}),
        "server_tool_use" => json!({"type": "server_tool_use", "id": m.next(), "name": "web_search", "input": {"query": m.next()}}),
        "web_fetch" => json!({"type": "web_fetch_tool_result", "tool_use_id": m.next(), "content": {"type": "web_fetch_result",
            "url": m.next(), "retrieved_at": m.next(), "content": {"type": "document", "title": m.next(),
                "source": {"type": "text", "media_type": "text/plain", "data": m.next()}}}}),
        "code_execution" => json!({"type": "code_execution_tool_result", "tool_use_id": m.next(), "content": {
            "type": "code_execution_result", "stdout": m.next(), "stderr": m.next(), "return_code": 0,
            "content": [{"type": "code_execution_output", "file_id": m.next()}]}}),
        "mcp_result" => json!({"type": "mcp_tool_result", "tool_use_id": m.next(), "is_error": false,
            "content": [{"type": "text", "text": m.next()}]}),
        "web_search" => json!({"type": "web_search_tool_result", "tool_use_id": m.next(), "content": [{"type": "web_search_result",
            "url": m.next(), "title": m.next(), "encrypted_content": m.next(), "page_age": m.next()}]}),
        "document_text" => json!({"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": m.next()}, "title": m.next(), "context": m.next()}),
        "document_content" => json!({"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": m.next()},
            {"type": "image", "source": {"type": "url", "url": m.next()}}]}}),
        "document_base64" => json!({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": m.next()}}),
        _ => json!({"type": "image", "source": {"type": "url", "url": m.next()}}),
    }
}

fn anth_body(r: &mut Rng, m: &mut Marks) -> Value {
    let system = if r.n(2) == 0 { json!(m.next()) } else {
        json!([{"type": "text", "text": m.next(), "cache_control": {"type": "ephemeral"}}, {"type": "text", "text": m.next()}])
    };
    let mut ids = Vec::new();
    let mut messages = Vec::new();
    for i in 0..(2 + r.n(5)) {
        let role = if i % 2 == 0 { "user" } else { "assistant" };
        let content = if r.n(3) == 0 { json!(m.next()) } else {
            Value::Array((0..1 + r.n(3)).map(|_| anth_block(r, m, role, &mut ids)).collect())
        };
        messages.push(json!({"role": role, "content": content}));
    }
    json!({"model": m.next(), "max_tokens": 64, "system": system, "messages": messages, "metadata": {"user_id": m.next()},
           "tools": [{"name": m.next(), "description": m.next(), "input_schema": {"type": "object", "properties": {
               m.next(): {"type": "string", "description": m.next(), "enum": [m.next()]}}}}], "stop_sequences": [m.next()]})
}

fn oai_args(r: &mut Rng, m: &mut Marks) -> String {
    match r.n(4) {
        0 => format!("{{\"{}\": \"{}\", \"list\": [\"{}\", {{\"deep\": \"{}\"}}], \"n\": 1}}", m.next(), m.next(), m.next(), m.next()),
        1 => format!("not json {}", m.next()),
        2 => format!("\"{}\"", m.next()),
        _ => format!("{{\"a\":\"{}\"}}", m.next()),
    }
}

fn oai_body(r: &mut Rng, m: &mut Marks) -> Value {
    let mut messages = Vec::new();
    let mut ids: Vec<String> = Vec::new();
    for _ in 0..(2 + r.n(6)) {
        let msg = match r.n(8) {
            0 => json!({"role": *r.pick(&["system", "developer"]), "content": m.next(), "name": m.next()}),
            1 => json!({"role": "user", "content": [{"type": "text", "text": m.next()},
                {"type": "image_url", "image_url": {"url": m.next(), "detail": "low"}},
                {"type": "input_audio", "input_audio": {"data": m.next(), "format": "wav"}},
                {"type": "file", "file": {"file_data": m.next(), "filename": m.next()}}]}),
            2 => json!({"role": "user", "content": m.next(), "name": m.next()}),
            3 => {
                let id = m.next();
                ids.push(id.clone());
                let name = if r.n(4) == 0 { "Task".to_string() } else { m.next() };
                json!({"role": "assistant", "content": if r.n(2) == 0 { Value::Null } else { json!(m.next()) }, "refusal": m.next(),
                       "tool_calls": [{"id": id, "type": "function", "function": {"name": name, "arguments": oai_args(r, m)}}]})
            }
            4 => {
                let id = ids.last().cloned().unwrap_or_else(|| m.next());
                json!({"role": "tool", "tool_call_id": id, "content": if r.n(2) == 0 { json!(m.next()) } else { json!([{"type": "text", "text": m.next()}]) }})
            }
            5 => json!({"role": "assistant", "content": [{"type": "text", "text": m.next()}, {"type": "refusal", "refusal": m.next()}]}),
            6 => json!({"role": "assistant", "content": null, "tool_calls": [{"id": m.next(), "type": "custom",
                "custom": {"name": m.next(), "input": m.next()}}]}),
            _ => json!({"role": "assistant", "content": null, "function_call": {"name": m.next(), "arguments": oai_args(r, m)}}),
        };
        messages.push(msg);
    }
    if r.n(3) == 0 {
        messages.push(json!({"role": "function", "name": m.next(), "content": m.next()}));
    }
    let prediction = if r.n(2) == 0 { json!(m.next()) } else { json!([{"type": "text", "text": m.next()}]) };
    json!({"model": m.next(), "messages": messages, "user": m.next(), "metadata": {"tag": m.next()},
           "prediction": {"type": "content", "content": prediction},
           "tools": [{"type": "function", "function": {"name": m.next(), "description": m.next(), "parameters": {"type": "object",
               "properties": {m.next(): {"type": "string", "description": m.next(), "enum": [m.next()]}}}}},
                     {"type": "custom", "custom": {"name": m.next(), "description": m.next()}}],
           "functions": [{"name": m.next(), "description": m.next()}],
           "stop": [m.next()], "response_format": {"type": "json_schema", "json_schema": {"name": m.next(), "schema": {}}}})
}

/// Every string in `v` (including the string values inside an `arguments` string that parses): (where, text).
fn strings(v: &Value, at: &str, out: &mut Vec<(String, String)>) {
    match v {
        Value::String(s) => {
            if at.ends_with("/arguments") {
                if let Ok(inner) = serde_json::from_str::<Value>(s) {
                    if inner.is_object() || inner.is_array() || inner.is_string() {
                        strings(&inner, &format!("{at}/<args>"), out);
                        // keys of the parsed arguments are names
                        return;
                    }
                }
            }
            out.push((at.to_string(), s.clone()));
        }
        Value::Array(a) => a.iter().enumerate().for_each(|(i, x)| strings(x, &format!("{at}/{i}"), out)),
        Value::Object(o) => o.iter().for_each(|(k, x)| strings(x, &format!("{at}/{k}"), out)),
        _ => {}
    }
}

/// The documented never-text list: ids, names, roles, `type`, base64 `data`, URLs (a search result's `source` is
/// one), the model and request options, signatures and thinking (their signature covers their text), file names and
/// file data, encrypted or opaque payloads and timestamps of server tool results, and in tool definitions
/// everything except their `description` strings (names, types, enums). Titles, contexts and descriptions are text
/// (fix round 1, I-3).
fn never_text(at: &str, body: &Value) -> bool {
    let last = at.rsplit('/').next().unwrap_or("");
    let top = at.split('/').nth(1).unwrap_or("");
    if ["model", "metadata", "stop_sequences", "stop", "response_format", "user"].contains(&top) {
        return true;
    }
    if ["tools", "functions"].contains(&top) {
        return last != "description";
    }
    if ["id", "tool_use_id", "tool_call_id", "name", "role", "type", "media_type", "url", "signature", "thinking",
        "format", "detail", "file_data", "filename", "cache_control", "source", "encrypted_content", "page_age",
        "retrieved_at", "file_id"]
        .contains(&last)
    {
        return true;
    }
    // base64 `data` (images, audio, PDFs) and redacted thinking; a `text` source's `data` is a slot
    if last == "data" {
        let parent = at.rsplit_once('/').map_or("", |x| x.0);
        let src = parent.split('/').skip(1).try_fold(body, |v, k| match v {
            Value::Array(a) => k.parse::<usize>().ok().and_then(|i| a.get(i)),
            Value::Object(o) => o.get(k),
            _ => None,
        });
        return src.and_then(|s| s.get("type")).and_then(Value::as_str) != Some("text");
    }
    false
}

#[test]
fn every_string_position_is_a_slot_or_never_text() {
    let mut r = Rng(0x9E37_79B9_7F4A_7C15);
    for round in 0..400 {
        let mut m = Marks(0);
        let (family, body) = if round % 2 == 0 { (Family::Anthropic, anth_body(&mut r, &mut m)) } else { (Family::OpenaiChat, oai_body(&mut r, &mut m)) };
        let covered: BTreeSet<String> = slots(family, &body)
            .iter()
            .filter_map(|s| text_of(&body, &s.path, s.inner.as_deref()))
            .flat_map(|t| t.split_whitespace().filter(|w| w.starts_with("MK")).map(str::to_string).collect::<Vec<_>>())
            .collect();
        let mut all = Vec::new();
        strings(&body, "", &mut all);
        for (at, text) in all {
            for mk in text.split(|c: char| !c.is_ascii_alphanumeric()).filter(|w| w.starts_with("MK")) {
                assert!(covered.contains(mk) || never_text(&at, &body), "round {round} {family:?}: {at} ({mk}) is neither a slot nor never-text\n{body}");
            }
        }
    }
}

#[test]
fn every_slot_of_a_random_body_is_guarded_by_the_runtime() {
    let rt = rt_with(|_| {});
    let mut r = Rng(0xD1B5_4A32_D192_ED03);
    let mut checked = [0usize; 2];
    for round in 0..60 {
        let mut m = Marks(0);
        let (family, path, body) = if round % 2 == 0 {
            (Family::Anthropic, "/v1/messages", anth_body(&mut r, &mut m))
        } else {
            (Family::OpenaiChat, "/v1/chat/completions", oai_body(&mut r, &mut m))
        };
        let wanted: BTreeSet<String> = slots(family, &body)
            .iter()
            .filter_map(|s| text_of(&body, &s.path, s.inner.as_deref()))
            .filter(|t| t.starts_with("MK") && t.len() == 8)
            .collect();
        // every marker becomes a secret; the guard must leave none of the slot ones
        let raw = serde_json::to_string(&body).unwrap();
        let secretive = (1..=m.0).fold(raw, |s, i| s.replace(&format!("MK{i:05}X"), &format!("K{i:05} {}", key())));
        let mut c = call(&rt);
        let a = c.pre(path, &[], secretive.as_bytes()).unwrap();
        if a.action != Action::Forward {
            continue; // a moderation or tool refusal: nothing is forwarded
        }
        let out = String::from_utf8(a.body.unwrap_or_else(|| secretive.into_bytes())).unwrap();
        checked[round % 2] += wanted.len();
        for mk in &wanted {
            let tag = format!("K{} {}", &mk[2..7], key());
            assert!(!out.contains(&tag), "round {round} {family:?}: slot {mk} reached the provider with its secret");
        }
    }
    assert!(checked[0] > 50 && checked[1] > 50, "too few slots reached the guard: {checked:?}");
}

/// Fix round 1 (I-2): a tool call with 8,000 argument values goes through the guard in linear time.
#[test]
fn many_argument_values_are_guarded_in_linear_time() {
    use std::time::Instant;
    let rt = rt_with(|_| {});
    let n = 8000;
    let mut args: serde_json::Map<String, Value> = (0..n).map(|i| (format!("k{i}"), json!(format!("value {i}")))).collect();
    args.insert("secret".into(), json!(format!("key {}", key())));
    let body = oai(json!([{"role": "user", "content": "hi"},
        {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "type": "function",
            "function": {"name": "f", "arguments": Value::Object(args).to_string()}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"}]));
    let raw = serde_json::to_vec(&body).unwrap();
    let t = Instant::now();
    let mut c = call(&rt);
    let out = pre(&mut c, "/v1/chat/completions", &raw).unwrap();
    let ms = t.elapsed().as_millis();
    assert!(!String::from_utf8(out).unwrap().contains(&key()));
    let budget = if cfg!(debug_assertions) { 3000 } else { 300 };
    assert!(ms < budget, "{n} argument values took {ms} ms");
}
