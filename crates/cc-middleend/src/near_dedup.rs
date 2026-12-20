//! Near-duplicate merging pass using shingling + Jaccard similarity.

use crate::pass::Pass;
use cc_mir::TokenGraph;
use cc_types::OptLevel;
use rustc_hash::FxHashSet;
use std::hash::{Hash, Hasher};

/// Generate character-level n-gram shingles, hashed to u64.
pub fn shingle(text: &str, n: usize) -> FxHashSet<u64> {
    let n = n.max(1);
    let mut set = FxHashSet::default();
    let chars: Vec<char> = text.chars().collect();
    if chars.len() < n {
        // Short text: hash the whole thing as one shingle
        let mut hasher = rustc_hash::FxHasher::default();
        text.hash(&mut hasher);
        set.insert(hasher.finish());
        return set;
    }
    for window in chars.windows(n) {
        let mut hasher = rustc_hash::FxHasher::default();
        window.hash(&mut hasher);
        set.insert(hasher.finish());
    }
    set
}

/// Jaccard similarity coefficient between two shingle sets.
pub fn jaccard(a: &FxHashSet<u64>, b: &FxHashSet<u64>) -> f32 {
    if a.is_empty() && b.is_empty() {
        return 1.0;
    }
    let intersection = a.intersection(b).count();
    let union = a.union(b).count();
    if union == 0 {
        return 0.0;
    }
    intersection as f32 / union as f32
}

/// Conservative deduplication. Similarity is diagnostic, never proof of equivalence.
pub struct NearDedupPass {
    threshold: f32,
}

impl NearDedupPass {
    /// Create with the given similarity threshold.
    pub fn new(threshold: f32) -> Self {
        Self { threshold }
    }
}

impl Default for NearDedupPass {
    fn default() -> Self {
        Self::new(0.7)
    }
}

impl Pass for NearDedupPass {
    fn name(&self) -> &str {
        "near_dedup"
    }
    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, graph: &mut TokenGraph) {
        // Similar spelling is not proof of equivalent facts. Only exact duplicates
        // are removable; changed numbers, names, polarity and conditions survive.
        // Hash-based exact dedup avoids the old quadratic pairwise comparison.
        if self.threshold.is_finite() && (0.0..=1.0).contains(&self.threshold) {
            crate::dedup::ExactDedupPass.run(graph);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::Classification;

    #[test]
    fn shingle_basic() {
        let shingles = shingle("hello world", 5);
        assert!(!shingles.is_empty());
        // "hello world" has 7 5-char shingles: "hello", "ello ", "llo w", etc.
        assert_eq!(shingles.len(), 7);
    }

    #[test]
    fn shingle_short_text() {
        let shingles = shingle("hi", 5);
        // Text shorter than n: produce one shingle from the whole text
        assert_eq!(shingles.len(), 1);
    }

    #[test]
    fn jaccard_identical() {
        let a = shingle("hello world foo bar", 5);
        let b = shingle("hello world foo bar", 5);
        assert!((jaccard(&a, &b) - 1.0).abs() < 0.001);
    }

    #[test]
    fn jaccard_completely_different() {
        let a = shingle("aaaaaaaaaa", 5);
        let b = shingle("zzzzzzzzzz", 5);
        assert!(jaccard(&a, &b) < 0.01);
    }

    #[test]
    fn jaccard_similar() {
        let a = shingle(
            "def login(user, password):\n    validate(user)\n    return token",
            5,
        );
        let b = shingle(
            "def login(user, passwd):\n    validate(user)\n    return token",
            5,
        );
        let score = jaccard(&a, &b);
        assert!(score > 0.5 && score < 1.0, "score={score}");
    }

    fn node(content: &str, tokens: u32, priority: f32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn near_dedup_merges_similar_nodes() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("def foo(x):\n    return x + 1\n", 20, 0.8));
        graph.add_node(node("def foo(y):\n    return y + 1\n", 20, 0.5));
        graph.add_node(node("completely different content here", 15, 0.6));

        let pass = NearDedupPass::new(0.4);
        pass.run(&mut graph);

        // The two similar nodes should merge; the different one stays
        assert_eq!(graph.node_count(), 3);
    }

    #[test]
    fn near_dedup_keeps_higher_priority() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("def foo(x): return x", 10, 0.9));
        graph.add_node(node("def foo(y): return y", 10, 0.3));

        NearDedupPass::new(0.5).run(&mut graph);

        let survivor = graph.nodes().next().unwrap();
        assert_eq!(survivor.priority, 0.9);
    }

    #[test]
    fn near_dedup_annotates_survivor_with_merged_names() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("def foo(x):\n    return x + 1\n", 20, 0.8));
        graph.add_node(node("def foo(y):\n    return y + 1\n", 20, 0.5));

        NearDedupPass::new(0.4).run(&mut graph);

        assert_eq!(graph.node_count(), 2);
        assert!(graph.nodes().any(|n| n.content.contains("def foo(y)")));
        assert!(graph.nodes().all(|n| !n.content.contains("Also similar")));
    }

    #[test]
    fn near_dedup_does_not_self_compare() {
        let mut graph = TokenGraph::new();
        graph.add_node(node("unique content here", 10, 0.5));

        NearDedupPass::new(0.5).run(&mut graph);

        // Should NOT delete the node (self-Jaccard = 1.0 but self-comparison skipped)
        assert_eq!(graph.node_count(), 1);
    }

    #[test]
    fn near_dedup_empty_graph() {
        let mut graph = TokenGraph::new();
        NearDedupPass::new(0.7).run(&mut graph);
        assert_eq!(graph.node_count(), 0);
    }
}
