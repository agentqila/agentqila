//! Records optimization actions during compilation.

use std::collections::HashMap;
use cc_mir::GraphNode;
use cc_types::Complexity;
use crate::manifest::CompilationManifest;
use crate::types::{ManifestAction, ManifestEntry, OriginalContent};

/// Content-free receipt for an accepted compiler pass. Token counts are estimates.
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize, PartialEq, Eq)]
pub struct PassReceipt {
    /// Static compiler pass name; never a source label.
    pub pass: String,
    /// Estimated tokens before the pass.
    pub before_tokens: u32,
    /// Estimated tokens after the accepted pass.
    pub after_tokens: u32,
    /// Existing nodes whose content changed.
    pub changed_nodes: u32,
    /// Nodes removed by the pass.
    pub removed_nodes: u32,
}

/// Records optimization actions for manifest generation.
#[derive(Debug, Clone)]
pub struct ManifestRecorder {
    entries: Vec<ManifestEntry>,
    originals: HashMap<u32, OriginalContent>,
    receipts: Vec<PassReceipt>,
}

impl ManifestRecorder {
    /// Create a new empty recorder.
    pub fn new() -> Self {
        Self {
            entries: Vec::new(),
            originals: HashMap::new(),
            receipts: Vec::new(),
        }
    }

    /// Record bounded metadata without copying original content or source labels.
    pub fn receipt(&mut self, pass: &str, before: &cc_mir::TokenGraph, after: &cc_mir::TokenGraph) {
        if self.receipts.len() >= 32 { return; }
        let mut changed_nodes = 0;
        let mut removed_nodes = 0;
        for node in before.nodes() {
            match after.get_node(node.id) {
                None => removed_nodes += 1,
                Some(next) if next.content != node.content => changed_nodes += 1,
                _ => {},
            }
        }
        self.receipts.push(PassReceipt {
            pass: pass.to_owned(), before_tokens: before.total_tokens(), after_tokens: after.total_tokens(),
            changed_nodes, removed_nodes,
        });
    }

    /// Accepted pass metadata, without original content.
    pub fn receipts(&self) -> &[PassReceipt] { &self.receipts }

    /// Snapshot a node's content before modification.
    pub fn snapshot(&mut self, node: &GraphNode) {
        self.originals.entry(node.id.0).or_insert_with(|| OriginalContent {
            content: node.content.clone(),
            token_count: node.token_count,
            source_location: node.section.clone(),
        });
    }

    /// Record an action taken on a node.
    pub fn record(
        &mut self,
        node_id: u32,
        label: &str,
        action: ManifestAction,
        pass: &str,
        relevance: Option<f32>,
        complexity: Complexity,
    ) {
        self.entries.push(ManifestEntry {
            node_id,
            node_label: label.to_string(),
            action,
            pass_name: pass.to_string(),
            relevance,
            complexity,
            value_state: None,
        });
    }

    /// Build the final manifest from recorded data.
    pub fn build(self, original_input: &str) -> CompilationManifest {
        CompilationManifest::new(
            original_input.to_string(),
            cc_hir::estimate_tokens(original_input),
            self.originals,
            self.entries,
        )
    }
}

impl Default for ManifestRecorder {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::{GraphNode, GraphNodeId};
    use cc_types::{Classification, Complexity};

    #[test]
    fn snapshot_preserves_content() {
        let mut recorder = ManifestRecorder::new();
        let node = GraphNode {
            id: GraphNodeId(42),
            content: "original text".to_string(),
            token_count: 10,
            priority: 0.5,
            classification: Classification::default(),
            section: Some("file.py".to_string()),
            sources: vec![],
        };
        recorder.snapshot(&node);
        let manifest = recorder.build("input");
        let expanded = manifest.expand("file.py").unwrap();
        assert_eq!(expanded, "original text");
    }

    #[test]
    fn snapshot_does_not_overwrite() {
        let mut recorder = ManifestRecorder::new();
        let node1 = GraphNode {
            id: GraphNodeId(1), content: "first".to_string(),
            token_count: 5, priority: 0.5,
            classification: Classification::default(), section: Some("a.py".to_string()),
            sources: vec![],
        };
        recorder.snapshot(&node1);
        // Snapshot again with different content — should NOT overwrite
        let node2 = GraphNode {
            id: GraphNodeId(1), content: "second".to_string(),
            token_count: 5, priority: 0.5,
            classification: Classification::default(), section: Some("a.py".to_string()),
            sources: vec![],
        };
        recorder.snapshot(&node2);
        let manifest = recorder.build("");
        assert_eq!(manifest.expand("a.py").unwrap(), "first");
    }

    #[test]
    fn record_tracks_entries() {
        let mut recorder = ManifestRecorder::new();
        recorder.record(1, "func_a", ManifestAction::Kept, "test_pass", None, Complexity::Low);
        recorder.record(2, "func_b", ManifestAction::Pruned { reason: "low".to_string() },
            "test_pass", Some(0.1), Complexity::Low);
        let manifest = recorder.build("");
        assert_eq!(manifest.changes().len(), 2);
    }
}
