//! Rolling manifest for multi-turn entity provenance.
//!
//! Accumulates compilation manifests across turns, sources, and agents.
//! Each layer is tagged with a ContextSource. Entity provenance lookups
//! check all layers — microsecond latency via string matching against
//! manifest originals.

use super::context_source::ContextSource;
use cc_manifest::CompilationManifest;
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// The provenance status of an entity found in an LLM response.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum ProvenanceStatus {
    /// Entity text found in a manifest layer — provenance confirmed.
    Grounded {
        /// Where this entity came from.
        source: ContextSource,
        /// Which conversation turn.
        turn: u32,
        /// The manifest node label that contained it.
        node_label: String,
    },
    /// Entity value contradicts a manifest entry.
    Contradicted {
        /// Source of the original value.
        source: ContextSource,
        /// Value in the manifest.
        expected: String,
        /// Value in the response.
        actual: String,
    },
    /// Entity has no provenance in any layer.
    Fabricated,
    /// Entity is a common term (excluded from scoring).
    Excluded,
}

/// Provenance lookup result for a single entity.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProvenanceResult {
    /// The entity text that was looked up.
    pub entity: String,
    /// Its provenance status.
    pub status: ProvenanceStatus,
}

/// One layer in the rolling manifest — one compilation's artifacts.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ManifestLayer {
    /// Where this content came from.
    pub source: ContextSource,
    /// Conversation turn number.
    pub turn: u32,
    /// Agent that produced/consumed this content.
    pub agent_id: String,
    /// The compilation manifest for this content.
    pub manifest: CompilationManifest,
    /// When this layer was created (unix ms).
    pub timestamp: u64,
}

/// Accumulates manifests across turns, sources, and agents.
///
/// Entity provenance lookups check all layers. Each new turn's compilation
/// adds a layer. Layers can be expired based on age.
#[derive(Debug, Clone, Default)]
pub struct RollingManifest {
    /// Manifest layers in chronological order.
    pub layers: Vec<ManifestLayer>,
}

impl RollingManifest {
    /// Create a new empty rolling manifest.
    pub fn new() -> Self {
        Self { layers: Vec::new() }
    }

    /// Add a new layer from a compilation result.
    pub fn add_layer(
        &mut self,
        source: ContextSource,
        turn: u32,
        agent_id: &str,
        manifest: CompilationManifest,
    ) {
        let timestamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis() as u64;

        self.layers.push(ManifestLayer {
            source,
            turn,
            agent_id: agent_id.to_string(),
            manifest,
            timestamp,
        });
    }

    /// Look up an entity across all layers. Returns the first match with provenance.
    ///
    /// Searches each layer's original content for the entity text.
    /// Case-insensitive substring match. Checks most recent layers first.
    pub fn lookup_entity(&self, entity: &str) -> ProvenanceResult {
        let entity_lower = entity.to_lowercase();

        for layer in self.layers.iter().rev() {
            let original = layer.manifest.restore();
            if original.to_lowercase().contains(&entity_lower) {
                return ProvenanceResult {
                    entity: entity.to_string(),
                    status: ProvenanceStatus::Grounded {
                        source: layer.source.clone(),
                        turn: layer.turn,
                        node_label: format!("{}:{}", layer.source.kind, layer.source.provider),
                    },
                };
            }
        }

        ProvenanceResult {
            entity: entity.to_string(),
            status: ProvenanceStatus::Fabricated,
        }
    }

    /// Look up a key across all layers and return all values found.
    ///
    /// Searches for patterns like `KEY = value` or `KEY: value` in originals.
    pub fn lookup_value(&self, key: &str) -> Vec<(ContextSource, String)> {
        use regex::Regex;

        let pattern = format!(
            r"(?i)\b{}\b\s*[=:]\s*(\S+)",
            regex::escape(key)
        );
        let re = match Regex::new(&pattern) {
            Ok(r) => r,
            Err(_) => return vec![],
        };

        let mut results = Vec::new();
        for layer in &self.layers {
            let original = layer.manifest.restore();
            for cap in re.captures_iter(&original) {
                if let Some(val) = cap.get(1) {
                    results.push((layer.source.clone(), val.as_str().to_string()));
                }
            }
        }
        results
    }

    /// Diff entities between two agents' layers.
    ///
    /// Returns entity names that appear in agent_a's layers but not in agent_b's.
    /// Used for handoff quality detection.
    pub fn handoff_diff(&self, agent_a: &str, agent_b: &str) -> Vec<String> {
        let entities_a = self.entities_for_agent(agent_a);
        let entities_b = self.entities_for_agent(agent_b);
        entities_a.difference(&entities_b).cloned().collect()
    }

    /// Public wrapper exposing `entities_for_agent` for callers (e.g. the
    /// multi-agent CBE signals in `cbe::multi_agent`) that need an agent's
    /// full entity set beyond what `handoff_diff` already computes.
    pub fn all_entities_for_agent(&self, agent_id: &str) -> HashSet<String> {
        self.entities_for_agent(agent_id)
    }

    /// Get all entity-like words from an agent's layers.
    fn entities_for_agent(&self, agent_id: &str) -> HashSet<String> {
        use crate::entities::extract_entities;

        let mut entities = HashSet::new();
        for layer in &self.layers {
            if layer.agent_id == agent_id {
                let original = layer.manifest.restore();
                for e in extract_entities(&original) {
                    entities.insert(e.text);
                }
            }
        }
        entities
    }

    /// Expire layers older than max_age_ms.
    pub fn expire(&mut self, max_age_ms: u64) {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis() as u64;

        self.layers.retain(|layer| now - layer.timestamp < max_age_ms);
    }

    /// Get all entities across all layers.
    pub fn all_entities(&self) -> HashSet<String> {
        use crate::entities::extract_entities;

        let mut entities = HashSet::new();
        for layer in &self.layers {
            let original = layer.manifest.restore();
            for e in extract_entities(&original) {
                entities.insert(e.text);
            }
        }
        entities
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_manifest::OriginalContent;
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
    fn empty_manifest_returns_fabricated() {
        let rm = RollingManifest::new();
        let result = rm.lookup_entity("anything");
        assert!(matches!(result.status, ProvenanceStatus::Fabricated));
    }

    #[test]
    fn entity_found_in_layer() {
        let mut rm = RollingManifest::new();
        let m = make_manifest("TOKEN_EXPIRY_HOURS = 24");
        rm.add_layer(ContextSource::system("codebase"), 0, "agent-1", m);

        let result = rm.lookup_entity("TOKEN_EXPIRY_HOURS");
        assert!(matches!(result.status, ProvenanceStatus::Grounded { .. }));
    }

    #[test]
    fn entity_not_found_is_fabricated() {
        let mut rm = RollingManifest::new();
        let m = make_manifest("TOKEN_EXPIRY_HOURS = 24");
        rm.add_layer(ContextSource::system("codebase"), 0, "agent-1", m);

        let result = rm.lookup_entity("NONEXISTENT_VAR");
        assert!(matches!(result.status, ProvenanceStatus::Fabricated));
    }

    #[test]
    fn value_lookup_finds_values() {
        let mut rm = RollingManifest::new();
        let m = make_manifest("MAX_RETRIES = 5\nTIMEOUT = 30");
        rm.add_layer(ContextSource::system("config"), 0, "agent-1", m);

        let values = rm.lookup_value("MAX_RETRIES");
        assert!(!values.is_empty());
    }

    #[test]
    fn multi_layer_provenance() {
        let mut rm = RollingManifest::new();

        let m1 = make_manifest("def login(username):");
        rm.add_layer(ContextSource::system("codebase"), 0, "code-agent", m1);

        let m2 = make_manifest("OWASP recommends bcrypt for password hashing");
        rm.add_layer(ContextSource::tool_result("web_search"), 1, "research-agent", m2);

        let r1 = rm.lookup_entity("login");
        assert!(matches!(r1.status, ProvenanceStatus::Grounded { .. }));

        let r2 = rm.lookup_entity("bcrypt");
        assert!(matches!(r2.status, ProvenanceStatus::Grounded { .. }));

        let r3 = rm.lookup_entity("argon2");
        assert!(matches!(r3.status, ProvenanceStatus::Fabricated));
    }

    #[test]
    fn handoff_diff_detects_lost_entities() {
        let mut rm = RollingManifest::new();

        let m1 = make_manifest("def login(): pass\ndef signup(): pass");
        rm.add_layer(ContextSource::system("codebase"), 0, "agent-a", m1);

        let m2 = make_manifest("def login(): pass");
        rm.add_layer(ContextSource::system("codebase"), 1, "agent-b", m2);

        let lost = rm.handoff_diff("agent-a", "agent-b");
        assert!(lost.contains(&"signup".to_string()));
    }
}
