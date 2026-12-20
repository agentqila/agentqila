#![deny(missing_docs)]
//! Back-end packer and formatter for AgentQila.

pub mod formatter;
pub mod linearizer;
pub mod packer;

use cc_budget::{BudgetExceeded, SectionBudget};
use cc_lir::TokenStream;
use cc_mir::TokenGraph;

/// The back-end stage of AgentQila.
/// Linearizes the Token Graph and packs it within budget.
pub struct BackEnd {
    /// Total token budget.
    pub total_budget: u32,
    /// Per-section budgets.
    pub section_budgets: Vec<SectionBudget>,
}

impl BackEnd {
    /// Create a back-end with the given budget.
    pub fn new(total_budget: u32, section_budgets: Vec<SectionBudget>) -> Self {
        Self { total_budget, section_budgets }
    }

    /// Emit a TokenStream from a TokenGraph.
    pub fn emit(&self, graph: &TokenGraph) -> Result<TokenStream, BudgetExceeded> {
        let chunks = linearizer::linearize(graph);
        packer::pack(chunks, self.total_budget, &self.section_budgets)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::Classification;

    fn make_node(content: &str, tokens: u32, priority: f32) -> GraphNode {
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
    fn backend_end_to_end() {
        let mut graph = TokenGraph::new();
        graph.add_node(make_node("hello world", 10, 0.5));

        let backend = BackEnd::new(100, vec![]);
        let stream = backend.emit(&graph).unwrap();
        assert_eq!(stream.total_tokens(), 10);
        assert!(stream.to_text().contains("hello world"));
    }

    #[test]
    fn backend_respects_budget() {
        let mut graph = TokenGraph::new();
        for i in 0..10 {
            graph.add_node(make_node(
                &format!("chunk {i}"),
                20,
                i as f32 / 10.0,
            ));
        }

        let backend = BackEnd::new(50, vec![]);
        let stream = backend.emit(&graph).unwrap();
        assert!(stream.total_tokens() <= 50);
    }

    #[test]
    fn backend_empty_graph() {
        let graph = TokenGraph::new();
        let backend = BackEnd::new(1000, vec![]);
        let stream = backend.emit(&graph).unwrap();
        assert_eq!(stream.total_tokens(), 0);
    }

    #[test]
    fn backend_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<BackEnd>();
    }
}
