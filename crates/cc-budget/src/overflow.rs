use serde::{Deserialize, Serialize};
use std::fmt;

/// What to do when a section's content exceeds its budget.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum OverflowPolicy {
    /// Hard cut at budget limit.
    Truncate,
    /// Try to compress to fit, truncate as last resort.
    CompressThenTruncate,
    /// Borrow unused budget from other sections.
    Steal,
    /// Return an error if content doesn't fit.
    Error,
}

/// Error when budget is exceeded with Error overflow policy.
#[derive(Debug, Clone, PartialEq)]
pub struct BudgetExceeded {
    /// The name of the section that exceeded its budget.
    pub section: String,
    /// The token budget for the section.
    pub budget: u32,
    /// The actual token count of the content.
    pub actual: u32,
}

impl fmt::Display for BudgetExceeded {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Budget exceeded for section '{}': budget={}, actual={}",
            self.section, self.budget, self.actual
        )
    }
}

impl std::error::Error for BudgetExceeded {}
