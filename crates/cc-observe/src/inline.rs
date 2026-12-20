//! Inline (per-call) evaluation: groundedness, relevancy, hallucination detection.

use crate::entities::{extract_entities, extract_keywords, is_common_term};
use crate::types::*;
use regex::Regex;
use std::sync::LazyLock;

/// Evaluate how grounded a response is in the given context.
///
/// Score = fraction of response entities that appear in the context.
/// Entities that are common programming terms are excluded from the
/// ungrounded count.
///
/// Empty response returns score 1.0 (nothing to be ungrounded about).
pub fn groundedness(context: &str, response: &str) -> GroundednessResult {
    let context_entities: Vec<String> = extract_entities(context)
        .iter()
        .map(|e| e.text.to_lowercase())
        .collect();

    let response_entities = extract_entities(response);

    if response_entities.is_empty() {
        return GroundednessResult {
            score: 1.0,
            grounded_entities: vec![],
            ungrounded_entities: vec![],
        };
    }

    let mut grounded = Vec::new();
    let mut ungrounded = Vec::new();
    let mut seen = std::collections::HashSet::new();

    for entity in &response_entities {
        let lower = entity.text.to_lowercase();
        if !seen.insert(lower.clone()) {
            continue; // dedupe
        }
        if context_entities.contains(&lower) {
            grounded.push(entity.text.clone());
        } else if !is_common_term(&entity.text) {
            ungrounded.push(entity.text.clone());
        }
    }

    let total = grounded.len() + ungrounded.len();
    let score = if total == 0 { 1.0 } else { grounded.len() as f32 / total as f32 };

    GroundednessResult {
        score,
        grounded_entities: grounded,
        ungrounded_entities: ungrounded,
    }
}

/// Evaluate how relevant a response is to the task.
///
/// Score = fraction of task keywords that appear in the response.
/// Empty task returns score 1.0.
pub fn relevancy(task: &str, response: &str) -> RelevancyResult {
    let task_keywords = extract_keywords(task);

    if task_keywords.is_empty() {
        return RelevancyResult {
            score: 1.0,
            addressed_keywords: 0,
            total_keywords: 0,
            missed_keywords: vec![],
        };
    }

    let response_lower = response.to_lowercase();

    let mut addressed = 0;
    let mut missed = Vec::new();

    for kw in &task_keywords {
        if response_lower.contains(&kw.to_lowercase()) {
            addressed += 1;
        } else {
            missed.push(kw.clone());
        }
    }

    RelevancyResult {
        score: addressed as f32 / task_keywords.len() as f32,
        addressed_keywords: addressed,
        total_keywords: task_keywords.len(),
        missed_keywords: missed,
    }
}

// Regex for extracting key = value patterns
static KEY_VALUE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(\b[A-Z_][A-Z0-9_]*\b)\s*=\s*(\d+(?:\.\d+)?)").unwrap()
});

// Regex for extracting "key is/are N" patterns
static KEY_IS_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(\b\w+(?:[-_]\w+)*)\s+(?:is|are|equals?|was|set to)\s+(\d+(?:\.\d+)?)").unwrap()
});

/// Detect hallucinations where the response contradicts values in the context.
///
/// Checks for:
/// 1. Key-value mismatches: context says `X = 24`, response says `X = 48`
/// 2. Prose mismatches: context says "timeout is 24", response says "timeout is 48"
pub fn detect_hallucinations(context: &str, response: &str) -> Vec<Hallucination> {
    let mut hallucinations = Vec::new();
    let mut context_values: std::collections::HashMap<String, String> = std::collections::HashMap::new();

    // Extract key=value from context
    for cap in KEY_VALUE_RE.captures_iter(context) {
        if let (Some(key), Some(val)) = (cap.get(1), cap.get(2)) {
            context_values.insert(key.as_str().to_lowercase(), val.as_str().to_string());
        }
    }

    // Extract "key is N" from context
    for cap in KEY_IS_RE.captures_iter(context) {
        if let (Some(key), Some(val)) = (cap.get(1), cap.get(2)) {
            let k = key.as_str().to_lowercase();
            context_values.entry(k).or_insert_with(|| val.as_str().to_string());
        }
    }

    // Check response for contradicting values
    for (key, context_val) in &context_values {
        // Check key=value in response
        for cap in KEY_VALUE_RE.captures_iter(response) {
            if let (Some(rkey), Some(rval)) = (cap.get(1), cap.get(2)) {
                if rkey.as_str().to_lowercase() == *key && rval.as_str() != *context_val {
                    hallucinations.push(Hallucination {
                        entity: rkey.as_str().to_string(),
                        context_value: context_val.clone(),
                        response_value: rval.as_str().to_string(),
                        severity: HallucinationSeverity::ValueMismatch,
                    });
                }
            }
        }

        // Check "key is N" in response
        for cap in KEY_IS_RE.captures_iter(response) {
            if let (Some(rkey), Some(rval)) = (cap.get(1), cap.get(2)) {
                if rkey.as_str().to_lowercase() == *key && rval.as_str() != *context_val {
                    hallucinations.push(Hallucination {
                        entity: rkey.as_str().to_string(),
                        context_value: context_val.clone(),
                        response_value: rval.as_str().to_string(),
                        severity: HallucinationSeverity::ValueMismatch,
                    });
                }
            }
        }
    }

    hallucinations
}

/// Validate tool calls against context entities and an optional allowed list.
///
/// Empty tool calls returns score 1.0.
pub fn validate_tool_calls(
    context_entities: &[String],
    tool_calls: &[ToolCall],
    allowed_tools: Option<&[String]>,
) -> ToolCallEval {
    let mut eval = ToolCallEval::default();

    if tool_calls.is_empty() {
        eval.score = 1.0;
        return eval;
    }

    for call in tool_calls {
        // Check allowed list
        if let Some(allowed) = allowed_tools {
            if !allowed.contains(&call.name) {
                eval.invalid_tools.push(call.name.clone());
            }
        }

        // Check arguments reference real entities
        let context_lower: Vec<String> = context_entities.iter()
            .map(|e| e.to_lowercase())
            .collect();

        for (key, value) in &call.arguments {
            // If the value looks like an entity reference (not a plain string/number)
            let val_lower = value.to_lowercase();
            if value.len() > 3
                && !value.chars().all(|c| c.is_numeric() || c == '.')
                && !value.starts_with('"')
                && !context_lower.iter().any(|e| val_lower.contains(e) || e.contains(&val_lower))
            {
                eval.hallucinated_args.push(HallucinatedArg {
                    tool: call.name.clone(),
                    arg: key.clone(),
                    value: value.clone(),
                });
            }
        }
    }

    let issues = eval.invalid_tools.len() + eval.hallucinated_args.len();
    eval.score = if issues == 0 {
        1.0
    } else {
        (1.0 - issues as f32 / tool_calls.len() as f32).max(0.0)
    };

    eval
}

#[cfg(test)]
mod tests {
    use super::*;

    // ── Groundedness ──

    #[test]
    fn groundedness_perfect_score() {
        let context = "def login(username, password):\n    TOKEN_EXPIRY = 24";
        let response = "The login function takes a username and password. TOKEN_EXPIRY is 24.";
        let result = groundedness(context, response);
        assert!(result.score > 0.8, "score was {}", result.score);
        assert!(result.ungrounded_entities.is_empty(),
            "unexpected ungrounded: {:?}", result.ungrounded_entities);
    }

    #[test]
    fn groundedness_detects_ungrounded() {
        // CLASS_RE only matches "class Foo" (keyword before name), so PascalCase
        // words in prose are not extracted; use a context with a defined class
        // to verify the ungrounded path works.
        let context = "def login(username):\n    pass";
        let response = "class UserManager:\n    pass\nclass SessionCache:\n    pass";
        let result = groundedness(context, response);
        assert!(result.score < 1.0);
        assert!(result.ungrounded_entities.iter().any(|e| e == "UserManager"),
            "ungrounded: {:?}", result.ungrounded_entities);
    }

    #[test]
    fn groundedness_empty_response_is_perfect() {
        let result = groundedness("some context", "");
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn groundedness_empty_context_with_response() {
        let result = groundedness("", "The API uses JWT tokens");
        // All entities are ungrounded (except common terms)
        assert!(result.score < 1.0);
    }

    // ── Relevancy ──

    #[test]
    fn relevancy_high_score() {
        let task = "Fix the login timeout bug";
        let response = "The login function has a timeout set to 24 hours via TOKEN_EXPIRY.";
        let result = relevancy(task, response);
        assert!(result.score > 0.5, "score was {}", result.score);
    }

    #[test]
    fn relevancy_low_score() {
        let task = "Fix the login timeout bug";
        let response = "The weather today is sunny with clear skies.";
        let result = relevancy(task, response);
        assert!(result.score < 0.5, "score was {}", result.score);
    }

    #[test]
    fn relevancy_empty_task() {
        let result = relevancy("", "any response");
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn relevancy_reports_missed_keywords() {
        let task = "Fix the authentication timeout";
        let response = "The timeout is 24 hours.";
        let result = relevancy(task, response);
        assert!(result.missed_keywords.iter().any(|k| k == "authentication"),
            "missed: {:?}", result.missed_keywords);
    }

    // ── Hallucination ──

    #[test]
    fn detects_value_mismatch() {
        let context = "TOKEN_EXPIRY_HOURS = 24\nMAX_LOGIN_ATTEMPTS = 5";
        let response = "TOKEN_EXPIRY_HOURS = 48 and MAX_LOGIN_ATTEMPTS = 5";
        let result = detect_hallucinations(context, response);
        assert_eq!(result.len(), 1);
        assert_eq!(result[0].context_value, "24");
        assert_eq!(result[0].response_value, "48");
    }

    #[test]
    fn no_hallucination_when_values_match() {
        let context = "TOKEN_EXPIRY_HOURS = 24";
        let response = "TOKEN_EXPIRY_HOURS = 24";
        let result = detect_hallucinations(context, response);
        assert!(result.is_empty());
    }

    #[test]
    fn detects_prose_value_mismatch() {
        let context = "The timeout is 24 hours";
        let response = "The timeout is 48 hours";
        let result = detect_hallucinations(context, response);
        assert!(!result.is_empty(), "should detect timeout mismatch");
    }

    // ── Tool Call Validation ──

    #[test]
    fn valid_tool_calls_score_1() {
        let entities = vec!["auth.py".to_string(), "login".to_string()];
        let calls = vec![ToolCall {
            name: "edit_file".to_string(),
            arguments: vec![("path".to_string(), "auth.py".to_string())],
        }];
        let result = validate_tool_calls(&entities, &calls, Some(&["edit_file".to_string()]));
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn invalid_tool_detected() {
        let calls = vec![ToolCall {
            name: "delete_database".to_string(),
            arguments: vec![],
        }];
        let result = validate_tool_calls(&[], &calls, Some(&["edit_file".to_string()]));
        assert!(result.invalid_tools.contains(&"delete_database".to_string()));
        assert!(result.score < 1.0);
    }

    #[test]
    fn empty_tool_calls_score_1() {
        let result = validate_tool_calls(&[], &[], None);
        assert_eq!(result.score, 1.0);
    }
}
