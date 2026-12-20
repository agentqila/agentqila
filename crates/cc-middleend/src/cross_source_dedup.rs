//! Cross-source deduplication pass: merges identical content blocks across different sources,
//! preserving full provenance by transferring SourceRefs to the representative node.

use std::collections::HashMap;

use cc_mir::{GraphNodeId, TokenGraph};
use cc_types::{
    source::{SourceId, SourceRef},
    OptLevel,
};

use crate::pass::Pass;

/// Deduplicates identical content blocks across different sources.
///
/// Equivalence key: `(content_text, section)` — both must match.
///
/// Only merges nodes from **different** sources. Same-source duplicates are
/// left for [`ExactDedupPass`](crate::ExactDedupPass). Nodes with no `sources`
/// (empty provenance vec) are skipped entirely.
pub struct CrossSourceDedupPass;

impl Pass for CrossSourceDedupPass {
    fn name(&self) -> &str {
        "cross_source_dedup"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O1
    }

    fn run(&self, graph: &mut TokenGraph) {
        // Map from equivalence key to (representative_id, set_of_source_ids_seen)
        let mut seen: HashMap<(String, Option<String>), (GraphNodeId, Vec<SourceId>)> =
            HashMap::new();

        // Collect node data first (to avoid borrow issues during mutation)
        let nodes: Vec<(GraphNodeId, String, Option<String>, Vec<SourceRef>)> = graph
            .nodes()
            .map(|n| (n.id, n.content.clone(), n.section.clone(), n.sources.clone()))
            .collect();

        // Sort by node ID to ensure first occurrence (lowest ID) is representative
        let mut nodes_sorted = nodes;
        nodes_sorted.sort_by_key(|(id, _, _, _)| id.0);

        // Track which nodes to remove and which source refs to add to representatives
        let mut to_remove: Vec<GraphNodeId> = Vec::new();
        let mut extra_refs: HashMap<GraphNodeId, Vec<SourceRef>> = HashMap::new();

        for (node_id, content, section, sources) in &nodes_sorted {
            // Skip nodes with no provenance
            if sources.is_empty() {
                continue;
            }

            let key = (content.clone(), section.clone());

            match seen.get_mut(&key) {
                Some((rep_id, seen_source_ids)) => {
                    // Determine which of this node's sources are new (not yet seen)
                    let new_cross_sources: Vec<SourceRef> = sources
                        .iter()
                        .filter(|sr| !seen_source_ids.contains(&sr.source_id))
                        .cloned()
                        .collect();

                    if new_cross_sources.is_empty() {
                        // All of this node's sources are already covered.
                        // Only remove if at least one source is DIFFERENT from all
                        // of the representative's initial sources — i.e., this is a
                        // cross-source duplicate (not a same-source duplicate that
                        // should be handled by ExactDedupPass).
                        //
                        // Heuristic: if every source_id in this node also appears in
                        // seen_source_ids BUT there is more than one distinct source_id
                        // across the seen set, then cross-source merging already happened
                        // and this node is a true duplicate.
                        //
                        // Simpler rule: remove only if this node has a source_id that
                        // differs from its own first source_id as registered with the rep.
                        // Actually the cleanest rule: only cross-source dedup fires when
                        // this node's source_id != rep's source_id.
                        let rep_source_id = seen_source_ids.first().copied();
                        let this_has_different_source = sources
                            .iter()
                            .any(|sr| Some(sr.source_id) != rep_source_id);

                        if this_has_different_source {
                            // This node is from a different source, fully covered — remove
                            to_remove.push(*node_id);
                        }
                        // else: same source as representative → leave for ExactDedupPass
                    } else {
                        // This node contributes at least one new (cross-source) SourceRef
                        // Transfer them to the representative and remove this node.
                        let refs_for_rep = extra_refs.entry(*rep_id).or_default();
                        for sr in &new_cross_sources {
                            refs_for_rep.push(sr.clone());
                            seen_source_ids.push(sr.source_id);
                        }
                        to_remove.push(*node_id);
                    }
                }
                None => {
                    // First occurrence — this becomes the representative
                    let source_ids: Vec<SourceId> =
                        sources.iter().map(|sr| sr.source_id).collect();
                    seen.insert(key, (*node_id, source_ids));
                }
            }
        }

        // Apply extra SourceRefs to representatives before removing duplicates
        for (rep_id, refs) in extra_refs {
            if let Some(node) = graph.get_node_mut(rep_id) {
                node.sources.extend(refs);
            }
        }

        // Remove merged duplicates
        for id in to_remove {
            graph.remove_node(id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_hir;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    use cc_types::{Classification, SourceId, SourceRef};

    fn node_from(content: &str, source_id: u32, section: Option<&str>) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: cc_hir::estimate_tokens(content),
            priority: 0.5,
            classification: Classification::default(),
            section: section.map(String::from),
            sources: vec![SourceRef {
                source_id: SourceId(source_id),
                original_node_id: 0,
            }],
        }
    }

    #[test]
    fn deduplicates_identical_blocks_across_sources() {
        let mut graph = TokenGraph::new();
        graph.add_node(node_from("same content", 0, None));
        graph.add_node(node_from("same content", 1, None));

        let pass = CrossSourceDedupPass;
        pass.run(&mut graph);

        assert_eq!(graph.node_count(), 1);
        // The surviving node should have 2 SourceRefs
        let node = graph.nodes().next().unwrap();
        assert_eq!(node.sources.len(), 2);
    }

    #[test]
    fn preserves_same_text_under_different_sections() {
        let mut graph = TokenGraph::new();
        graph.add_node(node_from("Price: $499", 0, Some("Product A")));
        graph.add_node(node_from("Price: $499", 1, Some("Product B")));

        let pass = CrossSourceDedupPass;
        pass.run(&mut graph);

        // Different sections → not considered duplicates
        assert_eq!(graph.node_count(), 2);
    }

    #[test]
    fn does_not_dedup_within_same_source() {
        let mut graph = TokenGraph::new();
        graph.add_node(node_from("identical text", 0, None));
        graph.add_node(node_from("identical text", 0, None));

        let pass = CrossSourceDedupPass;
        pass.run(&mut graph);

        // Both from source 0 — cross-source dedup should not touch them
        assert_eq!(graph.node_count(), 2);
    }

    #[test]
    fn keeps_first_occurrence_as_representative() {
        let mut graph = TokenGraph::new();
        let id0 = graph.add_node(node_from("hello world", 0, None));
        let _id1 = graph.add_node(node_from("hello world", 1, None));

        let pass = CrossSourceDedupPass;
        pass.run(&mut graph);

        assert_eq!(graph.node_count(), 1);
        // The first node (id0) should be the representative
        assert!(graph.get_node(id0).is_some(), "first node should be kept");
    }

    #[test]
    fn transfers_provenance_to_retained_node() {
        let mut graph = TokenGraph::new();
        graph.add_node(node_from("shared content", 0, None));
        graph.add_node(node_from("shared content", 1, None));
        graph.add_node(node_from("shared content", 2, None));

        let pass = CrossSourceDedupPass;
        pass.run(&mut graph);

        assert_eq!(graph.node_count(), 1);
        let node = graph.nodes().next().unwrap();
        assert_eq!(node.sources.len(), 3, "should have SourceRefs from all 3 sources");

        // Verify all 3 source IDs are present
        let source_ids: Vec<u32> = node.sources.iter().map(|sr| sr.source_id.0).collect();
        assert!(source_ids.contains(&0));
        assert!(source_ids.contains(&1));
        assert!(source_ids.contains(&2));
    }

    #[test]
    fn skips_nodes_without_provenance() {
        let mut graph = TokenGraph::new();
        // Two identical nodes with empty sources vec
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "no provenance".to_string(),
            token_count: cc_hir::estimate_tokens("no provenance"),
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "no provenance".to_string(),
            token_count: cc_hir::estimate_tokens("no provenance"),
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });

        let pass = CrossSourceDedupPass;
        pass.run(&mut graph);

        // No provenance → pass skips them → both kept
        assert_eq!(graph.node_count(), 2);
    }
}
