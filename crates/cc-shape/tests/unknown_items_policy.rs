//! The unknown-items policy (plan 2026-11-12-unknown-items-policy): `refuse` unchanged, `scan_and_forward` scans and
//! forwards unknown text-bearing items, tool-like and oversized items stay refused / withheld.
use cc_shape::path::PathPart;
use cc_shape::reply_ops::unknown_item_replacements;
use cc_shape::responses::{reply_slots, try_slots, unknown_output_items, Refusal};
use cc_shape::unknown_items::{with_scope, Policy};
use cc_shape::{Mode, Source};
use serde_json::{json, Value};

fn codex<R>(f: impl FnOnce() -> R) -> R {
    with_scope(Policy::ScanAndForward, "codex", "codex_cli_rs/0.167.0", f)
}

fn paths(slots: &[cc_shape::Slot]) -> Vec<Vec<PathPart>> {
    slots.iter().map(|s| s.path.clone()).collect()
}

fn request(item: Value) -> Value {
    json!({"model": "m", "input": [{"role": "user", "content": "hi"}, item]})
}

#[test]
fn refuse_is_the_default_and_unchanged() {
    let body = request(json!({"type": "agent_message", "text": "payload"}));
    assert_eq!(try_slots(&body), Err(Refusal::UnknownItem { kind: "agent_message".into() }));
    let reply = json!({"output": [{"type": "agent_message", "text": "payload"}]});
    assert_eq!(unknown_output_items(&reply), vec![(0, "agent_message".to_string())]);
}

#[test]
fn scan_and_forward_scans_every_string_of_an_unknown_text_item() {
    let item = json!({"type": "agent_message", "id": "am_1", "content": [{"kind": "x", "text": "payload"}], "meta": {"note": "n"}});
    let body = request(item.clone());
    let slots = codex(|| try_slots(&body)).expect("forwarded");
    let mine: Vec<_> = slots.iter().filter(|s| s.path.get(1) == Some(&PathPart::Index(1))).collect();
    // every non-empty string leaf of the item, read as tool-result text, scan only
    assert_eq!(mine.len(), 5, "{:?}", paths(&slots));
    assert!(mine.iter().all(|s| s.mode == Mode::ScanOnly && s.source == Source::Tool && s.role == "tool"));
    assert!(mine.iter().any(|s| s.path.ends_with(&[PathPart::Key("text")]) || s.path.iter().any(|p| matches!(p, PathPart::Owned(k) if k == "text"))));
    // never a compression slot
    assert!(cc_shape::compress_slots(cc_shape::Family::OpenaiResponses, &body).iter().all(|s| s.path.get(1) != Some(&PathPart::Index(1))));
}

#[test]
fn tool_like_and_oversized_items_stay_refused() {
    for item in [
        json!({"type": "tool_search_call", "call_id": "c1", "query": "q"}),
        json!({"type": "tool_search_output", "call_id": "c1", "output": "o"}),
        json!({"type": "future_call", "arguments": "{}"}),
        json!({"type": "x", "wrapped": {"tools": []}}),
        json!({"type": "x", "text": "a".repeat(256 * 1024 + 1)}),
    ] {
        let kind = item["type"].as_str().unwrap().to_string();
        assert_eq!(codex(|| try_slots(&request(item.clone()))), Err(Refusal::UnknownItem { kind }), "{item}");
    }
}

#[test]
fn reply_unknown_item_is_delivered_and_scanned_under_scan_and_forward() {
    let reply = json!({"object": "response", "output": [{"type": "agent_message", "text": "payload"}, {"type": "new_call", "call_id": "c"}]});
    let (unknown, slots) = codex(|| (unknown_output_items(&reply), reply_slots(&reply)));
    // the tool-like one is still withheld; the text item is not
    assert_eq!(unknown, vec![(1, "new_call".to_string())]);
    assert!(slots.iter().any(|s| s.path == vec![PathPart::Key("output"), PathPart::Index(0), PathPart::Owned("text".into())]
        || s.path == vec![PathPart::Key("output"), PathPart::Index(0), PathPart::Key("text")]), "{:?}", paths(&slots));
    let swaps = codex(|| unknown_item_replacements(&reply));
    assert_eq!(swaps.len(), 1);
    // refuse mode: both withheld, the text item not scanned
    assert_eq!(unknown_output_items(&reply).len(), 2);
    assert!(reply_slots(&reply).iter().all(|s| s.path.get(1) != Some(&PathPart::Index(0))));
}

#[test]
fn known_types_are_untouched_by_the_policy() {
    let body = request(json!({"type": "function_call", "call_id": "c", "name": "n", "arguments": "{\"a\": \"b\"}"}));
    assert_eq!(try_slots(&body), codex(|| try_slots(&body)));
}
