//! RuleEngine behaviour beyond guard parity: user-rule metrics on the engine state, deferred blocks, tick rules,
//! cooldown/shadow bookkeeping and table bounds.
use cc_rules::{fingerprint_of_pieces, Fingerprint, Outcome, RequestCtx, RuleEngine, UsageCtx};
use serde_json::{json, Value};
use std::collections::HashMap;

const T0: f64 = 1_791_779_400.0;
const ROOT: &str = "root-1";
const OPUS: &str = "claude-opus-5-5";
const SONNET: &str = "claude-sonnet-5-5";

#[test]
fn firings_pin_the_exact_rule_revision_even_when_integer_versions_repeat() {
    let mut rule = json!({"id":"revision_test","on":"before_request","scope":"request",
        "when":{"metric":"request.max_tokens","op":">=","value":1},"then":[{"action":"warn"}]});
    let engine = engine(json!([rule.clone()]));
    let first = engine.before_request(&req(ROOT, ROOT, T0), &mut json!({"max_tokens":64}));
    assert!(fired(&first, "revision_test").unwrap().rule_digest.is_none());
    let key = [7; 32];
    engine.set_revision_key(key);
    let current = engine.rules().into_iter().find(|r| r.id == "revision_test").unwrap();
    let expected = cc_rules::history::digest(&key, &current);
    let first = engine.before_request(&req(ROOT, ROOT, T0+1.0), &mut json!({"max_tokens":64}));
    assert_eq!(fired(&first, "revision_test").unwrap().rule_digest.as_deref(), Some(expected.as_str()));
    rule["when"]["value"] = json!(2);
    engine.load_rules(&json!([rule]).to_string()).unwrap();
    let second = engine.before_request(&req(ROOT, ROOT, T0+2.0), &mut json!({"max_tokens":64}));
    let second = fired(&second, "revision_test").unwrap();
    assert_eq!(second.rule_version, 1);
    assert_ne!(second.rule_digest.as_deref(), Some(expected.as_str()));
    assert_eq!(fired(&first, "revision_test").unwrap().rule_digest.as_deref(), Some(expected.as_str()));
}

fn prices() -> String {
    json!({
        "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_write": 5.0},
        "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cached_input": 0.2, "cache_write": 2.5},
    })
    .to_string()
}

fn engine(rules: Value) -> RuleEngine {
    let e = RuleEngine::new(10_000);
    e.set_prices(&prices()).unwrap();
    e.load_rules(&rules.to_string()).unwrap();
    e
}

fn req(run: &str, root: &str, now: f64) -> RequestCtx {
    RequestCtx {
        run_id: run.into(),
        root_run_id: root.into(),
        turn_seq: 1,
        conv: "c1".into(),
        model: OPUS.into(),
        body_bytes: 4000,
        request_id: format!("r-{now}"),
        now,
        ..Default::default()
    }
}

fn usage(run: &str, root: &str, now: f64, u: Value) -> UsageCtx {
    UsageCtx {
        run_id: run.into(),
        root_run_id: root.into(),
        model: OPUS.into(),
        conv: Some("c1".into()),
        usage: u,
        body_bytes: 4000,
        now,
        ..Default::default()
    }
}

fn u(inp: i64, out: i64, cr: i64, cw: i64, cw1h: i64) -> Value {
    json!({"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
           "cache_creation": {"ephemeral_1h_input_tokens": cw1h, "ephemeral_5m_input_tokens": cw - cw1h}})
}

fn fired<'a>(out: &'a Outcome, id: &str) -> Option<&'a cc_rules::Firing> {
    out.firings.iter().find(|f| f.rule_id == id)
}

fn fp(model: &str, n: usize) -> Fingerprint {
    let pieces: Vec<(i64, String)> = (0..n as i64).map(|i| (i, format!("message {i}"))).collect();
    fingerprint_of_pieces(model, "system", "tools", &pieces)
}

#[test]
fn session_cost_metric_includes_the_preboot_base() {
    let e = engine(json!([{"id": "big", "on": "before_request", "when": {"metric": "session.cost_usd", "op": ">=", "value": 190.0},
                           "then": [{"action": "warn"}]}]));
    e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null);
    e.set_base(ROOT, 189.9, 3, HashMap::from([(ROOT.to_string(), 189.9)]));
    let quiet = e.before_request(&req(ROOT, ROOT, T0 + 1.0), &mut Value::Null);
    assert!(fired(&quiet, "big").is_none(), "189.9 alone is under the rule");
    // the restart case from the review focus: the built-in session warning also sees the base (it warns once on
    // crossing, here at $189.90, and not again at the same doubling level)
    let qg = quiet.guard.as_ref().unwrap();
    assert!(qg.findings.iter().any(|x| x.kind == "session_usd"), "$190 session must not look like $0");
    // $0.22 live: 50k input + 1k output on Opus
    e.after_response(&usage(ROOT, ROOT, T0 + 2.0, u(50_000, 1000, 0, 0, 0)));
    let out = e.before_request(&req(ROOT, ROOT, T0 + 3.0), &mut Value::Null);
    let f = fired(&out, "big").expect("base + live crosses $190");
    let v = f.matched["session.cost_usd"].as_f64().unwrap();
    assert!((v - 190.12).abs() < 1e-9, "{v}");
    let g = out.guard.unwrap();
    assert!(g.findings.iter().any(|x| x.kind == "big" && x.action == "warn"));
    assert!(g.events.iter().any(|x| x.kind == "big"));
    assert!(!g.findings.iter().any(|x| x.kind == "session_usd"), "same level: not repeated");
}

#[test]
fn cache_loss_metric_matches_the_cache_step() {
    let e = engine(json!([{"id": "loss", "on": "before_request", "when": {"all": [
        {"metric": "request.cache_loss_usd", "op": ">", "value": 0.1},
        {"metric": "request.cache_loss_cause", "op": "starts_with", "value": "model changed"}]},
        "then": [{"action": "warn", "message": "costly switch"}]}]));
    let mut r = req(ROOT, ROOT, T0);
    r.fingerprint = Some(fp(OPUS, 3));
    let first = e.before_request(&r, &mut Value::Null);
    assert!(fired(&first, "loss").is_none());
    let mut uc = usage(ROOT, ROOT, T0 + 1.0, u(50, 300, 0, 200_000, 0));
    uc.fingerprint = Some(fp(OPUS, 3));
    e.after_response(&uc);
    let mut r = req(ROOT, ROOT, T0 + 30.0);
    r.model = SONNET.into();
    r.fingerprint = Some(fp(SONNET, 4));
    let out = e.before_request(&r, &mut Value::Null);
    let f = fired(&out, "loss").expect("the switch re-caches 200k tokens");
    let g = out.guard.as_ref().unwrap();
    let loss = f.matched["request.cache_loss_usd"].as_f64().unwrap();
    assert_eq!(cc_rules::pyfmt::py_round(loss, 4), g.cache["detail"]["usd"].as_f64().unwrap(), "the step shows it rounded");
    assert!(g.findings.iter().any(|x| x.kind == "loss" && x.message.contains("costly switch")));
    // a predicted hit reports zero loss
    let mut r = req(ROOT, ROOT, T0 + 31.0);
    r.fingerprint = Some(fp(OPUS, 5));
    let hit = e.before_request(&r, &mut Value::Null);
    assert!(fired(&hit, "loss").is_none());
}

#[test]
fn loop_repeats_on_tool_call_and_the_block_waits_for_the_next_request() {
    let e = engine(json!([{"id": "loop3", "on": "tool_call", "scope": "subagent",
        "when": {"metric": "tool.loop_repeats", "op": ">=", "value": 3}, "then": [{"action": "block", "message": "stop looping"}]}]));
    e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null);
    for i in 0..2 {
        let out = e.tool_call(ROOT, &format!("t{i}"), "Bash", "h1", T0 + 1.0 + i as f64);
        assert!(out.firings.is_empty());
    }
    let out = e.tool_call(ROOT, "t9", "Read", "other", T0 + 3.0);
    assert!(out.firings.is_empty());
    let out = e.tool_call(ROOT, "t2", "Bash", "h1", T0 + 4.0);
    let f = fired(&out, "loop3").expect("third identical call in the window");
    assert_eq!(f.matched["tool.loop_repeats"], json!(3.0));
    assert!(out.block.is_none(), "a block on tool_call waits for the next request");
    let next = e.before_request(&req(ROOT, ROOT, T0 + 5.0), &mut Value::Null);
    assert_eq!(next.block.as_ref().map(|b| b.rule_id.as_str()), Some("loop3"));
    assert_eq!(next.block.as_ref().unwrap().outcome, "applied");
    assert_eq!(fired(&next, "loop3").unwrap().outcome, "applied", "recorded as applied, not a second 'done'");
    assert_eq!(f.outcome, "done", "the tool_call outcome keeps the original firing");
    let g = next.guard.unwrap();
    assert_eq!(g.block.as_ref().map(|b| b.kind.as_str()), Some("loop3"));
    assert!(g.block.unwrap().message.starts_with("AgentQila guard: stop looping — "));
    // applied once, then cleared
    let after = e.before_request(&req(ROOT, ROOT, T0 + 6.0), &mut Value::Null);
    assert!(after.block.is_none());
}

#[test]
fn requests_per_min_counts_a_sliding_minute() {
    let e = engine(json!([{"id": "fast", "on": "before_request",
        "when": {"metric": "session.requests_per_min", "op": ">=", "value": 3}, "then": [{"action": "warn"}]}]));
    assert!(fired(&e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null), "fast").is_none());
    assert!(fired(&e.before_request(&req(ROOT, ROOT, T0 + 10.0), &mut Value::Null), "fast").is_none());
    let out = e.before_request(&req(ROOT, ROOT, T0 + 20.0), &mut Value::Null);
    assert_eq!(fired(&out, "fast").unwrap().matched["session.requests_per_min"], json!(3.0));
    // 70 s later only the request at +20 and this one are inside the minute
    let out = e.before_request(&req(ROOT, ROOT, T0 + 75.0), &mut Value::Null);
    assert!(fired(&out, "fast").is_none());
}

#[test]
fn tick_rule_fires_once_per_cooldown_for_an_idle_warm_session_only() {
    let e = engine(json!([{"id": "idle", "on": "tick", "scope": "session", "cooldown_s": 120,
        "when": {"metric": "session.idle_s", "op": ">=", "value": 3300}, "then": [{"action": "notify", "channel": "desk"}]}]));
    // warm: Claude Code, 1-hour cache write; cold: 5-minute cache write
    e.before_request(&req("warm", "warm", T0), &mut Value::Null);
    let mut w = usage("warm", "warm", T0 + 1.0, u(10, 10, 0, 50_000, 50_000));
    w.client = "claude_code".into();
    e.after_response(&w);
    e.before_request(&req("cold", "cold", T0), &mut Value::Null);
    e.after_response(&usage("cold", "cold", T0 + 1.0, u(10, 10, 0, 50_000, 0)));

    assert!(e.tick(T0 + 1000.0).firings.is_empty(), "not idle long enough");
    let out = e.tick(T0 + 3301.0);
    let keys: Vec<&str> = out.firings.iter().map(|f| f.scope_key.as_str()).collect();
    assert_eq!(keys, ["warm"]);
    assert_eq!(out.actions.len(), 1);
    assert_eq!(out.actions[0].action, "notify");
    assert!(e.tick(T0 + 3331.0).firings.is_empty(), "inside the cooldown");
    let again = e.tick(T0 + 3425.0);
    assert_eq!(again.firings.len(), 1, "the cooldown has passed and the cache is still warm");
    assert!(e.tick(T0 + 3605.0).firings.is_empty(), "the 1-hour cache has expired: cold");
}

#[test]
fn shadow_rules_have_their_own_cooldown_and_do_not_act() {
    let e = engine(json!([
        {"id": "sh", "mode": "shadow", "on": "before_request", "cooldown_s": 60,
         "when": {"metric": "request.est_cost_usd", "op": ">", "value": 0}, "then": [{"action": "block"}]},
        {"id": "en", "on": "before_request", "cooldown_s": 60,
         "when": {"metric": "request.est_cost_usd", "op": ">", "value": 0}, "then": [{"action": "warn"}]}]));
    let out = e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null);
    assert_eq!(fired(&out, "sh").unwrap().outcome, "shadow");
    assert!(out.block.is_none() && out.guard.as_ref().unwrap().block.is_none());
    assert!(fired(&out, "en").is_some());
    let out = e.before_request(&req(ROOT, ROOT, T0 + 30.0), &mut Value::Null);
    assert!(out.firings.is_empty(), "both on cooldown, each on its own track");
    let out = e.before_request(&req(ROOT, ROOT, T0 + 61.0), &mut Value::Null);
    assert_eq!(out.firings.len(), 2);
}

#[test]
fn overridden_firings_do_not_start_a_cooldown_and_blocks_override_edits() {
    let e = engine(json!([
        {"id": "sw", "on": "before_request", "cooldown_s": 600, "priority": 10,
         "when": {"metric": "request.model", "op": "==", "value": OPUS}, "then": [{"action": "switch_model", "to": SONNET}]},
        {"id": "stop-big", "on": "before_request", "priority": 50,
         "when": {"metric": "request.input_tokens_est", "op": ">", "value": 100000}, "then": [{"action": "block"}]}]));
    let mut big = req(ROOT, ROOT, T0);
    big.body_bytes = 800_000;
    let out = e.before_request(&big, &mut Value::Null);
    assert_eq!(out.block.as_ref().unwrap().rule_id, "stop-big");
    assert_eq!(fired(&out, "sw").unwrap().outcome, "overridden");
    assert_eq!(out.edits[0].outcome, "overridden");
    // the switch did not happen, so it is not on cooldown (a turn start: switch_model only acts there)
    let body = json!({"model": OPUS, "messages": [{"role": "user", "content": "hi"}]});
    let out = e.before_request(&RequestCtx { starts_turn: true, ..req(ROOT, ROOT, T0 + 1.0) }, &mut body.clone());
    assert_eq!(out.edits.len(), 1);
    assert_eq!(out.edits[0].outcome, "done");
    // ... and now it is
    let out = e.before_request(&RequestCtx { starts_turn: true, ..req(ROOT, ROOT, T0 + 2.0) }, &mut body.clone());
    assert!(out.edits.is_empty());
}

#[test]
fn builtin_block_overrides_user_edits() {
    let e = engine(json!([
        {"id": "builtin.session_turns.block", "on": "before_request",
         "when": {"metric": "session.turns", "op": ">=", "value": 2}, "then": [{"action": "block"}]},
        {"id": "sw", "on": "before_request",
         "when": {"metric": "request.model", "op": "==", "value": OPUS}, "then": [{"action": "switch_model", "to": SONNET}]}]));
    let mut r = req(ROOT, ROOT, T0);
    r.turn_seq = 2;
    let out = e.before_request(&r, &mut Value::Null);
    assert_eq!(out.block.as_ref().unwrap().rule_id, "builtin.session_turns.block");
    assert_eq!(out.guard.as_ref().unwrap().block.as_ref().unwrap().kind, "session_turns");
    assert_eq!(out.edits[0].outcome, "overridden");
}

#[test]
fn disabled_and_filtered_rules_are_not_evaluated() {
    let e = engine(json!([
        {"id": "off", "enabled": false, "on": "before_request",
         "when": {"metric": "request.est_cost_usd", "op": ">=", "value": 0}, "then": [{"action": "warn"}]},
        {"id": "cc-only", "on": "before_request", "filters": {"client": ["claude_code"]},
         "when": {"metric": "request.est_cost_usd", "op": ">=", "value": 0}, "then": [{"action": "warn"}]}]));
    let out = e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null);
    assert!(out.firings.is_empty());
    let mut r = req(ROOT, ROOT, T0 + 1.0);
    r.client = "claude_code".into();
    let out = e.before_request(&r, &mut Value::Null);
    assert!(fired(&out, "cc-only").is_some() && fired(&out, "off").is_none());
}

#[test]
fn invalid_rule_sets_never_replace_the_active_one() {
    let e = engine(json!([{"id": "a", "on": "before_request",
        "when": {"metric": "request.est_cost_usd", "op": ">=", "value": 0}, "then": [{"action": "warn"}]}]));
    let bad = json!([{"id": "b", "on": "tool_call", "when": {"all": []}, "then": [{"action": "switch_model", "to": "x"}]}]);
    let errs = e.load_rules(&bad.to_string()).unwrap_err();
    assert!(errs.iter().any(|x| x.field == "when.all" && x.message == "group must not be empty"), "{errs:?}");
    assert!(errs.iter().any(|x| x.field == "then[0].action"));
    let bad_builtin = json!([{"id": "builtin.nope", "on": "before_request",
        "when": {"metric": "session.turns", "op": ">=", "value": 1}, "then": [{"action": "warn"}]}]);
    assert_eq!(e.load_rules(&bad_builtin.to_string()).unwrap_err()[0].field, "id");
    let lost_threshold = json!([{"id": "builtin.session_usd", "on": "before_request",
        "when": {"metric": "session.turns", "op": ">=", "value": 1}, "then": [{"action": "warn"}]}]);
    assert_eq!(e.load_rules(&lost_threshold.to_string()).unwrap_err()[0].field, "when");
    let out = e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null);
    assert!(fired(&out, "a").is_some(), "the previous set is still active");
    let ids: Vec<String> = e.rules().into_iter().map(|r| r.id).collect();
    assert_eq!(ids.len(), 26, "15 guard built-ins + 9 moderation built-ins + the quota rule + the user rule: {ids:?}");
}

#[test]
fn rules_from_limits_maps_settings_to_rules() {
    let rules: Value = serde_json::from_str(
        &cc_rules::rules_from_limits(r#"{"session_usd": [1.5, 3, true], "loop": {"warn": null, "block": 4}, "day_usd": [10, null, false]}"#)
            .unwrap(),
    )
    .unwrap();
    let by_id = |id: &str| rules.as_array().unwrap().iter().find(|r| r["id"] == id).unwrap().clone();
    assert_eq!(by_id("builtin.session_usd")["when"]["value"], json!(1.5));
    assert_eq!(by_id("builtin.session_usd.block")["when"]["value"], json!(3.0));
    assert_eq!(by_id("builtin.loop")["when"]["value"], Value::Null, "no warn level: an explicit null");
    assert_eq!(by_id("builtin.loop")["enabled"], json!(true), "enabled is the Limit's, not the level's");
    assert_eq!(by_id("builtin.day_usd")["enabled"], json!(false));
    assert_eq!(by_id("builtin.day_usd")["when"]["value"], json!(10.0), "a disabled limit keeps its levels");
    assert_eq!(by_id("builtin.subagent_usd")["when"]["value"], json!(5.0));
    assert_eq!(by_id("builtin.stopped")["enabled"], Value::Null, "enabled by default");
    assert!(cc_rules::rules_from_limits(r#"{"nope": [1, 2, true]}"#).is_err());
    let e = RuleEngine::new(10);
    assert_eq!(e.load_rules(&rules.to_string()).unwrap().builtin, 25, "15 guard + 9 moderation built-ins + the quota rule");
    for r in e.rules() {
        assert!(cc_rules::describe(&r).starts_with("Before each request, if "), "{}", cc_rules::describe(&r));
    }
    let loop_warn = e.rules().into_iter().find(|r| r.id == "builtin.loop").unwrap();
    assert!(cc_rules::describe(&loop_warn).contains("not set"), "{}", cc_rules::describe(&loop_warn));
}

fn as_limits(v: &Value) -> Vec<(String, Option<f64>, Option<f64>, bool)> {
    let mut out: Vec<_> = v
        .as_object()
        .unwrap()
        .iter()
        .map(|(k, l)| (k.clone(), l[0].as_f64(), l[1].as_f64(), l[2].as_bool().unwrap()))
        .collect();
    out.sort_by(|a, b| a.0.cmp(&b.0));
    out
}

fn merged(settings: &Value) -> Value {
    let mut m = cc_rules::builtin::default_limits();
    for (k, v) in settings.as_object().unwrap() {
        m[k] = v.clone();
    }
    m
}

fn round_trip(settings: &Value) -> Value {
    let rules = cc_rules::rules_from_limits(&settings.to_string()).unwrap();
    serde_json::from_str(&cc_rules::limits_from_rules(&rules).unwrap()).unwrap()
}

#[test]
fn limits_to_rules_to_limits_is_the_identity() {
    let levels = [Value::Null, json!(0.5), json!(30)];
    let mut cases = 0;
    for kind in cc_rules::builtin::KINDS {
        for w in &levels {
            for b in &levels {
                for en in [true, false] {
                    let s = json!({ kind: [w, b, en] });
                    assert_eq!(as_limits(&round_trip(&s)), as_limits(&merged(&s)), "{s}");
                    cases += 1;
                }
            }
        }
    }
    assert_eq!(cases, 7 * 18);
    // every settings combination in the recorded vectors (scenario settings and settings snapshots)
    let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/guard_vectors.json");
    let v: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut seen = 0;
    for scn in v["scenarios"].as_array().unwrap() {
        let mut all = vec![scn["settings"].clone()];
        for st in scn["steps"].as_array().unwrap() {
            if st["op"] == "apply_snapshot" && !st["args"]["settings"].is_null() {
                all.push(st["args"]["settings"].clone());
            }
        }
        for s in all {
            assert_eq!(as_limits(&round_trip(&s)), as_limits(&merged(&s)), "{s}");
            seen += 1;
        }
    }
    assert!(seen > 20, "{seen}");
    // two rules edited apart: the scope reads enabled, the disabled rule's level as None
    let mut rules: Value = serde_json::from_str(&cc_rules::rules_from_limits(r#"{"session_usd": [1, 2, true]}"#).unwrap()).unwrap();
    for r in rules.as_array_mut().unwrap() {
        if r["id"] == "builtin.session_usd.block" {
            r["enabled"] = json!(false);
        }
    }
    let back: Value = serde_json::from_str(&cc_rules::limits_from_rules(&rules.to_string()).unwrap()).unwrap();
    assert_eq!(back["session_usd"], json!([1.0, null, true]));
}

#[test]
fn builtin_rules_keep_their_canonical_shape() {
    let e = RuleEngine::new(10);
    let warn = || json!({"id": "builtin.session_usd", "on": "before_request", "scope": "session",
                         "when": {"metric": "session.cost_usd", "op": ">=", "value": 20}, "then": [{"action": "warn"}]});
    let field_of = |rule: Value| -> Vec<String> {
        e.load_rules(&json!([rule]).to_string()).unwrap_err().into_iter().map(|x| x.field).collect()
    };
    let with = |k: &str, v: Value| {
        let mut r = warn();
        r[k] = v;
        r
    };
    // allowed: name, enabled, mode, filters, priority, a threshold change, and the extras
    let mut ok = with("name", json!("Session $"));
    ok["mode"] = json!("shadow");
    ok["enabled"] = json!(false);
    ok["filters"] = json!({"client": ["claude_code"]});
    ok["then"] = json!([{"action": "warn"}, {"action": "notify", "channel": "ops"}, {"action": "tag", "label": "big"},
                        {"action": "audit"}, {"action": "advisor_note", "text": "x"}]);
    e.load_rules(&json!([ok]).to_string()).unwrap();
    // rejected, each with its field
    assert_eq!(field_of(with("when", json!({"all": [{"metric": "session.cost_usd", "op": ">=", "value": 20},
                                                    {"metric": "request.model", "op": "==", "value": "x"}]}))), ["when"]);
    assert_eq!(field_of(with("when", json!({"any": [{"metric": "session.cost_usd", "op": ">=", "value": 20}]}))), ["when"]);
    assert_eq!(field_of(with("when", json!({"metric": "session.cost_usd", "op": ">", "value": 20}))), ["when"]);
    assert_eq!(field_of(with("scope", json!("day"))), ["scope"]);
    assert_eq!(field_of(with("cooldown_s", json!(60))), ["cooldown_s"]);
    assert_eq!(field_of(with("once", json!(true))), ["once"]);
    assert_eq!(field_of(with("then", json!([{"action": "block"}]))), ["then[0]"], "warn<->block swap");
    assert_eq!(field_of(with("then", json!([{"action": "warn", "message": "mine"}]))), ["then[0]"]);
    assert_eq!(field_of(with("then", json!([{"action": "warn"}, {"action": "stop_session"}]))), ["then[1].action"]);
    assert_eq!(field_of(with("then", json!([{"action": "warn"}, {"action": "switch_model", "to": "m"}]))), ["then[1].action"]);
    let cache_block = json!({"id": "builtin.cache_loss_usd.block", "on": "before_request", "scope": "request",
                             "when": {"metric": "request.cache_loss_usd", "op": ">=", "value": 1}, "then": [{"action": "block"}]});
    assert_eq!(field_of(cache_block), ["when"], "the model-switch leaf is part of the block rule");
    let stopped = json!({"id": "builtin.stopped", "on": "before_request",
                         "when": {"metric": "request.stopped", "op": "!=", "value": true}, "then": [{"action": "block"}]});
    assert_eq!(field_of(stopped), ["when"]);
}

#[test]
fn builtin_extras_run_when_the_builtin_records_an_event() {
    let e = engine(json!([{"id": "builtin.session_turns", "on": "before_request", "scope": "session",
        "when": {"metric": "session.turns", "op": ">=", "value": 2},
        "then": [{"action": "warn"}, {"action": "notify", "channel": "ops"}, {"action": "tag", "label": "long"}]}]));
    let mut r = req(ROOT, ROOT, T0);
    r.turn_seq = 2;
    let out = e.before_request(&r, &mut Value::Null);
    let names: Vec<&str> = out.actions.iter().map(|a| a.action.as_str()).collect();
    assert_eq!(names, ["notify", "tag"]);
    assert!(out.actions.iter().all(|a| a.rule_id == "builtin.session_turns"));
    assert_eq!(fired(&out, "builtin.session_turns").unwrap().outcome, "done");
    // the same occurrence again: no new event, so no second notify
    let again = e.before_request(&r, &mut Value::Null);
    assert!(again.actions.is_empty() && again.guard.unwrap().events.is_empty());
}

#[test]
fn request_scoped_blocks_on_tick_are_rejected() {
    let e = RuleEngine::new(10);
    let bad = json!([{"id": "t", "on": "tick", "scope": "request",
        "when": {"metric": "global.requests", "op": ">=", "value": 1}, "then": [{"action": "warn"}, {"action": "stop_session"}]}]);
    let errs = e.load_rules(&bad.to_string()).unwrap_err();
    assert_eq!(errs.len(), 1, "{errs:?}");
    assert_eq!(errs[0].field, "then[1].action");
    assert!(errs[0].message.contains("can never apply"));
    let ok = json!([{"id": "t", "on": "tick", "scope": "session",
        "when": {"metric": "global.requests", "op": ">=", "value": 1}, "then": [{"action": "block"}]}]);
    e.load_rules(&ok.to_string()).unwrap();
}

#[test]
fn every_table_stays_within_max_tracked() {
    let cap = 3;
    let e = RuleEngine::new(cap);
    e.set_prices(&prices()).unwrap();
    e.load_rules(
        &json!([
            {"id": "w", "on": "before_request", "when": {"metric": "request.est_cost_usd", "op": ">=", "value": 0},
             "then": [{"action": "warn"}]},
            {"id": "b", "on": "tool_result", "scope": "subagent",
             "when": {"metric": "tool.consecutive_errors", "op": ">=", "value": 1}, "then": [{"action": "block"}]},
            {"id": "builtin.session_usd", "on": "before_request",
             "when": {"metric": "session.cost_usd", "op": ">=", "value": 0}, "then": [{"action": "warn"}]},
            {"id": "builtin.loop.block", "on": "before_request", "scope": "subagent",
             "when": {"metric": "tool.loop_repeats", "op": ">=", "value": 2}, "then": [{"action": "block"}]},
            {"id": "builtin.cache_loss_usd", "on": "before_request", "scope": "request",
             "when": {"metric": "request.cache_loss_usd", "op": ">=", "value": 0}, "then": [{"action": "warn"}]}])
        .to_string(),
    )
    .unwrap();
    let mut now = T0;
    for i in 0..20 {
        let root = format!("root-{i}");
        let child = format!("child-{i}");
        for (run, conv) in [(&root, "c1"), (&child, "s1"), (&root, "c2")] {
            now += 1.0;
            let mut r = req(run, &root, now);
            r.conv = conv.into();
            r.tool_use_id = format!("spawn-{i}");
            r.fingerprint = Some(fp(OPUS, 2));
            e.before_request(&r, &mut Value::Null);
            let mut uc = usage(run, &root, now + 0.5, u(100, 10, 0, 1000, 0));
            uc.conv = Some(conv.into());
            uc.fingerprint = Some(fp(OPUS, 2));
            e.after_response(&uc);
        }
        for j in 0..400 {
            e.tool_call(&root, &format!("t{i}-{j}"), "Bash", &format!("h{}", j % 3), now);
        }
        for j in 0..400 {
            e.tool_result(&root, &format!("t{i}-{j}"), true, now);
        }
        for j in 0..300 {
            e.tool_call(&root, &format!("d{i}-{j}"), "Read", &format!("distinct-{j}"), now);
        }
        for j in 0..9 {
            e.tool_call(&root, &format!("l{i}-{j}"), "Bash", "same", now);
        }
        // a 6-minute gap: expiry warnings for every conversation; the loop block (one-shot) fires
        now += 400.0;
        let mut r = req(&root, &root, now);
        r.fingerprint = Some(fp(OPUS, 3));
        e.before_request(&r, &mut Value::Null);
        // a failed result after the request: its block waits for the next request
        e.tool_call(&root, &format!("f{i}"), "Bash", "fail", now);
        e.tool_result(&root, &format!("f{i}"), true, now);
    }
    let sizes = e.table_sizes();
    for (table, n) in &sizes {
        let limit = if table.starts_with("run_") { 256 } else { cap };
        assert!(*n <= limit, "{table}: {n} > {limit} ({sizes:?})");
    }
    for table in ["runs", "convs", "emitted", "released", "counts", "spawns", "expiry_warned", "firings", "pending_blocks"] {
        assert!(sizes[table] > 0, "{table} was never filled ({sizes:?})");
    }
    assert_eq!(sizes["run_loop_occ_max"], 256, "per-run loop occurrences are capped");
    // 309 calls awaiting results were capped at 256; the last failed result then took one out
    assert_eq!(sizes["run_pending_max"], 255, "per-run pending calls are capped");
}


// ---------------------------------------------------------------- restored conversations (C3 R3, CR17)

fn restored_req(now: f64, model: &str) -> RequestCtx {
    RequestCtx { model: model.into(), fingerprint: Some(fp(model, 4)), ..req(ROOT, ROOT, now) }
}

#[test]
fn engine_restored_conversation_predicts_warm_within_its_ttl() {
    let e = engine(json!([]));
    e.restore_conversation("", "c1", T0 - 120.0, false, OPUS);
    let out = e.before_request(&restored_req(T0, OPUS), &mut Value::Null);
    let cache = &out.guard.as_ref().unwrap().cache;
    assert_eq!(cache["action"], "passed");
    assert_eq!(cache["detail"]["restored"], true);
    assert!(cache["note"].as_str().unwrap().starts_with("warm: restored from the compile checkpoint, last call 120s ago"));
}

#[test]
fn engine_restored_conversation_past_its_ttl_or_on_another_model_is_a_first_request() {
    let e = engine(json!([]));
    e.restore_conversation("", "c1", T0 - 400.0, false, OPUS); // 5-minute cache: gone
    let out = e.before_request(&restored_req(T0, OPUS), &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["action"], "skipped");
    let e = engine(json!([]));
    e.restore_conversation("", "c1", T0 - 400.0, true, OPUS); // 1-hour cache: still warm
    let out = e.before_request(&restored_req(T0, OPUS), &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["action"], "passed");
    let e = engine(json!([]));
    e.restore_conversation("", "c1", T0 - 60.0, false, SONNET);
    let out = e.before_request(&restored_req(T0, OPUS), &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["action"], "skipped");
}

#[test]
fn engine_a_restored_conversation_that_still_misses_gets_the_restart_cause() {
    let e = engine(json!([]));
    e.restore_conversation("", "c1", T0 - 60.0, false, OPUS);
    e.before_request(&restored_req(T0, OPUS), &mut Value::Null);
    let mut miss = usage(ROOT, ROOT, T0 + 1.0, u(10, 10, 0, 40_000, 0));
    miss.fingerprint = Some(fp(OPUS, 4));
    e.after_response(&miss);
    let health = cc_rules::CheckpointHealth { healthy: true, flushed_age_s: Some(0.4) };
    let st = e.status_with(None, T0 + 2.0, Some(health));
    assert_eq!(st["checkpoint"]["restored_misses"], 1);
    assert_eq!(st["checkpoint"]["last_restored_miss"],
               "proxy restarted: the checkpoint did not restore this conversation's prefix");
    assert_eq!(st["checkpoint"]["restored"], 0, "used once");
    // the next request is predicted from the response's own cache state, as usual
    let out = e.before_request(&restored_req(T0 + 3.0, OPUS), &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["action"], "passed");
    assert!(out.guard.as_ref().unwrap().cache["detail"].get("restored").is_none());
}

#[test]
fn engine_restored_view_is_keyed_by_workspace_and_conversation() {
    // Two workspaces can carry the same conversation key: the restored view of one never answers the other.
    let e = engine(json!([]));
    e.restore_conversation("ws_a", "c1", T0 - 60.0, false, OPUS);
    let in_b = RequestCtx { workspace: "ws_b".into(), ..restored_req(T0, OPUS) };
    let out = e.before_request(&in_b, &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["action"], "skipped", "another workspace: a first request");
    let in_a = RequestCtx { workspace: "ws_a".into(), run_id: "run-a".into(), root_run_id: "run-a".into(), ..restored_req(T0, OPUS) };
    let out = e.before_request(&in_a, &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["detail"]["restored"], true);
    // A run in workspace B tracking the same conversation key does not stop workspace A's restore.
    let e = engine(json!([]));
    let mut b = usage(ROOT, ROOT, T0 - 30.0, u(10, 10, 0, 40_000, 0));
    b.workspace = "ws_b".into();
    b.fingerprint = Some(fp(OPUS, 4));
    e.after_response(&b);
    e.restore_conversation("ws_a", "c1", T0 - 60.0, false, OPUS);
    let out = e.before_request(&in_a, &mut Value::Null);
    assert_eq!(out.guard.as_ref().unwrap().cache["detail"]["restored"], true, "restored despite B's run");
    // ...and B's next response does not consume A's restored view.
    b.now = T0 - 1.0;
    e.after_response(&b);
    let health = cc_rules::CheckpointHealth { healthy: true, flushed_age_s: Some(0.4) };
    assert_eq!(e.status_with(None, T0, Some(health))["checkpoint"]["restored"], 1);
    // The same workspace already tracking the conversation: not touched (as before).
    let e = engine(json!([]));
    let mut a = usage("run-a", "run-a", T0 - 30.0, u(10, 10, 0, 40_000, 0));
    a.workspace = "ws_a".into();
    e.after_response(&a);
    e.restore_conversation("ws_a", "c1", T0 - 60.0, false, OPUS);
    let health = cc_rules::CheckpointHealth { healthy: true, flushed_age_s: Some(0.4) };
    assert_eq!(e.status_with(None, T0, Some(health))["checkpoint"]["restored"], 0);
}

#[test]
fn engine_restart_guard_relaxes_only_for_a_healthy_freshly_flushed_checkpoint() {
    let e = engine(json!([]));
    e.before_request(&restored_req(T0, OPUS), &mut Value::Null);
    let mut w = usage(ROOT, ROOT, T0 + 1.0, u(10, 10, 0, 50_000, 0));
    w.fingerprint = Some(fp(OPUS, 4));
    e.after_response(&w);
    let now = T0 + 10.0;
    assert_eq!(e.status(None, now)["safe_to_restart"], false);
    assert!(e.status(None, now).get("checkpoint").is_none(), "no checkpoint: today's status");
    let h = |healthy, age| Some(cc_rules::CheckpointHealth { healthy, flushed_age_s: age });
    for (health, safe, state) in [
        (h(true, Some(0.4)), true, "recoverable"),
        (h(true, Some(2.5)), false, "stale"),
        (h(true, None), false, "stale"),
        (h(false, Some(0.1)), false, "unhealthy"),
    ] {
        let st = e.status_with(None, now, health);
        assert_eq!(st["safe_to_restart"], safe, "{state}");
        assert_eq!(st["checkpoint"]["state"], state);
        assert_eq!(st["active_sessions"], 1, "the warm sessions are still reported");
    }
}

#[test]
fn context_facts_feed_the_kind_metrics() {
    use cc_rules::ContextFacts;
    let e = engine(json!([
        {"id": "big-table", "on": "before_request", "when": {"all": [
            {"metric": "request.context_tokens_table", "op": ">", "value": 1000}]},
         "then": [{"action": "warn", "message": "large table"}]},
        {"id": "ungranted", "on": "before_request", "when": {"all": [
            {"metric": "request.tool_outputs_ungranted", "op": ">=", "value": 1}]},
         "then": [{"action": "warn", "message": "tool output from an ungranted tool"}]},
        {"id": "no-diffs", "on": "before_request", "when": {"all": [
            {"metric": "request.context_items_diff", "op": "==", "value": 0}]},
         "then": [{"action": "warn", "message": "no diffs"}]},
    ]));
    // no facts from the host: no context metric exists, so no rule on one fires
    let none = e.before_request(&req(ROOT, ROOT, T0), &mut Value::Null);
    assert!(fired(&none, "big-table").is_none() && fired(&none, "ungranted").is_none() && fired(&none, "no-diffs").is_none());
    let facts = ContextFacts::from_json(r#"{"kinds": {"table": {"items": 2, "tokens": 1500}}, "tool_outputs_ungranted": 1}"#).unwrap();
    let mut r = req(ROOT, ROOT, T0 + 1.0);
    r.context = Some(facts);
    let out = e.before_request(&r, &mut Value::Null);
    assert_eq!(fired(&out, "big-table").unwrap().matched["request.context_tokens_table"], json!(1500));
    assert!(fired(&out, "ungranted").is_some());
    // a kind the request has none of counts 0
    assert!(fired(&out, "no-diffs").is_some());
}

// ---------------------------------------------------------------- workspace-keyed conversations (C3 R3 SO24)

#[test]
fn conversation_state_is_keyed_by_workspace() {
    // The same run id and conversation key in two workspaces (two tenants sending the same first message through a
    // host that names runs itself) are two conversations: A's cache state never predicts B's request.
    let e = engine(json!([]));
    let in_ws = |ws: &str, now: f64, model: &str, n: usize| RequestCtx {
        workspace: ws.into(),
        model: model.into(),
        fingerprint: Some(fp(model, n)),
        ..req(ROOT, ROOT, now)
    };
    e.before_request(&in_ws("ws_a", T0, OPUS, 3), &mut Value::Null);
    let mut ua = usage(ROOT, ROOT, T0 + 1.0, u(50, 300, 0, 200_000, 0));
    ua.workspace = "ws_a".into();
    ua.fingerprint = Some(fp(OPUS, 3));
    e.after_response(&ua);
    assert_eq!(e.conversation_uses_1h_in("ws_a", ROOT, "c1"), Some(false));
    assert_eq!(e.conversation_uses_1h_in("ws_b", ROOT, "c1"), None, "B has no state of its own");
    // a model switch in B: B has never had a response, so this is B's first request, not A's re-cache
    let out_b = e.before_request(&in_ws("ws_b", T0 + 30.0, SONNET, 4), &mut Value::Null);
    let cb = &out_b.guard.as_ref().unwrap().cache;
    assert_eq!(cb["action"], "skipped", "B predicts nothing from A: {cb}");
    // the same switch in A is A's cache loss
    let out_a = e.before_request(&in_ws("ws_a", T0 + 31.0, SONNET, 4), &mut Value::Null);
    let ca = &out_a.guard.as_ref().unwrap().cache;
    assert_ne!(ca["action"], "skipped", "A's own state predicts the miss: {ca}");
    assert!(ca["note"].as_str().unwrap_or("").contains("model"), "{ca}");
    // local mode (workspace "") keeps the two-part lookup
    assert_eq!(e.conversation_uses_1h(ROOT, "c1"), None);
    assert_eq!(e.table_sizes()["convs"], 1);
}

fn hist(model: &str, n: usize, changed: Option<usize>) -> Fingerprint {
    let pieces: Vec<(i64, String)> =
        (0..n as i64).map(|i| (i, if Some(i as usize) == changed { format!("CHANGED {i:04}") } else { format!("message {i:04}") })).collect();
    fingerprint_of_pieces(model, "system", "tools", &pieces)
}

#[test]
fn a_changed_history_is_priced_from_its_first_differing_piece_and_reconciled_with_the_response() {
    let e = engine(json!([{"id": "builtin.cache_loss_usd", "on": "before_request", "scope": "request",
        "when": {"metric": "request.cache_loss_usd", "op": ">=", "value": 1.0}, "then": [{"action": "warn"}]}]));
    let send = |now: f64, f: Fingerprint| {
        let mut r = req(ROOT, ROOT, now);
        r.fingerprint = Some(f);
        e.before_request(&r, &mut Value::Null)
    };
    let answer = |now: f64, cr: i64, cw: i64, f: Fingerprint| {
        let mut uc = usage(ROOT, ROOT, now, u(50, 300, cr, cw, 0));
        uc.request_id = format!("r-{}", now - 1.0);
        uc.fingerprint = Some(f);
        e.after_response(&uc)
    };
    send(T0, hist(OPUS, 100, None));
    assert!(answer(T0 + 1.0, 0, 400_000, hist(OPUS, 100, None)).cache_resolution.is_none(), "no prediction to resolve");

    // only the last previous piece changed: ~1% of the 400k prefix is written again, under the $1 threshold
    let late = send(T0 + 10.0, hist(OPUS, 101, Some(99)));
    let g = late.guard.as_ref().unwrap();
    assert_eq!(g.cache["action"], "passed", "{}", g.cache);
    assert_eq!(g.cache["detail"]["recache_tokens"], 4000);
    assert_eq!(g.cache["detail"]["first_diff_index"], 99);
    assert_eq!(g.cache["detail"]["first_diff_kind"], "other");
    assert_eq!((g.cache["detail"]["prev_pieces"].as_i64(), g.cache["detail"]["cur_pieces"].as_i64()), (Some(100), Some(101)));
    assert!(g.findings.is_empty());
    let res = answer(T0 + 11.0, 396_000, 6_000, hist(OPUS, 101, Some(99))).cache_resolution.expect("resolved");
    assert_eq!(res["resolution"], "cache_hit");
    assert_eq!(res["actual_usd"], 0.0);
    assert_eq!(res["warned"], false);

    // the first piece changed: the whole prefix is written again and warned about
    let early = send(T0 + 20.0, hist(OPUS, 102, Some(0)));
    let g = early.guard.as_ref().unwrap();
    assert_eq!(g.cache["action"], "warned");
    assert_eq!(g.cache["detail"]["recache_tokens"], 402_000);
    assert_eq!(g.cache["detail"]["first_diff_index"], 0);
    assert!(g.findings.iter().any(|f| f.kind == "cache_loss_usd" && f.message.contains("402,000 tokens")));
    // the response still read the cache: the prediction resolves as no loss
    let res = answer(T0 + 21.0, 380_000, 2_000, hist(OPUS, 102, Some(0))).cache_resolution.expect("resolved");
    assert_eq!(res["resolution"], "cache_hit");
    assert_eq!(res["warned"], true);
    assert_eq!(res["actual_usd"], 0.0);
    assert!(res["predicted_usd"].as_f64().unwrap() > 1.0);
    assert_eq!(res["prev_prefix_tokens"], 402_000);

    // a real miss: the predicted rate on what was not read
    send(T0 + 30.0, hist(OPUS, 103, Some(1)));
    let res = answer(T0 + 31.0, 0, 390_000, hist(OPUS, 103, Some(1))).cache_resolution.expect("resolved");
    assert_eq!(res["resolution"], "cache_missed");
    assert_eq!(res["actual_usd"], res["predicted_usd"], "nothing of the 382k prefix was read");
}
