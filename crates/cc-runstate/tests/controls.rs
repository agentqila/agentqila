//! Interventions (slice O5): which controls a run offers (truth table), request validation, the verification verdict
//! and the blocking path.

use cc_runstate::controls::*;
use cc_runstate::state::StateName;
use std::collections::BTreeMap;

const MIN: i64 = 60_000;
const T0: i64 = 1_000_000 * MIN;

fn ctx(state: StateName) -> ControlCtx {
    ControlCtx { state, notify_channel: true, held_ref: None, now_ms: T0, last_notify_ms: None, sent_last_hour: 0,
                 notify_per_hour: 5, last_same_ms: None }
}
fn actions(c: &ControlCtx) -> Vec<&'static str> {
    controls(c).iter().map(|x| x.action).collect()
}

#[test]
fn truth_table_never_offers_an_unsupported_action() {
    use StateName::*;
    let all = [Generating, ToolRunning, Running, WaitingApproval, WaitingUser, WaitingChild, WaitingCapacity, PossiblyStalled,
               Disconnected, Completed, Failed, Cancelled, EndedUnknown, Unknown];
    for s in all {
        let a = actions(&ctx(s));
        for never in ["cancel_request", "kill", "retry_tool", "resume_checkpoint", "stop_future_calls"] {
            assert!(!a.contains(&never), "{s:?} offers {never}");
        }
        let ended = matches!(s, Completed | Failed | Cancelled | EndedUnknown);
        assert_eq!(a.contains(&"notify_owner"), !ended && s != Unknown, "{s:?}: {a:?}");
        assert_eq!(a.contains(&"mark_expected"), s == PossiblyStalled, "{s:?}");
        assert_eq!(a.contains(&"change_budget"), matches!(s, PossiblyStalled | WaitingCapacity), "{s:?}");
    }
    // no channel: no notify button
    let mut c = ctx(PossiblyStalled);
    c.notify_channel = false;
    assert!(!actions(&c).contains(&"notify_owner"));
    // a held request: a review link, only with a held id
    assert!(!actions(&ctx(WaitingApproval)).contains(&"review_held"));
    let mut h = ctx(WaitingApproval);
    h.held_ref = Some("h7".into());
    let r = controls(&h).into_iter().find(|x| x.action == "review_held").unwrap();
    assert_eq!((r.kind, r.href.as_deref()), ("link", Some("/debug?held=h7")));
    let post: Vec<_> = controls(&ctx(PossiblyStalled)).into_iter().filter(|x| x.kind == "post").map(|x| x.action).collect();
    assert_eq!(post, ["notify_owner", "mark_expected"]);
    assert!(controls(&ctx(PossiblyStalled)).iter().all(|x| !x.label.to_lowercase().contains("kill") && !x.label.to_lowercase().contains("stop")));
}

#[test]
fn requests_are_validated() {
    let c = ctx(StateName::PossiblyStalled);
    assert_eq!(validate(&c, &Request { action: "notify_owner".into(), reason: String::new(), expires_days: None }), Ok(()));
    let me = |reason: &str, d: Option<u32>| validate(&c, &Request { action: "mark_expected".into(), reason: reason.into(), expires_days: d });
    assert_eq!(me("long cargo build", Some(7)), Ok(()));
    assert_eq!(me("", Some(7)), Err("reason_required"));
    assert_eq!(me("x", None), Err("expiry_required"));
    assert_eq!(me("x", Some(31)), Err("expiry_too_long"));
    assert_eq!(me("x", Some(0)), Err("expiry_required"));
    assert_eq!(me(&"y".repeat(201), Some(1)), Err("reason_too_long"));
    assert_eq!(me("line\nbreak", Some(1)), Err("bad_reason"));
    assert_eq!(validate(&c, &Request { action: "kill".into(), reason: String::new(), expires_days: None }), Err("not_supported"));
    assert_eq!(validate(&ctx(StateName::Generating), &Request { action: "mark_expected".into(), reason: "x".into(), expires_days: Some(1) }), Err("not_supported"));
}

#[test]
fn verification_verdicts() {
    let at = T0;
    let v = |progress: Option<i64>, ended: Option<i64>, now: i64| verify(at, 600, now, progress, ended);
    assert_eq!(v(Some(T0 + MIN), None, T0 + 2 * MIN), Verdict::ProgressSeenAfter);
    assert_eq!(v(Some(T0 - MIN), Some(T0 + MIN), T0 + 2 * MIN), Verdict::RunEndedAfter);
    assert_eq!(v(Some(T0 - MIN), None, T0 + 5 * MIN), Verdict::Pending);
    assert_eq!(v(Some(T0 - MIN), None, T0 + 10 * MIN), Verdict::NoProgressWithinWindow);
    assert_eq!(v(None, None, T0 + 11 * MIN), Verdict::NoProgressWithinWindow);
    // progress or an end after the window still counts as "no progress within the window"
    assert_eq!(v(Some(T0 + 11 * MIN), None, T0 + 12 * MIN), Verdict::NoProgressWithinWindow);
    assert_eq!(v(None, Some(T0 + 11 * MIN), T0 + 12 * MIN), Verdict::NoProgressWithinWindow);
}

#[test]
fn blocking_path_follows_waiting_children_to_the_wait_ref() {
    let mut children: BTreeMap<String, Vec<String>> = BTreeMap::new();
    children.insert("root".into(), vec!["a".into(), "b".into()]);
    children.insert("b".into(), vec!["c".into()]);
    let mut st: BTreeMap<String, (StateName, Option<String>)> = BTreeMap::new();
    st.insert("root".into(), (StateName::WaitingChild, None));
    st.insert("a".into(), (StateName::Running, None));
    st.insert("b".into(), (StateName::WaitingChild, None));
    st.insert("c".into(), (StateName::WaitingApproval, Some("h7".into())));
    let p = blocking_path("root", &children, &st);
    assert_eq!(p.iter().map(|h| h.run_id.as_str()).collect::<Vec<_>>(), ["root", "b", "c"]);
    assert_eq!(p.last().unwrap().wait_ref.as_deref(), Some("h7"));
    assert!(blocking_path("a", &children, &st).len() == 1);
    // a cycle or a deep chain stops at the cap
    let mut deep: BTreeMap<String, Vec<String>> = BTreeMap::new();
    let mut ds: BTreeMap<String, (StateName, Option<String>)> = BTreeMap::new();
    for i in 0..20 {
        deep.insert(format!("r{i}"), vec![format!("r{}", i + 1)]);
        ds.insert(format!("r{i}"), (StateName::WaitingChild, None));
    }
    deep.insert("r20".into(), vec!["r0".into()]);
    assert_eq!(blocking_path("r0", &deep, &ds).len(), MAX_DEPTH + 1);
}

#[test]
fn notify_is_rate_limited_and_double_submits_are_refused() {
    let notify = Request { action: "notify_owner".into(), reason: String::new(), expires_days: None };
    let mut c = ctx(StateName::PossiblyStalled);
    assert_eq!(validate(&c, &notify), Ok(()));
    c.last_notify_ms = Some(T0 - (NOTIFY_COOLDOWN_S * 1000 - 1));
    assert_eq!(validate(&c, &notify), Err("rate_limited"), "one notify per run per cooldown");
    c.last_notify_ms = Some(T0 - NOTIFY_COOLDOWN_S * 1000);
    assert_eq!(validate(&c, &notify), Ok(()));
    c.sent_last_hour = 5;
    assert_eq!(validate(&c, &notify), Err("rate_limited"), "the workspace hourly cap");
    c.sent_last_hour = 4;
    assert_eq!(validate(&c, &notify), Ok(()));
    c.notify_per_hour = 0;
    assert_eq!(validate(&c, &notify), Err("rate_limited"));
    let me = Request { action: "mark_expected".into(), reason: "x".into(), expires_days: Some(1) };
    let mut c = ctx(StateName::PossiblyStalled);
    c.last_same_ms = Some(T0 - 1000);
    assert_eq!(validate(&c, &me), Err("duplicate"));
    c.last_same_ms = Some(T0 - DEDUPE_S * 1000);
    assert_eq!(validate(&c, &me), Ok(()));
}
