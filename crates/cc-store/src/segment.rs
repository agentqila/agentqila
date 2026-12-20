//! Segment types: the atomic unit of the fold/expand system.

use cc_hir::estimate_tokens;
use serde::{Deserialize, Serialize};
use std::sync::Arc;

/// Content-addressed segment identifier (blake3 hash, 32 bytes).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SegmentId(pub [u8; 32]);

impl SegmentId {
    /// Compute a SegmentId from content.
    pub fn from_content(content: &str) -> Self {
        let hash = blake3::hash(content.as_bytes());
        Self(*hash.as_bytes())
    }
}

/// Session-scoped short reference ID (r1, r2, ...).
pub type RefId = u32;

/// Index into a segment's sentences for Extract views.
pub type SentenceIdx = u32;

/// Where the content originated.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum Source {
    /// System prompt or instructions.
    System,
    /// User message.
    User,
    /// Assistant response.
    Assistant,
    /// Tool call result.
    Tool {
        /// Tool name.
        name: String,
    },
    /// Retrieved/RAG content.
    Retrieved {
        /// Source URL, if available.
        url: Option<String>,
    },
}

/// Content type classification.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Kind {
    /// Natural language text.
    Prose,
    /// Structured logs, stack traces.
    Log,
    /// JSON/API response.
    Json,
    /// Source code.
    Code,
    /// Tabular data.
    Table,
    /// System prompt, constraints (never fold).
    Instruction,
    /// Pleasantries, restated questions (always drop first).
    Filler,
    /// Tool definitions.
    ToolSchema,
}

/// Compression strategy — configurable per deployment.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[derive(Default)]
pub enum Strategy {
    /// BM25 only — no model, fastest, fully private (default).
    #[default]
    None,
    /// BM25 + local small language model (Candle/Ollama).
    Slm,
    /// BM25 + API-based LLM (OpenAI/Anthropic).
    Llm,
    /// SLM summarizes, LLM verifies — best quality.
    SlmLlm,
}


/// Agent operating mode — determines how the planner scores content.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[derive(Default)]
pub enum AgentMode {
    /// Conversational — time decay applies, old turns fold aggressively.
    #[default]
    Chat,
    /// Deep task — no time decay, task-scoped relevance, ledger never folds.
    DeepTask,
}


/// Configuration for tiered compression.
#[derive(Debug, Clone)]
pub struct CompressionConfig {
    /// Which strategy to use.
    pub strategy: Strategy,
    /// Agent operating mode.
    pub mode: AgentMode,
    /// SLM model identifier (HF model ID or Ollama model name).
    pub slm_model: String,
    /// LLM provider and model (e.g. "openai:gpt-4o-mini").
    pub llm_model: String,
    /// Max tokens for SLM/LLM summary output.
    pub summary_budget: u32,
    /// Whether to verify SLM output with LLM.
    pub verify: bool,
}

impl Default for CompressionConfig {
    fn default() -> Self {
        Self {
            strategy: Strategy::None,
            mode: AgentMode::Chat,
            slm_model: "qwen2:0.5b".to_string(),
            llm_model: "openai:gpt-4o-mini".to_string(),
            summary_budget: 500,
            verify: true,
        }
    }
}

/// A rendering of a segment at a specific detail level.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum View {
    /// Complete original content.
    Full,
    /// BM25/TextRank selected sentences (indices into sentences).
    Extract(Vec<SentenceIdx>),
    /// Model-generated summary (SLM or LLM). Between Extract and Header.
    Summary(String),
    /// One-line summary.
    Header(String),
    /// Just a ref marker (~15 tokens).
    Ref,
}

impl View {
    /// Estimated token cost for this view given the segment's full token count.
    pub fn token_cost(&self, full_tokens: u32) -> u32 {
        match self {
            View::Full => full_tokens,
            View::Extract(indices) => {
                // Rough: each sentence ~20 tokens average
                (indices.len() as u32 * 20).min(full_tokens)
            }
            View::Summary(text) => estimate_tokens(text),
            View::Header(_) => 15,
            View::Ref => 15,
        }
    }

    /// Demotion order: Full=4 > Extract=3 > Summary=2 > Header=1 > Ref=0.
    pub fn level(&self) -> u8 {
        match self {
            View::Full => 4,
            View::Extract(_) => 3,
            View::Summary(_) => 2,
            View::Header(_) => 1,
            View::Ref => 0,
        }
    }
}

/// A content segment — the atomic unit of the fold/expand system.
#[derive(Debug, Clone)]
pub struct Segment {
    /// Content-addressed identifier.
    pub id: SegmentId,
    /// Where the content came from.
    pub source: Source,
    /// Conversation turn number.
    pub turn: u32,
    /// Content type.
    pub kind: Kind,
    /// Fold priority (0 = never fold).
    pub priority: u8,
    /// Token count of full content.
    pub tokens: u32,
    /// Full original content.
    pub raw: Arc<str>,
    /// Precomputed views (populated by view builder).
    pub views: Vec<View>,
    /// Assigned ref ID (set when added to store).
    pub ref_id: Option<RefId>,
    /// Unix timestamp when this segment was created.
    pub created_at: f64,
    /// Whether this segment is relevant to the current task (deep agent mode).
    /// Set by the task ledger or BM25 scoring against the task description.
    pub task_relevant: bool,
}

impl Segment {
    /// Create a new segment from content.
    pub fn new(content: &str, source: Source, turn: u32, priority: u8) -> Self {
        let kind = classify_kind(content);
        Self {
            id: SegmentId::from_content(content),
            source,
            turn,
            kind,
            priority,
            tokens: estimate_tokens(content),
            raw: Arc::from(content),
            views: vec![View::Full],
            ref_id: None,
            created_at: std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0),
            task_relevant: false,
        }
    }
}

/// Persistent task state that survives all folding (priority 0, never demoted).
///
/// Updated after each agent step. The LLM always sees the current task state
/// even when individual tool results are folded to ref markers.
#[derive(Debug, Clone, Default)]
pub struct TaskLedger {
    /// What the agent is trying to accomplish.
    pub task: String,
    /// Current status.
    pub status: String,
    /// Key findings accumulated during the task.
    pub findings: Vec<String>,
    /// Decisions made.
    pub decisions: Vec<String>,
    /// Key values extracted (name → value).
    pub key_values: Vec<(String, String)>,
    /// What's still pending.
    pub pending: Vec<String>,
    /// Files/URLs checked.
    pub checked: Vec<String>,
}

impl TaskLedger {
    /// Create a new ledger for a task.
    pub fn new(task: &str) -> Self {
        Self {
            task: task.to_string(),
            status: "starting".to_string(),
            ..Default::default()
        }
    }

    /// Add a finding.
    pub fn add_finding(&mut self, finding: &str) {
        self.findings.push(finding.to_string());
    }

    /// Add a key-value fact.
    pub fn add_kv(&mut self, key: &str, value: &str) {
        // Update existing or add new
        if let Some(existing) = self.key_values.iter_mut().find(|(k, _)| k == key) {
            existing.1 = value.to_string();
        } else {
            self.key_values.push((key.to_string(), value.to_string()));
        }
    }

    /// Mark an item as checked.
    pub fn mark_checked(&mut self, item: &str) {
        if !self.checked.contains(&item.to_string()) {
            self.checked.push(item.to_string());
        }
        self.pending.retain(|p| p != item);
    }

    /// Render the ledger as a compact text block (always included in context).
    pub fn render(&self) -> String {
        let mut lines = Vec::new();
        lines.push("[ledger]".to_string());
        lines.push(format!("task: {}", self.task));
        lines.push(format!("status: {}", self.status));

        if !self.findings.is_empty() {
            lines.push(format!("findings: {}", self.findings.len()));
            for f in &self.findings {
                lines.push(format!("  - {}", f));
            }
        }

        if !self.key_values.is_empty() {
            for (k, v) in &self.key_values {
                lines.push(format!("{}: {}", k, v));
            }
        }

        if !self.decisions.is_empty() {
            lines.push("decisions:".to_string());
            for d in &self.decisions {
                lines.push(format!("  - {}", d));
            }
        }

        if !self.pending.is_empty() {
            lines.push(format!("pending: {}", self.pending.join(", ")));
        }

        if !self.checked.is_empty() {
            lines.push(format!("checked: {}", self.checked.join(", ")));
        }

        lines.push("[/ledger]".to_string());
        lines.join("\n")
    }

    /// Token cost of the rendered ledger.
    pub fn tokens(&self) -> u32 {
        estimate_tokens(&self.render())
    }
}

/// Classify content into a Kind using heuristics.
pub fn classify_kind(text: &str) -> Kind {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Kind::Prose;
    }

    // Code: has code fences
    if trimmed.contains("```") || trimmed.contains("~~~") {
        return Kind::Code;
    }

    // JSON: starts with { or [ and ends with matching bracket
    if (trimmed.starts_with('{') && trimmed.ends_with('}'))
        || (trimmed.starts_with('[') && trimmed.ends_with(']'))
    {
        return Kind::Json;
    }

    // Table: multiple lines all containing pipes
    let lines: Vec<&str> = trimmed.lines().collect();
    if lines.len() >= 2 && lines.iter().all(|l| l.contains('|')) {
        return Kind::Table;
    }

    // Log: lines with timestamps (YYYY-MM-DD or [YYYY...)
    let timestamp_lines = lines.iter().filter(|l| {
        let t = l.trim();
        t.len() > 20
            && (t.chars().take(4).all(|c| c.is_ascii_digit())
                && t.chars().nth(4) == Some('-')
                || t.starts_with('[')
                    && t[1..].chars().take(4).all(|c| c.is_ascii_digit()))
    }).count();
    if lines.len() >= 2 && timestamp_lines * 2 >= lines.len() {
        return Kind::Log;
    }

    // Filler: short pleasantries
    let lower = trimmed.to_lowercase();
    let filler_patterns = [
        "sure, here",
        "i hope this helps",
        "here's what i found",
        "let me know if",
        "happy to help",
        "is there anything else",
        "of course!",
        "certainly!",
        "absolutely!",
    ];
    if trimmed.len() < 80 && filler_patterns.iter().any(|p| lower.contains(p)) {
        return Kind::Filler;
    }

    Kind::Prose
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn segment_id_from_content() {
        let id1 = SegmentId::from_content("hello world");
        let id2 = SegmentId::from_content("hello world");
        let id3 = SegmentId::from_content("different");
        assert_eq!(id1, id2, "same content = same id");
        assert_ne!(id1, id3, "different content = different id");
    }

    #[test]
    fn segment_id_from_empty() {
        let id = SegmentId::from_content("");
        assert_eq!(SegmentId::from_content(""), id, "empty is stable");
    }

    #[test]
    fn classify_code() {
        assert_eq!(classify_kind("```python\nprint('hello')\n```"), Kind::Code);
    }

    #[test]
    fn classify_json() {
        assert_eq!(classify_kind("{\"key\": \"value\"}"), Kind::Json);
        assert_eq!(classify_kind("[{\"a\": 1}]"), Kind::Json);
    }

    #[test]
    fn classify_log() {
        assert_eq!(
            classify_kind("2026-09-29 10:00:00 ERROR something failed\n2026-09-29 10:00:01 INFO retrying"),
            Kind::Log
        );
    }

    #[test]
    fn classify_table() {
        assert_eq!(
            classify_kind("| Name | Age |\n|------|-----|\n| Alice | 30 |"),
            Kind::Table
        );
    }

    #[test]
    fn classify_filler() {
        assert_eq!(classify_kind("Sure, here's what I found:"), Kind::Filler);
        assert_eq!(classify_kind("I hope this helps!"), Kind::Filler);
    }

    #[test]
    fn classify_prose() {
        assert_eq!(
            classify_kind("India beat West Indies by 8 wickets in the first ODI."),
            Kind::Prose
        );
    }

    #[test]
    fn segment_token_count() {
        let seg = Segment::new("hello world test content", Source::User, 1, 5);
        assert!(seg.tokens > 0);
        assert_eq!(seg.tokens, cc_hir::estimate_tokens("hello world test content"));
    }

    #[test]
    fn view_token_cost() {
        assert_eq!(View::Full.token_cost(100), 100);
        assert_eq!(View::Ref.token_cost(100), 15); // ref marker ~15 tokens
    }
}
