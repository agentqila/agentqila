//! Online (per-session/span) evaluation.
//!
//! Aggregates inline eval results across multiple calls within a span.
//! Detects task completion, error patterns, and quality trends.

use crate::types::*;
use std::collections::HashMap;

/// Aggregate inline evaluations into a span-level summary.
///
/// The `span_id` field is set to `"unknown"` — caller should override.
pub fn aggregate_span(calls: &[InlineEval]) -> SpanEval {
    if calls.is_empty() {
        return SpanEval {
            span_id: "unknown".to_string(),
            start_time: 0,
            end_time: None,
            call_count: 0,
            quality_trend: vec![],
            avg_quality: 0.0,
            min_quality: 0.0,
            total_input_tokens: 0,
            total_output_tokens: 0,
            tokens_saved: 0,
            tool_calls_total: 0,
            tool_calls_valid: 0,
            tool_calls_invalid: 0,
            total_hallucinations: 0,
            task_completed: None,
            error_patterns: vec![],
        };
    }

    let quality_trend: Vec<f32> = calls.iter().map(|c| c.quality_score).collect();
    let avg_quality = quality_trend.iter().sum::<f32>() / quality_trend.len() as f32;
    let min_quality = quality_trend.iter().cloned().fold(f32::INFINITY, f32::min);

    let total_input: u32 = calls.iter().map(|c| c.input_tokens).sum();
    let total_output: u32 = calls.iter().map(|c| c.output_tokens).sum();

    let tool_valid = 0u32;
    let mut tool_invalid = 0u32;

    for call in calls {
        if let Some(ref tc) = call.tool_call_eval {
            let call_total = tc.invalid_tools.len() as u32 + tc.hallucinated_args.len() as u32;
            // Rough: if score is 1.0, all were valid
            if tc.score >= 1.0 && call_total == 0 {
                // No tool call data in ToolCallEval to count total
            } else {
                tool_invalid += tc.invalid_tools.len() as u32;
            }
        }
    }
    // Simple heuristic: tool_total and tool_valid from the score
    // In practice, callers would set these from actual tool call counts
    let tool_total = tool_invalid + tool_valid;

    let total_hallucinations: u32 = calls.iter()
        .map(|c| c.hallucinations.len() as u32)
        .sum();

    let task_completed = detect_task_completion(calls);
    let error_patterns = detect_error_patterns(calls);

    SpanEval {
        span_id: "unknown".to_string(),
        start_time: calls.first().map(|c| c.timestamp).unwrap_or(0),
        end_time: calls.last().map(|c| c.timestamp),
        call_count: calls.len() as u32,
        quality_trend,
        avg_quality,
        min_quality,
        total_input_tokens: total_input,
        total_output_tokens: total_output,
        tokens_saved: total_input.saturating_sub(total_output),
        tool_calls_total: tool_total,
        tool_calls_valid: tool_valid,
        tool_calls_invalid: tool_invalid,
        total_hallucinations,
        task_completed,
        error_patterns,
    }
}

/// Detect whether the agent completed its task based on quality signals.
///
/// Returns `Some(true)` if last call has high quality, `Some(false)` if
/// quality is consistently low, `None` if inconclusive.
pub fn detect_task_completion(calls: &[InlineEval]) -> Option<bool> {
    if calls.is_empty() {
        return None;
    }

    let last = calls.last().unwrap();

    // High quality on last call suggests completion
    if last.relevancy.score > 0.9 && last.groundedness.score > 0.9 {
        return Some(true);
    }

    // Three or more consecutive low-quality calls suggests stuck
    if calls.len() >= 3 {
        let recent: Vec<f32> = calls.iter().rev().take(3).map(|c| c.quality_score).collect();
        if recent.iter().all(|&q| q < 0.5) {
            return Some(false);
        }
    }

    None
}

/// Detect error patterns across calls in a span.
pub fn detect_error_patterns(calls: &[InlineEval]) -> Vec<ErrorPattern> {
    let mut patterns = Vec::new();

    if calls.len() < 2 {
        return patterns;
    }

    // Check for repeated hallucinations
    let mut hallucination_counts: HashMap<String, u32> = HashMap::new();
    for call in calls {
        for h in &call.hallucinations {
            *hallucination_counts.entry(h.entity.clone()).or_insert(0) += 1;
        }
    }
    for (entity, count) in &hallucination_counts {
        if *count >= 2 {
            patterns.push(ErrorPattern {
                pattern_type: ErrorPatternType::RepeatedHallucination,
                occurrences: *count,
                description: format!("Hallucination about '{}' repeated {} times", entity, count),
            });
        }
    }

    // Check for quality degradation
    if calls.len() >= 3 {
        let scores: Vec<f32> = calls.iter().map(|c| c.quality_score).collect();
        let mut declining = true;
        for i in 1..scores.len() {
            if scores[i] >= scores[i - 1] {
                declining = false;
                break;
            }
        }
        if declining {
            patterns.push(ErrorPattern {
                pattern_type: ErrorPatternType::QualityDegradation,
                occurrences: calls.len() as u32,
                description: format!(
                    "Quality declining from {:.2} to {:.2}",
                    scores.first().unwrap_or(&0.0),
                    scores.last().unwrap_or(&0.0),
                ),
            });
        }
    }

    // Check for context bloat (input tokens growing)
    if calls.len() >= 3 {
        let tokens: Vec<u32> = calls.iter().map(|c| c.input_tokens).collect();
        let growing = tokens.windows(2).all(|w| w[1] > w[0]);
        if growing && tokens.last().unwrap_or(&0) > &(tokens.first().unwrap_or(&0) * 2) {
            patterns.push(ErrorPattern {
                pattern_type: ErrorPatternType::ContextBloat,
                occurrences: calls.len() as u32,
                description: format!(
                    "Input tokens grew from {} to {}",
                    tokens.first().unwrap_or(&0),
                    tokens.last().unwrap_or(&0),
                ),
            });
        }
    }

    patterns
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_call(quality: f32, groundedness_score: f32, relevancy_score: f32, input: u32, output: u32) -> InlineEval {
        InlineEval {
            call_id: format!("call-{}", rand_id()),
            span_id: None,
            timestamp: 0,
            input_tokens: input,
            output_tokens: output,
            compression_ratio: output as f32 / input.max(1) as f32,
            pii_detected: 0,
            safety_flags: 0,
            groundedness: GroundednessResult {
                score: groundedness_score,
                grounded_entities: vec![],
                ungrounded_entities: vec![],
            },
            relevancy: RelevancyResult {
                score: relevancy_score,
                addressed_keywords: 0,
                total_keywords: 0,
                missed_keywords: vec![],
            },
            hallucinations: vec![],
            tool_call_eval: None,
            quality_score: quality,
        }
    }

    fn rand_id() -> u32 {
        static COUNTER: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
        COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    }

    #[test]
    fn aggregate_empty() {
        let span = aggregate_span(&[]);
        assert_eq!(span.call_count, 0);
    }

    #[test]
    fn aggregate_single_call() {
        let calls = vec![make_call(0.95, 0.9, 0.9, 1000, 500)];
        let span = aggregate_span(&calls);
        assert_eq!(span.call_count, 1);
        assert_eq!(span.total_input_tokens, 1000);
        assert_eq!(span.tokens_saved, 500);
    }

    #[test]
    fn aggregate_multiple_calls() {
        let calls = vec![
            make_call(0.8, 0.9, 0.9, 1000, 500),
            make_call(0.9, 0.95, 0.95, 2000, 1000),
            make_call(0.95, 1.0, 1.0, 1500, 700),
        ];
        let span = aggregate_span(&calls);
        assert_eq!(span.call_count, 3);
        assert_eq!(span.total_input_tokens, 4500);
        assert_eq!(span.total_output_tokens, 2200);
        assert_eq!(span.tokens_saved, 2300);
        assert!((span.avg_quality - 0.8833).abs() < 0.01);
        assert!((span.min_quality - 0.8).abs() < 0.001);
    }

    #[test]
    fn task_completed_high_quality() {
        let calls = vec![make_call(0.95, 0.95, 0.95, 1000, 500)];
        assert_eq!(detect_task_completion(&calls), Some(true));
    }

    #[test]
    fn task_stuck_low_quality() {
        let calls = vec![
            make_call(0.3, 0.3, 0.3, 1000, 500),
            make_call(0.2, 0.2, 0.2, 1000, 500),
            make_call(0.1, 0.1, 0.1, 1000, 500),
        ];
        assert_eq!(detect_task_completion(&calls), Some(false));
    }

    #[test]
    fn task_inconclusive() {
        let calls = vec![make_call(0.6, 0.6, 0.6, 1000, 500)];
        assert_eq!(detect_task_completion(&calls), None);
    }

    #[test]
    fn detects_quality_degradation() {
        let calls = vec![
            make_call(0.9, 0.9, 0.9, 1000, 500),
            make_call(0.7, 0.7, 0.7, 1000, 500),
            make_call(0.5, 0.5, 0.5, 1000, 500),
        ];
        let patterns = detect_error_patterns(&calls);
        assert!(patterns.iter().any(|p| p.pattern_type == ErrorPatternType::QualityDegradation));
    }

    #[test]
    fn detects_context_bloat() {
        let calls = vec![
            make_call(0.9, 0.9, 0.9, 1000, 500),
            make_call(0.9, 0.9, 0.9, 2000, 1000),
            make_call(0.9, 0.9, 0.9, 4000, 2000),
        ];
        let patterns = detect_error_patterns(&calls);
        assert!(patterns.iter().any(|p| p.pattern_type == ErrorPatternType::ContextBloat));
    }
}
