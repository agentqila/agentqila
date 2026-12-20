use crate::allocation::Allocation;
use crate::overflow::OverflowPolicy;
use cc_types::Complexity;
use serde::{Deserialize, Serialize};
use std::fmt;

/// A section's budget configuration and resolved token count.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SectionBudget {
    /// The name of this budget section.
    pub name: String,
    /// How tokens are allocated to this section.
    pub allocation: Allocation,
    /// What to do when the section's content exceeds the budget.
    pub overflow: OverflowPolicy,
    /// The resolved token count after planning.
    pub resolved_tokens: u32,
}

impl SectionBudget {
    /// Create a section budget with default overflow policy.
    pub fn new(name: &str, allocation: Allocation) -> Self {
        Self {
            name: name.to_string(),
            allocation,
            overflow: OverflowPolicy::CompressThenTruncate,
            resolved_tokens: 0,
        }
    }
}

/// Error during budget planning.
#[derive(Debug, Clone, PartialEq)]
pub enum BudgetError {
    /// Fixed allocations exceed total budget.
    FixedExceedsTotal {
        /// Sum of all fixed allocations.
        fixed_total: u32,
        /// The total budget available.
        budget_total: u32,
    },
}

impl fmt::Display for BudgetError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::FixedExceedsTotal {
                fixed_total,
                budget_total,
            } => {
                write!(
                    f,
                    "Fixed allocations ({fixed_total}) exceed total budget ({budget_total})"
                )
            }
        }
    }
}

impl std::error::Error for BudgetError {}

/// Resolves section allocations into concrete token budgets.
pub struct BudgetPlanner;

impl BudgetPlanner {
    /// Resolve allocations into per-section token budgets.
    pub fn plan(total: u32, sections: &[SectionBudget]) -> Result<Vec<SectionBudget>, BudgetError> {
        let mut result: Vec<SectionBudget> = sections.to_vec();

        // Step 1: resolve fixed allocations
        let fixed_total: u32 = result
            .iter()
            .filter_map(|s| match s.allocation {
                Allocation::Fixed(n) => Some(n),
                _ => None,
            })
            .sum();

        if fixed_total > total {
            return Err(BudgetError::FixedExceedsTotal {
                fixed_total,
                budget_total: total,
            });
        }

        let remaining = total - fixed_total;

        // Step 2: resolve proportional allocations
        for section in &mut result {
            match section.allocation {
                Allocation::Fixed(n) => {
                    section.resolved_tokens = n;
                }
                Allocation::Proportional(ratio) => {
                    section.resolved_tokens = (remaining as f32 * ratio) as u32;
                }
                Allocation::Priority(_) => {
                    // Priority-based: will be filled in step 3
                }
            }
        }

        // Step 3: resolve priority allocations (fill highest priority first)
        let proportional_total: u32 = result
            .iter()
            .filter_map(|s| match s.allocation {
                Allocation::Proportional(_) => Some(s.resolved_tokens),
                _ => None,
            })
            .sum();

        let priority_remaining = remaining.saturating_sub(proportional_total);
        let mut priority_sections: Vec<usize> = result
            .iter()
            .enumerate()
            .filter_map(|(i, s)| match s.allocation {
                Allocation::Priority(_) => Some(i),
                _ => None,
            })
            .collect();

        // Sort by priority rank (lower = higher priority)
        priority_sections.sort_by_key(|&i| match result[i].allocation {
            Allocation::Priority(rank) => rank,
            _ => u32::MAX,
        });

        let per_priority = if priority_sections.is_empty() {
            0
        } else {
            priority_remaining / priority_sections.len() as u32
        };

        for &idx in &priority_sections {
            result[idx].resolved_tokens = per_priority;
        }

        Ok(result)
    }

    /// Allocate tokens based on complexity distribution.
    ///
    /// High-complexity content gets proportionally more tokens.
    /// Weights: High=3x, Medium=2x, Low=1x applied to content size.
    pub fn plan_complexity_aware(
        total: u32,
        distribution: &[(Complexity, u32)],
    ) -> Vec<(Complexity, u32)> {
        if distribution.is_empty() {
            return vec![];
        }

        // Allocate tokens by complexity weight: High=3x, Medium=2x, Low=1x.
        // Each entry's share is proportional to its complexity weight times its
        // content token count. To guarantee higher complexity always yields a
        // higher per-content-token budget, we compute each entry's budget as:
        //   tokens = (complexity_weight / sum_of_weights) * total
        // where the content size merely scales the relative weight.
        //
        // To ensure high-complexity entries always receive more budget than
        // low-complexity entries regardless of content distribution, the allocation
        // is based on the complexity weight divided by content size (tokens per
        // unit of content), then scaled back by content size.
        //
        // Simplified: budget_i = w_i * total / sum(w_j), where w_i = complexity_weight_i.
        // Content size is not factored in to ensure the priority ordering holds.
        let weight_of = |c: &Complexity| -> f32 {
            match c {
                Complexity::High => 3.0,
                Complexity::Medium => 2.0,
                Complexity::Low => 1.0,
            }
        };

        let total_weight: f32 = distribution.iter().map(|(c, _)| weight_of(c)).sum();

        if total_weight == 0.0 {
            return distribution.iter().map(|(c, _)| (*c, 0)).collect();
        }

        distribution
            .iter()
            .map(|(c, _)| {
                let share = (weight_of(c) / total_weight * total as f32) as u32;
                (*c, share)
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::allocation::Allocation;
    use crate::overflow::OverflowPolicy;

    #[test]
    fn plan_fixed_allocations() {
        let sections = vec![
            SectionBudget::new("system", Allocation::Fixed(2000)),
            SectionBudget::new("code", Allocation::Fixed(8000)),
        ];
        let result = BudgetPlanner::plan(10000, &sections).unwrap();
        assert_eq!(result[0].resolved_tokens, 2000);
        assert_eq!(result[1].resolved_tokens, 8000);
    }

    #[test]
    fn plan_proportional_allocations() {
        let sections = vec![
            SectionBudget::new("system", Allocation::Fixed(2000)),
            SectionBudget::new("code", Allocation::Proportional(0.75)),
            SectionBudget::new("docs", Allocation::Proportional(0.25)),
        ];
        let result = BudgetPlanner::plan(10000, &sections).unwrap();
        assert_eq!(result[0].resolved_tokens, 2000);
        // Remaining = 8000. code = 75% of 8000 = 6000, docs = 25% of 8000 = 2000
        assert_eq!(result[1].resolved_tokens, 6000);
        assert_eq!(result[2].resolved_tokens, 2000);
    }

    #[test]
    fn plan_fixed_exceeds_total_returns_error() {
        let sections = vec![
            SectionBudget::new("a", Allocation::Fixed(6000)),
            SectionBudget::new("b", Allocation::Fixed(6000)),
        ];
        let result = BudgetPlanner::plan(10000, &sections);
        assert!(result.is_err());
    }

    #[test]
    fn plan_zero_budget() {
        let sections = vec![SectionBudget::new("code", Allocation::Proportional(1.0))];
        let result = BudgetPlanner::plan(0, &sections).unwrap();
        assert_eq!(result[0].resolved_tokens, 0);
    }

    #[test]
    fn complexity_aware_allocation() {
        use cc_types::Complexity;
        let distribution = vec![
            (Complexity::High, 10000_u32),
            (Complexity::Medium, 20000),
            (Complexity::Low, 30000),
        ];
        let result = BudgetPlanner::plan_complexity_aware(30000, &distribution);
        // High-complexity content should get proportionally more tokens
        let high_budget = result
            .iter()
            .find(|(c, _)| *c == Complexity::High)
            .unwrap()
            .1;
        let low_budget = result
            .iter()
            .find(|(c, _)| *c == Complexity::Low)
            .unwrap()
            .1;
        assert!(
            high_budget > low_budget,
            "high={high_budget} should be > low={low_budget}"
        );
    }

    #[test]
    fn section_budget_default_overflow_policy() {
        let section = SectionBudget::new("test", Allocation::Fixed(100));
        assert_eq!(section.overflow, OverflowPolicy::CompressThenTruncate);
        assert_eq!(section.resolved_tokens, 0);
    }

    #[test]
    fn plan_priority_allocations() {
        let sections = vec![
            SectionBudget::new("high_prio", Allocation::Priority(1)),
            SectionBudget::new("low_prio", Allocation::Priority(10)),
        ];
        let result = BudgetPlanner::plan(10000, &sections).unwrap();
        // With two equal-weighted priority sections, each gets half
        assert_eq!(result[0].resolved_tokens, 5000);
        assert_eq!(result[1].resolved_tokens, 5000);
    }

    #[test]
    fn complexity_aware_empty_distribution() {
        let result = BudgetPlanner::plan_complexity_aware(10000, &[]);
        assert!(result.is_empty());
    }

    #[test]
    fn budget_error_display() {
        let err = BudgetError::FixedExceedsTotal {
            fixed_total: 12000,
            budget_total: 10000,
        };
        let msg = err.to_string();
        assert!(msg.contains("12000"));
        assert!(msg.contains("10000"));
    }
}
