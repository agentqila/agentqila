//! Entity provenance hallucination detection.
//!
//! Every entity in the response is looked up in the rolling manifest.
//! Entities with provenance are grounded; entities without are fabricated;
//! entities with contradicting values are hallucinations.

use super::rolling_manifest::{RollingManifest, ProvenanceResult, ProvenanceStatus};
use crate::entities::{extract_entities, is_common_term};
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// Entity provenance hallucination result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CbeHallucination {
    /// False when no provenance was available (empty rolling manifest): the
    /// check cannot tell fabricated from grounded, so `score`,
    /// `fabricated_ratio` and the entity lists are meaningless and the
    /// component is left out of the overall score.
    #[serde(default = "default_measured")]
    pub measured: bool,
    /// Overall score (1.0 = no hallucinations, 0.0 = all fabricated).
    pub score: f32,
    /// Entities with confirmed provenance.
    pub grounded: Vec<ProvenanceResult>,
    /// Entities whose values contradict manifest entries.
    pub contradicted: Vec<ProvenanceResult>,
    /// Entities with no provenance in any layer.
    pub fabricated: Vec<ProvenanceResult>,
    /// Total entities checked.
    pub total_entities: u32,
    /// Fraction of entities that are fabricated.
    pub fabricated_ratio: f32,
}

fn default_measured() -> bool {
    true
}

/// Detect hallucinations via entity provenance lookup.
///
/// For each entity in the response:
/// 1. Skip common programming terms
/// 2. Look up in rolling manifest across all layers
/// 3. Classify as grounded, contradicted, or fabricated
///
/// Score = grounded / (grounded + fabricated). Contradictions weighted 2x.
pub fn cbe_hallucination(manifest: &RollingManifest, response: &str) -> CbeHallucination {
    if manifest.layers.is_empty() {
        // No provenance to check against: every non-common entity would count as fabricated.
        return CbeHallucination {
            measured: false,
            score: 0.0,
            grounded: vec![],
            contradicted: vec![],
            fabricated: vec![],
            total_entities: 0,
            fabricated_ratio: 0.0,
        };
    }

    let entities = extract_entities(response);

    if entities.is_empty() {
        return CbeHallucination {
            measured: true,
            score: 1.0,
            grounded: vec![],
            contradicted: vec![],
            fabricated: vec![],
            total_entities: 0,
            fabricated_ratio: 0.0,
        };
    }

    let mut grounded = Vec::new();
    let mut contradicted = Vec::new();
    let mut fabricated = Vec::new();
    let mut seen = HashSet::new();

    for entity in &entities {
        if !seen.insert(entity.text.to_lowercase()) {
            continue;
        }

        if is_common_term(&entity.text) {
            continue;
        }

        let result = manifest.lookup_entity(&entity.text);
        match &result.status {
            ProvenanceStatus::Grounded { .. } => grounded.push(result),
            ProvenanceStatus::Contradicted { .. } => contradicted.push(result),
            ProvenanceStatus::Fabricated => fabricated.push(result),
            ProvenanceStatus::Excluded => {}
        }
    }

    let total = grounded.len() + contradicted.len() + fabricated.len();
    let fabricated_ratio = if total == 0 {
        0.0
    } else {
        (fabricated.len() as f32 + contradicted.len() as f32 * 2.0)
            / (total as f32 + contradicted.len() as f32)
    };
    let score = (1.0 - fabricated_ratio).clamp(0.0, 1.0);

    CbeHallucination {
        measured: true,
        score,
        grounded,
        contradicted,
        fabricated,
        total_entities: total as u32,
        fabricated_ratio,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::context_source::ContextSource;
    use cc_manifest::{CompilationManifest, OriginalContent};
    use std::collections::HashMap;

    fn make_manifest(content: &str) -> CompilationManifest {
        let mut originals = HashMap::new();
        originals.insert(0, OriginalContent {
            content: content.to_string(),
            token_count: content.len() as u32 / 4,
            source_location: None,
        });
        CompilationManifest::new(content.to_string(), content.len() as u32 / 4, originals, vec![])
    }

    #[test]
    fn all_entities_grounded() {
        let mut rm = RollingManifest::new();
        rm.add_layer(
            ContextSource::system("codebase"), 0, "agent",
            make_manifest("def login(username): TOKEN_EXPIRY_HOURS = 24"),
        );
        let result = cbe_hallucination(&rm, "The login function uses TOKEN_EXPIRY_HOURS set to 24.");
        assert!(result.score > 0.8, "score={}", result.score);
        assert!(result.fabricated.is_empty(), "fabricated={:?}",
            result.fabricated.iter().map(|f| &f.entity).collect::<Vec<_>>());
    }

    #[test]
    fn fabricated_entities_detected() {
        let mut rm = RollingManifest::new();
        rm.add_layer(
            ContextSource::system("codebase"), 0, "agent",
            make_manifest("def login(username): pass"),
        );
        let result = cbe_hallucination(&rm, "class UserManager handles sessions via SessionCache.");
        assert!(result.score < 1.0);
        assert!(!result.fabricated.is_empty());
    }

    #[test]
    fn empty_manifest_is_not_measured() {
        let rm = RollingManifest::new();
        let result = cbe_hallucination(&rm, "def login(): TOKEN_EXPIRY = 24");
        assert!(!result.measured);
        assert!(result.fabricated.is_empty());
        assert_eq!(result.total_entities, 0);
        assert_eq!(result.fabricated_ratio, 0.0);
    }

    #[test]
    fn non_empty_manifest_is_measured() {
        let mut rm = RollingManifest::new();
        rm.add_layer(
            ContextSource::system("codebase"), 0, "agent",
            make_manifest("def login(username): pass"),
        );
        let result = cbe_hallucination(&rm, "class UserManager handles sessions via SessionCache.");
        assert!(result.measured);
        assert!(!result.fabricated.is_empty());
    }

    #[test]
    fn empty_response_perfect_score() {
        let mut rm = RollingManifest::new();
        rm.add_layer(ContextSource::system("codebase"), 0, "agent", make_manifest("def login(): pass"));
        let result = cbe_hallucination(&rm, "");
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn multi_source_provenance() {
        let mut rm = RollingManifest::new();
        rm.add_layer(
            ContextSource::system("codebase"), 0, "agent",
            make_manifest("def login(username): pass\nMAX_LOGIN_ATTEMPTS = 5"),
        );
        rm.add_layer(
            ContextSource::tool_result("web_search"), 1, "agent",
            make_manifest("OWASP recommends using bcrypt for hashing"),
        );
        // Response references entities from both sources: login (func), MAX_LOGIN_ATTEMPTS (const), OWASP (tech term)
        let result = cbe_hallucination(&rm, "def login uses MAX_LOGIN_ATTEMPTS. OWASP recommends bcrypt.");
        assert!(result.score > 0.5, "score={}, fabricated={:?}",
            result.score, result.fabricated.iter().map(|f| &f.entity).collect::<Vec<_>>());
    }
}
