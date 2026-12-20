//! Whitespace normalization pass: collapses multiple blank lines, trims trailing spaces,
//! and recalculates token counts.

use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::OptLevel;

use crate::pass::Pass;

/// Normalizes whitespace: collapses multiple blank lines, trims trailing spaces,
/// and recalculates token counts.
pub struct WhitespaceNormPass;

impl Pass for WhitespaceNormPass {
    fn name(&self) -> &str {
        "whitespace_norm"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O1
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            if let Some(node) = graph.get_node_mut(id) {
                if matches!(
                    node.classification.content_type,
                    cc_types::ContentType::SourceCode
                        | cc_types::ContentType::Config
                        | cc_types::ContentType::Documentation
                        | cc_types::ContentType::WebContent
                ) || node.content.contains("```")
                    || node.content.contains("~~~")
                {
                    continue;
                }
                let normalized = normalize_whitespace(&node.content);
                node.token_count = estimate_tokens(&normalized);
                node.content = normalized;
            }
        }
    }
}

fn normalize_whitespace(text: &str) -> String {
    let mut result = String::with_capacity(text.len());
    let mut blank_count = 0u32;

    for line in text.lines() {
        let trimmed = line.trim_end();
        if trimmed.is_empty() {
            blank_count += 1;
            if blank_count <= 1 {
                result.push('\n');
            }
        } else {
            blank_count = 0;
            if !result.is_empty() {
                result.push('\n');
            }
            result.push_str(trimmed);
        }
    }

    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::Classification;

    #[test]
    fn normalizes_multiple_blank_lines() {
        let mut graph = TokenGraph::new();
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "line1\n\n\n\nline2\n\n\nline3".to_string(),
            token_count: 100,
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });

        WhitespaceNormPass.run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert!(!node.content.contains("\n\n\n"));
        assert!(node.content.contains("line1"));
        assert!(node.content.contains("line2"));
        assert!(node.content.contains("line3"));
    }

    #[test]
    fn trims_trailing_spaces() {
        let mut graph = TokenGraph::new();
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "hello   \nworld   ".to_string(),
            token_count: 100,
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });

        WhitespaceNormPass.run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert_eq!(node.content, "hello\nworld");
    }

    #[test]
    fn recalculates_token_count() {
        let mut graph = TokenGraph::new();
        graph.add_node(GraphNode {
            id: GraphNodeId(0),
            content: "a\n\n\n\n\n\nb".to_string(),
            token_count: 999, // intentionally wrong
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        });

        WhitespaceNormPass.run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert_ne!(node.token_count, 999);
    }
}
