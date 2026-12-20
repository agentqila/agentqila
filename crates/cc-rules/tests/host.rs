//! JsonEngine: the host chores JSON hosts (Node, WASM) get from Rust.
use cc_rules::host::{input_hash, starts_turn, JsonEngine, COMPRESS_MORE_SKIPPED};
use cc_rules::Prices;
use serde_json::{json, Value};

const T0: f64 = 1_791_779_400.0;
const OPUS: &str = "claude-opus-5-5";
const SONNET: &str = "claude-sonnet-5-5";

fn engine(rules: Value) -> JsonEngine {
    let e = JsonEngine::new(1000);
    e.load_rules(&rules.to_string()).unwrap();
    e
}

fn prompt(model: &str, text: &str) -> Value {
    json!({"model": model, "max_tokens": 4096, "system": "sys", "messages": [{"role": "user", "content": text}]})
}

fn mid_loop(model: &str) -> Value {
    json!({"model": model, "max_tokens": 4096, "system": "sys", "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"p": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]})
}

fn before(e: &JsonEngine, ctx: Value, body: &Value) -> Value {
    serde_json::from_str(&e.before_request(&ctx.to_string(), &body.to_string()).unwrap()).unwrap()
}

fn rule(id: &str, when: Value, then: Value) -> Value {
    json!({"id": id, "on": "before_request", "scope": "session", "when": when, "then": then})
}

#[test]
fn bundled_prices_parse() {
    assert!(Prices::from_json(cc_rules::cost::BUNDLED_PRICES).is_ok());
}

#[test]
fn starts_turn_reads_the_last_message() {
    assert!(starts_turn(&prompt(OPUS, "hi")));
    assert!(!starts_turn(&mid_loop(OPUS)));
    assert!(starts_turn(&json!({"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]})));
    assert!(!starts_turn(&json!({"messages": [{"role": "user", "content": "   "}]})));
    assert!(!starts_turn(&json!({"messages": [{"role": "assistant", "content": "x"}]})));
    assert!(!starts_turn(&json!({})));
}

#[test]
fn turns_are_counted_when_the_host_does_not_track_them() {
    let e = engine(json!([]));
    let a = before(&e, json!({"run_id": "r", "now": T0}), &prompt(OPUS, "one"));
    assert_eq!((a["turn_seq"].as_i64(), a["starts_turn"].as_bool()), (Some(1), Some(true)));
    let b = before(&e, json!({"run_id": "r", "now": T0 + 1.0}), &mid_loop(OPUS));
    assert_eq!((b["turn_seq"].as_i64(), b["starts_turn"].as_bool()), (Some(1), Some(false)));
    let c = before(&e, json!({"run_id": "r", "now": T0 + 2.0}), &prompt(OPUS, "two"));
    assert_eq!(c["turn_seq"], 2);
    let d = before(&e, json!({"run_id": "r", "now": T0 + 3.0, "turn_seq": 9, "starts_turn": false}), &prompt(OPUS, "x"));
    assert_eq!((d["turn_seq"].as_i64(), d["starts_turn"].as_bool()), (Some(9), Some(false)), "host values win");
}

#[test]
fn request_ids_are_generated_when_missing() {
    let e = engine(json!([]));
    let a = before(&e, json!({"run_id": "r", "now": T0}), &prompt(OPUS, "a"));
    let b = before(&e, json!({"run_id": "r", "now": T0}), &prompt(OPUS, "b"));
    assert!(a["request_id"].as_str().unwrap().starts_with("ccje-"));
    assert_ne!(a["request_id"], b["request_id"]);
    let c = before(&e, json!({"run_id": "r", "now": T0, "request_id": "mine"}), &prompt(OPUS, "c"));
    assert_eq!(c["request_id"], "mine");
}

#[test]
fn edits_come_back_applied_and_compress_more_is_skipped() {
    let e = engine(json!([rule("sw", json!({"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]}),
        json!([{"action": "switch_model", "to": SONNET}, {"action": "compress_more", "level": 2}]))]));
    let out = before(&e, json!({"run_id": "r", "now": T0}), &prompt(OPUS, "hi"));
    assert_eq!(out["request"]["model"], SONNET);
    assert_eq!(out["request"]["messages"], prompt(OPUS, "hi")["messages"], "history untouched");
    let cm = out["edits"].as_array().unwrap().iter().find(|x| x["action"] == "compress_more").unwrap();
    assert_eq!(cm["outcome"], COMPRESS_MORE_SKIPPED);
    let f = out["firings"].as_array().unwrap().iter().find(|f| f["rule_id"] == "sw").unwrap();
    assert_eq!(f["action_outcomes"][1], COMPRESS_MORE_SKIPPED);
    let warn_only = engine(json!([rule("w", json!({"all": [{"metric": "request.model", "op": "starts_with", "value": "claude"}]}), json!([{"action": "warn"}]))]));
    assert_eq!(before(&warn_only, json!({"run_id": "r", "now": T0}), &prompt(OPUS, "hi"))["request"], Value::Null);
}

#[test]
fn usage_commits_the_sent_request_so_the_next_one_is_predicted() {
    let cause = rule("cl", json!({"all": [{"metric": "request.cache_loss_cause", "op": "starts_with", "value": "model changed"}]}),
        json!([{"action": "audit"}]));
    let fired = |with_usage: bool| -> bool {
        let e = engine(json!([cause.clone()]));
        before(&e, json!({"run_id": "r", "request_id": "r1", "now": T0}), &prompt(OPUS, "hi"));
        if with_usage {
            let usage = json!({"run_id": "r", "request_id": "r1", "now": T0 + 2.0,
                               "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100000, "output_tokens": 5}});
            e.after_response(&usage.to_string()).unwrap();
        }
        let out = before(&e, json!({"run_id": "r", "request_id": "r2", "now": T0 + 30.0}), &prompt(SONNET, "hi"));
        out["firings"].as_array().unwrap().iter().any(|f| f["rule_id"] == "cl")
    };
    assert!(fired(true), "the first request's cache state came from its pending check");
    assert!(!fired(false), "without usage nothing was cached, so nothing can be lost");
}

#[test]
fn bundled_prices_make_spend_rules_work_without_a_price_table() {
    let e = engine(json!([rule("spend", json!({"all": [{"metric": "session.cost_usd", "op": ">", "value": 1}]}), json!([{"action": "warn"}]))]));
    before(&e, json!({"run_id": "r", "request_id": "r1", "now": T0}), &prompt(OPUS, "hi"));
    e.after_response(&json!({"run_id": "r", "request_id": "r1", "now": T0 + 1.0, "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}).to_string()).unwrap();
    let out = before(&e, json!({"run_id": "r", "request_id": "r2", "now": T0 + 60.0}), &prompt(OPUS, "again"));
    assert!(out["firings"].as_array().unwrap().iter().any(|f| f["rule_id"] == "spend"));
}

#[test]
fn input_hash_ignores_key_order_and_formatting() {
    assert_eq!(input_hash(&json!({"a": 1, "b": [1, {"y": 2, "x": 1}]})), input_hash(&json!({"b": [1, {"x": 1, "y": 2}], "a": 1})));
    assert_ne!(input_hash(&json!({"a": 1})), input_hash(&json!({"a": 2})));
}

#[test]
fn bad_input_is_an_error_not_a_panic() {
    let e = engine(json!([]));
    assert!(e.before_request("{", "{}").is_err());
    assert!(e.before_request(r#"{"now": 1}"#, "{}").unwrap_err().contains("run_id"));
    assert!(e.before_request(r#"{"run_id": "r", "now": 1}"#, "[").is_err());
    assert!(e.after_response("nope").is_err());
    assert!(e.set_stops("{}").is_err());
    assert!(e.load_rules("[{\"id\": 1}]").unwrap_err().starts_with('['));
}

#[test]
fn tool_calls_take_their_input_as_json() {
    let e = engine(json!([{"id": "tool-loop", "on": "tool_call", "scope": "session",
        "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 3}]}, "then": [{"action": "audit"}]}]));
    before(&e, json!({"run_id": "r", "now": T0}), &prompt(OPUS, "hi"));
    let outs: Vec<Value> = [r#"{"p": 1, "q": 2}"#, r#"{"q": 2, "p": 1}"#, r#"{"p":1,"q":2}"#]
        .iter()
        .enumerate()
        .map(|(i, input)| serde_json::from_str(&e.tool_call("r", &format!("t{i}"), "Read", input, T0 + i as f64).unwrap()).unwrap())
        .collect();
    let last = outs.last().unwrap();
    assert!(last["firings"].as_array().unwrap().iter().any(|f| f["rule_id"] == "tool-loop"), "{last}");
}

#[test]
fn explicit_nulls_read_as_absent() {
    let e = engine(json!([]));
    let ctx = json!({"run_id": "r", "root_run_id": null, "turn_seq": null, "starts_turn": null, "conv": null,
                     "model": null, "client": null, "subagent_type": null, "request_id": null, "tool_use_id": null,
                     "note_tool_results": null, "advisory": null, "now": T0});
    let out = before(&e, ctx, &prompt(OPUS, "hi"));
    assert!(out["request_id"].as_str().unwrap().starts_with("ccje-"));
    assert_eq!(out["turn_seq"], 1);
    let usage = json!({"run_id": "r", "root_run_id": null, "request_id": out["request_id"], "model": null, "client": null,
                       "usage": {"input_tokens": 5, "output_tokens": 1}, "content": null, "now": T0 + 1.0});
    let v: Value = serde_json::from_str(&e.after_response(&usage.to_string()).unwrap()).unwrap();
    assert_eq!(v["tool_calls"], json!([]));
    assert!(e.after_response(r#"{"run_id": "r", "request_id": null, "usage": null, "now": null}"#).is_ok());
    assert!(e.set_base(r#"{"root_run_id": "r", "family_cost": null, "turns": null, "runs": null}"#).is_ok());
    assert!(e.after_response(r#"{"run_id": null, "now": 1}"#).unwrap_err().contains("run_id"));
}

fn tool_errors_rule() -> Value {
    json!([{"id": "tool-errors", "on": "tool_result", "scope": "session",
            "when": {"all": [{"metric": "tool.consecutive_errors", "op": ">=", "value": 2}]}, "then": [{"action": "audit"}]}])
}

fn failed_results(flag: Value) -> Value {
    json!({"model": OPUS, "max_tokens": 100, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "Bash", "input": {}},
                                          {"type": "tool_use", "id": "b", "name": "Bash", "input": {"x": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "boom", "is_error": flag.clone()}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "b", "content": "boom", "is_error": flag},
                                     {"type": "text", "text": "keep going"}]}]})
}

/// The assistant turn's tool calls, noted from its response content after the usage.
fn issue_calls(e: &JsonEngine, request_id: &str) {
    let content = json!([{"type": "text", "text": "running"}, {"type": "tool_use", "id": "a", "name": "Bash", "input": {}},
                         {"type": "tool_use", "id": "b", "name": "Bash", "input": {"x": 1}}]);
    let ctx = json!({"run_id": "r", "request_id": request_id, "now": T0 + 1.0,
                     "usage": {"input_tokens": 5, "output_tokens": 5}, "content": content});
    let v: Value = serde_json::from_str(&e.after_response(&ctx.to_string()).unwrap()).unwrap();
    assert_eq!(v["tool_calls"].as_array().unwrap().len(), 2, "one outcome per tool_use block");
}

#[test]
fn tool_results_in_the_trailing_user_messages_are_noted_before_the_check() {
    let e = engine(tool_errors_rule());
    before(&e, json!({"run_id": "r", "request_id": "q1", "now": T0}), &prompt(OPUS, "go"));
    issue_calls(&e, "q1");
    let out = before(&e, json!({"run_id": "r", "request_id": "q2", "now": T0 + 5.0}), &failed_results(json!(true)));
    let trs = out["tool_results"].as_array().unwrap();
    assert_eq!(trs.len(), 2, "both trailing user messages are read");
    assert!(trs[1]["firings"].as_array().unwrap().iter().any(|f| f["rule_id"] == "tool-errors"), "{out}");
    // counted once: the same results in the next request are no-ops
    let again = before(&e, json!({"run_id": "r", "request_id": "q3", "now": T0 + 6.0}), &failed_results(json!(true)));
    assert!(again["tool_results"].as_array().unwrap().iter().all(|t| t["firings"] == json!([])));
}

#[test]
fn only_a_literal_true_is_a_tool_error_and_hosts_can_opt_out() {
    let e = engine(tool_errors_rule());
    before(&e, json!({"run_id": "r", "request_id": "q1", "now": T0}), &prompt(OPUS, "go"));
    issue_calls(&e, "q1");
    let out = before(&e, json!({"run_id": "r", "request_id": "q2", "now": T0 + 5.0}), &failed_results(json!("true")));
    assert!(out["tool_results"].as_array().unwrap().iter().all(|t| t["firings"] == json!([])));

    let e = engine(tool_errors_rule());
    before(&e, json!({"run_id": "r", "request_id": "q1", "now": T0}), &prompt(OPUS, "go"));
    issue_calls(&e, "q1");
    let ctx = json!({"run_id": "r", "request_id": "q2", "now": T0 + 5.0, "note_tool_results": false});
    let out = before(&e, ctx, &failed_results(json!(true)));
    assert_eq!(out["tool_results"], json!([]));
    e.tool_result("r", "a", true, T0 + 5.0).unwrap();
    let v: Value = serde_json::from_str(&e.tool_result("r", "b", true, T0 + 5.0).unwrap()).unwrap();
    assert!(v["firings"].as_array().unwrap().iter().any(|f| f["rule_id"] == "tool-errors"));
}

fn slot_rules(over: &str) -> Value {
    json!([{"id": "one-sub", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
            "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5, "over": over}]},
           {"id": "sub-sonnet", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
            "then": [{"action": "switch_model", "to": SONNET}]}])
}

fn sub(e: &JsonEngine, i: usize, now: f64) -> Value {
    let ctx = json!({"run_id": format!("sub-{i}"), "root_run_id": "root", "request_id": format!("s{i}"), "now": now});
    before(e, ctx, &prompt(OPUS, "task"))
}

fn poll(e: &JsonEngine, i: usize, now: f64) -> Value {
    serde_json::from_str(&e.slot_wait(&format!("sub-{i}"), "root", &format!("s{i}"), now).unwrap()).unwrap()
}

#[test]
fn slot_waits_are_paced_and_end_with_the_final_outcome() {
    let e = engine(slot_rules("block"));
    before(&e, json!({"run_id": "root", "now": T0}), &prompt(OPUS, "hi"));
    assert!(!sub(&e, 0, T0 + 1.0)["throttle"]["slot_wait"].as_bool().unwrap());
    let queued = sub(&e, 1, T0 + 1.0);
    assert_eq!(queued["throttle"]["slot_wait"], true);
    assert_eq!(queued["request"], Value::Null, "a queued request is edited only once its wait ends");
    assert!(queued["edits"].as_array().unwrap().iter().all(|x| x["outcome"] == "done"), "{queued}");
    let p = poll(&e, 1, T0 + 2.0);
    assert_eq!(p["state"], "wait");
    let ms = p["wait_ms"].as_u64().unwrap();
    assert!((1..=1000).contains(&ms), "{p}");
    assert!(p.get("outcome").is_none(), "a wait carries no outcome");
    // past the rule's 5 s budget: blocked, the edits did not happen, and the firing says why
    let p = poll(&e, 1, T0 + 7.0);
    assert_eq!((p["state"].as_str(), p["over"].as_str()), (Some("over"), Some("block")), "{p}");
    assert!(p["block"].as_str().unwrap().contains("subagent"));
    assert_eq!(p["events"][0]["kind"], "one-sub");
    assert_eq!(p["events"][0]["action"], "block");
    let out = &p["outcome"];
    assert_eq!(out["request"], Value::Null);
    let f = |id: &str| out["firings"].as_array().unwrap().iter().find(|f| f["rule_id"] == id).unwrap().clone();
    assert_eq!(f("one-sub")["action_outcomes"][0], "over: block");
    assert_eq!(f("sub-sonnet")["action_outcomes"][0], "overridden");
    assert!(out["edits"].as_array().unwrap().iter().all(|x| x["outcome"] == "overridden"));
    // asked again (a host retrying): the engine's answer, no outcome
    assert_eq!(poll(&e, 1, T0 + 8.0)["outcome"], Value::Null);
}

#[test]
fn an_over_warn_goes_and_a_wait_never_outlasts_sixty_seconds() {
    let e = engine(slot_rules("warn"));
    sub(&e, 0, T0);
    sub(&e, 1, T0);
    let p = poll(&e, 1, T0 + 6.0);
    assert_eq!((p["state"].as_str(), p["over"].as_str(), p["block"].as_str()), (Some("over"), Some("warn"), None), "{p}");
    assert_eq!(p["events"][0]["action"], "warn");
    let f = p["outcome"]["firings"].as_array().unwrap().iter().find(|f| f["rule_id"] == "one-sub").unwrap().clone();
    assert_eq!(f["action_outcomes"][0], "over: warn");
    assert_eq!(p["outcome"]["request"]["model"], SONNET, "a warned request keeps its edits");

    // the longest budget: polls never sleep past 60 s from the check, and the rule's over applies there
    let e = engine(json!([{"id": "one-sub", "on": "before_request", "scope": "session",
        "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
        "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 60, "over": "block"}]}]));
    sub(&e, 0, T0);
    sub(&e, 1, T0);
    let p = poll(&e, 1, T0 + 59.9995);
    assert_eq!(p["state"], "wait");
    assert!(p["wait_ms"].as_u64().unwrap() <= 1, "never sleeps past the budget: {p}");
    let p = poll(&e, 1, T0 + 60.0);
    assert_eq!((p["state"].as_str(), p["over"].as_str(), p["timed_out"].as_bool()), (Some("over"), Some("block"), Some(false)), "{p}");
    assert!(p["outcome"].is_object());
}

#[test]
fn a_free_slot_goes_with_the_outcome_unchanged() {
    let e = engine(slot_rules("block"));
    sub(&e, 0, T0);
    let queued = sub(&e, 1, T0);
    e.request_done("sub-0", "root", "s0");
    let p = poll(&e, 1, T0 + 0.5);
    assert_eq!((p["state"].as_str(), p["timed_out"].as_bool()), (Some("go"), Some(false)));
    assert_eq!(p["outcome"]["firings"], queued["firings"]);
    assert_eq!(p["outcome"]["request"]["model"], SONNET, "the edits are applied when the request goes");
    assert_eq!(p["outcome"]["edits"][0]["outcome"], "done");
    assert_eq!(p["events"], json!([]));
}

#[test]
fn a_slot_blocked_request_overrides_every_planned_edit_like_the_proxy() {
    // the proxy waits first and drops the edits while still `done` (_drop_edits): compress_more included
    let e = engine(json!([{"id": "one-sub", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
            "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5, "over": "block"}]},
           {"id": "edits", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
            "then": [{"action": "switch_model", "to": SONNET}, {"action": "compress_more", "level": 2}]}]));
    sub(&e, 0, T0);
    let queued = sub(&e, 1, T0);
    let planned: Vec<Value> = queued["edits"].as_array().unwrap().iter().map(|x| x["outcome"].clone()).collect();
    assert_eq!(planned, vec![json!("done"), json!("done")], "nothing applied or skipped while queued");
    let p = poll(&e, 1, T0 + 6.0);
    assert_eq!(p["over"], "block", "{p}");
    let out = &p["outcome"];
    let edits: Vec<Value> = out["edits"].as_array().unwrap().iter().map(|x| x["outcome"].clone()).collect();
    assert_eq!(edits, vec![json!("overridden"), json!("overridden")]);
    let f = out["firings"].as_array().unwrap().iter().find(|f| f["rule_id"] == "edits").unwrap();
    assert_eq!(f["action_outcomes"], json!(["overridden", "overridden"]));
    // a request that goes instead: compress_more is skipped then, as on an unthrottled request
    let e2 = engine(json!([{"id": "one-sub", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
            "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5, "over": "warn"}]},
           {"id": "edits", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
            "then": [{"action": "switch_model", "to": SONNET}, {"action": "compress_more", "level": 2}]}]));
    sub(&e2, 0, T0);
    sub(&e2, 1, T0);
    let p = poll(&e2, 1, T0 + 6.0);
    assert_eq!(p["over"], "warn", "{p}");
    let edits: Vec<Value> = p["outcome"]["edits"].as_array().unwrap().iter().map(|x| x["outcome"].clone()).collect();
    assert_eq!(edits, vec![json!("done"), json!(COMPRESS_MORE_SKIPPED)]);
}

/// A tool loop: request `i` (a prompt, then each previous call's result), then a reply calling `Read {"p": 1}`
/// again, in the family's shape. Returns the guard's block (or null) of each request.
fn loop_blocks(family: &str) -> Vec<Value> {
    let e = engine(json!([{"id": "repeat-stop", "on": "tool_call", "scope": "session",
        "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 3}]},
        "then": [{"action": "block", "message": "stop looping"}]}]));
    let openai = family == "openai_chat";
    let responses = family == "openai_responses";
    let mut messages = vec![if responses {
        json!({"type": "message", "role": "user", "content": "read p"})
    } else {
        json!({"role": "user", "content": "read p"})
    }];
    let mut blocks = Vec::new();
    for i in 0..4 {
        let id = format!("call_{i}");
        let body = if responses {
            json!({"model": "gpt-5", "max_output_tokens": 100, "input": messages})
        } else if openai {
            json!({"model": "gpt-5", "max_completion_tokens": 100, "messages": messages})
        } else {
            json!({"model": OPUS, "max_tokens": 100, "messages": messages})
        };
        let ctx = json!({"run_id": "r", "request_id": format!("q{i}"), "now": T0 + i as f64, "family": family});
        let out = before(&e, ctx, &body);
        blocks.push(out["block"].clone());
        let (content, assistant, result) = if responses {
            let call = json!({"type": "function_call", "call_id": id, "name": "Read", "arguments": "{\"p\": 1}"});
            (json!({"object": "response", "output": [call.clone()]}), call,
             json!({"type": "function_call_output", "call_id": id, "output": "ok"}))
        } else if openai {
            let call = json!({"id": id, "type": "function", "function": {"name": "Read", "arguments": "{\"p\": 1}"}});
            (json!([{"index": 0, "finish_reason": "tool_calls",
                     "message": {"role": "assistant", "content": null, "tool_calls": [call.clone()]}}]),
             json!({"role": "assistant", "content": null, "tool_calls": [call]}),
             json!({"role": "tool", "tool_call_id": id, "content": "ok"}))
        } else {
            let call = json!({"type": "tool_use", "id": id, "name": "Read", "input": {"p": 1}});
            (json!([call.clone()]), json!({"role": "assistant", "content": [call]}),
             json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": id, "content": "ok"}]}))
        };
        let usage = json!({"run_id": "r", "request_id": format!("q{i}"), "now": T0 + i as f64 + 0.5, "family": family,
                           "usage": {"input_tokens": 5, "output_tokens": 5}, "content": content});
        let v: Value = serde_json::from_str(&e.after_response(&usage.to_string()).unwrap()).unwrap();
        assert_eq!(v["tool_calls"].as_array().unwrap().len(), 1, "{family}: the reply's call is noted");
        messages.push(assistant);
        messages.push(result);
    }
    blocks
}

#[test]
fn host_an_openai_tool_loop_trips_the_same_rule_as_the_anthropic_one() {
    let anthropic = loop_blocks("anthropic");
    let openai = loop_blocks("openai_chat");
    assert!(anthropic[..3].iter().all(Value::is_null) && !anthropic[3].is_null(), "{anthropic:?}");
    assert_eq!(openai, anthropic, "the same requests are blocked, with the same block");
}

#[test]
fn host_a_responses_function_call_loop_trips_the_same_rule_as_the_anthropic_one() {
    let anthropic = loop_blocks("anthropic");
    let responses = loop_blocks("openai_responses");
    assert_eq!(responses, anthropic, "the same requests are blocked, with the same block");
}

#[test]
fn host_a_reply_of_thirty_web_searches_trips_the_loop_rule() {
    // RA38: a provider-executed call in a reply counts as one start and one result, so 30 searches in ONE response
    // (identical input) trip `tool.loop_repeats` like 30 client calls would
    let e = engine(json!([{"id": "repeat-stop", "on": "tool_call", "scope": "session",
        "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 3}]},
        "then": [{"action": "block", "message": "stop looping"}]}]));
    let body = json!({"model": "gpt-5", "input": "search"});
    let ctx = |id: &str, t: f64| json!({"run_id": "r", "request_id": id, "now": t, "family": "openai_responses"});
    assert!(before(&e, ctx("q0", T0), &body)["block"].is_null());
    let output: Vec<Value> = (0..30)
        .map(|i| json!({"type": "web_search_call", "id": format!("ws_{i}"), "status": "completed",
                        "action": {"type": "search", "query": "same"}}))
        .collect();
    let usage = json!({"run_id": "r", "request_id": "q0", "now": T0 + 1.0, "family": "openai_responses",
                       "usage": {"input_tokens": 5, "output_tokens": 5}, "content": {"object": "response", "output": output}});
    let v: Value = serde_json::from_str(&e.after_response(&usage.to_string()).unwrap()).unwrap();
    assert_eq!(v["tool_calls"].as_array().unwrap().len(), 30, "{v}");
    let next = before(&e, ctx("q1", T0 + 2.0), &body);
    assert!(!next["block"].is_null(), "the next request is blocked: {next}");
}

#[test]
fn host_cap_max_tokens_edits_max_output_tokens_on_a_responses_body() {
    let e = engine(json!([{"id": "cap", "on": "before_request", "scope": "session",
        "when": {"all": [{"metric": "request.max_tokens", "op": ">", "value": 1000}]},
        "then": [{"action": "cap_max_tokens", "max": 500}]}]));
    let body = json!({"model": "gpt-5", "max_output_tokens": 4096, "input": "hi"});
    let out = before(&e, json!({"run_id": "r", "now": T0, "family": "openai_responses"}), &body);
    assert_eq!(out["request"]["max_output_tokens"], 500, "{out}");
    assert!(out["request"].get("max_tokens").is_none() && out["request"].get("max_completion_tokens").is_none());
}

#[test]
fn host_openai_turns_and_tool_results_are_read_through_cc_shape() {
    let e = engine(tool_errors_rule());
    let body = |messages: Value| json!({"model": "gpt-5", "messages": messages});
    let first = body(json!([{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]));
    let a = before(&e, json!({"run_id": "r", "request_id": "q1", "now": T0, "family": "openai_chat"}), &first);
    assert_eq!((a["turn_seq"].as_i64(), a["starts_turn"].as_bool()), (Some(1), Some(true)));
    let call = json!({"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": "{}"}});
    let reply = json!([{"index": 0, "message": {"role": "assistant", "tool_calls": [call.clone()]}}]);
    let usage = json!({"run_id": "r", "request_id": "q1", "now": T0 + 1.0, "family": "openai_chat",
                       "usage": {"prompt_tokens": 5, "completion_tokens": 5}, "content": reply});
    e.after_response(&usage.to_string()).unwrap();
    let looped = body(json!([{"role": "user", "content": "go"}, {"role": "assistant", "tool_calls": [call]},
                             {"role": "tool", "tool_call_id": "c1", "content": "ok"}]));
    let b = before(&e, json!({"run_id": "r", "request_id": "q2", "now": T0 + 2.0, "family": "openai_chat"}), &looped);
    assert_eq!((b["turn_seq"].as_i64(), b["starts_turn"].as_bool()), (Some(1), Some(false)), "a tool loop");
    assert_eq!(b["tool_results"].as_array().unwrap().len(), 1, "the tool message is a result: {b}");
    // read as Anthropic, the same body has no tool_result blocks
    let c = before(&e, json!({"run_id": "s", "request_id": "q3", "now": T0 + 3.0}), &looped);
    assert_eq!(c["tool_results"], json!([]));
    assert!(e.before_request(r#"{"run_id": "r", "now": 1, "family": "responses"}"#, "{}").is_err());
}

#[test]
fn host_cap_max_tokens_edits_max_completion_tokens_when_the_body_has_it() {
    let e = engine(json!([{"id": "cap", "on": "before_request", "scope": "session",
        "when": {"all": [{"metric": "request.max_tokens", "op": ">", "value": 1000}]},
        "then": [{"action": "cap_max_tokens", "max": 500}]}]));
    let chat = json!({"model": "gpt-5", "max_completion_tokens": 4096, "messages": [{"role": "user", "content": "hi"}]});
    let out = before(&e, json!({"run_id": "r", "now": T0, "family": "openai_chat"}), &chat);
    assert_eq!(out["request"]["max_completion_tokens"], 500, "{out}");
    assert!(out["request"].get("max_tokens").is_none(), "no max_tokens added");
    let legacy = json!({"model": "gpt-5", "max_tokens": 4096, "messages": [{"role": "user", "content": "hi"}]});
    let out = before(&e, json!({"run_id": "s", "now": T0, "family": "openai_chat"}), &legacy);
    assert_eq!(out["request"]["max_tokens"], 500);
    let out = before(&e, json!({"run_id": "t", "now": T0}), &prompt(OPUS, "hi"));
    assert_eq!(out["request"]["max_tokens"], 500, "Anthropic unchanged");
}
