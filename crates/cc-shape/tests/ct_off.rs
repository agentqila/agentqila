//! The test-only honesty switch (C3 R3 Task 16, M10). Its own test binary: it sets an environment variable.
//!
//! - Without the `ct-off` feature the switch is a constant `false`, whatever the environment says (a production
//!   build cannot turn it on) and the slot lists are the full lists.
//! - With the feature (`cargo test -p cc-shape --features ct-off`) and `CC_CT_OFF=1` the slot lists are the
//!   pre-slice lists: no scan-only places for Anthropic; for OpenAI only the last user message, scanned and never
//!   compressed.
use cc_shape::{compress_slots, scan_only_slots, slots, Family};
use serde_json::json;

fn anthropic() -> serde_json::Value {
    json!({
        "system": [{"type": "text", "text": "be brief"}],
        "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "a b"}]}]},
        ]
    })
}

fn openai() -> serde_json::Value {
    json!({"messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "run", "arguments": "{\"cmd\":\"ls\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "output"},
        {"role": "user", "content": "last question"},
    ]})
}

#[test]
fn the_switch_only_works_in_a_build_with_the_feature() {
    std::env::set_var("CC_CT_OFF", "1");
    if !cfg!(feature = "ct-off") {
        assert!(!cc_shape::ct_off(), "a build without the feature ignores the environment");
        assert_eq!(scan_only_slots(Family::Anthropic, &anthropic()).len(), 3, "list system, tool_result item, tool_use input");
        assert_eq!(slots(Family::OpenaiChat, &openai()).len(), 5);
        return;
    }
    assert!(cc_shape::ct_off());
    // Anthropic: the compression loop's places are unchanged, the scan-only places are gone
    assert!(scan_only_slots(Family::Anthropic, &anthropic()).is_empty());
    assert_eq!(compress_slots(Family::Anthropic, &anthropic()).len(), 1);
    // OpenAI: the last user message, scanned only
    let s = slots(Family::OpenaiChat, &openai());
    assert_eq!(s.len(), 1);
    assert_eq!(s[0].role, "user");
    assert!(compress_slots(Family::OpenaiChat, &openai()).is_empty());
    std::env::set_var("CC_CT_OFF", "0");
    assert!(!cc_shape::ct_off(), "only CC_CT_OFF=1 turns it on");
    assert_eq!(slots(Family::OpenaiChat, &openai()).len(), 5);
}

