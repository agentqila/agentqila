//! Adapter fixtures (slice O2): proxy/run rows -> facts -> assessment.

use cc_runstate::proxy_facts::*;
use cc_runstate::rules_stuck::{detect, Family, OpenTool, Settings};
use cc_runstate::state::*;

const MIN: i64 = 60_000;
const T0: i64 = 1_000_000 * MIN;

fn exp() -> Settings {
    Settings { agent_min: 10, tool_min: 5, model_min: 10, ..Settings::default() }
}
fn span(id: &str, kind: &str, name: &str, start: i64, end: Option<i64>) -> SpanRow {
    SpanRow { span_id: id.into(), kind: kind.into(), name: name.into(), started_ms: start, ended_ms: end }
}
fn rows() -> RunRows {
    RunRows { run_id: "r1".into(), ..Default::default() }
}
fn at(r: &RunRows, now: i64) -> Assessment {
    assess_rows(std::slice::from_ref(r), now, &exp()).remove(0).assessment
}

#[test]
fn an_open_tool_span_is_tool_running_then_over_its_limit() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None), span("s1", "tool", "cargo", T0 + MIN, None)];
    r.usage = vec![UsageRow { ts_ms: T0 + MIN / 2 }];
    let a = at(&r, T0 + 3 * MIN);
    assert_eq!((a.state, a.basis, a.since_ms), (StateName::ToolRunning, Basis::Inferred, Some(T0 + MIN)));
    let a = at(&r, T0 + 6 * MIN);
    assert_eq!((a.state, a.cause), (StateName::PossiblyStalled, Some("tool_over_limit")));
}

#[test]
fn a_turn_without_a_usage_row_is_generating_then_no_model_reply() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None)];
    assert_eq!(at(&r, T0 + 3 * MIN).state, StateName::Generating);
    let a = at(&r, T0 + 10 * MIN);
    assert_eq!((a.state, a.cause, a.since_ms), (StateName::PossiblyStalled, Some("no_model_reply"), Some(T0)));
    // the reply lands: quiet after a model reply
    r.usage = vec![UsageRow { ts_ms: T0 + 2 * MIN }];
    assert_eq!(at(&r, T0 + 5 * MIN).state, StateName::Running);
    let a = at(&r, T0 + 12 * MIN);
    assert_eq!((a.state, a.cause), (StateName::PossiblyStalled, Some("agent_quiet")));
}

#[test]
fn a_tool_result_expects_the_next_model_request() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None), span("s1", "tool", "ls", T0 + MIN, Some(T0 + 2 * MIN))];
    r.usage = vec![UsageRow { ts_ms: T0 + MIN / 2 }];
    let a = at(&r, T0 + 4 * MIN);
    assert_eq!((a.state, a.since_ms), (StateName::Generating, Some(T0 + 2 * MIN)));
}

#[test]
fn a_429_waits_for_capacity_until_retry_after_or_the_next_reply() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None)];
    r.rate_limits = vec![RateLimitRow { ts_ms: T0 + MIN, retry_after_s: Some(30) }];
    let a = at(&r, T0 + MIN + 10_000);
    assert_eq!((a.state, a.basis, a.since_ms), (StateName::WaitingCapacity, Basis::Inferred, Some(T0 + MIN)));
    assert_ne!(at(&r, T0 + MIN + 31_000).state, StateName::WaitingCapacity);
    r.rate_limits[0].retry_after_s = None;
    assert_eq!(at(&r, T0 + 5 * MIN).state, StateName::WaitingCapacity);
    r.usage = vec![UsageRow { ts_ms: T0 + 2 * MIN }];
    assert_ne!(at(&r, T0 + 5 * MIN).state, StateName::WaitingCapacity);
}

#[test]
fn a_debug_hold_is_an_observed_approval_wait() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None)];
    r.holds = vec![HoldRow { held_id: "h7".into(), held_ms: T0 + MIN, released_ms: None }];
    let a = at(&r, T0 + 20 * MIN);
    assert_eq!((a.state, a.basis, a.confidence, a.since_ms), (StateName::WaitingApproval, Basis::Observed, Confidence::High, Some(T0 + MIN)));
    let f = facts(&r, T0 + 20 * MIN);
    let hold = f.iter().find(|x| x.kind == Kind::WaitStart).unwrap();
    assert_eq!((hold.source, hold.wait_ref.as_deref()), (Source::Debug, Some("h7")));
    assert!(f.iter().filter(|x| x.source == Source::Proxy).all(|x| x.basis == Basis::Inferred));
    r.holds[0].released_ms = Some(T0 + 2 * MIN);
    assert_ne!(at(&r, T0 + 3 * MIN).state, StateName::WaitingApproval);
}

#[test]
fn a2a_task_states_are_observed_waits_and_terminals() {
    let task = |role: &str, state: &str| A2aRow { task_id: "k1".into(), state: state.into(), role: role.into(), created_ms: T0 + MIN, updated_ms: T0 + 2 * MIN };
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None)];
    r.a2a = vec![task("caller", "TASK_STATE_WORKING")];
    let a = at(&r, T0 + 30 * MIN);
    assert_eq!((a.state, a.basis, a.since_ms), (StateName::WaitingChild, Basis::Observed, Some(T0 + MIN)));
    r.a2a = vec![task("caller", "TASK_STATE_COMPLETED")];
    assert_ne!(at(&r, T0 + 3 * MIN).state, StateName::WaitingChild);
    r.a2a = vec![task("task", "TASK_STATE_INPUT_REQUIRED")];
    assert_eq!(at(&r, T0 + 3 * MIN).state, StateName::WaitingUser);
    r.a2a = vec![task("task", "TASK_STATE_AUTH_REQUIRED")];
    assert_eq!(at(&r, T0 + 3 * MIN).state, StateName::WaitingApproval);
    r.a2a = vec![task("task", "TASK_STATE_CANCELED")];
    assert_eq!(at(&r, T0 + 3 * MIN).state, StateName::Cancelled);
}

#[test]
fn an_embed_run_end_is_terminal() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None)];
    r.run_end = Some(RunEndRow { ts_ms: T0 + MIN, outcome: "failed".into() });
    let a = at(&r, T0 + 30 * MIN);
    assert_eq!((a.state, a.since_ms, a.basis), (StateName::Failed, Some(T0 + MIN), Basis::Observed));
}

#[test]
fn all_spans_closed_without_a_terminal_event_is_ended_unknown_not_completed() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, Some(T0 + 4 * MIN)), span("s1", "tool", "ls", T0 + MIN, Some(T0 + 2 * MIN))];
    r.usage = vec![UsageRow { ts_ms: T0 + 3 * MIN }];
    let a = at(&r, T0 + 60 * MIN);
    assert_eq!((a.state, a.basis, a.confidence, a.since_ms), (StateName::EndedUnknown, Basis::Inferred, Confidence::Medium, Some(T0 + 4 * MIN)));
    assert_eq!(at(&rows(), T0).state, StateName::Unknown, "no rows: unknown");
}

#[test]
fn row_order_does_not_matter_and_runs_keep_input_order() {
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None), span("s1", "tool", "ls", T0 + MIN, Some(T0 + 2 * MIN)), span("s2", "tool", "cat", T0 + 3 * MIN, None)];
    r.usage = vec![UsageRow { ts_ms: T0 + MIN / 2 }, UsageRow { ts_ms: T0 + 2 * MIN + 1 }];
    let mut s = r.clone();
    s.spans.reverse();
    s.usage.reverse();
    s.run_id = "r2".into();
    let out = assess_rows(&[r.clone(), s], T0 + 4 * MIN, &exp());
    assert_eq!((out[0].run_id.as_str(), out[1].run_id.as_str()), ("r1", "r2"));
    assert_eq!(out[0].assessment, out[1].assessment);
    assert_eq!(fold(&facts(&r, T0)).seq_gaps, 0);
}

/// The same rows read as a stuck-alert family give the same verdict.
#[test]
fn proxy_rows_agree_with_the_stuck_rules() {
    let mk = |spans: Vec<SpanRow>, usage: Vec<i64>| {
        let r = RunRows { run_id: "r1".into(), spans: spans.clone(), usage: usage.iter().map(|&t| UsageRow { ts_ms: t }).collect(), ..Default::default() };
        let last_span = spans.iter().flat_map(|s| [Some(s.started_ms), s.ended_ms]).flatten().max();
        let fam = Family {
            root_run_id: "r1".into(), workspace_id: "ws".into(), client: "c".into(), agent_type: String::new(),
            started_ms: T0, last_usage_ms: usage.iter().copied().max(), last_span_ms: last_span,
            open_spans: spans.iter().filter(|s| s.ended_ms.is_none()).count() as u32,
            open_tools: spans.iter().filter(|s| s.kind == "tool" && s.ended_ms.is_none())
                .map(|s| OpenTool { span_id: s.span_id.clone(), run_id: "r1".into(), name: s.name.clone(), agent_type: String::new(), start_ms: s.started_ms }).collect(),
            last_tool: None, last_subagent: None,
        };
        (r, fam)
    };
    let cases = vec![
        mk(vec![span("t", "turn", "", T0, None)], vec![]),
        mk(vec![span("t", "turn", "", T0, None)], vec![T0 + MIN]),
        mk(vec![span("t", "turn", "", T0, None), span("s", "tool", "cargo", T0 + 2 * MIN, None)], vec![T0 + MIN]),
        mk(vec![span("t", "turn", "", T0, None), span("s", "tool", "ls", T0 + 2 * MIN, Some(T0 + 3 * MIN))], vec![T0 + MIN]),
    ];
    for (i, (r, fam)) in cases.iter().enumerate() {
        for m in 0..30 {
            let now = T0 + m * MIN;
            let stalls = detect(fam, now, &exp());
            let a = at(r, now);
            assert_eq!(a.state == StateName::PossiblyStalled, !stalls.is_empty(), "case {i} minute {m}: {a:?} vs {stalls:?}");
            if let Some(st) = stalls.first() {
                assert_eq!(a.since_ms, Some(st.since_ms), "case {i} minute {m}");
            }
        }
    }
}

#[test]
fn host_facts_join_the_proxy_rows() {
    let host = |kind: Kind, seq: u64, ts: i64| Fact {
        kind, run_id: "r1".into(), parent_run_id: None, source: Source::Embed, seq, epoch: "p1".into(), ts,
        basis: Basis::Observed, activity: None, activity_id: None, tool: None, wait: None, wait_ref: None, outcome: None,
    };
    let mut r = rows();
    r.spans = vec![span("t", "turn", "", T0, None)];
    r.facts = vec![Fact { wait: Some(Wait::User), ..host(Kind::WaitStart, 1, T0 + MIN) }, host(Kind::Heartbeat, 0, T0 + 2 * MIN)];
    let a = at(&r, T0 + 2 * MIN + 10_000);
    assert_eq!((a.state, a.basis, a.since_ms), (StateName::WaitingUser, Basis::Observed, Some(T0 + MIN)));
    assert!(!a.missing.contains(&"heartbeat"));
    r.facts.remove(0);
    assert_eq!(at(&r, T0 + 10 * MIN).state, StateName::Disconnected);
}
