//! The compilation manifest — restore, expand, inspect.

use std::collections::HashMap;
use serde::{Deserialize, Serialize};
use crate::types::{ManifestAction, ManifestEntry, OriginalContent};

/// Summary of what the compilation did.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ManifestSummary {
    /// Nodes left unchanged.
    pub nodes_kept: u32,
    /// Nodes whose content was summarized.
    pub nodes_summarized: u32,
    /// Nodes removed entirely.
    pub nodes_pruned: u32,
    /// Nodes merged with duplicates.
    pub nodes_merged: u32,
    /// Total tokens before optimization.
    pub tokens_before: u32,
    /// Total tokens after optimization.
    pub tokens_after: u32,
    /// Compression ratio (output/input).
    pub compression_ratio: f32,
}

/// A compilation manifest recording all optimization actions.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CompilationManifest {
    original_input: String,
    original_tokens: u32,
    originals: HashMap<u32, OriginalContent>,
    changes: Vec<ManifestEntry>,
}

impl CompilationManifest {
    /// Create a new manifest.
    pub fn new(
        original_input: String,
        original_tokens: u32,
        originals: HashMap<u32, OriginalContent>,
        changes: Vec<ManifestEntry>,
    ) -> Self {
        Self { original_input, original_tokens, originals, changes }
    }

    /// Full restoration — return the original input.
    pub fn restore(&self) -> String {
        self.original_input.clone()
    }

    /// Selective expansion — get original content for a specific section.
    pub fn expand(&self, section: &str) -> Option<String> {
        self.originals.values()
            .find(|oc| oc.source_location.as_deref() == Some(section))
            .map(|oc| oc.content.clone())
    }

    /// Inspect all changes.
    pub fn changes(&self) -> &[ManifestEntry] {
        &self.changes
    }

    /// Generate a summary of what was done.
    pub fn summary(&self) -> ManifestSummary {
        let mut kept = 0u32;
        let mut summarized = 0u32;
        let mut pruned = 0u32;
        let mut merged = 0u32;

        for entry in &self.changes {
            match &entry.action {
                ManifestAction::Kept => kept += 1,
                ManifestAction::Summarized { .. } => summarized += 1,
                ManifestAction::Pruned { .. } => pruned += 1,
                ManifestAction::Merged { .. } => merged += 1,
                ManifestAction::Normalized { .. } => {} // not counted separately
            }
        }

        let tokens_after = self.original_tokens.saturating_sub(
            self.changes.iter().map(|e| match &e.action {
                ManifestAction::Summarized { original_tokens, new_tokens, .. } => original_tokens - new_tokens,
                ManifestAction::Pruned { .. } => {
                    self.originals.get(&e.node_id).map_or(0, |o| o.token_count)
                }
                ManifestAction::Normalized { tokens_saved, .. } => *tokens_saved,
                _ => 0,
            }).sum::<u32>()
        );

        let compression_ratio = if self.original_tokens > 0 {
            tokens_after as f32 / self.original_tokens as f32
        } else {
            1.0
        };

        ManifestSummary {
            nodes_kept: kept,
            nodes_summarized: summarized,
            nodes_pruned: pruned,
            nodes_merged: merged,
            tokens_before: self.original_tokens,
            tokens_after,
            compression_ratio,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::types::*;
    use crate::recorder::ManifestRecorder;
    use cc_types::Complexity;

    #[test]
    fn restore_returns_original() {
        let manifest = CompilationManifest::new(
            "original content".to_string(), 5, HashMap::new(), vec![],
        );
        assert_eq!(manifest.restore(), "original content");
    }

    #[test]
    fn expand_finds_section() {
        let mut originals = HashMap::new();
        originals.insert(0, OriginalContent {
            content: "def login(): pass".to_string(),
            token_count: 10,
            source_location: Some("auth.py".to_string()),
        });
        let manifest = CompilationManifest::new("".to_string(), 10, originals, vec![]);
        assert_eq!(manifest.expand("auth.py").unwrap(), "def login(): pass");
        assert!(manifest.expand("missing.py").is_none());
    }

    #[test]
    fn summary_counts_actions() {
        let changes = vec![
            ManifestEntry {
                node_id: 0, node_label: "a".to_string(),
                action: ManifestAction::Kept,
                pass_name: "test".to_string(), relevance: None, complexity: Complexity::Low,
                value_state: None,
            },
            ManifestEntry {
                node_id: 1, node_label: "b".to_string(),
                action: ManifestAction::Pruned { reason: "low relevance".to_string() },
                pass_name: "test".to_string(), relevance: Some(0.1), complexity: Complexity::Low,
                value_state: None,
            },
            ManifestEntry {
                node_id: 2, node_label: "c".to_string(),
                action: ManifestAction::Summarized { original_tokens: 100, new_tokens: 25, reason: "body collapsed to signature".to_string() },
                pass_name: "test".to_string(), relevance: Some(0.3), complexity: Complexity::Medium,
                value_state: None,
            },
        ];
        let mut originals = HashMap::new();
        originals.insert(1, OriginalContent {
            content: "pruned".to_string(), token_count: 50, source_location: None,
        });
        let manifest = CompilationManifest::new("".to_string(), 200, originals, changes);
        let s = manifest.summary();
        assert_eq!(s.nodes_kept, 1);
        assert_eq!(s.nodes_pruned, 1);
        assert_eq!(s.nodes_summarized, 1);
        assert_eq!(s.tokens_before, 200);
    }

    #[test]
    fn empty_manifest_summary() {
        let manifest = CompilationManifest::new("".to_string(), 0, HashMap::new(), vec![]);
        let s = manifest.summary();
        assert_eq!(s.compression_ratio, 1.0);
    }

    #[test]
    fn manifest_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<CompilationManifest>();
        assert_send_sync::<ManifestRecorder>();
    }
}
