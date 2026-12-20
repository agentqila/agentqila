//! The omission marker of a cut (diagnosis 2026-12-14, marker follow-up): one deterministic ASCII line saying what was
//! dropped and why, in a fixed category order, counted against the budget, never carrying dropped text.

use cc_hir::estimate_tokens;
use cc_middleend::select::{select_positions, select_relevant};

const TASK: &str = "Read the output and tell me what failed.";

fn markers(out: &str) -> Vec<&str> {
    out.lines().filter(|l| l.starts_with("[AQ: ")).collect()
}

/// 3,000 lines: line 0 a header, then INFO and DEBUG noise, 10 ERROR lines, one run already collapsed by the noise
/// pass (`[... 120 more similar lines (passing test) ...]`), and a trailer.
fn log() -> (String, Vec<String>) {
    let mut lines = vec!["=== run 7 started ===".to_string()];
    let mut errors = Vec::new();
    for i in 1..2999 {
        let l = if i % 300 == 0 {
            let e = format!("2026-12-14T10:00:00Z ERROR [db] connection {i} refused");
            errors.push(e.clone());
            e
        } else if i == 1501 {
            "[... 120 more similar lines (passing test) ...]".to_string()
        } else if i % 2 == 0 {
            format!("2026-12-14T10:00:00Z INFO [api] handled request req-{i} status=200")
        } else {
            format!("2026-12-14T10:00:00Z DEBUG [api] cache lookup key-{i} hit")
        };
        lines.push(l);
    }
    lines.push("=== run 7 finished: exit 1 ===".to_string());
    (lines.join("\n"), errors)
}

#[test]
fn one_marker_with_exact_counts_in_the_fixed_order() {
    let (text, errors) = log();
    let r = select_relevant(&text, TASK, 2000);
    let m = markers(&r.text);
    assert_eq!(m.len(), 1, "{m:?}");
    // M counts the ORIGINAL output's lines (round 3): the collapse line stands for its 120 lines
    let total = text.lines().count() + 120 - 1;
    let kept_lines = r.text.lines().filter(|l| !l.starts_with("[AQ: ")).count();
    let omitted = text.lines().count() - kept_lines;
    assert!(errors.iter().all(|e| r.text.lines().any(|l| l == e)));
    let want_prefix = format!("[AQ: omitted {} of {} lines; collapsed 120 repeated lines; omitted ", fmt(omitted), fmt(total));
    assert!(m[0].starts_with(&want_prefix), "{}\nwant prefix {want_prefix}", m[0]);
    assert!(m[0].contains(&format!(" INFO/DEBUG lines; kept all {} ERROR lines and frames", errors.len())), "{}", m[0]);
    assert!(!m[0].contains("cut by relevance"), "severity alone fits: {}", m[0]);
    assert!(m[0].ends_with(']') && m[0].is_ascii());
    assert!(estimate_tokens(&r.text) <= 2000, "{}", estimate_tokens(&r.text));
    assert_eq!(r.selected_tokens, estimate_tokens(&r.text));
}

fn fmt(n: usize) -> String {
    let s = n.to_string();
    let mut out = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out
}

#[test]
fn the_marker_never_carries_dropped_text() {
    let (text, _) = log();
    let r = select_relevant(&text, TASK, 2000);
    let m = markers(&r.text)[0];
    assert!(!m.contains("req-") && !m.contains("key-") && !m.contains("[api]"), "{m}");
}

#[test]
fn free_text_reports_a_relevance_cut_only() {
    let text = (0..400)
        .map(|i| format!("Paragraph {i} talks about gardening and the weather in some detail today."))
        .collect::<Vec<_>>()
        .join(" ");
    let r = select_relevant(&text, "what about the weather", 1000);
    let m = markers(&r.text);
    assert_eq!(m.len(), 1);
    assert!(m[0].starts_with("[AQ: omitted ") && m[0].contains("; cut by relevance: "), "{}", m[0]);
    assert!(!m[0].contains("INFO/DEBUG") && !m[0].contains("ERROR") && !m[0].contains("repeated"), "{}", m[0]);
}

#[test]
fn a_relevance_cut_is_named_when_severity_is_not_enough() {
    // plain (no level) lines only: what goes is cut by relevance
    let text = (0..3000).map(|i| format!("{i} row value {}", i * 7)).collect::<Vec<_>>().join("\n");
    let r = select_relevant(&text, TASK, 1000);
    let m = markers(&r.text)[0];
    assert!(m.contains("; cut by relevance: "), "{m}");
}

#[test]
fn a_single_gap_names_its_line_range() {
    // a tiny head and a huge tail of noise: one contiguous gap between the first line and the last
    let mut lines = vec!["=== start ===".to_string()];
    lines.extend((0..3000).map(|i| format!("2026-12-14T10:00:00Z INFO [x] tick {i}")));
    lines.push("=== end ===".to_string());
    let r = select_relevant(&lines.join("\n"), "zzz", 30);
    let m = markers(&r.text)[0];
    // one contiguous gap: its 1-based line range is named
    let (a, b) = (m.find("(lines ").expect(m), m.find(')').unwrap());
    let range: Vec<usize> = m[a + 7..b].split('-').map(|x| x.parse().unwrap()).collect();
    assert_eq!(range[1], 3001, "{m}");
    assert!(range[0] >= 2 && range[0] < range[1], "{m}");
}

#[test]
fn the_replay_from_positions_gives_the_same_text() {
    let (text, _) = log();
    let r = select_relevant(&text, TASK, 2000);
    let replay = select_positions(&text, &r.kept_positions);
    assert_eq!(replay.text, r.text);
    assert_eq!(replay.selected_tokens, r.selected_tokens);
}

#[test]
fn processing_the_output_again_does_not_count_the_marker_as_content() {
    let (text, _) = log();
    let once = select_relevant(&text, TASK, 2000).text;
    let twice = select_relevant(&once, TASK, 2000).text;
    assert_eq!(twice, once, "an output under its budget comes back unchanged");
    let smaller = select_relevant(&once, TASK, 600).text;
    let m = markers(&smaller);
    assert!(m.iter().any(|l| l.starts_with("[AQ: omitted ")), "{m:?}");
    // round 3: the old marker is merged into the new one, never output twice
    assert_eq!(m.len(), 1, "{m:?}");
}

#[test]
fn identical_across_runs() {
    let (text, _) = log();
    assert_eq!(select_relevant(&text, TASK, 2000).text, select_relevant(&text, TASK, 2000).text);
}
