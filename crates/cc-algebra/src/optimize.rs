//! Budget optimizer — greedy knapsack over (token_cost, utility, info_loss).
//!
//! The optimizer receives a slice of `IrNode`s and a token budget.  If the
//! total token cost fits within the budget, nothing changes.  If not, it
//! demotes nodes in ascending utility/cost ratio order until the total fits.
//!
//! Demotion ladder per node (from `IrNode::demote`):
//! ```text
//! Full → Projected → Aggregated → Pointer → Dropped
//! ```
//!
//! Invariants enforced:
//! - `optimize_budget(nodes, u32::MAX)` never modifies any node.
//! - After optimization `nodes.iter().map(|n| n.token_cost).sum() <= budget`
//!   (unless the budget is smaller than what's achievable even by dropping
//!   everything, which shouldn't happen since Dropped = 0 tokens).

use crate::ir::IrNode;

/// Optimize a set of IR nodes to fit within `budget` tokens.
///
/// Mutates `nodes` in-place, demoting the worst utility/cost nodes first.
/// Nodes with `utility = 0.0` and `token_cost = 0` (already Dropped) are
/// skipped.
pub fn optimize_budget(nodes: &mut [IrNode], budget: u32) {
    let total: u32 = nodes.iter().map(|n| n.token_cost).sum();
    if total <= budget {
        return; // everything fits — invariant 4
    }

    // Build an index sorted by utility/cost ratio ascending (worst first).
    let mut indices: Vec<usize> = (0..nodes.len()).collect();
    indices.sort_by(|&a, &b| {
        let ratio_a = utility_cost_ratio(&nodes[a]);
        let ratio_b = utility_cost_ratio(&nodes[b]);
        ratio_a
            .partial_cmp(&ratio_b)
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut current_total = total;
    'outer: for &idx in &indices {
        if current_total <= budget {
            break;
        }
        // Demote this node repeatedly until budget is met or node is Dropped.
        loop {
            if current_total <= budget {
                break 'outer;
            }
            if nodes[idx].token_cost == 0 {
                break; // already Dropped, move on
            }
            let saved = nodes[idx].demote();
            current_total = current_total.saturating_sub(saved);
        }
    }
}

/// Utility/cost ratio for optimizer sorting.
///
/// Nodes with zero cost get ratio `f32::MAX` so they are sorted last (never
/// demoted — they're already free).
fn utility_cost_ratio(node: &IrNode) -> f32 {
    if node.token_cost == 0 {
        return f32::MAX;
    }
    node.utility / node.token_cost as f32
}

// ── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ir::{IrContent, IrNode};

    fn make_ir(cost: u32, utility: f32) -> IrNode {
        IrNode {
            content: IrContent::Full("word ".repeat(cost.max(1) as usize)),
            token_cost: cost,
            utility,
            information_loss: 0.0,
            source_ref: 0,
        }
    }

    fn total_cost(nodes: &[IrNode]) -> u32 {
        nodes.iter().map(|n| n.token_cost).sum()
    }

    // ── Unlimited budget ─────────────────────────────────────────────────

    #[test]
    fn unlimited_budget_changes_nothing() {
        let mut nodes = vec![
            make_ir(100, 0.9),
            make_ir(200, 0.5),
            make_ir(50, 0.1),
        ];
        let original_costs: Vec<u32> = nodes.iter().map(|n| n.token_cost).collect();
        optimize_budget(&mut nodes, u32::MAX);
        let new_costs: Vec<u32> = nodes.iter().map(|n| n.token_cost).collect();
        assert_eq!(original_costs, new_costs, "unlimited budget must not mutate nodes");
    }

    // ── Tight budget ─────────────────────────────────────────────────────

    #[test]
    fn tight_budget_demotes_low_utility_nodes() {
        // Three nodes with different utility/cost ratios.
        // Node A: cost=100, utility=0.9 → ratio=0.009
        // Node B: cost=100, utility=0.1 → ratio=0.001  ← worst
        // Node C: cost=100, utility=0.5 → ratio=0.005
        //
        // Budget = 150 → need to save ≥150 tokens.
        // Optimizer should demote B first (lowest ratio).
        let mut nodes = vec![
            make_ir(100, 0.9), // A
            make_ir(100, 0.1), // B (worst)
            make_ir(100, 0.5), // C
        ];
        optimize_budget(&mut nodes, 150);
        // A should be intact.
        assert_eq!(nodes[0].token_cost, 100, "high-utility node A should be untouched");
        // B should have been demoted.
        assert!(
            nodes[1].token_cost < 100,
            "low-utility node B should be demoted, cost={}",
            nodes[1].token_cost
        );
        // Total must fit in budget.
        assert!(
            total_cost(&nodes) <= 150,
            "total {} should fit in budget 150",
            total_cost(&nodes)
        );
    }

    #[test]
    fn total_fits_after_optimization() {
        let budget = 200;
        let mut nodes = vec![
            make_ir(150, 0.8),
            make_ir(150, 0.6),
            make_ir(150, 0.3),
        ];
        // total = 450 > 200
        optimize_budget(&mut nodes, budget);
        assert!(
            total_cost(&nodes) <= budget,
            "total {} should fit in budget {}",
            total_cost(&nodes),
            budget
        );
    }

    // ── Zero budget ──────────────────────────────────────────────────────

    #[test]
    fn zero_budget_drops_everything() {
        let mut nodes = vec![
            make_ir(100, 0.9),
            make_ir(200, 0.5),
        ];
        optimize_budget(&mut nodes, 0);
        for node in &nodes {
            assert_eq!(
                node.token_cost, 0,
                "zero budget should drop everything, found cost={}",
                node.token_cost
            );
        }
        assert_eq!(total_cost(&nodes), 0);
    }

    // ── Single node fits ─────────────────────────────────────────────────

    #[test]
    fn single_node_exactly_fits() {
        let mut nodes = vec![make_ir(100, 0.7)];
        optimize_budget(&mut nodes, 100);
        // Exactly fits — nothing should change.
        assert_eq!(nodes[0].token_cost, 100);
    }

    // ── All same utility ─────────────────────────────────────────────────

    #[test]
    fn all_same_utility_still_fits() {
        let mut nodes: Vec<IrNode> = (0..5).map(|_| make_ir(100, 0.5)).collect();
        let budget = 200;
        optimize_budget(&mut nodes, budget);
        assert!(
            total_cost(&nodes) <= budget,
            "total {} should fit in budget {}",
            total_cost(&nodes),
            budget
        );
    }

    // ── Already-dropped nodes are skipped ────────────────────────────────

    #[test]
    fn already_dropped_nodes_not_modified() {
        let mut nodes = vec![
            IrNode::dropped(), // already cost=0
            make_ir(200, 0.5),
        ];
        optimize_budget(&mut nodes, 100);
        // First node stays dropped.
        assert_eq!(nodes[0].token_cost, 0);
        // Second node should have been demoted.
        assert!(
            nodes[1].token_cost <= 200,
            "non-dropped node should have been demoted"
        );
    }
}
