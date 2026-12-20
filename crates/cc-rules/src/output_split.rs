//! Splits a model call's output tokens into thinking, acting (tool calls) and answering (text), and classifies the
//! calling harness from its User-Agent.
//!
//! Exact where the provider reports reasoning tokens (OpenAI chat and Responses, Gemini); estimated for Anthropic,
//! which bills thinking inside `output_tokens` without a split: thinking is the residual after the text and tool
//! blocks, whose bytes the host counted. Only counts are handled here, never content.
use crate::cost::UsageRow;
use serde_json::Value;

/// Bytes per token used to estimate text and tool-call blocks (the rule the proxy already uses).
pub const BYTES_PER_TOKEN: u64 = 4;

/// Bytes seen per output block type of one call, as counted by the host while reading the reply.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct BlockBytes {
    /// Bytes of visible thinking (informational; Anthropic thinking is the residual, not these bytes).
    pub thinking: u64,
    /// Bytes of text blocks.
    pub text: u64,
    /// Bytes of tool-call blocks.
    pub tool: u64,
    /// A thinking block (including redacted or omitted) was seen.
    pub thinking_seen: bool,
}

/// How the split was obtained.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Basis {
    /// The provider reported the thinking tokens.
    Reported,
    /// Thinking is a residual estimate.
    Estimated,
    /// No usage, nothing split.
    None,
}

impl Basis {
    /// The stored label.
    pub fn as_str(self) -> &'static str {
        match self {
            Basis::Reported => "reported",
            Basis::Estimated => "estimated",
            Basis::None => "none",
        }
    }
}

/// Output tokens by kind; `thinking + text + tool` is the call's `output_tokens`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OutputSplit {
    /// Thinking tokens.
    pub thinking: u64,
    /// Answering (text) tokens.
    pub text: u64,
    /// Acting (tool call) tokens.
    pub tool: u64,
    /// How the split was obtained.
    pub basis: Basis,
}

impl OutputSplit {
    const NONE: OutputSplit = OutputSplit { thinking: 0, text: 0, tool: 0, basis: Basis::None };

    /// Dollars of the output price (per million tokens) for thinking, acting and answering, in that order.
    pub fn usd(&self, output_price_per_m: f64) -> (f64, f64, f64) {
        output_split_usd(output_price_per_m, self)
    }
}

/// Dollars for (thinking, acting, answering) at `output_price_per_m` USD per million output tokens.
pub fn output_split_usd(output_price_per_m: f64, split: &OutputSplit) -> (f64, f64, f64) {
    let f = |t: u64| t as f64 * output_price_per_m / 1e6;
    (f(split.thinking), f(split.tool), f(split.text))
}

/// `total` shared between two parts by the ratio `a : b`, rounded to nearest; everything to `a` when both are zero.
fn share(total: u64, a: u64, b: u64) -> (u64, u64) {
    let sum = a as u128 + b as u128;
    if sum == 0 {
        return (total, 0);
    }
    let first = ((total as u128 * a as u128 * 2 + sum) / (sum * 2)) as u64;
    let first = first.min(total);
    (first, total - first)
}

fn count(usage: &Value, path: &[&str]) -> u64 {
    let mut v = usage;
    for k in path {
        match v.get(k) {
            Some(n) => v = n,
            None => return 0,
        }
    }
    crate::cost::py_int(Some(v)).unwrap_or(0).max(0) as u64
}

/// Splits the output of one call. `family` is a provider family name (`anthropic`, `openai_chat`, `openai_responses`,
/// `gemini`, ...); `usage_json` is the provider's usage object (Gemini: `usageMetadata` or the flat object itself).
/// Unparseable or empty usage gives an all-zero split with basis `none`. The three parts always sum to `output_tokens`.
pub fn split_output(family: &str, usage_json: &str, blocks: &BlockBytes) -> OutputSplit {
    let Ok(mut usage) = serde_json::from_str::<Value>(usage_json) else { return OutputSplit::NONE };
    if !usage.is_object() {
        return OutputSplit::NONE;
    }
    if let Some(meta) = usage.get("usageMetadata").filter(|m| m.is_object()) {
        usage = meta.clone();
    }
    let Some(fam) = cc_shape::Family::parse(family) else { return OutputSplit::NONE };
    let output = UsageRow::from_usage_family(fam, &usage).output.max(0) as u64;
    if output == 0 {
        return OutputSplit::NONE;
    }
    let reported = match fam {
        cc_shape::Family::OpenaiChat => Some(count(&usage, &["completion_tokens_details", "reasoning_tokens"])),
        cc_shape::Family::OpenaiResponses => Some(count(&usage, &["output_tokens_details", "reasoning_tokens"])),
        cc_shape::Family::Gemini => Some(count(&usage, &["thoughtsTokenCount"])),
        _ => None,
    };
    if let Some(r) = reported {
        let thinking = r.min(output);
        let (text, tool) = share(output - thinking, blocks.text, blocks.tool);
        return OutputSplit { thinking, text, tool, basis: Basis::Reported };
    }
    let est_text = blocks.text / BYTES_PER_TOKEN;
    let est_tool = blocks.tool / BYTES_PER_TOKEN;
    if !blocks.thinking_seen {
        let (text, tool) = share(output, blocks.text, blocks.tool);
        return OutputSplit { thinking: 0, text, tool, basis: Basis::Estimated };
    }
    let est = est_text + est_tool;
    if est >= output {
        let (text, tool) = share(output, est_text, est_tool);
        return OutputSplit { thinking: 0, text, tool, basis: Basis::Estimated };
    }
    OutputSplit { thinking: output - est, text: est_text, tool: est_tool, basis: Basis::Estimated }
}

/// Longest User-Agent looked at; anything longer is not a client name.
const MAX_UA: usize = 512;

/// The calling harness from its User-Agent: one of a fixed set of labels, never the raw string. Case-insensitive
/// whole-word match on a fixed table (a hit starts at the beginning or after a non-alphanumeric byte, and a needle that
/// ends in a letter or digit also ends at the end or before a non-alphanumeric byte, so `decline` is not `cline`); unknown, empty or over-long values are `other`.
pub fn classify_harness(user_agent: &str) -> &'static str {
    if user_agent.is_empty() || user_agent.len() > MAX_UA {
        return "other";
    }
    const TABLE: &[(&str, &str)] = &[
        ("claude-cli", "claude-code"),
        ("claude-code", "claude-code"),
        ("claude_code", "claude-code"),
        ("codex", "codex"),
        ("cursor", "cursor"),
        ("cline", "cline"),
        ("aider", "aider"),
        ("opencode", "opencode"),
        ("anthropic/", "sdk"),
        ("openai/", "sdk"),
        ("anthropic-", "sdk"),
        ("openai-", "sdk"),
        ("google-genai", "sdk"),
        ("langchain", "sdk"),
    ];
    let ua = user_agent.to_ascii_lowercase();
    TABLE.iter().find(|(needle, _)| contains_word(&ua, needle)).map_or("other", |(_, label)| label)
}

/// `needle` occurs in `hay` at a word boundary (see `classify_harness`). Both are lower-case ASCII.
fn contains_word(hay: &str, needle: &str) -> bool {
    let (h, n) = (hay.as_bytes(), needle.as_bytes());
    let ends_alnum = n.last().is_some_and(u8::is_ascii_alphanumeric);
    hay.match_indices(needle).any(|(i, _)| {
        let before_ok = i == 0 || !h[i - 1].is_ascii_alphanumeric();
        let after_ok = !ends_alnum || h.get(i + n.len()).map_or(true, |b| !b.is_ascii_alphanumeric());
        before_ok && after_ok
    })
}

/// `split_output` for bindings: `blocks_json` is `{"thinking","text","tool","thinking_seen"}` (missing keys are zero or
/// false); the result is JSON with `thinking_tokens`, `text_tokens`, `tool_tokens` and `output_split_basis`.
/// `Err("bad_blocks")` when `blocks_json` is not a JSON object.
pub fn split_output_json(family: &str, usage_json: &str, blocks_json: &str) -> Result<String, &'static str> {
    let v: Value = serde_json::from_str(blocks_json).map_err(|_| "bad_blocks")?;
    if !v.is_object() {
        return Err("bad_blocks");
    }
    let n = |k: &str| crate::cost::py_int(v.get(k)).unwrap_or(0).max(0) as u64;
    let blocks = BlockBytes {
        thinking: n("thinking"),
        text: n("text"),
        tool: n("tool"),
        thinking_seen: v.get("thinking_seen").and_then(Value::as_bool).unwrap_or(false),
    };
    let s = split_output(family, usage_json, &blocks);
    Ok(serde_json::json!({
        "thinking_tokens": s.thinking, "text_tokens": s.text, "tool_tokens": s.tool, "output_split_basis": s.basis.as_str(),
    })
    .to_string())
}
