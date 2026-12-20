//! The workspace quota built-in (C3 R3 SO9) and cross-replica subagent slots (SO7, SO14).
use cc_rules::{Outcome, RequestCtx, RuleEngine};
use serde_json::{json, Value};

const T0: f64 = 1_791_779_400.0; // a minute boundary
const ROOT: &str = "root-1";

fn engine(rules: Value) -> RuleEngine {
    let e = RuleEngine::new(10_000);
    e.load_rules(&rules.to_string()).unwrap();
    e
}

fn quota(rpm_count: u64, streams_count: u64, rpm: Value, streams: Value, streaming: bool) -> String {
    json!({"workspace": "ws_a",
           "facts": {"workspace_requests_per_min": rpm_count, "workspace_active_streams": streams_count},
           "limits": {"rpm": rpm, "streams": streams}, "streaming": streaming})
    .to_string()
}

fn req(run: &str, root: &str, now: f64, quota: Option<String>) -> RequestCtx {
    RequestCtx {
        run_id: run.into(),
        root_run_id: root.into(),
        turn_seq: 1,
        conv: "c1".into(),
        model: "claude-opus-5-5".into(),
        request_id: format!("{run}@{now}"),
        now,
        quota,
        ..Default::default()
    }
}

fn check(e: &RuleEngine, now: f64, q: Option<String>) -> Outcome {
    e.before_request(&req(ROOT, ROOT, now, q), &mut Value::Null)
}

fn qv(out: &Outcome) -> Value {
    out.guard.as_ref().unwrap().quota.clone().unwrap_or(Value::Null)
}

#[test]
fn workspace_quota_over_rpm_blocks_until_the_window_end() {
    let e = engine(json!([]));
    let out = check(&e, T0 + 6.0, Some(quota(60, 0, json!(60), json!(2), true)));
    let b = out.block.as_ref().expect("blocked");
    assert_eq!(b.rule_id, "builtin.workspace_quota");
    assert_eq!(b.matched["workspace_requests_per_min"], json!(60.0));
    let g = out.guard.as_ref().unwrap();
    assert_eq!(g.block.as_ref().unwrap().kind, "workspace_quota");
    assert!(g.block.as_ref().unwrap().message.contains("its quota is 60 per minute"), "{}", g.block.as_ref().unwrap().message);
    assert_eq!(qv(&out), json!({"state": "over", "quota": "rpm", "retry_after": 54, "count": 60, "limit": 60}));
    assert_eq!(g.events.len(), 1);
}

#[test]
fn workspace_quota_within_both_quotas_allows() {
    let e = engine(json!([]));
    let out = check(&e, T0, Some(quota(59, 1, json!(60), json!(2), true)));
    assert!(out.block.is_none());
    assert_eq!(qv(&out), json!({"state": "allow"}));
    // no input: no quota view at all (today's outcome)
    let out = check(&e, T0 + 1.0, None);
    assert!(out.guard.as_ref().unwrap().quota.is_none());
    assert!(serde_json::to_value(&out).unwrap()["guard"].get("quota").is_none());
}

#[test]
fn workspace_quota_over_streams_retries_after_one_second() {
    let e = engine(json!([]));
    let out = check(&e, T0, Some(quota(0, 2, json!(null), json!(2), true)));
    assert_eq!(out.block.as_ref().unwrap().rule_id, "builtin.workspace_quota");
    assert_eq!(qv(&out)["retry_after"], json!(1));
    assert_eq!(qv(&out)["quota"], json!("streams"));
    // a request that does not stream holds no stream slot
    let out = check(&e, T0 + 1.0, Some(quota(0, 2, json!(null), json!(2), false)));
    assert!(out.block.is_none());
}

#[test]
fn workspace_quota_bad_input_is_an_error_state_not_a_block() {
    let e = engine(json!([]));
    for raw in ["{", r#"{"workspace": "", "facts": {"workspace_requests_per_min": 0, "workspace_active_streams": 0}}"#,
                r#"{"workspace": "w", "facts": {"workspace_requests_per_min": 0, "workspace_active_streams": 0}, "x": 1}"#] {
        let out = check(&e, T0, Some(raw.to_string()));
        assert!(out.block.is_none());
        assert_eq!(qv(&out), json!({"state": "error", "error": "bad_quota"}));
    }
}

#[test]
fn workspace_quota_disabled_or_shadow() {
    let rule = |enabled: bool, mode: &str| {
        json!([{"id": "builtin.workspace_quota", "name": "Quotas", "enabled": enabled, "mode": mode,
                "on": "before_request", "scope": "request",
                "when": {"any": [{"metric": "workspace_requests_per_min", "op": ">=", "value": null},
                                 {"metric": "workspace_active_streams", "op": ">=", "value": null}]},
                "then": [{"action": "block"}, {"action": "audit"}]}])
    };
    let e = engine(rule(false, "enforce"));
    let out = check(&e, T0, Some(quota(99, 0, json!(60), json!(null), false)));
    assert!(out.block.is_none());
    assert_eq!(qv(&out), json!({"state": "off"}));
    let e = engine(rule(true, "shadow"));
    let out = check(&e, T0, Some(quota(99, 0, json!(60), json!(null), false)));
    assert!(out.block.is_none());
    assert_eq!(qv(&out)["state"], json!("shadow"));
    let f = out.firings.iter().find(|f| f.rule_id == "builtin.workspace_quota").unwrap();
    assert_eq!(f.outcome, "shadow");
    // the same window is recorded once
    let out = check(&e, T0 + 2.0, Some(quota(99, 0, json!(60), json!(null), false)));
    assert!(!out.firings.iter().any(|f| f.rule_id == "builtin.workspace_quota"));
}

#[test]
fn workspace_quota_rule_shape_is_fixed() {
    let e = RuleEngine::new(10);
    let bad = |patch: Value| {
        let mut r = json!({"id": "builtin.workspace_quota", "on": "before_request", "scope": "request",
            "when": {"any": [{"metric": "workspace_requests_per_min", "op": ">=", "value": null},
                             {"metric": "workspace_active_streams", "op": ">=", "value": null}]},
            "then": [{"action": "block"}]});
        for (k, v) in patch.as_object().unwrap() {
            r[k] = v.clone();
        }
        e.load_rules(&json!([r]).to_string()).unwrap_err()[0].field.clone()
    };
    assert_eq!(bad(json!({"scope": "session"})), "scope");
    assert_eq!(bad(json!({"then": [{"action": "warn"}]})), "then[0]");
    assert!(bad(json!({"then": [{"action": "block"}, {"action": "switch_model", "model": "m"}]})).starts_with("then[1]"));
    assert_eq!(bad(json!({"filters": {"client": ["claude_code"]}})), "filters");
    assert_eq!(bad(json!({"when": {"metric": "workspace_requests_per_min", "op": ">=", "value": 5}})), "when");
    // a user rule cannot read the quota facts
    let user = json!([{"id": "mine", "on": "before_request",
        "when": {"metric": "workspace_active_streams", "op": ">", "value": 1}, "then": [{"action": "warn"}]}]);
    assert!(e.load_rules(&user.to_string()).unwrap_err().iter().any(|x| x.field == "when"));
    // the default is described in plain words, like the other built-ins
    let d = e.rules().into_iter().find(|r| r.id == "builtin.workspace_quota").unwrap();
    let text = cc_rules::describe(&d);
    assert!(text.starts_with("Before each request, if ") && text.contains("requests-per-minute quota"), "{text}");
}

#[test]
fn workspace_quota_ranks_after_a_lasting_block() {
    let e = engine(json!([]));
    e.set_stops(vec![ROOT.to_string()]);
    let out = check(&e, T0, Some(quota(60, 0, json!(60), json!(null), false)));
    assert_eq!(out.guard.as_ref().unwrap().block.as_ref().unwrap().kind, "stopped");
}

fn concurrency(n: u32) -> RuleEngine {
    engine(json!([{"id": "lim", "on": "before_request", "scope": "session",
        "when": {"metric": "request.is_subagent", "op": "==", "value": true},
        "then": [{"action": "max_concurrent_subagents", "n": n, "max_wait_s": 30, "over": "block"}]}]))
}

fn sub(e: &RuleEngine, i: usize, now: f64) -> (RequestCtx, Outcome) {
    let c = RequestCtx { tool_use_id: format!("tu{i}"), ..req(&format!("sub-{i}"), ROOT, now, None) };
    let out = e.before_request(&c, &mut Value::Null);
    (c, out)
}

#[test]
fn remote_subagents_count_against_the_limit() {
    let e = concurrency(2);
    e.set_remote_slots(ROOT, 1, 1); // one in flight on another replica
    let (_, out) = sub(&e, 0, T0);
    assert!(!out.throttle.unwrap().slot_wait, "1 remote + 0 here < 2");
    let (c1, out) = sub(&e, 1, T0 + 0.1);
    assert!(out.throttle.unwrap().slot_wait, "1 remote + 1 here = 2: queued");
    assert_eq!(e.slot_wait(&c1.run_id, ROOT, &c1.request_id, T0 + 0.2).state, "wait");
    e.set_remote_slots(ROOT, 0, 1); // the other replica's request ended
    assert_eq!(e.slot_wait(&c1.run_id, ROOT, &c1.request_id, T0 + 0.3).state, "go");
}

#[test]
fn degraded_counters_allow_the_local_share_of_subagents() {
    let e = concurrency(4);
    e.set_remote_slots(ROOT, 0, 2); // the counters are degraded, 2 replicas were live: 2 here
    let (_, a) = sub(&e, 0, T0);
    let (_, b) = sub(&e, 1, T0);
    let (_, c) = sub(&e, 2, T0);
    assert!(!a.throttle.unwrap().slot_wait && !b.throttle.unwrap().slot_wait);
    assert!(c.throttle.unwrap().slot_wait);
    // a limit below the live count still allows 1 per replica
    let e = concurrency(1);
    e.set_remote_slots(ROOT, 0, 3);
    let (_, a) = sub(&e, 0, T0);
    assert!(!a.throttle.unwrap().slot_wait);
}

#[test]
fn refreshed_bases_carry_other_replicas_spend_and_only_grow() {
    let e = RuleEngine::new(100);
    e.load_rules(&cc_rules::rules_from_limits(r#"{"session_usd": [null, 5, true]}"#).unwrap()).unwrap();
    assert!(check(&e, T0, None).block.is_none());
    assert_eq!(e.active_roots(T0 + 1.0, 30.0, 10), vec![ROOT.to_string()]);
    assert!(e.active_roots(T0 + 31.0, 30.0, 10).is_empty());
    // another replica recorded $10 for this session: the next request here is over the $5 block
    e.refresh_base(ROOT, 10.0, 3, std::collections::HashMap::new());
    let out = check(&e, T0 + 2.0, None);
    assert_eq!(out.guard.as_ref().unwrap().block.as_ref().unwrap().kind, "session_usd");
    // a later, lower read (a flush in between) never lowers the base
    e.refresh_base(ROOT, 1.0, 0, std::collections::HashMap::new());
    assert_eq!(check(&e, T0 + 3.0, None).guard.as_ref().unwrap().block.as_ref().unwrap().kind, "session_usd");
    // unknown roots are ignored
    e.refresh_base("nope", 99.0, 0, std::collections::HashMap::new());
}

#[test]
fn quota_only_answers_a_request_the_guard_does_not_check() {
    // over: the guard view's answer plus the refusal message; no run is tracked, nothing else changes
    let e = engine(json!([]));
    let v = e.quota_only(&quota(60, 0, json!(60), json!(null), false), T0 + 6.0);
    assert_eq!(v["state"], json!("over"));
    assert_eq!(v["quota"], json!("rpm"));
    assert_eq!(v["retry_after"], json!(54));
    assert!(v["message"].as_str().unwrap().contains("its quota is 60 per minute"), "{v}");
    assert!(e.active_roots(T0 + 6.0, 60.0, 10).is_empty());
    assert_eq!(e.quota_only(&quota(59, 0, json!(60), json!(null), false), T0), json!({"state": "allow"}));
    assert_eq!(e.quota_only("{", T0), json!({"state": "error", "error": "bad_quota"}));
    // the rule's switch and mode hold here too; a shadow occurrence is handed to the host once per window
    let rule = |enabled: bool, mode: &str| {
        json!([{"id": "builtin.workspace_quota", "name": "Quotas", "enabled": enabled, "mode": mode,
                "on": "before_request", "scope": "request",
                "when": {"any": [{"metric": "workspace_requests_per_min", "op": ">=", "value": null},
                                 {"metric": "workspace_active_streams", "op": ">=", "value": null}]},
                "then": [{"action": "block"}, {"action": "audit"}]}])
    };
    let off = engine(rule(false, "enforce"));
    assert_eq!(off.quota_only(&quota(99, 0, json!(60), json!(null), false), T0), json!({"state": "off"}));
    let sh = engine(rule(true, "shadow"));
    let v = sh.quota_only(&quota(99, 0, json!(60), json!(null), false), T0);
    assert_eq!(v["state"], json!("shadow"));
    assert!(v.get("message").is_none());
    assert_eq!(v["firings"][0]["rule_id"], json!("builtin.workspace_quota"));
    let v = sh.quota_only(&quota(99, 0, json!(60), json!(null), false), T0 + 2.0);
    assert!(v.get("firings").is_none());
}
