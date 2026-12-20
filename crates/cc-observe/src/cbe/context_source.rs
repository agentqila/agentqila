//! Context source identification — where content came from.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// Describes where a piece of context originated.
///
/// Open-ended — callers define their own kinds and providers.
/// Metadata carries region, consent, timestamps, and other policy-relevant tags.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ContextSource {
    /// What kind of source: "rag", "database", "api", "document",
    /// "mcp", "web", "codebase", "user", "assistant", "tool_result".
    pub kind: String,
    /// Caller-defined identifier: "vector-store-prod", "jira-api",
    /// "customer-db", "web_search".
    pub provider: String,
    /// Optional metadata — region, consent flags, timestamps, etc.
    pub metadata: HashMap<String, String>,
}

impl ContextSource {
    /// Create a new context source.
    pub fn new(kind: &str, provider: &str) -> Self {
        Self {
            kind: kind.to_string(),
            provider: provider.to_string(),
            metadata: HashMap::new(),
        }
    }

    /// Create a source with metadata.
    pub fn with_metadata(kind: &str, provider: &str, metadata: HashMap<String, String>) -> Self {
        Self {
            kind: kind.to_string(),
            provider: provider.to_string(),
            metadata,
        }
    }

    /// Create a system/codebase source.
    pub fn system(provider: &str) -> Self {
        Self::new("system", provider)
    }

    /// Create a user message source.
    pub fn user() -> Self {
        Self::new("user", "user")
    }

    /// Create an assistant response source.
    pub fn assistant(agent_id: &str) -> Self {
        Self::new("assistant", agent_id)
    }

    /// Create a tool result source.
    pub fn tool_result(tool_name: &str) -> Self {
        Self::new("tool_result", tool_name)
    }

    /// Create a web/search source.
    pub fn web(query: &str) -> Self {
        Self::new("web", query)
    }

    /// Create a RAG/document source.
    pub fn rag(collection: &str) -> Self {
        Self::new("rag", collection)
    }
}

/// Trace context for a single compilation call.
///
/// Flows into every `compile()` call and attaches to manifests, eval results,
/// and telemetry. Enables tracing at every level: session → turn → step → tool call.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct TraceContext {
    /// Conversation/session identifier.
    pub session_id: String,
    /// Turn number within the session (0-indexed).
    pub turn: u32,
    /// Step number within the turn (for multi-step tool loops).
    pub step: u32,
    /// Agent identifier.
    pub agent_id: String,
    /// Where this content came from.
    pub source: ContextSource,
    /// Parent trace ID for nested traces (e.g., tool call within a turn).
    pub parent_id: Option<String>,
}

impl TraceContext {
    /// Create a new trace context.
    pub fn new(session_id: &str, turn: u32, agent_id: &str, source: ContextSource) -> Self {
        Self {
            session_id: session_id.to_string(),
            turn,
            step: 0,
            agent_id: agent_id.to_string(),
            source,
            parent_id: None,
        }
    }

    /// Create a child trace for a nested operation (e.g., tool call).
    pub fn child(&self, step: u32, source: ContextSource) -> Self {
        Self {
            session_id: self.session_id.clone(),
            turn: self.turn,
            step,
            agent_id: self.agent_id.clone(),
            source,
            parent_id: Some(format!("{}-t{}-s{}", self.session_id, self.turn, self.step)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn context_source_constructors() {
        let s = ContextSource::system("codebase");
        assert_eq!(s.kind, "system");
        assert_eq!(s.provider, "codebase");

        let t = ContextSource::tool_result("web_search");
        assert_eq!(t.kind, "tool_result");
        assert_eq!(t.provider, "web_search");
    }

    #[test]
    fn trace_context_default() {
        let tc = TraceContext::default();
        assert_eq!(tc.session_id, "");
        assert_eq!(tc.turn, 0);
        assert_eq!(tc.step, 0);
        assert!(tc.parent_id.is_none());
    }

    #[test]
    fn trace_context_child() {
        let parent = TraceContext::new("sess-1", 3, "code-agent", ContextSource::user());
        let child = parent.child(1, ContextSource::tool_result("web_search"));
        assert_eq!(child.session_id, "sess-1");
        assert_eq!(child.turn, 3);
        assert_eq!(child.step, 1);
        assert!(child.parent_id.is_some());
        assert_eq!(child.source.kind, "tool_result");
    }
}
