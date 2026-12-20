//! Error-bearing lines survive the tool budget (compression diagnosis 2026-12-14, ruling B(i)).
//!
//! A 150 KB tool log with 159 ERROR lines, some followed by stack frames, under the default 6000-token tool budget
//! and a task that shares no words with the log: the selection must keep the error lines, their frames and the first
//! and last line, and still fit the budget.

use cc_compiler::process::{process_uncached, ProcessRequest};
use cc_hir::estimate_tokens;

#[path = "common/log_fixture.rs"]
mod log_fixture;
use log_fixture::fixture;

const TASK: &str = "Read the output and tell me what failed.";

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
fn the_marker_names_each_category_in_order_through_the_pipeline() {
    let f = fixture();
    let mut lines: Vec<String> = f.text.lines().map(str::to_string).collect();
    let mid = lines.len() / 2;
    lines.splice(mid..mid, (0..300).map(|i| format!("tests/test_api.py::test_case_{i} PASSED")));
    let out = run(&lines.join("\n"), "O2");
    let m: Vec<&str> = out.lines().filter(|l| l.starts_with("[AQ: ")).collect();
    assert_eq!(m.len(), 1, "{m:?}");
    let m = m[0];
    // the noise pass hid 297 of the 300 (keeps 2 + 1); the selection reports them first
    let order = ["omitted ", "; collapsed 297 repeated lines", "; omitted ", " INFO/DEBUG lines", "; kept 159 of 159 ERROR lines and "]; // every error; frames fill what the 75% share leaves
    let mut at = 0;
    for part in order {
        let i = m[at..].find(part).unwrap_or_else(|| panic!("{part:?} missing or out of order in {m}"));
        at += i + part.len();
    }
    assert!(m.is_ascii() && !m.contains("req-"), "{m}");
    assert!(estimate_tokens(&out) <= 6000);
}

#[test]
fn fixture_shape() {
    let f = fixture();
    assert_eq!(f.errors.len(), 159);
    assert!(f.text.len() >= 150_000 && f.text.len() < 160_000, "{}", f.text.len());
    assert!(estimate_tokens(&f.text) > 30_000);
}

#[test]
fn error_lines_frames_and_ends_survive_within_budget_at_the_default_level() {
    let f = fixture();
    let out = run(&f.text, "O2");
    let kept: Vec<&str> = out.lines().collect();
    let has = |l: &str| kept.contains(&l);
    let errs = f.errors.iter().filter(|e| has(e)).count();
    assert!(errs * 100 >= f.errors.len() * 95, "only {errs} of {} ERROR lines survived", f.errors.len());
    let frames = f.frames.iter().filter(|e| has(e)).count();
    // Errors and frames share 75% of the budget (fix round 2): frames take what the errors leave.
    let share: u32 = f.errors.iter().chain(&f.frames).filter(|e| has(e)).map(|e| estimate_tokens(e)).sum();
    assert!(share <= 6000 * 75 / 100, "errors and frames take {share} tokens, over 75% of the budget");
    // Not 95%: the 159 error lines take ~3,650 of the 4,500-token error share (line joins counted since round 3), so
    // whole frames fill the ~850 left: 51 of 57 on this fixture. The bound is the share, not a frame count.
    assert!(frames * 100 >= f.frames.len() * 85, "only {frames} of {} frames survived", f.frames.len());
    assert!(has(&f.first), "first line dropped");
    assert!(has(&f.last), "last line dropped");
    assert!(estimate_tokens(&out) <= 6000, "over budget: {} tokens", estimate_tokens(&out));
    assert!(estimate_tokens(&out) < estimate_tokens(&f.text) / 4, "the budget was not applied");
}
