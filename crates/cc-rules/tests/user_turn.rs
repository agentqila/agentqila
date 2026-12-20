//! The shared trailing user turn walk (host::trailing_user_turn), used by the guard host and cc-telemetry.
use cc_rules::host::{trailing_tool_results, trailing_user_turn};
use serde_json::{json, Value};

fn id(m: &Value) -> String {
    m["id"].as_str().unwrap_or("").to_string()
}

fn turn(msgs: &Value, skip: bool) -> (Vec<String>, Option<String>) {
    let t = trailing_user_turn(&msgs, skip);
    (t.messages.iter().map(|m| id(m)).collect(), t.prev_assistant.map(id))
}

#[test]
fn the_trailing_user_messages_and_the_assistant_before_them() {
    let msgs = json!([{"role": "user", "id": "u0"}, {"role": "assistant", "id": "a1"}, {"role": "user", "id": "u2"},
                      {"role": "user", "id": "u3"}]);
    for skip in [false, true] {
        assert_eq!(turn(&msgs, skip), (vec!["u2".into(), "u3".into()], Some("a1".into())));
    }
}

#[test]
fn a_trailing_system_message_is_skipped_only_when_asked() {
    let msgs = json!([{"role": "assistant", "id": "a0"}, {"role": "user", "id": "u1"}, {"role": "system", "id": "s2"},
                      {"id": "x3"}, 7]);
    assert_eq!(turn(&msgs, true), (vec!["u1".into()], Some("a0".into())));
    assert_eq!(turn(&msgs, false), (vec![], None));
}

#[test]
fn prev_assistant_is_none_at_the_start_or_after_a_non_assistant() {
    assert_eq!(turn(&json!([{"role": "user", "id": "u0"}]), true), (vec!["u0".into()], None));
    let msgs = json!([{"role": "assistant", "id": "a0"}, {"role": "tool", "id": "t1"}, {"role": "user", "id": "u2"}]);
    assert_eq!(turn(&msgs, true), (vec!["u2".into()], None));
    let msgs = json!([{"role": "assistant", "id": "a0"}, {"role": 5, "id": "n1"}, {"role": "user", "id": "u2"}]);
    assert_eq!(turn(&msgs, false), (vec!["u2".into()], None));
}

#[test]
fn an_all_system_tail_or_a_trailing_assistant_gives_an_empty_turn() {
    let msgs = json!([{"role": "system", "id": "s0"}, {"role": "system", "id": "s1"}]);
    assert_eq!(turn(&msgs, true), (vec![], None));
    assert_eq!(turn(&msgs, false), (vec![], None));
    let msgs = json!([{"role": "user", "id": "u0"}, {"role": "assistant", "id": "a1"}, {"role": "system", "id": "s2"}]);
    assert_eq!(turn(&msgs, true), (vec![], Some("a1".into())));
    assert_eq!(turn(&json!([]), true), (vec![], None));
    for bad in [json!(null), json!("x"), json!({"role": "user"}), json!(3)] {
        assert_eq!(turn(&bad, true), (vec![], None));
    }
}

#[test]
fn trailing_tool_results_reads_the_unskipped_turn() {
    let body = json!({"messages": [
        {"role": "assistant", "content": []},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "is_error": true},
                                     {"type": "tool_result", "tool_use_id": 5}, {"type": "tool_result", "is_error": "yes"}]}]});
    assert_eq!(trailing_tool_results(&body), [("a".to_string(), true), ("5".to_string(), false), (String::new(), false)]);
    let mut b = body.clone();
    b["messages"].as_array_mut().unwrap().push(json!({"role": "system", "content": "s"}));
    assert!(trailing_tool_results(&b).is_empty());
}
