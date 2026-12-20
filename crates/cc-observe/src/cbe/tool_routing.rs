//! Tool capability routing — select relevant tools per request.
//!
//! Instead of sending every tool definition to the LLM, maintain a compact
//! capability index and select only relevant tools. Uses BM25-style scoring
//! on tool purposes and tags.

use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// Risk level of a tool operation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ToolRisk {
    /// Read-only operation — safe to run automatically.
    Read,
    /// Local write operation.
    Write,
    /// Write to external system (API, database).
    ExternalWrite,
    /// Destructive operation (delete, drop, kill).
    Destructive,
}

/// Compact entry in the tool capability index.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolEntry {
    /// Unique tool identifier (e.g., "github.search_code").
    pub id: String,
    /// Short description of what the tool does.
    pub purpose: String,
    /// Searchable tags.
    pub tags: Vec<String>,
    /// Risk classification.
    pub risk: ToolRisk,
    /// Token cost of the full schema.
    pub schema_tokens: u32,
}

/// Compact tool capability index for routing.
///
/// Maintains a searchable index of all available tools. Given a user query,
/// selects the most relevant tools using keyword scoring. Only the selected
/// tools' full schemas are sent to the LLM.
#[derive(Debug, Clone, Default)]
pub struct ToolIndex {
    /// All registered tools.
    entries: Vec<ToolEntry>,
}

impl ToolIndex {
    /// Create a new empty tool index.
    pub fn new() -> Self {
        Self { entries: Vec::new() }
    }

    /// Register a tool in the index.
    pub fn register(&mut self, entry: ToolEntry) {
        self.entries.push(entry);
    }

    /// Build an index from OpenAI-format tool definitions.
    pub fn from_openai_tools(tools: &[serde_json::Value]) -> Self {
        let mut index = Self::new();
        for tool in tools {
            if let Some(func) = tool.get("function") {
                let name = func.get("name").and_then(|v| v.as_str()).unwrap_or("");
                let desc = func.get("description").and_then(|v| v.as_str()).unwrap_or("");

                // Extract tags from description keywords
                let tags: Vec<String> = desc.split_whitespace()
                    .filter(|w| w.len() > 3)
                    .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
                    .filter(|w| !w.is_empty())
                    .collect::<HashSet<_>>()
                    .into_iter()
                    .collect();

                // Estimate schema tokens
                let schema_str = serde_json::to_string(tool).unwrap_or_default();
                let schema_tokens = schema_str.len() as u32 / 4;

                // Detect risk from description
                let desc_lower = desc.to_lowercase();
                let risk = if desc_lower.contains("delete") || desc_lower.contains("drop") || desc_lower.contains("destroy") {
                    ToolRisk::Destructive
                } else if desc_lower.contains("create") || desc_lower.contains("write") || desc_lower.contains("update") || desc_lower.contains("execute") {
                    ToolRisk::Write
                } else {
                    ToolRisk::Read
                };

                index.register(ToolEntry {
                    id: name.to_string(),
                    purpose: desc.to_string(),
                    tags,
                    risk,
                    schema_tokens,
                });
            }
        }
        index
    }

    /// Select the most relevant tools for a given query.
    ///
    /// Scores each tool's purpose and tags against the query keywords.
    /// Returns the top `max_tools` entries sorted by relevance.
    pub fn select(&self, query: &str, max_tools: usize) -> Vec<&ToolEntry> {
        if self.entries.is_empty() || query.is_empty() {
            return self.entries.iter().collect();
        }

        let query_terms: Vec<String> = query.split_whitespace()
            .filter(|w| w.len() > 2)
            .map(|w| w.to_lowercase())
            .collect();

        let mut scored: Vec<(f32, &ToolEntry)> = self.entries.iter()
            .map(|entry| {
                let mut score: f32 = 0.0;
                let purpose_lower = entry.purpose.to_lowercase();

                for qt in &query_terms {
                    // Purpose match
                    if purpose_lower.contains(qt) {
                        score += 2.0;
                    }
                    // Tag match
                    for tag in &entry.tags {
                        if tag.contains(qt) || qt.contains(tag) {
                            score += 1.5;
                        }
                    }
                    // ID match
                    if entry.id.to_lowercase().contains(qt) {
                        score += 3.0;
                    }
                }

                (score, entry)
            })
            .collect();

        // Sort by score descending
        scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));

        // Return top N, but always include tools that scored > 0
        scored.into_iter()
            .filter(|(score, _)| *score > 0.0)
            .take(max_tools)
            .map(|(_, entry)| entry)
            .collect()
    }

    /// Calculate token savings from selecting a subset of tools.
    pub fn token_savings(&self, selected: &[&ToolEntry]) -> u32 {
        let total: u32 = self.entries.iter().map(|e| e.schema_tokens).sum();
        let selected_total: u32 = selected.iter().map(|e| e.schema_tokens).sum();
        total.saturating_sub(selected_total)
    }

    /// Get all entries in the index.
    pub fn entries(&self) -> &[ToolEntry] {
        &self.entries
    }

    /// Number of tools in the index.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Whether the index is empty.
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_index() -> ToolIndex {
        let mut index = ToolIndex::new();
        index.register(ToolEntry {
            id: "web_search".to_string(),
            purpose: "Search the web for current information".to_string(),
            tags: vec!["web".to_string(), "search".to_string(), "internet".to_string()],
            risk: ToolRisk::Read,
            schema_tokens: 50,
        });
        index.register(ToolEntry {
            id: "run_python".to_string(),
            purpose: "Execute Python code and return output".to_string(),
            tags: vec!["python".to_string(), "code".to_string(), "execute".to_string()],
            risk: ToolRisk::Write,
            schema_tokens: 40,
        });
        index.register(ToolEntry {
            id: "analyze_codebase".to_string(),
            purpose: "Analyze the loaded codebase for code questions".to_string(),
            tags: vec!["code".to_string(), "analyze".to_string(), "codebase".to_string()],
            risk: ToolRisk::Read,
            schema_tokens: 45,
        });
        index.register(ToolEntry {
            id: "create_jira_ticket".to_string(),
            purpose: "Create a new Jira ticket for issue tracking".to_string(),
            tags: vec!["jira".to_string(), "ticket".to_string(), "issue".to_string()],
            risk: ToolRisk::ExternalWrite,
            schema_tokens: 80,
        });
        index.register(ToolEntry {
            id: "delete_database".to_string(),
            purpose: "Delete a database table permanently".to_string(),
            tags: vec!["database".to_string(), "delete".to_string(), "destructive".to_string()],
            risk: ToolRisk::Destructive,
            schema_tokens: 60,
        });
        index
    }

    #[test]
    fn select_relevant_tools() {
        let index = make_index();
        let selected = index.select("search the web for Python docs", 3);
        let ids: Vec<&str> = selected.iter().map(|e| e.id.as_str()).collect();
        assert!(ids.contains(&"web_search"), "should select web_search, got {:?}", ids);
    }

    #[test]
    fn code_query_selects_code_tools() {
        let index = make_index();
        let selected = index.select("analyze the code for bugs", 3);
        let ids: Vec<&str> = selected.iter().map(|e| e.id.as_str()).collect();
        assert!(ids.contains(&"analyze_codebase"), "should select analyze_codebase, got {:?}", ids);
        assert!(!ids.contains(&"create_jira_ticket"), "should NOT select jira, got {:?}", ids);
    }

    #[test]
    fn irrelevant_tools_excluded() {
        let index = make_index();
        let selected = index.select("search the web", 3);
        let ids: Vec<&str> = selected.iter().map(|e| e.id.as_str()).collect();
        assert!(!ids.contains(&"delete_database"), "destructive tool should not be selected for search");
    }

    #[test]
    fn token_savings_calculated() {
        let index = make_index();
        let selected = index.select("search the web", 3);
        let savings = index.token_savings(&selected);
        assert!(savings > 0, "should save tokens by excluding irrelevant tools");
    }

    #[test]
    fn empty_query_returns_all() {
        let index = make_index();
        let selected = index.select("", 10);
        assert_eq!(selected.len(), 5);
    }

    #[test]
    fn from_openai_tools() {
        let tools = vec![
            serde_json::json!({
                "type": "function",
                "function": {
                    "name": "web_search",
                    "description": "Search the web for information",
                    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}
                }
            }),
        ];
        let index = ToolIndex::from_openai_tools(&tools);
        assert_eq!(index.len(), 1);
        assert_eq!(index.entries()[0].id, "web_search");
    }
}
