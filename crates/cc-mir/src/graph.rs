//! Token Graph types: nodes, edges, and the graph container.

use cc_types::{Classification, SourceRef};
use serde::{Deserialize, Serialize};

/// Unique identifier for a node in the Token Graph.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct GraphNodeId(pub u32);

/// A node in the Token Graph — a content chunk with metadata.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GraphNode {
    /// Unique node identifier.
    pub id: GraphNodeId,
    /// The textual content of this chunk.
    pub content: String,
    /// Token count for this chunk.
    pub token_count: u32,
    /// Priority score in [0.0, 1.0]. Higher = more important to keep.
    pub priority: f32,
    /// Classification from Jev.
    pub classification: Classification,
    /// Budget section this node belongs to.
    pub section: Option<String>,
    /// Sources that contributed this node (empty for single-source compilation).
    pub sources: Vec<SourceRef>,
}

/// The kind of relationship between two graph nodes.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum EdgeKind {
    /// Nodes contain identical content.
    Duplicates,
    /// Source node depends on target node.
    DependsOn,
    /// Source node references target node.
    References,
    /// Nodes are similar with the given score.
    SimilarTo(f32),
}

/// A directed edge in the Token Graph.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Edge {
    /// The source node of this edge.
    pub from: GraphNodeId,
    /// The target node of this edge.
    pub to: GraphNodeId,
    /// The kind of relationship.
    pub kind: EdgeKind,
}

/// The Mid-Level IR: a directed graph of content chunks with relationship edges.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenGraph {
    nodes: Vec<Option<GraphNode>>,
    edges: Vec<Edge>,
    next_id: u32,
}

impl TokenGraph {
    /// Create an empty graph.
    pub fn new() -> Self {
        Self {
            nodes: Vec::new(),
            edges: Vec::new(),
            next_id: 0,
        }
    }

    /// Add a node to the graph. Returns the assigned ID.
    pub fn add_node(&mut self, mut node: GraphNode) -> GraphNodeId {
        let id = GraphNodeId(self.next_id);
        node.id = id;
        self.next_id += 1;
        if self.nodes.len() <= id.0 as usize {
            self.nodes.resize_with(id.0 as usize + 1, || None);
        }
        self.nodes[id.0 as usize] = Some(node);
        id
    }

    /// Add an edge to the graph.
    pub fn add_edge(&mut self, edge: Edge) {
        self.edges.push(edge);
    }

    /// Get a node by ID.
    pub fn get_node(&self, id: GraphNodeId) -> Option<&GraphNode> {
        self.nodes.get(id.0 as usize).and_then(|n| n.as_ref())
    }

    /// Get a mutable node by ID.
    pub fn get_node_mut(&mut self, id: GraphNodeId) -> Option<&mut GraphNode> {
        self.nodes.get_mut(id.0 as usize).and_then(|n| n.as_mut())
    }

    /// Remove a node and all edges connected to it.
    pub fn remove_node(&mut self, id: GraphNodeId) {
        if let Some(slot) = self.nodes.get_mut(id.0 as usize) {
            *slot = None;
        }
        self.edges.retain(|e| e.from != id && e.to != id);
    }

    /// Get outgoing neighbors of a node.
    pub fn neighbors(&self, id: GraphNodeId) -> Vec<GraphNodeId> {
        self.edges
            .iter()
            .filter(|e| e.from == id)
            .map(|e| e.to)
            .collect()
    }

    /// Count of live nodes.
    pub fn node_count(&self) -> usize {
        self.nodes.iter().filter(|n| n.is_some()).count()
    }

    /// Total tokens across all live nodes.
    pub fn total_tokens(&self) -> u32 {
        self.nodes
            .iter()
            .filter_map(|n| n.as_ref())
            .map(|n| n.token_count)
            .sum()
    }

    /// Iterate over all live nodes.
    pub fn nodes(&self) -> impl Iterator<Item = &GraphNode> {
        self.nodes.iter().filter_map(|n| n.as_ref())
    }

    /// Iterate over all edges.
    pub fn edges(&self) -> &[Edge] {
        &self.edges
    }
}

impl Default for TokenGraph {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::Classification;

    fn make_node(id: u32, content: &str, tokens: u32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(id),
            content: content.to_string(),
            token_count: tokens,
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn node_tracks_sources() {
        use cc_types::{SourceId, SourceRef};
        let node = GraphNode {
            id: GraphNodeId(0),
            content: "hello".to_string(),
            token_count: 5,
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![SourceRef {
                source_id: SourceId(1),
                original_node_id: 3,
            }],
        };
        assert_eq!(node.sources.len(), 1);
        assert_eq!(node.sources[0].source_id, SourceId(1));
        assert_eq!(node.sources[0].original_node_id, 3);
    }

    #[test]
    fn empty_graph() {
        let g = TokenGraph::new();
        assert_eq!(g.node_count(), 0);
        assert_eq!(g.total_tokens(), 0);
    }

    #[test]
    fn add_nodes_and_edges() {
        let mut g = TokenGraph::new();
        let id1 = g.add_node(make_node(0, "hello", 10));
        let id2 = g.add_node(make_node(1, "world", 20));
        g.add_edge(Edge {
            from: id1,
            to: id2,
            kind: EdgeKind::DependsOn,
        });
        assert_eq!(g.node_count(), 2);
        assert_eq!(g.total_tokens(), 30);
        assert_eq!(g.neighbors(id1).len(), 1);
        assert_eq!(g.neighbors(id2).len(), 0);
    }

    #[test]
    fn remove_node() {
        let mut g = TokenGraph::new();
        let id1 = g.add_node(make_node(0, "a", 10));
        let id2 = g.add_node(make_node(1, "b", 20));
        g.add_edge(Edge {
            from: id1,
            to: id2,
            kind: EdgeKind::Duplicates,
        });
        g.remove_node(id1);
        assert_eq!(g.node_count(), 1);
        assert_eq!(g.total_tokens(), 20);
    }

    #[test]
    fn graph_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<TokenGraph>();
    }

    #[test]
    fn get_node_returns_correct_node() {
        let mut g = TokenGraph::new();
        let id = g.add_node(make_node(0, "content", 42));
        let node = g.get_node(id).expect("node should exist");
        assert_eq!(node.content, "content");
        assert_eq!(node.token_count, 42);
    }

    #[test]
    fn remove_node_clears_edges() {
        let mut g = TokenGraph::new();
        let id1 = g.add_node(make_node(0, "a", 5));
        let id2 = g.add_node(make_node(1, "b", 5));
        let id3 = g.add_node(make_node(2, "c", 5));
        g.add_edge(Edge { from: id1, to: id2, kind: EdgeKind::References });
        g.add_edge(Edge { from: id2, to: id3, kind: EdgeKind::DependsOn });
        g.remove_node(id2);
        assert_eq!(g.edges().len(), 0);
    }

    #[test]
    fn similar_to_edge_stores_score() {
        let mut g = TokenGraph::new();
        let id1 = g.add_node(make_node(0, "a", 5));
        let id2 = g.add_node(make_node(1, "b", 5));
        g.add_edge(Edge {
            from: id1,
            to: id2,
            kind: EdgeKind::SimilarTo(0.85),
        });
        match &g.edges()[0].kind {
            EdgeKind::SimilarTo(score) => assert!((*score - 0.85).abs() < 1e-6),
            _ => panic!("wrong edge kind"),
        }
    }
}
