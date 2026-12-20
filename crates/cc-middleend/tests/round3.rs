//! Fix round 3 (re-review 2026-12-14): error words, Python traceback frames, the budget, the marker.

use cc_hir::estimate_tokens;
use cc_middleend::select::select_relevant;

const TASK: &str = "Read the output and tell me what failed.";

fn noise(i: usize) -> String {
    format!("2026-12-14T10:00:{:02}Z [api] handled request req-{i} path=/v1/items status=200 took={}ms", i % 60, i % 900)
}

/// 2000 noise lines with `block` inserted at line 500.
fn with_block(block: &[String]) -> String {
    let mut lines: Vec<String> = (0..2000).map(noise).collect();
    lines.splice(500..500, block.iter().cloned());
    lines.join("\n")
}

fn kept(out: &str, line: &str) -> bool {
    out.lines().any(|l| l == line)
}

fn markers(out: &str) -> Vec<&str> {
    out.lines().filter(|l| l.starts_with("[AQ: ")).collect()
}

// ── 1. error words ──────────────────────────────────────────────────────────────────────────────────────────────

#[test]
fn critical_failure_and_windows_codes_are_errors() {
    for e in [
        "2026-12-14 10:30:00,123 CRITICAL root: disk full",
        "CRITICAL:root:database unreachable",
        "2026-12-14T10:30:00Z [ci] job failure in stage deploy",
        "2026-12-14T10:30:00Z [ci] 3 failures in suite api",
        "Error: 0x80070005 access denied",
        "2026-12-14T10:30:00Z [svc] errors: 3 in the last minute",
    ] {
        let out = select_relevant(&with_block(&[e.to_string()]), "summarise the run", 2000).text;
        assert!(kept(&out, e), "not kept as an error: {e}");
    }
}

#[test]
fn only_literal_zero_like_values_are_zero_counts() {
    for fp in [
        "2026-12-14T10:30:00Z [svc] summary errors=0.0 retries=0",
        "2026-12-14T10:30:00Z [svc] summary errors: none",
        "2026-12-14T10:30:00Z [svc] summary failed=false",
    ] {
        let out = select_relevant(&with_block(&[fp.to_string()]), "summarise the run", 2000).text;
        assert!(!kept(&out, fp), "kept as an error: {fp}");
    }
}

// ── 3. Python tracebacks: frames are File + code pairs ─────────────────────────────────────────────────────────

fn py_frames(n: usize, tag: &str) -> Vec<(String, String)> {
    (0..n)
        .map(|i| {
            let code = if i + 1 == n { format!("    raise ValueError(\"{tag} bad\")") } else { format!("    step_{tag}_{i}(x)") };
            (format!("  File \"{tag}{i}.py\", line {}, in f{i}", 10 + i), code)
        })
        .collect()
}

fn traceback(frames: &[(String, String)], exc: Option<&str>) -> Vec<String> {
    let mut b = vec!["Traceback (most recent call last):".to_string()];
    for (f, c) in frames {
        b.push(f.clone());
        b.push(c.clone());
    }
    if let Some(e) = exc {
        b.push(e.to_string());
    }
    b
}

#[test]
fn a_40_frame_python_traceback_keeps_header_first_3_last_9_frame_pairs_and_the_exception() {
    let fr = py_frames(40, "a");
    let out = select_relevant(&with_block(&traceback(&fr, Some("ValueError: a bad"))), TASK, 3000).text;
    assert!(kept(&out, "Traceback (most recent call last):") && kept(&out, "ValueError: a bad"));
    for (i, (f, c)) in fr.iter().enumerate() {
        let want = i < 3 || i >= 31;
        assert_eq!((kept(&out, f), kept(&out, c)), (want, want), "frame {i} (pairs are never split)");
    }
}

#[test]
fn chained_exceptions_keep_both_headers_and_both_exception_lines() {
    let mut b = traceback(&py_frames(20, "b"), Some("KeyError: 'b'"));
    b.push(String::new());
    b.push("During handling of the above exception, another exception occurred:".to_string());
    b.push(String::new());
    b.extend(traceback(&py_frames(20, "c"), Some("RuntimeError: c bad")));
    let out = select_relevant(&with_block(&b), TASK, 4000).text;
    assert!(kept(&out, "KeyError: 'b'") && kept(&out, "RuntimeError: c bad"));
    assert_eq!(out.lines().filter(|l| *l == "Traceback (most recent call last):").count(), 2);
    let last_c = py_frames(20, "c").pop().unwrap();
    assert!(kept(&out, &last_c.0) && kept(&out, &last_c.1), "the raising frame of the second traceback");
}

#[test]
fn a_truncated_traceback_without_its_exception_line_keeps_its_first_and_last_frames() {
    let fr = py_frames(30, "d");
    let out = select_relevant(&with_block(&traceback(&fr, None)), TASK, 3000).text;
    assert!(kept(&out, &fr[0].0) && kept(&out, &fr[29].0) && kept(&out, &fr[29].1));
    assert!(!kept(&out, &fr[15].0));
}

// ── 5. the budget and the marker ───────────────────────────────────────────────────────────────────────────────

fn info_log(n: usize) -> String {
    (0..n).map(|i| format!("2026-12-14T10:00:00Z INFO [api] handled request req-{i} status=200")).collect::<Vec<_>>().join("\n")
}

#[test]
fn the_output_never_exceeds_the_budget_even_when_small() {
    let text = info_log(3000);
    for budget in [60u32, 100, 200, 256, 257, 500, 1000, 3000] {
        let r = select_relevant(&text, TASK, budget);
        assert!(estimate_tokens(&r.text) <= budget, "{} > {budget}", estimate_tokens(&r.text));
        assert_eq!(markers(&r.text).len(), 1, "budget {budget}: {:?}", markers(&r.text));
    }
}

#[test]
fn an_all_error_log_fills_the_budget_with_errors() {
    let text = (0..400).map(|i| format!("2026-12-14T10:00:00Z ERROR [w] job {i:04} refused")).collect::<Vec<_>>().join("\n");
    let out = select_relevant(&text, TASK, 2000).text;
    assert!(estimate_tokens(&out) > 2000 * 9 / 10, "only {} of 2000 tokens used", estimate_tokens(&out));
    assert!(estimate_tokens(&out) <= 2000);
}

#[test]
fn one_item_is_one_sentence_not_one_sentences() {
    let text = (0..300).map(|i| format!("Paragraph {i} is about gardening in the spring.")).collect::<Vec<_>>().join(" ");
    let r = select_relevant(&text, "gardening", 700);
    let m = markers(&r.text)[0];
    assert!(!m.contains(" 1 sentences") && !m.contains(" 1 lines"), "{m}");
}

#[test]
fn re_cutting_an_already_cut_output_keeps_one_merged_marker() {
    let text = info_log(3000);
    let once = select_relevant(&text, TASK, 2000).text;
    let twice = select_relevant(&once, TASK, 600).text;
    let m = markers(&twice);
    assert_eq!(m.len(), 1, "{m:?}");
    assert!(m[0].contains(" of 3,000 lines"), "the merged marker keeps the original total: {}", m[0]);
    assert!(!m[0].contains("ERROR"), "an old marker is not an error line: {}", m[0]);
}
