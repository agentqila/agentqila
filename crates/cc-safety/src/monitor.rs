//! Configurable monitoring policy — controls what CC does per source type.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// Policy for one source type (user_message, tool, llm_response, etc.)
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SourcePolicy {
    /// Whether to compress content from this source.
    #[serde(default = "default_true")]
    pub compress: bool,
    /// Minimum token count before compression kicks in.
    #[serde(default = "default_min_tokens")]
    pub min_tokens: u32,
    /// Whether to scan for PII.
    #[serde(default = "default_true")]
    pub scan_pii: bool,
    /// Whether to run guardrail checks.
    #[serde(default = "default_true")]
    pub guardrails: bool,
    /// Whether to store original/compressed content for debugging.
    #[serde(default)]
    pub log_content: bool,
    /// Whether to emit telemetry metrics.
    #[serde(default = "default_true")]
    pub log_metrics: bool,
}

fn default_true() -> bool {
    true
}
fn default_min_tokens() -> u32 {
    50
}

impl Default for SourcePolicy {
    fn default() -> Self {
        Self {
            compress: true,
            min_tokens: 50,
            scan_pii: true,
            guardrails: true,
            log_content: false,
            log_metrics: true,
        }
    }
}

/// Policy overrides for a specific span name/pattern.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SpanPolicy {
    /// Token budget limit for this span.
    #[serde(default = "default_budget")]
    pub budget_limit: u32,
    /// Max tool calls before alerting.
    #[serde(default = "default_max_tools")]
    pub max_tool_calls: u32,
    /// Whether to alert on PII detection.
    #[serde(default = "default_true")]
    pub alert_on_pii: bool,
    /// Override log_content for all sources in this span.
    #[serde(default)]
    pub log_content: Option<bool>,
}

fn default_budget() -> u32 {
    128000
}
fn default_max_tools() -> u32 {
    10
}

impl Default for SpanPolicy {
    fn default() -> Self {
        Self {
            budget_limit: 128000,
            max_tool_calls: 10,
            alert_on_pii: true,
            log_content: None,
        }
    }
}

/// Top-level monitoring configuration.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MonitorConfig {
    /// Per-source policies.
    #[serde(default)]
    pub sources: HashMap<String, SourcePolicy>,
    /// Per-span policies (span name → policy).
    #[serde(default)]
    pub spans: HashMap<String, SpanPolicy>,
}

impl Default for MonitorConfig {
    fn default() -> Self {
        let mut sources = HashMap::new();
        sources.insert(
            "user_message".to_string(),
            SourcePolicy {
                compress: false,
                min_tokens: 500,
                scan_pii: true,
                guardrails: true,
                log_content: false,
                log_metrics: true,
            },
        );
        sources.insert(
            "tool".to_string(),
            SourcePolicy {
                compress: true,
                min_tokens: 50,
                scan_pii: true,
                guardrails: true,
                log_content: true,
                log_metrics: true,
            },
        );
        sources.insert(
            "system_prompt".to_string(),
            SourcePolicy {
                compress: false,
                min_tokens: 2000,
                scan_pii: false,
                guardrails: false,
                log_content: false,
                log_metrics: true,
            },
        );
        sources.insert(
            "llm_response".to_string(),
            SourcePolicy {
                compress: false,
                min_tokens: 500,
                scan_pii: true,
                guardrails: true,
                log_content: true,
                log_metrics: true,
            },
        );
        sources.insert(
            "memory".to_string(),
            SourcePolicy {
                compress: true,
                min_tokens: 500,
                scan_pii: true,
                guardrails: false,
                log_content: false,
                log_metrics: true,
            },
        );
        sources.insert(
            "mcp".to_string(),
            SourcePolicy {
                compress: true,
                min_tokens: 50,
                scan_pii: true,
                guardrails: true,
                log_content: true,
                log_metrics: true,
            },
        );
        sources.insert(
            "rag".to_string(),
            SourcePolicy {
                compress: true,
                min_tokens: 50,
                scan_pii: true,
                guardrails: true,
                log_content: true,
                log_metrics: true,
            },
        );

        let mut spans = HashMap::new();
        spans.insert("default".to_string(), SpanPolicy::default());

        Self { sources, spans }
    }
}

impl MonitorConfig {
    /// Load from YAML string.
    pub fn from_yaml(yaml: &str) -> Result<Self, String> {
        serde_yaml::from_str(yaml).map_err(|e| e.to_string())
    }

    /// Load from YAML file.
    pub fn from_file(path: &str) -> Result<Self, String> {
        let content = std::fs::read_to_string(path)
            .map_err(|e| format!("cannot read {}: {}", path, e))?;
        Self::from_yaml(&content)
    }

    /// Get policy for a source type. Falls back to a permissive default.
    pub fn policy_for(&self, source: &str) -> SourcePolicy {
        self.sources.get(source).cloned().unwrap_or_default()
    }

    /// Get span policy. Falls back to "default" span, then SpanPolicy::default().
    pub fn span_policy(&self, span_name: &str) -> SpanPolicy {
        self.spans
            .get(span_name)
            .or_else(|| self.spans.get("default"))
            .cloned()
            .unwrap_or_default()
    }

    /// Check if compression should run for this source and token count.
    pub fn should_compress(&self, source: &str, token_count: u32) -> bool {
        let policy = self.policy_for(source);
        policy.compress && token_count >= policy.min_tokens
    }

    /// Check if PII scanning should run for this source.
    pub fn should_scan_pii(&self, source: &str) -> bool {
        self.policy_for(source).scan_pii
    }

    /// Check if guardrails should run for this source.
    pub fn should_run_guardrails(&self, source: &str) -> bool {
        self.policy_for(source).guardrails
    }

    /// Check if content should be logged for this source.
    pub fn should_log_content(&self, source: &str, span_name: Option<&str>) -> bool {
        // Span override takes precedence
        if let Some(name) = span_name {
            let sp = self.span_policy(name);
            if let Some(override_val) = sp.log_content {
                return override_val;
            }
        }
        self.policy_for(source).log_content
    }

    /// Check if metrics should be logged for this source.
    pub fn should_log_metrics(&self, source: &str) -> bool {
        self.policy_for(source).log_metrics
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_config_has_sources() {
        let config = MonitorConfig::default();
        assert!(config.sources.contains_key("tool"));
        assert!(config.sources.contains_key("user_message"));
        assert!(config.sources.contains_key("llm_response"));
    }

    #[test]
    fn user_message_not_compressed_by_default() {
        let config = MonitorConfig::default();
        assert!(!config.should_compress("user_message", 100));
        // compress=false, so never compressed regardless of token count
        assert!(!config.should_compress("user_message", 600));
    }

    #[test]
    fn tool_compressed_above_threshold() {
        let config = MonitorConfig::default();
        assert!(!config.should_compress("tool", 30)); // below min_tokens
        assert!(config.should_compress("tool", 100)); // above
    }

    #[test]
    fn system_prompt_no_guardrails() {
        let config = MonitorConfig::default();
        assert!(!config.should_run_guardrails("system_prompt"));
    }

    #[test]
    fn unknown_source_uses_permissive_default() {
        let config = MonitorConfig::default();
        let policy = config.policy_for("unknown_source");
        assert!(policy.compress);
        assert!(policy.scan_pii);
    }

    #[test]
    fn span_override_log_content() {
        let mut config = MonitorConfig::default();
        config.spans.insert(
            "debug-span".to_string(),
            SpanPolicy {
                log_content: Some(true),
                ..Default::default()
            },
        );
        // user_message normally doesn't log content
        assert!(!config.should_log_content("user_message", None));
        // but in debug-span, it does
        assert!(config.should_log_content("user_message", Some("debug-span")));
    }

    #[test]
    fn custom_yaml() {
        let yaml = r#"
sources:
  tool:
    compress: true
    min_tokens: 200
    scan_pii: false
    guardrails: true
    log_content: true
    log_metrics: true
spans:
  heavy-task:
    budget_limit: 200000
    max_tool_calls: 20
"#;
        let config = MonitorConfig::from_yaml(yaml).unwrap();
        assert_eq!(config.policy_for("tool").min_tokens, 200);
        assert!(!config.should_scan_pii("tool"));
        assert_eq!(config.span_policy("heavy-task").budget_limit, 200000);
    }

    #[test]
    fn config_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<MonitorConfig>();
    }
}
