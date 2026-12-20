//! What the host tells the debugger about one request, and the per-session counters the debugger keeps. Both feed
//! the conditions of breakpoints through [`Facts`], a `cc_rules::MetricSource`.
use cc_rules::{MetricSource, Prices};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// One model request about to leave for the provider, as the host read it. Ids, sizes and names only; the request
/// text never crosses (except `content`, which the host sets only when the content-capture setting is on).
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct RequestFacts {
    /// The request's run.
    pub run_id: String,
    /// The session key: the root run of the run.
    pub session: String,
    /// The agent: subagent type or agent id (empty for the main agent).
    pub agent: String,
    /// The model the request is for.
    pub model: String,
    /// The client (`claude_code`, ...).
    pub client: String,
    /// The turn number of the request in its run.
    pub turn: i64,
    /// Bytes of the request as the client sent it.
    pub bytes_original: i64,
    /// Bytes of the request as it will be sent upstream (after compression and edits).
    pub bytes_sent: i64,
    /// Tool definitions in the request.
    pub tools_count: i64,
    /// `max_tokens` of the request (0: not set).
    pub max_tokens: i64,
    /// The request comes from a subagent.
    pub is_subagent: bool,
    /// The name of the tool whose result this request carries back to the model (empty: none).
    pub tool_name: String,
    /// Tool results carried by the request.
    pub tool_results: i64,
    /// The guard's verdict on the request: `ok` or `warn` (a block never reaches the debugger).
    pub guard_verdict: String,
    /// Ids of the guard rules that fired on the request.
    pub guard_rules: Vec<String>,
    /// A short hash of the sent body (the host hashes; never the body).
    pub body_hash: String,
    /// Recorded text of the request; the host sets it only when the existing content-capture setting is on.
    pub content: Option<String>,
}

impl RequestFacts {
    /// Estimated input tokens: sent bytes / 4, as the guard's pre-request estimate.
    pub fn input_tokens_est(&self) -> i64 {
        self.bytes_sent.max(0) / 4
    }

    /// Estimated input cost in USD from the price table.
    pub fn est_cost_usd(&self, prices: &Prices) -> f64 {
        self.input_tokens_est() as f64 * prices.get(&self.model).input / 1e6
    }
}

/// How a session is being driven.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// Held only at a matching break.
    #[default]
    Running,
    /// The next request is held, whatever the breaks say.
    Stepping,
    /// Every request is refused until cleared.
    Stopped,
}

/// What the debugger knows about one session.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct SessionState {
    /// How it is driven.
    pub mode: Mode,
    /// Requests that left (or were released) for the provider.
    pub requests: i64,
    /// The highest turn seen.
    pub turns: i64,
    /// Sum of the estimated cost of the requests that left.
    pub cost_usd: f64,
    /// The run's owner (principal id), as the host last said.
    pub owner: String,
    /// The workspace the session belongs to.
    pub workspace: String,
    /// The namespace the run is assigned to (empty: unassigned or unknown).
    pub namespace: String,
    /// The last run seen in the session.
    pub run_id: String,
}

/// The metric source a breakpoint condition is evaluated on.
pub struct Facts<'a> {
    /// The request.
    pub req: &'a RequestFacts,
    /// Its session.
    pub session: &'a SessionState,
    /// Prices for the cost estimate.
    pub prices: &'a Prices,
}

/// The metrics a breakpoint condition may read.
pub const METRICS: [&str; 13] = [
    "request.model",
    "request.input_tokens_est",
    "request.est_cost_usd",
    "request.max_tokens",
    "request.tools_count",
    "request.is_subagent",
    "request.client",
    "tool.name",
    "session.cost_usd",
    "session.requests",
    "session.turns",
    "debug.guard_verdict",
    "debug.tool_results",
];

impl MetricSource for Facts<'_> {
    fn get(&self, metric: &str) -> Option<Value> {
        let r = self.req;
        Some(match metric {
            "request.model" => json!(r.model),
            "request.input_tokens_est" => json!(r.input_tokens_est()),
            "request.est_cost_usd" => json!(r.est_cost_usd(self.prices)),
            "request.max_tokens" => json!(r.max_tokens),
            "request.tools_count" => json!(r.tools_count),
            "request.is_subagent" => json!(r.is_subagent),
            "request.client" => json!(r.client),
            // tool.name is known only on a request that carries a tool result back
            "tool.name" if !r.tool_name.is_empty() => json!(r.tool_name),
            // the request being checked counts: turn N breaks on the Nth turn, not the one after
            "session.cost_usd" => json!(self.session.cost_usd + r.est_cost_usd(self.prices)),
            "session.requests" => json!(self.session.requests + 1),
            "session.turns" => json!(self.session.turns.max(r.turn)),
            "debug.guard_verdict" => json!(if r.guard_verdict.is_empty() { "ok" } else { r.guard_verdict.as_str() }),
            "debug.tool_results" => json!(r.tool_results),
            _ => return None,
        })
    }
}
