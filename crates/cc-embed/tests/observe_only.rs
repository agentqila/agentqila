//! Observe-only core: ids, limits, content keys and the content filter.
use cc_embed::observe_only::*;
use serde_json::{json, Map, Value};

#[test]
fn run_uuid_is_stable_and_workspace_scoped() {
    assert_eq!(run_uuid("ws_a", "", "run_1"), run_uuid("ws_a", "", "run_1"));
    assert_ne!(run_uuid("ws_a", "", "run_1"), run_uuid("ws_b", "", "run_1"));
    assert_ne!(run_uuid("ws_a", "otlp", "x"), run_uuid("ws_a", "bedrock", "x"));
    // equals python runtime_api.run_uuid / request_uuid (uuid5 over `ws:<w>/<id>`)
    assert_eq!(run_uuid("ws_a", "", "run_1"), "41094a32-1793-5659-9c6d-d2d447c1b970");
    assert_eq!(request_uuid("ws_a", "", "req_1"), "f22f3fe7-946b-5feb-9cc4-150559e446be");
    assert_eq!(run_uuid("ws_a", "otlp", "abc"), "e67f6a9e-7d5d-5b7e-9f43-65a5d025d93d");
}

#[test]
fn content_keys_are_recognised() {
    for k in [
        "gen_ai.prompt",
        "gen_ai.prompt.0.content",
        "gen_ai.completion",
        "gen_ai.completion.1.content",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "gen_ai.content.prompt",
    ] {
        assert!(is_content_key(k), "{k}");
    }
    for k in ["gen_ai.usage.input_tokens", "gen_ai.request.model", "gen_ai.tool.name", "gen_ai.tool.call.id", "gen_ai.prompts_seen"] {
        assert!(!is_content_key(k), "{k}");
    }
}

#[test]
fn limits_are_the_ruled_constants() {
    assert_eq!((MAX_SPANS, MAX_ATTRS, MAX_BODY), (10_000, 128, 4 * 1024 * 1024));
    assert_eq!(SOURCE_LABEL, "observe_only");
}

fn attrs() -> Map<String, Value> {
    let v = json!({
        "gen_ai.prompt.0.content": "hello SECRET_MARKER_7f3a key sk-abcdefghijklmnopqrstuvwxyz0123456789ABCD",
        "gen_ai.completion.0.content": "SECRET_MARKER_7f3a reply",
        "gen_ai.tool.call.arguments": {"q": "SECRET_MARKER_7f3a"},
        "gen_ai.usage.input_tokens": 12,
        "gen_ai.usage.output_tokens": 7,
        "gen_ai.request.model": "m",
    });
    v.as_object().unwrap().clone()
}

#[test]
fn content_dropped_when_storage_off() {
    let mut a = attrs();
    let n = filter_attrs(&mut a, &ContentPolicy { store_content: false });
    assert_eq!(n, 3);
    assert!(!Value::Object(a.clone()).to_string().contains("SECRET_MARKER_7f3a"));
    assert_eq!(a.len(), 3);
}

#[test]
fn content_kept_only_redacted_when_on() {
    let mut a = attrs();
    let n = filter_attrs(&mut a, &ContentPolicy { store_content: true });
    assert_eq!(n, 0);
    let s = Value::Object(a.clone()).to_string();
    assert!(!s.contains("sk-abcdefghijklmnopqrstuvwxyz"), "{s}");
    assert!(s.contains("hello"), "{s}");
    assert!(s.contains("SECRET_MARKER_7f3a"), "non-secret text is kept: {s}");
}

#[test]
fn numeric_usage_never_touched() {
    for store in [false, true] {
        let mut a = attrs();
        filter_attrs(&mut a, &ContentPolicy { store_content: store });
        assert_eq!(a["gen_ai.usage.input_tokens"], json!(12));
        assert_eq!(a["gen_ai.usage.output_tokens"], json!(7));
        assert_eq!(a["gen_ai.request.model"], json!("m"));
    }
}
