//! The type folds through `process` (C3 R3 CT24, CT8) and the never-blank guard.

use cc_compiler::budget::Budgets;
use cc_compiler::content_type::{detect_content_type, is_search_output, kind};
use cc_compiler::process::{process_uncached, ProcessRequest};

const AWS: &str = "AKIAIOSFODNN7EXAMPLE";

fn big_diff(secret_in_context: bool) -> String {
    let mut s = String::from("diff --git a/src/app.py b/src/app.py\nindex 1a2b3c4..5d6e7f8 100644\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,1201 +1,1201 @@\n");
    for i in 0..600 {
        if secret_in_context && i == 300 {
            s.push_str(&format!(" key = '{AWS}'\n"));
        } else {
            s.push_str(&format!(" unchanged line number {i} of the module\n"));
        }
    }
    s.push_str("-old = 1\n+new = 2\n");
    for i in 0..600 {
        s.push_str(&format!(" trailing unchanged line {i}\n"));
    }
    s
}

fn budgets(n: u32) -> Budgets {
    Budgets::from_json(&format!("{{\"tool\": {{\"*\": {n}}}}}"))
}

#[test]
fn fold_diff_over_budget_keeps_changes_and_notes_it() {
    let text = big_diff(false);
    let b = budgets(500);
    let mut req = ProcessRequest::new(&text, "tool", "Bash");
    req.budgets = Some(&b);
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    let out = process_uncached(&req);
    assert_eq!(out.kind, "diff");
    assert_eq!(out.extract_applied, "diff_fold");
    assert!(out.output.contains("-old = 1\n+new = 2\n"));
    assert!(out.output.contains("[cc: 1198 unchanged lines folded in 1 hunks; re-read the file for full context]"));
    assert!(!out.output.contains("index 1a2b3c4"));
    assert!(out.output_tokens < out.input_tokens / 4);
    // O0 never folds (the header step still runs), user text never folds
    let mut o0 = req;
    o0.level = "O0";
    let o = process_uncached(&o0);
    assert_eq!(o.extract_applied, "diff_header");
    assert!(o.output.contains("unchanged line number 5 "));
    let mut user = req;
    user.source_type = "llm_call";
    user.source_name = "user";
    assert!(process_uncached(&user).output.contains("unchanged line number 5 "));
}

#[test]
fn fold_with_no_budget_hit_leaves_the_bytes() {
    let text = big_diff(false);
    let b = budgets(200_000);
    let mut req = ProcessRequest::new(&text, "tool", "Bash");
    req.budgets = Some(&b);
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    let out = process_uncached(&req);
    // only the lossless header step ran
    assert_eq!(out.extract_applied, "diff_header");
    assert_eq!(out.output, text.replace("index 1a2b3c4..5d6e7f8 100644\n", ""));
    let code = "fn a() {\n    let x = 1;\n}\n".repeat(3);
    let o = process_uncached(&ProcessRequest::new(&code, "tool", "Read"));
    assert_eq!(o.output, code);
}

#[test]
fn fold_ct8_secret_in_folded_context_is_still_counted() {
    let text = big_diff(true);
    let b = budgets(500);
    let mut req = ProcessRequest::new(&text, "tool", "Bash");
    req.budgets = Some(&b);
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    let out = process_uncached(&req);
    assert_eq!(out.extract_applied, "diff_fold");
    assert!(!out.output.contains(AWS), "the test needs the fold to drop the secret");
    assert!(out.secrets_count >= 1, "{:?}", out.secret_types);
    // and a code body
    let body: String = (0..80).map(|i| format!("    let v{i} = {i};\n")).collect();
    let code = format!("fn work() {{\n    let key = \"{AWS}\";\n{body}}}\n");
    let b = budgets(200);
    let mut req = ProcessRequest::new(&code, "tool", "Read");
    req.budgets = Some(&b);
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    let out = process_uncached(&req);
    assert_eq!(out.extract_applied, "code_fold");
    assert!(!out.output.contains(AWS));
    assert!(out.secrets_count >= 1);
}

#[test]
fn fold_code_keeps_the_task_body_and_numbers() {
    let mut text = String::new();
    let mut n = 0;
    for f in ["alpha", "beta", "gamma"] {
        n += 1;
        text.push_str(&format!("{n:>6}\tfn {f}() {{\n"));
        for i in 0..40 {
            n += 1;
            text.push_str(&format!("{n:>6}\t    let {f}_{i} = compute({i});\n"));
        }
        n += 1;
        text.push_str(&format!("{n:>6}\t}}\n"));
    }
    let b = Budgets::from_json("{\"code\": 300, \"tool\": {\"*\": 300}}");
    let mut req = ProcessRequest::new(&text, "tool", "Read");
    req.budgets = Some(&b);
    req.task = Some("fix beta");
    let out = process_uncached(&req);
    assert_eq!(out.extract_applied, "code_fold");
    assert!(out.output.contains("let beta_20 = compute(20);"));
    assert!(!out.output.contains("let alpha_20"));
    assert!(out.output.contains("    42\t}"), "{}", out.output);
}

fn grep_output() -> String {
    (0..400)
        .map(|i| format!("src/module_{}/handler.py:{}: raise ConfigError(\"missing key: timeout_{i}\")", i % 17, 10 + i))
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn search_output_is_code_and_never_compressed_to_nothing() {
    let text = grep_output();
    assert_eq!(detect_content_type(&text), "code");
    assert_eq!(kind(&text), "code");
    assert!(is_search_output(&text));
    // log lines and plain YAML keep their types
    let log: String = (0..30).map(|i| format!("12:30:{i:02} INFO request {i} served\n")).collect();
    assert_ne!(detect_content_type(&log), "code");
    assert_eq!(detect_content_type("name: demo\nversion: 1\nitems: 2\n"), "yaml");
    assert_eq!(detect_content_type(r"C:\src\a.py:12: x
C:\src\b.py:40: y
C:\src\c.py:7: z"), "code");
    for task in [None, Some("config error timeout")] {
        let mut req = ProcessRequest::new(&text, "tool", "Grep");
        req.task = task;
        let out = process_uncached(&req);
        assert!(!out.output.trim().is_empty());
    }
}

#[test]
fn no_pass_returns_blank_for_non_empty_input() {
    // Whatever the type, a non-empty item never comes back empty, even with a task and a tiny budget.
    let b = budgets(200);
    for text in [grep_output(), "a: b\nc: d: e\n".repeat(900), " \n".repeat(10) + "x"] {
        let mut req = ProcessRequest::new(&text, "tool", "Bash");
        req.budgets = Some(&b);
        req.task = Some("timeout");
        assert!(!process_uncached(&req).output.trim().is_empty());
    }
}
