//! Context regions — separate budget allocation for system contract,
//! user intent, tool capabilities, and tool evidence.
//!
//! Each region gets its own budget, min_quality, and compression strategy.
//! Mandatory tokens are reserved before allocation begins — hard rules
//! and the current user message are never pruned.

use crate::planner::BudgetError;
use serde::{Deserialize, Serialize};

/// The four context regions that make up an LLM call.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ContextRegion {
    /// System contract — hard rules, permissions, identity, safety constraints.
    /// NEVER prune hard rules. Compress preferences and repeated guidance.
    SystemContract,
    /// User intent — current request + conversation history/state.
    /// NEVER prune the current message. Fold older history.
    UserIntent,
    /// Tool capabilities — available tool definitions and schemas.
    /// Route and select relevant tools. Compress verbose descriptions.
    ToolCapabilities,
    /// Tool evidence — results from tool executions.
    /// Normalize, extract relevant fields, keep raw references.
    ToolEvidence,
}

impl ContextRegion {
    /// String identifier for this region.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::SystemContract => "system_contract",
            Self::UserIntent => "user_intent",
            Self::ToolCapabilities => "tool_capabilities",
            Self::ToolEvidence => "tool_evidence",
        }
    }

    /// Default minimum quality for this region.
    pub fn default_min_quality(&self) -> f32 {
        match self {
            Self::SystemContract => 0.999,  // near-lossless
            Self::UserIntent => 0.99,       // preserve intent
            Self::ToolCapabilities => 0.95,  // can compress descriptions
            Self::ToolEvidence => 0.95,      // can normalize/compress
        }
    }

    /// Whether this region has mandatory content that must never be pruned.
    pub fn has_mandatory_content(&self) -> bool {
        matches!(self, Self::SystemContract | Self::UserIntent)
    }
}

/// Budget configuration for a single context region.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RegionBudget {
    /// Which region this budget applies to.
    pub region: ContextRegion,
    /// Minimum tokens that must be preserved (mandatory content).
    pub mandatory_tokens: u32,
    /// Target proportion of total budget (0.0–1.0).
    pub target_ratio: f32,
    /// Minimum quality threshold for compression in this region.
    pub min_quality: f32,
    /// Resolved token count after planning.
    pub resolved_tokens: u32,
}

impl RegionBudget {
    /// Create a region budget with defaults.
    pub fn new(region: ContextRegion) -> Self {
        let (mandatory, ratio) = match region {
            ContextRegion::SystemContract => (200, 0.12),
            ContextRegion::UserIntent => (100, 0.08),
            ContextRegion::ToolCapabilities => (50, 0.12),
            ContextRegion::ToolEvidence => (0, 0.68),
        };
        Self {
            region,
            mandatory_tokens: mandatory,
            target_ratio: ratio,
            min_quality: region.default_min_quality(),
            resolved_tokens: 0,
        }
    }

    /// Create with custom parameters.
    pub fn custom(region: ContextRegion, mandatory: u32, ratio: f32, min_quality: f32) -> Self {
        Self {
            region,
            mandatory_tokens: mandatory,
            target_ratio: ratio,
            min_quality,
            resolved_tokens: 0,
        }
    }
}

/// Plan budgets for all four context regions.
///
/// Mandatory tokens are reserved first. Remaining budget is distributed
/// by target ratios. If the total budget can't satisfy all mandatory
/// requirements, returns an error.
pub fn plan_region_budgets(
    total_budget: u32,
    regions: &mut [RegionBudget],
) -> Result<(), BudgetError> {
    // Step 1: Reserve mandatory tokens
    let mandatory_total: u32 = regions.iter().map(|r| r.mandatory_tokens).sum();
    if mandatory_total > total_budget {
        return Err(BudgetError::FixedExceedsTotal {
            fixed_total: mandatory_total,
            budget_total: total_budget,
        });
    }

    let remaining = total_budget - mandatory_total;

    // Step 2: Distribute remaining by target ratios
    let total_ratio: f32 = regions.iter().map(|r| r.target_ratio).sum();
    let region_count = regions.len();
    for region in regions.iter_mut() {
        let ratio_share = if total_ratio > 0.0 {
            region.target_ratio / total_ratio
        } else {
            1.0 / region_count as f32
        };
        region.resolved_tokens = region.mandatory_tokens + (remaining as f32 * ratio_share) as u32;
    }

    Ok(())
}

/// Create default region budgets for all four regions.
pub fn default_region_budgets() -> Vec<RegionBudget> {
    vec![
        RegionBudget::new(ContextRegion::SystemContract),
        RegionBudget::new(ContextRegion::UserIntent),
        RegionBudget::new(ContextRegion::ToolCapabilities),
        RegionBudget::new(ContextRegion::ToolEvidence),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_budgets_have_correct_regions() {
        let budgets = default_region_budgets();
        assert_eq!(budgets.len(), 4);
        assert_eq!(budgets[0].region, ContextRegion::SystemContract);
        assert_eq!(budgets[1].region, ContextRegion::UserIntent);
        assert_eq!(budgets[2].region, ContextRegion::ToolCapabilities);
        assert_eq!(budgets[3].region, ContextRegion::ToolEvidence);
    }

    #[test]
    fn plan_respects_mandatory_tokens() {
        let mut budgets = default_region_budgets();
        plan_region_budgets(10000, &mut budgets).unwrap();

        // SystemContract has 200 mandatory — must get at least that
        assert!(budgets[0].resolved_tokens >= 200);
        // UserIntent has 100 mandatory
        assert!(budgets[1].resolved_tokens >= 100);
    }

    #[test]
    fn plan_distributes_by_ratio() {
        let mut budgets = default_region_budgets();
        plan_region_budgets(10000, &mut budgets).unwrap();

        // ToolEvidence has 0.68 ratio — should get the largest share
        let evidence = &budgets[3];
        let system = &budgets[0];
        assert!(evidence.resolved_tokens > system.resolved_tokens,
            "evidence={} should be > system={}", evidence.resolved_tokens, system.resolved_tokens);
    }

    #[test]
    fn plan_fails_if_mandatory_exceeds_total() {
        let mut budgets = vec![
            RegionBudget::custom(ContextRegion::SystemContract, 6000, 0.5, 0.99),
            RegionBudget::custom(ContextRegion::ToolEvidence, 6000, 0.5, 0.95),
        ];
        let result = plan_region_budgets(10000, &mut budgets);
        assert!(result.is_err());
    }

    #[test]
    fn plan_with_zero_budget() {
        let mut budgets = vec![
            RegionBudget::custom(ContextRegion::SystemContract, 0, 0.5, 0.99),
            RegionBudget::custom(ContextRegion::ToolEvidence, 0, 0.5, 0.95),
        ];
        plan_region_budgets(0, &mut budgets).unwrap();
        assert_eq!(budgets[0].resolved_tokens, 0);
        assert_eq!(budgets[1].resolved_tokens, 0);
    }

    #[test]
    fn region_min_quality() {
        assert!(ContextRegion::SystemContract.default_min_quality() > 0.99);
        assert!(ContextRegion::UserIntent.default_min_quality() > 0.98);
        assert!(ContextRegion::ToolEvidence.default_min_quality() >= 0.95);
    }

    #[test]
    fn region_has_mandatory() {
        assert!(ContextRegion::SystemContract.has_mandatory_content());
        assert!(ContextRegion::UserIntent.has_mandatory_content());
        assert!(!ContextRegion::ToolCapabilities.has_mandatory_content());
        assert!(!ContextRegion::ToolEvidence.has_mandatory_content());
    }

    #[test]
    fn region_as_str() {
        assert_eq!(ContextRegion::SystemContract.as_str(), "system_contract");
        assert_eq!(ContextRegion::ToolEvidence.as_str(), "tool_evidence");
    }
}
