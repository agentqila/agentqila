use cc_rules::*;
use serde_json::{json, Map, Value};

const EXAMPLE: &str = r#"{"id": "opus-over-50", "name": "Opus over $50 -> Sonnet", "enabled": true, "mode": "enforce",
 "on": "before_request", "scope": "session", "filters": {"client": ["claude_code"]},
 "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 50},
                  {"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
 "then": [{"action": "switch_model", "to": "claude-sonnet-5-5"}, {"action": "notify", "channel": "slack-ops"}],
 "cooldown_s": 600, "priority": 100}"#;

fn one(rule: Value) -> Result<RuleSet, Vec<RuleError>> {
    load(&json!([rule]).to_string())
}

fn base(when: Value, then: Value) -> Value {
    json!({"id": "r", "on": "before_request", "when": when, "then": then})
}

fn leaf(m: &str, op: &str, v: Value) -> Value {
    json!({"metric": m, "op": op, "value": v})
}

fn err_fields(r: Result<RuleSet, Vec<RuleError>>) -> Vec<(String, String)> {
    r.unwrap_err().into_iter().map(|e| (e.rule_id, e.field)).collect()
}

fn src(pairs: &[(&str, Value)]) -> Map<String, Value> {
    pairs.iter().map(|(k, v)| (k.to_string(), v.clone())).collect()
}

// ---- format ----

#[test]
fn parses_and_round_trips_the_spec_example() {
    let set = load(&format!("[{EXAMPLE}]")).unwrap();
    let rule = &set.rules[0];
    assert_eq!(rule.id, "opus-over-50");
    assert_eq!(rule.on, Trigger::BeforeRequest);
    assert_eq!(rule.cooldown_s, 600);
    assert_eq!(rule.then.len(), 2);
    let again = load(&serde_json::to_string(&set.rules).unwrap()).unwrap();
    assert_eq!(again.rules, set.rules);
}

#[test]
fn defaults_apply() {
    let set = one(base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]))).unwrap();
    let r = &set.rules[0];
    assert!(r.enabled && !r.once && !r.builtin);
    assert_eq!((r.mode, r.scope, r.cooldown_s, r.priority, r.version), (Mode::Enforce, Scope::Session, 0, 100, 1));
    assert_eq!(r.filters, Filters::default());
}

#[test]
fn builtin_prefix_sets_flag_and_object_form_loads() {
    let mut r = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
    r["id"] = json!("builtin.turns");
    let set = load(&json!({"rules": [r]}).to_string()).unwrap();
    assert!(set.rules[0].builtin);
}

// ---- validation ----

#[test]
fn rejects_unknown_metric() {
    let r = one(base(json!({"all": [leaf("session.turns", ">", json!(1)), leaf("session.nope", ">", json!(1))]}), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.all[1].metric".into())]);
}

#[test]
fn rejects_unknown_op() {
    let r = one(base(leaf("session.turns", "~=", json!(1)), json!([{"action": "warn"}])));
    assert!(err_fields(r).contains(&("r".into(), "when.op".into())));
}

#[test]
fn rejects_unknown_action() {
    let r = one(base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}, {"action": "explode"}])));
    assert!(err_fields(r).contains(&("r".into(), "then[1].action".into())));
}

#[test]
fn rejects_wrong_value_type_and_op_for_type() {
    let r = one(base(leaf("session.turns", ">", json!("many")), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.value".into())]);
    let r = one(base(leaf("request.model", ">", json!("a")), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.op".into())]);
    let r = one(base(leaf("session.turns", "in", json!(5)), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.value".into())]);
}

#[test]
fn rejects_request_changing_and_throttle_actions_off_before_request() {
    for action in [json!({"action": "switch_model", "to": "x"}), json!({"action": "delay", "seconds": 5}), json!({"action": "add_note", "text": "x"})] {
        let mut r = base(leaf("session.turns", ">", json!(1)), json!([action]));
        r["on"] = json!("after_response");
        assert_eq!(err_fields(one(r)), vec![("r".into(), "then[0].action".into())]);
    }
    // block/stop_session are allowed on other triggers
    let mut r = base(leaf("session.turns", ">", json!(1)), json!([{"action": "stop_session"}]));
    r["on"] = json!("after_response");
    assert!(one(r).is_ok());
}

#[test]
fn rejects_metric_not_available_on_trigger() {
    let r = one(base(leaf("tool.name", "==", json!("Bash")), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.metric".into())]);
}

#[test]
fn rejects_bad_and_long_regex() {
    let r = one(base(leaf("request.model", "matches", json!("(unclosed")), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.value".into())]);
    let long = "a".repeat(257);
    let r = one(base(leaf("request.model", "matches", json!(long)), json!([{"action": "warn"}])));
    assert_eq!(err_fields(r), vec![("r".into(), "when.value".into())]);
    let ok = "a".repeat(256);
    assert!(one(base(leaf("request.model", "matches", json!(ok)), json!([{"action": "warn"}]))).is_ok());
}

#[test]
fn rejects_too_many_rules() {
    let rules: Vec<Value> = (0..201)
        .map(|i| {
            let mut r = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
            r["id"] = json!(format!("r{i}"));
            r
        })
        .collect();
    let errs = load(&json!(rules).to_string()).unwrap_err();
    assert!(errs.iter().any(|e| e.message.contains("too many rules")));
    let ok: Vec<Value> = rules.into_iter().take(200).collect();
    assert!(load(&json!(ok).to_string()).is_ok());
}

#[test]
fn rejects_deep_nesting() {
    let mut c = leaf("session.turns", ">", json!(1));
    for _ in 0..8 {
        c = json!({"not": c});
    }
    assert!(one(base(c.clone(), json!([{"action": "warn"}]))).is_ok());
    c = json!({"not": c});
    let r = one(base(c, json!([{"action": "warn"}])));
    assert_eq!(r.unwrap_err().len(), 1);
}

#[test]
fn builtin_kind_names_are_reserved_rule_ids() {
    for id in ["session_usd", "subagent_usd", "day_usd", "session_turns", "loop", "no_progress", "cache_loss_usd", "stopped"] {
        let r = json!({"id": id, "on": "before_request", "when": leaf("session.turns", ">", json!(1)), "then": [{"action": "warn"}]});
        let errs = one(r).unwrap_err();
        assert!(errs.iter().any(|e| e.field == "id" && e.message.contains("reserved")), "{id} accepted");
    }
    assert!(one(base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]))).is_ok());
    assert!(one(json!({"id": "loops", "on": "before_request", "when": leaf("session.turns", ">", json!(1)),
                      "then": [{"action": "warn"}]})).is_ok());
}

#[test]
fn rejects_duplicate_ids_and_collects_all_errors() {
    let bad = base(leaf("nope.x", ">", json!(1)), json!([{"action": "zzz"}]));
    let errs = load(&json!([bad.clone(), bad]).to_string()).unwrap_err();
    assert!(errs.iter().any(|e| e.field == "id" && e.message.contains("duplicate")) || errs.len() >= 2);
    let two = base(leaf("nope.x", ">", json!(1)), json!([{"action": "switch_model", "to": ""}, {"action": "bogus"}]));
    let errs = one(two).unwrap_err();
    assert!(errs.len() >= 2, "{errs:?}");
    let dup = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
    let errs = load(&json!([dup.clone(), dup]).to_string()).unwrap_err();
    assert_eq!(errs.len(), 1);
    assert_eq!(errs[0].field, "id");
}

#[test]
fn rejects_bad_action_params() {
    for a in [
        json!({"action": "switch_model"}),
        json!({"action": "delay", "seconds": 61}),
        json!({"action": "add_note", "text": "x".repeat(501)}),
        json!({"action": "compress_more", "level": 9}),
        json!({"action": "rate_limit", "per_min": 0}),
        json!({"action": "warn", "bogus": 1}),
    ] {
        assert!(one(base(leaf("session.turns", ">", json!(1)), json!([a]))).is_err());
    }
}

// ---- catalogue ----

#[test]
fn catalogue_lists_every_spec_metric_and_action() {
    let c = catalogue();
    let names: Vec<&str> = c["metrics"].as_array().unwrap().iter().map(|m| m["name"].as_str().unwrap()).collect();
    let mut want: Vec<String> = [
        "model", "input_tokens_est", "est_cost_usd", "max_tokens", "tools_count", "is_subagent", "client",
        "cache_hit_predicted", "cache_loss_usd", "cache_loss_cause", "stopped",
    ]
    .iter()
    .map(|m| format!("request.{m}"))
    .collect();
    for scope in ["session", "subagent", "day", "global"] {
        for m in ["cost_usd", "turns", "requests", "subagents", "cache_misses", "retries", "duration_s", "idle_s", "requests_per_min", "cost_per_hour_usd"] {
            want.push(format!("{scope}.{m}"));
        }
    }
    for m in ["name", "loop_repeats", "consecutive_errors", "duration_s"] {
        want.push(format!("tool.{m}"));
    }
    for k in cc_rules::catalogue::CONTEXT_KINDS {
        want.push(format!("request.context_items_{k}"));
        want.push(format!("request.context_tokens_{k}"));
    }
    want.push("request.tool_outputs_ungranted".into());
    want.push("request.document_binary".into());
    for m in ["server_history", "item_references", "stored_prompt", "response_stored", "responses_unknown_fields"] {
        want.push(format!("request.{m}"));
    }
    // built-in tools as indirect-injection sources (C3 R4 RA29, RA31, RA35)
    for m in ["indirect_injection", "mcp_authorization_present", "mcp_server_ungoverned"] {
        want.push(format!("request.{m}"));
    }
    for t in cc_shape::responses::BUILTIN_TOOLS {
        want.push(format!("request.builtin_calls_{t}"));
    }
    for (c, _, _) in cc_rules::moderation::CATEGORIES {
        want.push(format!("moderation.{c}"));
    }
    want.push("workspace_requests_per_min".into());
    want.push("workspace_active_streams".into());
    for w in &want {
        assert!(names.contains(&w.as_str()), "missing {w}");
    }
    assert_eq!(names.len(), want.len());
    let actions = c["actions"].as_array().unwrap();
    assert_eq!(actions.len(), 17);
    let m = c["metrics"].as_array().unwrap().iter().find(|m| m["name"] == "moderation.hate").unwrap();
    assert_eq!(m["builtin_only"], true);
    let m = c["metrics"].as_array().unwrap().iter().find(|m| m["name"] == "workspace_active_streams").unwrap();
    assert_eq!(m["builtin_only"], true);
    let sw = actions.iter().find(|a| a["name"] == "switch_model").unwrap();
    assert_eq!(sw["changes_request"], true);
    assert_eq!(sw["cache_cost_warning"], true);
    assert_eq!(sw["triggers"], json!(["before_request"]));
    assert_eq!(c["ops"]["bool"], json!(["==", "!="]));
}

/// Every action parameter carries default/min/max/values/max_len, and those bounds are the ones validation
/// enforces: the bound itself loads, one past it is rejected, an allowed value loads, a default fills an omitted
/// optional parameter.
#[test]
fn catalogue_param_bounds_match_validation() {
    let c = catalogue();
    let mut checked = 0;
    for a in c["actions"].as_array().unwrap() {
        let name = a["name"].as_str().unwrap();
        if name == "redact" {
            continue; // only valid in builtin.moderation.* rules (tests/moderation_rules.rs)
        }
        let params = a["params"].as_array().unwrap();
        // a valid instance of the action: required params at a valid value
        let valid = |p: &Value| -> Value {
            match p["type"].as_str().unwrap() {
                "integer" => p["min"].as_u64().map(|m| json!(m.max(1))).unwrap_or(json!(1)),
                "warn|block" => json!("warn"),
                _ => json!("x"),
            }
        };
        let mut act = Map::new();
        act.insert("action".into(), json!(name));
        for p in params.iter().filter(|p| p["required"] == true) {
            act.insert(p["name"].as_str().unwrap().into(), valid(p));
        }
        let rule = |a: &Map<String, Value>| base(leaf("session.turns", ">", json!(1)), json!([Value::Object(a.clone())]));
        assert!(one(rule(&act)).is_ok(), "{name}: minimal instance rejected");
        for p in params {
            for k in ["default", "min", "max", "values", "max_len"] {
                assert!(p.get(k).is_some(), "{name}.{}: no {k}", p["name"]);
            }
            let pn = p["name"].as_str().unwrap();
            let with = |v: Value| {
                let mut x = act.clone();
                x.insert(pn.into(), v);
                one(rule(&x))
            };
            if let Some(min) = p["min"].as_u64() {
                assert!(with(json!(min)).is_ok(), "{name}.{pn}: min {min} rejected");
                if min > 0 {
                    assert!(with(json!(min - 1)).is_err(), "{name}.{pn}: below min accepted");
                }
                checked += 1;
            }
            if let Some(max) = p["max"].as_u64() {
                assert!(with(json!(max)).is_ok(), "{name}.{pn}: max {max} rejected");
                assert!(with(json!(max + 1)).is_err(), "{name}.{pn}: above max accepted");
                checked += 1;
            }
            if let Some(n) = p["max_len"].as_u64() {
                assert!(with(json!("a".repeat(n as usize))).is_ok(), "{name}.{pn}: max_len rejected");
                assert!(with(json!("a".repeat(n as usize + 1))).is_err(), "{name}.{pn}: over max_len accepted");
                checked += 1;
            }
            for v in p["values"].as_array().unwrap() {
                assert!(with(v.clone()).is_ok(), "{name}.{pn}: allowed value {v} rejected");
            }
            if !p["values"].as_array().unwrap().is_empty() {
                assert!(with(json!("bogus")).is_err(), "{name}.{pn}: a value outside `values` accepted");
            }
            if !p["default"].is_null() {
                assert_eq!(p["required"], false, "{name}.{pn}: a required param with a default");
            }
        }
    }
    assert!(checked >= 10, "only {checked} bounds checked");
    // defaults are the ones the rule format fills in
    let rl = c["actions"].as_array().unwrap().iter().find(|a| a["name"] == "rate_limit").unwrap();
    assert_eq!(rl["params"][1]["default"], json!(10));
    assert_eq!(rl["params"][2]["default"], json!("warn"));
    let set = one(base(leaf("session.turns", ">", json!(1)), json!([{"action": "rate_limit", "per_min": 5}]))).unwrap();
    let back = serde_json::to_value(&set.rules[0].then[0]).unwrap();
    assert_eq!(back["max_wait_s"], json!(10));
    assert_eq!(back["over"], json!("warn"));
}

// ---- conditions ----

fn cond(v: Value) -> Cond {
    serde_json::from_value(v).unwrap()
}

#[test]
fn numeric_truth_tables() {
    let s = src(&[("n", json!(5))]);
    let t = |op, v: Value| eval(&Cond::leaf("n", op, v), &s);
    assert!(t(Op::Gt, json!(4)) && !t(Op::Gt, json!(5)));
    assert!(t(Op::Ge, json!(5)) && !t(Op::Ge, json!(6)));
    assert!(t(Op::Lt, json!(6)) && !t(Op::Lt, json!(5)));
    assert!(t(Op::Le, json!(5)) && !t(Op::Le, json!(4)));
    assert!(t(Op::Eq, json!(5.0)) && !t(Op::Eq, json!(4)));
    assert!(t(Op::Ne, json!(4)) && !t(Op::Ne, json!(5)));
    assert!(t(Op::In, json!([1, 5])) && !t(Op::In, json!([1, 2])));
    assert!(!t(Op::In, json!(5)));
}

#[test]
fn string_and_bool_truth_tables() {
    let s = src(&[("m", json!("claude-opus-4")), ("b", json!(true))]);
    let t = |m: &str, op, v: Value| eval(&Cond::leaf(m, op, v), &s);
    assert!(t("m", Op::Eq, json!("claude-opus-4")) && !t("m", Op::Eq, json!("x")));
    assert!(t("m", Op::Ne, json!("x")) && !t("m", Op::Ne, json!("claude-opus-4")));
    assert!(t("m", Op::In, json!(["a", "claude-opus-4"])) && !t("m", Op::In, json!(["a"])));
    assert!(t("m", Op::StartsWith, json!("claude-")) && !t("m", Op::StartsWith, json!("opus")));
    assert!(t("m", Op::Contains, json!("opus")) && !t("m", Op::Contains, json!("sonnet")));
    assert!(t("m", Op::Matches, json!("^claude-(opus|sonnet)")) && !t("m", Op::Matches, json!("^gpt")));
    assert!(t("b", Op::Eq, json!(true)) && !t("b", Op::Eq, json!(false)));
    assert!(t("b", Op::Ne, json!(false)) && !t("b", Op::Ne, json!(true)));
}

#[test]
fn type_mismatch_and_missing_metric_are_false() {
    let s = src(&[("m", json!("text")), ("n", json!(5))]);
    for op in [Op::Gt, Op::Ge, Op::Lt, Op::Le, Op::Eq, Op::Ne] {
        assert!(!eval(&Cond::leaf("m", op, json!(1)), &s));
        assert!(!eval(&Cond::leaf("n", op, json!("5")), &s));
    }
    assert!(!eval(&Cond::leaf("n", Op::Contains, json!("5")), &s));
    assert!(!eval(&Cond::leaf("n", Op::Matches, json!("5")), &s));
    assert!(!eval(&Cond::leaf("absent", Op::Gt, json!(1)), &s));
    assert!(!eval(&Cond::leaf("absent", Op::Eq, json!(1)), &s));
}

#[test]
fn matches_without_loaded_regex_compiles_lazily_and_bad_regex_is_false() {
    let s = src(&[("m", json!("abc"))]);
    assert!(eval(&Cond::leaf("m", Op::Matches, json!("b")), &s));
    assert!(!eval(&Cond::leaf("m", Op::Matches, json!("(")), &s));
}

#[test]
fn nested_all_any_not() {
    let s = src(&[("a", json!(1)), ("b", json!(2))]);
    let c = cond(json!({"all": [
        {"any": [leaf("a", "==", json!(9)), leaf("b", "==", json!(2))]},
        {"not": leaf("a", ">", json!(5))}]}));
    assert!(eval(&c, &s));
    let c = cond(json!({"all": [{"any": [leaf("a", "==", json!(9))]}, {"not": leaf("a", ">", json!(5))}]}));
    assert!(!eval(&c, &s));
    assert!(eval(&cond(json!({"all": []})), &s));
    assert!(!eval(&cond(json!({"any": []})), &s));
}

#[test]
fn loaded_regex_is_used() {
    let set = one(base(leaf("request.model", "matches", json!("^claude-op")), json!([{"action": "warn"}]))).unwrap();
    let s = src(&[("request.model", json!("claude-opus"))]);
    assert!(eval(&set.rules[0].when, &s));
}

// ---- describe ----

#[test]
fn describes_the_spec_example() {
    let mut v: Value = serde_json::from_str(EXAMPLE).unwrap();
    v["cooldown_s"] = json!(0);
    let r = &one(v).unwrap().rules[0];
    assert_eq!(
        describe(r),
        "Before each Claude Code request, if the session has cost more than $50 and the model starts with claude-opus, switch to claude-sonnet-5-5 and notify slack-ops."
    );
    let with_cd = &load(&format!("[{EXAMPLE}]")).unwrap().rules[0];
    assert!(describe(with_cd).ends_with(" At most once every 10 minutes per session."));
}

#[test]
fn describes_a_builtin() {
    let r = json!({"id": "builtin.session_cost_warn", "on": "before_request",
        "when": leaf("session.cost_usd", ">=", json!(20)), "then": [{"action": "warn"}]});
    let rule = &one(r).unwrap().rules[0].clone();
    assert!(rule.builtin);
    assert_eq!(describe(rule), "Before each request, if the session has cost at least $20, warn.");
}

#[test]
fn describe_formats_numbers_lists_and_groups() {
    let r = json!({"id": "x", "on": "before_request", "filters": {"model": ["a", "b", "c"]},
        "when": {"any": [leaf("request.model", "in", json!(["a", "b", "c"])),
                         {"all": [leaf("request.is_subagent", "==", json!(false)), leaf("day.cost_usd", ">", json!(0.5))]}]},
        "then": [{"action": "warn", "message": "hi"}, {"action": "tag", "label": "t"}, {"action": "audit"}]});
    let rule = &one(r).unwrap().rules[0];
    assert_eq!(
        describe(rule),
        "Before each request for a, b or c, if the model is one of a, b or c or (the request is not from a subagent and the day has cost more than $0.50), warn (\"hi\"), tag the run \"t\" and write an audit record."
    );
}

// ---- resolve ----

fn rule(id: &str, prio: i32, then: Value) -> Rule {
    let mut v = base(leaf("session.turns", ">", json!(1)), then);
    v["id"] = json!(id);
    v["priority"] = json!(prio);
    load(&json!([v]).to_string()).unwrap().rules.remove(0)
}

fn m(rule: Rule) -> Match {
    Match { rule, matched: Map::new(), scope_key: "s1".into() }
}

#[test]
fn block_wins_and_edits_are_overridden() {
    let out = resolve(
        vec![
            m(rule("blocker", 50, json!([{"action": "block", "message": "no"}]))),
            m(rule("switcher", 200, json!([{"action": "switch_model", "to": "x"}, {"action": "notify", "channel": "c"}]))),
        ],
        &MemoryLog::default(),
        0.0,
    );
    assert_eq!(out.block.as_ref().unwrap().rule_id, "blocker");
    assert_eq!(out.edits.len(), 1);
    assert_eq!(out.edits[0].outcome, "overridden");
    assert_eq!(out.edits[0].field, "model");
    assert!(out.actions.iter().any(|a| a.action == "notify"));
    let sw = out.firings.iter().find(|f| f.rule_id == "switcher").unwrap();
    assert_eq!(sw.outcome, "done", "partial override is not 'overridden'");
    assert_eq!(sw.action_outcomes, vec!["overridden", "done"]);
    let bl = out.firings.iter().find(|f| f.rule_id == "blocker").unwrap();
    assert_eq!(bl.outcome, "done");
    assert!(!out.actions.iter().any(|a| a.action == "block"), "block is not a host action");
}

#[test]
fn fully_overridden_rule_is_overridden() {
    let out = resolve(
        vec![
            m(rule("blocker", 50, json!([{"action": "block"}]))),
            m(rule("switcher", 200, json!([{"action": "switch_model", "to": "x"}]))),
        ],
        &MemoryLog::default(),
        0.0,
    );
    assert_eq!(out.firings.iter().find(|f| f.rule_id == "switcher").unwrap().outcome, "overridden");
}

#[test]
fn compress_more_conflicts_like_other_edits() {
    let out = resolve(
        vec![
            m(rule("b", 5, json!([{"action": "compress_more", "level": 1}]))),
            m(rule("a", 5, json!([{"action": "compress_more", "level": 3}]))),
        ],
        &MemoryLog::default(),
        0.0,
    );
    assert!(out.actions.is_empty());
    let done: Vec<_> = out.edits.iter().filter(|e| e.outcome == "done").collect();
    assert_eq!((done.len(), done[0].rule_id.as_str(), done[0].field.as_str()), (1, "a", "compress_level"));
    assert_eq!(out.edits.iter().find(|e| e.rule_id == "b").unwrap().outcome, "overridden");
}

#[test]
fn higher_priority_wins_same_field() {
    let out = resolve(
        vec![
            m(rule("low", 10, json!([{"action": "switch_model", "to": "low-model"}]))),
            m(rule("high", 90, json!([{"action": "switch_model", "to": "high-model"}]))),
        ],
        &MemoryLog::default(),
        0.0,
    );
    assert!(out.block.is_none());
    let done: Vec<_> = out.edits.iter().filter(|e| e.outcome == "done").collect();
    assert_eq!(done.len(), 1);
    assert_eq!((done[0].rule_id.as_str(), done[0].value.clone()), ("high", json!("high-model")));
    assert_eq!(out.edits.iter().find(|e| e.rule_id == "low").unwrap().outcome, "overridden");
}

#[test]
fn priority_tie_breaks_on_rule_id() {
    let out = resolve(
        vec![
            m(rule("b", 5, json!([{"action": "cap_max_tokens", "max": 100}]))),
            m(rule("a", 5, json!([{"action": "cap_max_tokens", "max": 200}]))),
        ],
        &MemoryLog::default(),
        0.0,
    );
    assert_eq!(out.edits.iter().find(|e| e.outcome == "done").unwrap().rule_id, "a");
}

#[test]
fn different_fields_both_apply() {
    let out = resolve(
        vec![m(rule("a", 1, json!([{"action": "switch_model", "to": "x"}, {"action": "cap_max_tokens", "max": 5}, {"action": "add_note", "text": "n"}])))],
        &MemoryLog::default(),
        0.0,
    );
    let fields: Vec<_> = out.edits.iter().map(|e| e.field.as_str()).collect();
    assert_eq!(fields, vec!["model", "max_tokens", "messages.last_user"]);
    assert!(out.edits.iter().all(|e| e.outcome == "done"));
}

#[test]
fn shadow_records_but_does_nothing() {
    let mut r = rule("sh", 1, json!([{"action": "block"}, {"action": "switch_model", "to": "x"}, {"action": "notify", "channel": "c"}]));
    r.mode = Mode::Shadow;
    let out = resolve(vec![m(r)], &MemoryLog::default(), 0.0);
    assert!(out.block.is_none() && out.edits.is_empty() && out.actions.is_empty());
    assert_eq!(out.firings.len(), 1);
    assert_eq!(out.firings[0].outcome, "shadow");
    assert_eq!(out.firings[0].mode, Mode::Shadow);
}

#[test]
fn host_actions_carry_params() {
    let out = resolve(
        vec![m(rule("n", 1, json!([{"action": "notify", "channel": "slack-ops"}, {"action": "delay", "seconds": 3}, {"action": "stop_session", "note": "x"}])))],
        &MemoryLog::default(),
        0.0,
    );
    assert!(out.block.is_some());
    let notify = out.actions.iter().find(|a| a.action == "notify").unwrap();
    assert_eq!(notify.params, json!({"channel": "slack-ops"}));
    assert!(out.actions.iter().any(|a| a.action == "stop_session"));
    assert!(!out.actions.iter().any(|a| a.action == "delay"), "throttle dropped when blocked");
}

#[test]
fn cooldown_suppresses_until_elapsed() {
    let mut r = rule("cd", 1, json!([{"action": "warn"}]));
    r.cooldown_s = 600;
    let mut log = MemoryLog::default();
    let first = resolve(vec![m(r.clone())], &log, 1000.0);
    assert_eq!(first.firings.len(), 1);
    log.record_outcome(&first, 1000.0);
    assert!(resolve(vec![m(r.clone())], &log, 1599.0).firings.is_empty());
    assert_eq!(resolve(vec![m(r.clone())], &log, 1600.0).firings.len(), 1);
    // another scope instance is independent
    let other = Match { rule: r, matched: Map::new(), scope_key: "s2".into() };
    assert_eq!(resolve(vec![other], &log, 1001.0).firings.len(), 1);
}

#[test]
fn once_suppresses_after_first_firing() {
    let mut r = rule("once", 1, json!([{"action": "warn"}]));
    r.once = true;
    let mut log = MemoryLog::default();
    let first = resolve(vec![m(r.clone())], &log, 1.0);
    assert_eq!(first.firings.len(), 1);
    log.record_outcome(&first, 1.0);
    assert!(resolve(vec![m(r)], &log, 1e9).firings.is_empty());
}

// ---- fix round 1 ----

#[test]
fn not_over_missing_metric_does_not_fire() {
    let empty = src(&[]);
    let c = cond(json!({"not": leaf("session.cost_usd", "<", json!(50))}));
    assert!(!eval(&c, &empty));
    // unknown propagates: all(unknown, true) unknown -> false; any(unknown, true) true; all(false, unknown) false
    let s = src(&[("a", json!(1))]);
    assert!(!eval(&cond(json!({"all": [leaf("a", "==", json!(1)), {"not": leaf("zz", "<", json!(1))}]})), &s));
    assert!(eval(&cond(json!({"any": [{"not": leaf("zz", "<", json!(1))}, leaf("a", "==", json!(1))]})), &s));
    assert!(eval(&cond(json!({"not": {"all": [leaf("a", "==", json!(2)), leaf("zz", "<", json!(1))]}})), &s));
    // known values still negate
    assert!(eval(&cond(json!({"not": leaf("a", "==", json!(2))})), &s));
}

#[test]
fn mixed_condition_keys_are_rejected() {
    let ok = leaf("session.turns", ">", json!(1));
    let mixed = json!({"all": [ok.clone()], "any": [leaf("nope.x", ">", json!(1))]});
    let errs = one(base(mixed, json!([{"action": "warn"}]))).unwrap_err();
    assert!(errs.iter().any(|e| e.field == "when" && e.message.contains("exactly one")), "{errs:?}");
    let extra = json!({"metric": "session.turns", "op": ">", "value": 1, "bogus": 2});
    let errs = one(base(extra, json!([{"action": "warn"}]))).unwrap_err();
    assert!(errs.iter().any(|e| e.field == "when.bogus"), "{errs:?}");
    let both = json!({"not": ok.clone(), "metric": "session.turns"});
    assert!(one(base(both, json!([{"action": "warn"}]))).is_err());
    let empty = json!({});
    let errs = one(base(empty, json!([{"action": "warn"}]))).unwrap_err();
    assert!(errs.iter().any(|e| e.field == "when"));
}

#[test]
fn scalar_type_errors_have_field_paths_and_serde_error_is_kept() {
    let cases = [
        ("cooldown_s", json!(-1)),
        ("cooldown_s", json!(1.5)),
        ("priority", json!("x")),
        ("enabled", json!("yes")),
        ("once", json!(null)),
        ("mode", json!("loud")),
        ("on", json!(5)),
        ("scope", json!("planet")),
        ("filters", json!([])),
        ("name", json!(3)),
    ];
    for (field, bad) in cases {
        let mut r = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
        r[field] = bad;
        let errs = one(r).unwrap_err();
        assert!(errs.iter().any(|e| e.field == field), "{field}: {errs:?}");
        if field != "filters" {
            assert!(errs.iter().any(|e| e.field.is_empty() && e.message.contains("parse error")), "{field}: serde error dropped");
        }
    }
    let mut r = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
    r["filters"] = json!({"client": "claude_code"});
    assert!(one(r).unwrap_err().iter().any(|e| e.field == "filters.client"));
    let mut r = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
    r["id"] = json!(7);
    assert!(one(r).unwrap_err().iter().any(|e| e.field == "id"));
}

#[test]
fn duplicate_ids_detected_even_when_one_fails_to_parse() {
    let good = base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
    let mut bad = good.clone();
    bad["cooldown_s"] = json!("soon");
    let errs = load(&json!([good, bad]).to_string()).unwrap_err();
    assert!(errs.iter().any(|e| e.field == "id" && e.message.contains("duplicate")), "{errs:?}");
}

#[test]
fn hostile_json_corpus_never_panics_and_is_field_pathed() {
    let rule_ok = || base(leaf("session.turns", ">", json!(1)), json!([{"action": "warn"}]));
    let with = |k: &str, v: Value| {
        let mut r = rule_ok();
        r[k] = v;
        json!([r])
    };
    // (input, expects a non-empty field path)
    let corpus: Vec<(String, bool)> = vec![
        ("null".into(), false),
        ("42".into(), false),
        ("\"x\"".into(), false),
        ("{\"rules\":null}".into(), true),
        ("{}".into(), true),
        ("[null]".into(), false),
        ("[1]".into(), false),
        ("[[]]".into(), false),
        ("[{}]".into(), true),
        ("[{\"id\":null}]".into(), true),
        (with("when", json!(null)).to_string(), true),
        (with("when", json!([])).to_string(), true),
        (with("when", json!(["session.turns", ">", 1])).to_string(), true),
        (with("when", json!("x")).to_string(), true),
        (with("when", json!({"all": null})).to_string(), true),
        (with("when", json!({"not": []})).to_string(), true),
        (with("when", json!({"all": [null, 1, "x"]})).to_string(), true),
        (with("when", json!({"all": [leaf("session.turns", ">", json!(1))], "any": [{"bogus": 1}]})).to_string(), true),
        (with("when", json!({"metric": null, "op": null, "value": null})).to_string(), true),
        (with("when", json!({"metric": 5, "op": 6, "value": 7})).to_string(), true),
        (with("when", json!({"metric": "session.turns", "op": ">"})).to_string(), true),
        (with("when", json!({"metric": "session.turns", "op": "in", "value": null})).to_string(), true),
        (with("then", json!(null)).to_string(), true),
        (with("then", json!({})).to_string(), true),
        (with("then", json!([null])).to_string(), true),
        (with("then", json!(["warn"])).to_string(), true),
        (with("then", json!([{"action": null}])).to_string(), true),
        (with("then", json!([{"action": "delay", "seconds": "x"}])).to_string(), true),
        (with("then", json!([{"action": "delay", "seconds": null}])).to_string(), true),
        (with("then", json!([{"action": "rate_limit", "per_min": 1, "over": "maybe"}])).to_string(), true),
        (with("filters", json!(null)).to_string(), true),
        (with("filters", json!({"client": [1]})).to_string(), true),
        (with("filters", json!({"zzz": []})).to_string(), true),
        (with("bogus_key", json!(1)).to_string(), true),
        (with("id", json!(["a"])).to_string(), true),
        (with("priority", json!(1e30)).to_string(), true),
        (with("cooldown_s", json!(4294967296u64)).to_string(), true),
        (with("version", json!(null)).to_string(), true),
    ];
    for (input, pathed) in corpus {
        let errs = match load(&input) {
            Ok(_) => panic!("accepted hostile input: {input}"),
            Err(e) => e,
        };
        assert!(!errs.is_empty(), "{input}");
        if pathed {
            assert!(errs.iter().any(|e| !e.field.is_empty()), "no field path for {input}: {errs:?}");
        }
    }
}
