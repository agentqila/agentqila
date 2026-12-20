//! Context kinds, budgets and the facts they produce (C3 R3 CT23, CT25, CT28, CT29).
//!
//! `tests/data/determinism_kinds.json` records, for every item of the determinism corpus that existed before the
//! kinds, what `detect_content_type` answered then. The passes switch on that value, so it must never change; the
//! kind (`content_type::kind`) may differ only where the item is a diff, a table or a document, and the file lists
//! those items. Regenerate after an intended corpus change (never to hide a moved item):
//!     CC_UPDATE_KINDS_SNAPSHOT=1 cargo test -p cc-compiler --test kinds

use cc_compiler::budget::Budgets;
use cc_compiler::content_type::{detect_content_type, kind, KINDS};
use cc_compiler::process::{compat_for, process_uncached, ProcessRequest};
use cc_compiler::request::{compress_body, compress_body_json, Options};
use cc_shape::Family;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::PathBuf;

const UPDATE_ENV: &str = "CC_UPDATE_KINDS_SNAPSHOT";
/// The items `scripts/gen_determinism_corpus.py` appends for the new kinds, and what each must be.
const NEW_ITEMS: [&str; 13] =
    ["diff", "diff", "document", "document", "table", "table", "table", "yaml", "code", "text", "diff", "document", "table"];

fn data(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("data").join(name)
}

fn corpus() -> Vec<(String, String)> {
    let raw = std::fs::read_to_string(data("determinism_corpus.json")).expect("corpus");
    let c: Value = serde_json::from_str(&raw).expect("corpus json");
    let texts = c["texts"].as_object().expect("texts");
    c["items"]
        .as_array()
        .expect("items")
        .iter()
        .map(|it| (it["id"].as_str().unwrap().to_string(), texts[it["text"].as_str().unwrap()].as_str().unwrap().to_string()))
        .collect()
}

fn snapshot_of(items: &[(String, String)]) -> Value {
    let mut detect = BTreeMap::new();
    let mut moved = BTreeMap::new();
    for (id, text) in items {
        detect.insert(id.clone(), detect_content_type(text));
        if kind(text) != detect_content_type(text) {
            moved.insert(id.clone(), kind(text));
        }
    }
    json!({"detect": detect, "moved_to_new_kind": moved})
}

#[test]
fn old_items_keep_their_content_type() {
    let items = corpus();
    let old = &items[..items.len() - NEW_ITEMS.len()];
    let path = data("determinism_kinds.json");
    if std::env::var(UPDATE_ENV).is_ok() {
        let mut text = serde_json::to_string_pretty(&snapshot_of(old)).unwrap();
        text.push('\n');
        std::fs::write(&path, text).unwrap();
    }
    let snap: Value = serde_json::from_str(&std::fs::read_to_string(&path).expect("snapshot")).expect("snapshot json");
    let detect = snap["detect"].as_object().unwrap();
    assert_eq!(detect.len(), old.len(), "the snapshot and the corpus list different items");
    for (id, text) in old {
        assert_eq!(detect[id].as_str(), Some(detect_content_type(text)), "{id}: detect_content_type moved");
    }
    // The kind differs only where the item is a diff, a table or a document, and the snapshot names those items.
    let moved = snap["moved_to_new_kind"].as_object().unwrap();
    let actual = snapshot_of(old);
    assert_eq!(actual["moved_to_new_kind"].as_object().unwrap(), moved, "the items that moved to a new kind changed");
    for (id, k) in moved {
        assert!(matches!(k.as_str(), Some("diff" | "table" | "document")), "{id}: moved to {k}");
    }
}

#[test]
fn new_items_classify_as_intended() {
    let items = corpus();
    let new = &items[items.len() - NEW_ITEMS.len()..];
    for ((id, text), want) in new.iter().zip(NEW_ITEMS) {
        assert_eq!(kind(text), want, "{id}");
    }
}

#[test]
fn near_misses_are_not_new_kinds() {
    // YAML front matter
    assert_eq!(kind("---\ntitle: A note\ntags: [a, b]\n---\n# One\n# Two\n# Three\n"), "yaml");
    // a code file that mentions hunk headers
    let code = "def patch(t):\n    m = '@@ -1,2 +1,2 @@'\n    return t.replace(m, '')\n\nclass Hunk:\n    pass\n";
    assert_eq!(kind(code), "code");
    // a two-column key / value list, however long
    let kv: String = (0..12).map(|i| format!("key{i},{i}\n")).collect();
    assert_ne!(kind(&kv), "table");
    let eq: String = (0..12).map(|i| format!("key{i}={i}\n")).collect();
    assert_ne!(kind(&eq), "table");
    // a header pair without a hunk is not a diff; fewer than 5 rows is not a table
    assert_ne!(kind("--- a/x\n+++ b/x\nsome text\n"), "diff");
    assert_ne!(kind("a,b,c\n1,2,3\n4,5,6\n"), "table");
    // two headings of a short note are not a document; headings inside a fence do not count
    assert_ne!(kind("# One\ntext\n## Two\ntext\n"), "document");
    assert_ne!(kind("intro\n```\n# a\n# b\n# c\n```\n"), "document");
    // JSON keeps its place; real diffs and pipe tables are found
    assert_eq!(kind("[1,2,3]\n[1,2,3]\n[1,2,3]\n[1,2,3]\n[1,2,3]\n"), "json");
    assert_eq!(kind("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"), "diff");
    assert_eq!(kind("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n| 5 | 6 |\n"), "table");
}

#[test]
fn kinds_are_unique_and_agree_with_the_rule_catalogue() {
    let mut sorted = KINDS.to_vec();
    sorted.sort_unstable();
    sorted.dedup();
    assert_eq!(sorted.len(), KINDS.len());
    assert_eq!(cc_rules::catalogue::CONTEXT_KINDS, KINDS);
    for k in KINDS {
        for m in [format!("request.context_items_{k}"), format!("request.context_tokens_{k}")] {
            assert!(cc_rules::catalogue::metric(&m).is_some(), "{m}");
        }
    }
}

#[test]
fn budget_hit_and_the_select_trigger_follow_the_budgets() {
    let big: String = (0..600).map(|i| format!("src/m{i}.rs:{i}: the worker retry policy changed for replica {i}.\n")).collect();
    let tokens = cc_hir::estimate_tokens(&big);
    assert!(tokens > 6000, "{tokens}");
    let mut req = ProcessRequest::new(&big, "tool", "Grep");
    req.level = "O1"; // selection without the type folds (the level contract, docs/compression.md)
    req.task = Some("which worker retry policy changed");
    let default = process_uncached(&req);
    assert_eq!(default.budget_tokens, Some(6000));
    assert!(default.budget_hit && default.select_applied);

    let raised = Budgets::from_json(r#"{"tool": {"*": 200000}}"#);
    let off = Budgets::from_json(r#"{"tool": {"Grep": null}}"#);
    let named = Budgets::from_json(r#"{"tool": {"*": 200000, "Grep": 3000}}"#);
    let run = |b: &Budgets| {
        let mut r = req;
        r.budgets = Some(b);
        process_uncached(&r)
    };
    let r = run(&raised);
    assert_eq!((r.budget_tokens, r.budget_hit, r.select_applied), (Some(200_000), false, false));
    assert_eq!(r.output, big);
    let r = run(&off);
    assert_eq!((r.budget_tokens, r.budget_hit, r.select_applied), (None, false, false));
    let r = run(&named);
    assert_eq!((r.budget_tokens, r.budget_hit, r.select_applied), (Some(3000), true, true));
    // the same inputs always give the same bytes
    assert_eq!(run(&named).output, run(&named).output);
}

#[test]
fn compress_body_reports_kind_facts_and_takes_budgets() {
    let table: String = (0..700).map(|i| format!("{i},name{i},{},{}\n", i * 3, i % 7)).collect();
    let body = json!({"model": "m", "messages": [
        {"role": "user", "content": "look at the output"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": table}]},
    ]})
    .to_string();
    let o = Options { level: "O0".into(), ..Options::default() };
    let r = compress_body(Family::Anthropic, &body, &o);
    assert_eq!(r.kinds["table"].items, 1, "{:?}", r.kinds);
    assert!(r.kinds["table"].tokens > 2000, "{:?}", r.kinds);
    assert_eq!(r.budget_hits, 1);
    let o2 = Options { budgets: Some(Budgets::from_json(r#"{"tool": {"*": 200000}}"#)), ..o };
    assert_eq!(compress_body(Family::Anthropic, &body, &o2).budget_hits, 0);
    // through the JSON the bindings use: the same answers
    let call = |opts: &str| -> Value {
        serde_json::from_str(&compress_body_json("anthropic", &body, opts).unwrap()).unwrap()
    };
    let j = call(r#"{"level":"O0","budgets":{"tool":{"*":200000}}}"#);
    assert_eq!(j["budget_hits"], 0);
    assert_eq!(j["kinds"]["table"]["items"], 1);
    assert_eq!(call(r#"{"level":"O0"}"#)["budget_hits"], 1);
}

#[test]
fn the_compat_fingerprint_is_stable_and_follows_the_gate() {
    let gate = cc_middleend::GainGate::default();
    let c = compat_for(gate);
    assert_eq!(compat_for(gate), c);
    let other = cc_middleend::GainGate { enabled: !gate.enabled, ..gate };
    assert_ne!(compat_for(other), c);
}

#[test]
fn compress_body_reports_per_stage_facts_content_free() {
    let rows: Vec<String> = (0..300).map(|i| format!("{{\"id\": {i}, \"name\": \"canary-{i}\", \"ok\": true}}")).collect();
    let json_blob = format!("{{\"rows\": [{}]}}", rows.join(", "));
    let body = json!({"model": "m", "messages": [
        {"role": "user", "content": "please summarise"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": json_blob}]},
    ]})
    .to_string();
    let o = Options { level: "O2".into(), ..Options::default() };
    let r = compress_body(Family::Anthropic, &body, &o);
    for s in cc_compiler::request::STAGES {
        assert!(r.stages.contains_key(s), "stage {s} missing: {:?}", r.stages);
        assert_eq!(r.stages[s].items as usize, r.slots, "{s}");
    }
    let toon = &r.stages["json_toon"];
    assert_eq!(toon.action, "applied", "{:?}", r.stages);
    assert!(toon.applied == 1 && toon.tokens_before > toon.tokens_after, "{toon:?}");
    // a tool output is never rewritten by the dictionary
    assert_eq!(r.stages["dictionary"].action, "skipped");
    // through the JSON the bindings use: numbers and fixed words only, no content
    let text = compress_body_json("anthropic", &body, r#"{"level":"O2"}"#).unwrap();
    let j: Value = serde_json::from_str(&text).unwrap();
    assert_eq!(j["stages"]["json_toon"]["applied"], 1);
    assert!(!j["stages"].to_string().contains("canary"));
}
