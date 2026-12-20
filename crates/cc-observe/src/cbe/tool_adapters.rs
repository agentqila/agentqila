//! Tool-result adapters — per-tool-family normalizers.
//!
//! Extract structured evidence from raw tool output. Each adapter knows
//! how to parse its tool family's output format and extract the relevant
//! facts, discarding noise.

use serde::{Deserialize, Serialize};

/// A normalized fact extracted from tool output.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Evidence {
    /// The fact itself.
    pub fact: String,
    /// Confidence in this fact (0.0–1.0).
    pub confidence: f32,
    /// Where this fact came from.
    pub source: String,
}

/// Normalized tool result — structured evidence from raw output.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NormalizedResult {
    /// Tool status: "success", "failed", "partial", "timeout".
    pub status: String,
    /// Extracted relevant facts.
    pub evidence: Vec<Evidence>,
    /// Pointer to the full raw output.
    pub raw_ref: String,
    /// Token count of raw output.
    pub tokens_before: u32,
    /// Token count of normalized output.
    pub tokens_after: u32,
}

impl NormalizedResult {
    /// Render the normalized result as a compact string for the LLM.
    pub fn to_compact(&self) -> String {
        let mut lines = Vec::new();
        lines.push(format!("status: {}", self.status));
        for (i, e) in self.evidence.iter().enumerate() {
            lines.push(format!("  {}. {} (confidence: {:.0}%)", i + 1, e.fact, e.confidence * 100.0));
        }
        if !self.raw_ref.is_empty() {
            lines.push(format!("raw_ref: {}", self.raw_ref));
        }
        lines.join("\n")
    }
}

/// Trait for tool-result adapters.
pub trait ToolResultAdapter: Send + Sync {
    /// Which tool family this adapter handles (e.g., "search", "code_execution").
    fn tool_family(&self) -> &str;
    /// Whether this adapter can handle the given tool name.
    fn can_handle(&self, tool_name: &str) -> bool;
    /// Normalize the raw output into structured evidence.
    fn normalize(&self, raw: &str, tool_name: &str) -> NormalizedResult;
}

/// Adapter for search results (web_search, news_search).
pub struct SearchAdapter;

impl ToolResultAdapter for SearchAdapter {
    fn tool_family(&self) -> &str { "search" }

    fn can_handle(&self, tool_name: &str) -> bool {
        matches!(tool_name, "web_search" | "news_search" | "search")
    }

    fn normalize(&self, raw: &str, tool_name: &str) -> NormalizedResult {
        let lines: Vec<&str> = raw.lines().collect();
        let mut evidence = Vec::new();

        // Extract numbered results
        let mut current_title = String::new();
        for line in &lines {
            let trimmed = line.trim();
            // Title line: "1. **Title**" or "**Title**"
            if let Some(title) = extract_bold_text(trimmed) {
                current_title = title;
            }
            // URL line
            else if trimmed.starts_with("URL:") || trimmed.starts_with("http") {
                let url = trimmed.trim_start_matches("URL:").trim();
                if !current_title.is_empty() {
                    evidence.push(Evidence {
                        fact: format!("{} — {}", current_title, url),
                        confidence: 0.8,
                        source: tool_name.to_string(),
                    });
                    current_title.clear();
                }
            }
            // Content snippet
            else if trimmed.len() > 30 && !trimmed.starts_with("---")
                && current_title.is_empty() {
                    evidence.push(Evidence {
                        fact: trimmed.to_string(),
                        confidence: 0.6,
                        source: tool_name.to_string(),
                    });
                }
        }

        let compact = evidence.iter().map(|e| e.fact.len()).sum::<usize>();
        let status = if evidence.is_empty() { "no_results" } else { "success" };

        NormalizedResult {
            status: status.to_string(),
            evidence,
            raw_ref: format!("tool-result://{}", tool_name),
            tokens_before: raw.len() as u32 / 4,
            tokens_after: compact as u32 / 4,
        }
    }
}

/// Adapter for code execution results (run_python, run_code).
pub struct CodeExecutionAdapter;

impl ToolResultAdapter for CodeExecutionAdapter {
    fn tool_family(&self) -> &str { "code_execution" }

    fn can_handle(&self, tool_name: &str) -> bool {
        matches!(tool_name, "run_python" | "run_code" | "execute" | "eval")
    }

    fn normalize(&self, raw: &str, tool_name: &str) -> NormalizedResult {
        let trimmed = raw.trim();
        let mut evidence = Vec::new();

        // Detect success/failure
        let has_error = trimmed.contains("Error") || trimmed.contains("Traceback")
            || trimmed.contains("error:") || trimmed.contains("panic");
        let status = if has_error { "failed" } else { "success" };

        if has_error {
            // Extract error lines
            for line in trimmed.lines() {
                let l = line.trim();
                if l.contains("Error") || l.contains("error") || l.contains("Traceback") {
                    evidence.push(Evidence {
                        fact: l.to_string(),
                        confidence: 0.95,
                        source: tool_name.to_string(),
                    });
                }
            }
        } else {
            // Keep the output as evidence
            evidence.push(Evidence {
                fact: if trimmed.len() > 500 {
                    format!("{}... [truncated]", &trimmed[..500])
                } else {
                    trimmed.to_string()
                },
                confidence: 1.0,
                source: tool_name.to_string(),
            });
        }

        let after_tokens = evidence.iter().map(|e| e.fact.len()).sum::<usize>() as u32 / 4;

        NormalizedResult {
            status: status.to_string(),
            evidence,
            raw_ref: format!("tool-result://{}", tool_name),
            tokens_before: raw.len() as u32 / 4,
            tokens_after: after_tokens,
        }
    }
}

/// Adapter for API responses (JSON).
pub struct ApiAdapter;

impl ToolResultAdapter for ApiAdapter {
    fn tool_family(&self) -> &str { "api" }

    fn can_handle(&self, tool_name: &str) -> bool {
        tool_name.contains("api") || tool_name.contains("fetch")
    }

    fn normalize(&self, raw: &str, tool_name: &str) -> NormalizedResult {
        let trimmed = raw.trim();
        let mut evidence = Vec::new();

        // Try to parse as JSON
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(trimmed) {
            // Extract key fields
            if let Some(status) = val.get("status") {
                evidence.push(Evidence {
                    fact: format!("status: {}", status),
                    confidence: 1.0,
                    source: tool_name.to_string(),
                });
            }
            if let Some(error) = val.get("error") {
                evidence.push(Evidence {
                    fact: format!("error: {}", error),
                    confidence: 1.0,
                    source: tool_name.to_string(),
                });
            }
            if let Some(data) = val.get("data") {
                let data_str = serde_json::to_string(data).unwrap_or_default();
                evidence.push(Evidence {
                    fact: if data_str.len() > 500 { format!("{}...", &data_str[..500]) } else { data_str },
                    confidence: 0.9,
                    source: tool_name.to_string(),
                });
            }
            if let Some(message) = val.get("message") {
                evidence.push(Evidence {
                    fact: format!("message: {}", message),
                    confidence: 0.8,
                    source: tool_name.to_string(),
                });
            }
        } else {
            // Not JSON — treat as raw text
            evidence.push(Evidence {
                fact: if trimmed.len() > 500 { format!("{}...", &trimmed[..500]) } else { trimmed.to_string() },
                confidence: 0.7,
                source: tool_name.to_string(),
            });
        }

        let status = if evidence.iter().any(|e| e.fact.contains("error")) { "failed" } else { "success" };
        let after_tokens = evidence.iter().map(|e| e.fact.len()).sum::<usize>() as u32 / 4;

        NormalizedResult {
            status: status.to_string(),
            evidence,
            raw_ref: format!("tool-result://{}", tool_name),
            tokens_before: raw.len() as u32 / 4,
            tokens_after: after_tokens,
        }
    }
}

/// Registry of tool-result adapters.
#[derive(Default)]
pub struct AdapterRegistry {
    adapters: Vec<Box<dyn ToolResultAdapter>>,
}

impl AdapterRegistry {
    /// Create a registry with all built-in adapters.
    pub fn with_defaults() -> Self {
        let mut registry = Self::default();
        registry.register(Box::new(SearchAdapter));
        registry.register(Box::new(CodeExecutionAdapter));
        registry.register(Box::new(ApiAdapter));
        registry
    }

    /// Register a custom adapter.
    pub fn register(&mut self, adapter: Box<dyn ToolResultAdapter>) {
        self.adapters.push(adapter);
    }

    /// Normalize a tool result using the matching adapter.
    /// Falls back to a passthrough if no adapter matches.
    pub fn normalize(&self, raw: &str, tool_name: &str) -> NormalizedResult {
        for adapter in &self.adapters {
            if adapter.can_handle(tool_name) {
                return adapter.normalize(raw, tool_name);
            }
        }

        // Fallback: passthrough
        NormalizedResult {
            status: "unknown".to_string(),
            evidence: vec![Evidence {
                fact: if raw.len() > 1000 { format!("{}...", &raw[..1000]) } else { raw.to_string() },
                confidence: 0.5,
                source: tool_name.to_string(),
            }],
            raw_ref: format!("tool-result://{}", tool_name),
            tokens_before: raw.len() as u32 / 4,
            tokens_after: raw.len().min(1000) as u32 / 4,
        }
    }
}

// Helper
fn extract_bold_text(text: &str) -> Option<String> {
    if let Some(start) = text.find("**") {
        if let Some(end) = text[start + 2..].find("**") {
            return Some(text[start + 2..start + 2 + end].to_string());
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn search_adapter_extracts_results() {
        let raw = r#"1. **Python Documentation**
   Official Python docs and tutorials
   URL: https://docs.python.org

2. **Real Python**
   Learn Python with tutorials
   URL: https://realpython.com"#;

        let adapter = SearchAdapter;
        let result = adapter.normalize(raw, "web_search");
        assert_eq!(result.status, "success");
        assert!(!result.evidence.is_empty());
    }

    #[test]
    fn code_adapter_detects_success() {
        let adapter = CodeExecutionAdapter;
        let result = adapter.normalize("42\n", "run_python");
        assert_eq!(result.status, "success");
        assert_eq!(result.evidence[0].fact, "42");
    }

    #[test]
    fn code_adapter_detects_error() {
        let adapter = CodeExecutionAdapter;
        let result = adapter.normalize("Traceback (most recent call last):\n  NameError: name 'x' is not defined", "run_python");
        assert_eq!(result.status, "failed");
        assert!(result.evidence.iter().any(|e| e.fact.contains("Error")));
    }

    #[test]
    fn api_adapter_parses_json() {
        let raw = r#"{"status": "ok", "data": {"count": 42}, "message": "success"}"#;
        let adapter = ApiAdapter;
        let result = adapter.normalize(raw, "api_call");
        assert_eq!(result.status, "success");
        assert!(result.evidence.iter().any(|e| e.fact.contains("status")));
    }

    #[test]
    fn registry_selects_correct_adapter() {
        let registry = AdapterRegistry::with_defaults();

        let search_result = registry.normalize("**Title**\nURL: http://example.com", "web_search");
        assert_eq!(search_result.status, "success");

        let code_result = registry.normalize("42", "run_python");
        assert_eq!(code_result.status, "success");
    }

    #[test]
    fn registry_fallback_for_unknown_tool() {
        let registry = AdapterRegistry::with_defaults();
        let result = registry.normalize("some output", "unknown_tool");
        assert_eq!(result.status, "unknown");
    }

    #[test]
    fn normalized_result_compact() {
        let result = NormalizedResult {
            status: "success".to_string(),
            evidence: vec![
                Evidence { fact: "Python 3.12 released".to_string(), confidence: 0.9, source: "web_search".to_string() },
            ],
            raw_ref: "tool-result://web_search".to_string(),
            tokens_before: 100,
            tokens_after: 20,
        };
        let compact = result.to_compact();
        assert!(compact.contains("success"));
        assert!(compact.contains("Python 3.12"));
    }
}
