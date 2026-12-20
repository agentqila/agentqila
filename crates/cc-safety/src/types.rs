//! Safety scanning result types.

use serde::{Deserialize, Serialize};

/// A detected PII match.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PIIMatch {
    /// Type of PII (e.g., "email", "phone", "ssn").
    pub pii_type: String,
    /// The matched text.
    pub matched: String,
    /// Byte offset start in the original input.
    pub start: usize,
    /// Byte offset end in the original input.
    pub end: usize,
}

/// A detected secret/credential match.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SecretMatch {
    /// Type of secret (e.g., "api_key", "database_url").
    pub secret_type: String,
    /// The matched text.
    pub matched: String,
    /// Byte offset start.
    pub start: usize,
    /// Byte offset end.
    pub end: usize,
}

/// A content moderation match (hate speech, profanity, harassment, etc.).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ModerationMatch {
    /// Category of moderation concern (e.g., "profanity", "harassment", "violence").
    pub category: String,
    /// Always empty: moderation never keeps the matched text (see `crate::moderation`).
    pub matched: String,
    /// Byte offset start in the original input.
    pub start: usize,
    /// Byte offset end in the original input.
    pub end: usize,
}

/// A flagged content match (warn but allow).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FlagMatch {
    /// Rule name that triggered.
    pub name: String,
    /// The matched text or keyword.
    pub matched: String,
}

/// A blocked content match (refuse to compile).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BlockMatch {
    /// Rule name that triggered.
    pub name: String,
    /// The matched text or keyword.
    pub matched: String,
}

/// Result of a safety scan.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScanResult {
    /// Detected PII matches.
    pub pii: Vec<PIIMatch>,
    /// Detected secret/credential matches.
    pub secrets: Vec<SecretMatch>,
    /// Flagged content (warnings).
    pub flags: Vec<FlagMatch>,
    /// Blocked content (if Some, compilation should be refused).
    pub blocked: Option<BlockMatch>,
    /// Content moderation matches (profanity, harassment, violence, etc.).
    pub moderation: Vec<ModerationMatch>,
    /// Safety score: 1.0 = clean, 0.0 = very unsafe.
    pub safety_score: f32,
}

impl ScanResult {
    /// True if no PII, secrets, flags, blocks, or moderation issues were found.
    pub fn is_clean(&self) -> bool {
        self.pii.is_empty() && self.secrets.is_empty()
            && self.flags.is_empty() && self.blocked.is_none()
            && self.moderation.is_empty()
    }

    /// True if content should be blocked from compilation.
    pub fn is_blocked(&self) -> bool {
        self.blocked.is_some()
    }

    /// Total count of all detections.
    pub fn total_detections(&self) -> usize {
        self.pii.len() + self.secrets.len() + self.flags.len()
            + self.moderation.len()
            + if self.blocked.is_some() { 1 } else { 0 }
    }
}

impl Default for ScanResult {
    fn default() -> Self {
        Self {
            pii: Vec::new(),
            secrets: Vec::new(),
            flags: Vec::new(),
            blocked: None,
            moderation: Vec::new(),
            safety_score: 1.0,
        }
    }
}

/// Action to take when a guardrail rule triggers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum GuardrailAction {
    /// Allow content through.
    Pass,
    /// Allow but log a warning.
    Warn,
    /// Redact matched content.
    Redact,
    /// Block the content entirely.
    Block,
}

impl GuardrailAction {
    /// Severity ordering for picking the worst action.
    pub fn severity_order(&self) -> u8 {
        match self {
            Self::Pass => 0,
            Self::Warn => 1,
            Self::Redact => 2,
            Self::Block => 3,
        }
    }
}

impl std::fmt::Display for GuardrailAction {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Pass => write!(f, "pass"),
            Self::Warn => write!(f, "warn"),
            Self::Redact => write!(f, "redact"),
            Self::Block => write!(f, "block"),
        }
    }
}

/// Severity level for a guardrail rule.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Severity {
    /// Low severity.
    Low,
    /// Medium severity.
    Medium,
    /// High severity.
    High,
    /// Critical severity.
    Critical,
}

/// A single guardrail rule that fired.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GuardrailTrigger {
    /// Category/rule name (e.g., "prompt_injection/ignore_instructions").
    pub rule_name: String,
    /// The action for this rule.
    pub action: GuardrailAction,
    /// Severity level.
    pub severity: Severity,
    /// Preview of what matched (truncated to 80 chars, no raw PII).
    pub matched_preview: String,
    /// Human-readable description.
    pub description: String,
}

/// Result of a guardrail check.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GuardrailResult {
    /// Whether the content passed all checks.
    pub passed: bool,
    /// The most severe action triggered (Pass if nothing triggered).
    pub action: GuardrailAction,
    /// All triggered rules.
    pub triggered: Vec<GuardrailTrigger>,
}

impl Default for GuardrailResult {
    fn default() -> Self {
        Self {
            passed: true,
            action: GuardrailAction::Pass,
            triggered: Vec::new(),
        }
    }
}

/// Errors from safety scanning.
#[derive(Debug, Clone)]
pub enum SafetyError {
    /// A regex pattern failed to compile.
    InvalidPattern {
        /// The rule name that owns the bad pattern.
        name: String,
        /// The regex pattern string that failed to compile.
        pattern: String,
        /// The underlying regex compile error message.
        error: String,
    },
    /// YAML parsing failed.
    YamlError(String),
    /// Content was blocked by a rule.
    Blocked(BlockMatch),
}

impl std::fmt::Display for SafetyError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidPattern { name, pattern, error } =>
                write!(f, "invalid pattern '{}' in rule '{}': {}", pattern, name, error),
            Self::YamlError(e) => write!(f, "YAML parse error: {}", e),
            Self::Blocked(b) => write!(f, "content blocked by rule '{}': {}", b.name, b.matched),
        }
    }
}

impl std::error::Error for SafetyError {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_scan_result_is_clean() {
        let r = ScanResult::default();
        assert!(r.is_clean());
        assert!(!r.is_blocked());
        assert_eq!(r.total_detections(), 0);
    }

    #[test]
    fn scan_result_with_pii_is_not_clean() {
        let r = ScanResult {
            pii: vec![PIIMatch {
                pii_type: "email".to_string(),
                matched: "a@b.com".to_string(),
                start: 0, end: 7,
            }],
            ..Default::default()
        };
        assert!(!r.is_clean());
        assert_eq!(r.total_detections(), 1);
    }

    #[test]
    fn blocked_result() {
        let r = ScanResult {
            blocked: Some(BlockMatch {
                name: "classified".to_string(),
                matched: "TOP SECRET".to_string(),
            }),
            ..Default::default()
        };
        assert!(r.is_blocked());
    }

    #[test]
    fn types_are_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<ScanResult>();
        assert_send_sync::<PIIMatch>();
        assert_send_sync::<SafetyError>();
    }
}
