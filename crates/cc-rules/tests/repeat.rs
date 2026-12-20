//! `repeat` on warning rules: crossing (double / +N), per_turn, every_request, blocks never held back, and the
//! built-in spend warnings' new default.
use cc_rules::{api, describe, load, repeat, rules_from_limits, RequestCtx, RuleEngine, UsageCtx};
use serde_json::{json, Value};

const T0: f64 = 1_791_779_400.0;

/// An engine with a $1/Mtok model "m" (spend = input tokens / 1e6) and the given rules.
fn engine(rules: Value) -> RuleEngine {
    let e = RuleEngine::new(1000);
    e.set_prices(&json!({"m": {"input": 1.0, "output": 0.0, "cached_input": 0.0, "cache_write": 0.0}}).to_string()).unwrap();
    e.load_rules(&rules.to_string()).unwrap();
    e
}

struct S {
    e: RuleEngine,
    now: f64,
    n: u64,
}

impl S {
    fn new(rules: Value) -> S {
        S { e: engine(rules), now: T0, n: 0 }
    }
    /// One request of `run` (root `root`) in turn `turn`, with `bytes` of body; returns the outcome as JSON.
    fn req(&mut self, run: &str, root: &str, turn: i64, bytes: i64) -> Value {
        self.now += 1.0;
        self.n += 1;
        let ctx = RequestCtx {
            run_id: run.into(),
            root_run_id: root.into(),
            turn_seq: turn,
            conv: "c".into(),
            model: "m".into(),
            body_bytes: bytes,
            request_id: format!("r{}", self.n),
            now: self.now,
            starts_turn: false,
            ..Default::default()
        };
        serde_json::to_value(self.e.before_request(&ctx, &mut Value::Null)).unwrap()
    }
    /// Spend `usd` in `run`.
    fn spend(&mut self, run: &str, root: &str, usd: f64) {
        self.now += 1.0;
        let ctx = UsageCtx {
            run_id: run.into(),
            root_run_id: root.into(),
            model: "m".into(),
            usage: json!({"input_tokens": (usd * 1e6).round() as i64, "output_tokens": 0}),
            now: self.now,
            ..Default::default()
        };
        self.e.after_response(&ctx);
    }
}

fn warns(out: &Value, kind: &str) -> Vec<String> {
    out["guard"]["findings"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|f| f["kind"] == kind && f["action"] == "warn")
        .map(|f| f["message"].as_str().unwrap().to_string())
        .collect()
}

fn blocked(out: &Value) -> bool {
    !out["block"].is_null()
}

// ------------------------------------------------------------------ built-in session spend: crossing / double

#[test]
fn builtin_session_warn_fires_on_crossing_and_each_doubling_once() {
    let mut s = S::new(json!([]));
    let r = "root";
    assert!(warns(&s.req(r, r, 1, 0), "session_usd").is_empty());
    s.spend(r, r, 25.0);
    let first = warns(&s.req(r, r, 2, 0), "session_usd");
    assert_eq!(first.len(), 1);
    assert!(first[0].contains("reached the warn limit $20.00; will warn again at $40.00 — "), "{}", first[0]);
    // the same level: never again, in this turn or later turns
    for turn in [2, 2, 3, 4] {
        assert!(warns(&s.req(r, r, turn, 0), "session_usd").is_empty());
    }
    s.spend(r, r, 16.0); // $41
    let second = warns(&s.req(r, r, 5, 0), "session_usd");
    assert_eq!(second.len(), 1);
    assert!(second[0].contains("will warn again at $80.00"), "{}", second[0]);
    // a jump past several levels warns once, at the highest level reached
    s.spend(r, r, 459.0); // $500: past 80, 160, 320
    let third = warns(&s.req(r, r, 6, 0), "session_usd");
    assert_eq!(third.len(), 1);
    assert!(third[0].contains("will warn again at $640.00"), "{}", third[0]);
    for turn in [6, 7, 8] {
        assert!(warns(&s.req(r, r, turn, 0), "session_usd").is_empty());
    }
}

#[test]
fn builtin_crossing_waits_for_the_next_turn_when_the_turn_already_warned() {
    let mut s = S::new(json!([]));
    let r = "root";
    s.spend(r, r, 21.0);
    assert_eq!(warns(&s.req(r, r, 1, 0), "session_usd").len(), 1);
    s.spend(r, r, 20.0); // $41 in the same turn
    assert!(warns(&s.req(r, r, 1, 0), "session_usd").is_empty(), "never two warnings in one turn");
    // a subagent's request belongs to the root's turn
    assert!(warns(&s.req("sub", r, 1, 0), "session_usd").is_empty());
    let next = s.req(r, r, 2, 0);
    assert_eq!(warns(&next, "session_usd").len(), 1, "the crossing warns in the next turn");
}

#[test]
fn held_back_warnings_keep_the_number_visible() {
    let mut s = S::new(json!([]));
    let r = "root";
    s.spend(r, r, 25.0);
    s.req(r, r, 1, 0);
    let out = s.req(r, r, 2, 0);
    let step = &out["guard"]["runaway"];
    assert_eq!(step["action"], "passed");
    assert!(step["note"].as_str().unwrap().contains("next warning: session at $40.00, today at $100.00"), "{step}");
    let nw = &step["detail"]["next_warn"]["session_usd"];
    assert_eq!(nw["limit"], 20.0);
    assert_eq!(nw["next_at"], 40.0);
    assert_eq!(nw["warned_levels"], 1);
    assert_eq!(nw["repeat"], json!({"mode": "crossing", "step": "double"}));
    let st = s.e.status(Some(r), s.now);
    assert_eq!(st["session"]["next_warn"]["session_usd"]["next_at"], 40.0);
}

#[test]
fn every_request_on_the_builtin_is_the_old_behaviour() {
    let rules = rules_from_limits(&json!({"session_usd": {"warn": 20.0, "block": null, "enabled": true,
                                                          "repeat": "every_request"}}).to_string())
    .unwrap();
    let mut s = S::new(serde_json::from_str(&rules).unwrap());
    let r = "root";
    s.spend(r, r, 25.0);
    for turn in [1, 1, 1, 2] {
        let w = warns(&s.req(r, r, turn, 0), "session_usd");
        assert_eq!(w.len(), 1);
        assert!(!w[0].contains("warn again"), "{}", w[0]);
    }
    let detail = &s.req(r, r, 3, 0)["guard"]["runaway"]["detail"];
    assert!(detail["next_warn"].get("session_usd").is_none(), "{detail}");
}

#[test]
fn a_stored_builtin_without_repeat_gets_the_new_default() {
    // a copy stored before `repeat` existed (no repeat field, version 1)
    let old = json!([{"id": "builtin.session_usd", "name": "Session spend (incl. subagents)", "on": "before_request",
                      "scope": "session", "when": {"metric": "session.cost_usd", "op": ">=", "value": 20.0},
                      "then": [{"action": "warn"}]}]);
    let mut s = S::new(old);
    s.spend("r", "r", 25.0);
    assert_eq!(warns(&s.req("r", "r", 1, 0), "session_usd").len(), 1);
    assert!(warns(&s.req("r", "r", 2, 0), "session_usd").is_empty());
}

#[test]
fn builtin_block_is_never_held_back() {
    let rules = rules_from_limits(&json!({"session_usd": [20.0, 30.0, true]}).to_string()).unwrap();
    let mut s = S::new(serde_json::from_str(&rules).unwrap());
    s.spend("r", "r", 35.0);
    for turn in [1, 1, 1, 2, 2] {
        assert!(blocked(&s.req("r", "r", turn, 0)), "a block stops every request");
    }
}

#[test]
fn spend_warn_defaults_change_only_for_the_spend_rules() {
    let rules: Value = serde_json::from_str(&rules_from_limits("{}").unwrap()).unwrap();
    let with: Vec<&str> =
        rules.as_array().unwrap().iter().filter(|r| r.get("repeat").is_some()).map(|r| r["id"].as_str().unwrap()).collect();
    assert_eq!(with, ["builtin.session_usd", "builtin.subagent_usd", "builtin.day_usd", "builtin.session_turns"]);
    for r in rules.as_array().unwrap() {
        let v = if with.contains(&r["id"].as_str().unwrap()) { 2 } else { 1 };
        assert_eq!(r.get("version").and_then(Value::as_u64).unwrap_or(1), v, "{}", r["id"]);
    }
    assert_eq!(cc_rules::repeat::crossing_default_ids(), with);
    // the settings view is unchanged by repeat
    assert_eq!(cc_rules::limits_from_rules(&rules.to_string()).unwrap(), cc_rules::limits_from_rules("[]").unwrap());
}

// ------------------------------------------------------------------ user rules

fn user(id: &str, metric: &str, op: &str, value: f64, then: Value, repeat: Option<Value>) -> Value {
    let mut r = json!({"id": id, "on": "before_request", "scope": "session",
                       "when": {"all": [{"metric": metric, "op": op, "value": value}]}, "then": then});
    if let Some(rp) = repeat {
        r["repeat"] = rp;
    }
    r
}

#[test]
fn crossing_with_a_fixed_step() {
    let rule = user("spend", "session.cost_usd", ">=", 10.0, json!([{"action": "warn"}]), Some(json!({"mode": "crossing", "step": "+5"})));
    let mut s = S::new(json!([rule]));
    s.spend("r", "r", 12.0);
    let w = warns(&s.req("r", "r", 1, 0), "spend");
    assert_eq!(w.len(), 1);
    assert!(w[0].contains("will warn again at $15.00"), "{}", w[0]);
    s.spend("r", "r", 2.0); // 14
    assert!(warns(&s.req("r", "r", 2, 0), "spend").is_empty());
    s.spend("r", "r", 1.0); // 15
    assert_eq!(warns(&s.req("r", "r", 3, 0), "spend").len(), 1);
    s.spend("r", "r", 16.0); // 31: past 20, 25, 30 -> once
    let w = warns(&s.req("r", "r", 4, 0), "spend");
    assert_eq!(w.len(), 1);
    assert!(w[0].contains("will warn again at $35.00"), "{}", w[0]);
    assert!(warns(&s.req("r", "r", 5, 0), "spend").is_empty());
}

#[test]
fn a_value_that_drops_and_rises_again_does_not_warn_twice_at_one_level() {
    // request.input_tokens_est = body bytes / 4 (no usage yet)
    let rule = user("big", "request.input_tokens_est", ">=", 1000.0, json!([{"action": "warn"}]), Some(json!({"mode": "crossing"})));
    let mut s = S::new(json!([rule]));
    assert_eq!(warns(&s.req("r", "r", 1, 4000), "big").len(), 1);
    assert!(warns(&s.req("r", "r", 2, 2000), "big").is_empty()); // below: condition false
    assert!(warns(&s.req("r", "r", 3, 4000), "big").is_empty()); // back at level 0: already warned
    assert!(warns(&s.req("r", "r", 4, 7000), "big").is_empty()); // still level 0 (< 2000 tokens)
    assert_eq!(warns(&s.req("r", "r", 5, 8000), "big").len(), 1); // level 1
}

#[test]
fn per_turn_warns_once_per_turn_including_subagents() {
    let rule = user("busy", "session.requests", ">=", 1.0, json!([{"action": "warn"}]), Some(json!("per_turn")));
    let mut s = S::new(json!([rule]));
    let mut per_turn = Vec::new();
    for turn in 1..=3 {
        let mut n = 0;
        for i in 0..5 {
            let run = if i % 2 == 0 { "r" } else { "sub" };
            n += warns(&s.req(run, "r", turn, 0), "busy").len();
        }
        per_turn.push(n);
    }
    assert_eq!(per_turn, [1, 1, 1]);
    // the firing log agrees (one enforced firing per turn)
    let w = warns(&s.req("r", "r", 4, 0), "busy");
    assert!(w[0].contains("warns at most once per turn"), "{}", w[0]);
}

#[test]
fn every_request_and_absent_repeat_are_unchanged() {
    for repeat in [None, Some(json!({"mode": "every_request"}))] {
        let rule = user("spend", "session.cost_usd", ">", 1.0, json!([{"action": "warn"}]), repeat);
        let mut s = S::new(json!([rule]));
        s.spend("r", "r", 2.0);
        for _ in 0..4 {
            let w = warns(&s.req("r", "r", 1, 0), "spend");
            assert_eq!(w.len(), 1);
            assert!(!w[0].contains("again"), "{}", w[0]);
        }
    }
}

#[test]
fn repeat_never_holds_back_a_block_stop_or_edit() {
    let rules = json!([
        user("warn-block", "session.cost_usd", ">", 1.0, json!([{"action": "warn"}, {"action": "block"}]), Some(json!({"mode": "crossing"}))),
    ]);
    let mut s = S::new(rules);
    s.spend("r", "r", 2.0);
    for turn in [1, 1, 2, 2, 3] {
        let out = s.req("r", "r", turn, 0);
        assert!(blocked(&out), "turn {turn}: {out}");
    }
    let stop = json!([user("stop", "session.cost_usd", ">", 1.0, json!([{"action": "stop_session"}]), Some(json!("per_turn")))]);
    let mut s = S::new(stop);
    s.spend("r", "r", 2.0);
    for _ in 0..3 {
        assert!(blocked(&s.req("r", "r", 1, 0)));
    }
    let cap = json!([user("cap", "session.cost_usd", ">", 1.0, json!([{"action": "cap_max_tokens", "max": 100}]), Some(json!("per_turn")))]);
    let e = engine(cap);
    e.after_response(&UsageCtx { run_id: "r".into(), model: "m".into(), usage: json!({"input_tokens": 2_000_000}), now: T0, ..Default::default() });
    for i in 0..3 {
        let ctx = RequestCtx { run_id: "r".into(), conv: "c".into(), model: "m".into(), turn_seq: 1, now: T0 + 1.0 + i as f64,
                               request_id: format!("q{i}"), ..Default::default() };
        let out = e.before_request(&ctx, &mut json!({"model": "m", "max_tokens": 4096, "messages": []}));
        assert!(out.edits.iter().any(|x| x.action == "cap_max_tokens" && x.outcome == "done"), "edit {i}: {:?}", out.edits);
    }
}

#[test]
fn a_changed_threshold_starts_the_levels_over() {
    let r1 = user("spend", "session.cost_usd", ">=", 10.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    let mut s = S::new(json!([r1]));
    s.spend("r", "r", 12.0);
    assert_eq!(warns(&s.req("r", "r", 1, 0), "spend").len(), 1);
    let r2 = user("spend", "session.cost_usd", ">=", 5.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    s.e.load_rules(&json!([r2]).to_string()).unwrap();
    let w = warns(&s.req("r", "r", 2, 0), "spend");
    assert_eq!(w.len(), 1, "a new threshold: level 1 of $5 ($10) reached");
    assert!(w[0].contains("will warn again at $20.00"), "{}", w[0]);
}

#[test]
fn shadow_rules_record_one_firing_per_crossing() {
    let mut r = user("spend", "session.cost_usd", ">=", 10.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    r["mode"] = json!("shadow");
    let mut s = S::new(json!([r]));
    s.spend("r", "r", 12.0);
    let mut n = 0;
    for turn in 1..=4 {
        let out = s.req("r", "r", turn, 0);
        n += out["firings"].as_array().unwrap().iter().filter(|f| f["rule_id"] == "spend").count();
    }
    assert_eq!(n, 1);
}

// ------------------------------------------------------------------ validation and words

fn errors(rule: Value) -> Vec<(String, String)> {
    let v = api::validate(&json!([rule]).to_string());
    v.errors.into_iter().map(|e| (e.field, e.message)).collect()
}

#[test]
fn validation_of_repeat() {
    let ok = user("a", "session.cost_usd", ">", 10.0, json!([{"action": "warn"}]), Some(json!({"mode": "crossing", "step": "+20"})));
    assert!(errors(ok.clone()).is_empty());
    let bad_mode = user("a", "session.cost_usd", ">", 10.0, json!([{"action": "warn"}]), Some(json!({"mode": "sometimes"})));
    assert!(errors(bad_mode).iter().any(|(f, m)| f == "repeat" && m.contains("unknown repeat mode")));
    let bad_step = user("a", "session.cost_usd", ">", 10.0, json!([{"action": "warn"}]), Some(json!({"mode": "crossing", "step": "+0"})));
    assert!(errors(bad_step).iter().any(|(f, m)| f == "repeat" && m.contains("above 0")));
    let step_on_turn = user("a", "session.cost_usd", ">", 10.0, json!([{"action": "warn"}]), Some(json!({"mode": "per_turn", "step": "double"})));
    assert!(errors(step_on_turn).iter().any(|(f, _)| f == "repeat"));
    let no_leaf = user("a", "request.model", "starts_with", 0.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    let mut no_leaf = no_leaf;
    no_leaf["when"] = json!({"all": [{"metric": "request.model", "op": "starts_with", "value": "claude"}]});
    assert!(errors(no_leaf).iter().any(|(f, m)| f == "repeat" && m.contains("watches a number metric")));
    let zero = user("a", "session.cost_usd", ">", 0.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    assert!(errors(zero).iter().any(|(f, m)| f == "repeat.step" && m.contains("above 0")));
    let mut tick = user("a", "day.cost_usd", ">", 1.0, json!([{"action": "audit"}]), Some(json!("per_turn")));
    tick["on"] = json!("tick");
    tick["scope"] = json!("day");
    assert!(errors(tick).iter().any(|(f, m)| f == "repeat" && m.contains("tick")));
    let mut blk: Value = serde_json::from_str::<Value>(&rules_from_limits("{}").unwrap()).unwrap()[1].clone();
    assert_eq!(blk["id"], "builtin.session_usd.block");
    blk["repeat"] = json!("per_turn");
    assert!(errors(blk).iter().any(|(f, _)| f == "repeat"));
    // a rule's repeat round-trips through the engine
    let e = engine(json!([ok]));
    let back = e.rules().into_iter().find(|r| r.id == "a").unwrap();
    assert_eq!(serde_json::to_value(&back).unwrap()["repeat"], json!({"mode": "crossing", "step": "+20"}));
}

#[test]
fn describe_says_which_repeat_applies() {
    let set = load(&json!([user("a", "session.cost_usd", ">", 20.0, json!([{"action": "warn"}]), Some(json!("crossing")))]).to_string()).unwrap();
    let d = describe(&set.rules[0]);
    assert!(d.contains("It warns when it first reaches $20.00, again at $40.00, $80.00, $160.00 and so on"), "{d}");
    let set = load(&json!([user("a", "session.cost_usd", ">", 20.0, json!([{"action": "block"}]), Some(json!("crossing")))]).to_string()).unwrap();
    assert!(describe(&set.rules[0]).contains("does not apply"));
    let set = load(&json!([user("a", "session.cost_usd", ">", 20.0, json!([{"action": "warn"}]), Some(json!("per_turn")))]).to_string()).unwrap();
    assert!(describe(&set.rules[0]).contains("at most once per turn"));
}

#[test]
fn the_repeat_tables_are_bounded() {
    let e = RuleEngine::new(5);
    e.set_prices(&json!({"m": {"input": 1.0, "output": 0.0, "cached_input": 0.0, "cache_write": 0.0}}).to_string()).unwrap();
    for i in 0..50 {
        let run = format!("r{i}");
        e.after_response(&UsageCtx { run_id: run.clone(), model: "m".into(), usage: json!({"input_tokens": 30_000_000}), now: T0, ..Default::default() });
        let ctx = RequestCtx { run_id: run, conv: "c".into(), model: "m".into(), turn_seq: 1, now: T0 + 1.0, ..Default::default() };
        e.before_request(&ctx, &mut Value::Null);
    }
    let t = e.table_sizes();
    assert!(t["repeat_crossed"] <= 5 && t["repeat_turns"] <= 5, "{t:?}");
}

#[test]
fn repeat_view_for_the_dashboard() {
    let b: Value = serde_json::from_str::<Value>(&rules_from_limits("{}").unwrap()).unwrap()[0].clone();
    assert_eq!(b["id"], "builtin.session_usd");
    let v: Value = serde_json::from_str(&api::repeat_view_json(&b.to_string(), 25.0).unwrap()).unwrap();
    assert_eq!(v["next_at"], 40.0);
    assert_eq!(v["level"], 0);
    assert_eq!(v["limit"], 20.0);
    assert_eq!(v["repeat"], json!({"mode": "crossing", "step": "double"}));
    let v: Value = serde_json::from_str(&api::repeat_view_json(&b.to_string(), 5.0).unwrap()).unwrap();
    assert_eq!((v["level"].as_i64(), v["next_at"].as_f64()), (Some(-1), Some(20.0)));
    let turns: Value = serde_json::from_str::<Value>(&rules_from_limits("{}").unwrap()).unwrap()[6].clone();
    assert_eq!(turns["id"], "builtin.session_turns");
    let v: Value = serde_json::from_str(&api::repeat_view_json(&turns.to_string(), 300.0).unwrap()).unwrap();
    assert_eq!(v["repeat"], json!({"mode": "crossing", "step": "double"}));
    assert_eq!((v["level"].as_i64(), v["next_at"].as_f64()), (Some(0), Some(400.0)));
    let lp: Value = serde_json::from_str::<Value>(&rules_from_limits("{}").unwrap()).unwrap()[8].clone();
    assert_eq!(lp["id"], "builtin.loop");
    let v: Value = serde_json::from_str(&api::repeat_view_json(&lp.to_string(), 4.0).unwrap()).unwrap();
    assert_eq!(v["repeat"], json!({"mode": "every_request"}));
    assert!(v["next_at"].is_null());
    assert!(api::repeat_view_json("{\"id\": 1}", 1.0).is_err());
}

#[test]
fn builtin_turn_warning_fires_at_200_then_each_doubling() {
    let mut s = S::new(json!([]));
    let r = "root";
    assert!(warns(&s.req(r, r, 199, 0), "session_turns").is_empty());
    let w = warns(&s.req(r, r, 200, 0), "session_turns");
    assert_eq!(w.len(), 1);
    assert!(w[0].contains("the warn limit is 200; will warn again at 400 — "), "{}", w[0]);
    let mut n = 0;
    for turn in 201..400 {
        n += warns(&s.req(r, r, turn, 0), "session_turns").len();
    }
    assert_eq!(n, 0, "no warning between 200 and 400 turns");
    let out = s.req(r, r, 399, 0);
    assert!(out["guard"]["runaway"]["note"].as_str().unwrap().contains("turns at 400"), "{}", out["guard"]["runaway"]);
    let w = warns(&s.req(r, r, 400, 0), "session_turns");
    assert_eq!(w.len(), 1);
    assert!(w[0].contains("will warn again at 800"), "{}", w[0]);
}

// ------------------------------------------------------------------ review fixes

#[test]
fn a_fixed_step_never_names_a_next_level_below_the_value() {
    let rules = rules_from_limits(&json!({"session_turns": {"warn": 200, "block": null, "enabled": true,
                                                            "repeat": {"mode": "crossing", "step": "+5"}}}).to_string())
    .unwrap();
    let turns: Value = serde_json::from_str::<Value>(&rules).unwrap()[6].clone();
    assert_eq!(turns["id"], "builtin.session_turns");
    let v: Value = serde_json::from_str(&api::repeat_view_json(&turns.to_string(), 515.0).unwrap()).unwrap();
    assert_eq!(v["level"], 63); // past the 62 levels a doubling has
    assert_eq!(v["next_at"], 520.0);
    let mut s = S::new(serde_json::from_str(&rules).unwrap());
    let w = warns(&s.req("r", "r", 515, 0), "session_turns");
    assert_eq!(w.len(), 1);
    assert!(w[0].contains("will warn again at 520 — "), "{}", w[0]);
    assert!(warns(&s.req("r", "r", 519, 0), "session_turns").is_empty());
    assert_eq!(warns(&s.req("r", "r", 520, 0), "session_turns").len(), 1);
}

/// One action of each name, with valid parameters.
fn action(name: &str) -> Value {
    match name {
        "switch_model" => json!({"action": name, "to": "claude-sonnet-5-5"}),
        "cap_max_tokens" => json!({"action": name, "max": 100}),
        "set_effort" => json!({"action": name, "effort": "low"}),
        "compress_more" => json!({"action": name, "level": 2}),
        "add_note" => json!({"action": name, "text": "note"}),
        "notify" => json!({"action": name, "channel": "desktop"}),
        "delay" => json!({"action": name, "seconds": 1}),
        "rate_limit" => json!({"action": name, "per_min": 5}),
        "max_concurrent_subagents" => json!({"action": name, "n": 2}),
        "tag" => json!({"action": name, "label": "t"}),
        "advisor_note" => json!({"action": name, "text": "n"}),
        _ => json!({"action": name}),
    }
}

#[test]
fn which_actions_repeat_may_hold_back() {
    const NEVER: [&str; 12] = ["block", "stop_session", "switch_model", "cap_max_tokens", "set_effort", "disable_thinking",
                               "compress_more", "add_note", "delay", "rate_limit", "max_concurrent_subagents", "redact"];
    const FOLLOW: [&str; 4] = ["warn", "notify", "tag", "advisor_note"];
    const EXEMPT: [&str; 1] = ["audit"];
    assert_eq!(NEVER.len() + FOLLOW.len() + EXEMPT.len(), cc_rules::rule::ACTION_NAMES.len());
    for name in cc_rules::rule::ACTION_NAMES {
        if name == "redact" {
            // only builtin.moderation.* rules may redact (a user rule with it is a load error): checked directly
            let a = cc_rules::rule::Action::Redact {};
            assert_eq!((repeat::never_held(&a), repeat::exempt(&a), repeat::follows(&a)), (true, false, false));
            continue;
        }
        let rule = user("r", "session.cost_usd", ">=", 1.0, json!([action(name)]), Some(json!("per_turn")));
        let set = load(&json!([rule]).to_string()).unwrap_or_else(|e| panic!("{name}: {e:?}"));
        let r = &set.rules[0];
        let a = &r.then[0];
        let class = (repeat::never_held(a), repeat::exempt(a), repeat::follows(a));
        let want = if NEVER.contains(&name) {
            (true, false, false)
        } else if EXEMPT.contains(&name) {
            (false, true, false)
        } else {
            assert!(FOLLOW.contains(&name), "{name} is in no class");
            (false, false, true)
        };
        assert_eq!(class, want, "{name}");
        // applies(): a rule with a never-held action ignores its repeat altogether
        assert_eq!(repeat::applies(r), !NEVER.contains(&name), "{name}");
        assert_eq!(repeat::effective(r) == cc_rules::Repeat::EveryRequest, NEVER.contains(&name), "{name}");
    }
}

fn host_actions(out: &Value, rule: &str) -> Vec<String> {
    out["actions"].as_array().unwrap().iter().filter(|a| a["rule_id"] == rule).map(|a| a["action"].as_str().unwrap().to_string()).collect()
}

#[test]
fn notify_tag_and_advisor_note_follow_repeat_audit_records_every_match() {
    let then = json!([{"action": "warn"}, {"action": "notify", "channel": "desktop"}, {"action": "tag", "label": "x"},
                      {"action": "advisor_note", "text": "n"}, {"action": "audit"}]);
    let mut s = S::new(json!([user("r", "session.requests", ">=", 1.0, then, Some(json!("per_turn")))]));
    let first = s.req("root", "root", 1, 0);
    assert_eq!(host_actions(&first, "r"), ["warn", "notify", "tag", "advisor_note", "audit"]);
    assert_eq!(warns(&first, "r").len(), 1);
    let held = s.req("root", "root", 1, 0);
    assert_eq!(host_actions(&held, "r"), ["audit"], "only the audit runs while the rule is held");
    assert!(warns(&held, "r").is_empty());
    let f = held["firings"].as_array().unwrap().iter().find(|f| f["rule_id"] == "r").unwrap();
    assert_eq!(f["action_outcomes"], json!(["held: repeat", "held: repeat", "held: repeat", "held: repeat", "done"]));
    assert_eq!(f["actions"].as_array().unwrap().len(), 5);
    // a held firing starts nothing: the next turn warns and notifies again
    let next = s.req("root", "root", 2, 0);
    assert_eq!(host_actions(&next, "r"), ["warn", "notify", "tag", "advisor_note", "audit"]);
    // a rule without audit leaves no firing at all while held
    let mut s = S::new(json!([user("n", "session.requests", ">=", 1.0, json!([{"action": "notify", "channel": "d"}]), Some(json!("per_turn")))]));
    assert_eq!(host_actions(&s.req("root", "root", 1, 0), "n"), ["notify"]);
    let out = s.req("root", "root", 1, 0);
    assert!(host_actions(&out, "n").is_empty() && out["firings"].as_array().unwrap().is_empty());
}

#[test]
fn request_scope_refuses_crossing_and_per_turn() {
    for rp in [json!("per_turn"), json!("crossing")] {
        let mut r = user("a", "request.est_cost_usd", ">", 1.0, json!([{"action": "warn"}]), Some(rp));
        r["scope"] = json!("request");
        assert!(errors(r).iter().any(|(f, m)| f == "repeat" && m.contains("scope 'request'")));
    }
    let mut r = user("a", "request.est_cost_usd", ">", 1.0, json!([{"action": "warn"}]), Some(json!("every_request")));
    r["scope"] = json!("request");
    assert!(errors(r).is_empty());
    let msg = &errors(user("a", "request.model", "==", 0.0, json!([{"action": "warn"}]), Some(json!("crossing"))))[0].1;
    assert!(!msg.contains("  "), "no run of spaces: {msg}");
}

#[test]
fn a_changed_metric_starts_the_levels_over() {
    let r1 = user("w", "session.cost_usd", ">=", 10.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    let mut s = S::new(json!([r1]));
    s.spend("r", "r", 12.0);
    assert_eq!(warns(&s.req("r", "r", 1, 0), "w").len(), 1);
    // same id and threshold, another metric: request count 12 of 10 is level 0 of a new watch
    let r2 = user("w", "session.requests", ">=", 1.0, json!([{"action": "warn"}]), Some(json!("crossing")));
    s.e.load_rules(&json!([r2]).to_string()).unwrap();
    assert_eq!(warns(&s.req("r", "r", 2, 0), "w").len(), 1);
}

#[test]
fn limits_keep_a_non_default_repeat_and_round_trip() {
    let settings = json!({"session_usd": [20.0, null, true, {"mode": "every_request"}],
                          "loop": [3.0, null, true, "per_turn"],
                          "day_usd": [100.0, 150.0, true]});
    let rules = rules_from_limits(&settings.to_string()).unwrap();
    let limits: Value = serde_json::from_str(&cc_rules::limits_from_rules(&rules).unwrap()).unwrap();
    assert_eq!(limits["session_usd"], json!([20.0, null, true, {"mode": "every_request"}]));
    assert_eq!(limits["loop"], json!([3.0, null, true, {"mode": "per_turn"}]));
    assert_eq!(limits["day_usd"], json!([100.0, 150.0, true]), "the default repeat is not repeated");
    // rules -> limits -> rules is the identity
    assert_eq!(rules_from_limits(&limits.to_string()).unwrap(), rules);
    let defaults = rules_from_limits("{}").unwrap();
    assert_eq!(rules_from_limits(&cc_rules::limits_from_rules(&defaults).unwrap()).unwrap(), defaults);
}

#[test]
fn turn_zero_means_no_per_turn_hold() {
    // a host that never sends turn_seq: per_turn acts on every request, crossing still warns once per level
    let mut s = S::new(json!([user("p", "session.requests", ">=", 1.0, json!([{"action": "warn"}]), Some(json!("per_turn")))]));
    for _ in 0..3 {
        assert_eq!(warns(&s.req("r", "r", 0, 0), "p").len(), 1);
    }
    let mut s = S::new(json!([]));
    s.spend("r", "r", 25.0);
    assert_eq!(warns(&s.req("r", "r", 0, 0), "session_usd").len(), 1);
    assert!(warns(&s.req("r", "r", 0, 0), "session_usd").is_empty());
    s.spend("r", "r", 20.0); // $45: the next level, in the same (unknown) turn
    assert_eq!(warns(&s.req("r", "r", 0, 0), "session_usd").len(), 1);
}
