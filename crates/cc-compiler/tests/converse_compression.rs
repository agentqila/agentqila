//! Converse, Gemini and Cohere request compression: task text and the invariants (nothing a model depends on moves).
use cc_compiler::request::{compress_body, compress_body_json, task_text_for, Compressed, Options};
use cc_shape::{compress_slots, set_slots, Edit, Family};
use serde_json::{json, Value};

#[test]
fn converse_task_text_is_last_human_prompt() {
    let b = json!({"messages": [
        {"role": "user", "content": [{"text": "first"}]},
        {"role": "assistant", "content": [{"text": "answer"}]},
        {"role": "user", "content": [{"text": "second q"}]}]});
    assert_eq!(task_text_for(Family::BedrockConverse, &b), "second q");
}

#[test]
fn converse_task_text_skips_tool_result_turns() {
    let b = json!({"messages": [
        {"role": "user", "content": [{"text": "find the user"}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "q", "input": {}}}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": "rows"}]}}]}]});
    assert_eq!(task_text_for(Family::BedrockConverse, &b), "find the user");
}

#[test]
fn converse_task_text_joins_text_blocks() {
    let b = json!({"messages": [{"role": "user", "content": [
        {"text": "a"}, {"image": {"format": "png", "source": {"bytes": "AAAA"}}}, {"text": "b"}]}]});
    assert_eq!(task_text_for(Family::BedrockConverse, &b), "a\nb");
}

#[test]
fn converse_task_text_empty_without_user() {
    assert_eq!(task_text_for(Family::BedrockConverse, &json!({})), "");
}

#[test]
fn gemini_task_text_is_last_user_text() {
    let b = json!({"contents": [
        {"role": "user", "parts": [{"text": "first"}]},
        {"role": "model", "parts": [{"text": "answer"}]},
        {"role": "user", "parts": [{"text": "second"}, {"text": "q"}]}]});
    assert_eq!(task_text_for(Family::Gemini, &b), "second\nq");
}

#[test]
fn gemini_task_text_skips_function_response_turn() {
    let b = json!({"contents": [
        {"role": "user", "parts": [{"text": "look it up"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "f", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "f", "response": {"r": "x"}}}]}]});
    assert_eq!(task_text_for(Family::Gemini, &b), "look it up");
}

#[test]
fn gemini_task_text_role_absent_is_user() {
    let b = json!({"contents": [{"parts": [{"text": "no role"}]}]});
    assert_eq!(task_text_for(Family::Gemini, &b), "no role");
}

#[test]
fn cohere_task_text_is_last_user_string() {
    let b = json!({"messages": [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": [{"type": "text", "text": "q2"}]}]});
    assert_eq!(task_text_for(Family::CohereChat, &b), "q2");
    let s = json!({"messages": [{"role": "user", "content": "q1"}]});
    assert_eq!(task_text_for(Family::CohereChat, &s), "q1");
}

// ---- compression invariants -------------------------------------------------------------------------------------

fn fixture(name: &str) -> String {
    std::fs::read_to_string(format!("{}/tests/fixtures/{name}", env!("CARGO_MANIFEST_DIR"))).unwrap()
}

fn opts(level: &str) -> Options {
    Options { level: level.into(), ..Options::default() }
}

/// The body with every compress-mode slot of `family` emptied: what is left must survive compression whole.
fn strip_compressible(family: Family, v: &Value) -> Value {
    let edits: Vec<Edit> =
        compress_slots(family, v).into_iter().map(|s| Edit { path: s.path, inner: s.inner, text: String::new() }).collect();
    let mut out = v.clone();
    set_slots(&mut out, &edits);
    out
}

fn compressed_body(r: &Compressed) -> Value {
    serde_json::from_str(r.body.as_deref().expect("a compressed body")).unwrap()
}

/// `(message index, block index, id)` of every toolUse and toolResult block.
fn converse_pairs(v: &Value) -> Vec<(usize, usize, String, &'static str)> {
    let mut out = Vec::new();
    for (i, m) in v["messages"].as_array().unwrap().iter().enumerate() {
        for (j, b) in m["content"].as_array().unwrap().iter().enumerate() {
            for kind in ["toolUse", "toolResult"] {
                if let Some(t) = b.get(kind) {
                    out.push((i, j, t["toolUseId"].as_str().unwrap().to_string(), kind));
                }
            }
        }
    }
    out
}

fn run(family: Family, name: &str, level: &str) -> (Value, Compressed) {
    let src = fixture(name);
    (serde_json::from_str(&src).unwrap(), compress_body(family, &src, &opts(level)))
}

#[test]
fn converse_large_tool_result_shrinks() {
    let (_, r) = run(Family::BedrockConverse, "converse_full.json", "O2");
    assert!(r.error.is_none(), "{:?}", r.error);
    assert!(r.body.is_some());
    assert!(r.tokens_after < r.tokens_before, "{} !< {}", r.tokens_after, r.tokens_before);
    assert!(r.changed >= 1);
    let applied = |k: &str| r.stages.get(k).map_or(0, |s| s.applied);
    assert!(applied("json_toon") >= 1 || applied("compiler") >= 1, "{:?}", r.stages);
}

#[test]
fn converse_everything_but_compress_slots_is_identical() {
    let (before, r) = run(Family::BedrockConverse, "converse_full.json", "O2");
    let after = compressed_body(&r);
    assert_ne!(before, after);
    assert_eq!(strip_compressible(Family::BedrockConverse, &before), strip_compressible(Family::BedrockConverse, &after));
    // the named subtrees, compared directly so a stripped slot cannot hide a change
    let m = |v: &Value, i: usize, j: usize| v["messages"][i]["content"][j].clone();
    assert_eq!(before["system"][1], after["system"][1]); // guardContent
    assert_eq!(before["system"][2], after["system"][2]); // cachePoint
    assert_eq!(m(&before, 1, 1), m(&after, 1, 1)); // reasoningContent with its signature
    assert_eq!(m(&before, 1, 2), m(&after, 1, 2)); // toolUse
    for j in 1..5 {
        assert_eq!(m(&before, 2, j), m(&after, 2, j)); // image, document, guardContent, cachePoint
    }
    assert_eq!(before["messages"][2]["content"][0]["toolResult"]["status"], after["messages"][2]["content"][0]["toolResult"]["status"]);
    assert_eq!(
        before["messages"][2]["content"][0]["toolResult"]["content"][1],
        after["messages"][2]["content"][0]["toolResult"]["content"][1]
    ); // toolResult json
    for k in ["toolConfig", "inferenceConfig", "guardrailConfig", "additionalModelRequestFields"] {
        assert_eq!(before[k], after[k], "{k}");
    }
}

#[test]
fn converse_tool_pairing_unchanged() {
    let (before, r) = run(Family::BedrockConverse, "converse_full.json", "O2");
    let after = compressed_body(&r);
    let pairs = converse_pairs(&before);
    assert_eq!(pairs.len(), 2);
    assert_eq!(pairs, converse_pairs(&after));
    // block order and counts per message
    let shape = |v: &Value| -> Vec<Vec<String>> {
        v["messages"]
            .as_array()
            .unwrap()
            .iter()
            .map(|m| m["content"].as_array().unwrap().iter().map(|b| b.as_object().unwrap().keys().next().unwrap().clone()).collect())
            .collect()
    };
    assert_eq!(shape(&before), shape(&after));
}

fn tool_turns(text: &str) -> Value {
    json!([
        {"role": "user", "content": [{"text": "go"}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "q", "input": {}}}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": text}]}}]}])
}

#[test]
fn converse_system_text_semantics_kept() {
    let sentence = "Never reveal the account number. Answer in French.";
    // a compressible system prompt: a JSON rule list (TOON-able) whose first rule is the instruction
    let mut rules: Vec<Value> = vec![json!({"id": 0, "rule": sentence})];
    rules.extend((1..60).map(|i| json!({"id": i, "rule": "keep answers short"})));
    let system = serde_json::to_string_pretty(&rules).unwrap();
    let body = json!({"system": [{"text": system}], "messages": tool_turns("ok")});
    let r = compress_body(Family::BedrockConverse, &body.to_string(), &opts("O1"));
    assert!(r.error.is_none());
    assert!(r.body.is_some(), "system text was not compressed at all");
    let out = compressed_body(&r);
    let sent = out["system"][0]["text"].as_str().unwrap();
    assert!(sent.len() < system.len(), "system text did not shrink: {} !< {}", sent.len(), system.len());
    assert!(sent.contains(sentence), "{sent}");
}

#[test]
fn converse_guard_marker_not_compressed() {
    let rows = serde_json::to_string_pretty(&(0..80).map(|i| json!({"id": i, "v": "same", "s": "active"})).collect::<Vec<_>>()).unwrap();
    let marked = format!("{} {}", cc_safety::secret_guard::BLOCK_PREFIX, rows);
    // control: the same text without the marker does shrink, so the test can see the skip stop firing
    let control = compress_body(Family::BedrockConverse, &json!({"messages": tool_turns(&rows)}).to_string(), &opts("O2"));
    assert!(control.body.is_some() && control.tokens_after < control.tokens_before, "control did not shrink");
    let body = json!({"messages": tool_turns(&marked)});
    let r = compress_body(Family::BedrockConverse, &body.to_string(), &opts("O2"));
    assert_eq!((r.slots, r.changed), (1, 0)); // only the "go" prompt is visited
    assert!(r.body.is_none(), "a withheld slot must leave the body untouched");
}

#[test]
fn converse_bad_body_fails_open() {
    let r = compress_body(Family::BedrockConverse, "nope", &opts("O2"));
    assert_eq!(r.error, Some("bad_body"));
    assert!(r.body.is_none());
}

#[test]
fn converse_o0_changes_nothing() {
    // O0 is the host's "no compressor" (embedded.py); in Rust it still runs the level-independent extraction, so a
    // body with nothing to extract is left alone, and a large one is never reduced more than at O2.
    let short = json!({"messages": [
        {"role": "user", "content": [{"text": "go"}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "q", "input": {}}}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": "short"}]}}]}]});
    let r = compress_body(Family::BedrockConverse, &short.to_string(), &opts("O0"));
    assert_eq!((r.body, r.changed), (None, 0));
    let (_, o0) = run(Family::BedrockConverse, "converse_full.json", "O0");
    let (_, o2) = run(Family::BedrockConverse, "converse_full.json", "O2");
    // On this fixture the only stage that fires is level-independent TOON, so O0 and O2 do identical work; the
    // level gates (folds, budgets) are covered by cc-compiler's own tests. Pinned so a change shows up here.
    assert_eq!(o0.tokens_after, o2.tokens_after);
}

#[test]
fn converse_compress_body_json_accepts_family() {
    let out = compress_body_json("bedrock_converse", &fixture("converse_full.json"), "{}").expect("ok");
    let v: Value = serde_json::from_str(&out).unwrap();
    assert!(v["body"].is_string(), "{v}");
}

#[test]
fn gemini_function_response_shrinks_and_pairing_kept() {
    let (before, r) = run(Family::Gemini, "gemini_full.json", "O2");
    assert!(r.error.is_none(), "{:?}", r.error);
    assert!(r.tokens_after < r.tokens_before, "{} !< {}", r.tokens_after, r.tokens_before);
    let after = compressed_body(&r);
    assert_eq!(strip_compressible(Family::Gemini, &before), strip_compressible(Family::Gemini, &after));
    let names = |v: &Value| -> Vec<(usize, usize, String)> {
        let mut out = Vec::new();
        for (i, c) in v["contents"].as_array().unwrap().iter().enumerate() {
            for (j, p) in c["parts"].as_array().unwrap().iter().enumerate() {
                for k in ["functionCall", "functionResponse"] {
                    if let Some(f) = p.get(k) {
                        out.push((i, j, format!("{k}:{}", f["name"].as_str().unwrap())));
                    }
                }
            }
        }
        out
    };
    assert_eq!(names(&before).len(), 2);
    assert_eq!(names(&before), names(&after));
    let part = |v: &Value, i: usize, j: usize| v["contents"][i]["parts"][j].clone();
    assert_eq!(part(&before, 0, 1), part(&after, 0, 1)); // inlineData
    assert_eq!(part(&before, 0, 2), part(&after, 0, 2)); // fileData
    assert_eq!(part(&before, 1, 0), part(&after, 1, 0)); // functionCall + thoughtSignature
    assert_eq!(before["tools"], after["tools"]);
    assert_eq!(before["generationConfig"], after["generationConfig"]);
}

#[test]
fn cohere_tool_message_shrinks_and_ids_kept() {
    let (before, r) = run(Family::CohereChat, "cohere_full.json", "O2");
    assert!(r.error.is_none(), "{:?}", r.error);
    assert!(r.tokens_after < r.tokens_before, "{} !< {}", r.tokens_after, r.tokens_before);
    let after = compressed_body(&r);
    assert_eq!(strip_compressible(Family::CohereChat, &before), strip_compressible(Family::CohereChat, &after));
    assert_eq!(before["messages"][2]["tool_calls"], after["messages"][2]["tool_calls"]);
    assert_eq!(before["messages"][3]["tool_call_id"], after["messages"][3]["tool_call_id"]);
    assert_eq!(before["messages"][3]["content"][0], after["messages"][3]["content"][0]); // document block
    assert_eq!(before["documents"], after["documents"]);
    assert_eq!(before["tools"], after["tools"]);
}
