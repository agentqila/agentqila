//! Lowering pass: converts a SemanticTree (High-Level IR) into a TokenGraph (Mid-Level IR).

use cc_hir::{SemanticNode, SemanticTree};
use cc_types::Classification;

use crate::graph::{Edge, EdgeKind, GraphNode, GraphNodeId, TokenGraph};

/// Lower a [`SemanticTree`] (High-Level IR) into a [`TokenGraph`] (Mid-Level IR).
///
/// Flattens the tree into a directed graph of content chunks, emitting
/// `DependsOn` edges from child nodes to their parent code block.
pub fn lower(tree: &SemanticTree) -> TokenGraph {
    let mut graph = TokenGraph::new();
    lower_node(&tree.root, &mut graph, None);
    graph
}

fn lower_node(
    node: &SemanticNode,
    graph: &mut TokenGraph,
    parent_id: Option<GraphNodeId>,
) -> Option<GraphNodeId> {
    match node {
        SemanticNode::Root { children } => {
            for child in children {
                lower_node(child, graph, None);
            }
            None
        }

        SemanticNode::CodeBlock {
            language,
            file,
            children,
            source_text,
            annotation,
            classification,
        } => {
            let content = source_text.clone().unwrap_or_else(|| {
                format!(
                    "// File: {} ({})",
                    file.as_deref().unwrap_or("unknown"),
                    language
                )
            });
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0), // overwritten by add_node
                content,
                token_count: annotation.token_count,
                priority: base_priority(classification),
                classification: classification.clone(),
                section: file.clone(),
                sources: vec![],
            });
            if source_text.is_some() {
                return Some(id);
            }
            for child in children {
                if let Some(child_id) = lower_node(child, graph, Some(id)) {
                    graph.add_edge(Edge {
                        from: child_id,
                        to: id,
                        kind: EdgeKind::DependsOn,
                    });
                }
            }
            Some(id)
        }

        SemanticNode::FunctionDef {
            body,
            annotation,
            classification,
            ..
        } => {
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0),
                content: body.clone(),
                token_count: annotation.token_count,
                priority: base_priority(classification),
                classification: classification.clone(),
                section: annotation.source_location.clone(),
                sources: vec![],
            });
            Some(id)
        }

        SemanticNode::Document {
            source,
            sections,
            annotation: _,
            classification,
            ..
        } => {
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0),
                content: String::new(), // document root — no marker in output
                token_count: 0,         // empty root doesn't contribute tokens
                priority: base_priority(classification),
                classification: classification.clone(),
                section: source.clone(),
                sources: vec![],
            });
            for section in sections {
                lower_node(section, graph, Some(id));
            }
            Some(id)
        }

        SemanticNode::Section {
            heading,
            depth,
            content,
            annotation,
            ..
        } => {
            let inherited = parent_id
                .and_then(|id| graph.get_node(id))
                .map(|n| (n.classification.clone(), n.section.clone()))
                .unwrap_or_default();
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0),
                content: if heading.trim().is_empty() {
                    content.clone()
                } else {
                    format!(
                        "{} {}\n{}",
                        "#".repeat((*depth).clamp(1, 6) as usize),
                        heading,
                        content
                    )
                },
                token_count: annotation.token_count,
                priority: 0.5,
                classification: inherited.0,
                section: inherited.1,
                sources: vec![],
            });
            Some(id)
        }

        SemanticNode::Conversation {
            messages,
            annotation: _,
            classification,
        } => {
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0),
                content: String::new(),
                token_count: 0,
                priority: base_priority(classification),
                classification: classification.clone(),
                section: Some("conversation".to_string()),
                sources: vec![],
            });
            for msg in messages {
                lower_node(msg, graph, Some(id));
            }
            Some(id)
        }

        SemanticNode::Message {
            role,
            content,
            turn,
            annotation,
        } => {
            // Turn indices increase chronologically; later turns get higher priority.
            let recency_boost = 1.0 - 1.0 / (1.0 + (*turn as f32 * 0.1));
            let priority = (0.3 + recency_boost * 0.5).min(1.0);
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0),
                content: format!("{}: {}", role, content),
                token_count: annotation.token_count,
                priority,
                classification: Classification {
                    content_type: cc_types::ContentType::Conversation,
                    ..Default::default()
                },
                section: Some("conversation".to_string()),
                sources: vec![],
            });
            Some(id)
        }

        SemanticNode::RetrievedChunk {
            source,
            score,
            content,
            annotation,
            classification,
            ..
        } => {
            let id = graph.add_node(GraphNode {
                id: GraphNodeId(0),
                content: content.clone(),
                token_count: annotation.token_count,
                priority: score.clamp(0.0, 1.0),
                classification: classification.clone(),
                section: Some(if source.is_empty() {
                    "retrieved".to_string()
                } else {
                    source.clone()
                }),
                sources: vec![],
            });
            Some(id)
        }
    }
}

/// Base priority derived from classification.
///
/// Definitions and interfaces score highest; boilerplate scores lowest.
fn base_priority(classification: &Classification) -> f32 {
    use cc_types::StructuralRole;
    let role_score = match classification.structural_role {
        StructuralRole::Definition => 0.9,
        StructuralRole::Interface => 0.85,
        StructuralRole::Implementation => 0.7,
        StructuralRole::Test => 0.6,
        StructuralRole::Comment => 0.4,
        StructuralRole::ImportHeader => 0.3,
        StructuralRole::Boilerplate => 0.2,
    };
    let density_score = match classification.density {
        cc_types::Density::High => 1.0,
        cc_types::Density::Medium => 0.7,
        cc_types::Density::Low => 0.4,
        cc_types::Density::Noise => 0.1,
    };
    ((role_score * 0.7 + density_score * 0.3) as f32).min(1.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_hir::{SemanticNode, SemanticTree, Visibility};
    use cc_types::{Classification, NodeAnnotation};

    #[test]
    fn lower_empty_tree() {
        let tree = SemanticTree::new();
        let graph = lower(&tree);
        assert_eq!(graph.node_count(), 0);
    }

    #[test]
    fn lower_single_code_block() {
        let mut tree = SemanticTree::new();
        tree.add_child(SemanticNode::CodeBlock {
            language: "python".to_string(),
            file: Some("main.py".to_string()),
            children: vec![SemanticNode::FunctionDef {
                name: "hello".to_string(),
                visibility: Visibility::Public,
                signature: "def hello()".to_string(),
                body: "print('hi')".to_string(),
                docstring: None,
                deps: vec![],
                annotation: NodeAnnotation {
                    token_count: 10,
                    ..Default::default()
                },
                classification: Classification::default(),
            }],
            source_text: None,
            annotation: NodeAnnotation {
                token_count: 5,
                ..Default::default()
            },
            classification: Classification::default(),
        });
        let graph = lower(&tree);
        // CodeBlock itself + 1 FunctionDef = 2 nodes
        assert_eq!(graph.node_count(), 2);
        assert!(graph.total_tokens() > 0);
    }

    #[test]
    fn lower_preserves_section_labels() {
        let mut tree = SemanticTree::new();
        tree.add_child(SemanticNode::Document {
            doc_type: "markdown".to_string(),
            source: Some("README.md".to_string()),
            sections: vec![SemanticNode::Section {
                heading: "Setup".to_string(),
                depth: 1,
                content: "Install with pip".to_string(),
                annotation: NodeAnnotation {
                    token_count: 5,
                    ..Default::default()
                },
            }],
            annotation: NodeAnnotation {
                token_count: 2,
                ..Default::default()
            },
            classification: Classification::default(),
        });
        let graph = lower(&tree);
        assert!(graph.node_count() >= 1);
    }

    #[test]
    fn lower_code_block_creates_depends_on_edges() {
        let mut tree = SemanticTree::new();
        tree.add_child(SemanticNode::CodeBlock {
            language: "rust".to_string(),
            file: None,
            children: vec![SemanticNode::FunctionDef {
                name: "foo".to_string(),
                visibility: Visibility::Private,
                signature: "fn foo()".to_string(),
                body: "{}".to_string(),
                docstring: None,
                deps: vec![],
                annotation: NodeAnnotation {
                    token_count: 3,
                    ..Default::default()
                },
                classification: Classification::default(),
            }],
            source_text: None,
            annotation: NodeAnnotation {
                token_count: 1,
                ..Default::default()
            },
            classification: Classification::default(),
        });
        let graph = lower(&tree);
        assert_eq!(graph.edges().len(), 1);
        match &graph.edges()[0].kind {
            crate::graph::EdgeKind::DependsOn => {}
            other => panic!("expected DependsOn, got {:?}", other),
        }
    }

    #[test]
    fn lower_conversation_with_messages() {
        let mut tree = SemanticTree::new();
        tree.add_child(SemanticNode::Conversation {
            messages: vec![
                SemanticNode::Message {
                    role: "user".to_string(),
                    content: "hello".to_string(),
                    turn: 0,
                    annotation: NodeAnnotation {
                        token_count: 2,
                        ..Default::default()
                    },
                },
                SemanticNode::Message {
                    role: "assistant".to_string(),
                    content: "hi there".to_string(),
                    turn: 1,
                    annotation: NodeAnnotation {
                        token_count: 3,
                        ..Default::default()
                    },
                },
            ],
            annotation: NodeAnnotation {
                token_count: 0,
                ..Default::default()
            },
            classification: Classification::default(),
        });
        let graph = lower(&tree);
        // 1 Conversation + 2 Message nodes
        assert_eq!(graph.node_count(), 3);
        assert_eq!(graph.total_tokens(), 5);
    }

    #[test]
    fn lower_code_block_uses_source_text() {
        let mut tree = SemanticTree::new();
        tree.add_child(SemanticNode::CodeBlock {
            language: "python".to_string(),
            file: Some("main.py".to_string()),
            children: vec![],
            source_text: Some("import os\nX = 42".to_string()),
            annotation: NodeAnnotation {
                token_count: 10,
                ..Default::default()
            },
            classification: Classification::default(),
        });
        let graph = lower(&tree);
        let node = graph.nodes().next().unwrap();
        assert!(node.content.contains("import os"));
        assert!(!node.content.contains("[code:"));
    }

    #[test]
    fn lower_retrieved_chunk_uses_score_as_priority() {
        let mut tree = SemanticTree::new();
        tree.add_child(SemanticNode::RetrievedChunk {
            source: "db".to_string(),
            score: 0.77,
            content: "some retrieved text".to_string(),
            annotation: NodeAnnotation {
                token_count: 8,
                ..Default::default()
            },
            classification: Classification::default(),
        });
        let graph = lower(&tree);
        assert_eq!(graph.node_count(), 1);
        let node = graph.nodes().next().expect("node must exist");
        assert!((node.priority - 0.77).abs() < 1e-6);
    }
}
