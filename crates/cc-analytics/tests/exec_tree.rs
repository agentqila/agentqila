use cc_analytics::exec_tree::{exec_tree, Decision, Event, ExecTree, Usage};
use serde_json::{json, Value};

fn ev(v: Value) -> Event {
    serde_json::from_value(v).unwrap()
}

/// One event: (event_id, ts, exec_id, type, phase) plus extra fields.
fn e(id: &str, ts: u64, exec: &str, ty: &str, phase: &str, extra: Value) -> Event {
    let mut v = json!({"event_id": id, "ts": ts, "exec_id": exec, "type": ty, "phase": phase});
    if let Value::Object(m) = extra {
        for (k, x) in m {
            v[k] = x;
        }
    }
    ev(v)
}

fn usage(req: &str, exec: Option<&str>, cost: Option<f64>, basis: Option<&str>) -> Usage {
    serde_json::from_value(json!({"request_id": req, "exec_id": exec, "cost_usd": cost, "input_tokens": 10,
        "output_tokens": 5, "cost_basis": basis}))
    .unwrap()
}

fn node<'a>(t: &'a ExecTree, id: &str) -> &'a cc_analytics::exec_tree::Node {
    t.nodes.iter().find(|n| n.exec_id == id).unwrap_or_else(|| panic!("no node {id}"))
}

fn run(events: &[Event]) -> ExecTree {
    exec_tree(events, &[], &[])
}

fn basic() -> Vec<Event> {
    vec![
        e("e1", 1, "wf", "workflow", "started", json!({})),
        e("e2", 2, "ag", "agent", "started", json!({"parent_exec_id": "wf", "label": "planner"})),
        e("e3", 3, "t1", "tool", "started", json!({"parent_exec_id": "ag"})),
        e("e4", 4, "t1", "tool", "succeeded", json!({"duration_ms": 12})),
        e("e5", 5, "ag", "agent", "succeeded", json!({})),
        e("e6", 6, "wf", "workflow", "succeeded", json!({})),
    ]
}

#[test]
fn duplicate_events_do_not_duplicate_nodes() {
    let mut evs = basic();
    evs.extend(basic());
    let t = run(&evs);
    assert_eq!(t.nodes.len(), 3);
    assert_eq!(serde_json::to_string(&t).unwrap(), serde_json::to_string(&run(&basic())).unwrap());
}

#[test]
fn reordered_batches_give_same_tree() {
    let evs = basic();
    let want = serde_json::to_string(&run(&evs)).unwrap();
    // 6 permutations: rotations and reversals
    for k in 0..evs.len() {
        let mut p = evs.clone();
        p.rotate_left(k);
        assert_eq!(serde_json::to_string(&run(&p)).unwrap(), want, "rotation {k}");
    }
    let mut r = evs.clone();
    r.reverse();
    assert_eq!(serde_json::to_string(&run(&r)).unwrap(), want);
    let mut s = evs.clone();
    s.swap(0, 5);
    s.swap(1, 3);
    assert_eq!(serde_json::to_string(&run(&s)).unwrap(), want);
}

#[test]
fn terminal_state_is_sticky() {
    let evs = vec![
        e("e1", 1, "wf", "workflow", "started", json!({})),
        e("e2", 2, "wf", "workflow", "succeeded", json!({})),
        e("e3", 3, "wf", "workflow", "running", json!({})),
        e("e4", 0, "wf", "workflow", "started", json!({})),
    ];
    let t = run(&evs);
    assert_eq!(node(&t, "wf").status, "succeeded");
    assert!(node(&t, "wf").terminal);
}

#[test]
fn child_before_parent_attaches_when_parent_arrives() {
    let child = e("e2", 2, "ag", "agent", "started", json!({"parent_exec_id": "wf"}));
    let parent = e("e1", 1, "wf", "workflow", "started", json!({}));
    let only_child = run(&[child.clone()]);
    assert!(node(&only_child, "ag").missing_parent);
    assert_eq!(node(&only_child, "ag").parent.as_deref(), Some("unattached"));
    assert_eq!(only_child.coverage.missing_parent, 1);
    let both = run(&[child, parent]);
    assert_eq!(node(&both, "ag").parent.as_deref(), Some("wf"));
    assert!(!node(&both, "ag").missing_parent);
    assert_eq!(both.coverage.missing_parent, 0);
    assert!(both.nodes.iter().all(|n| n.exec_id != "unattached"));
    assert_eq!(both.root.as_deref(), Some("wf"));
}

#[test]
fn missing_terminal_is_incomplete_not_success() {
    let t = run(&basic()[..3]);
    assert_eq!(node(&t, "wf").status, "incomplete");
    assert_eq!(node(&t, "t1").status, "incomplete");
    assert_eq!(t.coverage.nodes, 3);
    assert_eq!(t.coverage.with_terminal, 0);
    assert!(t.coverage.ratio < 1.0);
    assert!(t.rollup.by_status.get("succeeded").is_none());
}

#[test]
fn retry_attempts_group_under_one_op() {
    let evs = vec![
        e("e1", 1, "t", "tool", "failed", json!({"op_id": "op", "attempt": 1, "retry_layer": "sdk", "error_class": "Timeout", "duration_ms": 30, "backoff_ms": 100})),
        e("e2", 2, "t", "tool", "succeeded", json!({"op_id": "op", "attempt": 2, "retry_layer": "sdk", "duration_ms": 20})),
        // a second hook reporting the same attempt: counts once
        e("e3", 3, "t", "tool", "succeeded", json!({"op_id": "op", "attempt": 2, "retry_layer": "sdk", "duration_ms": 20})),
    ];
    let t = run(&evs);
    let n = node(&t, "t");
    assert_eq!(n.status, "succeeded");
    assert_eq!(n.attempts.len(), 2);
    assert!(n.recovered_failure);
    assert_eq!(n.attempts[0].status, "failed");
    assert_eq!(n.attempts[0].error_class.as_deref(), Some("Timeout"));
    assert_eq!(t.rollup.attempts, 2);
    assert_eq!(t.rollup.recovered_failures, 1);
}

#[test]
fn exhausted_retry_is_failed_with_both_attempts() {
    let evs = vec![
        e("e1", 1, "t", "tool", "failed", json!({"op_id": "op", "attempt": 1, "error_class": "Timeout"})),
        e("e2", 2, "t", "tool", "failed", json!({"op_id": "op", "attempt": 2, "error_class": "Timeout"})),
    ];
    let t = run(&evs);
    let n = node(&t, "t");
    assert_eq!(n.status, "failed");
    assert_eq!(n.attempts.len(), 2);
    assert!(!n.recovered_failure);
    assert_eq!(n.error_class.as_deref(), Some("Timeout"));
}

#[test]
fn denied_tool_has_no_execution() {
    let evs = vec![e("e1", 1, "t", "tool", "denied", json!({"op_id": "op", "attempt": 1, "policy_request_id": "pr1", "duration_ms": 5}))];
    let d = vec![Decision { request_id: "pr1".into(), outcome: Some("withheld".into()) }];
    let t = exec_tree(&evs, &[], &d);
    let n = node(&t, "t");
    assert_eq!(n.status, "denied");
    assert!(!n.executed);
    assert!(n.duration_ms.is_none());
    assert!(n.attempts.iter().all(|a| a.duration_ms.is_none() && !a.executed));
    assert_eq!(n.policy_outcome.as_deref(), Some("withheld"));
    assert_eq!(t.rollup.denied, 1);
}

#[test]
fn allowed_tool_that_throws_is_failure_not_denial() {
    let evs = vec![
        e("e1", 1, "t", "tool", "started", json!({"policy_request_id": "pr1"})),
        e("e2", 2, "t", "tool", "failed", json!({"error_class": "ValueError", "duration_ms": 7})),
    ];
    let d = vec![Decision { request_id: "pr1".into(), outcome: Some("allowed".into()) }];
    let t = exec_tree(&evs, &[], &d);
    let n = node(&t, "t");
    assert_eq!(n.status, "failed");
    assert!(n.executed);
    assert_eq!(n.duration_ms, Some(7));
    assert_eq!(n.policy_outcome.as_deref(), Some("allowed"));
    assert_eq!(t.rollup.denied, 0);
}

#[test]
fn approval_requested_rejected_requested_approved_resumed() {
    let evs = vec![
        e("a1", 1, "ap", "approval", "requested", json!({"parent_exec_id": "t"})),
        e("a2", 2, "ap", "approval", "rejected", json!({})),
        e("a3", 3, "ap", "approval", "requested", json!({})),
        e("a4", 4, "ap", "approval", "approved", json!({})),
        e("a5", 5, "ap", "approval", "resumed", json!({})),
        e("t1", 0, "t", "tool", "started", json!({})),
    ];
    let t = run(&evs);
    let n = node(&t, "ap");
    let phases: Vec<&str> = n.approvals.iter().map(|s| s.phase.as_str()).collect();
    assert_eq!(phases, ["requested", "rejected", "requested", "approved", "resumed"]);
    assert_eq!(n.status, "resumed");
    assert!(n.terminal);
    assert_eq!(n.parent.as_deref(), Some("t"));
}

#[test]
fn replayed_resume_creates_no_second_node() {
    let mut evs = vec![
        e("a1", 1, "ap", "approval", "requested", json!({})),
        e("a2", 2, "ap", "approval", "approved", json!({})),
        e("a3", 3, "ap", "approval", "resumed", json!({})),
    ];
    let base = run(&evs);
    // the same callback replayed after resume, once with the same id and once with a new id
    evs.push(e("a3", 3, "ap", "approval", "resumed", json!({})));
    evs.push(e("a9", 9, "ap", "approval", "resumed", json!({})));
    let t = run(&evs);
    assert_eq!(t.nodes.len(), 1);
    assert_eq!(node(&t, "ap").approvals.len(), node(&base, "ap").approvals.len());
    assert_eq!(node(&t, "ap").status, "resumed");
}

#[test]
fn rollup_counts_each_request_once() {
    let evs = basic();
    let u = vec![
        usage("rq1", Some("ag"), Some(0.5), Some("measured")),
        usage("rq1", Some("ag"), Some(0.5), Some("measured")), // same physical call reported twice
        usage("rq2", Some("t1"), Some(0.25), Some("measured")),
        usage("rq3", None, Some(9.0), Some("measured")), // names no execution: not attributed
    ];
    let t = exec_tree(&evs, &u, &[]);
    assert_eq!(node(&t, "ag").self_usage.requests, 1);
    assert_eq!(node(&t, "ag").self_usage.cost_usd, Some(0.5));
    assert_eq!(node(&t, "ag").rollup_usage.cost_usd, Some(0.75));
    assert_eq!(node(&t, "wf").rollup_usage.requests, 2);
    assert_eq!(node(&t, "wf").rollup_usage.cost_usd, Some(0.75));
    assert_eq!(node(&t, "wf").self_usage.requests, 0);
    assert_eq!(t.rollup.usage.requests, 2);
    assert_eq!(t.coverage.unlinked_usage, 1);
    assert!(!node(&t, "wf").rollup_usage.partial);
}

#[test]
fn unknown_cost_is_partial_not_zero() {
    let evs = basic();
    let only_unknown = exec_tree(&evs, &[usage("rq1", Some("t1"), None, Some("unknown"))], &[]);
    let t1 = node(&only_unknown, "t1");
    assert_eq!(t1.self_usage.cost_usd, None);
    assert!(t1.self_usage.partial);
    assert_eq!(t1.self_usage.cost_basis, "unknown");
    let mixed = exec_tree(
        &evs,
        &[usage("rq1", Some("t1"), None, None), usage("rq2", Some("ag"), Some(1.0), Some("measured"))],
        &[],
    );
    let wf = node(&mixed, "wf");
    assert_eq!(wf.rollup_usage.cost_usd, Some(1.0));
    assert!(wf.rollup_usage.partial);
    assert_eq!(wf.rollup_usage.unknown_cost_requests, 1);
    assert_eq!(wf.rollup_usage.cost_basis, "partial");
    assert_eq!(node(&mixed, "ag").self_usage.cost_basis, "measured");
}

#[test]
fn cycle_back_edge_refused() {
    let evs = vec![
        e("e1", 1, "wf", "workflow", "started", json!({})),
        e("e2", 2, "a", "agent", "started", json!({"parent_exec_id": "b"})),
        e("e3", 3, "b", "agent", "started", json!({"parent_exec_id": "a"})),
        e("e4", 4, "s", "agent", "started", json!({"parent_exec_id": "s"})),
    ];
    let t = run(&evs);
    assert_eq!(t.coverage.cycle_refused, 2);
    let refused: Vec<&str> = t.nodes.iter().filter(|n| n.cycle_refused).map(|n| n.exec_id.as_str()).collect();
    assert_eq!(refused, ["b", "s"]);
    assert_eq!(node(&t, "a").parent.as_deref(), Some("b"));
    assert_eq!(node(&t, "b").parent.as_deref(), Some("unattached"));
    // same refusal for any arrival order
    let mut r = evs.clone();
    r.reverse();
    assert_eq!(serde_json::to_string(&run(&r)).unwrap(), serde_json::to_string(&t).unwrap());
}

#[test]
fn approval_decision_is_kept_apart_from_resumption() {
    let rej = run(&[
        e("a1", 1, "ap", "approval", "requested", json!({})),
        e("a2", 2, "ap", "approval", "rejected", json!({})),
        e("a3", 3, "ap", "approval", "resumed", json!({})),
    ]);
    assert_eq!(node(&rej, "ap").decision, "rejected");
    assert_eq!(node(&rej, "ap").status, "resumed");
    assert!(node(&rej, "ap").resumed);

    let approved_after_reject = run(&[
        e("a1", 1, "ap", "approval", "requested", json!({})),
        e("a2", 2, "ap", "approval", "rejected", json!({})),
        e("a3", 3, "ap", "approval", "requested", json!({})),
        e("a4", 4, "ap", "approval", "approved", json!({})),
        e("a5", 5, "ap", "approval", "resumed", json!({})),
    ]);
    assert_eq!(node(&approved_after_reject, "ap").decision, "approved");

    let approved_not_resumed = run(&[
        e("a1", 1, "ap", "approval", "requested", json!({})),
        e("a2", 2, "ap", "approval", "approved", json!({})),
    ]);
    assert_eq!(node(&approved_not_resumed, "ap").decision, "approved");
    assert!(!node(&approved_not_resumed, "ap").resumed);

    let expired = run(&[e("a1", 1, "ap", "approval", "requested", json!({})), e("a2", 2, "ap", "approval", "expired", json!({}))]);
    assert_eq!(node(&expired, "ap").decision, "expired");

    let tool = run(&basic());
    assert_eq!(node(&tool, "t1").decision, "none");
    assert!(!node(&tool, "t1").resumed);
}

#[test]
fn waiting_for_approval_is_waiting_not_missing_an_end() {
    let t = run(&[
        e("w1", 1, "wf", "workflow", "started", json!({})),
        e("a1", 2, "ap", "approval", "requested", json!({"parent_exec_id": "wf"})),
        e("g1", 3, "ag", "agent", "started", json!({"parent_exec_id": "wf"})),
    ]);
    let ap = node(&t, "ap");
    assert_eq!(ap.decision, "requested");
    assert_eq!(ap.status, "waiting");
    assert!(!ap.terminal);
    assert_eq!(node(&t, "ag").status, "incomplete");
    assert_eq!(t.coverage.waiting, 1);
    assert_eq!(t.coverage.with_terminal, 0);
    assert_eq!(t.coverage.nodes, 3);
    assert_eq!(t.rollup.by_status.get("waiting"), Some(&1));

    // a non-approval node whose latest phase is waiting is waiting too; once it ends it is not
    let w = run(&[e("x1", 1, "x", "agent", "started", json!({})), e("x2", 2, "x", "agent", "waiting", json!({}))]);
    assert_eq!(node(&w, "x").status, "waiting");
    assert_eq!(w.coverage.waiting, 1);
    let done = run(&[e("x1", 1, "x", "agent", "waiting", json!({})), e("x2", 2, "x", "agent", "succeeded", json!({}))]);
    assert_eq!(done.coverage.waiting, 0);
    assert_eq!(run(&basic()).coverage.waiting, 0);
}

/// A paused segment: workflow `w1` -> agent `n1` -> approval `ap`, both ended `waiting`; the answer resumes it.
fn paused(resumed: bool) -> Vec<Event> {
    let mut v = vec![
        e("p1", 1, "w1", "workflow", "started", json!({})),
        e("p2", 2, "n1", "agent", "started", json!({"parent_exec_id": "w1"})),
        e("p3", 3, "ap", "approval", "requested", json!({"parent_exec_id": "n1"})),
        e("p4", 4, "n1", "agent", "waiting", json!({})),
        e("p5", 5, "w1", "workflow", "waiting", json!({})),
    ];
    if resumed {
        v.push(e("p6", 6, "ap", "approval", "approved", json!({"parent_exec_id": "n1"})));
        v.push(e("p7", 7, "ap", "approval", "resumed", json!({"parent_exec_id": "n1"})));
        v.push(e("p8", 8, "w2", "workflow", "started", json!({"parent_exec_id": "ap", "links": ["ap"]})));
        v.push(e("p9", 9, "w2", "workflow", "succeeded", json!({})));
    }
    v
}

#[test]
fn a_paused_segment_whose_approval_was_resumed_is_continued_not_waiting() {
    let t = run(&paused(true));
    for id in ["w1", "n1"] {
        let n = node(&t, id);
        assert_eq!(n.status, "paused_resumed", "{id}");
        assert!(n.terminal, "{id}");
    }
    assert_eq!(node(&t, "w2").status, "succeeded");
    assert_eq!(t.coverage.waiting, 0);
    assert_eq!(t.coverage.resumed, 2);
    assert_eq!(t.coverage.with_terminal, t.coverage.nodes);
    assert_eq!(t.rollup.by_status.get("paused_resumed"), Some(&2));
    // before the resume the same segments are plainly waiting
    let w = run(&paused(false));
    assert_eq!(node(&w, "n1").status, "waiting");
    assert_eq!(w.coverage.waiting, 3);
    assert_eq!(w.coverage.resumed, 0);
}

#[test]
fn a_segment_with_one_unanswered_approval_stays_waiting() {
    let mut evs = paused(true);
    evs.push(e("q1", 10, "ap2", "approval", "requested", json!({"parent_exec_id": "n1"})));
    let t = run(&evs);
    assert_eq!(node(&t, "n1").status, "waiting");
    assert_eq!(node(&t, "w1").status, "waiting");
    assert_eq!(t.coverage.resumed, 0);
    // a waiting node with no approval below it is never promoted
    let lone = run(&[e("x1", 1, "x", "agent", "waiting", json!({})), e("x2", 2, "ap", "approval", "resumed", json!({}))]);
    assert_eq!(node(&lone, "x").status, "waiting");
    // a resume that happened before the pause is not a continuation of it
    let early = run(&[
        e("y1", 1, "ap", "approval", "resumed", json!({"parent_exec_id": "y"})),
        e("y2", 5, "y", "agent", "waiting", json!({})),
    ]);
    assert_eq!(node(&early, "y").status, "waiting");
}

#[test]
fn an_explicit_rejected_outcome_is_reported_by_the_application_never_inferred() {
    let mut evs = basic();
    evs.push(e("o1", 7, "wf", "workflow", "rejected", json!({"basis": "explicit"})));
    let t = run(&evs);
    let wf = node(&t, "wf");
    assert_eq!(wf.outcome, "rejected");
    assert_eq!(wf.status, "succeeded"); // the lifecycle fact is unchanged: the outcome is separate
    // observed approvals rejected twice do not set an outcome
    let mut rej = basic();
    for (i, id) in ["a1", "a2"].iter().enumerate() {
        rej.push(e(&format!("r{i}"), 7, id, "approval", "requested", json!({"parent_exec_id": "wf"})));
        rej.push(e(&format!("s{i}"), 8, id, "approval", "rejected", json!({"parent_exec_id": "wf"})));
    }
    assert_eq!(node(&run(&rej), "wf").outcome, "none");
    // an observed (non-explicit) rejected phase on a non-approval node is not an application outcome either
    let mut obs = basic();
    obs.push(e("o2", 7, "wf", "workflow", "rejected", json!({"basis": "observed"})));
    assert_eq!(node(&run(&obs), "wf").outcome, "none");
}
