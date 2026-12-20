//! What each level does to tool output (compression diagnosis 2026-12-14, ruling B(ii)).
//!
//! The contract, for `tool` and `agent` items:
//! - O0: lossless only (JSON -> TOON, the diff `index` header). Nothing is dropped; a log comes back byte for byte.
//! - O1: O0 plus noise collapse (runs of passing tests, build steps, 2xx access lines), HTML extraction and BM25
//!   selection to the tool budget (6000 tokens), errors kept first.
//! - O2 (default): O1 plus the type folds (code, tables, JSON records, documents, diffs).
//! - O3: O2 with half the budget.
//! Bytes never grow from one level to the next. On the log fixture O0 > O1 = O2 > O3 (no fold applies to a log); on
//! the code fixture O0 = O1 > O2 > O3 (code is never selected, only folded).

use cc_compiler::process::{process_uncached, ProcessRequest};
use cc_hir::estimate_tokens;

#[path = "common/log_fixture.rs"]
mod log_fixture;

const TASK: &str = "Read the output and tell me what failed.";

/// The shared log with a 300-line run of passing tests in the middle (what O1's noise collapse folds).
fn text() -> String {
    let f = log_fixture::fixture();
    let mut lines: Vec<String> = f.text.lines().map(str::to_string).collect();
    let mid = lines.len() / 2;
    let run: Vec<String> = (0..300).map(|i| format!("tests/test_api.py::test_case_{i} PASSED")).collect();
    lines.splice(mid..mid, run);
    lines.join("\n")
}

fn run(text: &str, level: &str) -> String {
    let mut req = ProcessRequest::new(text, "tool", "Bash");
    req.level = level;
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    req.safety_enabled = false;
    req.task = Some(TASK);
    process_uncached(&req).output
}

#[test]
fn o0_is_pass_through_for_a_log() {
    let t = text();
    assert_eq!(run(&t, "O0"), t);
}

/// Rust source (starts with `use` lines so the first 50 bytes hold no `: ` and it is typed code, not YAML).
fn code() -> String {
    let body: String = (0..40)
        .map(|i| {
            let lines: String = (0..90).map(|j| format!("    let v{j} = compute({i}, {j});\n")).collect();
            format!("fn worker_{i}() -> u32 {{\n{lines}    v0\n}}\n\n")
        })
        .collect();
    format!("use std::collections::HashMap;\nuse std::fmt;\n\n{body}")
}

#[test]
fn o1_collapses_noise_and_applies_the_budget() {
    let t = text();
    let mut req = ProcessRequest::new(&t, "tool", "Bash");
    req.level = "O1";
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    req.task = Some(TASK);
    let o = process_uncached(&req);
    assert_eq!(o.extract_applied, "log_collapse", "the passing-test run was not collapsed");
    assert!(o.select_applied, "O1 must select to the budget");
    let out = o.output;
    assert!(estimate_tokens(&out) <= 6000, "O1 over budget: {}", estimate_tokens(&out));
}

#[test]
fn o2_folds_code_that_o1_keeps_whole() {
    let c = code();
    assert!(estimate_tokens(&c) > 6000);
    assert_eq!(run(&c, "O0"), c);
    assert_eq!(run(&c, "O1"), c, "O1 must not fold code");
    let o2 = run(&c, "O2");
    assert!(o2.len() < c.len(), "O2 did not fold the code");
    let o3 = run(&c, "O3");
    assert!(o3.len() < o2.len(), "O3 did not fold harder: {} vs {}", o3.len(), o2.len());
}

#[test]
fn o3_halves_the_budget() {
    let t = text();
    let (o2, o3) = (run(&t, "O2"), run(&t, "O3"));
    assert!(estimate_tokens(&o2) <= 6000, "O2 over budget: {}", estimate_tokens(&o2));
    assert!(estimate_tokens(&o3) <= 3000, "O3 over half the budget: {}", estimate_tokens(&o3));
    assert!(estimate_tokens(&o3) > 1500, "O3 kept too little: {}", estimate_tokens(&o3));
}

#[test]
fn bytes_never_grow_with_the_level_and_the_ends_survive() {
    for (name, t) in [("log", text()), ("code", code())] {
        let outs: Vec<String> = ["O0", "O1", "O2", "O3"].iter().map(|l| run(&t, l)).collect();
        let lens: Vec<usize> = outs.iter().map(String::len).collect();
        assert!(lens.windows(2).all(|w| w[0] >= w[1]), "{name}: {lens:?}");
        assert!(lens[0] > lens[3], "{name}: O3 saved nothing over O0 {lens:?}");
        if name == "log" {
            assert!(lens[0] > lens[1] && lens[2] > lens[3], "log: {lens:?}");
            let (first, last) = (t.lines().next().unwrap(), t.lines().last().unwrap());
            for (lvl, o) in ["O0", "O1", "O2", "O3"].iter().zip(&outs) {
                assert_eq!(o.lines().next(), Some(first), "{lvl}: first line");
                assert_eq!(o.lines().last(), Some(last), "{lvl}: last line");
            }
        } else {
            assert!(lens[1] > lens[2] && lens[2] > lens[3], "code: {lens:?}");
        }
    }
}
