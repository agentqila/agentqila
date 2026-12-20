//! Document section selection (C3 R3 Task 12).

use cc_hir::estimate_tokens;
use cc_middleend::sections::{fold_sections, outline};

fn section(title: &str, words: &str, n: usize) -> String {
    let mut s = format!("## {title}\n\n");
    for i in 0..n {
        s.push_str(&format!("{words} detail number {i} explains the behaviour of the {title} part in some depth.\n"));
    }
    s.push('\n');
    s
}

fn doc() -> String {
    let mut d = String::from("# Platform guide\n\nIntro line about the platform.\n\n");
    d.push_str(&section("Installation", "install", 40));
    d.push_str(&section("Retry policy", "retry", 40));
    d.push_str(&section("Billing", "invoice", 40));
    d.push_str(&section("Troubleshooting", "debug", 40));
    d
}

#[test]
fn under_budget_the_bytes_are_unchanged() {
    let d = doc();
    assert!(fold_sections(&d, Some("retry"), estimate_tokens(&d)).is_none());
    assert!(fold_sections(&d, Some("retry"), 100_000).is_none());
    // no heading: nothing to select by
    let flat = "word ".repeat(2000);
    assert!(fold_sections(&flat, Some("word"), 100).is_none());
}

#[test]
fn the_outline_is_kept_and_the_task_section_wins() {
    let d = doc();
    let budget = estimate_tokens(&d) / 3;
    let f = fold_sections(&d, Some("retry policy backoff"), budget).unwrap();
    for h in outline(&d) {
        assert!(f.text.lines().any(|l| l == h), "heading {h:?} missing");
    }
    assert_eq!(outline(&f.text), outline(&d));
    assert!(f.text.contains("retry detail number 39"), "the section about the task is kept whole");
    assert!(!f.text.contains("install detail number 5"));
    assert!(f.text.contains("[cc: section \"Installation\" ("), "{}", f.text);
    assert!(f.text.contains("tokens) folded]"));
    assert!(f.folded >= 2 && f.folded < f.sections);
    assert!(estimate_tokens(&f.text) <= budget + 20, "{} vs {budget}", estimate_tokens(&f.text));
    // the marker sits directly under its heading
    let lines: Vec<&str> = f.text.lines().collect();
    let h = lines.iter().position(|l| *l == "## Billing").unwrap();
    assert!(lines[h + 1].starts_with("[cc: section \"Billing\" ("), "{:?}", lines[h + 1]);
}

#[test]
fn a_different_task_keeps_a_different_section() {
    let d = doc();
    let budget = estimate_tokens(&d) / 3;
    let a = fold_sections(&d, Some("invoice billing"), budget).unwrap().text;
    let b = fold_sections(&d, Some("debug troubleshooting"), budget).unwrap().text;
    assert!(a.contains("invoice detail number 20") && !a.contains("debug detail number 20"));
    assert!(b.contains("debug detail number 20") && !b.contains("invoice detail number 20"));
}

#[test]
fn deterministic_and_ties_break_by_original_order() {
    let d = doc();
    let budget = estimate_tokens(&d) / 3;
    let a = fold_sections(&d, None, budget).unwrap();
    assert_eq!(a, fold_sections(&d, None, budget).unwrap());
    // with no task every section scores alike: the earliest sections are the ones kept
    assert!(a.text.contains("install detail number 0"), "{}", a.text);
    assert!(a.text.contains("[cc: section \"Troubleshooting\" ("));
    assert_eq!(a, fold_sections(&d, Some(""), budget).unwrap());
}

#[test]
fn headings_in_fenced_code_are_not_sections() {
    let mut d = String::from("# Doc\n\n```sh\n# not a heading\n## nor this\n```\n\n");
    d.push_str(&section("Real", "real", 60));
    d.push_str(&section("Other", "other", 60));
    let f = fold_sections(&d, Some("real"), estimate_tokens(&d) / 3).unwrap();
    assert!(f.text.contains("# not a heading") && f.text.contains("## nor this"));
    assert_eq!(outline(&d), vec!["# Doc", "## Real", "## Other"]);
}

#[test]
fn text_before_the_first_heading_is_kept_when_small_and_the_final_newline_survives() {
    let d = doc();
    let f = fold_sections(&d, Some("retry"), estimate_tokens(&d) / 3).unwrap();
    assert!(f.text.ends_with('\n'));
    let no_nl = d.trim_end().to_string();
    let g = fold_sections(&no_nl, Some("retry"), estimate_tokens(&d) / 3).unwrap();
    assert!(!g.text.ends_with('\n'));
    let lead = "Lead paragraph that matters.\n\n".to_string() + &d;
    let h = fold_sections(&lead, Some("retry"), estimate_tokens(&d) / 3).unwrap();
    assert!(h.text.starts_with("Lead paragraph that matters."));
}

#[test]
fn quotes_in_a_heading_do_not_break_the_marker() {
    let mut d = String::new();
    d.push_str("# Top\n\n");
    d.push_str(&section("The \"quoted\" part", "quoted", 80));
    d.push_str(&section("Keep me", "keep", 80));
    let f = fold_sections(&d, Some("keep"), estimate_tokens(&d) / 3).unwrap();
    assert!(f.text.contains("[cc: section \"The 'quoted' part\" ("), "{}", f.text);
}
