//! Quality estimation for optimized token graphs.

use cc_mir::TokenGraph;
use cc_types::StructuralRole;

/// Lexical coverage of graph content in final emitted text (0..1).
/// Detects packer omissions; this is not a semantic equivalence or answer-quality score.
/// Whitespace differences are ignored; multiplicity and source order are retained.
/// Greedy ordered coverage is conservative and is not an edit-distance metric.
pub fn output_retention(original: &TokenGraph, output: &str) -> f32 {
    let mut positions = std::collections::HashMap::<&str, Vec<usize>>::new();
    for (index, word) in output.split_whitespace().enumerate() {
        positions.entry(word).or_default().push(index);
    }
    let (mut total, mut kept, mut cursor) = (0usize, 0usize, 0usize);
    for node in original.nodes() {
        for word in node.content.split_whitespace() {
            total += 1;
            if let Some(indices) = positions.get(word) {
                let next = indices.partition_point(|index| *index < cursor);
                if let Some(index) = indices.get(next) {
                    cursor = index + 1;
                    kept += 1;
                }
            }
        }
    }
    if total == 0 {
        1.0
    } else {
        kept as f32 / total as f32
    }
}

/// Estimate the quality of an optimized graph relative to the original.
/// Returns structural and ordered lexical retention in [0, 1], not semantic accuracy.
///
/// Uses three signals:
/// - High-priority node survival (50% weight)
/// - Dependency chain integrity (30% weight)
/// - Definition node survival (20% weight)
pub fn estimate_quality(original: &TokenGraph, optimized: &TokenGraph) -> f32 {
    if original.node_count() == 0 {
        return 1.0; // nothing to lose
    }

    // Build merge map: removed node ID → survivor ID (via SimilarTo edges).
    // A merged node's information is preserved in the survivor, so it counts
    // as "survived" for quality purposes.
    let merge_survivors: std::collections::HashMap<cc_mir::GraphNodeId, cc_mir::GraphNodeId> = {
        let mut map = std::collections::HashMap::new();
        for edge in optimized.edges() {
            if let cc_mir::EdgeKind::SimilarTo(_) = edge.kind {
                // edge.from = survivor, edge.to = removed node
                // The removed node is "survived via" the survivor
                map.insert(edge.to, edge.from);
            }
        }
        map
    };

    // A node "survives" if it exists directly OR was merged into a survivor
    let node_survived = |id: cc_mir::GraphNodeId| -> bool {
        optimized.get_node(id).is_some()
            || merge_survivors
                .get(&id)
                .is_some_and(|s| optimized.get_node(*s).is_some())
    };

    // Signal 1: High-priority node survival
    let original_high: Vec<_> = original
        .nodes()
        .filter(|n| n.priority > 0.7)
        .map(|n| n.id)
        .collect();
    let surviving_high = if original_high.is_empty() {
        1.0
    } else {
        let survived = original_high
            .iter()
            .filter(|id| node_survived(**id))
            .count();
        survived as f32 / original_high.len() as f32
    };

    // Signal 2: Dependency chain integrity
    let dep_chains: Vec<_> = original
        .edges()
        .iter()
        .filter(|e| matches!(e.kind, cc_mir::EdgeKind::DependsOn))
        .collect();
    let intact_chains = if dep_chains.is_empty() {
        // No dep edges: use priority-weighted survival — losing low-priority
        // boilerplate nodes shouldn't tank the score
        let total_weight: f32 = original.nodes().map(|n| n.priority.max(0.1)).sum();
        let survived_weight: f32 = original
            .nodes()
            .filter(|n| node_survived(n.id))
            .map(|n| n.priority.max(0.1))
            .sum();
        if total_weight == 0.0 {
            1.0
        } else {
            (survived_weight / total_weight).min(1.0)
        }
    } else {
        let intact = dep_chains
            .iter()
            .filter(|e| node_survived(e.from) && node_survived(e.to))
            .count();
        intact as f32 / dep_chains.len() as f32
    };

    // Signal 3: Definition survival
    let original_defs: Vec<_> = original
        .nodes()
        .filter(|n| n.classification.structural_role == StructuralRole::Definition)
        .map(|n| n.id)
        .collect();
    let surviving_defs = if original_defs.is_empty() {
        1.0
    } else {
        let survived = original_defs
            .iter()
            .filter(|id| node_survived(**id))
            .count();
        survived as f32 / original_defs.len() as f32
    };

    // Weighted combination
    let structural = surviving_high * 0.5 + intact_chains * 0.3 + surviving_defs * 0.2;
    let text = optimized
        .nodes()
        .map(|n| n.content.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    structural.min(output_retention(original, &text))
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::*;

    fn def_node(content: &str, tokens: u32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority: 0.8,
            classification: Classification {
                structural_role: StructuralRole::Definition,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    fn impl_node(content: &str, tokens: u32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority: 0.5,
            classification: Classification {
                structural_role: StructuralRole::Implementation,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn identical_graphs_score_one() {
        let mut graph = TokenGraph::new();
        graph.add_node(def_node("def foo(): pass", 10));
        assert!((estimate_quality(&graph, &graph) - 1.0).abs() < 0.01);
    }

    #[test]
    fn empty_optimized_scores_zero() {
        let mut original = TokenGraph::new();
        original.add_node(def_node("def foo(): pass", 10));
        let optimized = TokenGraph::new();
        assert!(estimate_quality(&original, &optimized) < 0.1);
    }

    #[test]
    fn keeping_definitions_scores_higher() {
        let mut original = TokenGraph::new();
        let def_id = original.add_node(def_node("def important(): pass", 10));
        let impl_id = original.add_node(impl_node("helper code", 10));

        // Optimized keeps only the definition (remove impl node)
        let mut opt1 = original.clone();
        opt1.remove_node(impl_id);

        // Optimized keeps only the implementation (remove def node)
        let mut opt2 = original.clone();
        opt2.remove_node(def_id);

        let score_with_def = estimate_quality(&original, &opt1);
        let score_with_impl = estimate_quality(&original, &opt2);
        assert!(
            score_with_def > score_with_impl,
            "def={score_with_def} should be > impl={score_with_impl}"
        );
    }

    #[test]
    fn both_empty_scores_one() {
        let original = TokenGraph::new();
        let optimized = TokenGraph::new();
        assert!((estimate_quality(&original, &optimized) - 1.0).abs() < 0.01);
    }
}
