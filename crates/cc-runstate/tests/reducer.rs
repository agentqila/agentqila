//! Reducer tests (slice O1). Property tests are exhaustive permutations and seeded shuffles (no proptest dependency).

use cc_runstate::rules_stuck::{detect, Family, OpenTool, Settings};
use cc_runstate::state::*;

const MIN: i64 = 60_000;
const T0: i64 = 1_000_000 * MIN;

fn exp() -> Settings {
    Settings { agent_min: 10, tool_min: 5, model_min: 10, ..Settings::default() }
}

fn f(kind: Kind, seq: u64, ts: i64) -> Fact {
    Fact {
        kind, run_id: "r1".into(), parent_run_id: None, source: Source::Embed, seq, epoch: "e1".into(), ts,
        basis: Basis::Observed, activity: None, activity_id: None, tool: None, wait: None, wait_ref: None, outcome: None,
    }
}
fn start(seq: u64, ts: i64, a: Activity, id: &str, tool: Option<&str>) -> Fact {
    Fact { activity: Some(a), activity_id: Some(id.into()), tool: tool.map(String::from), ..f(Kind::ActivityStart, seq, ts) }
}
fn end(seq: u64, ts: i64, a: Activity, id: &str) -> Fact {
    Fact { activity: Some(a), activity_id: Some(id.into()), ..f(Kind::ActivityEnd, seq, ts) }
}
fn hb(seq: u64, ts: i64) -> Fact {
    f(Kind::Heartbeat, seq, ts)
}
fn wait(seq: u64, ts: i64, w: Wait, r: &str) -> Fact {
    Fact { wait: Some(w), wait_ref: Some(r.into()), ..f(Kind::WaitStart, seq, ts) }
}

#[test]
fn a_tool_inside_its_limit_is_tool_running_then_possibly_stalled_over_it() {
    let s = fold(&[start(0, T0, Activity::Tool, "s1", Some("cargo"))]);
    let a = assess(&s, T0 + 4 * MIN, &exp());
    assert_eq!((a.state, a.basis, a.confidence, a.since_ms), (StateName::ToolRunning, Basis::Observed, Confidence::High, Some(T0)));
    let a = assess(&s, T0 + 5 * MIN, &exp());
    assert_eq!((a.state, a.cause, a.severity), (StateName::PossiblyStalled, Some("tool_over_limit"), Some("warn")));
    assert_eq!(a.threshold, Some(Threshold { value_s: 300, rule: "tool_min".into() }));
    let mut e = exp();
    e.tools.insert("cargo".into(), 20);
    let a = assess(&s, T0 + 6 * MIN, &e);
    assert_eq!(a.state, StateName::ToolRunning);
    assert_eq!(assess(&s, T0 + 21 * MIN, &e).threshold.unwrap().rule, "tools[cargo]");
}

#[test]
fn after_a_tool_result_a_model_reply_is_expected_then_no_model_reply() {
    let s = fold(&[start(0, T0, Activity::Tool, "s1", Some("ls")), end(1, T0 + MIN, Activity::Tool, "s1")]);
    let a = assess(&s, T0 + 3 * MIN, &exp());
    assert_eq!((a.state, a.since_ms), (StateName::Generating, Some(T0 + MIN)));
    let a = assess(&s, T0 + 11 * MIN, &exp());
    assert_eq!((a.state, a.cause), (StateName::PossiblyStalled, Some("no_model_reply")));
    assert_eq!(a.threshold.unwrap().rule, "model_min");
}

#[test]
fn quiet_after_a_model_reply_is_running_then_agent_quiet() {
    let s = fold(&[start(0, T0, Activity::Model, "q1", None), end(1, T0 + MIN, Activity::Model, "q1")]);
    assert_eq!(assess(&s, T0 + 5 * MIN, &exp()).state, StateName::Running);
    let a = assess(&s, T0 + 11 * MIN, &exp());
    assert_eq!((a.state, a.cause, a.since_ms), (StateName::PossiblyStalled, Some("agent_quiet"), Some(T0 + MIN)));
    let mut e = exp();
    e.clients.insert("x".into(), 3); // client overrides need the family's client; the reducer has none: base applies
    assert_eq!(assess(&s, T0 + 5 * MIN, &e).state, StateName::Running);
}

#[test]
fn heartbeats_never_reset_progress_and_a_heartbeat_only_stream_stalls() {
    let facts: Vec<Fact> = (0..30).map(|i| hb(i, T0 + i as i64 * 30_000)).collect();
    let s = fold(&facts);
    assert_eq!(s.last_progress_ms, None);
    let a = assess(&s, T0 + 15 * MIN, &exp());
    assert_eq!((a.state, a.cause), (StateName::PossiblyStalled, Some("agent_quiet")));
    assert_ne!(a.state, StateName::Generating);
    assert_eq!(a.last_liveness_ms, Some(T0 + 29 * 30_000));
}

#[test]
fn missing_heartbeats_for_three_intervals_is_disconnected() {
    let s = fold(&[start(0, T0, Activity::Model, "q1", None), hb(1, T0 + 10_000)]);
    assert_eq!(assess(&s, T0 + 10_000 + 3 * HEARTBEAT_INTERVAL_MS, &exp()).state, StateName::Generating);
    let a = assess(&s, T0 + 10_000 + 3 * HEARTBEAT_INTERVAL_MS + 1, &exp());
    assert_eq!((a.state, a.threshold.unwrap().rule.as_str()), (StateName::Disconnected, "heartbeat"));
    // a proxy-only run sends no heartbeat: never disconnected, and the missing telemetry is named
    let mut p = start(0, T0, Activity::Tool, "s1", Some("ls"));
    p.source = Source::Proxy;
    p.basis = Basis::Inferred;
    let a = assess(&fold(&[p]), T0 + MIN, &exp());
    assert_eq!((a.state, a.confidence), (StateName::ToolRunning, Confidence::Medium));
    assert!(a.missing.contains(&"heartbeat") && a.missing.contains(&"wait_events"), "{:?}", a.missing);
}

#[test]
fn observed_waits_win_and_approval_or_user_waits_are_never_inferred() {
    let s = fold(&[start(0, T0, Activity::Model, "q1", None), wait(1, T0 + MIN, Wait::Approval, "held-7")]);
    let a = assess(&s, T0 + 20 * MIN, &exp());
    assert_eq!((a.state, a.since_ms), (StateName::WaitingApproval, Some(T0 + MIN)));
    let mut inf = wait(1, T0 + MIN, Wait::Approval, "held-7");
    inf.basis = Basis::Inferred;
    let s = fold(&[start(0, T0, Activity::Model, "q1", None), inf]);
    assert!(s.waits.is_empty());
    let mut cap = wait(1, T0 + MIN, Wait::Capacity, "");
    cap.basis = Basis::Inferred;
    assert_eq!(assess(&fold(&[cap]), T0 + 2 * MIN, &exp()).state, StateName::WaitingCapacity);
    let s = fold(&[wait(0, T0, Wait::User, ""), Fact { wait: Some(Wait::User), ..f(Kind::WaitEnd, 1, T0 + MIN) }]);
    assert!(s.waits.is_empty());
    assert_eq!(s.last_progress_ms, Some(T0 + MIN));
}

#[test]
fn terminal_closes_everything() {
    let s = fold(&[start(0, T0, Activity::Tool, "s1", Some("ls")), Fact { outcome: Some(Outcome::Failed), ..f(Kind::Terminal, 1, T0 + MIN) }]);
    assert!(s.open.is_empty());
    let a = assess(&s, T0 + 60 * MIN, &exp());
    assert_eq!((a.state, a.since_ms, a.confidence), (StateName::Failed, Some(T0 + MIN), Confidence::High));
}

#[test]
fn an_end_without_a_start_is_accepted_and_the_late_start_dropped() {
    let s = reduce(&RunState::default(), &end(1, T0 + MIN, Activity::Tool, "s1"));
    assert_eq!((s.last_progress_ms, s.last_ended), (Some(T0 + MIN), Some(Activity::Tool)));
    let s = reduce(&s, &start(0, T0, Activity::Tool, "s1", Some("ls")));
    assert!(s.open.is_empty(), "late start dropped");
}

#[test]
fn a_new_epoch_closes_open_activities_as_interrupted_by_restart() {
    let mut b = hb(0, T0 + MIN);
    b.epoch = "e2".into();
    let s = fold(&[start(0, T0, Activity::Tool, "s1", Some("ls")), start(1, T0, Activity::Model, "q1", None), b]);
    assert!(s.open.is_empty());
    assert_eq!((s.interrupted, s.epoch.as_str()), (2, "e2"));
}

#[test]
fn seq_gaps_are_tolerated_and_counted() {
    let s = fold(&[hb(0, T0), hb(3, T0 + 1), hb(4, T0 + 2), hb(9, T0 + 3)]);
    assert_eq!((s.seq_gaps, s.facts), (6, 4));
}

#[test]
fn observed_beats_inferred_for_the_same_activity() {
    let mut p = start(0, T0, Activity::Tool, "s1", Some("ls"));
    p.source = Source::Proxy;
    p.basis = Basis::Inferred;
    let o = start(0, T0, Activity::Tool, "s1", Some("ls"));
    for order in [[p.clone(), o.clone()], [o.clone(), p.clone()]] {
        let s = fold(&order);
        assert_eq!(s.open.len(), 1);
        assert_eq!(s.open[0].basis, Basis::Observed);
    }
}

fn stream() -> Vec<Fact> {
    vec![
        start(0, T0, Activity::Model, "q1", None),
        end(1, T0 + MIN, Activity::Model, "q1"),
        start(2, T0 + 2 * MIN, Activity::Tool, "s1", Some("cargo")),
        hb(3, T0 + 2 * MIN + 1),
        end(4, T0 + 3 * MIN, Activity::Tool, "s1"),
        start(5, T0 + 4 * MIN, Activity::Model, "q2", None),
    ]
}

fn perms(v: &[Fact]) -> Vec<Vec<Fact>> {
    if v.len() <= 1 {
        return vec![v.to_vec()];
    }
    let mut out = vec![];
    for i in 0..v.len() {
        let mut rest = v.to_vec();
        let x = rest.remove(i);
        for mut p in perms(&rest) {
            p.insert(0, x.clone());
            out.push(p);
        }
    }
    out
}

#[test]
fn fold_is_permutation_invariant_within_an_epoch() {
    let want = fold(&stream());
    for p in perms(&stream()) {
        assert_eq!(fold(&p), want);
    }
}

#[test]
fn fold_is_idempotent_under_duplication() {
    let want = fold(&stream());
    let mut seed: u64 = 7;
    for _ in 0..200 {
        let mut v = stream();
        for x in stream() {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            if seed >> 63 == 1 {
                v.push(x);
            }
        }
        for i in (1..v.len()).rev() {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            v.swap(i, (seed >> 33) as usize % (i + 1));
        }
        assert_eq!(fold(&v), want);
    }
}

#[test]
fn since_is_monotone_under_replay() {
    let all = stream();
    let mut last = i64::MIN;
    for n in 1..=all.len() {
        let a = assess(&fold(&all[..n]), T0 + 5 * MIN, &exp());
        let since = a.since_ms.unwrap();
        assert!(since >= last, "prefix {n}: {since} < {last}");
        last = since;
        // replaying the same prefix again changes nothing
        let twice: Vec<Fact> = all[..n].iter().chain(all[..n].iter()).cloned().collect();
        assert_eq!(assess(&fold(&twice), T0 + 5 * MIN, &exp()), a);
    }
}

/// The reducer and the stuck-alert rules agree on the same activity (one engine, two views).
#[test]
fn possibly_stalled_agrees_with_the_stuck_rules() {
    let fam = |usage: Option<i64>, span: Option<i64>, tools: Vec<OpenTool>| Family {
        root_run_id: "r1".into(), workspace_id: "ws".into(), client: "c".into(), agent_type: String::new(),
        started_ms: T0 - MIN, last_usage_ms: usage, last_span_ms: span, open_spans: 1, open_tools: tools,
        last_tool: None, last_subagent: None,
    };
    let tool = |start: i64| vec![OpenTool { span_id: "s1".into(), run_id: "r1".into(), name: "cargo".into(), agent_type: String::new(), start_ms: start }];
    // (facts, family) pairs describing the same activity
    let cases: Vec<(Vec<Fact>, Family)> = vec![
        (vec![start(0, T0, Activity::Tool, "s1", Some("cargo"))], fam(None, Some(T0), tool(T0))),
        (vec![start(0, T0, Activity::Tool, "s1", Some("cargo")), end(1, T0 + MIN, Activity::Tool, "s1")], fam(None, Some(T0 + MIN), vec![])),
        (vec![start(0, T0, Activity::Model, "q", None), end(1, T0 + MIN, Activity::Model, "q")], fam(Some(T0 + MIN), Some(T0), vec![])),
    ];
    for (facts, family) in cases {
        let s = fold(&facts);
        for m in 0..30 {
            let now = T0 + m * MIN;
            let stalls = detect(&family, now, &exp());
            let a = assess(&s, now, &exp());
            assert_eq!(a.state == StateName::PossiblyStalled, !stalls.is_empty(), "minute {m}: {a:?} vs {stalls:?}");
            if let Some(st) = stalls.first() {
                let cause = match st.detector { "tool" => "tool_over_limit", "model" => "no_model_reply", _ => "agent_quiet" };
                assert_eq!((a.cause, a.since_ms), (Some(cause), Some(st.since_ms)));
            }
        }
    }
}
