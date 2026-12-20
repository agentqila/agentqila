//! The error signal and its caps in BM25 selection (compression diagnosis 2026-12-14, fix round 1: I2, I3).

use cc_hir::estimate_tokens;
use cc_middleend::select::select_relevant;

const TASK: &str = "Read the output and tell me what failed.";

fn noise(i: usize) -> String {
    // no level word: the filler competes on relevance only (INFO lines would rank below any plain line)
    format!("2026-12-14T10:00:{:02}Z [api] handled request req-{i} path=/v1/items status=200 took={}ms", i % 60, i % 900)
}

/// A log of `n` noise lines with `extra` lines inserted at the given positions.
fn log(n: usize, extra: &[(usize, String)]) -> String {
    let mut lines: Vec<String> = (0..n).map(noise).collect();
    for (at, l) in extra.iter() { // final positions, in increasing order
        lines.insert(*at, l.clone());
    }
    lines.join("\n")
}

fn kept(out: &str, line: &str) -> bool {
    out.lines().any(|l| l == line)
}

#[test]
fn key_and_identifier_forms_are_not_errors() {
    // Each false-positive form sits in the middle of 2000 noise lines with a 2000-token budget: as filler it is cut,
    // as an "error" it would be kept first.
    for fp in [
        "2026-12-14T10:30:00Z INFO [api] stats error_count=0 retries=0",
        "2026-12-14T10:30:00Z INFO [api] summary errors: 0 warnings: 0",
        "2026-12-14T10:30:00Z INFO [api] registered on_error hook",
        "2026-12-14T10:30:00Z INFO [api] calling handleError for cleanup",
        "2026-12-14T10:30:00Z INFO [api] installed error_handler v2",
        "2026-12-14T10:30:00Z INFO [api] tests: 120 passed, 0 failed",
    ] {
        let text = log(2000, &[(1000, fp.to_string())]);
        // a task with no word in common with the line: only an error bonus could keep it
        let out = select_relevant(&text, "summarise the run", 2000).text;
        assert!(!kept(&out, fp), "kept as an error: {fp}");
    }
}

#[test]
fn real_error_forms_are_errors() {
    for e in [
        "2026-12-14T10:30:00Z ERROR [api] request failed: upstream returned 503",
        "{\"ts\": \"2026-12-14T10:30:00Z\", \"level\": \"ERROR\", \"msg\": \"boom\"}",
        "Traceback (most recent call last):",
        "ValueError: missing id",
        "java.lang.NullPointerException: name",
        "thread 'main' panicked at src/main.rs:3:5: panic in worker",
        "FATAL: database is shutting down",
        "2026-12-14T10:30:00Z INFO [ci] 3 tests failed",
    ] {
        let text = log(2000, &[(1000, e.to_string())]);
        let out = select_relevant(&text, TASK, 2000).text;
        assert!(kept(&out, e), "not kept as an error: {e}");
    }
}

#[test]
fn counter_noise_on_40_percent_of_lines_does_not_hide_the_real_errors() {
    let mut extra = Vec::new();
    let real: Vec<String> = (0..20).map(|i| format!("2026-12-14T11:{i:02}:00Z ERROR [db] connection {i} refused")).collect();
    let mut lines: Vec<String> = Vec::new();
    for i in 0..2000 {
        lines.push(if i % 5 < 2 { format!("2026-12-14T10:00:00Z INFO [m] error_count=0 errors=0 req-{i}") } else { noise(i) });
    }
    for (k, r) in real.iter().enumerate() {
        extra.push((100 + k * 90, r.clone()));
    }
    for (at, l) in extra.iter() { // final positions, in increasing order
        lines.insert(*at, l.clone());
    }
    let out = select_relevant(&lines.join("\n"), TASK, 3000).text;
    let n = real.iter().filter(|r| kept(&out, r)).count();
    assert_eq!(n, 20, "only {n} of 20 real errors kept");
}

#[test]
fn errors_over_their_share_keep_a_spread_not_just_the_head() {
    // 400 error lines of ~16 tokens: far over 60% of a 2000-token budget.
    let errs: Vec<String> = (0..400).map(|i| format!("2026-12-14T10:00:00Z ERROR [w] job {i:04} refused")).collect();
    // plenty of filler on both sides: what is not kept as an error competes with it, and earlier filler wins ties
    let mut lines: Vec<String> = (0..3000).map(noise).collect();
    lines.extend(errs.iter().cloned());
    lines.extend((3000..6000).map(noise));
    let text = lines.join("
");
    let budget = 2000;
    let out = select_relevant(&text, TASK, budget).text;
    let kept_idx: Vec<usize> = (0..errs.len()).filter(|&i| kept(&out, &errs[i])).collect();
    assert!(!kept_idx.is_empty());
    assert!(kept_idx.contains(&0) && kept_idx.contains(&399), "first and last error must both be kept");
    let tokens: u32 = kept_idx.iter().map(|&i| estimate_tokens(&errs[i])).sum();
    // round 2: errors may take up to 75% of the budget, and do when they overflow
    assert!(tokens <= budget * 75 / 100, "error share {tokens} over 75% of {budget}");
    assert!(tokens > budget * 65 / 100, "error share {tokens} not raised to 75% of {budget}");
    // the middle is what goes
    assert!(!kept_idx.contains(&200));
}

#[test]
fn pretty_json_after_one_error_is_not_all_frames() {
    let json: Vec<String> = (0..200).map(|i| format!("    \"field_{i}\": \"value {i}\",")).collect();
    let mut extra = vec![(500, "2026-12-14T10:30:00Z ERROR [api] bad payload".to_string())];
    extra.extend(json.iter().enumerate().map(|(k, l)| (501 + k, l.clone())));
    let text = log(2000, &extra);
    let out = select_relevant(&text, TASK, 2000).text;
    let n = json.iter().filter(|l| kept(&out, l)).count();
    assert!(n <= 12, "{n} JSON lines kept as frames");
}

#[test]
fn a_30_line_stack_trace_keeps_its_first_12_frames() {
    let frames: Vec<String> = (0..30).map(|i| format!("    at com.example.Worker{i}.run(Worker{i}.java:{})", 10 + i)).collect();
    let mut extra = vec![(500, "2026-12-14T10:30:00Z ERROR [api] java.lang.IllegalStateException: closed".to_string())];
    extra.extend(frames.iter().enumerate().map(|(k, l)| (501 + k, l.clone())));
    let text = log(2000, &extra);
    let out = select_relevant(&text, TASK, 2000).text;
    for (i, f) in frames.iter().enumerate() {
        assert_eq!(kept(&out, f), i < 12, "frame {i}");
    }
}

#[test]
fn a_frame_run_ends_at_a_non_indented_line() {
    let mut extra = vec![(500, "2026-12-14T10:30:00Z ERROR [api] closed".to_string()),
                         (501, "    at a.B.c(B.java:1)".to_string())];
    let after = "next: unrelated non-indented line";
    extra.push((502, after.to_string()));
    extra.push((503, "    indented but after the run".to_string()));
    let out = select_relevant(&log(2000, &extra), TASK, 2000).text;
    assert!(kept(&out, "    at a.B.c(B.java:1)"));
    assert!(!kept(&out, "    indented but after the run"));
}

#[test]
fn a_deep_python_traceback_keeps_its_header_first_3_last_9_frames_and_the_exception() {
    let frames: Vec<String> = (0..40).map(|i| format!("  File \"mod{i}.py\", line {}, in step{i}", 10 + i)).collect();
    let header = "Traceback (most recent call last):".to_string();
    let exc = "ValueError: the raising frame is last".to_string();
    let mut extra = vec![(500, header.clone())];
    extra.extend(frames.iter().enumerate().map(|(k, l)| (501 + k, l.clone())));
    extra.push((541, exc.clone()));
    let out = select_relevant(&log(2000, &extra), TASK, 2000).text;
    assert!(kept(&out, &header) && kept(&out, &exc), "header or exception line dropped");
    for (i, f) in frames.iter().enumerate() {
        assert_eq!(kept(&out, f), i < 3 || i >= 31, "python frame {i}");
    }
}
