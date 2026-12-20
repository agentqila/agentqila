//! Tables and JSON record arrays through `process` (C3 R3 Task 13).

use cc_compiler::budget::Budgets;
use cc_compiler::process::{process_uncached, ProcessOutput, ProcessRequest};

const AWS: &str = "AKIAIOSFODNN7EXAMPLE";

fn csv(n: usize, secret_row: Option<usize>) -> String {
    let mut s = String::from("id,region,status,amount\n");
    for i in 0..n {
        let region = if i == 311 {
            "Reykjavik".to_string()
        } else if Some(i) == secret_row {
            AWS.to_string()
        } else {
            "Berlin".to_string()
        };
        s.push_str(&format!("{i},{region},ok,{}\n", i * 7));
    }
    s
}

fn json_records(n: usize) -> String {
    let items: Vec<String> = (0..n)
        .map(|i| {
            format!(
                "{{\"id\": {i}, \"city\": \"{}\", \"note\": \"record number {i}\"}}",
                if i == 410 { "Reykjavik" } else { "Berlin" }
            )
        })
        .collect();
    format!("[{}]", items.join(", "))
}

fn run(text: &str, tool_budget: u32, level: &str, task: &str) -> ProcessOutput {
    let b = Budgets::from_json(&format!("{{\"tool\": {{\"*\": {tool_budget}}}}}"));
    let mut req = ProcessRequest::new(text, "tool", "Read");
    req.budgets = Some(&b);
    req.task = Some(task);
    req.level = level;
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    process_uncached(&req)
}

#[test]
fn a_table_over_budget_is_sampled() {
    let t = csv(1500, None);
    let out = run(&t, 500, "O2", "rows for reykjavik");
    assert_eq!(out.kind, "table");
    assert_eq!(out.extract_applied, "table_sample");
    assert!(out.output_tokens <= 520, "{}", out.output_tokens);
    assert!(out.output.contains("| 311 | Reykjavik |"));
    assert!(out.output.contains("[stats]"));
    assert!(out.output.contains("rows kept (1 matched the task"));
    assert!(!out.select_applied);
}

#[test]
fn a_table_under_budget_has_the_same_bytes() {
    let t = csv(30, None);
    let out = run(&t, 20_000, "O2", "x");
    assert_eq!(out.output, t);
    // O0 never samples (BM25 selection still may run, as before)
    let big = csv(1500, None);
    assert_ne!(run(&big, 500, "O0", "x").extract_applied, "table_sample");
}

#[test]
fn a_pipe_in_a_sampled_cell_is_escaped() {
    // Task 15: a Markdown pipe table cannot hold a bare `|` in a cell. Every command cell here is a pipeline.
    let mut t = String::from("id,cmd,status\n");
    for i in 0..900 {
        let cmd = if i == 311 { "grep reykjavik | wc -l".to_string() } else { format!("cat part{i} | sort | uniq") };
        t.push_str(&format!("{i},\"{cmd}\",ok\n"));
    }
    let out = run(&t, 500, "O2", "reykjavik");
    assert_eq!(out.kind, "table");
    assert_eq!(out.extract_applied, "table_sample");
    assert!(out.output.contains("| 311 | grep reykjavik \\| wc -l | ok |"), "{}", out.output);
    for line in out.output.lines().filter(|l| l.starts_with("| ")) {
        assert_eq!(line.replace("\\|", "").matches('|').count(), 4, "{line}");
    }
}

#[test]
fn json_is_toon_first_then_sampled_if_still_over() {
    let j = json_records(1200);
    // generous budget: TOON only
    let toon = run(&j, 100_000, "O2", "reykjavik");
    assert_eq!(toon.extract_applied, "toon");
    // tight budget: sampled
    let out = run(&j, 600, "O2", "reykjavik");
    assert_eq!(out.extract_applied, "records_sample");
    assert!(out.output_tokens <= 620, "{}", out.output_tokens);
    assert!(out.output.contains("record number 410"));
    assert!(out.output.contains("records kept (1 matched the task"));
}

#[test]
fn a_secret_in_a_dropped_row_is_still_counted() {
    let t = csv(1500, Some(900));
    let out = run(&t, 500, "O2", "reykjavik");
    assert_eq!(out.extract_applied, "table_sample");
    assert!(!out.output.contains(AWS), "the secret row was meant to be dropped");
    assert!(out.secrets_count >= 1, "secrets: {}", out.secrets_count);
}

#[test]
fn a_task_id_with_a_hyphen_keeps_the_row_that_holds_it() {
    let mut s = String::from("id,region,status,amount\n");
    for i in 0..1500 {
        let id = if i == 777 { "ORD-9000".to_string() } else { format!("ORD-{:04}", i) };
        s.push_str(&format!("{id},Berlin,ok,{}\n", i * 7));
    }
    let out = run(&s, 500, "O2", "What is the region and amount of order ORD-9000?");
    assert!(out.output.contains("ORD-9000"), "{}", &out.output[..300.min(out.output.len())]);
    assert!(out.output.contains("rows kept (1 matched the task"));
    let items: Vec<String> = (0..1500)
        .map(|i| format!("{{\"id\": \"{}\", \"note\": \"record number {i}\"}}", if i == 900 { "REC-77".to_string() } else { format!("REC-{i:04}") }))
        .collect();
    let json = format!("[{}]", items.join(", "));
    let out = run(&json, 500, "O2", "What is the note of record REC-77?");
    assert!(out.output.contains("REC-77"), "{}", &out.output[..300.min(out.output.len())]);
}
