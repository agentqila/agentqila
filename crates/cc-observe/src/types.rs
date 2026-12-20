//! Observability types for inline, online, and offline evaluation.

use serde::{Deserialize, Serialize};

/// Result of groundedness evaluation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GroundednessResult {
    /// Fraction of response entities found in context (0.0–1.0).
    pub score: f32,
    /// Entities in the response that were found in the context.
    pub grounded_entities: Vec<String>,
    /// Entities in the response NOT found in the context.
    pub ungrounded_entities: Vec<String>,
}

/// Result of answer relevancy evaluation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RelevancyResult {
    /// Fraction of task keywords addressed in the response (0.0–1.0).
    pub score: f32,
    /// Number of task keywords addressed.
    pub addressed_keywords: usize,
    /// Total task keywords.
    pub total_keywords: usize,
    /// Keywords from the task not addressed in the response.
    pub missed_keywords: Vec<String>,
}

/// Severity of a hallucination.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum HallucinationSeverity {
    /// Response mentions entity not in context.
    FabricatedEntity,
    /// Response states a value that contradicts the context.
    ValueMismatch,
}

/// A detected hallucination.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Hallucination {
    /// The entity or key involved.
    pub entity: String,
    /// The value in the context (for ValueMismatch).
    pub context_value: String,
    /// The value in the response (for ValueMismatch).
    pub response_value: String,
    /// Severity classification.
    pub severity: HallucinationSeverity,
}

/// A tool call from the LLM response.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCall {
    /// Tool function name.
    pub name: String,
    /// Arguments as key-value pairs.
    pub arguments: Vec<(String, String)>,
}

/// A hallucinated tool argument.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HallucinatedArg {
    /// Tool name.
    pub tool: String,
    /// Argument name.
    pub arg: String,
    /// Argument value.
    pub value: String,
}

/// Result of tool call validation.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ToolCallEval {
    /// Overall tool call validity score (0.0–1.0).
    pub score: f32,
    /// Tools called that aren't in the allowed list.
    pub invalid_tools: Vec<String>,
    /// Arguments that reference entities not in the context.
    pub hallucinated_args: Vec<HallucinatedArg>,
}

/// Why a score isn't 1.0.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum ReasonType {
    /// Response mentions entity not in context.
    UngroundedEntity,
    /// Task keyword not addressed in response.
    MissedKeyword,
    /// Context says X, response says Y.
    ValueMismatch,
    /// Response invents a function/class that doesn't exist.
    FabricatedEntity,
    /// Tool not in allowed list.
    InvalidTool,
    /// Argument references nonexistent entity.
    HallucinatedArgument,
}

/// One reason a score was reduced.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScoreReason {
    /// What kind of issue.
    pub reason_type: ReasonType,
    /// Human-readable detail.
    pub detail: String,
    /// How much this reduced the score (0.0–1.0).
    pub impact: f32,
}

/// A metric with its score and explanations.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScoredMetric {
    /// The score (0.0–1.0).
    pub score: f32,
    /// Machine-readable reasons the score isn't 1.0.
    pub reasons: Vec<ScoreReason>,
    /// One-line human summary.
    pub summary: String,
}

/// Per-call inline evaluation result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InlineEval {
    /// Unique call identifier.
    pub call_id: String,
    /// Span this call belongs to (if tracking).
    pub span_id: Option<String>,
    /// Unix timestamp in milliseconds.
    pub timestamp: u64,

    // Pre-call metrics
    /// Input tokens before compression.
    pub input_tokens: u32,
    /// Output tokens after compression.
    pub output_tokens: u32,
    /// Compression ratio (output/input).
    pub compression_ratio: f32,
    /// PII instances detected.
    pub pii_detected: u32,
    /// Safety flags triggered.
    pub safety_flags: u32,

    // Post-call metrics
    /// Groundedness evaluation.
    pub groundedness: GroundednessResult,
    /// Answer relevancy evaluation.
    pub relevancy: RelevancyResult,
    /// Detected hallucinations.
    pub hallucinations: Vec<Hallucination>,
    /// Tool call validation (None if no tool calls).
    pub tool_call_eval: Option<ToolCallEval>,

    /// Overall quality score (weighted combination).
    pub quality_score: f32,
}

/// Type of error pattern detected across a span.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ErrorPatternType {
    /// Same hallucination appearing in multiple calls.
    RepeatedHallucination,
    /// Agent calling the same invalid tool repeatedly.
    RepeatedInvalidTool,
    /// Quality declining over the span.
    QualityDegradation,
    /// Agent repeating similar responses (looping).
    ResponseLooping,
    /// Context growing without compression catching up.
    ContextBloat,
}

/// An error pattern detected in a span.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ErrorPattern {
    /// What kind of pattern.
    pub pattern_type: ErrorPatternType,
    /// How many times it occurred.
    pub occurrences: u32,
    /// Human-readable description.
    pub description: String,
}

/// Per-span online evaluation result (aggregated across calls).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SpanEval {
    /// Span identifier.
    pub span_id: String,
    /// Unix timestamp of span start (ms).
    pub start_time: u64,
    /// Unix timestamp of span end (ms), None if still open.
    pub end_time: Option<u64>,
    /// Number of calls in this span.
    pub call_count: u32,

    /// Quality scores over time (one per call).
    pub quality_trend: Vec<f32>,
    /// Average quality across all calls.
    pub avg_quality: f32,
    /// Minimum quality (worst call).
    pub min_quality: f32,

    /// Total input tokens across all calls.
    pub total_input_tokens: u32,
    /// Total output tokens across all calls.
    pub total_output_tokens: u32,
    /// Total tokens saved by compression.
    pub tokens_saved: u32,

    /// Total tool calls across the span.
    pub tool_calls_total: u32,
    /// Valid tool calls.
    pub tool_calls_valid: u32,
    /// Invalid tool calls.
    pub tool_calls_invalid: u32,

    /// Total hallucinations across all calls.
    pub total_hallucinations: u32,

    /// Whether the agent completed its task.
    pub task_completed: Option<bool>,

    /// Error patterns detected.
    pub error_patterns: Vec<ErrorPattern>,
}

/// Metadata for a span.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SpanMetadata {
    /// Human-readable span name.
    pub name: String,
    /// Agent identifier.
    pub agent_id: Option<String>,
    /// Environment (production, staging, dev).
    pub environment: Option<String>,
}
