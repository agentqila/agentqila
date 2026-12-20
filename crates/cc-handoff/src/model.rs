//! Data model for turns and file events.

use serde::Serialize;
use std::collections::BTreeMap;

/// A tool call made by an agent.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ToolCall {
    /// Tool call id.
    pub id: String,
    /// Tool name.
    pub name: String,
    /// Tool input arguments.
    pub input: serde_json::Value,
}

/// One conversational turn.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Turn {
    /// Agent name.
    pub agent: String,
    /// RFC3339 timestamp.
    pub time: String,
    /// Tool calls in this turn.
    pub calls: Vec<ToolCall>,
    /// Tool results keyed by tool_use_id.
    pub results: BTreeMap<String, String>,
    /// Whether this turn is from the assistant.
    pub assistant: bool,
}

/// File operation type.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Op {
    /// File was read.
    Read,
    /// File was written.
    Write,
    /// File was edited.
    Edit,
}

/// File kind.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    /// Document-like file.
    Document,
    /// Code file.
    Code,
}

/// A file event extracted from a turn.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct FileEvent {
    /// Agent name.
    pub agent: String,
    /// RFC3339 timestamp.
    pub time: String,
    /// Normalized file path.
    pub file: String,
    /// Operation.
    pub op: Op,
    /// File kind.
    pub kind: Kind,
    /// Content hash, when known.
    pub hash: Option<String>,
    /// True when inferred from a shell command.
    pub uncertain: bool,
    /// Estimated token count of the content.
    pub tokens: u32,
    /// True for temporary or scratch paths.
    pub temp: bool,
}
