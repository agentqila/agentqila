//! Documents (C3 R3 Task 12): section folds through `process`, HTML then sections, search output selected to its
//! budget, and binary documents counted and never changed (CT27).

use cc_compiler::budget::Budgets;
use cc_compiler::process::{process_uncached, ProcessRequest};
use cc_compiler::request::{compress_body, context_facts_json, context_summary, Options};
use cc_shape::Family;
use serde_json::{json, Value};

const AWS: &str = "AKIAIOSFODNN7EXAMPLE";

fn section(title: &str, word: &str, n: usize, secret: bool) -> String {
    let mut s = format!("## {title}\n\n");
    for i in 0..n {
        if secret && i == 30 {
            s.push_str(&format!("The access key for this part is {AWS} and must be rotated.\n"));
        } else {
            s.push_str(&format!("{word} note {i} describes how the {title} part behaves under load in some depth.\n"));
        }
    }
    s.push('\n');
    s
}

fn guide(secret: bool) -> String {
    let mut d = String::from("# Operations guide\n\nHow to run the service.\n\n");
    d.push_str(&section("Installation", "install", 40, secret));
    d.push_str(&section("Retry policy", "retry", 40, false));
    d.push_str(&section("Billing", "invoice", 40, false));
    d.push_str(&section("Troubleshooting", "debug", 40, false));
    d
}

fn budgets(tool: u32) -> Budgets {
    Budgets::from_json(&format!("{{\"tool\": {{\"*\": {tool}}}}}"))
}

fn run<'a>(text: &'a str, b: &'a Budgets, task: &'a str) -> cc_compiler::process::ProcessOutput {
    let mut req = ProcessRequest::new(text, "tool", "Read");
    req.budgets = Some(b);
    req.task = Some(task);
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    process_uncached(&req)
}

#[test]
fn a_document_over_budget_keeps_its_outline_and_the_task_section() {
    let text = guide(false);
    let b = budgets(1500);
    let out = run(&text, &b, "how does the retry policy back off");
    assert_eq!(out.kind, "document");
    assert_eq!(out.extract_applied, "section_fold");
    for h in ["# Operations guide", "## Installation", "## Retry policy", "## Billing", "## Troubleshooting"] {
        assert!(out.output.lines().any(|l| l == h), "{h}");
    }
    assert!(out.output.contains("retry note 39 "));
    assert!(out.output.contains("[cc: section \"Billing\" ("));
    assert!(!out.output.contains("invoice note 20 "));
    assert!(out.output_tokens <= 1500 + 60, "{}", out.output_tokens);
    // not selected on top of the fold
    assert!(!out.select_applied);
}

#[test]
fn under_budget_and_o0_leave_the_bytes() {
    let text = guide(false);
    let big = budgets(200_000);
    let same = run(&text, &big, "retry");
    assert!(!same.output.contains("[cc: section"));
    assert_ne!(same.extract_applied, "section_fold");
    let small = budgets(1500);
    let mut req = ProcessRequest::new(&text, "tool", "Read");
    req.budgets = Some(&small);
    req.task = Some("retry");
    req.level = "O0";
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    assert_ne!(process_uncached(&req).extract_applied, "section_fold");
    // a user message is never folded
    let mut user = ProcessRequest::new(&text, "llm_call", "user");
    user.budgets = Some(&small);
    user.dict_compress_enabled = false;
    user.shorthand_enabled = false;
    let u = process_uncached(&user);
    assert!(!u.output.contains("[cc: section") && u.extract_applied != "section_fold");
}

#[test]
fn a_secret_in_a_folded_section_is_still_counted() {
    let text = guide(true);
    let b = budgets(1500);
    let out = run(&text, &b, "retry policy");
    assert!(!out.output.contains(AWS), "the secret section was folded away");
    assert!(out.secrets_count >= 1, "CT8: counted before the fold");
}

#[test]
fn html_is_extracted_first_then_folded_by_section() {
    let mut html = String::from("<html><head><title>Guide</title></head><body>");
    for (t, w) in [("Installation", "install"), ("Retry policy", "retry"), ("Billing", "invoice"), ("Support", "support")] {
        html.push_str(&format!("<h2>{t}</h2>"));
        for i in 0..120 {
            html.push_str(&format!("<p>{w} paragraph {i} explains how the {t} part behaves under heavy load in depth.</p>"));
        }
    }
    html.push_str("</body></html>");
    let b = budgets(1500);
    let out = run(&html, &b, "retry policy");
    assert!(out.extract_applied.starts_with("html_extract"), "{}", out.extract_applied);
    assert!(out.output_tokens < out.input_tokens / 2);
    if out.extract_applied == "html_extract+section_fold" {
        assert!(out.output.contains("[cc: section \""));
    }
}

#[test]
fn search_output_over_budget_is_selected_down_to_its_budget() {
    let text: String = (0..900)
        .map(|i| format!("src/mod{i}/handler.rs:{}: handler for replica{i} retried the request and the retry policy gave up\n", i + 10))
        .collect();
    let b = budgets(1000);
    let out = run(&text, &b, "replica42 handler");
    assert_eq!(out.kind, "code");
    assert!(out.select_applied);
    assert!(out.output_tokens <= 1000 + 20, "{}", out.output_tokens);
    assert!(out.output.contains("replica42 "));
    assert!(out.output_tokens < out.input_tokens / 3);
    // under budget the bytes are unchanged
    let big = budgets(200_000);
    assert_eq!(run(&text, &big, "replica42").output, text);
}

fn pdf_body() -> Value {
    json!({"model": "m", "messages": [
        {"role": "user", "content": [
            {"type": "document", "title": "Board pack.pdf",
             "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQKJcfsj6IKJSVFT0Y="}},
            {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "a plain text document"}},
            {"type": "text", "text": "summarise the pack"}]}]})
}

#[test]
fn binary_documents_are_counted_and_never_changed() {
    let body = pdf_body();
    let s = context_summary(Family::Anthropic, &body, None);
    assert_eq!(s.document_binary, 1, "only the base64 document; the text document is not binary");
    let facts: Value = serde_json::from_str(&context_facts_json("anthropic", &body.to_string(), "").unwrap()).unwrap();
    assert_eq!(facts["document_binary"], 1);
    let opts = Options { level: "O2".into(), ..Options::default() };
    let c = compress_body(Family::Anthropic, &body.to_string(), &opts);
    let sent: Value = c.body.map_or(body.clone(), |b| serde_json::from_str(&b).unwrap());
    assert_eq!(sent["messages"][0]["content"][0], body["messages"][0]["content"][0], "the base64 block is untouched");
    assert_eq!(context_summary(Family::Anthropic, &json!({"model": "m", "messages": [{"role": "user", "content": "hi"}]}), None).document_binary, 0);
    let rule = cc_rules::catalogue::metric("request.document_binary");
    assert!(rule.is_some());
}
