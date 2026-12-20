//! Export records per level (the spec's "Levels" table) and per guard firing.
use cc_telemetry::catalog::{Catalog, Facts};
use cc_telemetry::guard::ExportGuard;
use cc_telemetry::records::{build_firings, build_request, request_outcome, RequestFacts, Step};
use serde_json::{json, Value};

const KEY: [u8; 32] = [7u8; 32];

fn guard(level: &str) -> ExportGuard {
    let f = Facts { components: vec!["provider_policy".into(), "forward".into(), "runaway_guard".into(), "secret_guard".into(), "response_scan".into()],
                    actions: vec!["passed".into(), "applied".into(), "warned".into(), "blocked".into(), "error".into()] };
    ExportGuard::new(Catalog::new(&f), level, Some(KEY.to_vec()))
}

fn facts(warn: bool, error: bool) -> RequestFacts {
    let mut steps = vec![json!({"component": "provider_policy", "action": "applied", "decision": "anthropic+claude_code"}),
                         json!({"component": "forward", "action": "passed", "decision": "HTTP 200 (stream)"})];
    if warn {
        steps.push(json!({"component": "runaway_guard", "action": "warned", "decision": "session spend in /home/alice"}));
    }
    if error {
        steps.push(json!({"component": "response_scan", "action": "error", "error_type": "RuntimeError"}));
    }
    serde_json::from_value(json!({
        "client": "claude_code", "provider": "anthropic", "model": "claude-opus-5-5", "started_at": 1_760_000_000.0,
        "marks": {"send": 3.5, "headers": 40.0, "first_byte": 41.0, "last_byte": 90.0, "done": 95.0}, "streamed": true,
        "run_id": "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e", "request_id": "r1", "conversation_id": "c0ffee00c0ffee00",
        "turn_seq": 1, "steps": steps, "cost_usd": 0.01, "tokens_saved": 40,
        "usage": {"input_tokens": 12, "output_tokens": 5, "cache_read_tokens": 3000, "cache_write_tokens": 100},
        "decisions": [
            {"tool": "Bash", "command_class": "git status", "outcome": "approved", "gap_ms": 4200, "client_version": "2.1.291"},
            {"tool": "Bash", "command_class": "rm", "outcome": "rejected_user", "interrupted": true, "gap_ms": 4200}]
    })).unwrap()
}

fn events(r: &cc_telemetry::records::Records) -> Vec<&str> {
    r.logs.iter().map(|l| l.event).collect()
}

#[test]
fn error_level_sends_metrics_and_component_errors_only() {
    let r = build_request(&guard("error"), &facts(true, true));
    assert!(r.spans.is_empty());
    assert_eq!(events(&r), ["cc.component.error"]);
    assert_eq!(r.logs[0].attrs["error.type"], "RuntimeError");
    let names: Vec<&str> = r.metrics.iter().map(|m| m.name).collect();
    for n in ["cc.requests", "gen_ai.client.token.usage", "cc.cost.usd", "cc.tool.decisions", "cc.compression.tokens_saved"] {
        assert!(names.contains(&n), "{n}");
    }
    let saved = r.metrics.iter().find(|m| m.name == "cc.compression.tokens_saved").unwrap();
    assert!(!saved.attrs.contains_key("cc.component")); // whole-request savings: no component attribute
}

#[test]
fn warn_level_spans_only_flagged_requests() {
    assert!(build_request(&guard("warn"), &facts(false, false)).spans.is_empty());
    let r = build_request(&guard("warn"), &facts(true, false));
    assert_eq!(r.spans.len(), 1);
    assert!(r.spans[0].events.is_empty() && r.spans[0].children.is_empty());
    assert_eq!(events(&r).iter().filter(|e| **e == "cc.tool.decision").count(), 1); // approvals only from debug
    assert!(!events(&r).contains(&"cc.turn.summary"));
}

#[test]
fn info_level_one_span_per_request_and_a_summary() {
    let r = build_request(&guard("info"), &facts(false, false));
    let span = &r.spans[0];
    assert_eq!(span.name, "chat claude-opus-5-5");
    assert_eq!(span.end_ns - span.start_ns, 95_000_000);
    assert_eq!(span.attrs["http.response.status_code"], 200);
    assert_eq!(span.attrs["cc.run.id"].as_str().unwrap().len(), 16);
    assert!(events(&r).contains(&"cc.turn.summary"));
}

#[test]
fn genai_standard_attributes_golden() {
    let mut f = facts(false, false);
    f.response_model = Some("claude-opus-5-5".into());
    f.finish_reason = Some("tool_calls".into());
    let r = build_request(&guard("info"), &f);
    let a = &r.spans[0].attrs;
    assert_eq!(a["gen_ai.response.model"], "claude-opus-5-5");
    assert_eq!(a["gen_ai.response.finish_reasons"], json!(["tool_calls"]));
    assert_eq!((a["gen_ai.usage.input_tokens"].as_i64(), a["gen_ai.usage.output_tokens"].as_i64()), (Some(12), Some(5)));
    assert_eq!((a["gen_ai.usage.cache_read.input_tokens"].as_i64(), a["gen_ai.usage.cache_creation.input_tokens"].as_i64()), (Some(3000), Some(100)));
    assert_eq!(a["cc.usage.cache_read_tokens"], a["gen_ai.usage.cache_read.input_tokens"]);
    // tool call spans
    let kids = &r.spans[0].children;
    assert_eq!(kids.len(), 2);
    assert_eq!(kids[0].name, "execute_tool Bash");
    assert_eq!(kids[0].attrs["gen_ai.operation.name"], "execute_tool");
    assert_eq!((kids[0].attrs["gen_ai.tool.name"].as_str(), kids[0].attrs["gen_ai.tool.type"].as_str(), kids[0].attrs["cc.tool.outcome"].as_str()), (Some("Bash"), Some("function"), Some("approved")));
    assert!(!kids[0].attrs.contains_key("process.command_args"));
    // an unreported response model or reason is simply absent; a bad value is dropped and counted
    let r = build_request(&guard("info"), &facts(false, false));
    assert!(!r.spans[0].attrs.contains_key("gen_ai.response.model") && !r.spans[0].attrs.contains_key("gen_ai.response.finish_reasons"));
    let mut bad = facts(false, false);
    bad.finish_reason = Some("because I said so".into());
    assert!(!build_request(&guard("info"), &bad).spans[0].attrs.contains_key("gen_ai.response.finish_reasons"));
    // at warn level (flagged requests only) the tool spans are not sent
    assert!(build_request(&guard("warn"), &facts(true, false)).spans[0].children.is_empty());
}

#[test]
fn debug_level_adds_child_spans_step_events_and_approvals() {
    let r = build_request(&guard("debug"), &facts(false, false));
    let span = &r.spans[0];
    let kids: Vec<&str> = span.children.iter().map(|c| c.name.as_str()).collect();
    assert_eq!(kids, ["execute_tool Bash", "execute_tool Bash", "cc.preprocess", "upstream"]);
    assert_eq!(span.events.len(), 2);
    assert!(span.events.iter().all(|e| !e.2.contains_key("cc.decision")));
    let mut outs: Vec<&str> = r.logs.iter().filter(|l| l.event == "cc.tool.decision")
        .map(|l| l.attrs["cc.tool.outcome"].as_str().unwrap()).collect();
    outs.sort();
    assert_eq!(outs, ["approved", "rejected_user"]);
}

#[test]
fn outcomes_and_the_gap() {
    let s = |a: &str| Step { action: a.into(), ..Default::default() };
    assert_eq!(request_outcome(&[s("blocked")], Some(200)), "blocked");
    assert_eq!(request_outcome(&[s("passed")], Some(502)), "error");
    assert_eq!(request_outcome(&[s("warned")], Some(200)), "warned");
    assert_eq!(request_outcome(&[s("passed")], None), "ok");
    assert!(build_request(&guard("info"), &facts(false, true)).spans[0].error);
    let r = build_request(&guard("info"), &facts(false, false));
    let gaps: Vec<_> = r.metrics.iter().filter(|m| m.name == "cc.tool.decision_gap").collect();
    assert_eq!(gaps.len(), 1);
    assert_eq!((gaps[0].value, gaps[0].attrs["cc.tool.outcome"].clone()), (4200.0, json!("rejected_user")));
}

#[test]
fn dropped_fields_become_a_metric() {
    let g = ExportGuard::new(guard("info").catalog.clone(), "info", None);
    let r = build_request(&g, &facts(false, false));
    let dropped: Vec<_> = r.metrics.iter().filter(|m| m.name == "cc.otel.dropped").collect();
    assert!(!dropped.is_empty() && dropped.iter().all(|m| m.attrs["cc.reason"] == "no_key"));
}

fn firing(rule: &str, trigger: &str, mode: &str, outcome: &str, actions: Value, outs: Value) -> Value {
    json!({"rule_id": rule, "rule_version": 1, "mode": mode, "trigger": trigger, "scope_key": "s",
           "matched": {"session.cost_usd": 21.5}, "actions": actions, "action_outcomes": outs, "outcome": outcome})
}

#[test]
fn every_firing_on_every_trigger_is_one_record_and_applied_is_not_counted_again() {
    let fs = vec![
        firing("builtin.session_usd", "after_response", "enforce", "done", json!([{"action": "warn"}]), json!(["done"])),
        firing("alice-private-rule", "tool_call", "enforce", "done",
               json!([{"action": "switch_model", "to": "claude-haiku-5-5"}, {"action": "notify", "channel": "slack-ops"}]),
               json!(["skipped: not a turn boundary", "done"])),
        firing("custom-2", "tick", "shadow", "shadow", json!([{"action": "stop_session"}]), json!(["shadow"])),
        firing("custom-3", "before_request", "enforce", "overridden", json!([{"action": "rate_limit", "per_min": 1}]), json!(["overridden"])),
        firing("builtin.loop.block", "before_request", "enforce", "applied", json!([{"action": "block"}]), json!(["applied"])),
    ];
    let r = build_firings(&guard("warn"), &fs, 1_760_000_000.0, &json!({"cc.run.id": "run-1"}));
    let fired: Vec<_> = r.metrics.iter().filter(|m| m.name == "cc.guard.firings").collect();
    assert_eq!(fired.len(), 4);
    let rows: Vec<(String, String, String, String, String)> = fired.iter().map(|m| {
        let a = |k: &str| m.attrs[k].as_str().unwrap().to_string();
        (a("cc.guard.rule"), a("cc.guard.trigger"), a("cc.guard.mode"), a("cc.guard.outcome"), a("cc.guard.action"))
    }).collect();
    assert_eq!(rows[0], ("builtin.session_usd".into(), "after_response".into(), "enforce".into(), "done".into(), "warn".into()));
    assert_eq!(rows[1], ("custom".into(), "tool_call".into(), "enforce".into(), "done".into(), "switch_model".into()));
    assert_eq!(rows[2].1, "tick");
    assert_eq!((rows[2].2.as_str(), rows[2].4.as_str()), ("shadow", "stop_session"));
    assert_eq!(rows[3].3, "overridden");
    let acts: Vec<(String, String)> = r.metrics.iter().filter(|m| m.name == "cc.guard.actions")
        .map(|m| (m.attrs["cc.guard.action"].as_str().unwrap().into(), m.attrs["cc.guard.action_outcome"].as_str().unwrap().into())).collect();
    assert!(acts.contains(&("switch_model".into(), "skipped".into())) && acts.contains(&("notify".into(), "done".into())));
    assert_eq!(r.logs.len(), 4);
    let text = serde_json::to_string(&r).unwrap();
    assert!(!text.contains("alice") && !text.contains("21.5") && !text.contains("slack-ops") && !text.contains("run-1"));
    assert!(build_firings(&guard("error"), &fs, 0.0, &json!({})).logs.is_empty()); // metrics only
}

#[test]
fn every_emitted_field_is_catalogued_at_every_level() {
    // Builders only emit catalogued, well-kinded fields: with a key, nothing is dropped as uncatalogued or kind.
    for level in ["error", "warn", "info", "debug"] {
        let g = guard(level);
        let mut f = facts(true, true);
        f.steps.push(serde_json::from_value(json!({"component": "secret_guard", "action": "blocked", "secret_items": 2})).unwrap());
        let r = build_request(&g, &f);
        let fs = vec![firing("builtin.session_usd", "tick", "enforce", "done", json!([{"action": "warn"}]), json!(["done"]))];
        let r2 = build_firings(&g, &fs, 1.0, &json!({"cc.run.id": "run-1", "cc.request.id": "r1"}));
        let drops: Vec<_> = r.metrics.iter().chain(r2.metrics.iter()).filter(|m| m.name == "cc.otel.dropped").collect();
        assert!(drops.is_empty(), "{level}: unexpected drops {:?}", drops.iter().map(|m| &m.attrs).collect::<Vec<_>>());
    }
}

#[test]
fn every_action_on_every_trigger_has_closed_values() {
    let g = guard("warn");
    let fs: Vec<Value> = cc_rules::rule::Trigger::ALL.iter().flat_map(|t| {
        cc_rules::rule::ACTION_NAMES.iter().map(move |a| {
            firing("custom-x", t.as_str(), "enforce", "done", json!([{"action": a}]), json!(["done"]))
        })
    }).collect();
    let r = build_firings(&g, &fs, 1.0, &json!({}));
    let fired: Vec<_> = r.metrics.iter().filter(|m| m.name == "cc.guard.firings").collect();
    assert_eq!(fired.len(), fs.len());
    for (m, f) in fired.iter().zip(&fs) {
        assert_eq!(m.attrs["cc.guard.action"], f["actions"][0]["action"]);
        assert_eq!(m.attrs["cc.guard.trigger"], f["trigger"]);
        assert_eq!(m.attrs["cc.guard.rule"], "custom");
    }
    assert_eq!(r.logs.len(), fs.len());
    assert!(r.metrics.iter().all(|m| m.name != "cc.otel.dropped"));
}

#[test]
fn raw_action_outcomes_are_normalised() {
    use cc_telemetry::records::action_outcome;
    for (raw, want) in [("done", "done"), ("done (turn)", "done"), ("shadow", "shadow"), ("overridden", "overridden"),
                        ("queued", "queued"), ("over: warn", "over_warn"), ("over: block", "over_block"),
                        ("skipped: not a subagent", "skipped"), ("wait 1500 ms", "wait"), ("applied", "other"),
                        ("anything else", "other")] {
        assert_eq!(action_outcome(raw), want, "{raw}");
        assert!(cc_telemetry::catalog::ACTION_OUTCOMES.contains(&want));
    }
}

#[test]
fn an_enforce_firing_whose_every_action_was_overridden_is_exported_as_overridden() {
    // The proxy rewrites action outcomes to `overridden` (a throttle blocked the request, so its edits never
    // happened) without touching the firing's outcome; the export reads the firing as overridden.
    let fs = vec![
        firing("custom-a", "before_request", "enforce", "done",
               json!([{"action": "switch_model"}, {"action": "cap_max_tokens"}]), json!(["overridden", "overridden"])),
        firing("custom-b", "before_request", "enforce", "done",
               json!([{"action": "switch_model"}, {"action": "warn"}]), json!(["overridden", "done"])),
        firing("custom-c", "before_request", "shadow", "shadow", json!([{"action": "switch_model"}]), json!(["overridden"])),
        firing("custom-d", "before_request", "enforce", "done", json!([]), json!([])),
    ];
    let r = build_firings(&guard("warn"), &fs, 1.0, &json!({}));
    let outcomes: Vec<&str> = r.metrics.iter().filter(|m| m.name == "cc.guard.firings")
        .map(|m| m.attrs["cc.guard.outcome"].as_str().unwrap()).collect();
    assert_eq!(outcomes, ["overridden", "done", "shadow", "done"]);
    let logs: Vec<&str> = r.logs.iter().map(|l| l.attrs["cc.guard.outcome"].as_str().unwrap()).collect();
    assert_eq!(logs, outcomes);
}

#[test]
fn a_malformed_action_never_shifts_the_later_action_outcomes() {
    let fs = vec![firing("custom-a", "tool_call", "enforce", "done",
                         json!([{"action": "warn"}, {"oops": 1}, "nonsense", {"action": "notify"}]),
                         json!(["done", "queued", "wait 10 ms", "skipped: rate"]))];
    let g = guard("warn");
    let r = build_firings(&g, &fs, 1.0, &json!({}));
    let acts: Vec<(&str, &str)> = r.metrics.iter().filter(|m| m.name == "cc.guard.actions")
        .map(|m| (m.attrs["cc.guard.action"].as_str().unwrap(), m.attrs["cc.guard.action_outcome"].as_str().unwrap()))
        .collect();
    assert_eq!(acts, [("warn", "done"), ("notify", "skipped")]);
    let dropped: Vec<_> = r.metrics.iter().filter(|m| m.name == "cc.otel.dropped").map(|m| &m.attrs).collect();
    assert!(dropped.iter().any(|a| a["cc.field"] == "cc.guard.action" && a["cc.reason"] == "kind"), "{dropped:?}");
    assert_eq!(r.logs[0].attrs["cc.guard.actions"], 2);
}

#[test]
fn missing_trigger_or_mode_labels_are_counted_as_drops() {
    let mut f = firing("custom-a", "tool_call", "enforce", "done", json!([{"action": "warn"}]), json!(["done"]));
    f.as_object_mut().unwrap().remove("trigger");
    f.as_object_mut().unwrap().remove("mode");
    let r = build_firings(&guard("warn"), &[f], 1.0, &json!({}));
    let dropped: Vec<(String, String)> = r.metrics.iter().filter(|m| m.name == "cc.otel.dropped")
        .map(|m| (m.attrs["cc.field"].as_str().unwrap().into(), m.attrs["cc.reason"].as_str().unwrap().into())).collect();
    for field in ["cc.guard.trigger", "cc.guard.mode"] {
        assert!(dropped.contains(&(field.into(), "kind".into())), "{field} not counted: {dropped:?}");
    }
    let fired = r.metrics.iter().find(|m| m.name == "cc.guard.firings").unwrap();
    assert!(!fired.attrs.contains_key("cc.guard.trigger") && !fired.attrs.contains_key("cc.guard.mode"));
}

#[test]
fn a_tick_firing_log_carries_no_run_id() {
    let fs = vec![firing("builtin.session_usd", "tick", "enforce", "done", json!([{"action": "warn"}]), json!(["done"]))];
    let r = build_firings(&guard("debug"), &fs, 1.0, &json!({"cc.run.id": null, "cc.request.id": null}));
    assert_eq!(r.logs.len(), 1);
    let a = &r.logs[0].attrs;
    assert!(!a.contains_key("cc.run.id") && !a.contains_key("cc.request.id"), "{a:?}");
    assert!(r.metrics.iter().all(|m| m.name != "cc.otel.dropped"));
}

#[test]
fn the_dropped_metric_covers_uncatalogued_and_kind_reasons() {
    let fs = vec![firing("custom-a", "tool_call", "enforce", "", json!([{"action": "warn"}]), json!(["done"]))];
    let r = build_firings(&guard("warn"), &fs, 1.0, &json!({"user.email": "alice@example.com"}));
    let dropped: Vec<(String, String, String)> = r.metrics.iter().filter(|m| m.name == "cc.otel.dropped")
        .map(|m| (m.attrs["cc.signal"].as_str().unwrap().into(), m.attrs["cc.field"].as_str().unwrap().into(),
                  m.attrs["cc.reason"].as_str().unwrap().into())).collect();
    assert!(dropped.contains(&("log_attr".into(), "uncatalogued".into(), "uncatalogued".into())), "{dropped:?}");
    assert!(dropped.contains(&("metric_attr".into(), "cc.guard.outcome".into(), "kind".into())), "{dropped:?}");
    assert!(!serde_json::to_string(&r).unwrap().contains("alice"));
}

#[test]
fn a_panicked_build_is_empty_records_with_a_counted_panic_drop() {
    let g = guard("debug");
    let r = cc_telemetry::records::panicked(&g, "log_attr");
    assert!(r.spans.is_empty() && r.logs.is_empty());
    assert_eq!(r.metrics.len(), 1);
    let m = &r.metrics[0];
    assert_eq!(m.name, "cc.otel.dropped");
    assert_eq!((m.attrs["cc.signal"].as_str(), m.attrs["cc.field"].as_str(), m.attrs["cc.reason"].as_str()),
               (Some("log_attr"), Some("records"), Some("panic")));
    assert_eq!(m.value, 1.0);
}

#[test]
fn a_user_refusing_a_tool_is_not_a_warned_request() {
    let s = |c: &str, a: &str| Step { component: c.into(), action: a.into(), ..Default::default() };
    assert_eq!(request_outcome(&[s("tool_decisions", "warned"), s("forward", "passed")], Some(200)), "ok");
    assert_eq!(request_outcome(&[s("tool_decisions", "warned"), s("runaway_guard", "warned")], Some(200)), "warned");
    let mut f = facts(false, false);
    f.steps.push(s("tool_decisions", "warned"));
    let r = build_request(&guard("warn"), &f);
    assert!(r.spans.is_empty(), "no warn-level span for an ordinary refusal");
    let req = r.metrics.iter().find(|m| m.name == "cc.requests").unwrap();
    assert_eq!(req.attrs["cc.outcome"], "ok");
}

#[test]
fn scoped_records_follow_the_workspace_profile_and_no_scope_is_today() {
    use cc_telemetry::records::{build_request_for, RecordScope};
    use cc_telemetry::rules::preset;
    let g = guard("debug");
    g.set_profile("ws", preset("pseudonymised", &g.catalog).unwrap()).unwrap();
    let f = facts(false, false);
    let plain = serde_json::to_string(&build_request(&g, &f)).unwrap();
    assert_eq!(plain, serde_json::to_string(&build_request_for(&g, &f, None)).unwrap());
    // a workspace without a profile is the plain filter too
    let other = RecordScope { workspace: "nobody", user: None, at_ms: 1_794_000_000_000 };
    assert_eq!(plain, serde_json::to_string(&build_request_for(&g, &f, Some(&other))).unwrap());
    // the profiled workspace: the run id is the rule's pseudonym, not the guard's, and never the clear id
    let scope = RecordScope { workspace: "ws", user: None, at_ms: 1_794_000_000_000 };
    let ruled = serde_json::to_string(&build_request_for(&g, &f, Some(&scope))).unwrap();
    assert_ne!(plain, ruled);
    assert!(!ruled.contains("7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e") && !ruled.contains("c0ffee00c0ffee00"));
}
