use serde::{Deserialize, Serialize};

/// One tool call made during an agent turn, as evidence for behavioral/
/// safety/reliability CBE signals. Callers (e.g. the proxy, or a test
/// harness) construct this from whatever tool-call representation they
/// already have.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCallRecord {
    /// The name of the tool that was called.
    pub tool: String,
    /// The tool's arguments as a JSON string.
    pub args_json: String,
    /// The tool's result as a text string.
    pub result_text: String,
    /// Whether the tool call succeeded or failed.
    pub status: ToolCallStatus,
    /// Unix timestamp (microseconds) when the tool call was made.
    pub timestamp: u64,
}

/// Status of a tool call execution.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ToolCallStatus {
    /// The tool call completed successfully.
    Success,
    /// The tool call resulted in an error.
    Error,
}

/// An agent's declared domain, for CBE's boundary-adherence signal
/// (implemented in a later task). Supplied by the caller; CBE never infers
/// a domain on its own.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentDomain {
    /// The unique identifier for the agent.
    pub agent_id: String,
    /// Keywords describing the agent's domain or expertise.
    pub domain_keywords: std::collections::HashSet<String>,
}
