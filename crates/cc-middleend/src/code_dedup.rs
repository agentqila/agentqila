//! Code deduplication pass — deduplicates identical code blocks within the graph.

use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::{ContentType, OptLevel};
use std::collections::HashMap;

use crate::pass::Pass;

/// Deduplicates identical or near-identical code blocks within the graph.
///
/// Groups nodes by content hash. For exact duplicates, keeps the first
/// occurrence and replaces subsequent ones with a short reference.
pub struct CodeDedupPass;

impl Pass for CodeDedupPass {
    fn name(&self) -> &str {
        "code_dedup"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, graph: &mut TokenGraph) {
        // Collect all SourceCode nodes grouped by content hash.
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();

        // Map from content hash to (first_id, section_label)
        let mut seen: HashMap<u64, (cc_mir::GraphNodeId, String)> = HashMap::new();
        // Nodes to replace: (node_id, reference_label)
        let mut replacements: Vec<(cc_mir::GraphNodeId, String)> = Vec::new();

        for id in &ids {
            let node = match graph.get_node(*id) {
                Some(n) => n,
                None => continue,
            };

            // Only operate on SourceCode nodes
            if node.classification.content_type != ContentType::SourceCode {
                continue;
            }

            // Skip very small nodes (not worth deduplicating)
            if node.token_count < 10 {
                continue;
            }

            let hash = simple_hash(&node.content);
            let label = node
                .section
                .clone()
                .unwrap_or_else(|| format!("node#{}", id.0));

            if let Some((_first_id, first_label)) = seen.get(&hash) {
                replacements.push((*id, first_label.clone()));
            } else {
                seen.insert(hash, (*id, label));
            }
        }

        // Apply replacements
        for (id, ref_label) in replacements {
            let replacement = format!("[duplicate of {}]", ref_label);
            let new_tokens = estimate_tokens(&replacement);
            if let Some(node) = graph.get_node_mut(id) {
                if new_tokens < node.token_count {
                    node.content = replacement;
                    node.token_count = new_tokens;
                }
            }
        }
    }
}

/// A fast non-cryptographic hash for content deduplication.
fn simple_hash(content: &str) -> u64 {
    // FNV-1a hash
    let mut hash: u64 = 0xcbf29ce484222325;
    for byte in content.as_bytes() {
        hash ^= *byte as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    use cc_types::Classification;

    fn make_code_node(content: &str, section: Option<&str>) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::SourceCode,
                ..Default::default()
            },
            section: section.map(|s| s.to_string()),
            sources: vec![],
        }
    }

    fn make_doc_node(content: &str) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::Documentation,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn deduplicates_identical_code_blocks() {
        let code = "fn main() {\n    println!(\"Hello, world!\");\n    let x = 42;\n    let y = x + 1;\n}";
        let mut graph = TokenGraph::new();
        graph.add_node(make_code_node(code, Some("src/main.rs")));
        graph.add_node(make_code_node(code, Some("src/copy.rs")));

        let pass = CodeDedupPass;
        pass.run(&mut graph);

        let nodes: Vec<_> = graph.nodes().collect();
        assert_eq!(nodes.len(), 2);

        // First should be unchanged
        assert!(
            nodes[0].content.contains("fn main"),
            "first should keep original: {}",
            nodes[0].content
        );
        // Second should be a reference
        assert!(
            nodes[1].content.contains("[duplicate of"),
            "second should be reference: {}",
            nodes[1].content
        );
    }

    #[test]
    fn does_not_dedup_different_code() {
        let code_a = "fn foo() {\n    println!(\"foo\");\n    let a = 1;\n    let b = 2;\n}";
        let code_b = "fn bar() {\n    println!(\"bar\");\n    let c = 3;\n    let d = 4;\n}";
        let mut graph = TokenGraph::new();
        graph.add_node(make_code_node(code_a, Some("a.rs")));
        graph.add_node(make_code_node(code_b, Some("b.rs")));

        let pass = CodeDedupPass;
        pass.run(&mut graph);

        let nodes: Vec<_> = graph.nodes().collect();
        assert!(nodes[0].content.contains("fn foo"), "a unchanged");
        assert!(nodes[1].content.contains("fn bar"), "b unchanged");
    }

    #[test]
    fn skips_non_source_code_nodes() {
        let content = "This is some documentation text that appears twice and is long enough to matter for tokens.";
        let mut graph = TokenGraph::new();
        graph.add_node(make_doc_node(content));
        graph.add_node(make_doc_node(content));

        let pass = CodeDedupPass;
        pass.run(&mut graph);

        // Both should remain unchanged (not SourceCode type)
        let nodes: Vec<_> = graph.nodes().collect();
        assert_eq!(nodes[0].content, content);
        assert_eq!(nodes[1].content, content);
    }

    #[test]
    fn skips_small_code_blocks() {
        let small = "let x = 1;";
        let mut graph = TokenGraph::new();
        graph.add_node(make_code_node(small, None));
        graph.add_node(make_code_node(small, None));

        let pass = CodeDedupPass;
        pass.run(&mut graph);

        // Both should remain (too small to dedup)
        let nodes: Vec<_> = graph.nodes().collect();
        assert_eq!(nodes[0].content, small);
        assert_eq!(nodes[1].content, small);
    }

    #[test]
    fn reduces_total_tokens() {
        let code = "fn process_data() {\n    let data = vec![1, 2, 3, 4, 5];\n    for item in &data {\n        println!(\"{}\", item);\n    }\n}";
        let mut graph = TokenGraph::new();
        graph.add_node(make_code_node(code, Some("module_a")));
        graph.add_node(make_code_node(code, Some("module_b")));
        graph.add_node(make_code_node(code, Some("module_c")));

        let before = graph.total_tokens();
        let pass = CodeDedupPass;
        pass.run(&mut graph);
        let after = graph.total_tokens();

        assert!(
            after < before,
            "should reduce tokens: before={}, after={}",
            before,
            after
        );
    }
}
