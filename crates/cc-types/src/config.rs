//! Compiler configuration types.
#![deny(missing_docs)]

use serde::{Deserialize, Serialize};

use crate::constraints::OptimizationConstraints;

/// Optimization level controlling which passes run.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum OptLevel {
    /// Passthrough — parse, classify, budget-truncate only.
    O0,
    /// Conservative — whitespace normalization, exact dedup, comment stripping.
    O1,
    /// Smart — near-duplicate merging, relevance scoring, structural summarization.
    O2,
    /// Aggressive — LLM-assisted summarization, semantic dedup, speculative pruning.
    O3,
    /// Size-optimized — maximum compression, quality may degrade.
    Os,
}

impl OptLevel {
    /// String identifier.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::O0 => "O0",
            Self::O1 => "O1",
            Self::O2 => "O2",
            Self::O3 => "O3",
            Self::Os => "Os",
        }
    }
}

/// Configuration for a compilation run.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CompilerConfig {
    /// The optimization level.
    pub level: OptLevel,
    /// Passes to disable even if their level is active.
    pub disabled_passes: Vec<String>,
    /// Passes to force-enable even if their level is above the configured level.
    pub enabled_passes: Vec<String>,
    /// User-defined optimization constraints.
    pub constraints: OptimizationConstraints,
    /// Enable content safety scanning (default: true).
    pub safety: bool,
    /// Enable PII redaction (default: false).
    pub redact_pii: bool,
}

impl Default for CompilerConfig {
    fn default() -> Self {
        Self {
            level: OptLevel::O0,
            disabled_passes: Vec::new(),
            enabled_passes: Vec::new(),
            constraints: OptimizationConstraints::default(),
            safety: true,
            redact_pii: false,
        }
    }
}

impl CompilerConfig {
    /// Returns true if a pass should run given its native optimization level.
    ///
    /// A pass is active if:
    /// - It is force-enabled via `enabled_passes`, OR
    /// - Its native level <= the configured level AND it is not in `disabled_passes`
    pub fn is_pass_active(&self, pass_name: &str, pass_native_level: OptLevel) -> bool {
        if self.enabled_passes.iter().any(|p| p == pass_name) {
            return true;
        }
        if self.disabled_passes.iter().any(|p| p == pass_name) {
            return false;
        }
        self.level >= pass_native_level
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_config_is_o0() {
        let config = CompilerConfig::default();
        assert_eq!(config.level, OptLevel::O0);
        assert!(config.disabled_passes.is_empty());
        assert!(config.enabled_passes.is_empty());
    }

    #[test]
    fn is_pass_enabled_respects_overrides() {
        let config = CompilerConfig {
            level: OptLevel::O1,
            disabled_passes: vec!["comment_stripping".to_string()],
            enabled_passes: vec!["llm_summarization".to_string()],
            ..Default::default()
        };
        // comment_stripping is in O1 by default but disabled
        assert!(!config.is_pass_active("comment_stripping", OptLevel::O1));
        // llm_summarization is O3 but force-enabled
        assert!(config.is_pass_active("llm_summarization", OptLevel::O3));
        // exact_dedup is O1, config is O1, not disabled → active
        assert!(config.is_pass_active("exact_dedup", OptLevel::O1));
        // exact_dedup is O1, but if its native level were O2, config is O1 → not active
        assert!(!config.is_pass_active("exact_dedup", OptLevel::O2));
    }
}
