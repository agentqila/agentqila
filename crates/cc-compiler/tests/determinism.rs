//! Cross-process determinism of `process_uncached` and the pipeline revision (C3 R3 cache recovery, CR7 / CR8).
//!
//! A restarted proxy recompiles each resent item with the parameters it was first compiled with and must send the
//! same bytes, so an item's output may depend only on its input and parameters: never on hash seeds, iteration
//! order, time or thread count. Each `cargo test` run is a fresh process (fresh `RandomState` keys), and the
//! committed golden was written by another one, so equal digests here are equal output across processes.
//!
//! The golden also guards `PIPELINE_REVISION`: an intended output change regenerates the golden **and** bumps the
//! revision (the checkpoint's compat fingerprint includes it, so pins made by the old pipeline are discarded).
//!
//! Regenerate after an intended change (and bump `PIPELINE_REVISION` in `src/process.rs` first):
//!     CC_UPDATE_DETERMINISM_GOLDEN=1 cargo test -p cc-compiler --test determinism
//! The corpus comes from `scripts/gen_determinism_corpus.py`.

use cc_compiler::process::{process_uncached, ProcessOutput, ProcessRequest, PIPELINE_REVISION};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::PathBuf;

const UPDATE_ENV: &str = "CC_UPDATE_DETERMINISM_GOLDEN";

fn data(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("data").join(name)
}

fn load(name: &str) -> Value {
    let raw = std::fs::read_to_string(data(name)).unwrap_or_else(|e| panic!("read tests/data/{name}: {e}"));
    serde_json::from_str(&raw).unwrap_or_else(|e| panic!("parse tests/data/{name}: {e}"))
}

/// One corpus item: its id, parameters (as in the corpus file) and text.
struct Item {
    id: String,
    params: Value,
    text: String,
}

fn corpus() -> Vec<Item> {
    let corpus = load("determinism_corpus.json");
    let texts = corpus["texts"].as_object().expect("texts");
    corpus["items"]
        .as_array()
        .expect("items")
        .iter()
        .map(|it| Item {
            id: it["id"].as_str().expect("id").to_string(),
            params: it["params"].clone(),
            text: texts[it["text"].as_str().expect("text")].as_str().expect("text value").to_string(),
        })
        .collect()
}

fn run(item: &Item) -> ProcessOutput {
    let p = &item.params;
    let s = |k: &str| p[k].as_str().unwrap_or_else(|| panic!("{}: param {k}", item.id));
    let b = |k: &str| p[k].as_bool().unwrap_or_else(|| panic!("{}: param {k}", item.id));
    let req = ProcessRequest {
        text: &item.text,
        source_type: s("source_type"),
        source_name: s("source_name"),
        level: s("level"),
        dict_compress_enabled: b("dict_compress_enabled"),
        shorthand_enabled: b("shorthand_enabled"),
        safety_enabled: b("safety_enabled"),
        model: s("model"),
        redact_pii: b("redact_pii"),
        task: p["task"].as_str(),
        reuse_scope: None,
        budgets: None,
    };
    process_uncached(&req)
}

fn digest(output: &str) -> String {
    blake3::hash(output.as_bytes()).to_hex().to_string()
}

/// The golden file: one item per line, so a diff shows which outputs changed.
fn render_golden(revision: u32, items: &[(String, Value, String)]) -> String {
    let mut out = format!("{{\n \"pipeline_revision\": {revision},\n \"items\": [\n");
    for (i, (id, params, d)) in items.iter().enumerate() {
        let line = json!({"id": id, "params": params, "output_blake3": d});
        out.push_str("  ");
        out.push_str(&line.to_string());
        out.push_str(if i + 1 < items.len() { ",\n" } else { "\n" });
    }
    out.push_str(" ]\n}\n");
    out
}

/// Compare the current digests with the golden. `actual`: id -> (params, digest), in corpus order.
fn check(golden: &Value, revision: u32, actual: &[(String, Value, String)]) -> Result<(), String> {
    let regen = format!("{UPDATE_ENV}=1 cargo test -p cc-compiler --test determinism");
    let golden_revision = golden["pipeline_revision"].as_u64().ok_or("golden: no pipeline_revision")? as u32;
    let expected: BTreeMap<&str, (&Value, &str)> = golden["items"]
        .as_array()
        .ok_or("golden: no items")?
        .iter()
        .map(|it| {
            (it["id"].as_str().unwrap_or(""), (&it["params"], it["output_blake3"].as_str().unwrap_or("")))
        })
        .collect();
    if expected.len() != actual.len() || actual.iter().any(|(id, p, _)| expected.get(id.as_str()).map(|e| e.0) != Some(p)) {
        return Err(format!(
            "the corpus and the golden list different items or parameters: the corpus was regenerated without the \
             golden. Regenerate the golden with {regen}"
        ));
    }
    let changed: Vec<&str> = actual
        .iter()
        .filter(|(id, _, d)| expected[id.as_str()].1 != d)
        .map(|(id, _, _)| id.as_str())
        .collect();
    if !changed.is_empty() {
        let shown = changed.iter().take(12).copied().collect::<Vec<_>>().join(", ");
        if golden_revision == revision {
            return Err(format!(
                "{} of {} outputs changed but PIPELINE_REVISION is still {revision} (first: {shown}). An output \
                 change without a revision bump would let a restarted proxy accept checkpoint pins made by the old \
                 pipeline (CR7). If the change is intended, bump PIPELINE_REVISION in crates/cc-compiler/src/process.rs \
                 and regenerate the golden with {regen}. If it is not, a pass changed behaviour or depends on hash \
                 order, time or thread count.",
                changed.len(),
                actual.len()
            ));
        }
        return Err(format!(
            "{} outputs differ from the golden (first: {shown}) and PIPELINE_REVISION is {revision} while the golden \
             is for {golden_revision}: regenerate the golden with {regen}",
            changed.len()
        ));
    }
    if golden_revision != revision {
        return Err(format!(
            "the golden is for pipeline revision {golden_revision} but PIPELINE_REVISION is {revision}: regenerate \
             the golden with {regen}"
        ));
    }
    Ok(())
}

#[test]
fn every_output_matches_the_golden_at_this_pipeline_revision() {
    let items = corpus();
    assert!(items.len() >= 300, "the corpus has {} items, at least 300 are required", items.len());
    let outputs: Vec<ProcessOutput> = items.iter().map(run).collect();
    let actual: Vec<(String, Value, String)> = items
        .iter()
        .zip(&outputs)
        .map(|(it, out)| (it.id.clone(), it.params.clone(), digest(&out.output)))
        .collect();

    if std::env::var_os(UPDATE_ENV).is_some_and(|v| v == "1") {
        std::fs::write(data("determinism_golden.json"), render_golden(PIPELINE_REVISION, &actual))
            .expect("write the golden");
        eprintln!("wrote tests/data/determinism_golden.json at pipeline revision {PIPELINE_REVISION}");
        return;
    }
    if let Err(message) = check(&load("determinism_golden.json"), PIPELINE_REVISION, &actual) {
        panic!("{message}");
    }

    // The corpus exercises what it claims to (a determinism check over pass-through output proves little).
    let count = |f: &dyn Fn(&ProcessOutput) -> bool| outputs.iter().filter(|o| f(o)).count();
    let mut coverage = vec![
        // 8 since revision 9: the corpus's O0 tool items are lossless only by the level contract (docs/compression.md).
        ("BM25 selection of oversized tool output", count(&|o| o.select_applied), 8),
        ("PII redaction", count(&|o| o.pii_redacted), 10),
        ("dictionary", count(&|o| o.tokens_saved_by_dict > 0), 10),
        ("shorthand", count(&|o| o.tokens_saved_by_shorthand > 0), 5),
    ];
    for kind in ["toon", "html_extract", "log_collapse"] {
        coverage.push((kind, count(&|o| o.extract_applied == kind), 3));
    }
    for (level, label) in [("O1", "compile saves at O1"), ("O2", "compile saves at O2"), ("O3", "compile saves at O3")] {
        let method = format!("rust_{level}");
        coverage.push((label, count(&|o| o.compile_method == method && o.tokens_saved_by_compile > 0), 3));
    }
    let short: Vec<_> = coverage.iter().filter(|(_, n, min)| n < min).collect();
    assert!(short.is_empty(), "the corpus no longer covers (name, items, needed): {short:?}; all: {coverage:?}");
}

/// Revision 7 (no-op compression is byte-identical) returns the original text for an item the pipeline gained no
/// token on, so it may only change an item that saved nothing, and the new output is the input itself.
/// `determinism_golden_rev6.json` is the golden of the revision before it.
#[test]
fn revision_7_changed_only_items_that_saved_nothing() {
    let prev = load("determinism_golden_rev6.json");
    assert_eq!(prev["pipeline_revision"], 6);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut moved = 0;
    let later = moved_after(7);
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(out.output == item.text, "{} changed at revision 7 but is not its own input", item.id);
            assert!(!out.pii_redacted, "{}: a redaction must never be reverted", item.id);
            assert_eq!(out.tokens_saved, 0, "{}: an item that saved tokens must keep its result", item.id);
            moved += 1;
        }
    }
    eprintln!("reverted to input at revision 7: {moved}");
}

/// Items moved by a revision after `rev` (rev >= 7): those whose output now differs from a later revision's golden
/// `determinism_golden_rev{m}.json` (m from max(rev, 7) up to the revision before this one). Each revision's own test
/// checks what it moved against the golden before it; a later revision that moves the same item again owns that change,
/// so the earlier test skips it.
fn moved_after(rev: u32) -> std::collections::BTreeSet<String> {
    let mut moved = std::collections::BTreeSet::new();
    let items = corpus();
    for m in rev.max(7)..PIPELINE_REVISION {
        let name = format!("determinism_golden_rev{m}.json");
        if !data(&name).exists() {
            continue;
        }
        let g = load(&name);
        let at: BTreeMap<&str, &str> = g["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
            .collect();
        for item in &items {
            if at.get(item.id.as_str()).is_some_and(|d| *d != digest(&run(item).output)) {
                moved.insert(item.id.clone());
            }
        }
    }
    moved
}

/// Revision 8 (compression diagnosis 2026-12-14, ruling B(i)): BM25 selection keeps error lines, their stack frames,
/// warnings and the first and last unit ahead of filler, and log-like text is selected by line. It may only change
/// an over-budget tool output that selection cut. `determinism_golden_rev7.json` is the golden before it.
#[test]
fn revision_8_changed_only_selected_tool_output() {
    let prev = load("determinism_golden_rev7.json");
    assert_eq!(prev["pipeline_revision"], 7);
    let later = moved_after(8);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut moved = Vec::new();
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(
                out.select_applied && out.budget_hit && item.params["source_type"] == "tool",
                "{} changed at revision 8 but is not a selected over-budget tool output",
                item.id
            );
            moved.push(item.id);
        }
    }
    // Every item revision 8 moved is moved again by revision 10, so the live check above skips them all; the goldens
    // still prove revision 8 moved something, and only tool items that had a task.
    let rev8 = load("determinism_golden_rev8.json");
    let after: BTreeMap<&str, &str> = rev8["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let corpus_items = corpus();
    let by_id: BTreeMap<&str, &Value> = corpus_items.iter().map(|it| (it.id.as_str(), &it.params)).collect();
    let golden_moved: Vec<&str> = before.iter().filter(|(id, d)| after.get(*id) != Some(*d)).map(|(id, _)| *id).collect();
    assert!(!golden_moved.is_empty(), "revision 8 is expected to change selected tool output");
    for id in golden_moved {
        let p = by_id[id];
        assert!(p["source_type"] == "tool" && p["task"].as_str().is_some_and(|t| !t.is_empty()), "{id} is not a tool item with a task");
    }
    eprintln!("moved at revision 8: {moved:?}");
}

/// Revision 9 (diagnosis 2026-12-14, ruling B(ii)): the level contract for tool output (O0 lossless only, O1 the
/// budget cut without type folds, O3 half the budget). It may only change a tool or agent item at O0, O1 or O3; the default O2 is
/// untouched. `determinism_golden_rev8.json` is the golden before it.
#[test]
fn revision_9_changed_only_tool_output_off_the_default_level() {
    let prev = load("determinism_golden_rev8.json");
    assert_eq!(prev["pipeline_revision"], 8);
    let later = moved_after(9);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut moved = Vec::new();
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            let p = &item.params;
            assert!(
                matches!(p["source_type"].as_str(), Some("tool" | "agent")) && p["level"] != "O2",
                "{} changed at revision 9 but is not tool output off the default level ({p})",
                item.id
            );
            moved.push(item.id);
        }
    }
    eprintln!("moved at revision 9: {moved:?}");
}

/// Revision 10 (diagnosis 2026-12-14, fix round 1): the error signal is whole words only (no `error_count=0`,
/// `on_error`, `0 failed`), errors and frames are capped at 75% of the budget (frames 25%, runs of 12 or 3 + 9 Python frames) with a spread
/// of errors, and dropped lines leave an omission marker. It may only change a selected over-budget tool output.
/// `determinism_golden_rev9.json` is the golden before it.
#[test]
fn revision_10_changed_only_selected_tool_output() {
    let prev = load("determinism_golden_rev9.json");
    assert_eq!(prev["pipeline_revision"], 9);
    let later = moved_after(10);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut moved = Vec::new();
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(
                out.select_applied && out.budget_hit && item.params["source_type"] == "tool",
                "{} changed at revision 10 but is not a selected over-budget tool output",
                item.id
            );
            moved.push(item.id);
        }
    }
    eprintln!("moved at revision 10: {moved:?}");
}

#[test]
fn golden_revision_equals_pipeline_revision() {
    let golden = load("determinism_golden.json");
    assert_eq!(
        golden["pipeline_revision"].as_u64(),
        Some(PIPELINE_REVISION as u64),
        "tests/data/determinism_golden.json must be regenerated at PIPELINE_REVISION"
    );
}

// ── The check itself ─────────────────────────────────────────────────────────

fn sample() -> Vec<(String, Value, String)> {
    vec![
        ("i0".into(), json!({"level": "O2"}), "aa".into()),
        ("i1".into(), json!({"level": "O0"}), "bb".into()),
    ]
}

#[test]
fn check_passes_when_outputs_and_revision_match() {
    let golden: Value = serde_json::from_str(&render_golden(3, &sample())).unwrap();
    assert_eq!(check(&golden, 3, &sample()), Ok(()));
}

#[test]
fn check_fails_on_a_changed_output_without_a_revision_bump() {
    let golden: Value = serde_json::from_str(&render_golden(3, &sample())).unwrap();
    let mut now = sample();
    now[1].2 = "cc".into();
    let err = check(&golden, 3, &now).unwrap_err();
    assert!(err.contains("1 of 2 outputs changed but PIPELINE_REVISION is still 3"), "{err}");
    assert!(err.contains("i1") && err.contains("bump PIPELINE_REVISION"), "{err}");
}

#[test]
fn check_fails_until_the_golden_is_regenerated_after_a_bump() {
    let golden: Value = serde_json::from_str(&render_golden(3, &sample())).unwrap();
    let mut now = sample();
    now[0].2 = "zz".into();
    assert!(check(&golden, 4, &now).unwrap_err().contains("while the golden is for 3"));
    // A bump with unchanged outputs still needs the golden at the new revision.
    assert!(check(&golden, 4, &sample()).unwrap_err().contains("golden is for pipeline revision 3"));
    let regenerated: Value = serde_json::from_str(&render_golden(4, &now)).unwrap();
    assert_eq!(check(&regenerated, 4, &now), Ok(()));
}

#[test]
fn check_fails_when_the_corpus_and_golden_disagree() {
    let golden: Value = serde_json::from_str(&render_golden(3, &sample())).unwrap();
    let mut now = sample();
    now[0].1 = json!({"level": "O3"});
    assert!(check(&golden, 3, &now).unwrap_err().contains("corpus and the golden list different items"));
    assert!(check(&golden, 3, &now[..1]).is_err());
}

/// The checkpoint replays a recorded selection from its kept positions (`select_positions`), so for every oversized
/// tool output of the corpus the replay must equal the BM25 selection it records, on the raw text and on the text
/// after log collapse (what `process` selects from).
#[test]
fn select_positions_replays_every_oversized_selection_of_the_corpus() {
    use cc_middleend::select::{select_positions, select_relevant};
    const BUDGET: u32 = 6000;
    let mut checked = 0;
    for item in corpus() {
        let p = &item.params;
        let Some(task) = p["task"].as_str().filter(|t| !t.is_empty()) else { continue };
        if p["source_type"].as_str() != Some("tool") {
            continue;
        }
        for text in [item.text.clone(), cc_frontend::log_extract::collapse_noise(&item.text)] {
            if cc_hir::estimate_tokens(&text) <= BUDGET {
                continue;
            }
            let sel = select_relevant(&text, task, BUDGET);
            let replay = select_positions(&text, &sel.kept_positions);
            assert_eq!(replay.text, sel.text, "{}: text", item.id);
            assert_eq!(replay.original_tokens, sel.original_tokens, "{}", item.id);
            assert_eq!(replay.selected_tokens, sel.selected_tokens, "{}", item.id);
            assert_eq!(replay.total_sentences, sel.total_sentences, "{}", item.id);
            assert_eq!(replay.kept_sentences, sel.kept_sentences, "{}", item.id);
            assert_eq!(replay.kept_positions, sel.kept_positions, "{}", item.id);
            checked += 1;
        }
    }
    assert!(checked >= 18, "the corpus must exercise selection (checked {checked})");
}

/// Revision 3 (section folds, line units for selection without sentence boundaries, folded-diff hunk headers) may
/// only change an item that was over its budget or is a diff. `determinism_golden_rev2.json` is the golden of the
/// revision before it; every other item must still produce the same bytes.
#[test]
fn revision_3_changed_only_over_budget_items_and_diffs() {
    let prev = load("determinism_golden_rev2.json");
    assert_eq!(prev["pipeline_revision"], 2);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut changed = Vec::new();
    let later = moved_after(3);
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(
                out.budget_hit || out.kind == "diff" || out.output == item.text,
                "{} changed at revision 3 but was neither over budget nor a diff (kind {}, {} tokens)",
                item.id,
                out.kind,
                out.input_tokens
            );
            changed.push(item.id);
        }
    }
    assert!(!changed.is_empty(), "revision 3 is expected to change the over-budget search output and the diffs");
}

/// Revision 4 (C3 R3 Task 13) samples tables and JSON record arrays, so it may only change an item that was over
/// its budget and is a table or JSON. `determinism_golden_rev3.json` is the golden of the revision before it.
#[test]
fn revision_4_changed_only_over_budget_tables_and_json() {
    let prev = load("determinism_golden_rev3.json");
    assert_eq!(prev["pipeline_revision"], 3);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut changed = Vec::new();
    let later = moved_after(4);
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(
                (out.budget_hit && matches!(out.kind, "table" | "json")) || out.output == item.text,
                "{} changed at revision 4 but was not an over-budget table or JSON (kind {}, {} tokens)",
                item.id,
                out.kind,
                out.input_tokens
            );
            changed.push((item.id, out.kind, out.extract_applied));
        }
    }
    assert!(!changed.is_empty(), "revision 4 is expected to change over-budget tables or JSON");
    eprintln!("changed at revision 4: {changed:?}");
}

/// Revision 5 (C3 R3 Task 15) escapes `|` in sampled table cells and keys row dedup on the cells, not a pipe-joined
/// line, so it may only change an item that was an over-budget table. `determinism_golden_rev4.json` is the golden of
/// the revision before it; nothing in the corpus is expected to move.
#[test]
fn revision_5_changed_only_over_budget_tables() {
    let prev = load("determinism_golden_rev4.json");
    assert_eq!(prev["pipeline_revision"], 4);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let later = moved_after(5);
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(
                (out.budget_hit && out.kind == "table") || out.output == item.text,
                "{} changed at revision 5 but was not an over-budget table (kind {}, {} tokens)",
                item.id,
                out.kind,
                out.input_tokens
            );
        }
    }
}

/// Revision 6 (C3 R3 Task 16 fix round 1) splits a task term with punctuation inside (`ORD-9000`) the way row words
/// are split, so it may only change an item that was an over-budget table or JSON record array.
/// `determinism_golden_rev5.json` is the golden of the revision before it; nothing in the corpus is expected to move.
#[test]
fn revision_6_changed_only_over_budget_tables_and_json() {
    let prev = load("determinism_golden_rev5.json");
    assert_eq!(prev["pipeline_revision"], 5);
    let before: BTreeMap<&str, &str> = prev["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| (it["id"].as_str().unwrap(), it["output_blake3"].as_str().unwrap()))
        .collect();
    let mut moved = Vec::new();
    let later = moved_after(6);
    for item in corpus() {
        if later.contains(&item.id) {
            continue;
        }
        assert!(before.contains_key(item.id.as_str()), "{} has no rev5 digest", item.id);
        let out = run(&item);
        if before.get(item.id.as_str()).is_some_and(|old| *old != digest(&out.output)) {
            assert!(
                (out.budget_hit && matches!(out.kind, "table" | "json")) || out.output == item.text,
                "{} changed at revision 6 but was not an over-budget table or JSON (kind {})",
                item.id,
                out.kind
            );
            if out.output != item.text {
                moved.push(item.id); // an item reverted to its input is revision 7's change, not 6's
            }
        }
    }
    eprintln!("moved at revision 6: {moved:?}");
    // nothing else moved: every corpus item has a rev5 digest and equals it (only the revision field differs)
    assert!(moved.is_empty(), "revision 6 moved corpus outputs: {moved:?}");
}
