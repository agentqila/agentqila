//! Locality reorder pass: boosts priority of nodes near high-priority nodes.

use cc_mir::TokenGraph;
use cc_types::OptLevel;

use crate::pass::Pass;

/// Boosts priority of nodes that are neighbors of high-priority nodes.
/// This keeps related content together and improves context locality for the LLM.
pub struct LocalityReorderPass {
    /// How much priority bleeds from a high-priority node to its neighbors.
    pub bleed_factor: f32,
}

impl Default for LocalityReorderPass {
    fn default() -> Self {
        Self { bleed_factor: 0.1 }
    }
}

impl Pass for LocalityReorderPass {
    fn name(&self) -> &str {
        "locality_reorder"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O1
    }

    fn run(&self, graph: &mut TokenGraph) {
        // Collect priority boosts first (avoid borrow conflicts)
        let mut boosts: Vec<(cc_mir::GraphNodeId, f32)> = Vec::new();

        for node in graph.nodes() {
            if node.priority > 0.7 {
                let neighbors = graph.neighbors(node.id);
                for neighbor_id in neighbors {
                    boosts.push((neighbor_id, self.bleed_factor));
                }
            }
        }

        // Apply boosts
        for (id, boost) in boosts {
            if let Some(node) = graph.get_node_mut(id) {
                node.priority = (node.priority + boost).min(1.0);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::Classification;

    #[test]
    fn boosts_neighbors_of_high_priority_nodes() {
        let mut graph = TokenGraph::new();
        let id1 = graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "important".to_string(),
            token_count: 10,
            priority: 0.9,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });
        let id2 = graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "neighbor".to_string(),
            token_count: 10,
            priority: 0.3,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });
        graph.add_edge(Edge {
            from: id1,
            to: id2,
            kind: EdgeKind::DependsOn,
        });

        let pass = LocalityReorderPass::default();
        pass.run(&mut graph);

        let boosted = graph.get_node(id2).unwrap();
        assert!(
            boosted.priority > 0.3,
            "priority should be boosted: {}",
            boosted.priority
        );
    }

    #[test]
    fn does_not_boost_beyond_one() {
        let mut graph = TokenGraph::new();
        let id1 = graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "a".to_string(),
            token_count: 10,
            priority: 0.95,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });
        let id2 = graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "b".to_string(),
            token_count: 10,
            priority: 0.95,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });
        graph.add_edge(Edge {
            from: id1,
            to: id2,
            kind: EdgeKind::References,
        });

        LocalityReorderPass::default().run(&mut graph);

        let node = graph.get_node(id2).unwrap();
        assert!(node.priority <= 1.0);
    }
}
