//! Replays the shared `human_turn` cases (python/tests/fixtures/human_turn_cases.json; the Python binding reads the
//! same file in python/tests/test_human_turn.py).

use cc_runs::text::human_turn;
use cc_runs::view::RequestView;
use serde_json::{json, Value};

#[test]
fn shared_human_turn_cases() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../python/tests/fixtures/human_turn_cases.json");
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    for case in doc["cases"].as_array().unwrap() {
        let view = RequestView::from_json(&[], &json!({ "messages": case["messages"] }));
        let got = match human_turn(&view.messages) {
            Some((i, t)) => json!([i, t]),
            None => Value::Null,
        };
        assert_eq!(got, case["expect"], "{}", case["name"]);
    }
}
