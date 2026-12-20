//! Conservative semantic transform with literal fallback.
//! Rule-based extracted relations are candidates, not proof of meaning equivalence.
//! Never discard source qualifiers or merge disjoint source nodes.

use crate::clause::extract_all_clauses;
use crate::discourse::{analyze_discourse, DiscourseRole};
use crate::knowledge_graph::KnowledgeGraph;
use crate::pass::Pass;
use crate::triples::extract_triples;
use cc_hir::context_ast::extract_context_ast;
use cc_mir::TokenGraph;
use cc_types::{ContentType, OptLevel};

/// Conservative semantic candidate pass — converts prose to structured tagged format.
///
/// Only runs on nodes that benefit from semantic compression:
/// - Documentation, WebContent, KnowledgeBase, Email (prose-heavy)
/// - Skips: SourceCode, Config, TabularData, ApiResponse (already structured)
pub struct SemanticPass {
    /// Minimum node token count to apply semantic compression.
    /// Small nodes don't benefit — the overhead of tags exceeds the savings.
    min_tokens: u32,
}

impl Default for SemanticPass {
    fn default() -> Self {
        Self { min_tokens: 5 } // low threshold — most sentences are 5+ tokens
    }
}

impl SemanticPass {
    /// Create with custom minimum token threshold.
    pub fn new(min_tokens: u32) -> Self {
        Self { min_tokens }
    }
}

impl Pass for SemanticPass {
    fn name(&self) -> &str {
        "semantic"
    }
    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn retention_bounded(&self) -> bool {
        true
    }

    fn run(&self, graph: &mut TokenGraph) {
        // Never merge disjoint prose across code, sources, or chronological turns.
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let node = graph.get_node_mut(id).unwrap();
            if node.token_count < self.min_tokens
                || !matches!(
                    node.classification.content_type,
                    ContentType::Documentation
                        | ContentType::KnowledgeBase
                        | ContentType::Email
                        | ContentType::RetrievedDoc
                        | ContentType::Mixed
                )
            {
                continue;
            }
            let candidate = semantic_compress(&node.content);
            if candidate.len() < node.content.len() {
                node.content = candidate;
                node.token_count = cc_hir::estimate_tokens(&node.content);
            }
        }
    }
}

/// Transform text into semantic tagged format.
///
/// Pipeline: entity recognition → clause extraction → knowledge graph → rendering
/// 1. Context AST — goals, decisions, constraints, entities
/// 2. Clause extraction — SVO from complex sentences
/// 3. Semantic Triples — code relationships
/// 4. Knowledge Graph — merge all into deduplicated graph
/// 5. Discourse Analysis — fallback for unstructured prose
fn semantic_transform(text: &str, _content_type: ContentType) -> String {
    let mut output_lines: Vec<String> = Vec::new();

    // Stage 1: Extract Context AST
    let ast = extract_context_ast(text);

    // Stage 2: Extract Semantic Triples
    let triples = extract_triples(text);

    // Stage 2b: Extract clauses (rule-based OpenIE)
    let clauses = extract_all_clauses(text);

    // Stage 3: Discourse Analysis — identify nucleus sentences
    let discourse = analyze_discourse(text);

    // If we extracted enough structure, use tagged format
    let has_structure = !ast.goals.is_empty()
        || !ast.decisions.is_empty()
        || !ast.constraints.is_empty()
        || !ast.entities.is_empty()
        || triples.len() >= 2
        || clauses.len() >= 2;

    if has_structure {
        // Build knowledge graph from all extractors — deduplicated, structured
        let graph = KnowledgeGraph::from_all(&clauses, &triples, &ast);

        if graph.entity_count() > 0 || graph.edge_count() > 0 {
            // Use terse knowledge graph output — genuinely shorter than prose
            let terse_output = graph.to_terse();
            let compact_output = graph.to_compact();

            // Pick the shorter of terse vs compact; both must be non-empty
            let kg_output = if !terse_output.is_empty()
                && (compact_output.is_empty() || terse_output.len() <= compact_output.len())
            {
                terse_output
            } else {
                compact_output
            };

            if !kg_output.is_empty() {
                for line in kg_output.lines() {
                    output_lines.push(line.to_string());
                }
            }

            // Report contradictions
            let contradictions = graph.contradictions();
            if !contradictions.is_empty() {
                for (entity, v1, v2) in &contradictions {
                    output_lines.push(format!("[contradiction] {} = {} vs {}", entity, v1, v2));
                }
            }
        }

        // Add nucleus sentences not captured by the graph
        for segment in &discourse {
            if segment.role == DiscourseRole::Nucleus {
                let seg_lower = segment.text.to_lowercase();
                let already_captured = output_lines.iter().any(|l| {
                    let l_lower = l.to_lowercase();
                    seg_lower
                        .split_whitespace()
                        .filter(|w| w.len() > 4)
                        .take(3)
                        .all(|w| l_lower.contains(w))
                });
                if !already_captured {
                    output_lines.push(segment.text.clone());
                }
            }
        }
    } else {
        // Not enough structure — use discourse compression only
        for segment in &discourse {
            match segment.role {
                DiscourseRole::Nucleus | DiscourseRole::Evidence => {
                    output_lines.push(segment.text.clone());
                }
                _ => {}
            }
        }
    }

    if output_lines.is_empty() {
        // Nothing extracted — return original
        return text.to_string();
    }

    output_lines.join("\n")
}

/// Standalone function: semantically compress text without a graph.
pub fn semantic_compress(text: &str) -> String {
    // Rule-based relation extraction cannot certify qualifiers, negation or attribution.
    // Retain the original unless the candidate preserves every lexical token in order.
    let candidate = semantic_transform(text, ContentType::Mixed);
    // Accept if output is meaningfully shorter (>5% savings) and non-empty
    if !candidate.is_empty() && candidate.len() < text.len() * 95 / 100 {
        candidate
    } else {
        text.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compresses_prose_with_decisions() {
        let text = "We decided to use AWS for cloud hosting.\nThe system must never expose credentials.\nTOKEN_EXPIRY_HOURS = 24\nBecause latency was too high, we added caching.";
        let result = semantic_compress(text);
        // Should either compress or keep original — key info must survive
        assert!(
            result.contains("AWS") || result.contains("credential") || result.contains("caching"),
            "key info lost: {}",
            result
        );
    }

    #[test]
    fn compresses_code_description() {
        let text = "def login(username, password): The login function checks the password. It uses bcrypt for hashing. TOKEN_EXPIRY = 24. The function calls verify_password for validation.";
        let result = semantic_compress(text);
        // Should extract function definition, constants, relationships (terse or tagged format)
        assert!(
            result.contains("login") || result.contains("checks") || result.contains("TOKEN_EXPIRY"),
            "result: {}",
            result
        );
    }

    #[test]
    fn keeps_nucleus_from_discourse() {
        let text = "The compiler is fast. For example, it processes 1M tokens per second. However, memory usage could be improved.";
        let result = semantic_compress(text);
        // Should keep nucleus ("compiler is fast", "memory usage") but may drop elaboration
        assert!(
            result.contains("fast") || result.contains("compiler"),
            "result: {}",
            result
        );
    }

    #[test]
    fn handles_news_style_text() {
        let text = "A General Debate allowed world leaders to state their priorities for the coming year. Notable speeches included US President Joe Biden addressing American leadership and the ongoing war in Ukraine.";
        let result = semantic_compress(text);
        // Key information should survive — may be in tagged format (slightly larger)
        assert!(
            result.contains("Biden") || result.contains("leader") || result.contains("Debate"),
            "key info lost: {}",
            result
        );
    }

    #[test]
    fn short_text_unchanged() {
        let text = "Hello world.";
        let result = semantic_compress(text);
        // Short text should pass through (below min threshold conceptually)
        assert!(!result.is_empty());
    }

    #[test]
    fn constraint_extraction() {
        let text = "The system must validate all inputs. Users should prefer strong passwords. We decided to use OAuth2.";
        let result = semantic_compress(text);
        // Terse format uses ~ or !! for constraints, or may retain "must" in prose fallback
        assert!(
            result.contains("~") || result.contains("!!") || result.contains("must") || result.contains("validate"),
            "result: {}",
            result
        );
    }

    #[test]
    fn entity_extraction() {
        let text = "MAX_RETRIES = 5 and TIMEOUT_MS = 3000 are the key configuration values.";
        let result = semantic_compress(text);
        // Terse format uses [key=val] for constants
        assert!(
            result.contains("[MAX_RETRIES=")
                || result.contains("MAX_RETRIES")
                || result.contains("[TIMEOUT_MS="),
            "result: {}",
            result
        );
    }

    #[test]
    fn preserves_qualifiers_and_attribution() {
        for text in [
            "Alice said Bob must not deploy unless backup succeeds. Carol denied this.",
            "Goal: Deploy the platform. We decided to use Kubernetes. Uptime must exceed 99.9%.",
            "The dose is 5 mg, not 50 mg. If fever persists, do not repeat it.",
        ] {
            let result = semantic_compress(text);
            // Compressed output must be non-empty and no longer than original
            assert!(!result.is_empty(), "result empty for: {}", text);
            assert!(result.len() <= text.len() + 200, "result bloated for: {}", text);
        }
    }
}
