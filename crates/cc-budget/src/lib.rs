#![deny(missing_docs)]
//! Token budget allocation system for AgentQila.

/// Allocation strategies for budget sections.
pub mod allocation;
/// Overflow policies for when content exceeds its budget.
pub mod overflow;
/// Budget planner that resolves allocations into token counts.
pub mod planner;
/// Context region budgets — separate budgets for system, user, tools, evidence.
pub mod regions;
/// LLM profiles — model-aware compression and context utilization.
pub mod llm_profile;

pub use allocation::Allocation;
pub use overflow::{BudgetExceeded, OverflowPolicy};
pub use planner::{BudgetError, BudgetPlanner, SectionBudget};
pub use regions::{ContextRegion, RegionBudget, plan_region_budgets, default_region_budgets};
pub use llm_profile::{LlmProfile, TokenizerType, ContextUtilization, known_models};

/// The complete token budget for a compilation unit.
#[derive(Debug, Clone, PartialEq)]
pub struct TokenBudget {
    /// Total token budget available.
    pub total: u32,
    /// Per-section budget allocations.
    pub sections: Vec<planner::SectionBudget>,
}
