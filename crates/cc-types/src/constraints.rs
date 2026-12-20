//! User-defined optimization constraints.
#![deny(missing_docs)]

use serde::{Deserialize, Serialize};
use std::fmt;

/// User-defined limits on compression aggressiveness and quality tradeoffs.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[derive(Default)]
pub struct OptimizationConstraints {
    /// Maximum compression ratio (0.0-1.0). 0.5 = never compress beyond 50% of original.
    pub max_compression: Option<f32>,
    /// Minimum estimated quality score (0.0-1.0).
    pub min_quality: Option<f32>,
    /// Sections that should never be summarized or pruned.
    pub priority_sections: Vec<String>,
    /// Content patterns (substring match) that should never be pruned.
    pub protected_patterns: Vec<String>,
    /// Hard upper bound on output tokens.
    pub token_ceiling: Option<u32>,
    /// Stop compressing if output would drop below this.
    pub token_floor: Option<u32>,
}


/// Error when constraints are invalid.
#[derive(Debug, Clone, PartialEq)]
pub enum ConstraintError {
    /// token_floor exceeds token_ceiling.
    FloorExceedsCeiling {
        /// The floor value.
        floor: u32,
        /// The ceiling value.
        ceiling: u32,
    },
}

impl fmt::Display for ConstraintError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::FloorExceedsCeiling { floor, ceiling } => {
                write!(f, "token_floor ({floor}) exceeds token_ceiling ({ceiling})")
            }
        }
    }
}

impl std::error::Error for ConstraintError {}

impl OptimizationConstraints {
    /// Returns true if a node should be protected from modification.
    pub fn is_protected(&self, content: &str, section: Option<&str>) -> bool {
        // Check priority sections
        if let Some(sec) = section {
            if self.priority_sections.iter().any(|ps| ps == sec) {
                return true;
            }
        }
        // Check protected patterns (substring match)
        if self
            .protected_patterns
            .iter()
            .any(|pat| content.contains(pat.as_str()))
        {
            return true;
        }
        false
    }

    /// Validate that constraints don't conflict.
    pub fn validate(&self) -> Result<(), ConstraintError> {
        if let (Some(floor), Some(ceiling)) = (self.token_floor, self.token_ceiling) {
            if floor > ceiling {
                return Err(ConstraintError::FloorExceedsCeiling { floor, ceiling });
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_constraints_protect_nothing() {
        let c = OptimizationConstraints::default();
        assert!(!c.is_protected("any content", None));
        assert!(!c.is_protected("any content", Some("section")));
    }

    #[test]
    fn priority_sections_protect_matching_section() {
        let c = OptimizationConstraints {
            priority_sections: vec!["auth.py".to_string()],
            ..Default::default()
        };
        assert!(c.is_protected("anything", Some("auth.py")));
        assert!(!c.is_protected("anything", Some("utils.py")));
        assert!(!c.is_protected("anything", None));
    }

    #[test]
    fn protected_patterns_match_substring() {
        let c = OptimizationConstraints {
            protected_patterns: vec!["def login".to_string(), "class Auth".to_string()],
            ..Default::default()
        };
        assert!(c.is_protected("def login(user, password):", None));
        assert!(c.is_protected("class AuthManager:", None));
        assert!(!c.is_protected("def logout():", None));
    }

    #[test]
    fn protected_pattern_substring_not_exact() {
        // "def " should match content containing "def ", not just exactly "def "
        let c = OptimizationConstraints {
            protected_patterns: vec!["def ".to_string()],
            ..Default::default()
        };
        assert!(c.is_protected("def hello():\n    pass", None));
        assert!(c.is_protected("  def nested():", None));
    }

    #[test]
    fn validate_ok_when_no_conflict() {
        let c = OptimizationConstraints {
            token_floor: Some(100),
            token_ceiling: Some(1000),
            ..Default::default()
        };
        assert!(c.validate().is_ok());
    }

    #[test]
    fn validate_error_when_floor_exceeds_ceiling() {
        let c = OptimizationConstraints {
            token_floor: Some(1000),
            token_ceiling: Some(100),
            ..Default::default()
        };
        assert!(c.validate().is_err());
    }

    #[test]
    fn validate_ok_when_only_floor_set() {
        let c = OptimizationConstraints {
            token_floor: Some(100),
            ..Default::default()
        };
        assert!(c.validate().is_ok());
    }

    #[test]
    fn constraints_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<OptimizationConstraints>();
    }
}
