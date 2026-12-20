//! Request-changing and throttle actions: planned edits applied to the body (each changes only its field),
//! mid-loop skips, block-over-edit, rate windows, subagent slots and the 60 s wait cap.
use cc_rules::{apply_edits, Outcome, RequestCtx, RuleEngine};
use serde_json::{json, Value};

const T0: f64 = 1_791_779_400.0;
const ROOT: &str = "root-1";
const OPUS: &str = "claude-opus-5-5";
const SONNET: &str = "claude-sonnet-5-5";

fn engine(rules: Value) -> RuleEngine {
    let e = RuleEngine::new(10_000);
    e.load_rules(&rules.to_string()).unwrap();
    e
}

fn rule(id: &str, then: Value) -> Value {
    json!({"id": id, "on": "before_request", "scope": "request",
           "when": {"metric": "request.model", "op": "starts_with", "value": "claude"}, "then": then})
}

fn req(run: &str, now: f64, starts_turn: bool) -> RequestCtx {
    RequestCtx {
        run_id: run.into(),
        root_run_id: ROOT.into(),
        turn_seq: 1,
        conv: "c1".into(),
        model: OPUS.into(),
        body_bytes: 4000,
        request_id: format!("{run}@{now}"),
        now,
        starts_turn,
        ..Default::default()
    }
}

fn body() -> Value {
    json!({
        "model": OPUS, "max_tokens": 32000, "stream": true,
        "thinking": {"type": "enabled", "budget_tokens": 8000},
        "output_config": {"effort": "high"},
        "system": [{"type": "text", "text": "You are Claude Code."}],
        "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "first prompt"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
            {"role": "user", "content": [{"type": "text", "text": "second prompt", "cache_control": {"type": "ephemeral"}}]}
        ]
    })
}

/// Runs one request through the engine and applies its edits; returns the outcome, the applied outcomes and the body.
fn run(e: &RuleEngine, ctx: &RequestCtx, b: Value) -> (Outcome, Vec<(String, String)>, Value) {
    let mut b = b;
    let out = e.before_request(ctx, &mut b);
    let applied = apply_edits(&mut b, &out.edits);
    (out, applied, b)
}

fn without(v: &Value, path: &[&str]) -> Value {
    let mut v = v.clone();
    let mut node = &mut v;
    for k in &path[..path.len() - 1] {
        node = node.get_mut(*k).unwrap();
    }
    node.as_object_mut().unwrap().remove(path[path.len() - 1]);
    v
}

fn bytes(v: &Value) -> String {
    serde_json::to_string(v).unwrap()
}

#[test]
fn each_edit_changes_only_its_field() {
    let cases: Vec<(Value, &[&str], Value)> = vec![
        (json!({"action": "switch_model", "to": SONNET}), &["model"], json!(SONNET)),
        (json!({"action": "cap_max_tokens", "max": 16000}), &["max_tokens"], json!(16000)),
        (json!({"action": "set_effort", "effort": "low"}), &["output_config", "effort"], json!("low")),
        (json!({"action": "disable_thinking"}), &["thinking"], json!({"type": "disabled"})),
    ];
    for (action, path, want) in cases {
        let e = engine(json!([rule("r", json!([action]))]));
        let orig = body();
        let (out, applied, edited) = run(&e, &req(ROOT, T0, true), orig.clone());
        assert_eq!(applied, vec![("r".to_string(), "done".to_string())], "{path:?}");
        assert_eq!(out.firings[0].action_outcomes, vec!["done"]);
        let mut node = &edited;
        for k in path {
            node = &node[*k];
        }
        assert_eq!(node, &want, "{path:?}");
        // every other byte is unchanged (key order kept)
        assert_eq!(bytes(&without(&edited, path)), bytes(&without(&orig, path)), "{path:?}");
    }
}

#[test]
fn add_note_appends_to_the_last_user_message_only() {
    let e = engine(json!([rule("note", json!([{"action": "add_note", "text": "keep answers short"}]))]));
    let orig = body();
    let (out, applied, edited) = run(&e, &req(ROOT, T0, true), orig.clone());
    assert_eq!(applied[0].1, "done");
    assert_eq!(out.edits[0].action, "add_note");
    let msgs = edited["messages"].as_array().unwrap();
    assert_eq!(msgs[0], orig["messages"][0]);
    assert_eq!(msgs[1], orig["messages"][1]);
    let last = msgs[2]["content"].as_array().unwrap();
    assert_eq!(last[0], orig["messages"][2]["content"][0]);
    assert_eq!(last[1], json!({"type": "text", "text": "[AgentQila] keep answers short"}));
    assert_eq!(last.len(), 2);
    assert_eq!(bytes(&without(&edited, &["messages"])), bytes(&without(&orig, &["messages"])));

    // string content becomes a text block holding the original text first
    let mut b = body();
    b["messages"] = json!([{"role": "user", "content": "old"}, {"role": "assistant", "content": "a"},
                           {"role": "user", "content": "new prompt"}]);
    let (_, _, edited) = run(&e, &req(ROOT, T0 + 1.0, true), b.clone());
    assert_eq!(edited["messages"][0], b["messages"][0]);
    assert_eq!(edited["messages"][2]["content"], json!([{"type": "text", "text": "new prompt"},
        {"type": "text", "text": "[AgentQila] keep answers short"}]));

    // an assistant prefill after the prompt: the note goes to the last user message, the prefill is untouched
    let mut b = body();
    b["messages"] = json!([{"role": "user", "content": "q"}, {"role": "assistant", "content": "{"}]);
    let (_, _, edited) = run(&e, &req(ROOT, T0 + 2.0, true), b.clone());
    assert_eq!(edited["messages"][1], b["messages"][1]);
    assert_eq!(edited["messages"][0]["content"][1]["text"], "[AgentQila] keep answers short");
}

#[test]
fn switch_model_and_add_note_are_skipped_mid_loop_without_starting_a_cooldown() {
    let e = engine(json!([
        {"id": "sw", "on": "before_request", "cooldown_s": 600,
         "when": {"metric": "request.model", "op": "==", "value": OPUS}, "then": [{"action": "switch_model", "to": SONNET}]},
        rule("note", json!([{"action": "add_note", "text": "n"}]))]));
    let mut mid = body();
    mid["messages"] = json!([{"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]);
    let (out, applied, edited) = run(&e, &req(ROOT, T0, false), mid.clone());
    assert_eq!(bytes(&edited), bytes(&mid));
    assert!(applied.iter().all(|(_, oc)| oc == "skipped: mid-loop"), "{applied:?}");
    for f in &out.firings {
        assert_eq!(f.action_outcomes, vec!["skipped: mid-loop"], "{}", f.rule_id);
    }
    // the switch did nothing, so the next turn start still switches
    let (out, _, edited) = run(&e, &req(ROOT, T0 + 1.0, true), body());
    assert_eq!(edited["model"], SONNET);
    assert!(out.edits.iter().all(|x| x.outcome == "done"));
}

#[test]
fn edits_only_act_where_the_request_allows_them() {
    let e = engine(json!([rule("r", json!([
        {"action": "cap_max_tokens", "max": 64000}, {"action": "set_effort", "effort": "low"},
        {"action": "disable_thinking"}]))]));
    let mut b = body();
    b.as_object_mut().unwrap().remove("thinking");
    b.as_object_mut().unwrap().remove("output_config");
    let (out, applied, edited) = run(&e, &req(ROOT, T0, true), b.clone());
    assert_eq!(bytes(&edited), bytes(&b));
    let oc: Vec<&str> = applied.iter().map(|x| x.1.as_str()).collect();
    assert_eq!(oc, ["skipped: already at or below the cap", "skipped: field absent", "skipped: field absent"]);
    assert_eq!(out.firings[0].action_outcomes, oc);

    // a cap at or below the thinking budget would make the request invalid
    let e = engine(json!([rule("r", json!([{"action": "cap_max_tokens", "max": 4000}]))]));
    let (_, applied, edited) = run(&e, &req(ROOT, T0, true), body());
    assert_eq!(applied[0].1, "skipped: cap at or below the thinking budget");
    assert_eq!(edited["max_tokens"], 32000);
}

#[test]
fn block_wins_and_no_edit_is_applied() {
    let e = engine(json!([
        rule("sw", json!([{"action": "switch_model", "to": SONNET}, {"action": "add_note", "text": "x"}])),
        {"id": "stop", "on": "before_request", "priority": 1,
         "when": {"metric": "request.model", "op": "==", "value": OPUS}, "then": [{"action": "block"}]}]));
    let orig = body();
    let (out, applied, edited) = run(&e, &req(ROOT, T0, true), orig.clone());
    assert_eq!(out.block.as_ref().unwrap().rule_id, "stop");
    assert_eq!(bytes(&edited), bytes(&orig));
    assert!(applied.iter().all(|(_, oc)| oc == "overridden"));
}

#[test]
fn two_switches_higher_priority_wins() {
    let e = engine(json!([
        {"id": "a", "on": "before_request", "priority": 200, "when": {"metric": "request.model", "op": "==", "value": OPUS},
         "then": [{"action": "switch_model", "to": SONNET}]},
        {"id": "b", "on": "before_request", "priority": 100, "when": {"metric": "request.model", "op": "==", "value": OPUS},
         "then": [{"action": "switch_model", "to": "claude-haiku-4-5"}]}]));
    let (_, applied, edited) = run(&e, &req(ROOT, T0, true), body());
    assert_eq!(applied, vec![("a".into(), "done".into()), ("b".into(), "overridden".into())]);
    assert_eq!(edited["model"], SONNET);
}

#[test]
fn a_warn_only_rule_leaves_the_bytes_identical() {
    let e = engine(json!([rule("w", json!([{"action": "warn", "message": "heads up"}]))]));
    let orig = body();
    let (out, applied, edited) = run(&e, &req(ROOT, T0, true), orig.clone());
    assert!(out.edits.is_empty() && applied.is_empty() && out.throttle.is_none());
    assert_eq!(bytes(&edited), bytes(&orig));
    assert_eq!(out.guard.unwrap().findings[0].kind, "w");
}

#[test]
fn compress_more_is_returned_to_the_host_and_leaves_the_body() {
    let e = engine(json!([rule("c", json!([{"action": "compress_more", "level": 3}]))]));
    let orig = body();
    let (out, applied, edited) = run(&e, &req(ROOT, T0, false), orig.clone());
    assert_eq!(out.edits[0].field, "compress_level");
    assert_eq!(out.edits[0].value, json!(3));
    assert!(out.edits[0].op.is_none());
    assert_eq!(applied[0].1, "done");
    assert_eq!(bytes(&edited), bytes(&orig));
}

#[test]
fn a_stale_op_fails_and_nothing_is_applied() {
    let e = engine(json!([rule("r", json!([{"action": "switch_model", "to": SONNET}, {"action": "add_note", "text": "x"}]))]));
    let mut b = body();
    let out = e.before_request(&req(ROOT, T0, true), &mut b);
    // the host changed the body after the check: the note's target message is gone
    b["messages"] = json!([{"role": "user", "content": "q"}]);
    let before = b.clone();
    let applied = apply_edits(&mut b, &out.edits);
    assert!(applied.iter().all(|(_, oc)| oc.starts_with("failed: ")), "{applied:?}");
    assert_eq!(b, before);
}

#[test]
fn rate_limit_waits_then_blocks_past_max_wait() {
    let e = engine(json!([
        {"id": "rl", "on": "before_request", "scope": "session", "when": {"metric": "request.model", "op": "starts_with", "value": "claude"},
         "then": [{"action": "rate_limit", "per_min": 3, "max_wait_s": 60, "over": "block"}]}]));
    for i in 0..3 {
        let (out, _, _) = run(&e, &req(ROOT, T0 + f64::from(i), true), body());
        let t = out.throttle.expect("noted");
        assert_eq!(t.wait_ms, 0);
        assert_eq!(out.firings[0].action_outcomes, vec!["done"]);
    }
    // the 4th in the same minute waits until the 1st leaves the window
    let (out, _, _) = run(&e, &req(ROOT, T0 + 3.0, true), body());
    let t = out.throttle.expect("waits");
    assert_eq!(t.wait_ms, 57_000);
    assert_eq!(out.firings[0].action_outcomes, vec!["wait 57000 ms"]);
    assert!(out.block.is_none());

    // a tighter budget: past max_wait_s the rule blocks
    let e = engine(json!([
        {"id": "rl", "name": "Three a minute", "on": "before_request", "scope": "session",
         "when": {"metric": "request.model", "op": "starts_with", "value": "claude"},
         "then": [{"action": "rate_limit", "per_min": 3, "max_wait_s": 10, "over": "block"}]}]));
    for i in 0..3 {
        assert!(run(&e, &req(ROOT, T0 + f64::from(i), true), body()).0.block.is_none());
    }
    let (out, applied, _) = run(&e, &req(ROOT, T0 + 3.0, true), body());
    assert_eq!(out.block.as_ref().unwrap().rule_id, "rl");
    assert!(out.throttle.is_none() && applied.is_empty());
    assert_eq!(out.firings[0].action_outcomes, vec!["over: block"]);
    let b = out.guard.unwrap().block.unwrap();
    assert_eq!(b.kind, "rl");
    assert!(b.message.starts_with("AgentQila guard: rule 'Three a minute' allows 3 requests per minute"), "{}", b.message);
    // a blocked request does not use up the window: after the minute, requests pass again
    assert!(run(&e, &req(ROOT, T0 + 60.5, true), body()).0.block.is_none());
}

#[test]
fn rate_limit_over_warn_forwards_without_waiting() {
    let e = engine(json!([
        {"id": "rl", "on": "before_request", "scope": "session", "when": {"metric": "request.model", "op": "starts_with", "value": "claude"},
         "then": [{"action": "rate_limit", "per_min": 1, "max_wait_s": 5, "over": "warn"}]}]));
    run(&e, &req(ROOT, T0, true), body());
    let (out, _, _) = run(&e, &req(ROOT, T0 + 1.0, true), body());
    assert!(out.block.is_none());
    assert_eq!(out.throttle.unwrap().wait_ms, 0);
    assert_eq!(out.firings[0].action_outcomes, vec!["over: warn"]);
    let g = out.guard.unwrap();
    assert_eq!((g.findings[0].kind.as_str(), g.findings[0].action.as_str()), ("rl", "warn"));
}

#[test]
fn waits_are_capped_at_60_seconds() {
    let e = engine(json!([rule("d", json!([{"action": "delay", "seconds": 60}])),
                          rule("rl", json!([{"action": "rate_limit", "per_min": 1, "max_wait_s": 60}]))]));
    let (out, _, _) = run(&e, &req(ROOT, T0, true), body());
    assert_eq!(out.throttle.unwrap().wait_ms, 60_000);
    // request scope: each request is its own window, so no rate wait; the delay alone sets the wait
    for i in 1..5 {
        let (out, _, _) = run(&e, &req(ROOT, T0 + f64::from(i), true), body());
        assert!(out.throttle.unwrap().wait_ms <= 60_000);
    }
    assert_eq!(cc_rules::throttle::wait_ms(1e9), 60_000);
    assert_eq!(cc_rules::throttle::wait_ms(f64::INFINITY), 60_000);
}

fn sub(i: usize) -> String {
    format!("sub-{i}")
}

#[test]
fn max_concurrent_subagents_queues_the_third_until_one_completes() {
    let e = engine(json!([
        {"id": "two", "on": "before_request", "scope": "session",
         "when": {"metric": "request.is_subagent", "op": "==", "value": true},
         "then": [{"action": "max_concurrent_subagents", "n": 2, "max_wait_s": 30, "over": "block"}]}]));
    // the root's own requests are never counted
    let (out, _, _) = run(&e, &req(ROOT, T0, true), body());
    assert!(out.throttle.is_none() && out.firings.is_empty());
    let ctx: Vec<RequestCtx> = (0..3).map(|i| req(&sub(i), T0 + 1.0, true)).collect();
    for c in &ctx[..2] {
        let (out, _, _) = run(&e, c, body());
        let t = out.throttle.unwrap();
        assert!(!t.slot_wait && t.wait_ms == 0);
        assert_eq!(out.firings[0].action_outcomes, vec!["done"]);
    }
    let (out, _, _) = run(&e, &ctx[2], body());
    assert!(out.throttle.as_ref().unwrap().slot_wait);
    assert_eq!(out.firings[0].action_outcomes, vec!["queued"]);
    let poll = e.slot_wait(&ctx[2].run_id, ROOT, &ctx[2].request_id, T0 + 2.0);
    assert_eq!(poll.state, "wait");
    assert!(poll.wait_ms > 0 && poll.wait_ms <= 100);
    e.request_done(&ctx[0].run_id, ROOT, &ctx[0].request_id);
    assert_eq!(e.slot_wait(&ctx[2].run_id, ROOT, &ctx[2].request_id, T0 + 2.1).state, "go");
    // now two are in flight again: a fourth waits, and past its budget it is blocked
    let c4 = req(&sub(3), T0 + 3.0, true);
    assert!(run(&e, &c4, body()).0.throttle.unwrap().slot_wait);
    let poll = e.slot_wait(&c4.run_id, ROOT, &c4.request_id, T0 + 33.5);
    assert_eq!((poll.state.as_str(), poll.over.as_deref()), ("over", Some("block")));
    assert!(poll.message.unwrap().contains("allows 2 subagent requests at once"));
    // a blocked waiter never took a slot; releasing the two in flight frees the root
    e.request_done(&ctx[1].run_id, ROOT, &ctx[1].request_id);
    e.request_done(&ctx[2].run_id, ROOT, &ctx[2].request_id);
    e.request_done(&c4.run_id, ROOT, &c4.request_id);
    assert_eq!(e.table_sizes()["throttle_roots"], 0);
}

#[test]
fn subagent_slots_expire_after_ten_minutes() {
    let e = engine(json!([
        {"id": "one", "on": "before_request", "scope": "session",
         "when": {"metric": "request.is_subagent", "op": "==", "value": true},
         "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5, "over": "warn"}]}]));
    let a = req(&sub(0), T0, true);
    run(&e, &a, body()); // its host crashed: request_done never comes
    let b = req(&sub(1), T0 + 1.0, true);
    assert!(run(&e, &b, body()).0.throttle.unwrap().slot_wait);
    let poll = e.slot_wait(&b.run_id, ROOT, &b.request_id, T0 + 6.5);
    assert_eq!((poll.state.as_str(), poll.over.as_deref()), ("over", Some("warn")));
    e.request_done(&b.run_id, ROOT, &b.request_id);
    // ten minutes later the crashed request's slot is gone
    let c = req(&sub(2), T0 + 601.0, true);
    let (out, _, _) = run(&e, &c, body());
    assert!(!out.throttle.unwrap().slot_wait);
}

#[test]
fn a_blocked_subagent_request_takes_no_slot() {
    let e = engine(json!([
        {"id": "one", "on": "before_request", "scope": "session",
         "when": {"metric": "request.is_subagent", "op": "==", "value": true},
         "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5}]},
        {"id": "stop", "on": "before_request", "scope": "request",
         "when": {"metric": "request.max_tokens", "op": ">", "value": 100000}, "then": [{"action": "block"}]}]));
    let mut big = body();
    big["max_tokens"] = json!(200000);
    let (out, _, _) = run(&e, &req(&sub(0), T0, true), big);
    assert!(out.block.is_some() && out.throttle.is_none());
    assert_eq!(e.table_sizes()["throttle_roots"], 0);
    let (out, _, _) = run(&e, &req(&sub(1), T0 + 1.0, true), body());
    assert!(!out.throttle.unwrap().slot_wait);
}

#[test]
fn throttle_actions_skip_root_requests_and_shadow_rules_do_nothing() {
    let e = engine(json!([
        {"id": "c", "on": "before_request", "scope": "session", "when": {"metric": "request.model", "op": "starts_with", "value": "claude"},
         "then": [{"action": "max_concurrent_subagents", "n": 1}]},
        {"id": "s", "mode": "shadow", "on": "before_request", "scope": "request",
         "when": {"metric": "request.model", "op": "starts_with", "value": "claude"},
         "then": [{"action": "delay", "seconds": 30}, {"action": "switch_model", "to": SONNET}]}]));
    let orig = body();
    let (out, applied, edited) = run(&e, &req(ROOT, T0, true), orig.clone());
    let c = out.firings.iter().find(|f| f.rule_id == "c").unwrap();
    assert_eq!(c.action_outcomes, vec!["skipped: not a subagent"]);
    let s = out.firings.iter().find(|f| f.rule_id == "s").unwrap();
    assert_eq!(s.action_outcomes, vec!["shadow", "shadow"]);
    assert_eq!(out.throttle.unwrap().wait_ms, 0);
    assert!(applied.is_empty());
    assert_eq!(bytes(&edited), bytes(&orig));
}

// ── turn-sticky edits (fix round 1) ──

fn turn(run: &str, seq: i64, now: f64, starts_turn: bool) -> RequestCtx {
    RequestCtx { turn_seq: seq, ..req(run, now, starts_turn) }
}

fn sized(max_tokens: i64) -> Value {
    let mut b = body();
    b["max_tokens"] = json!(max_tokens);
    b
}

fn big_switch(then: Value) -> Value {
    let mut r = json!({"id": "big", "on": "before_request", "scope": "request",
                       "when": {"metric": "request.max_tokens", "op": ">=", "value": 1000}});
    r["then"] = then;
    r
}

#[test]
fn a_switched_turn_start_sticks_for_the_tool_loop_and_ends_with_the_turn() {
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}]))]));
    let (out, _, b) = run(&e, &turn(ROOT, 1, T0, true), sized(32000));
    assert_eq!(b["model"], SONNET);
    assert_eq!(out.edits[0].outcome, "done");
    for i in 1..=3 {
        // loop requests: the client still sends Opus, and the rule may or may not hold
        let (out, applied, b) = run(&e, &turn(ROOT, 1, T0 + f64::from(i), false), sized(if i == 2 { 64 } else { 32000 }));
        assert_eq!(b["model"], SONNET, "loop request {i}");
        let sticky: Vec<_> = out.edits.iter().filter(|x| x.outcome == "done (turn)").collect();
        assert_eq!(sticky.len(), 1, "{:?}", out.edits);
        assert!(applied.iter().any(|(_, oc)| oc == "done (turn)"));
        // the rule itself (when it holds) is skipped mid-loop and starts no cooldown
        for f in &out.firings {
            assert_eq!(f.action_outcomes, vec!["skipped: mid-loop"]);
        }
    }
    // a retry of the turn start (not a new turn) keeps the switch
    let (_, _, b) = run(&e, &turn(ROOT, 1, T0 + 5.0, false), sized(64));
    assert_eq!(b["model"], SONNET);
    // the next human prompt, where the rule does not hold: back to the model the client sends
    let (out, _, b) = run(&e, &turn(ROOT, 2, T0 + 6.0, true), sized(64));
    assert_eq!(b["model"], OPUS);
    assert!(out.edits.is_empty());
    let (_, _, b) = run(&e, &turn(ROOT, 2, T0 + 7.0, false), sized(32000));
    assert_eq!(b["model"], OPUS);
    // the new turn start dropped the previous turn's sticky edits
    assert_eq!(e.table_sizes()["sticky"], 0);
}

#[test]
fn a_rule_becoming_true_mid_loop_waits_for_the_next_turn_start() {
    for then in [json!([{"action": "switch_model", "to": SONNET}]), json!([{"action": "disable_thinking"}])] {
        let e = engine(json!([big_switch(then.clone())]));
        let orig = sized(64);
        let (_, _, b) = run(&e, &turn(ROOT, 1, T0, true), orig.clone());
        assert_eq!(bytes(&b), bytes(&orig));
        let loop_body = sized(32000);
        let (out, _, b) = run(&e, &turn(ROOT, 1, T0 + 1.0, false), loop_body.clone());
        assert_eq!(bytes(&b), bytes(&loop_body), "{then}");
        assert_eq!(out.edits[0].outcome, "skipped: mid-loop");
        let (_, _, b) = run(&e, &turn(ROOT, 2, T0 + 2.0, true), sized(32000));
        assert_ne!(bytes(&b), bytes(&sized(32000)), "{then}: the next turn start changes it");
    }
}

#[test]
fn disable_thinking_and_set_effort_stick_for_the_turn() {
    let e = engine(json!([big_switch(json!([{"action": "disable_thinking"}, {"action": "set_effort", "effort": "low"}]))]));
    let (_, _, b) = run(&e, &turn(ROOT, 1, T0, true), sized(32000));
    assert_eq!((b["thinking"].clone(), b["output_config"]["effort"].clone()), (json!({"type": "disabled"}), json!("low")));
    for i in 1..=3 {
        let (_, _, b) = run(&e, &turn(ROOT, 1, T0 + f64::from(i), false), sized(64));
        assert_eq!(b["thinking"], json!({"type": "disabled"}));
        assert_eq!(b["output_config"]["effort"], "low");
    }
}

#[test]
fn a_subagent_run_keeps_the_switch_of_its_first_request() {
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}]))]));
    // the subagent carries the turn of its parent; only its first request starts a turn
    let (_, _, b) = run(&e, &turn("sub-a", 4, T0, true), sized(32000));
    assert_eq!(b["model"], SONNET);
    for i in 1..=3 {
        let (_, _, b) = run(&e, &turn("sub-a", 4, T0 + f64::from(i), false), sized(64));
        assert_eq!(b["model"], SONNET);
    }
    // another subagent of the same turn whose first request was not switched stays on its model
    let (_, _, b) = run(&e, &turn("sub-b", 4, T0 + 5.0, true), sized(64));
    let (_, _, b2) = run(&e, &turn("sub-b", 4, T0 + 6.0, false), sized(32000));
    assert_eq!((b["model"].clone(), b2["model"].clone()), (json!(OPUS), json!(OPUS)));
}

#[test]
fn a_blocked_turn_start_sets_nothing_for_the_turn() {
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}])),
        {"id": "stop", "on": "before_request", "scope": "request", "priority": 1,
         "when": {"metric": "request.tools_count", "op": ">=", "value": 5}, "then": [{"action": "block"}]}]));
    let mut many = sized(32000);
    many["tools"] = json!([{"name": "a"}, {"name": "b"}, {"name": "c"}, {"name": "d"}, {"name": "e"}]);
    let (out, _, _) = run(&e, &turn(ROOT, 1, T0, true), many);
    assert!(out.block.is_some());
    assert_eq!(e.table_sizes()["sticky"], 0);
    // the retry without the extra tools is not a new turn: nothing sticks, so the model is left alone
    let (out, _, b) = run(&e, &turn(ROOT, 1, T0 + 1.0, false), sized(32000));
    assert!(out.block.is_none());
    assert_eq!(b["model"], OPUS);
}

#[test]
fn a_switched_turn_predicts_the_cache_on_the_switched_model() {
    use cc_rules::{fingerprint_of_pieces, UsageCtx};
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}])),
        {"id": "builtin.cache_loss_usd", "on": "before_request", "scope": "request",
         "when": {"metric": "request.cache_loss_usd", "op": ">=", "value": 0.0001}, "then": [{"action": "warn"}]},
        {"id": "builtin.cache_loss_usd.block", "on": "before_request", "scope": "request",
         "when": {"all": [{"metric": "request.cache_loss_usd", "op": ">=", "value": 0.0001},
                          {"metric": "request.cache_loss_cause", "op": "starts_with", "value": "model changed"}]},
         "then": [{"action": "block"}]}]));
    let fp = |model: &str, n: i64| {
        let pieces: Vec<(i64, String)> = (0..n).map(|i| (i, format!("message {i}"))).collect();
        fingerprint_of_pieces(model, "system", "tools", &pieces)
    };
    let usage = |now: f64, model: &str, f| UsageCtx {
        run_id: ROOT.into(),
        root_run_id: ROOT.into(),
        model: model.into(),
        conv: Some("c1".into()),
        usage: json!({"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 100_000}),
        body_bytes: 4000,
        fingerprint: Some(f),
        now,
        ..Default::default()
    };
    // turn 1 on Opus, committed
    let mut c = turn(ROOT, 1, T0, true);
    c.fingerprint = Some(fp(OPUS, 1));
    e.before_request(&c, &mut sized(64));
    e.after_response(&usage(T0 + 1.0, OPUS, fp(OPUS, 1)));
    // turn 2 is switched: its start is predicted for Sonnet (a real model change), then committed as Sonnet
    let mut c = turn(ROOT, 2, T0 + 10.0, true);
    c.fingerprint = Some(fp(OPUS, 3));
    let out = e.before_request(&c, &mut sized(32000));
    let g = out.guard.as_ref().unwrap();
    assert!(g.cache["detail"]["cause"].as_str().unwrap_or("").contains(SONNET), "{}", g.cache);
    // the rule made the switch: warned (a real re-cache), never blocked
    assert!(out.block.is_none() && g.block.is_none(), "{}", g.cache);
    assert_eq!(g.cache["action"], "warned");
    e.after_response(&usage(T0 + 11.0, SONNET, fp(SONNET, 3)));
    // the loop request (the client still says Opus) goes to Sonnet: a predicted hit, no finding, no block
    let mut c = turn(ROOT, 2, T0 + 20.0, false);
    c.fingerprint = Some(fp(OPUS, 5));
    let mut b = sized(32000);
    let out = e.before_request(&c, &mut b);
    let g = out.guard.as_ref().unwrap();
    assert_eq!(g.cache["action"], "passed", "{}", g.cache);
    assert!(g.findings.iter().all(|f| f.kind != "cache_loss_usd") && g.block.is_none());
    assert!(out.block.is_none());
    assert!(apply_edits(&mut b, &out.edits).iter().any(|(_, oc)| oc == "done (turn)"));
    assert_eq!(b["model"], SONNET);
}

#[test]
fn a_subagent_blocked_while_queued_leaves_no_cooldown_and_no_turn_switch() {
    let e = engine(json!([
        {"id": "one", "on": "before_request", "scope": "session",
         "when": {"metric": "request.is_subagent", "op": "==", "value": true},
         "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5, "over": "block"}]},
        {"id": "sw", "on": "before_request", "scope": "session", "cooldown_s": 600,
         "when": {"metric": "request.max_tokens", "op": ">=", "value": 1000}, "then": [{"action": "switch_model", "to": SONNET}]}]));
    let first = turn(&sub(0), 1, T0, true);
    run(&e, &first, sized(64)); // holds the only slot
    let c = turn(&sub(1), 1, T0 + 1.0, true);
    let (out, _, _) = run(&e, &c, sized(32000));
    assert!(out.throttle.unwrap().slot_wait);
    assert_eq!(e.table_sizes()["sticky"], 1);
    let poll = e.slot_wait(&c.run_id, ROOT, &c.request_id, T0 + 7.0);
    assert_eq!(poll.over.as_deref(), Some("block"));
    assert_eq!(e.table_sizes()["sticky"], 0);
    // the switch never happened: no cooldown, so the next subagent turn start is switched
    e.request_done(&first.run_id, ROOT, &first.request_id);
    let (out, _, b) = run(&e, &turn(&sub(2), 1, T0 + 8.0, true), sized(32000));
    assert_eq!(b["model"], SONNET, "{:?}", out.edits);
}

// ── fix round 2: sticky scope, retries after a failed turn start, failed host applies ──

const HAIKU: &str = "claude-haiku-4-5";

#[test]
fn a_retry_of_a_switched_turn_start_is_never_blocked_for_the_rule_switch() {
    use cc_rules::{fingerprint_of_pieces, UsageCtx};
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}])),
        {"id": "builtin.cache_loss_usd.block", "on": "before_request", "scope": "request",
         "when": {"all": [{"metric": "request.cache_loss_usd", "op": ">=", "value": 0.0001},
                          {"metric": "request.cache_loss_cause", "op": "starts_with", "value": "model changed"}]},
         "then": [{"action": "block"}]}]));
    let fp = |model: &str, n: i64| {
        let pieces: Vec<(i64, String)> = (0..n).map(|i| (i, format!("message {i}"))).collect();
        fingerprint_of_pieces(model, "system", "tools", &pieces)
    };
    let mut c = turn(ROOT, 1, T0, true);
    c.fingerprint = Some(fp(OPUS, 1));
    e.before_request(&c, &mut sized(64));
    e.after_response(&UsageCtx {
        run_id: ROOT.into(),
        root_run_id: ROOT.into(),
        model: OPUS.into(),
        conv: Some("c1".into()),
        usage: json!({"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 100_000}),
        body_bytes: 4000,
        fingerprint: Some(fp(OPUS, 1)),
        now: T0 + 1.0,
        ..Default::default()
    });
    // the switched turn start fails upstream: no usage, the conversation still holds the Opus state
    let mut c = turn(ROOT, 2, T0 + 10.0, true);
    c.fingerprint = Some(fp(OPUS, 3));
    assert!(e.before_request(&c, &mut sized(32000)).block.is_none());
    // the retry (no new turn) gets the sticky switch: a real re-cache, warned, but never blocked
    let mut c = turn(ROOT, 2, T0 + 12.0, false);
    c.fingerprint = Some(fp(OPUS, 3));
    let mut b = sized(32000);
    let out = e.before_request(&c, &mut b);
    let g = out.guard.as_ref().unwrap();
    assert!(out.block.is_none() && g.block.is_none(), "{}", g.cache);
    assert!(g.cache["detail"]["cause"].as_str().unwrap_or("").starts_with("model changed"), "{}", g.cache);
    apply_edits(&mut b, &out.edits);
    assert_eq!(b["model"], SONNET);
}

#[test]
fn side_requests_and_client_model_changes_are_not_switched() {
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}, {"action": "disable_thinking"}]))]));
    run(&e, &turn(ROOT, 1, T0, true), sized(32000));
    // a side request of the same run and turn in another conversation (a utility call)
    let side = RequestCtx { conv: "side".into(), ..turn(ROOT, 1, T0 + 1.0, false) };
    let (out, _, b) = run(&e, &side, sized(64));
    assert_eq!(bytes(&b), bytes(&sized(64)));
    assert!(out.edits.is_empty());
    // a side request on another model in the same conversation
    let mut haiku = sized(64);
    haiku["model"] = json!(HAIKU);
    let (_, _, b) = run(&e, &RequestCtx { model: HAIKU.into(), ..turn(ROOT, 1, T0 + 2.0, false) }, haiku.clone());
    assert_eq!(bytes(&b), bytes(&haiku));
    // the client changed the model mid-turn: its choice wins
    let mut mine = sized(64);
    mine["model"] = json!("claude-opus-5-6");
    let (_, _, b) = run(&e, &RequestCtx { model: "claude-opus-5-6".into(), ..turn(ROOT, 1, T0 + 3.0, false) }, mine.clone());
    assert_eq!(bytes(&b), bytes(&mine));
    // the turn itself is still switched
    let (_, _, b) = run(&e, &turn(ROOT, 1, T0 + 4.0, false), sized(64));
    assert_eq!(b["model"], SONNET);
}

#[test]
fn a_failed_apply_at_the_turn_start_drops_the_sticky_edits() {
    let e = engine(json!([big_switch(json!([{"action": "switch_model", "to": SONNET}]))]));
    run(&e, &turn(ROOT, 1, T0, true), sized(32000));
    assert_eq!(e.table_sizes()["sticky"], 1);
    e.edits_failed(ROOT, 0); // another turn: nothing
    assert_eq!(e.table_sizes()["sticky"], 1);
    e.edits_failed(ROOT, 1);
    assert_eq!(e.table_sizes()["sticky"], 0);
    let (out, _, b) = run(&e, &turn(ROOT, 1, T0 + 1.0, false), sized(32000));
    assert_eq!(b["model"], OPUS);
    assert!(out.edits.iter().all(|x| x.outcome != "done (turn)"));
}
