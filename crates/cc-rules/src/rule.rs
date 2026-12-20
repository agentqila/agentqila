//! Rule types and their JSON shape.
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Whether a rule acts or only records what it would do.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// Actions are carried out.
    #[default]
    Enforce,
    /// Firings are recorded, nothing is done.
    Shadow,
}

/// The event a rule runs on.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Trigger {
    /// Before a request is forwarded.
    BeforeRequest,
    /// After a response (usage known).
    AfterResponse,
    /// A streamed tool_use.
    ToolCall,
    /// A tool result.
    ToolResult,
    /// Every 30 seconds.
    Tick,
}

impl Trigger {
    /// All triggers.
    pub const ALL: [Trigger; 5] = [
        Trigger::BeforeRequest,
        Trigger::AfterResponse,
        Trigger::ToolCall,
        Trigger::ToolResult,
        Trigger::Tick,
    ];
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Trigger::BeforeRequest => "before_request",
            Trigger::AfterResponse => "after_response",
            Trigger::ToolCall => "tool_call",
            Trigger::ToolResult => "tool_result",
            Trigger::Tick => "tick",
        }
    }
}

/// The scope instance a rule's cooldown/once is tracked against.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Scope {
    /// One request.
    Request,
    /// One subagent run.
    Subagent,
    /// A root run including subagents.
    #[default]
    Session,
    /// A calendar day.
    Day,
    /// Everything.
    Global,
}

impl Scope {
    /// All scopes.
    pub const ALL: [Scope; 5] = [Scope::Request, Scope::Subagent, Scope::Session, Scope::Day, Scope::Global];
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Scope::Request => "request",
            Scope::Subagent => "subagent",
            Scope::Session => "session",
            Scope::Day => "day",
            Scope::Global => "global",
        }
    }
}

/// Restricts which events a rule looks at; empty lists match everything.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Filters {
    /// Client names.
    pub client: Vec<String>,
    /// Model names.
    pub model: Vec<String>,
    /// Subagent types.
    pub subagent_type: Vec<String>,
}

/// Comparison operator of a leaf condition.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Op {
    /// `>`
    #[serde(rename = ">")]
    Gt,
    /// `>=`
    #[serde(rename = ">=")]
    Ge,
    /// `<`
    #[serde(rename = "<")]
    Lt,
    /// `<=`
    #[serde(rename = "<=")]
    Le,
    /// `==`
    #[serde(rename = "==")]
    Eq,
    /// `!=`
    #[serde(rename = "!=")]
    Ne,
    /// membership in an array
    #[serde(rename = "in")]
    In,
    /// string prefix
    #[serde(rename = "starts_with")]
    StartsWith,
    /// substring
    #[serde(rename = "contains")]
    Contains,
    /// regular expression
    #[serde(rename = "matches")]
    Matches,
}

/// Every operator name.
pub const OP_NAMES: [&str; 10] = [">", ">=", "<", "<=", "==", "!=", "in", "starts_with", "contains", "matches"];

impl Op {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Op::Gt => ">",
            Op::Ge => ">=",
            Op::Lt => "<",
            Op::Le => "<=",
            Op::Eq => "==",
            Op::Ne => "!=",
            Op::In => "in",
            Op::StartsWith => "starts_with",
            Op::Contains => "contains",
            Op::Matches => "matches",
        }
    }
}

/// A compiled regular expression kept next to its leaf condition.
#[derive(Debug, Clone)]
pub struct Re(pub regex::Regex);

impl PartialEq for Re {
    fn eq(&self, other: &Self) -> bool {
        self.0.as_str() == other.0.as_str()
    }
}

/// A condition tree.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum Cond {
    /// All children hold.
    All {
        /// Children.
        all: Vec<Cond>,
    },
    /// At least one child holds.
    Any {
        /// Children.
        any: Vec<Cond>,
    },
    /// The child does not hold.
    Not {
        /// Child.
        not: Box<Cond>,
    },
    /// `metric op value`.
    Leaf {
        /// Metric name from the catalogue.
        metric: String,
        /// Operator.
        op: Op,
        /// Comparison value.
        value: Value,
        /// Regex compiled at load for `matches`.
        #[serde(skip)]
        re: Option<Re>,
    },
}

impl Cond {
    /// Builds a leaf (regexes are compiled by `validate::load`).
    pub fn leaf(metric: &str, op: Op, value: Value) -> Cond {
        Cond::Leaf { metric: metric.to_string(), op, value, re: None }
    }
}

/// What a throttle rule does once its wait budget is spent.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Over {
    /// Warn and let the request through.
    #[default]
    Warn,
    /// Block the request.
    Block,
}

fn default_wait() -> u32 {
    10
}

/// An action; the JSON shape is `{"action": "<name>", ...params}`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    /// Show a warning.
    Warn {
        /// Custom text.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        message: Option<String>,
    },
    /// Reject the request.
    Block {
        /// Custom text.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        message: Option<String>,
    },
    /// Block and persist a stop for the session.
    StopSession {
        /// Note stored with the stop.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        note: Option<String>,
    },
    /// Replace the request's model.
    SwitchModel {
        /// Target model.
        to: String,
    },
    /// Lower `max_tokens`.
    CapMaxTokens {
        /// Ceiling.
        max: u32,
    },
    /// Set the effort field.
    SetEffort {
        /// Effort value.
        effort: String,
    },
    /// Turn extended thinking off.
    DisableThinking {},
    /// Ask the host to compress harder.
    CompressMore {
        /// Compression level 1-3.
        level: u8,
    },
    /// Append a note to the last user message.
    AddNote {
        /// Note text, at most 500 characters.
        text: String,
    },
    /// Send a notification through a channel.
    Notify {
        /// Channel id.
        channel: String,
        /// Message template.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        template: Option<String>,
    },
    /// Wait before forwarding.
    Delay {
        /// Seconds, at most 60.
        seconds: u32,
    },
    /// Limit requests per minute.
    RateLimit {
        /// Allowed requests per minute.
        per_min: u32,
        /// Longest wait in seconds.
        #[serde(default = "default_wait")]
        max_wait_s: u32,
        /// What happens past the wait budget.
        #[serde(default)]
        over: Over,
    },
    /// Limit in-flight subagent requests.
    MaxConcurrentSubagents {
        /// Allowed in-flight requests.
        n: u32,
        /// Longest wait in seconds.
        #[serde(default = "default_wait")]
        max_wait_s: u32,
        /// What happens past the wait budget.
        #[serde(default)]
        over: Over,
    },
    /// Tag the run.
    Tag {
        /// Tag text.
        label: String,
    },
    /// Add a note to the run's advisor tab.
    AdvisorNote {
        /// Note text.
        text: String,
    },
    /// Write the firing with matched values.
    Audit {},
    /// Replace the matched text with `[moderated: <category>]` (content moderation rules only).
    Redact {},
}

/// Every action name, in catalogue order.
pub const ACTION_NAMES: [&str; 17] = [
    "warn",
    "block",
    "stop_session",
    "switch_model",
    "cap_max_tokens",
    "set_effort",
    "disable_thinking",
    "compress_more",
    "add_note",
    "notify",
    "delay",
    "rate_limit",
    "max_concurrent_subagents",
    "tag",
    "advisor_note",
    "audit",
    "redact",
];

impl Action {
    /// The JSON name of the action.
    pub fn name(&self) -> &'static str {
        match self {
            Action::Warn { .. } => "warn",
            Action::Block { .. } => "block",
            Action::StopSession { .. } => "stop_session",
            Action::SwitchModel { .. } => "switch_model",
            Action::CapMaxTokens { .. } => "cap_max_tokens",
            Action::SetEffort { .. } => "set_effort",
            Action::DisableThinking {} => "disable_thinking",
            Action::CompressMore { .. } => "compress_more",
            Action::AddNote { .. } => "add_note",
            Action::Notify { .. } => "notify",
            Action::Delay { .. } => "delay",
            Action::RateLimit { .. } => "rate_limit",
            Action::MaxConcurrentSubagents { .. } => "max_concurrent_subagents",
            Action::Tag { .. } => "tag",
            Action::AdvisorNote { .. } => "advisor_note",
            Action::Audit {} => "audit",
            Action::Redact {} => "redact",
        }
    }
    /// True for actions that change the request (only valid on `before_request`).
    pub fn changes_request(&self) -> bool {
        matches!(
            self,
            Action::SwitchModel { .. }
                | Action::CapMaxTokens { .. }
                | Action::SetEffort { .. }
                | Action::DisableThinking {}
                | Action::CompressMore { .. }
                | Action::AddNote { .. }
        )
    }
    /// True for throttle actions (only valid on `before_request`).
    pub fn is_throttle(&self) -> bool {
        matches!(self, Action::Delay { .. } | Action::RateLimit { .. } | Action::MaxConcurrentSubagents { .. })
    }
    /// True for actions that stop the request.
    pub fn is_block(&self) -> bool {
        matches!(self, Action::Block { .. } | Action::StopSession { .. })
    }
    /// The parameters as a JSON object (the action name removed).
    pub fn params(&self) -> Value {
        let mut v = serde_json::to_value(self).unwrap_or(Value::Null);
        if let Some(o) = v.as_object_mut() {
            o.remove("action");
        }
        v
    }
}

fn yes() -> bool {
    true
}
fn prio() -> i32 {
    100
}
fn one() -> u32 {
    1
}

/// A guard rule.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    /// Unique id; `builtin.*` ids are built-in rules.
    pub id: String,
    /// Display name.
    #[serde(default)]
    pub name: String,
    /// Disabled rules are never evaluated.
    #[serde(default = "yes")]
    pub enabled: bool,
    /// Enforce or shadow.
    #[serde(default)]
    pub mode: Mode,
    /// Trigger event.
    pub on: Trigger,
    /// Scope of cooldown/once bookkeeping.
    #[serde(default)]
    pub scope: Scope,
    /// Event filters.
    #[serde(default)]
    pub filters: Filters,
    /// Condition.
    pub when: Cond,
    /// Actions, in order.
    pub then: Vec<Action>,
    /// Minimum seconds between firings per scope instance.
    #[serde(default)]
    pub cooldown_s: u32,
    /// Fire at most once per scope instance.
    #[serde(default)]
    pub once: bool,
    /// How often a warning speaks again while the condition holds (absent: every request, except the built-in
    /// spend warnings; see [`crate::repeat`]). Never holds back a block, stop, edit or throttle.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub repeat: Option<crate::repeat::Repeat>,
    /// Higher runs first.
    #[serde(default = "prio")]
    pub priority: i32,
    /// Derived from the id prefix on load.
    #[serde(default)]
    pub builtin: bool,
    /// Rule version, bumped on edit.
    #[serde(default = "one")]
    pub version: u32,
}
