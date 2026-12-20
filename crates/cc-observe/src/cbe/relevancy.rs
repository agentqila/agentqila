//! Graph intersection relevancy scoring.
//!
//! Measures how well the response addresses the user's task by computing
//! the overlap between task-relevant concepts and response concepts.

use crate::entities::{extract_entities, extract_keywords};
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// Graph intersection relevancy result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CbeRelevancy {
    /// 0.0–1.0: fraction of task-relevant concepts addressed in response.
    pub score: f32,
    /// Number of task concepts found in response.
    pub addressed_concepts: u32,
    /// Total task-relevant concepts identified.
    pub total_task_concepts: u32,
    /// Concepts from the task not addressed in the response.
    pub missed_concepts: Vec<String>,
}

/// Compute relevancy via concept intersection.
///
/// Algorithm:
/// 1. Extract entities from context that are relevant to the task
/// 2. Extract entities from response
/// 3. Compute intersection: which task-relevant entities appear in response?
/// 4. Also check keyword coverage as a secondary signal
/// 5. Combined score = entity_relevancy weighted with keyword coverage
///
/// Empty task returns 1.0.
pub fn cbe_relevancy(context: &str, task: &str, response: &str) -> CbeRelevancy {
    if task.trim().is_empty() {
        return CbeRelevancy {
            score: 1.0,
            addressed_concepts: 0,
            total_task_concepts: 0,
            missed_concepts: vec![],
        };
    }

    if response.trim().is_empty() {
        let task_kws = extract_keywords(task);
        return CbeRelevancy {
            score: 0.0,
            addressed_concepts: 0,
            total_task_concepts: task_kws.len() as u32,
            missed_concepts: task_kws,
        };
    }

    // Extract task keywords
    let task_keywords = extract_keywords(task);
    let task_kw_set: HashSet<String> = task_keywords.iter().cloned().collect();

    // Find context entities relevant to the task
    let context_entities = extract_entities(context);
    let task_relevant: HashSet<String> = context_entities
        .iter()
        .filter(|e| {
            let lower = e.text.to_lowercase();
            task_kw_set.iter().any(|kw| lower.contains(kw) || kw.contains(&lower))
        })
        .map(|e| e.text.to_lowercase())
        .collect();

    // Combine task keywords with task-relevant entities
    let mut all_task_concepts: HashSet<String> = task_kw_set;
    all_task_concepts.extend(task_relevant);

    if all_task_concepts.is_empty() {
        return CbeRelevancy {
            score: 1.0,
            addressed_concepts: 0,
            total_task_concepts: 0,
            missed_concepts: vec![],
        };
    }

    // Check which concepts appear in the response
    let response_lower = response.to_lowercase();
    let response_entities: HashSet<String> = extract_entities(response)
        .iter()
        .map(|e| e.text.to_lowercase())
        .collect();

    let mut addressed = 0u32;
    let mut missed = Vec::new();

    for concept in &all_task_concepts {
        if response_lower.contains(concept) || response_entities.contains(concept) {
            addressed += 1;
        } else {
            missed.push(concept.clone());
        }
    }

    let score = addressed as f32 / all_task_concepts.len() as f32;

    CbeRelevancy {
        score,
        addressed_concepts: addressed,
        total_task_concepts: all_task_concepts.len() as u32,
        missed_concepts: missed,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relevant_response_scores_high() {
        let context = "def login(username, password): TOKEN_EXPIRY_HOURS = 24";
        let task = "How does login handle the token expiry?";
        let response = "The login function creates a session token that expires after TOKEN_EXPIRY_HOURS (24 hours).";
        let result = cbe_relevancy(context, task, response);
        assert!(result.score > 0.5, "score={}", result.score);
    }

    #[test]
    fn irrelevant_response_scores_low() {
        let context = "def login(username, password): TOKEN_EXPIRY_HOURS = 24";
        let task = "How does login handle the token expiry?";
        let response = "The weather today is sunny with clear skies and a high of 72 degrees.";
        let result = cbe_relevancy(context, task, response);
        assert!(result.score < 0.5, "score={}", result.score);
        assert!(!result.missed_concepts.is_empty());
    }

    #[test]
    fn empty_task_scores_perfect() {
        let result = cbe_relevancy("context", "", "response");
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn empty_response_scores_zero() {
        let result = cbe_relevancy("context", "some task", "");
        assert_eq!(result.score, 0.0);
    }

    #[test]
    fn partial_coverage() {
        let context = "def login(username): pass\ndef signup(email): pass";
        let task = "Explain login and signup functions";
        let response = "The login function authenticates users by checking their username.";
        let result = cbe_relevancy(context, task, response);
        assert!(result.score > 0.2 && result.score < 0.9,
            "score={}, missed={:?}", result.score, result.missed_concepts);
    }
}
