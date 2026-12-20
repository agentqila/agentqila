//! The Responses request side in the embedded runtime (C3 R4 Task 3, RA1 / RA7 / RM2): `POST /v1/responses` and
//! `…/input_tokens` take the secret guard and one-way PII redaction over every `cc_shape` Responses slot, a block
//! writes the marker into that slot only, scan-only slots that pass keep their exact bytes, an unknown input item or
//! part type is refused 400 `responses_item_unsupported` in every secret mode, and every other `/v1/responses*` path
//! (not `compact`, which is governed since cfcb7571a) is refused 400 `responses_path_unsupported`.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;
const PATH: &str = "/v1/responses";

fn key() -> String {
    ["AKIA", "IOSFODNN7", "EXAMPLE"].concat()
}

fn email() -> String {
    ["fsfpu", "@", "lwkfkof.ksz"].concat()
}

/// No vault; PII redacted one way; secrets `on_secrets`.
fn redacting(on_secrets: &str) -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["vault"]["enabled"] = json!(false);
    b["body"]["provider"]["redact_pii"] = json!(true);
    b["body"]["provider"]["on_secrets"] = json!(on_secrets);
    let facts = parse(&b.to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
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

fn msg(role: &str, t: &str) -> Value {
    json!({"role": role, "content": t})
}

/// Every Responses place a text can sit in, with `{T}` where it goes (the spec's table 3.1 rows).
fn places() -> Vec<(&'static str, Value)> {
    let t = "{T}";
    let m = |input: Value| json!({"model": "gpt-4o", "input": input});
    vec![
        ("instructions", json!({"model": "gpt-4o", "instructions": t, "input": "hi"})),
        ("input string", m(json!(t))),
        ("system message", m(json!([msg("system", t), msg("user", "hi")]))),
        ("developer part", m(json!([{"role": "developer", "content": [{"type": "input_text", "text": t}]}, msg("user", "hi")]))),
        ("user part", m(json!([{"role": "user", "content": [{"type": "input_text", "text": t}, {"type": "input_image", "image_url": "https://x.test/a.png"}]}]))),
        ("assistant string", m(json!([msg("user", "hi"), msg("assistant", t), msg("user", "more")]))),
        ("assistant output_text", m(json!([msg("user", "hi"), {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": t, "annotations": []}]}, msg("user", "more")]))),
        ("assistant refusal", m(json!([msg("user", "hi"), {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": t}]}, msg("user", "more")]))),
        ("function_call arguments", m(json!([msg("user", "hi"), {"type": "function_call", "call_id": "c1", "name": "run", "arguments": format!("{{\"cmd\":\"{t}\",\"n\":2}}")},
            {"type": "function_call_output", "call_id": "c1", "output": "ok"}]))),
        ("function_call_output", m(json!([msg("user", "hi"), {"type": "function_call", "call_id": "c1", "name": "run", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": t}]))),
        ("function_call_output parts", m(json!([msg("user", "hi"), {"type": "function_call", "call_id": "c1", "name": "run", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": t}]}]))),
        ("custom_tool_call input", m(json!([msg("user", "hi"), {"type": "custom_tool_call", "call_id": "c1", "name": "p", "input": t},
            {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"}]))),
        ("custom_tool_call_output", m(json!([msg("user", "hi"), {"type": "custom_tool_call", "call_id": "c1", "name": "p", "input": "x"},
            {"type": "custom_tool_call_output", "call_id": "c1", "output": t}]))),
        ("reasoning summary", m(json!([msg("user", "hi"), {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": t}]}, msg("user", "more")]))),
        ("web_search_call query", m(json!([msg("user", "hi"), {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": t}}, msg("user", "more")]))),
        ("file_search_call result", m(json!([msg("user", "hi"), {"type": "file_search_call", "id": "fs_1", "queries": ["q"], "status": "completed", "results": [{"file_id": "f", "text": t}]}, msg("user", "more")]))),
        ("code_interpreter code", m(json!([msg("user", "hi"), {"type": "code_interpreter_call", "id": "ci_1", "container_id": "c", "code": t, "outputs": [], "status": "completed"}, msg("user", "more")]))),
        ("code_interpreter logs", m(json!([msg("user", "hi"), {"type": "code_interpreter_call", "id": "ci_1", "container_id": "c", "code": "x", "outputs": [{"type": "logs", "logs": t}], "status": "completed"}, msg("user", "more")]))),
        ("local_shell output", m(json!([msg("user", "hi"), {"type": "local_shell_call_output", "id": "o1", "output": t}]))),
        ("mcp_call output", m(json!([msg("user", "hi"), {"type": "mcp_call", "id": "m1", "name": "t", "server_label": "s", "arguments": "{}", "output": t}, msg("user", "more")]))),
        ("mcp_list_tools description", m(json!([msg("user", "hi"), {"type": "mcp_list_tools", "id": "ml1", "server_label": "s", "tools": [{"name": "t", "description": t, "input_schema": {"type": "object"}}]}, msg("user", "more")]))),
        ("mcp_approval_response reason", m(json!([msg("user", "hi"), {"type": "mcp_approval_response", "approval_request_id": "a1", "approve": true, "reason": t}]))),
        ("prompt variable", json!({"model": "gpt-4o", "prompt": {"id": "pmpt_1", "variables": {"name": t}}, "input": "hi"})),
        ("metadata value", json!({"model": "gpt-4o", "input": "hi", "metadata": {"k": t}})),
    ]
}

fn fill(body: &Value, text: &str) -> Vec<u8> {
    let enc = serde_json::to_string(text).unwrap();
    serde_json::to_string(body).unwrap().replace("{T}", &enc[1..enc.len() - 1]).into_bytes()
}

fn pre(c: &mut Call, path: &str, body: &[u8]) -> Option<Vec<u8>> {
    let a = c.pre(path, &[], body).unwrap();
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    a.body
}

#[test]
fn a_secret_in_any_place_is_withheld_from_that_slot_only() {
    let rt = redacting("block");
    for (name, body) in places() {
        let mut c = call(&rt);
        let out = pre(&mut c, PATH, &fill(&body, &format!("use {} now", key()))).unwrap_or_else(|| panic!("{name}: not rewritten"));
        let text = String::from_utf8(out.clone()).unwrap();
        assert!(!text.contains(&key()), "{name}: {text}");
        assert!(text.contains("BLOCKED by guardrail"), "{name}: {text}");
        // every other byte survives: with the marker put back where the secret was, the bodies agree
        let want = String::from_utf8(fill(&body, "[BLOCKED by guardrail 'secrets/detected']")).unwrap();
        if name.contains("arguments") {
            let args = |v: &Value| -> Value { serde_json::from_str(v["input"][1]["arguments"].as_str().unwrap()).unwrap() };
            assert_eq!(args(&serde_json::from_slice(&out).unwrap()), args(&serde_json::from_str(&want).unwrap()), "{name}");
        } else {
            assert_eq!(serde_json::from_slice::<Value>(&out).unwrap(), serde_json::from_str::<Value>(&want).unwrap(), "{name}");
        }
        assert_eq!(step(&steps(&mut c), "secret_guard").as_deref(), Some("blocked"), "{name}");
    }
}

#[test]
fn pii_in_any_place_is_redacted_one_way() {
    let rt = redacting("block");
    for (name, body) in places() {
        let mut c = call(&rt);
        let out = pre(&mut c, PATH, &fill(&body, &format!("mail {} today", email()))).unwrap_or_else(|| panic!("{name}: not rewritten"));
        let text = String::from_utf8(out).unwrap();
        assert!(!text.contains(&email()) && text.contains("[EMAIL_1]"), "{name}: {text}");
    }
}

#[test]
fn warn_mode_forwards_the_bytes_it_got_and_records_warned() {
    let rt = redacting("warn");
    for (name, body) in places() {
        let mut c = call(&rt);
        assert_eq!(pre(&mut c, PATH, &fill(&body, &format!("use {} now", key()))), None, "{name}");
        assert_eq!(step(&steps(&mut c), "secret_guard").as_deref(), Some("warned"), "{name}");
    }
}

#[test]
fn clean_text_forwards_identical_bytes() {
    for mode in ["block", "warn"] {
        let rt = redacting(mode);
        for (name, body) in places() {
            let mut c = call(&rt);
            // spacing and key order a re-serialisation would change
            let raw: Vec<u8> = fill(&body, "all good here").iter().flat_map(|b| if *b == b',' { b", ".to_vec() } else { vec![*b] }).collect();
            assert_eq!(pre(&mut c, PATH, &raw), None, "{name}");
            assert_eq!(step(&steps(&mut c), "secret_guard").as_deref(), Some("passed"), "{name}");
        }
    }
}

#[test]
fn a_scan_only_slot_that_passes_keeps_its_bytes_when_another_slot_changes() {
    let rt = redacting("block");
    let args = "{\"b\": 1,  \"a\": \"x\"}";
    let body = json!({"model": "gpt-4o", "input": [msg("user", &format!("use {} now", key())),
        {"type": "function_call", "call_id": "c1", "name": "f", "arguments": args},
        {"type": "function_call_output", "call_id": "c1", "output": "ok"}]});
    let mut c = call(&rt);
    let out = pre(&mut c, PATH, &serde_json::to_vec(&body).unwrap()).unwrap();
    let fwd: Value = serde_json::from_slice(&out).unwrap();
    assert_eq!(fwd["input"][0]["content"], "[BLOCKED by guardrail 'secrets/detected']");
    assert_eq!(fwd["input"][1]["arguments"], args);
}

#[test]
fn an_unknown_item_or_part_type_is_refused_in_every_mode() {
    let cases = [
        ("item", json!({"model": "gpt-4o", "input": [msg("user", "hi"), {"type": "quantum_call", "text": "x"}]}), "quantum_call"),
        ("part", json!({"model": "gpt-4o", "input": [{"role": "user", "content": [{"type": "input_hologram", "text": "x"}]}]}), "input_hologram"),
        ("odd name", json!({"model": "gpt-4o", "input": [{"type": "Bad Name!", "text": "x"}]}), "other"),
    ];
    for mode in ["block", "warn"] {
        let rt = redacting(mode);
        for (name, body, kind) in &cases {
            for path in [PATH, "/v1/responses/input_tokens"] {
                let mut c = call(&rt);
                let a = c.pre(path, &[], &serde_json::to_vec(body).unwrap()).unwrap();
                assert_eq!(a.action, Action::Refuse, "{mode} {name} {path}");
                let r = a.refuse.unwrap();
                assert_eq!((r.status, r.code), (400, Some("responses_item_unsupported")), "{mode} {name} {path}");
                assert_eq!(r.body["error"]["code"], "responses_item_unsupported");
                assert!(r.body["error"]["message"].as_str().unwrap().contains(kind), "{mode} {name}: {}", r.body);
                assert_eq!(a.body, None);
            }
        }
    }
}

#[test]
fn unknown_top_level_fields_are_forwarded_and_a_bad_input_is_invalid_body() {
    let rt = redacting("block");
    let mut c = call(&rt);
    let body = br#"{"model": "gpt-4o", "input": "hi", "brand_new_option": {"x": 1}}"#;
    assert_eq!(pre(&mut c, PATH, body), None);
    let mut c = call(&rt);
    let a = c.pre(PATH, &[], br#"{"model": "gpt-4o", "input": 7}"#).unwrap();
    assert_eq!((a.action, a.refuse.unwrap().code), (Action::Refuse, Some("invalid_body")));
}

#[test]
fn the_other_subpaths_are_refused() {
    let rt = redacting("block");
    // the stored-response paths are governed since Task 6 (reply guard); with a request body they are refused 400 invalid_body
    for path in ["/v1/responses/resp_1", "/v1/responses/resp_1/cancel", "/v1/responses/resp_1/input_items"] {
        let a = call(&rt).pre(path, &[], br#"{"model": "gpt-4o", "input": "hi"}"#).unwrap();
        assert_eq!((a.action, a.refuse.unwrap().code), (Action::Refuse, Some("invalid_body")), "{path}");
    }
    for path in ["/v1/responses/compact/x", "/v1/responses/a/b/c"] {
        let mut c = call(&rt);
        let a = c.pre(path, &[], br#"{"model": "gpt-4o", "input": "hi"}"#).unwrap();
        assert_eq!(a.action, Action::Refuse, "{path}");
        let r = a.refuse.unwrap();
        assert_eq!((r.status, r.code), (400, Some("responses_path_unsupported")), "{path}");
        assert_eq!(r.body["error"]["code"], "responses_path_unsupported");
    }
    // a path outside every family keeps its error
    assert_eq!(call(&rt).pre("/v1/embeddings", &[], b"{}").err(), Some("unsupported_path"));
}

#[test]
fn compact_is_governed_and_charged_but_never_a_run() {
    let rt = redacting("block");
    // a secret in the history is withheld, as on a create
    let mut c = call(&rt);
    let out = pre(&mut c, "/v1/responses/compact", &fill(&json!({"model": "gpt-4o", "input": "{T}"}), &format!("use {} now", key())));
    assert!(!String::from_utf8(out.unwrap()).unwrap().contains(&key()));
    let s = steps(&mut c);
    assert_eq!(step(&s, "provider_policy").as_deref(), Some("applied"));
    // budgeted (not the count path's skip) and no store row: the policy reads it as a count
    assert_ne!(step(&s, "budget").as_deref(), Some("skipped"));
    assert_eq!(step(&s, "responses_store"), None);
    // a body the walker does not know is refused as on a create
    let a = call(&rt).pre("/v1/responses/compact", &[], br#"{"model": "gpt-4o", "input": [{"type": "golden_unknown_item"}]}"#).unwrap();
    assert_eq!(a.refuse.unwrap().code, Some("responses_item_unsupported"));
    // an unparsable body is invalid_body; GET-shaped subpaths under it stay unsupported
    let a = call(&rt).pre("/v1/responses/compact", &[], b"nope").unwrap();
    assert_eq!(a.refuse.unwrap().code, Some("invalid_body"));
}

#[test]
fn input_tokens_is_scanned_and_never_counted() {
    let rt = redacting("block");
    let mut c = call(&rt);
    let out = pre(&mut c, "/v1/responses/input_tokens", &fill(&json!({"model": "gpt-4o", "input": "{T}"}), &format!("use {} now", key())));
    assert!(!String::from_utf8(out.unwrap()).unwrap().contains(&key()));
    let s = steps(&mut c);
    assert_eq!(step(&s, "secret_guard").as_deref(), Some("blocked"));
    assert_eq!(step(&s, "budget").as_deref(), Some("skipped"));
    // the full request is counted and charged against the budget
    let mut c = call(&rt);
    pre(&mut c, PATH, br#"{"model": "gpt-4o", "input": "hi"}"#);
    assert_ne!(step(&steps(&mut c), "budget").as_deref(), Some("skipped"));
}

#[test]
fn a_responses_create_gets_no_stream_options_and_no_chat_edits() {
    let rt = redacting("block");
    let mut c = call(&rt);
    let raw = br#"{"model": "gpt-4o", "input": "hi", "stream": true}"#;
    assert_eq!(pre(&mut c, PATH, raw), None);
    let a = c.admit(raw).unwrap();
    assert_eq!(a.action, Action::Forward);
    assert_eq!(a.body, None, "admit must not add chat's stream_options");
}

/// The bundle's own vault settings (vault ON, the world's default) with `redact_pii` as given.
fn vaulted(redact_pii: bool) -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["vault"]["enabled"] = json!(true);
    b["body"]["provider"]["redact_pii"] = json!(redact_pii);
    let facts = parse(&b.to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

/// Fix round 1 (C1), updated by Task 4: with the vault on, a Responses request is tokenized (the vault, RA9) in every
/// place, both endpoints, so PII never reaches the provider in clear; a token, not the one-way `[EMAIL_1]`.
#[test]
fn with_the_vault_on_pii_never_leaves_in_clear() {
    for redact in [true, false] {
        let rt = vaulted(redact);
        for path in [PATH, "/v1/responses/input_tokens"] {
            for (name, body) in places() {
                let mut c = call(&rt);
                let out = pre(&mut c, path, &fill(&body, &format!("mail {} today", email())))
                    .unwrap_or_else(|| panic!("{name} {path}: PII forwarded unchanged"));
                let text = String::from_utf8(out).unwrap();
                assert!(!text.contains(&email()) && !text.contains("[EMAIL_1]") && text.contains("mail ") && text != String::from_utf8(fill(&body, &format!("mail {} today", email()))).unwrap(), "{name} {path}: {text}");
            }
        }
    }
}

#[test]
fn a_duplicate_key_at_any_depth_is_invalid_body_and_never_forwarded() {
    let rt = redacting("block");
    let k = key();
    let bodies = [
        format!(r#"{{"model":"gpt-4o","input":"{k}","input":"hi"}}"#),
        format!(r#"{{"model":"gpt-4o","input":"hi","\u0069nput":"{k}"}}"#),
        format!(r#"{{"model":"gpt-4o","input":[{{"role":"user","content":"hi","content":"{k}"}}]}}"#),
    ];
    for b in &bodies {
        for path in [PATH, "/v1/responses/input_tokens", "/v1/conversations", "/v1/conversations/conv_1/items"] {
            let mut c = call(&rt);
            let a = c.pre(path, &[], b.as_bytes()).unwrap();
            assert_eq!((a.action, a.refuse.as_ref().map(|r| (r.status, r.code))), (Action::Refuse, Some((400, Some("invalid_body")))), "{path} {b}");
        }
    }
    // the same keys in different objects are fine
    let mut c = call(&rt);
    let ok = br#"{"model":"gpt-4o","input":[{"role":"user","content":"a"},{"role":"user","content":"b"}]}"#;
    assert_eq!(pre(&mut c, PATH, ok), None);
}

/// Codex 0.167 appends `{"type": "configuration_update", "reasoning": {"effort": …}}` after the user message. It is
/// a control item: forwarded, never refused, never rewritten, even when the user text next to it is.
#[test]
fn a_codex_configuration_update_is_forwarded_unchanged() {
    let rt = redacting("block");
    let cu = json!({"type": "configuration_update", "reasoning": {"effort": "high"}});
    // clean body: forwarded byte-identical (no rewrite at all)
    let clean = json!({"model": "gpt-5", "input": [msg("user", "hi"), cu.clone()]});
    let mut c = call(&rt);
    assert_eq!(pre(&mut c, PATH, &serde_json::to_vec(&clean).unwrap()), None);
    // a secret in the user text is withheld; the control item survives exactly
    let dirty = json!({"model": "gpt-5", "input": [msg("user", &format!("use {} now", key())), cu.clone()]});
    let mut c = call(&rt);
    let out: Value = serde_json::from_slice(&pre(&mut c, PATH, &serde_json::to_vec(&dirty).unwrap()).expect("rewritten")).unwrap();
    assert!(!out.to_string().contains(&key()));
    assert_eq!(out["input"][1], cu);
    // an extra field on it is still refused
    let bad = json!({"model": "gpt-5", "input": [msg("user", "hi"), {"type": "configuration_update", "reasoning": {"effort": "high"}, "text": "x"}]});
    let mut c = call(&rt);
    let a = c.pre(PATH, &[], &serde_json::to_vec(&bad).unwrap()).unwrap();
    assert_eq!(a.action, Action::Refuse);
}

#[test]
fn a_compaction_v2_request_and_every_compaction_type_are_forwarded_unchanged() {
    // Codex 0.167 remote compaction v2: history, then the trigger (then control items); replayed compaction items of
    // each type Codex reads are opaque provider state
    let rt = redacting("block");
    for kind in ["compaction", "compaction_summary", "context_compaction"] {
        let body = json!({"model": "gpt-5", "stream": true, "input": [
            {"type": kind, "id": "cmp_1", "encrypted_content": "gAAAAB-opaque+/=="}, msg("user", "hi"),
            {"type": "compaction_trigger"}, {"type": "configuration_update", "reasoning": {"effort": "high"}}]});
        let mut c = call(&rt);
        assert_eq!(pre(&mut c, PATH, &serde_json::to_vec(&body).unwrap()), None, "{kind}");
        // without its ciphertext it is refused
        let bad = json!({"model": "gpt-5", "input": [{"type": kind, "summary": "plain"}, msg("user", "hi")]});
        let mut c = call(&rt);
        assert_eq!(c.pre(PATH, &[], &serde_json::to_vec(&bad).unwrap()).unwrap().action, Action::Refuse, "{kind}");
    }
}
