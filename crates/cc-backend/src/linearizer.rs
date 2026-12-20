//! Linearizer: converts a TokenGraph into a source-ordered Vec of StreamChunks.

use cc_lir::{ChunkFormat, StreamChunk};
use cc_mir::TokenGraph;
use cc_types::ContentType;

/// Convert a TokenGraph into a source-ordered Vec of StreamChunks.
pub fn linearize(graph: &TokenGraph) -> Vec<StreamChunk> {
    let chunks: Vec<StreamChunk> = graph
        .nodes()
        .map(|node| {
            let format = match node.classification.content_type {
                ContentType::SourceCode => {
                    ChunkFormat::CodeFence("".to_string()) // language already in content
                }
                ContentType::Documentation => ChunkFormat::Markdown,
                ContentType::Conversation => ChunkFormat::PlainText,
                _ => ChunkFormat::PlainText,
            };

            StreamChunk {
                content: node.content.clone(),
                tokens: node.token_count,
                priority: node.priority,
                format,
                role: "user".to_string(),
                section: node.section.clone(),
            }
        })
        .collect();

    chunks
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::{Classification, Complexity, ContentType, Density, StructuralRole};

    fn make_node(content: &str, priority: f32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: 10,
            priority,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn linearize_empty_graph() {
        let graph = TokenGraph::new();
        let chunks = linearize(&graph);
        assert!(chunks.is_empty());
    }

    #[test]
    fn linearize_preserves_source_order() {
        let mut graph = TokenGraph::new();
        graph.add_node(make_node("low", 0.2));
        graph.add_node(make_node("high", 0.9));

        let chunks = linearize(&graph);
        assert_eq!(chunks[0].content, "low");
        assert_eq!(chunks[1].content, "high");
    }

    #[test]
    fn linearize_source_code_uses_codefence() {
        let mut graph = TokenGraph::new();
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "fn main() {}".to_string(),
            token_count: 5,
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::SourceCode,
                structural_role: StructuralRole::Implementation,
                density: Density::Medium,
                complexity: Complexity::Low,
                confidence: 0.9,
            },
            section: None,
            sources: vec![],
        });
        let chunks = linearize(&graph);
        assert_eq!(chunks.len(), 1);
        assert!(matches!(chunks[0].format, ChunkFormat::CodeFence(_)));
    }

    #[test]
    fn linearize_documentation_uses_markdown() {
        let mut graph = TokenGraph::new();
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "# Docs".to_string(),
            token_count: 5,
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::Documentation,
                structural_role: StructuralRole::Comment,
                density: Density::Medium,
                complexity: Complexity::Low,
                confidence: 0.9,
            },
            section: None,
            sources: vec![],
        });
        let chunks = linearize(&graph);
        assert_eq!(chunks[0].format, ChunkFormat::Markdown);
    }

    #[test]
    fn linearize_preserves_section() {
        let mut graph = TokenGraph::new();
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "content".to_string(),
            token_count: 5,
            priority: 0.5,
            classification: Classification::default(),
            section: Some("mysection".to_string()),
            sources: vec![],
        });
        let chunks = linearize(&graph);
        assert_eq!(chunks[0].section, Some("mysection".to_string()));
    }
}
