//! Sampling of tables and JSON record arrays (C3 R3 Task 13).

use cc_hir::estimate_tokens;
use cc_middleend::sample::{sample_records, sample_table};
use serde_json::{json, Value};

fn csv(n: usize) -> String {
    let mut s = String::from("id,region,status,amount\n");
    for i in 0..n {
        let region = if i == 311 || i == 702 { "Reykjavik" } else { "Berlin" };
        s.push_str(&format!("{i},{region},ok,{}\n", i * 7));
    }
    s
}

fn encode(v: &Value) -> String {
    // A stand-in for TOON: one line per record.
    match v {
        Value::Array(a) => a.iter().map(|r| r.to_string()).collect::<Vec<_>>().join("\n"),
        Value::Object(m) => m.iter().map(|(k, v)| format!("{k}: {}", encode(v))).collect::<Vec<_>>().join("\n"),
        other => other.to_string(),
    }
}

fn records(n: usize) -> Value {
    Value::Array(
        (0..n)
            .map(|i| json!({"id": i, "city": if i == 410 { "Reykjavik" } else { "Berlin" }, "note": format!("record number {i}")}))
            .collect(),
    )
}

#[test]
fn under_budget_a_table_is_unchanged() {
    let t = csv(40);
    assert!(sample_table(&t, Some("reykjavik"), estimate_tokens(&t)).is_none());
    assert!(sample_table(&t, None, 100_000).is_none());
}

#[test]
fn an_over_budget_table_keeps_header_stats_task_rows_and_the_ends() {
    let t = csv(1000);
    let s = sample_table(&t, Some("rows for reykjavik"), 400).unwrap();
    assert!(estimate_tokens(&s.text) <= 400, "{}", estimate_tokens(&s.text));
    assert!(s.text.contains("| id | region | status | amount |"));
    assert!(s.text.contains("[stats]"));
    assert!(s.text.contains("| 311 | Reykjavik | ok | 2177 |"));
    assert!(s.text.contains("| 702 | Reykjavik | ok | 4914 |"));
    assert!(s.text.contains("| 0 | Berlin | ok | 0 |"));
    assert!(s.text.contains("| 999 | Berlin | ok | 6993 |"));
    assert_eq!(s.total_rows, 1000);
    assert_eq!(s.matched_rows, 2);
    assert!(s.kept_rows > 4 && s.kept_rows < 1000);
    assert!(s.text.contains(&format!("[cc: {} of 1000 rows kept (2 matched the task", s.kept_rows)), "{}", s.text);
    // a bigger budget keeps more rows
    let more = sample_table(&t, Some("reykjavik"), 1200).unwrap();
    assert!(more.kept_rows > s.kept_rows);
}

#[test]
fn table_sampling_is_deterministic_and_ties_go_by_row_order() {
    let t = csv(500);
    let a = sample_table(&t, Some("berlin"), 300).unwrap();
    let b = sample_table(&t, Some("berlin"), 300).unwrap();
    assert_eq!(a, b);
    // every row but two matches "berlin" equally: the earliest rows win
    assert!(a.text.contains("| 1 | Berlin |") && a.text.contains("| 2 | Berlin |"));
    assert!(!a.text.contains("| 450 | Berlin |"));
}

#[test]
fn a_markdown_table_is_sampled_with_its_header() {
    let mut t = String::from("| name | score |\n|---|---|\n");
    for i in 0..400 {
        t.push_str(&format!("| player{i} | {} |\n", i % 97));
    }
    let s = sample_table(&t, Some("player250"), 200).unwrap();
    assert!(s.text.contains("| name | score |"));
    assert!(s.text.contains("| player250 |"));
    assert!(estimate_tokens(&s.text) <= 200);
}

#[test]
fn text_that_is_not_a_table_is_left_alone() {
    let prose = "word ".repeat(3000);
    assert!(sample_table(&prose, None, 100).is_none());
    assert!(sample_table("a,b\n1,2\n", None, 1).is_none()); // fewer than 3 rows
}

#[test]
fn records_are_sampled_to_the_budget_with_a_note() {
    let v = records(800);
    let s = sample_records(&v, Some("reykjavik"), 500, &encode).unwrap();
    assert!(estimate_tokens(&s.text) <= 500, "{}", estimate_tokens(&s.text));
    assert!(s.text.contains("record number 410"));
    assert!(s.text.contains("record number 0\""));
    assert!(s.text.contains("record number 799"));
    assert_eq!(s.total, 800);
    assert_eq!(s.matched, 1);
    let last = s.text.lines().last().unwrap();
    assert_eq!(
        last,
        format!(
            "[cc: {} of 800 records kept (1 matched the task, then first and last records); {} dropped]",
            s.kept,
            800 - s.kept
        )
    );
    // order is kept
    assert!(s.text.find("number 0\"").unwrap() < s.text.find("number 410\"").unwrap());
    assert_eq!(s, sample_records(&v, Some("reykjavik"), 500, &encode).unwrap());
}

#[test]
fn records_under_budget_or_not_records_give_none() {
    let v = records(10);
    assert!(sample_records(&v, None, 100_000, &encode).is_none());
    assert!(sample_records(&json!({"a": 1}), None, 1, &encode).is_none());
    assert!(sample_records(&json!([1, 2, 3, 4]), None, 1, &encode).is_none());
    assert!(sample_records(&records(2), None, 1, &encode).is_none());
}

#[test]
fn a_wrapped_record_array_keeps_the_other_fields() {
    let v = json!({"total": 800, "items": records(800)});
    let s = sample_records(&v, None, 500, &encode).unwrap();
    assert!(s.text.contains("total: 800"));
    assert!(s.text.contains("first and last records"));
    assert!(s.kept < 800);
}

#[test]
fn a_pipe_in_a_cell_is_escaped_in_a_sampled_table() {
    // 600 rows, every command cell holds a pipe: none may read as a column separator (C3 R3 Task 15)
    let mut t = String::from("id,cmd,status\n");
    for i in 0..600 {
        let cmd = if i == 300 { "grep reykjavik | wc -l".to_string() } else { format!("ls dir{i} | head") };
        t.push_str(&format!("{i},\"{cmd}\",ok\n"));
    }
    let s = sample_table(&t, Some("reykjavik"), 400).unwrap();
    assert!(s.text.contains("| 300 | grep reykjavik \\| wc -l | ok |"), "{}", s.text);
    assert!(s.text.contains("| 0 | ls dir0 \\| head | ok |"), "{}", s.text);
    for line in s.text.lines().filter(|l| l.starts_with("| ")) {
        assert_eq!(line.replace("\\|", "").matches('|').count(), 4, "{line}");
    }
}
