//! Hot list: runtime-configurable patterns for PII, secrets, and compliance rules.

use serde::{Deserialize, Serialize};
use crate::types::SafetyError;

/// A pattern entry in the hot list.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PatternEntry {
    /// Rule name.
    pub name: String,
    /// Regex pattern.
    pub pattern: String,
}

/// A block/flag rule entry.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RuleEntry {
    /// Rule name.
    pub name: String,
    /// Optional regex pattern.
    #[serde(default)]
    pub pattern: Option<String>,
    /// Optional keyword list.
    #[serde(default)]
    pub keywords: Vec<String>,
}

/// Runtime-configurable hot list for content safety rules.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct HotList {
    /// Custom PII detection patterns.
    #[serde(default)]
    pub pii: Vec<PatternEntry>,
    /// Custom secret detection patterns.
    #[serde(default)]
    pub secrets: Vec<PatternEntry>,
    /// Block rules (refuse to compile).
    #[serde(default)]
    pub block: Vec<RuleEntry>,
    /// Flag rules (warn but allow).
    #[serde(default)]
    pub flag: Vec<RuleEntry>,
}

impl HotList {
    /// Parse a hot list from YAML.
    pub fn from_yaml(yaml: &str) -> Result<Self, SafetyError> {
        serde_yaml::from_str(yaml).map_err(|e| SafetyError::YamlError(e.to_string()))
    }

    /// Load a hot list from a YAML file.
    pub fn from_file(path: &str) -> Result<Self, SafetyError> {
        let content = std::fs::read_to_string(path)
            .map_err(|e| SafetyError::YamlError(format!("cannot read {}: {}", path, e)))?;
        Self::from_yaml(&content)
    }

    /// Add a custom PII detection pattern.
    pub fn add_pii(&mut self, name: &str, pattern: &str) {
        self.pii.push(PatternEntry {
            name: name.to_string(),
            pattern: pattern.to_string(),
        });
    }

    /// Add a custom secret detection pattern.
    pub fn add_secret(&mut self, name: &str, pattern: &str) {
        self.secrets.push(PatternEntry {
            name: name.to_string(),
            pattern: pattern.to_string(),
        });
    }

    /// Add a block rule (pattern or keywords).
    pub fn add_block(&mut self, name: &str, pattern: Option<&str>, keywords: Vec<String>) {
        self.block.push(RuleEntry {
            name: name.to_string(),
            pattern: pattern.map(String::from),
            keywords,
        });
    }

    /// Add a flag rule (pattern or keywords).
    pub fn add_flag(&mut self, name: &str, pattern: Option<&str>, keywords: Vec<String>) {
        self.flag.push(RuleEntry {
            name: name.to_string(),
            pattern: pattern.map(String::from),
            keywords,
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scanner::SafetyScanner;

    #[test]
    fn default_hotlist_is_empty() {
        let hl = HotList::default();
        assert!(hl.pii.is_empty());
        assert!(hl.secrets.is_empty());
        assert!(hl.block.is_empty());
        assert!(hl.flag.is_empty());
    }

    #[test]
    fn add_pii_pattern() {
        let mut hl = HotList::default();
        hl.add_pii("employee_id", r"EMP-\d{6}");
        assert_eq!(hl.pii.len(), 1);
        assert_eq!(hl.pii[0].name, "employee_id");

        let scanner = SafetyScanner::with_hotlist(hl).unwrap();
        let result = scanner.scan("Employee EMP-123456 joined");
        assert!(result.pii.iter().any(|p| p.pii_type == "employee_id"));
    }

    #[test]
    fn add_block_keywords() {
        let mut hl = HotList::default();
        hl.add_block("classified", None, vec!["top_secret".to_string()]);

        let scanner = SafetyScanner::with_hotlist(hl).unwrap();
        let result = scanner.scan("This is top_secret material");
        assert!(result.is_blocked());
    }

    #[test]
    fn add_flag_keywords() {
        let mut hl = HotList::default();
        hl.add_flag("sensitive", None, vec!["project_titan".to_string()]);

        let scanner = SafetyScanner::with_hotlist(hl).unwrap();
        let result = scanner.scan("Working on project_titan next quarter");
        assert_eq!(result.flags.len(), 1);
        assert!(!result.is_blocked());
    }

    #[test]
    fn parse_yaml() {
        let yaml = r#"
pii:
  - name: employee_id
    pattern: "EMP-\\d{6}"
secrets:
  - name: internal_token
    pattern: "int-tok-[a-f0-9]{32}"
block:
  - name: classified
    keywords: ["top_secret"]
flag:
  - name: sensitive
    keywords: ["project_titan"]
"#;
        let hl = HotList::from_yaml(yaml).unwrap();
        assert_eq!(hl.pii.len(), 1);
        assert_eq!(hl.secrets.len(), 1);
        assert_eq!(hl.block.len(), 1);
        assert_eq!(hl.flag.len(), 1);
    }

    #[test]
    fn yaml_with_invalid_regex_returns_error() {
        let yaml = r#"
pii:
  - name: bad_pattern
    pattern: "[invalid"
"#;
        let hl = HotList::from_yaml(yaml).unwrap();
        // Pattern compiles lazily in SafetyScanner::with_hotlist
        let result = SafetyScanner::with_hotlist(hl);
        assert!(result.is_err());
    }

    #[test]
    fn hotlist_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<HotList>();
    }
}
