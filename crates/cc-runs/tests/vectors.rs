//! Replays the `helpers` golden vectors recorded from the Python run tracker.

use cc_runs::ids::{canonical_uuid, child_run_id, conversation_key, fallback_run_id, session_id};
use cc_runs::redact::redact_secrets;
use cc_runs::text::{agent_label, prompt_key, strip_reminders};
use cc_runs::view::{MessageView, RequestView};
use serde_json::{json, Value};
use std::collections::BTreeMap;

fn s(v: &Value) -> Option<&str> {
    v.as_str()
}

fn run(fn_name: &str, a: &Value) -> Value {
    let view = |msgs: &Value| RequestView::from_json(&[], &json!({ "messages": msgs }));
    match fn_name {
        "strip_reminders" => json!(s(&a["text"]).map(strip_reminders).unwrap_or_default()),
        "message_texts" => json!(MessageView::from_json(&a["msg"]).stripped_texts()),
        "is_user_text" => json!(MessageView::from_json(&a["msg"]).is_user_text()),
        "title_of" => json!(MessageView::from_json(&a["msg"]).title()),
        "chat_length" => json!(view(&a["messages"]).chat_length()),
        "last_chat_message" => json!(view(&a["messages"]).last_chat_index()),
        "prompt_key" => json!(prompt_key(s(&a["text"]).unwrap())),
        "canonical_uuid" => json!(s(&a["value"]).and_then(canonical_uuid)),
        "session_id_from_request" => {
            let headers: Vec<(String, String)> = a["headers"]
                .as_array()
                .unwrap()
                .iter()
                .map(|h| (h[0].as_str().unwrap().to_string(), h[1].as_str().unwrap().to_string()))
                .collect();
            let v = RequestView::from_json(&headers, &a["data"]);
            json!(session_id(v.session_header.as_deref(), v.user_id.as_deref()))
        }
        "fallback_run_id" => json!(fallback_run_id(s(&a["conv_key"]).unwrap())),
        "child_run_id" => {
            json!(child_run_id(s(&a["parent_run_id"]).unwrap(), s(&a["tool_use_id"]).unwrap()))
        }
        "agent_label" => {
            let (n, k) = agent_label(s(&a["inp"]["description"]), s(&a["inp"]["subagent_type"]));
            json!([n, k])
        }
        "redact_secrets" => json!(redact_secrets(s(&a["text"]).unwrap())),
        "conv_key" => {
            // messages[0].content ("" when messages is not a list or its first item is not an object)
            let first = a["messages"].as_array().and_then(|m| m.first()).and_then(Value::as_object);
            let content = first.map(|o| o.get("content").cloned().unwrap_or_else(|| json!("")));
            json!(conversation_key(&content.unwrap_or_else(|| json!(""))))
        }
        other => panic!("unknown fn {other}"),
    }
}

#[test]
fn helper_vectors() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../python/tests/fixtures/run_identity_vectors.json");
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut counts: BTreeMap<String, (usize, usize)> = BTreeMap::new();
    let mut failures = vec![];
    for v in doc["helpers"].as_array().unwrap() {
        let f = v["fn"].as_str().unwrap();
        let got = run(f, &v["args"]);
        let e = counts.entry(f.to_string()).or_default();
        e.1 += 1;
        if got == v["out"] {
            e.0 += 1;
        } else {
            failures.push(format!("{f} args={} expected={} got={got}", v["args"], v["out"]));
        }
    }
    for (f, (ok, n)) in &counts {
        println!("{f}: {ok}/{n}");
    }
    assert!(failures.is_empty(), "{} failures:\n{}", failures.len(), failures.join("\n"));
}
