//! Relevance scoring pass with TF-IDF-inspired keyword matching and graph propagation.

use crate::pass::Pass;
use cc_mir::{EdgeKind, GraphNodeId, TokenGraph};
use cc_types::{OptLevel, StructuralRole};

/// Stop words to exclude from keyword matching.
const STOP_WORDS: &[&str] = &[
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being", "have", "has", "had",
    "do", "does", "did", "will", "would", "could", "should", "may", "might", "shall", "can", "to",
    "of", "in", "for", "on", "with", "at", "by", "from", "as", "into", "through", "during",
    "before", "after", "above", "below", "between", "and", "but", "or", "not", "no", "nor", "so",
    "yet", "both", "either", "neither", "each", "every", "all", "any", "few", "more", "most",
    "other", "some", "such", "than", "too", "very", "just", "about", "up", "out", "if", "then",
    "this", "that", "these", "those", "it", "its",
];

/// Relevance scoring and pruning pass.
pub struct RelevanceScorerPass {
    task: Option<String>,
    prune_percentile: f32,
}

impl RelevanceScorerPass {
    /// Create a new relevance scorer.
    /// `task`: optional task string for keyword matching.
    /// `prune_percentile`: fraction of lowest-scoring nodes to remove (0.0-1.0).
    pub fn new(task: Option<String>, prune_percentile: f32) -> Self {
        Self {
            task,
            prune_percentile,
        }
    }

    fn extract_keywords(task: &str) -> Vec<String> {
        task.split_whitespace()
            .map(|w| w.to_lowercase())
            .filter(|w| w.len() > 1 && !STOP_WORDS.contains(&w.as_str()))
            .collect()
    }

    fn score_by_keywords(content: &str, keywords: &[String]) -> f32 {
        if keywords.is_empty() {
            return 0.0;
        }
        let content_lower = content.to_lowercase();
        let keyword_score = keywords
            .iter()
            .filter(|kw| content_lower.contains(kw.as_str()))
            .count() as f32
            / keywords.len() as f32;

        // Penalize lines that look like web navigation chrome
        let nav_penalty = if Self::is_web_boilerplate(&content_lower) {
            0.5
        } else {
            0.0
        };

        (keyword_score - nav_penalty).max(0.0)
    }

    /// Detect web navigation boilerplate that should be deprioritized.
    fn is_web_boilerplate(content: &str) -> bool {
        const WEB_NOISE: &[&str] = &[
            "view match",
            "view profile",
            "view performance",
            "more videos",
            "more news",
            "follow us",
            "live scores",
            "schedule",
            "archives",
            "android",
            "ios",
            "download app",
            "facebook",
            "twitter",
            "youtube",
            "pinterest",
            "advertise",
            "careers",
            "about us",
            "privacy",
            "terms of service",
            "cookie",
            "all rights reserved",
        ];
        WEB_NOISE.iter().any(|p| content.trim() == *p)
    }
}

impl Pass for RelevanceScorerPass {
    fn name(&self) -> &str {
        "relevance_scorer"
    }
    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, graph: &mut TokenGraph) {
        if graph.node_count() == 0 {
            return;
        }

        let node_ids: Vec<GraphNodeId> = graph.nodes().map(|n| n.id).collect();

        // Precompute graph degrees once; the old per-node scan was quadratic.
        let mut degrees = std::collections::HashMap::<GraphNodeId, f32>::new();
        for edge in graph.edges() {
            *degrees.entry(edge.from).or_default() += 1.0;
            *degrees.entry(edge.to).or_default() += 1.0;
        }
        let max_degree = degrees.values().copied().fold(1.0_f32, f32::max);
        // Phase 1: Initial scoring
        let keywords = self.task.as_ref().map(|t| Self::extract_keywords(t));

        let mut scores: Vec<(GraphNodeId, f32)> = Vec::new();
        for &id in &node_ids {
            let node = graph.get_node(id).unwrap();
            let score = if node.classification.content_type == cc_types::ContentType::Conversation {
                node.priority
            } else if let Some(ref kws) = keywords {
                Self::score_by_keywords(&node.content, kws)
            } else {
                // Fallback: centrality + role boost
                let centrality = degrees.get(&id).copied().unwrap_or(0.0) / max_degree;
                let role_boost = match node.classification.structural_role {
                    StructuralRole::Definition => 0.3,
                    StructuralRole::Interface => 0.25,
                    StructuralRole::Implementation => 0.1,
                    StructuralRole::Test => 0.05,
                    _ => 0.0,
                };
                (centrality * 0.7 + role_boost).min(1.0)
            };
            scores.push((id, score));
        }

        // Propagate along each edge once per hop, using snapshot scores.
        let indices: std::collections::HashMap<_, _> = scores
            .iter()
            .enumerate()
            .map(|(i, (id, _))| (*id, i))
            .collect();
        for _ in 0..2 {
            let previous = scores.clone();
            for edge in graph.edges() {
                if let (Some(&from), Some(&to)) = (indices.get(&edge.from), indices.get(&edge.to)) {
                    if previous[from].1 > 0.3 {
                        let factor = match edge.kind {
                            EdgeKind::DependsOn => 0.3,
                            EdgeKind::References => 0.2,
                            _ => 0.1,
                        };
                        scores[to].1 = (scores[to].1 + previous[from].1 * factor).min(1.0);
                    }
                }
            }
        }

        // Phase 3: Apply scores to node priorities
        for (id, score) in &scores {
            if let Some(node) = graph.get_node_mut(*id) {
                node.priority = *score;
            }
        }

        // Phase 4: Prune bottom percentile
        if self.prune_percentile > 0.0 && !scores.is_empty() {
            let mut sorted_scores: Vec<f32> = scores.iter().map(|(_, s)| *s).collect();
            sorted_scores.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
            let cutoff_idx = ((sorted_scores.len() as f32) * self.prune_percentile) as usize;
            let cutoff_score = sorted_scores.get(cutoff_idx).copied().unwrap_or(0.0);

            let to_remove: Vec<GraphNodeId> = scores
                .iter()
                .filter(|(_, score)| *score <= cutoff_score)
                .filter(|(id, _)| {
                    // Never prune Definition or Interface nodes — they can be
                    // summarized by the structural pass, but shouldn't vanish
                    graph.get_node(*id).is_none_or(|n| {
                        n.classification.content_type != cc_types::ContentType::Conversation
                            && !matches!(
                                n.classification.structural_role,
                                StructuralRole::Definition | StructuralRole::Interface
                            )
                    })
                })
                .map(|(id, _)| *id)
                .take(cutoff_idx) // Don't prune more than the percentile
                .collect();

            for id in to_remove {
                graph.remove_node(id);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::*;

    fn node_with_role(content: &str, tokens: u32, role: StructuralRole) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority: 0.5,
            classification: Classification {
                structural_role: role,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    fn node(content: &str, tokens: u32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn scores_by_keyword_overlap() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("def login(user, password): validate(user)", 20));
        graph.add_node(node("def logout(): clear_session()", 15));
        graph.add_node(node("CONSTANT = 42", 5));

        let pass = RelevanceScorerPass::new(Some("login authentication".to_string()), 0.0);
        pass.run(&mut graph);

        let nodes: Vec<&GraphNode> = graph.nodes().collect();
        let login_node = nodes.iter().find(|n| n.content.contains("login")).unwrap();
        let logout_node = nodes.iter().find(|n| n.content.contains("logout")).unwrap();
        assert!(
            login_node.priority > logout_node.priority,
            "login={} should be > logout={}",
            login_node.priority,
            logout_node.priority
        );
    }

    #[test]
    fn prunes_bottom_percentile() {
        let mut graph = TokenGraph::new();
        for i in 0..10 {
            graph.add_node(node(&format!("content {i}"), 10));
        }
        // Prune bottom 30% — should remove 3 nodes
        let pass = RelevanceScorerPass::new(None, 0.3);
        pass.run(&mut graph);
        assert!(graph.node_count() <= 7, "count={}", graph.node_count());
    }

    #[test]
    fn no_task_uses_centrality_fallback() {
        let mut graph = TokenGraph::new();
        let id1 = graph.add_node(node_with_role(
            "def main(): pass",
            10,
            StructuralRole::Definition,
        ));
        let id2 = graph.add_node(node("helper code", 10));
        graph.add_edge(Edge {
            from: id2,
            to: id1,
            kind: EdgeKind::DependsOn,
        });

        let pass = RelevanceScorerPass::new(None, 0.0);
        pass.run(&mut graph);

        // Definition with incoming edge should score higher
        let main_node = graph.get_node(id1).unwrap();
        let helper_node = graph.get_node(id2).unwrap();
        assert!(main_node.priority >= helper_node.priority);
    }

    #[test]
    fn no_task_no_edges_definitions_score_higher() {
        let mut graph = TokenGraph::new();
        graph.add_node(node_with_role(
            "def main(): pass",
            10,
            StructuralRole::Definition,
        ));
        graph.add_node(node_with_role("x = 1", 5, StructuralRole::Boilerplate));

        let pass = RelevanceScorerPass::new(None, 0.0);
        pass.run(&mut graph);

        let nodes: Vec<&GraphNode> = graph.nodes().collect();
        let def_node = nodes.iter().find(|n| n.content.contains("main")).unwrap();
        let bp_node = nodes.iter().find(|n| n.content.contains("x = 1")).unwrap();
        assert!(def_node.priority > bp_node.priority);
    }

    #[test]
    fn propagates_relevance_through_edges() {
        let mut graph = TokenGraph::new();
        let id1 = graph.add_node(node("def login(): important", 10));
        let id2 = graph.add_node(node("def validate_token(): check", 10));
        graph.add_edge(Edge {
            from: id1,
            to: id2,
            kind: EdgeKind::DependsOn,
        });

        let pass = RelevanceScorerPass::new(Some("login".to_string()), 0.0);
        pass.run(&mut graph);

        // validate_token should get a boost from login's high score
        let vt = graph.get_node(id2).unwrap();
        assert!(
            vt.priority > 0.0,
            "validate_token should have propagated relevance"
        );
    }

    #[test]
    fn definitions_survive_pruning() {
        let mut graph = TokenGraph::new();
        // 5 boilerplate nodes + 1 definition — prune 50% should keep the definition
        for i in 0..5 {
            graph.add_node(node(&format!("boilerplate {i}"), 5));
        }
        graph.add_node(node_with_role(
            "def important_func(): pass",
            10,
            StructuralRole::Definition,
        ));

        let pass = RelevanceScorerPass::new(None, 0.5);
        pass.run(&mut graph);

        // The definition must survive even though it might score low
        assert!(
            graph.nodes().any(|n| n.content.contains("important_func")),
            "Definition nodes must not be pruned"
        );
    }

    #[test]
    fn empty_graph() {
        let mut graph = TokenGraph::new();
        RelevanceScorerPass::new(Some("test".to_string()), 0.5).run(&mut graph);
        assert_eq!(graph.node_count(), 0);
    }
}
