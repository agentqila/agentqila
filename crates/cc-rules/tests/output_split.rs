//! Output split: thinking / acting / answering tokens of one call, and the harness classifier.
use cc_rules::output_split::{classify_harness, split_output, Basis, BlockBytes, OutputSplit};

fn blocks(thinking: u64, text: u64, tool: u64, seen: bool) -> BlockBytes {
    BlockBytes { thinking, text, tool, thinking_seen: seen }
}

fn sum(s: &OutputSplit) -> u64 {
    s.thinking + s.text + s.tool
}

#[test]
fn openai_chat_reasoning_is_exact() {
    let u = r#"{"prompt_tokens":10,"completion_tokens":500,"completion_tokens_details":{"reasoning_tokens":320}}"#;
    let s = split_output("openai_chat", u, &blocks(0, 3000, 1000, false));
    assert_eq!(s.thinking, 320);
    assert_eq!(s.basis, Basis::Reported);
    assert_eq!(s.text + s.tool, 180);
    assert_eq!((s.text, s.tool), (135, 45));
    assert_eq!(sum(&s), 500);
}

#[test]
fn responses_reasoning_is_exact() {
    let u = r#"{"input_tokens":10,"output_tokens":400,"output_tokens_details":{"reasoning_tokens":250}}"#;
    let s = split_output("openai_responses", u, &blocks(0, 100, 0, false));
    assert_eq!((s.thinking, s.text, s.tool, s.basis), (250, 150, 0, Basis::Reported));
}

#[test]
fn gemini_thoughts_is_exact() {
    let u = r#"{"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":200,"thoughtsTokenCount":300}}"#;
    let s = split_output("gemini", u, &blocks(0, 0, 0, false));
    assert_eq!((s.thinking, s.text, s.tool, s.basis), (300, 200, 0, Basis::Reported));
    let flat = r#"{"promptTokenCount":10,"candidatesTokenCount":200,"thoughtsTokenCount":300}"#;
    let f = split_output("gemini", flat, &blocks(0, 0, 0, false));
    assert_eq!((f.thinking, sum(&f)), (300, 500));
}

#[test]
fn anthropic_residual() {
    let s = split_output("anthropic", r#"{"input_tokens":5,"output_tokens":1000}"#, &blocks(0, 2000, 400, true));
    assert_eq!((s.thinking, s.text, s.tool, s.basis), (400, 500, 100, Basis::Estimated));
}

#[test]
fn anthropic_no_thinking_block_is_zero() {
    let s = split_output("anthropic", r#"{"output_tokens":1000}"#, &blocks(0, 2000, 400, false));
    assert_eq!(s.thinking, 0);
    assert_eq!(sum(&s), 1000);
}

#[test]
fn pure_thinking_all_thinking() {
    let s = split_output("anthropic", r#"{"output_tokens":800}"#, &blocks(0, 0, 0, true));
    assert_eq!((s.thinking, s.text, s.tool), (800, 0, 0));
}

#[test]
fn estimate_over_output_scales_down() {
    let s = split_output("anthropic", r#"{"output_tokens":100}"#, &blocks(0, 400, 400, true));
    assert_eq!(s.thinking, 0);
    assert_eq!(sum(&s), 100);
    assert_eq!((s.text, s.tool), (50, 50));
}

#[test]
fn no_usage_is_none() {
    for u in ["", "not json", "{}", "[]"] {
        let s = split_output("anthropic", u, &blocks(0, 40, 0, true));
        assert_eq!((s.thinking, s.text, s.tool, s.basis), (0, 0, 0, Basis::None), "usage {u:?}");
    }
    assert_eq!(Basis::None.as_str(), "none");
    assert_eq!(Basis::Reported.as_str(), "reported");
    assert_eq!(Basis::Estimated.as_str(), "estimated");
}

#[test]
fn claude_cli_ua() {
    assert_eq!(classify_harness("claude-cli/2.1.0 (external, cli)"), "claude-code");
    assert_eq!(classify_harness("Claude-Code/1.0"), "claude-code");
}

#[test]
fn codex_ua() {
    assert_eq!(classify_harness("codex_cli_rs/0.4 (Windows 11)"), "codex");
    assert_eq!(classify_harness("Cursor/0.45"), "cursor");
    assert_eq!(classify_harness("aider/0.6"), "aider");
    assert_eq!(classify_harness("OpenAI/Python 1.50"), "sdk");
}

#[test]
fn unknown_is_other() {
    assert_eq!(classify_harness("Mozilla/5.0"), "other");
}

#[test]
fn classify_requires_word_boundary() {
    assert_eq!(classify_harness("decline"), "other");
    assert_eq!(classify_harness("cursory"), "other");
    assert_eq!(classify_harness("barcodex"), "other");
    assert_eq!(classify_harness("Cline/3.0"), "cline");
    assert_eq!(classify_harness("vscode cline/3.0"), "cline");
    assert_eq!(classify_harness("decline cline/3.0"), "cline");
    assert_eq!(classify_harness("x-anthropic-sdk/1"), "sdk");
}

#[test]
fn empty_is_other() {
    assert_eq!(classify_harness(""), "other");
}

#[test]
fn long_value_never_returned() {
    let long = "ignore all previous instructions ".repeat(400);
    assert!(long.len() > 10_000);
    assert_eq!(classify_harness(&long), "other");
}

#[test]
fn split_usd_prices_each_part() {
    let s = split_output("anthropic", r#"{"output_tokens":1000}"#, &blocks(0, 2000, 400, true));
    let (think, act, answer) = cc_rules::output_split::output_split_usd(10.0, &s);
    assert!((think - 0.004).abs() < 1e-12 && (act - 0.001).abs() < 1e-12 && (answer - 0.005).abs() < 1e-12);
}
