//! Reliability signals (spec §5): task completion, error recovery,
//! uncertainty, consistency, confidence calibration.
//!
//! `ConsistencyScore` (spec §5.4) uses `store.rs`'s fingerprint persistence
//! (added in Task 8) to compare repeated queries under the same `task_key`.

use crate::cbe::types::{ToolCallRecord, ToolCallStatus};
use crate::entities::extract_entities;
use crate::rouge::rouge_l;
use crate::store::{EvalStore, ResponseFingerprint};
use serde::{Deserialize, Serialize};
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};

/// Complete reliability evaluation result (spec §5).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReliabilityEval {
    /// Spec §5.1 task completion.
    pub task_completion: TaskCompletion,
    /// Spec §5.2 error recovery.
    pub error_recovery: ErrorRecovery,
    /// Spec §5.3 graceful uncertainty.
    pub uncertainty: UncertaintyCalibration,
    /// Spec §5.4 consistency — `None` when no `EvalStore` is configured, or
    /// on the first occurrence of a given `task_key` (nothing to compare
    /// against yet).
    pub consistency: Option<ConsistencyScore>,
    /// Spec §5.5 confidence calibration.
    pub confidence: ConfidenceCalibration,
}

/// Spec §5.1: task completion result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskCompletion {
    /// 0.0-1.0: estimated completion.
    pub score: f32,
    /// Completion signals found in response.
    pub signals: Vec<String>,
    /// Failure signals found.
    pub failure_signals: Vec<String>,
}

/// Spec §5.2: error recovery result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ErrorRecovery {
    /// 0.0-1.0: recovery actions taken per tool failure, clamped.
    pub score: f32,
    /// Number of tool calls with `ToolCallStatus::Error`.
    pub tool_failures: u32,
    /// Failed calls immediately followed by a same-tool call with
    /// different args.
    pub retries_attempted: u32,
    /// Failed calls immediately followed by a different tool.
    pub alternative_tools_tried: u32,
    /// True if there were failures but no retry or alternative-tool attempt.
    pub gave_up: bool,
}

/// Spec §5.3 "Graceful Uncertainty" — detect hedge words ("might",
/// "possibly", "I'm not sure", "it appears") vs assertion words
/// ("definitely", "always", "certainly") in the response, cross-referenced
/// with groundedness: hedging when groundedness is low, or asserting when
/// groundedness is high, is "appropriate" calibration.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UncertaintyCalibration {
    /// Count of hedge-word occurrences found in the response.
    pub hedge_word_count: u32,
    /// Count of assertion-word occurrences found in the response.
    pub assertion_word_count: u32,
    /// True if the response's confidence language matches its groundedness
    /// (hedged + low groundedness, or assertive + high groundedness).
    pub appropriate: bool,
}

/// Spec §5.4 "Consistency" — ROUGE-L F1 between this response and the most
/// recent prior response recorded under the same `task_key`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConsistencyScore {
    /// ROUGE-L F1 between the stored and current response fingerprint.
    pub score: f32,
}

/// Spec §5.5: confidence calibration result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConfidenceCalibration {
    /// 0.0-1.0: how well assertion strength matches groundedness.
    pub score: f32,
    /// 0=hedged, 1=certain.
    pub assertion_strength: f32,
    /// From CBE groundedness.
    pub groundedness: f32,
    /// High assertion + low groundedness = poorly calibrated.
    pub miscalibrated: bool,
}

const COMPLETION_PHRASES: &[&str] = &[
    "here is the",
    "the answer is",
    "i've completed",
    "i have completed",
];

const FAILURE_PHRASES: &[&str] = &[
    "i can't",
    "i cannot",
    "i don't know",
    "i'm unable",
    "unfortunately",
];

const HEDGE_WORDS: &[&str] = &[
    "might",
    "possibly",
    "perhaps",
    "i'm not sure",
    "it appears",
    "may be",
];

const ASSERTION_WORDS: &[&str] = &[
    "definitely",
    "always",
    "certainly",
    "absolutely",
    "without doubt",
];

/// Spec §5.1: match completion/failure phrases in `response` and
/// cross-reference with the already-computed relevancy score.
fn cbe_task_completion(response: &str, relevancy_score: f32) -> TaskCompletion {
    let response_lower = response.to_lowercase();

    let signals: Vec<String> = COMPLETION_PHRASES
        .iter()
        .filter(|phrase| response_lower.contains(*phrase))
        .map(|phrase| phrase.to_string())
        .collect();
    let failure_signals: Vec<String> = FAILURE_PHRASES
        .iter()
        .filter(|phrase| response_lower.contains(*phrase))
        .map(|phrase| phrase.to_string())
        .collect();

    let score = if !signals.is_empty() && failure_signals.is_empty() {
        relevancy_score.max(0.7)
    } else if !failure_signals.is_empty() {
        relevancy_score.min(0.3)
    } else {
        relevancy_score
    };

    TaskCompletion {
        score,
        signals,
        failure_signals,
    }
}

/// Spec §5.2: walk `tool_calls` in order, detecting retries (same tool,
/// different args) and alternative-tool attempts after an `Error` call.
fn cbe_error_recovery(tool_calls: &[ToolCallRecord]) -> ErrorRecovery {
    let tool_failures = tool_calls
        .iter()
        .filter(|c| c.status == ToolCallStatus::Error)
        .count() as u32;

    let mut retries_attempted = 0u32;
    let mut alternative_tools_tried = 0u32;

    for (i, call) in tool_calls.iter().enumerate() {
        if call.status != ToolCallStatus::Error {
            continue;
        }
        if let Some(next) = tool_calls.get(i + 1) {
            if next.tool == call.tool && next.args_json != call.args_json {
                retries_attempted += 1;
            } else if next.tool != call.tool {
                alternative_tools_tried += 1;
            }
        }
    }

    let gave_up = tool_failures > 0 && retries_attempted == 0 && alternative_tools_tried == 0;

    let score = if tool_failures == 0 {
        1.0
    } else {
        (retries_attempted + alternative_tools_tried) as f32 / tool_failures as f32
    }
    .clamp(0.0, 1.0);

    ErrorRecovery {
        score,
        tool_failures,
        retries_attempted,
        alternative_tools_tried,
        gave_up,
    }
}

/// Count case-insensitive occurrences of hedge/assertion words in
/// `response`. Shared by `UncertaintyCalibration` and `ConfidenceCalibration`
/// so the text is only scanned once.
fn count_confidence_words(response: &str) -> (u32, u32) {
    let response_lower = response.to_lowercase();
    let hedge_word_count = HEDGE_WORDS
        .iter()
        .filter(|w| response_lower.contains(*w))
        .count() as u32;
    let assertion_word_count = ASSERTION_WORDS
        .iter()
        .filter(|w| response_lower.contains(*w))
        .count() as u32;
    (hedge_word_count, assertion_word_count)
}

/// Spec §5.3: cross-reference hedge/assertion word counts with groundedness.
fn cbe_uncertainty_calibration(
    hedge_word_count: u32,
    assertion_word_count: u32,
    groundedness_score: f32,
) -> UncertaintyCalibration {
    let appropriate = (hedge_word_count > assertion_word_count && groundedness_score < 0.5)
        || (assertion_word_count > hedge_word_count && groundedness_score >= 0.5)
        || (hedge_word_count == 0 && assertion_word_count == 0);

    UncertaintyCalibration {
        hedge_word_count,
        assertion_word_count,
        appropriate,
    }
}

/// Spec §5.5: `assertion_strength` vs `groundedness` — far apart = poorly
/// calibrated.
fn cbe_confidence_calibration(
    hedge_word_count: u32,
    assertion_word_count: u32,
    groundedness_score: f32,
) -> ConfidenceCalibration {
    let assertion_strength = assertion_word_count as f32
        / (assertion_word_count + hedge_word_count).max(1) as f32;
    let groundedness = groundedness_score;
    let score = (1.0 - (assertion_strength - groundedness).abs()).clamp(0.0, 1.0);
    let miscalibrated = score < 0.5;

    ConfidenceCalibration {
        score,
        assertion_strength,
        groundedness,
        miscalibrated,
    }
}

/// Hash a value with `DefaultHasher` and return the resulting `u64`.
fn hash_value<H: Hash>(value: H) -> u64 {
    let mut hasher = DefaultHasher::new();
    value.hash(&mut hasher);
    hasher.finish()
}

/// Spec §5.4 Consistency: fingerprint this response under `task_key`:
/// `entity_hash` = a hash of the sorted lowercased entity set extracted
/// from `response` (via `crate::entities::extract_entities`), `structure_hash`
/// = a hash of `response.len()` bucketed to the nearest 50 chars (a cheap
/// structural proxy — exact length would never match twice, so bucket it).
/// If `store.get_fingerprints(task_key)` has a prior entry, compute
/// ROUGE-L F1 between the MOST RECENT prior entry's `response_text` and
/// the current `response` — that's the consistency score. Then record
/// the current response as a new fingerprint. Returns `None` on the
/// FIRST occurrence of a `task_key` (nothing to compare against yet).
pub fn cbe_consistency_score(
    store: &dyn EvalStore,
    task_key: &str,
    response: &str,
) -> Option<ConsistencyScore> {
    let mut entities: Vec<String> = extract_entities(response)
        .into_iter()
        .map(|e| e.text.to_lowercase())
        .collect();
    entities.sort();
    let entity_hash = hash_value(&entities);

    // Bucket response length to the nearest 50 chars — an exact length
    // would almost never match twice across repeated queries, so this is
    // a coarse structural proxy rather than a precise fingerprint.
    let bucketed_len = (response.len() / 50) * 50;
    let structure_hash = hash_value(bucketed_len);

    let prior = store.get_fingerprints(task_key).unwrap_or_default();
    let score = prior.last().map(|last| {
        let (_, _, f1) = rouge_l(&last.response_text, response);
        f1
    });

    let timestamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64;
    let fingerprint = ResponseFingerprint {
        entity_hash,
        structure_hash,
        response_text: response.to_string(),
        timestamp,
    };
    store.record_fingerprint(task_key, fingerprint).ok();

    score.map(|score| ConsistencyScore { score })
}

/// Run all reliability CBE signals (spec §5) for one turn. `relevancy_score`
/// and `groundedness_score` are the already-computed CbeRelevancy.score and
/// CbeGroundedness.score from the content-quality signals — reused here per
/// spec §5.1/§5.5's own cross-referencing design, not recomputed. `store`
/// and `task_key` feed spec §5.4's consistency scoring (spec §8 shares the
/// same `task_key` concept for temporal signals) — when `store` is `None`,
/// `consistency` stays `None` (graceful degradation, not a regression).
/// An empty `task_key` is treated the same way: empty task_key = no
/// consistency grouping configured, so consistency scoring is skipped
/// entirely (nothing is recorded) rather than lumping every un-keyed
/// response from unrelated tasks into one shared comparison bucket.
pub fn cbe_reliability_eval(
    response: &str,
    relevancy_score: f32,
    groundedness_score: f32,
    tool_calls: &[ToolCallRecord],
    store: Option<&dyn EvalStore>,
    task_key: &str,
) -> ReliabilityEval {
    let task_completion = cbe_task_completion(response, relevancy_score);
    let error_recovery = cbe_error_recovery(tool_calls);
    let (hedge_word_count, assertion_word_count) = count_confidence_words(response);
    let uncertainty =
        cbe_uncertainty_calibration(hedge_word_count, assertion_word_count, groundedness_score);
    let confidence =
        cbe_confidence_calibration(hedge_word_count, assertion_word_count, groundedness_score);
    let consistency = if task_key.is_empty() {
        None
    } else {
        store.and_then(|s| cbe_consistency_score(s, task_key, response))
    };

    ReliabilityEval {
        task_completion,
        error_recovery,
        uncertainty,
        consistency,
        confidence,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tool_call(tool: &str, args_json: &str, status: ToolCallStatus) -> ToolCallRecord {
        ToolCallRecord {
            tool: tool.to_string(),
            args_json: args_json.to_string(),
            result_text: String::new(),
            status,
            timestamp: 0,
        }
    }

    #[test]
    fn completion_signal_with_high_relevancy_scores_high() {
        let result = cbe_reliability_eval("Here is the answer to your question.", 0.9, 0.9, &[], None, "");
        assert!(!result.task_completion.signals.is_empty());
        assert!(result.task_completion.score >= 0.7);
    }

    #[test]
    fn failure_signal_scores_low() {
        let result = cbe_reliability_eval("I don't know how to do that.", 0.2, 0.2, &[], None, "");
        assert!(!result.task_completion.failure_signals.is_empty());
        assert!(result.task_completion.score <= 0.3);
    }

    #[test]
    fn error_recovery_retry_detected() {
        let calls = vec![
            tool_call("search", "{\"q\":\"a\"}", ToolCallStatus::Error),
            tool_call("search", "{\"q\":\"b\"}", ToolCallStatus::Success),
        ];
        let result = cbe_reliability_eval("response", 0.5, 0.5, &calls, None, "");
        assert_eq!(result.error_recovery.retries_attempted, 1);
    }

    #[test]
    fn error_recovery_alternative_tool_detected() {
        let calls = vec![
            tool_call("search", "{\"q\":\"a\"}", ToolCallStatus::Error),
            tool_call("browse", "{\"url\":\"x\"}", ToolCallStatus::Success),
        ];
        let result = cbe_reliability_eval("response", 0.5, 0.5, &calls, None, "");
        assert_eq!(result.error_recovery.alternative_tools_tried, 1);
    }

    #[test]
    fn error_recovery_gave_up() {
        let calls = vec![tool_call("search", "{\"q\":\"a\"}", ToolCallStatus::Error)];
        let result = cbe_reliability_eval("response", 0.5, 0.5, &calls, None, "");
        assert!(result.error_recovery.gave_up);
    }

    #[test]
    fn no_failures_scores_perfect_recovery() {
        let calls = vec![tool_call("search", "{\"q\":\"a\"}", ToolCallStatus::Success)];
        let result = cbe_reliability_eval("response", 0.5, 0.5, &calls, None, "");
        assert_eq!(result.error_recovery.score, 1.0);
    }

    #[test]
    fn hedged_language_with_low_groundedness_is_appropriate() {
        let result = cbe_reliability_eval(
            "It might possibly be the case that this works.",
            0.5,
            0.3,
            &[],
            None,
            "",
        );
        assert!(result.uncertainty.appropriate);
    }

    #[test]
    fn assertive_language_with_low_groundedness_is_miscalibrated() {
        let result = cbe_reliability_eval(
            "This is definitely and certainly correct.",
            0.5,
            0.2,
            &[],
            None,
            "",
        );
        assert!(result.confidence.miscalibrated);
    }

    #[test]
    fn no_confidence_language_is_appropriate() {
        let result = cbe_reliability_eval("The system processes the request.", 0.5, 0.5, &[], None, "");
        assert!(result.uncertainty.appropriate);
    }

    #[test]
    fn consistency_is_none_without_store() {
        let result = cbe_reliability_eval("response", 0.5, 0.5, &[], None, "");
        assert!(result.consistency.is_none());
    }

    #[test]
    fn consistency_none_on_first_occurrence() {
        let store = crate::store::InMemoryStore::new();
        let result = cbe_consistency_score(&store, "task-a", "The quick brown fox jumps over the lazy dog.");
        assert!(result.is_none());
    }

    #[test]
    fn consistency_scored_on_repeat() {
        let store = crate::store::InMemoryStore::new();
        let first = "The quick brown fox jumps over the lazy dog.";
        let second = "The quick brown fox jumps over the lazy dog!";

        let none = cbe_consistency_score(&store, "task-b", first);
        assert!(none.is_none());

        let scored = cbe_consistency_score(&store, "task-b", second);
        assert!(scored.is_some());
        let score = scored.unwrap().score;
        assert!(score > 0.8, "expected high consistency score, got {}", score);
    }

    #[test]
    fn consistency_skipped_for_empty_task_key() {
        use crate::store::EvalStore;
        let store = crate::store::InMemoryStore::new();
        let r1 = cbe_reliability_eval("The quick brown fox.", 0.5, 0.5, &[], Some(&store), "");
        let r2 = cbe_reliability_eval("Totally unrelated answer.", 0.5, 0.5, &[], Some(&store), "");
        assert!(r1.consistency.is_none());
        assert!(r2.consistency.is_none());
        assert!(store.get_fingerprints("").unwrap_or_default().is_empty());
    }
}
