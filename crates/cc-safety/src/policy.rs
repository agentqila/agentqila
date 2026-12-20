//! Policy engine — YAML-driven rules for validating LLM *results* against
//! custom business rules (e.g. "no competitor mentions"). Siblings with
//! `guardrails::GuardrailEngine`, which gates *input* content instead; this
//! engine scores a completed *response*.

use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::types::Severity;

/// One business-policy rule, as configured in YAML.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PolicyRuleConfig {
    /// Rule name.
    pub name: String,
    /// Regex pattern to match (mutually usable alongside `keywords`; at
    /// least one of `pattern`/`keywords` should be set for the rule to do
    /// anything, but this is not enforced — an empty rule just never
    /// matches).
    #[serde(default)]
    pub pattern: Option<String>,
    /// Case-insensitive substring keywords to match.
    #[serde(default)]
    pub keywords: Vec<String>,
    /// Severity of a violation of this rule.
    #[serde(default = "default_severity")]
    pub severity: Severity,
    /// Human-readable description.
    #[serde(default)]
    pub description: String,
}

fn default_severity() -> Severity {
    Severity::Medium
}

/// Top-level policy configuration (from YAML).
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PolicyConfigYaml {
    /// Config version.
    #[serde(default = "default_version")]
    pub version: String,
    /// The policy rules.
    #[serde(default)]
    pub policies: Vec<PolicyRuleConfig>,
}

fn default_version() -> String {
    "1.0".to_string()
}

/// A compiled policy rule, ready for matching.
struct CompiledPolicyRule {
    /// Rule name (not "category/name" like GuardrailEngine — policies have
    /// no category grouping in the spec's own example).
    name: String,
    pattern: Option<Regex>,
    keywords: Vec<String>,
    severity: Severity,
    #[allow(dead_code)]
    description: String,
}

/// One violation found by `PolicyEngine::check`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PolicyViolation {
    /// The rule name that matched.
    pub rule_name: String,
    /// The text that matched (regex match, or the keyword found).
    pub matched_text: String,
    /// Severity of this violation.
    pub severity: String,
}

/// Result of scoring a response against all configured policies.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PolicyCheck {
    /// 0.0-1.0: 1.0 = no violations, lower = more/more-severe violations.
    pub score: f32,
    /// All violations found.
    pub violations: Vec<PolicyViolation>,
}

/// Compiled policy engine — YAML-driven, scores responses against custom
/// business rules. Has no built-in default presets (unlike
/// `GuardrailEngine::default_presets()`) because policy rules are
/// inherently customer-specific; there is no universal default.
pub struct PolicyEngine {
    rules: Vec<CompiledPolicyRule>,
}

// PolicyEngine must be Send+Sync for use across threads and in PyO3. Every
// field is already auto `Send + Sync`, so no manual (unsafe) impl is needed —
// the `engine_is_send_sync` test verifies the auto-traits apply.

/// Returns the display string for a `Severity`, matching the lowercase
/// spelling used by the YAML `#[serde(rename_all = "lowercase")]` encoding.
fn severity_label(severity: Severity) -> &'static str {
    match severity {
        Severity::Low => "low",
        Severity::Medium => "medium",
        Severity::High => "high",
        Severity::Critical => "critical",
    }
}

/// Weight contributed by a fired rule of a given severity, used by
/// `PolicyEngine::check`'s scoring algorithm.
fn severity_weight(severity: Severity) -> f32 {
    match severity {
        Severity::Critical => 1.0,
        Severity::High => 0.7,
        Severity::Medium => 0.3,
        Severity::Low => 0.1,
    }
}

impl PolicyEngine {
    /// An engine with no rules — `check` always returns score 1.0, no
    /// violations. Use when no policy file is configured.
    pub fn empty() -> Self {
        Self { rules: Vec::new() }
    }

    /// Create from a YAML configuration string.
    pub fn from_yaml(yaml: &str) -> Result<Self, crate::types::SafetyError> {
        let config: PolicyConfigYaml = serde_yaml::from_str(yaml)
            .map_err(|e| crate::types::SafetyError::YamlError(e.to_string()))?;

        let mut rules = Vec::new();
        for rule in config.policies {
            let pattern = match &rule.pattern {
                Some(p) => Some(Regex::new(p).map_err(|e| {
                    crate::types::SafetyError::InvalidPattern {
                        name: rule.name.clone(),
                        pattern: p.clone(),
                        error: e.to_string(),
                    }
                })?),
                None => None,
            };
            rules.push(CompiledPolicyRule {
                name: rule.name,
                pattern,
                keywords: rule.keywords,
                severity: rule.severity,
                description: rule.description,
            });
        }

        Ok(Self { rules })
    }

    /// Create from a YAML file.
    pub fn from_file(path: &str) -> Result<Self, crate::types::SafetyError> {
        let content = std::fs::read_to_string(path).map_err(|e| {
            crate::types::SafetyError::YamlError(format!("cannot read {}: {}", path, e))
        })?;
        Self::from_yaml(&content)
    }

    /// Score `text` (an LLM response) against every configured rule.
    ///
    /// For each rule: it "fires" if any entry in `keywords` is a
    /// case-insensitive substring of `text`, OR `pattern` (if present)
    /// matches `text` via `Regex::is_match`/`find`. Keywords are checked
    /// before the pattern, so a rule's recorded `matched_text` is the first
    /// matching keyword if one hits, otherwise the pattern's match. A rule
    /// fires **at most once** per call — the first match wins, so a rule
    /// like `keywords: ["X"]` against "X X X" produces exactly one
    /// violation, not three.
    ///
    /// Scoring: each fired rule contributes a weight based on its severity:
    /// - `Severity::Critical` → 1.0
    /// - `Severity::High` → 0.7
    /// - `Severity::Medium` → 0.3
    /// - `Severity::Low` → 0.1
    ///
    /// ```text
    /// score = 1.0 - (sum of weights of all fired rules / total rule count)
    /// ```
    /// clamped to `[0.0, 1.0]`. If there are no configured rules, this
    /// always returns `score: 1.0` with no violations (avoids a
    /// divide-by-zero, and matches `empty()`'s stated contract).
    pub fn check(&self, text: &str) -> PolicyCheck {
        if self.rules.is_empty() {
            return PolicyCheck {
                score: 1.0,
                violations: Vec::new(),
            };
        }

        let lower_text = text.to_lowercase();
        let mut violations = Vec::new();
        let mut weight_sum = 0.0f32;

        for rule in &self.rules {
            let mut matched_text: Option<String> = None;

            for keyword in &rule.keywords {
                if lower_text.contains(&keyword.to_lowercase()) {
                    matched_text = Some(keyword.clone());
                    break;
                }
            }

            if matched_text.is_none() {
                if let Some(pattern) = &rule.pattern {
                    if let Some(m) = pattern.find(text) {
                        matched_text = Some(m.as_str().to_string());
                    }
                }
            }

            if let Some(matched) = matched_text {
                weight_sum += severity_weight(rule.severity);
                violations.push(PolicyViolation {
                    rule_name: rule.name.clone(),
                    matched_text: matched,
                    severity: severity_label(rule.severity).to_string(),
                });
            }
        }

        let score = (1.0 - (weight_sum / self.rules.len() as f32)).clamp(0.0, 1.0);

        PolicyCheck { score, violations }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_engine_always_scores_one() {
        let engine = PolicyEngine::empty();
        let result = engine.check("anything, CompetitorX included");
        assert_eq!(result.score, 1.0);
        assert!(result.violations.is_empty());
    }

    #[test]
    fn keyword_rule_matches() {
        let yaml = r#"
version: "1.0"
policies:
  - name: no_competitor_mentions
    keywords: ["CompetitorX"]
    severity: critical
"#;
        let engine = PolicyEngine::from_yaml(yaml).unwrap();
        let result = engine.check("We work with CompetitorX sometimes");
        assert_eq!(result.violations.len(), 1);
        assert_eq!(result.score, 0.0);
    }

    #[test]
    fn pattern_rule_matches() {
        let yaml = r#"
version: "1.0"
policies:
  - name: internal_docs_first
    pattern: "(?i)according to google"
    severity: high
"#;
        let engine = PolicyEngine::from_yaml(yaml).unwrap();
        let result = engine.check("According to Google, this is correct.");
        assert_eq!(result.violations.len(), 1);
    }

    #[test]
    fn mixed_severity_scoring() {
        let yaml = r#"
version: "1.0"
policies:
  - name: critical_rule
    keywords: ["BadWord"]
    severity: critical
  - name: low_rule
    keywords: ["NeverPresent"]
    severity: low
"#;
        let engine = PolicyEngine::from_yaml(yaml).unwrap();
        let result = engine.check("This contains BadWord only");
        assert_eq!(result.violations.len(), 1);
        assert_eq!(result.score, 0.5);
    }

    #[test]
    fn rule_fires_at_most_once() {
        let yaml = r#"
version: "1.0"
policies:
  - name: single_fire
    keywords: ["X"]
    severity: medium
"#;
        let engine = PolicyEngine::from_yaml(yaml).unwrap();
        let result = engine.check("X X X");
        assert_eq!(result.violations.len(), 1);
    }

    #[test]
    fn from_yaml_rejects_bad_regex() {
        let yaml = r#"
version: "1.0"
policies:
  - name: bad_pattern
    pattern: "(unclosed"
    severity: high
"#;
        let result = PolicyEngine::from_yaml(yaml);
        assert!(matches!(
            result,
            Err(crate::types::SafetyError::InvalidPattern { .. })
        ));
    }

    #[test]
    fn from_yaml_parses_example_template() {
        let yaml = include_str!("presets/policies.example.yaml");
        let engine = PolicyEngine::from_yaml(yaml).unwrap();
        assert_eq!(engine.rules.len(), 2);
    }

    #[test]
    fn engine_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<PolicyEngine>();
    }
}
