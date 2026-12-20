//! Structural summarization pass — collapses low-relevance bodies to signatures.

use cc_hir::estimate_tokens;
use cc_mir::{GraphNodeId, TokenGraph};
use cc_types::{Complexity, ContentType, OptLevel};
use crate::pass::Pass;

/// Extract lines containing constants, numeric literals, or important assignments.
/// These are preserved in the summary so key values aren't lost.
fn extract_important_lines(content: &str) -> Vec<String> {
    let mut result = Vec::new();
    for line in content.lines().skip(1) {  // skip signature
        let trimmed = line.trim();
        // Skip empty lines, comments-only, and pass/return statements
        if trimmed.is_empty() || trimmed == "pass" || trimmed.starts_with("return") {
            continue;
        }
        // Constant assignments: UPPER_CASE = value
        let is_constant = trimmed.contains('=')
            && !trimmed.contains("==")
            && trimmed.split('=').next()
                .map(|lhs| {
                    let name = lhs.trim().trim_start_matches("self.");
                    name.chars().all(|c| c.is_uppercase() || c == '_' || c.is_ascii_digit())
                        && !name.is_empty()
                })
                .unwrap_or(false);
        if is_constant {
            result.push(trimmed.to_string());
        }
    }
    // Cap at 3 lines to avoid bloating the summary
    result.truncate(3);
    result
}

/// Structural summarization pass.
///
/// Collapses low-relevance function bodies to their signatures and replaces
/// low-relevance documentation sections with placeholder tokens.
pub struct StructuralSummaryPass {
    base_threshold: f32,
}

impl StructuralSummaryPass {
    /// Create with the given base relevance threshold.
    pub fn new(base_threshold: f32) -> Self {
        Self { base_threshold }
    }
}

impl Default for StructuralSummaryPass {
    fn default() -> Self {
        Self::new(0.5)
    }
}

impl Pass for StructuralSummaryPass {
    fn name(&self) -> &str { "structural_summary" }
    fn native_level(&self) -> OptLevel { OptLevel::O2 }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<GraphNodeId> = graph.nodes().map(|n| n.id).collect();

        for id in ids {
            let (should_summarize, is_code, content_type) = {
                let node = match graph.get_node(id) {
                    Some(n) => n,
                    None => continue,
                };

                let complexity_modifier = match node.classification.complexity {
                    Complexity::High => 0.6,
                    Complexity::Medium => 1.0,
                    Complexity::Low => 1.4,
                };
                let effective_threshold = self.base_threshold * complexity_modifier;
                let should = node.priority < effective_threshold;
                let is_code = node.classification.content_type == ContentType::SourceCode;
                (should, is_code, node.classification.content_type)
            };

            if !should_summarize {
                continue;
            }

            // Skip content types where structural summarization is harmful.
            // Web content headings ARE the content (news headlines, article titles).
            // High-fidelity types should never lose structure.
            if matches!(content_type,
                ContentType::WebContent | ContentType::KnowledgeBase |
                ContentType::LegalDocument | ContentType::MedicalRecord |
                ContentType::FinancialData | ContentType::TabularData |
                ContentType::RetrievedDoc
            ) {
                continue;
            }

            if let Some(node) = graph.get_node_mut(id) {
                if is_code {
                    // Extract signature (first line) and preserve important lines
                    let signature = node.content.lines().next().unwrap_or("").to_string();
                    let important_lines = extract_important_lines(&node.content);
                    if important_lines.is_empty() {
                        node.content = format!("{}\n    ...", signature);
                    } else {
                        node.content = format!("{}\n    # {}\n    ...",
                            signature, important_lines.join("; "));
                    }
                    node.token_count = estimate_tokens(&node.content);
                } else if content_type == ContentType::Documentation {
                    // Extract heading and keep it, remove the body
                    let heading = node.content.lines()
                        .find(|l| l.starts_with('#') || l.starts_with("## "))
                        .unwrap_or("")
                        .to_string();
                    if !heading.is_empty() {
                        node.content = heading;
                    } else {
                        // No heading — keep first line as summary
                        node.content = node.content.lines().next().unwrap_or("").to_string();
                    }
                    node.token_count = estimate_tokens(&node.content);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::*;

    fn func_node(name: &str, body: &str, priority: f32, complexity: Complexity) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: format!("def {}():\n{}", name, body),
            token_count: cc_hir::estimate_tokens(body),
            priority,
            classification: Classification {
                content_type: ContentType::SourceCode,
                structural_role: StructuralRole::Definition,
                complexity,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    fn doc_node(heading: &str, content: &str, priority: f32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: format!("## {}\n{}", heading, content),
            token_count: cc_hir::estimate_tokens(content),
            priority,
            classification: Classification {
                content_type: ContentType::Documentation,
                structural_role: StructuralRole::Comment,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn summarizes_low_relevance_function() {
        let mut graph = TokenGraph::new();
        graph.add_node(func_node("helper",
            "    x = 1\n    y = 2\n    z = x + y\n    return z", 0.2, Complexity::Low));

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert!(node.content.contains("def helper()"));
        assert!(node.content.contains("..."));
        assert!(!node.content.contains("x = 1"));
    }

    #[test]
    fn keeps_high_relevance_function() {
        let mut graph = TokenGraph::new();
        let body = "    x = 1\n    y = 2\n    return x + y";
        graph.add_node(func_node("important", body, 0.9, Complexity::High));

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert!(node.content.contains("x = 1"), "high-relevance body should be preserved");
    }

    #[test]
    fn high_complexity_raises_threshold() {
        // High complexity with modifier 0.6: effective threshold = 0.5 * 0.6 = 0.3
        // A node with priority 0.35 should NOT be summarized (0.35 > 0.3)
        let mut graph = TokenGraph::new();
        graph.add_node(func_node("complex", "    deeply\n    nested\n    code", 0.35, Complexity::High));

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert!(node.content.contains("deeply"), "high-complexity should lower threshold");
    }

    #[test]
    fn low_complexity_lowers_threshold() {
        // Low complexity with modifier 1.4: effective threshold = 0.5 * 1.4 = 0.7
        // A node with priority 0.6 SHOULD be summarized (0.6 < 0.7)
        let mut graph = TokenGraph::new();
        graph.add_node(func_node("simple", "    return 1", 0.6, Complexity::Low));

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert!(node.content.contains("..."));
    }

    #[test]
    fn summarizes_low_relevance_doc_section() {
        let mut graph = TokenGraph::new();
        graph.add_node(doc_node("Changelog", "v1.0: initial release\nv1.1: bug fix", 0.1));

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let node = graph.nodes().next().unwrap();
        // Should keep heading, remove body
        assert!(node.content.contains("Changelog"), "heading preserved: {}", node.content);
        assert!(!node.content.contains("initial release"), "body removed: {}", node.content);
    }

    #[test]
    fn recalculates_token_count() {
        let mut graph = TokenGraph::new();
        let long_body = "    line1\n    line2\n    line3\n    line4\n    line5\n    line6";
        graph.add_node(func_node("verbose", long_body, 0.1, Complexity::Low));
        let original_tokens = graph.nodes().next().unwrap().token_count;

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let new_tokens = graph.nodes().next().unwrap().token_count;
        assert!(new_tokens < original_tokens, "tokens should decrease: {} vs {}", new_tokens, original_tokens);
    }

    #[test]
    fn preserves_constants_in_summary() {
        let mut graph = TokenGraph::new();
        let body = "    MAX_RETRIES = 5\n    TIMEOUT = 30\n    result = do_work()\n    return result";
        graph.add_node(func_node("config_fn", body, 0.2, Complexity::Low));

        StructuralSummaryPass::new(0.5).run(&mut graph);

        let node = graph.nodes().next().unwrap();
        assert!(node.content.contains("MAX_RETRIES = 5"),
            "Constants should be preserved: {}", node.content);
        assert!(node.content.contains("TIMEOUT = 30"),
            "Constants should be preserved: {}", node.content);
        assert!(node.content.contains("..."),
            "Body should still be summarized: {}", node.content);
    }

    #[test]
    fn empty_graph() {
        let mut graph = TokenGraph::new();
        StructuralSummaryPass::new(0.5).run(&mut graph);
        assert_eq!(graph.node_count(), 0);
    }
}
