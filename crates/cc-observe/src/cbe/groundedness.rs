//! Compression overlap groundedness scoring.
//!
//! Measures how much of the response's information is already present
//! in the context. Uses shingling + Jaccard similarity (from cc-middleend's
//! near-dedup pass) to compute information overlap.

use cc_middleend::near_dedup::{shingle, jaccard};
use crate::entities::extract_entities;
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// Compression overlap groundedness result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CbeGroundedness {
    /// 0.0–1.0: fraction of response information found in context.
    pub score: f32,
    /// Response tokens that overlapped with context.
    pub grounded_tokens: u32,
    /// Response tokens with no context overlap.
    pub novel_tokens: u32,
    /// Total response tokens analyzed.
    pub total_tokens: u32,
}

/// Compute groundedness using compression overlap.
///
/// Algorithm:
/// 1. Shingle both context and response (5-char n-grams)
/// 2. Compute Jaccard similarity between shingle sets
/// 3. Also check entity overlap as a secondary signal
/// 4. Combined score = 0.6 * jaccard + 0.4 * entity_overlap
///
/// Empty response returns score 1.0 (nothing to be ungrounded about).
pub fn cbe_groundedness(context: &str, response: &str) -> CbeGroundedness {
    if response.trim().is_empty() {
        return CbeGroundedness {
            score: 1.0,
            grounded_tokens: 0,
            novel_tokens: 0,
            total_tokens: 0,
        };
    }

    if context.trim().is_empty() {
        let total = response.len() as u32 / 4;
        return CbeGroundedness {
            score: 0.0,
            grounded_tokens: 0,
            novel_tokens: total,
            total_tokens: total,
        };
    }

    // Signal 1: Shingling + Jaccard similarity
    let ctx_shingles = shingle(context, 5);
    let resp_shingles = shingle(response, 5);
    let jaccard_sim = jaccard(&ctx_shingles, &resp_shingles);

    // Signal 2: Entity overlap
    let ctx_entities: HashSet<String> = extract_entities(context)
        .iter()
        .map(|e| e.text.to_lowercase())
        .collect();
    let resp_entities: HashSet<String> = extract_entities(response)
        .iter()
        .map(|e| e.text.to_lowercase())
        .collect();

    let entity_overlap = if resp_entities.is_empty() {
        1.0
    } else {
        let overlap = resp_entities.intersection(&ctx_entities).count();
        overlap as f32 / resp_entities.len() as f32
    };

    let score = (jaccard_sim * 0.6 + entity_overlap * 0.4).clamp(0.0, 1.0);

    let total = response.len() as u32 / 4;
    let grounded = (total as f32 * score) as u32;

    CbeGroundedness {
        score,
        grounded_tokens: grounded,
        novel_tokens: total - grounded,
        total_tokens: total,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paraphrased_response_is_grounded() {
        let context = "The TOKEN_EXPIRY_HOURS is set to 24. The login function checks password and creates a session token.";
        let response = "The token expires after 24 hours. When a user logs in, the system verifies the password and generates a session token.";
        let result = cbe_groundedness(context, response);
        // Paraphrased text has moderate shingle overlap + good entity overlap
        assert!(result.score > 0.3, "score={}", result.score);
    }

    #[test]
    fn novel_response_scores_low() {
        let context = "The login function checks username and password.";
        let response = "The system uses OAuth2 with PKCE flow and rotating refresh tokens stored in HttpOnly cookies with SameSite=Strict.";
        let result = cbe_groundedness(context, response);
        assert!(result.score < 0.5, "score={}", result.score);
    }

    #[test]
    fn empty_response_scores_perfect() {
        let result = cbe_groundedness("some context", "");
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn empty_context_with_response() {
        let result = cbe_groundedness("", "some response text");
        assert!(result.score < 0.5);
    }

    #[test]
    fn identical_text_scores_perfect() {
        let text = "def login(username, password): return True";
        let result = cbe_groundedness(text, text);
        assert!(result.score > 0.9, "score={}", result.score);
    }
}
