//! Fix round 3 through the pipeline: the marker's line numbers are the original output's, and a hard safety ceiling
//! holds at every level.

use cc_compiler::process::{process_uncached, ProcessRequest};
use cc_hir::estimate_tokens;

fn run(text: &str, level: &str) -> String {
    let mut req = ProcessRequest::new(text, "tool", "Bash");
    req.level = level;
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    req.safety_enabled = false;
    req.task = Some("Read the output and tell me what failed.");
    process_uncached(&req).output
}

#[test]
fn the_marker_range_is_a_range_of_the_original_output() {
    let mut orig = vec!["=== build 9 ===".to_string(), String::new(), String::new()];
    orig.extend((0..300).map(|i| format!("tests/test_api.py::test_case_{i} PASSED")));
    orig.push(String::new());
    orig.extend((0..3000).map(|i| format!("2026-12-14T10:00:00Z INFO [api] handled request req-{i} status=200")));
    orig.push("=== build 9 finished ===".to_string());
    let text = orig.join("\n");
    let out = run(&text, "O2");
    let m = out.lines().find(|l| l.starts_with("[AQ: ")).expect("a marker");
    assert!(m.contains(&format!(" of {} lines", orig.len().to_string().chars().rev().collect::<Vec<_>>()
        .chunks(3).map(|c| c.iter().collect::<String>()).collect::<Vec<_>>().join(",").chars().rev().collect::<String>())),
        "M must be the original line count {}: {m}", orig.len());
    let i = m.find("(lines ").expect("one gap: a range");
    let r: Vec<usize> = m[i + 7..m[i..].find(')').unwrap() + i].split('-').map(|x| x.parse().unwrap()).collect();
    let (a, b) = (r[0], r[1]);
    // `sed -n A,Bp` of the original: every line of it is gone, the lines around it are there
    for l in &orig[a - 1..b] {
        assert!(l.is_empty() || !out.lines().any(|o| o == l), "line in the reported range was kept: {l}");
    }
    assert!(out.lines().any(|o| o == orig[a - 2]), "line {} (before the range) is missing", a - 1);
    assert!(out.lines().any(|o| o == orig[b]), "line {} (after the range) is missing", b + 1);
}

fn huge() -> String {
    // ~5 MB of distinct log lines
    (0..70_000).map(|i| format!("2026-12-14T10:00:00Z [api] handled request req-{i:06} path=/v1/items status=200 x")).collect::<Vec<_>>().join("\n")
}

#[test]
fn a_5_mb_result_at_o0_is_cut_to_the_safety_ceiling() {
    let text = huge();
    assert!(text.len() > 5_000_000);
    let out = run(&text, "O0");
    assert!(estimate_tokens(&out) <= 200_000, "{}", estimate_tokens(&out));
    assert!(out.lines().any(|l| l.starts_with("[AQ: safety ceiling; omitted ")), "no safety-ceiling marker");
}

#[test]
fn small_o0_results_are_unchanged() {
    let text = (0..3000).map(|i| format!("2026-12-14T10:00:00Z INFO [api] handled request req-{i}")).collect::<Vec<_>>().join("\n");
    assert_eq!(run(&text, "O0"), text);
}
