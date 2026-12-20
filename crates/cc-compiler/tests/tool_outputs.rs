//! Tool outputs under per-tool budgets and the grant check (C3 R3 CT25 / CT27): BM25 selection fires at the item's
//! budget, and the ungranted count is per tool slot and fails closed.
//! Test names carry `select` so `cargo test -p cc-compiler select` runs them.

use cc_compiler::budget::Budgets;
use cc_compiler::request::{compress_body, context_facts_json, context_summary, Options};
use cc_shape::Family;
use serde_json::{json, Value};

fn lines(tag: &str, n: usize) -> String {
    const W: [&str; 8] = ["queue", "lease", "shard", "cache", "token", "route", "audit", "batch"];
    (0..n)
        .map(|i| {
            let hit = if i % 25 == 0 { "the worker retry policy changed" } else { "unrelated housekeeping noted" };
            format!("{tag} event {i} {} {} {hit} for {} number {}.
", W[i % 8], W[(i * 3 + 1) % 8], W[(i * 5 + 2) % 8], i * 7919 % 1013)
        })
        .collect()
}

fn body(bash: &str, read: &str) -> Value {
    json!({"model": "m", "messages": [
        {"role": "user", "content": "which worker retry policy changed"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "Read", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": bash},
            {"type": "tool_result", "tool_use_id": "t2", "content": read}]},
    ]})
}

fn results(b: &str) -> Vec<String> {
    let v: Value = serde_json::from_str(b).unwrap();
    v["messages"][2]["content"].as_array().unwrap().iter().map(|c| c["content"].as_str().unwrap().to_string()).collect()
}

fn opts(budgets: Option<&str>) -> Options {
    Options { level: "O1".into(), budgets: budgets.map(Budgets::from_json), ..Options::default() }
}

#[test]
fn select_without_budgets_is_byte_identical_to_the_default_trigger() {
    let (bash, read) = (lines("b", 700), lines("r", 700));
    assert!(cc_hir::estimate_tokens(&bash) > 6000);
    let text = body(&bash, &read).to_string();
    let none = compress_body(Family::Anthropic, &text, &opts(None));
    let empty = compress_body(Family::Anthropic, &text, &opts(Some("{}")));
    assert!(none.changed > 0, "the 6,000-token trigger still selects");
    assert_eq!(none.body, empty.body);
    assert_eq!(none.tokens_after, empty.tokens_after);
}

#[test]
fn select_per_tool_budget_trims_that_tool_only() {
    let (bash, read) = (lines("b", 700), lines("r", 700));
    let tokens = cc_hir::estimate_tokens(&bash);
    assert!(tokens > 9000, "{tokens}");
    let text = body(&bash, &read).to_string();
    // Bash 2,000; every other tool far above its size: only Bash is selected
    let r = compress_body(Family::Anthropic, &text, &opts(Some(r#"{"tool": {"*": 200000, "Bash": 2000}}"#)));
    let out = results(r.body.as_deref().expect("changed"));
    assert!(out[0] != bash);
    let t = cc_hir::estimate_tokens(&out[0]);
    assert!(t <= 2000, "bash result is {t} tokens"); // round 3: the rendered text never exceeds the budget
    assert_eq!(out[1], read, "Read is unaffected");
    assert_eq!(r.budget_hits, 1);
    // the default trigger keeps far more of the same output (the budget, not the 6,000, decided)
    let d = compress_body(Family::Anthropic, &text, &opts(None));
    assert!(cc_hir::estimate_tokens(&results(d.body.as_deref().unwrap())[0]) > 4000);
}

fn mixed() -> Value {
    json!({"model": "m", "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "Read", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "one"},
            {"type": "tool_result", "tool_use_id": "t1", "content": "two"},
            {"type": "tool_result", "tool_use_id": "t2", "content": "three"},
            {"type": "tool_result", "tool_use_id": "t9", "content": "four"},
            {"type": "text", "text": "more"}]},
    ]})
}

#[test]
fn select_ungranted_counts_once_per_tool_slot_and_fails_closed() {
    let b = mixed();
    let w = |v: &[&str]| Some(v.iter().map(|s| s.to_string()).collect::<Vec<_>>());
    // no gate in force: nothing is ungranted
    assert_eq!(context_summary(Family::Anthropic, &b, None).ungranted, 0);
    // a gate that withholds Bash: its two slots, plus the slot whose tool cannot be resolved (t9)
    let s = context_summary(Family::Anthropic, &b, w(&["Bash"]).as_deref());
    assert_eq!(s.ungranted, 3);
    assert_eq!(s.ungranted_tools.get("Bash"), Some(&2));
    assert_eq!(s.ungranted_tools.get("-"), Some(&1));
    assert!(!s.ungranted_tools.contains_key("Read"));
    // a gate that withholds nothing: only the unresolved slot
    assert_eq!(context_summary(Family::Anthropic, &b, w(&[]).as_deref()).ungranted, 1);
    // the kinds count every visited slot
    assert_eq!(s.kinds.values().map(|k| k.items).sum::<u64>(), 6);
    // through the JSON the hosts use
    let j: Value = serde_json::from_str(&context_facts_json("anthropic", &b.to_string(), r#"["Bash"]"#).unwrap()).unwrap();
    assert_eq!(j["tool_outputs_ungranted"], 3);
    assert_eq!(j["ungranted_tools"]["Bash"], 2);
    let j: Value = serde_json::from_str(&context_facts_json("anthropic", &b.to_string(), "").unwrap()).unwrap();
    assert_eq!(j["tool_outputs_ungranted"], 0);
    assert_eq!(context_facts_json("anthropic", &b.to_string(), "{}"), Err("bad_withheld"));
}

#[test]
fn select_ungranted_reads_the_openai_tool_calls_too() {
    let b = json!({"model": "m", "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "out"},
        {"role": "tool", "tool_call_id": "c2", "content": "orphan"}]});
    let s = context_summary(Family::OpenaiChat, &b, Some(&["Bash".to_string()]));
    assert_eq!(s.ungranted, 2);
    assert_eq!(context_summary(Family::OpenaiChat, &b, Some(&[])).ungranted, 1);
}

