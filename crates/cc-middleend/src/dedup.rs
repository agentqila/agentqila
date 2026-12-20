//! Exact deduplication pass: removes nodes with identical content, keeping the highest priority.

use std::collections::HashMap;

use cc_mir::{GraphNodeId, TokenGraph};
use cc_types::OptLevel;

use crate::pass::Pass;

/// Removes nodes with identical content, keeping the one with highest priority.
pub struct ExactDedupPass;

impl Pass for ExactDedupPass {
    fn name(&self) -> &str {
        "exact_dedup"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O1
    }

    fn run(&self, graph: &mut TokenGraph) {
        // Group nodes by content, tracking which ID to keep (highest priority)
        let mut seen: HashMap<(String, Option<String>, cc_types::ContentType), (GraphNodeId, f32)> =
            HashMap::new();
        let mut to_remove = Vec::new();

        for node in graph.nodes() {
            if matches!(
                node.classification.content_type,
                cc_types::ContentType::Conversation
                    | cc_types::ContentType::SourceCode
                    | cc_types::ContentType::Config
                    | cc_types::ContentType::TabularData
                    | cc_types::ContentType::Email
                    | cc_types::ContentType::WebContent
            ) || !graph.neighbors(node.id).is_empty()
            {
                continue;
            }
            let key = (
                node.content.clone(),
                node.section.clone(),
                node.classification.content_type,
            );
            match seen.get(&key) {
                Some(&(existing_id, existing_priority)) => {
                    if node.priority > existing_priority {
                        // New node has higher priority — remove the old one
                        to_remove.push(existing_id);
                        seen.insert(key, (node.id, node.priority));
                    } else {
                        // Existing has higher priority — remove new one
                        to_remove.push(node.id);
                    }
                }
                None => {
                    seen.insert(key, (node.id, node.priority));
                }
            }
        }

        for id in to_remove {
            graph.remove_node(id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::Classification;

    fn node(content: &str, tokens: u32, priority: f32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn dedup_removes_exact_duplicates() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("hello world", 10, 0.5));
        graph.add_node(node("hello world", 10, 0.3));
        graph.add_node(node("different", 5, 0.4));

        let pass = ExactDedupPass;
        pass.run(&mut graph);

        assert_eq!(graph.node_count(), 2);
        // The higher-priority duplicate survives
        let remaining: Vec<&GraphNode> = graph.nodes().collect();
        let hello_node = remaining
            .iter()
            .find(|n| n.content == "hello world")
            .unwrap();
        assert_eq!(hello_node.priority, 0.5);
    }

    #[test]
    fn dedup_no_op_when_no_duplicates() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("a", 10, 0.5));
        graph.add_node(node("b", 10, 0.5));

        let pass = ExactDedupPass;
        pass.run(&mut graph);

        assert_eq!(graph.node_count(), 2);
    }

    #[test]
    fn dedup_empty_graph() {
        let mut graph = TokenGraph::new();
        let pass = ExactDedupPass;
        pass.run(&mut graph);
        assert_eq!(graph.node_count(), 0);
    }
}
