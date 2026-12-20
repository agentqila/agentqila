//! Stall rules: when a run family is `possibly_stalled` (plan 2.4).
//!
//! Moved verbatim from `cc_analytics::stuck` (slice O0). Three causes over the activity of a root run's family:
//!
//! - `agent`: the last event was a model reply (a usage row), nothing followed for the agent limit, no tool open.
//! - `tool`: an open tool span older than its limit (`tool_running` over limit).
//! - `model`: the last event was span activity, so a model request is expected, and no usage row arrived for
//!   `model_min` minutes (`generating` presumed in flight, cause `no_model_reply`).
//!
//! The alert ledger (episodes, dedup, cooldown, notifications) stays in `cc_analytics::stuck`, which consumes [`detect`].

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// The dashboard's reaper closes a span idle for 30 minutes; no threshold may reach it.
pub const HARD_MAX_MIN: u32 = 25;
/// Critical once the age reaches this multiple of the threshold (capped at [`HARD_MAX_MIN`]).
pub const CRITICAL_FACTOR: u32 = 3;

/// Effective settings of one workspace.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Settings {
    /// Detection on.
    pub enabled: bool,
    /// Outbound notifications on.
    pub notify: bool,
    /// Agent quiet threshold, minutes.
    pub agent_min: u32,
    /// Tool call threshold, minutes.
    pub tool_min: u32,
    /// Model reply threshold, minutes.
    pub model_min: u32,
    /// Per-tool thresholds.
    pub tools: BTreeMap<String, u32>,
    /// Per-client agent thresholds.
    pub clients: BTreeMap<String, u32>,
    /// Per-agent-type agent thresholds.
    pub agent_types: BTreeMap<String, u32>,
    /// Ignored tools.
    pub ignore_tools: Vec<String>,
    /// Ignored clients.
    pub ignore_clients: Vec<String>,
    /// Ignored agent types.
    pub ignore_agent_types: Vec<String>,
    /// Cooldown after a resolve, minutes.
    pub cooldown_min: u32,
    /// Notifications per workspace and hour.
    pub notify_per_hour: u32,
    /// Whether a workspace may switch detection off or add ignore entries (install only).
    #[serde(default)]
    pub allow_ws_disable: bool,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            enabled: true,
            notify: false,
            agent_min: 15,
            tool_min: 10,
            model_min: 10,
            tools: BTreeMap::new(),
            clients: BTreeMap::new(),
            agent_types: BTreeMap::new(),
            ignore_tools: Vec::new(),
            ignore_clients: Vec::new(),
            ignore_agent_types: Vec::new(),
            cooldown_min: 30,
            notify_per_hour: 5,
            allow_ws_disable: false,
        }
    }
}

/// The reducer's name for the stall thresholds (plan 3.3 `Expectations`): the same struct.
pub type Expectations = Settings;

impl Settings {
    /// The tool threshold of `tool`.
    pub fn tool_limit(&self, tool: &str) -> u32 {
        self.tools.get(tool).copied().unwrap_or(self.tool_min)
    }
    /// The agent threshold of a family: the tightest of the base, its client's and its agent type's.
    pub fn agent_limit(&self, client: &str, agent_type: &str) -> u32 {
        let mut v = self.agent_min;
        if let Some(c) = self.clients.get(client) {
            v = v.min(*c);
        }
        if let Some(a) = self.agent_types.get(agent_type) {
            v = v.min(*a);
        }
        v
    }
    /// Whether a family of this client and agent type is never alerted on.
    pub fn ignores(&self, client: &str, agent_type: &str) -> bool {
        self.ignore_clients.iter().any(|c| c == client)
            || (!agent_type.is_empty() && self.ignore_agent_types.iter().any(|a| a == agent_type))
    }
}

/// `warn`, or `critical` once the age reaches CRITICAL_FACTOR x the threshold (capped at HARD_MAX_MIN).
pub fn severity(age_s: i64, limit_min: u32) -> &'static str {
    let crit_min = (limit_min * CRITICAL_FACTOR).min(HARD_MAX_MIN) as i64;
    if age_s >= crit_min * 60 {
        "critical"
    } else {
        "warn"
    }
}

/// An open tool span of a family.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct OpenTool {
    /// Span id.
    pub span_id: String,
    /// The run the span belongs to (the root or a sub-agent).
    pub run_id: String,
    /// Tool name (validated by the caller; '' when invalid).
    pub name: String,
    /// The run's agent type label ('' for the root or unknown).
    #[serde(default)]
    pub agent_type: String,
    /// Span start, Unix ms.
    pub start_ms: i64,
}

/// One root run's family as the check read it.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct Family {
    /// Root run id.
    pub root_run_id: String,
    /// The root's workspace.
    pub workspace_id: String,
    /// Client of the root.
    #[serde(default)]
    pub client: String,
    /// Agent type of the root ('' for a top-level run).
    #[serde(default)]
    pub agent_type: String,
    /// Run start, Unix ms.
    pub started_ms: i64,
    /// Newest usage row of the family, Unix ms.
    #[serde(default)]
    pub last_usage_ms: Option<i64>,
    /// Newest span start or end of the family, Unix ms.
    #[serde(default)]
    pub last_span_ms: Option<i64>,
    /// Open spans of the family (any kind).
    #[serde(default)]
    pub open_spans: u32,
    /// Open tool spans of the family.
    #[serde(default)]
    pub open_tools: Vec<OpenTool>,
    /// Name of the newest tool span (open or closed), validated; for the story.
    #[serde(default)]
    pub last_tool: Option<String>,
    /// The sub-agent with the newest activity (run id, agent type), for the story.
    #[serde(default)]
    pub last_subagent: Option<(String, String)>,
}

impl Family {
    /// Newest activity of the family (usage row, span start or end), else the run start.
    pub fn last_activity_ms(&self) -> i64 {
        self.last_usage_ms.unwrap_or(i64::MIN).max(self.last_span_ms.unwrap_or(i64::MIN)).max(self.started_ms)
    }
}

/// One stall the rules found in a family (before the alert ledger's dedup, cooldown and rate limit).
#[derive(Debug, Clone, PartialEq)]
pub struct Stall {
    /// Cause: `agent`, `tool` or `model` (the stuck-alert detector).
    pub detector: &'static str,
    /// Subject: the tool span id (`tool`), else the root run id.
    pub subject: String,
    /// The run the subject belongs to (tool: the span's run; otherwise the newest sub-agent, else the root).
    pub run_id: String,
    /// Tool span id (`tool`).
    pub span_id: Option<String>,
    /// Tool name (tool: the open tool; otherwise the newest tool of the family).
    pub tool: Option<String>,
    /// Agent type of `run_id`.
    pub agent_type: String,
    /// When the quiet started (tool: span start), Unix ms.
    pub since_ms: i64,
    /// Threshold applied, minutes.
    pub limit_min: u32,
}

/// The stalls of one family at `now_ms`: tool stalls in `open_tools` order, then at most one `model` or `agent`.
pub fn detect(f: &Family, now_ms: i64, s: &Expectations) -> Vec<Stall> {
    let mut out = Vec::new();
    if !s.enabled || f.open_spans == 0 || s.ignores(&f.client, &f.agent_type) {
        return out;
    }
    let (sub_run, sub_type) = f.last_subagent.clone().unwrap_or((f.root_run_id.clone(), f.agent_type.clone()));
    for o in &f.open_tools {
        if o.name.is_empty() || s.ignore_tools.contains(&o.name) || s.ignores(&f.client, &o.agent_type) {
            continue;
        }
        let lim = s.tool_limit(&o.name);
        if now_ms - o.start_ms >= lim as i64 * 60_000 {
            out.push(Stall {
                detector: "tool", subject: o.span_id.clone(), run_id: o.run_id.clone(), span_id: Some(o.span_id.clone()),
                tool: Some(o.name.clone()), agent_type: o.agent_type.clone(), since_ms: o.start_ms, limit_min: lim,
            });
        }
    }
    if !f.open_tools.is_empty() {
        return out; // a tool is in flight: inside its limit it is legitimate, past it the tool rule speaks
    }
    let last = f.last_activity_ms();
    let quiet = now_ms - last;
    let model_wait = f.last_span_ms.unwrap_or(i64::MIN) > f.last_usage_ms.unwrap_or(i64::MIN);
    let (det, lim) = if model_wait { ("model", s.model_min) } else { ("agent", s.agent_limit(&f.client, &f.agent_type)) };
    if quiet >= lim as i64 * 60_000 {
        out.push(Stall {
            detector: det, subject: f.root_run_id.clone(), run_id: sub_run, span_id: None, tool: f.last_tool.clone(),
            agent_type: sub_type, since_ms: last, limit_min: lim,
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const MIN: i64 = 60_000;
    const NOW: i64 = 1_000_000 * MIN;

    fn exp() -> Expectations {
        Settings { agent_min: 10, tool_min: 5, model_min: 10, ..Settings::default() }
    }
    fn fam() -> Family {
        Family {
            root_run_id: "r1".into(), workspace_id: "ws".into(), client: "claude-code".into(), agent_type: String::new(),
            started_ms: NOW - 60 * MIN, last_usage_ms: None, last_span_ms: None, open_spans: 1, open_tools: vec![],
            last_tool: Some("Bash".into()), last_subagent: None,
        }
    }
    fn tool(id: &str, name: &str, start: i64) -> OpenTool {
        OpenTool { span_id: id.into(), run_id: "r1".into(), name: name.into(), agent_type: String::new(), start_ms: start }
    }

    #[test]
    fn quiet_after_a_model_reply_is_an_agent_stall() {
        let mut f = fam();
        f.last_usage_ms = Some(NOW - 12 * MIN);
        f.last_span_ms = Some(NOW - 13 * MIN);
        let v = detect(&f, NOW, &exp());
        assert_eq!(v.len(), 1);
        assert_eq!((v[0].detector, v[0].subject.as_str(), v[0].since_ms, v[0].limit_min), ("agent", "r1", NOW - 12 * MIN, 10));
        assert_eq!((v[0].run_id.as_str(), v[0].tool.as_deref()), ("r1", Some("Bash")));
    }

    #[test]
    fn span_activity_last_is_a_model_stall_at_exactly_the_limit() {
        let mut f = fam();
        f.last_usage_ms = Some(NOW - 20 * MIN);
        f.last_span_ms = Some(NOW - 10 * MIN);
        f.last_subagent = Some(("sub".into(), "Explore".into()));
        let v = detect(&f, NOW, &exp());
        assert_eq!(v.len(), 1);
        assert_eq!((v[0].detector, v[0].run_id.as_str(), v[0].agent_type.as_str()), ("model", "sub", "Explore"));
        f.last_span_ms = Some(NOW - 10 * MIN + 1);
        assert!(detect(&f, NOW, &exp()).is_empty());
    }

    #[test]
    fn an_open_tool_over_its_limit_is_a_tool_stall_and_suppresses_quiet() {
        let mut f = fam();
        f.last_usage_ms = Some(NOW - 20 * MIN);
        f.open_tools = vec![tool("s1", "cargo", NOW - 6 * MIN), tool("s2", "ls", NOW - 2 * MIN)];
        let v = detect(&f, NOW, &exp());
        assert_eq!(v.len(), 1);
        assert_eq!((v[0].detector, v[0].subject.as_str(), v[0].span_id.as_deref(), v[0].tool.as_deref()), ("tool", "s1", Some("s1"), Some("cargo")));
        f.open_tools = vec![tool("s2", "ls", NOW - 2 * MIN)];
        assert!(detect(&f, NOW, &exp()).is_empty(), "a tool in flight inside its limit is legitimate");
    }

    #[test]
    fn disabled_ignored_or_closed_families_never_stall() {
        let mut f = fam();
        f.last_usage_ms = Some(NOW - 20 * MIN);
        let mut s = exp();
        s.enabled = false;
        assert!(detect(&f, NOW, &s).is_empty());
        let mut s = exp();
        s.ignore_clients = vec!["claude-code".into()];
        assert!(detect(&f, NOW, &s).is_empty());
        let mut s = exp();
        s.ignore_tools = vec!["cargo".into()];
        f.open_tools = vec![tool("s1", "cargo", NOW - 20 * MIN), tool("s2", "", NOW - 20 * MIN)];
        assert!(detect(&f, NOW, &s).is_empty());
        f.open_tools.clear();
        f.open_spans = 0;
        assert!(detect(&f, NOW, &exp()).is_empty());
    }
}
