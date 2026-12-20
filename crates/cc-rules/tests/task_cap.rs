//! Per-root spend caps (C3 R4 AG20): an A2A task run's `spend_usd` blocks its calls once reached.
use cc_rules::{Outcome, RequestCtx, RuleEngine};
use serde_json::Value;
use std::collections::HashMap;

const T0: f64 = 1_791_779_400.0;
const ROOT: &str = "task-run-1";

fn check(e: &RuleEngine, run: &str, now: f64) -> Outcome {
    let c = RequestCtx {
        run_id: run.into(),
        root_run_id: ROOT.into(),
        turn_seq: 1,
        conv: "c1".into(),
        model: "claude-opus-5-5".into(),
        request_id: format!("{run}@{now}"),
        now,
        ..Default::default()
    };
    e.before_request(&c, &mut Value::Null)
}

fn block_kind(out: &Outcome) -> Option<String> {
    out.guard.as_ref().and_then(|g| g.block.as_ref()).map(|b| b.kind.clone())
}

#[test]
fn a_root_at_its_cap_is_blocked_whatever_the_limits_say() {
    let e = RuleEngine::new(1000); // default built-ins: every block is off
    e.set_root_cap(ROOT, 0.03);
    assert_eq!(block_kind(&check(&e, "sub-1", T0)), None, "no spend yet");
    e.set_base(ROOT, 0.02, 0, HashMap::new());
    assert_eq!(block_kind(&check(&e, "sub-1", T0 + 1.0)), None, "under the cap");
    e.refresh_base(ROOT, 0.031, 0, HashMap::new());
    let out = check(&e, "sub-2", T0 + 2.0);
    assert_eq!(block_kind(&out).as_deref(), Some("task_spend_usd"));
    let b = out.guard.as_ref().unwrap().block.clone().unwrap();
    assert!(b.message.contains("budget $0.03"), "{}", b.message);
    // never one-shot: the next call is refused too
    assert_eq!(block_kind(&check(&e, "sub-2", T0 + 3.0)).as_deref(), Some("task_spend_usd"));
}

#[test]
fn no_cap_or_an_invalid_cap_blocks_nothing() {
    let e = RuleEngine::new(1000);
    for bad in [0.0, -1.0, f64::NAN, f64::INFINITY] {
        e.set_root_cap(ROOT, bad);
    }
    e.set_root_cap("", 0.01);
    check(&e, "sub-1", T0);
    e.set_base(ROOT, 5.0, 0, HashMap::new());
    assert_eq!(block_kind(&check(&e, "sub-1", T0 + 1.0)), None);
}

#[test]
fn a_cap_ranks_after_a_stop_and_before_other_limits() {
    let e = RuleEngine::new(1000);
    e.set_root_cap(ROOT, 0.01);
    check(&e, "sub-1", T0);
    e.set_base(ROOT, 1.0, 0, HashMap::new());
    e.set_stops(vec![ROOT.to_string()]);
    assert_eq!(block_kind(&check(&e, "sub-1", T0 + 1.0)).as_deref(), Some("stopped"));
}
