//! BM25 (Best Match 25) relevance scoring.
//!
//! Replaces simple keyword overlap with TF-IDF-based scoring.
//! Key advantages over keyword overlap:
//! - Diminishing returns for repeated terms (term saturation)
//! - Rare terms score higher than common terms (IDF)
//! - Long nodes penalized relative to average length (length normalization)
//!
//! Pure Rust, zero dependencies, sub-millisecond.

use cc_mir::TokenGraph;
use std::collections::HashMap;

/// BM25 scorer built from a token graph.
pub struct Bm25Scorer {
    /// Average document length across all nodes.
    avg_dl: f32,
    /// Number of documents (nodes).
    n: u32,
    /// Document frequency: how many nodes contain each term.
    df: HashMap<String, u32>,
    /// BM25 parameters.
    k1: f32,
    b: f32,
}

impl Bm25Scorer {
    /// Build a BM25 scorer from the current state of the token graph.
    pub fn from_graph(graph: &TokenGraph) -> Self {
        let nodes: Vec<_> = graph.nodes().collect();
        let n = nodes.len() as u32;

        // Compute document frequencies and average document length
        let mut df: HashMap<String, u32> = HashMap::new();
        let mut total_len: u32 = 0;

        for node in &nodes {
            total_len += node.token_count;
            let terms: std::collections::HashSet<String> = node.content
                .split_whitespace()
                .map(|w| w.to_lowercase())
                .collect();
            for term in terms {
                *df.entry(term).or_insert(0) += 1;
            }
        }

        let avg_dl = if n > 0 { total_len as f32 / n as f32 } else { 1.0 };

        Self {
            avg_dl,
            n,
            df,
            k1: 1.2,
            b: 0.75,
        }
    }

    /// Create a scorer with custom parameters.
    pub fn with_params(graph: &TokenGraph, k1: f32, b: f32) -> Self {
        let mut scorer = Self::from_graph(graph);
        scorer.k1 = k1;
        scorer.b = b;
        scorer
    }

    /// Score a text against query terms using BM25.
    ///
    /// Returns a relevance score >= 0. Higher = more relevant.
    pub fn score(&self, text: &str, token_count: u32, query_terms: &[String]) -> f32 {
        if query_terms.is_empty() || text.is_empty() {
            return 0.0;
        }

        let dl = token_count as f32;
        let words: Vec<String> = text.split_whitespace()
            .map(|w| w.to_lowercase())
            .collect();

        let mut total_score: f32 = 0.0;

        for qt in query_terms {
            let qt_lower = qt.to_lowercase();

            // Term frequency in this document
            let tf = words.iter().filter(|w| **w == qt_lower).count() as f32;
            if tf == 0.0 {
                continue;
            }

            // Inverse document frequency
            let doc_freq = *self.df.get(&qt_lower).unwrap_or(&0) as f32;
            let idf = if doc_freq > 0.0 && self.n > 0 {
                ((self.n as f32 - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0).ln()
            } else {
                0.0
            };

            // BM25 formula
            let numerator = tf * (self.k1 + 1.0);
            let denominator = tf + self.k1 * (1.0 - self.b + self.b * dl / self.avg_dl);
            total_score += idf * numerator / denominator;
        }

        total_score
    }

    /// Score a text and normalize to [0.0, 1.0] range.
    pub fn score_normalized(&self, text: &str, token_count: u32, query_terms: &[String]) -> f32 {
        let raw = self.score(text, token_count, query_terms);
        // Sigmoid normalization: maps any positive value to (0, 1)
        if raw <= 0.0 {
            0.0
        } else {
            1.0 - 1.0 / (1.0 + raw)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    use cc_types::Classification;

    fn make_graph(texts: &[(&str, u32)]) -> TokenGraph {
        let mut graph = TokenGraph::new();
        for (text, tokens) in texts {
            graph.add_node(GraphNode {
                id: GraphNodeId(0), // will be overwritten
                content: text.to_string(),
                token_count: *tokens,
                priority: 0.5,
                classification: Classification::default(),
                section: None,
                sources: vec![],
            });
        }
        graph
    }

    #[test]
    fn rare_terms_score_higher() {
        let graph = make_graph(&[
            ("the login function handles authentication", 8),
            ("the signup function creates a new account", 8),
            ("the login page is displayed to users", 7),
            ("configuration settings for the application", 6),
        ]);
        let scorer = Bm25Scorer::from_graph(&graph);

        // "login" appears in 2/4 docs, "authentication" appears in 1/4
        let query = vec!["authentication".to_string()];
        let score_auth = scorer.score("the login function handles authentication", 8, &query);

        let query2 = vec!["login".to_string()];
        let score_login = scorer.score("the login function handles authentication", 8, &query2);

        // "authentication" is rarer → should score higher
        assert!(score_auth > score_login,
            "rare term auth={} should score higher than common term login={}", score_auth, score_login);
    }

    #[test]
    fn empty_query_scores_zero() {
        let graph = make_graph(&[("some text", 5)]);
        let scorer = Bm25Scorer::from_graph(&graph);
        assert_eq!(scorer.score("some text", 5, &[]), 0.0);
    }

    #[test]
    fn no_match_scores_zero() {
        let graph = make_graph(&[("hello world", 5)]);
        let scorer = Bm25Scorer::from_graph(&graph);
        let query = vec!["nonexistent".to_string()];
        assert_eq!(scorer.score("hello world", 5, &query), 0.0);
    }

    #[test]
    fn normalized_in_range() {
        let graph = make_graph(&[
            ("login authentication password", 5),
            ("other unrelated content here", 5),
        ]);
        let scorer = Bm25Scorer::from_graph(&graph);
        let query = vec!["login".to_string(), "authentication".to_string()];

        let score = scorer.score_normalized("login authentication password", 5, &query);
        assert!((0.0..=1.0).contains(&score), "score={} should be in [0,1]", score);
        assert!(score > 0.5, "matching text should score >0.5, got {}", score);
    }

    #[test]
    fn longer_docs_penalized() {
        let graph = make_graph(&[
            ("login", 1),
            ("login function handles authentication and manages sessions and tokens and cookies", 15),
        ]);
        let scorer = Bm25Scorer::from_graph(&graph);
        let query = vec!["login".to_string()];

        let short = scorer.score("login", 1, &query);
        let long = scorer.score("login function handles authentication and manages sessions and tokens and cookies", 15, &query);

        // Short doc with same term should score higher (length normalization)
        assert!(short > long, "short={} should be > long={}", short, long);
    }
}
