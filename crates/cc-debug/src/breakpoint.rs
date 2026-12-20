//! Breakpoints and the pure `should_pause` decision.
use crate::facts::{Facts, RequestFacts, SessionState, METRICS};
use cc_rules::condition::compile_regex;
use cc_rules::rule::{Cond, Op, Re};
use cc_rules::{eval, Prices};
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Which requests a breakpoint looks at.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Scope {
    /// Every request.
    All,
    /// One run.
    Run(String),
    /// One agent (subagent type or agent id).
    Agent(String),
    /// One session (the root run).
    Session(String),
}

impl Scope {
    fn covers(&self, r: &RequestFacts) -> bool {
        match self {
            Scope::All => true,
            Scope::Run(id) => &r.run_id == id,
            Scope::Agent(a) => &r.agent == a,
            Scope::Session(s) => &r.session == s,
        }
    }
}

/// When a breakpoint holds a request.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum On {
    /// Every request in scope.
    EveryRequest,
    /// Every request that carries a tool result back to the model (narrowed by `when`, if given).
    ToolCall,
    /// Requests whose facts satisfy `when`.
    When,
}

/// One breakpoint.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Breakpoint {
    /// Unique id.
    pub id: String,
    /// The requests it looks at.
    pub scope: Scope,
    /// When it holds one.
    pub on: On,
    /// The condition (guard rule condition language) for `when` (required) and `tool_call` (optional).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub when: Option<Cond>,
    /// Disabled breakpoints are kept but never hold anything.
    #[serde(default = "yes")]
    pub enabled: bool,
}

fn yes() -> bool {
    true
}

/// Why a request was held.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct BreakReason {
    /// The breakpoint id, or `step` for a request held because the session is stepping.
    pub breakpoint_id: String,
    /// `every_request`, `tool_call`, `when` or `step`.
    pub kind: String,
    /// Plain words.
    pub detail: String,
}

impl BreakReason {
    pub(crate) fn step() -> Self {
        BreakReason { breakpoint_id: "step".into(), kind: "step".into(), detail: "stepping: one request was let through".into() }
    }
}

/// The most breakpoints at once.
pub const MAX_BREAKPOINTS: usize = 64;

/// Parses and validates a breakpoint list (a JSON array). Errors name the breakpoint and the problem.
pub fn parse(json: &str) -> Result<Vec<Breakpoint>, Vec<String>> {
    let mut list: Vec<Breakpoint> = serde_json::from_str(json).map_err(|e| vec![format!("invalid breakpoints: {e}")])?;
    let mut errs = Vec::new();
    if list.len() > MAX_BREAKPOINTS {
        errs.push(format!("at most {MAX_BREAKPOINTS} breakpoints"));
    }
    let mut seen = std::collections::HashSet::new();
    for b in &mut list {
        if b.id.trim().is_empty() || b.id.chars().count() > 64 {
            errs.push("a breakpoint id must be 1-64 characters".to_string());
        }
        if !seen.insert(b.id.clone()) {
            errs.push(format!("{}: duplicate id", b.id));
        }
        match (&mut b.when, b.on) {
            (None, On::When) => errs.push(format!("{}: 'when' needs a condition", b.id)),
            (Some(_), On::EveryRequest) => errs.push(format!("{}: every_request takes no condition", b.id)),
            (Some(c), _) => check_cond(c, &b.id, "when", 0, &mut errs),
            (None, _) => {}
        }
        if let Scope::Run(s) | Scope::Agent(s) | Scope::Session(s) = &b.scope {
            if s.trim().is_empty() {
                errs.push(format!("{}: scope needs a non-empty id", b.id));
            }
        }
    }
    if errs.is_empty() {
        Ok(list)
    } else {
        Err(errs)
    }
}

fn check_cond(c: &mut Cond, id: &str, path: &str, depth: usize, errs: &mut Vec<String>) {
    if depth > 6 {
        errs.push(format!("{id}: {path}: conditions are nested too deep"));
        return;
    }
    match c {
        Cond::All { all: kids } | Cond::Any { any: kids } => {
            if kids.is_empty() {
                errs.push(format!("{id}: {path}: group must not be empty"));
            }
            for (i, k) in kids.iter_mut().enumerate() {
                check_cond(k, id, &format!("{path}[{i}]"), depth + 1, errs);
            }
        }
        Cond::Not { not } => check_cond(not, id, &format!("{path}.not"), depth + 1, errs),
        Cond::Leaf { metric, op, value, re } => {
            if !METRICS.contains(&metric.as_str()) {
                errs.push(format!("{id}: {path}: metric '{metric}' is not available in a breakpoint"));
                return;
            }
            let numeric = matches!(
                metric.as_str(),
                "request.input_tokens_est"
                    | "request.est_cost_usd"
                    | "request.max_tokens"
                    | "request.tools_count"
                    | "session.cost_usd"
                    | "session.requests"
                    | "session.turns"
                    | "debug.tool_results"
            );
            let boolean = metric == "request.is_subagent";
            let fits = |v: &Value| if numeric { v.is_number() } else if boolean { v.is_boolean() } else { v.is_string() };
            let op_ok = match op {
                Op::Gt | Op::Ge | Op::Lt | Op::Le => numeric,
                Op::StartsWith | Op::Contains | Op::Matches => !numeric && !boolean,
                Op::Eq | Op::Ne | Op::In => true,
            };
            if !op_ok {
                errs.push(format!("{id}: {path}: operator '{}' does not apply to '{metric}'", op.as_str()));
                return;
            }
            if *op == Op::In {
                match value.as_array() {
                    Some(items) if !items.is_empty() && items.iter().all(fits) => {}
                    _ => errs.push(format!("{id}: {path}: 'in' needs a non-empty array of matching values")),
                }
            } else if !fits(value) {
                errs.push(format!("{id}: {path}: wrong value type for '{metric}'"));
            } else if *op == Op::Matches {
                match compile_regex(value.as_str().unwrap_or_default()) {
                    Ok(r) => *re = Some(Re(r)),
                    Err(e) => errs.push(format!("{id}: {path}: invalid regex: {e}")),
                }
            }
        }
    }
}

/// Whether any enabled breakpoint holds this request, and why: the first match in list order. Pure.
pub fn should_pause(
    breakpoints: &[Breakpoint],
    req: &RequestFacts,
    session: &SessionState,
    prices: &Prices,
) -> Option<BreakReason> {
    let facts = Facts { req, session, prices };
    for b in breakpoints.iter().filter(|b| b.enabled && b.scope.covers(req)) {
        let cond_ok = || b.when.as_ref().is_none_or(|c| eval(c, &facts));
        let (hit, kind, detail) = match b.on {
            On::EveryRequest => (true, "every_request", "every request".to_string()),
            On::ToolCall => (req.tool_results > 0 && cond_ok(), "tool_call", format!("tool call result ({})", tool_label(req))),
            On::When => (cond_ok(), "when", "condition matched".to_string()),
        };
        if hit {
            return Some(BreakReason { breakpoint_id: b.id.clone(), kind: kind.into(), detail });
        }
    }
    None
}

fn tool_label(r: &RequestFacts) -> &str {
    if r.tool_name.is_empty() {
        "unnamed tool"
    } else {
        &r.tool_name
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn req() -> RequestFacts {
        RequestFacts {
            run_id: "r1".into(),
            session: "s1".into(),
            agent: "main".into(),
            model: "claude-opus-5".into(),
            turn: 3,
            bytes_sent: 40_000,
            tools_count: 4,
            ..Default::default()
        }
    }

    fn pause(bps: &Value, r: &RequestFacts, s: &SessionState) -> Option<BreakReason> {
        let list = parse(&bps.to_string()).expect("valid");
        should_pause(&list, r, s, &Prices::default())
    }

    #[test]
    fn no_breakpoints_never_pause() {
        assert_eq!(pause(&json!([]), &req(), &SessionState::default()), None);
    }

    #[test]
    fn every_request_in_scope() {
        let b = json!([{"id": "b", "scope": {"run": "r1"}, "on": "every_request"}]);
        assert_eq!(pause(&b, &req(), &SessionState::default()).unwrap().breakpoint_id, "b");
        let other = RequestFacts { run_id: "r2".into(), ..req() };
        assert_eq!(pause(&b, &other, &SessionState::default()), None);
    }

    #[test]
    fn scopes_cover_agent_and_session() {
        let a = json!([{"id": "a", "scope": {"agent": "main"}, "on": "every_request"}]);
        assert!(pause(&a, &req(), &SessionState::default()).is_some());
        let s = json!([{"id": "s", "scope": {"session": "nope"}, "on": "every_request"}]);
        assert!(pause(&s, &req(), &SessionState::default()).is_none());
        let all = json!([{"id": "x", "scope": "all", "on": "every_request"}]);
        assert!(pause(&all, &req(), &SessionState::default()).is_some());
    }

    #[test]
    fn disabled_breakpoints_hold_nothing() {
        let b = json!([{"id": "b", "scope": "all", "on": "every_request", "enabled": false}]);
        assert_eq!(pause(&b, &req(), &SessionState::default()), None);
    }

    #[test]
    fn tool_call_needs_a_tool_result() {
        let b = json!([{"id": "t", "scope": "all", "on": "tool_call"}]);
        assert_eq!(pause(&b, &req(), &SessionState::default()), None);
        let with = RequestFacts { tool_results: 1, tool_name: "Bash".into(), ..req() };
        let why = pause(&b, &with, &SessionState::default()).unwrap();
        assert_eq!((why.kind.as_str(), why.detail.contains("Bash")), ("tool_call", true));
    }

    #[test]
    fn tool_call_can_be_narrowed_by_tool_name() {
        let b = json!([{"id": "t", "scope": "all", "on": "tool_call",
                        "when": {"metric": "tool.name", "op": "==", "value": "Bash"}}]);
        let bash = RequestFacts { tool_results: 1, tool_name: "Bash".into(), ..req() };
        let read = RequestFacts { tool_results: 1, tool_name: "Read".into(), ..req() };
        assert!(pause(&b, &bash, &SessionState::default()).is_some());
        assert!(pause(&b, &read, &SessionState::default()).is_none());
    }

    #[test]
    fn spend_over_x_counts_the_request_being_checked() {
        let b = json!([{"id": "spend", "scope": "all", "on": "when",
                        "when": {"metric": "session.cost_usd", "op": ">=", "value": 1.0}}]);
        let under = SessionState { cost_usd: 0.5, ..Default::default() };
        let over = SessionState { cost_usd: 1.0, ..Default::default() };
        assert_eq!(pause(&b, &req(), &under), None);
        assert!(pause(&b, &req(), &over).is_some());
    }

    #[test]
    fn turn_n_and_model_and_verdict() {
        let b = json!([{"id": "turn", "scope": "all", "on": "when", "when": {"all": [
            {"metric": "session.turns", "op": ">=", "value": 3},
            {"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]}},
            {"id": "warn", "scope": "all", "on": "when",
             "when": {"metric": "debug.guard_verdict", "op": "==", "value": "warn"}}]);
        assert_eq!(pause(&b, &req(), &SessionState::default()).unwrap().breakpoint_id, "turn");
        let early = RequestFacts { turn: 2, ..req() };
        assert_eq!(pause(&b, &early, &SessionState::default()), None);
        let warned = RequestFacts { turn: 2, guard_verdict: "warn".into(), ..req() };
        assert_eq!(pause(&b, &warned, &SessionState::default()).unwrap().breakpoint_id, "warn");
    }

    #[test]
    fn first_match_in_list_order_wins() {
        let b = json!([{"id": "first", "scope": "all", "on": "every_request"},
                       {"id": "second", "scope": "all", "on": "every_request"}]);
        assert_eq!(pause(&b, &req(), &SessionState::default()).unwrap().breakpoint_id, "first");
    }

    #[test]
    fn matches_op_compiles_its_regex() {
        let b = json!([{"id": "m", "scope": "all", "on": "when",
                        "when": {"metric": "request.model", "op": "matches", "value": "^claude-(opus|sonnet)"}}]);
        assert!(pause(&b, &req(), &SessionState::default()).is_some());
    }

    #[test]
    fn invalid_breakpoints_are_refused_with_a_reason() {
        for (bad, needle) in [
            (json!([{"id": "a", "scope": "all", "on": "when"}]), "needs a condition"),
            (json!([{"id": "a", "scope": "all", "on": "every_request",
                     "when": {"metric": "tool.name", "op": "==", "value": "x"}}]), "takes no condition"),
            (json!([{"id": "a", "scope": "all", "on": "when",
                     "when": {"metric": "request.cache_loss_usd", "op": ">", "value": 1}}]), "not available"),
            (json!([{"id": "a", "scope": "all", "on": "when",
                     "when": {"metric": "request.model", "op": ">", "value": 1}}]), "does not apply"),
            (json!([{"id": "a", "scope": "all", "on": "when",
                     "when": {"metric": "session.turns", "op": ">", "value": "x"}}]), "wrong value type"),
            (json!([{"id": "a", "scope": "all", "on": "when",
                     "when": {"metric": "request.model", "op": "matches", "value": "("}}]), "invalid regex"),
            (json!([{"id": "a", "scope": {"run": ""}, "on": "every_request"}]), "non-empty id"),
            (json!([{"id": "a", "scope": "all", "on": "every_request"},
                    {"id": "a", "scope": "all", "on": "every_request"}]), "duplicate"),
        ] {
            let errs = parse(&bad.to_string()).expect_err("must be refused");
            assert!(errs.iter().any(|e| e.contains(needle)), "{needle}: {errs:?}");
        }
        assert!(parse("not json").is_err());
    }

    #[test]
    fn unknown_fields_are_refused() {
        let b = json!([{"id": "a", "scope": "all", "on": "every_request", "oops": 1}]);
        assert!(parse(&b.to_string()).is_err());
    }
}
