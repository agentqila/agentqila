use serde::{Deserialize, Serialize};

/// How a section's token budget is allocated.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum Allocation {
    /// Exact number of tokens.
    Fixed(u32),
    /// Fraction of remaining budget after fixed allocations (0.0–1.0).
    Proportional(f32),
    /// Priority rank — higher priority sections fill first.
    Priority(u32),
}
