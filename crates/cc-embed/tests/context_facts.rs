//! Context facts in the embedded runtime (C3 R3 CT27 / CT28): a Guard rule on `request.context_tokens_<kind>` or
//! `request.tool_outputs_ungranted` blocks the request (400, `runaway_guard`) from the facts of the body as sent.
//! The proxy computes the same facts with the same function (`cc_compiler::request::context_summary`), so the
//! same rule decides the same way in both placements (python/tests/test_tool_output_budgets.py).
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn runtime(rules: Value) -> (Runtime, f64) {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime");
    let w: Value = serde_json::from_str(&fs::read_to_string(dir.join("world.json")).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["guard"]["rules"] = Value::String(rules.to_string());
    let c = &w["config"];
    let mut cfg = Config::new(vault_key_from_hex(c["vault_key"].as_str().unwrap()).unwrap());
    cfg.workspace_name = Some("Finance".into());
    cfg.lexicon = Some(fs::read_to_string(dir.join("lexicon.tsv")).unwrap());
    (Runtime::new(parse(&b.to_string()).unwrap(), None, cfg).unwrap(), c["now"].as_f64().unwrap())
}

fn rule(metric: &str, op: &str, value: u64) -> Value {
    json!([{"id": "ctx_rule", "on": "before_request", "scope": "request",
            "when": {"all": [{"metric": metric, "op": op, "value": value}]}, "then": [{"action": "block"}]}])
}

/// Runs one request through `pre` and `admit`; the refusal's (status, component), if any.
fn run(rules: Value, body: &Value) -> Option<(u16, String)> {
    let (rt, now) = runtime(rules);
    let mut call = rt.call(CallOptions { request_id: "req-ctx".into(), now, run_id: None }).unwrap();
    let headers = vec![("anthropic-version".to_string(), "2023-06-01".to_string())];
    let bytes = serde_json::to_vec(body).unwrap();
    let pre = call.pre("/v1/messages", &headers, &bytes).unwrap();
    if let Some(r) = pre.refuse {
        return Some((r.status, r.component.to_string()));
    }
    assert_eq!(pre.action, Action::Forward);
    let sent = pre.body.unwrap_or(bytes);
    call.admit(&sent).unwrap().refuse.map(|r| (r.status, r.component.to_string()))
}

fn prose(n: usize) -> String {
    (0..n).map(|i| format!("Paragraph {i} explains how the nightly batch reconciles the ledger entries for team {i}. ")).collect()
}

fn body(text: &str) -> Value {
    json!({"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [{"role": "user", "content": text}]})
}

#[test]
fn a_rule_on_context_tokens_blocks_when_the_kind_is_over_and_not_otherwise() {
    let big = body(&prose(400));
    assert!(prose(400).len() > 30_000); // far over 3,000 estimated tokens, far under 100,000
    let blocked = run(rule("request.context_tokens_text", ">", 3000), &big);
    assert_eq!(blocked, Some((400, "runaway_guard".to_string())));
    // under the limit, a kind the body does not have, and no facts for another kind: forwarded
    assert_eq!(run(rule("request.context_tokens_text", ">", 100_000), &big), None);
    assert_eq!(run(rule("request.context_tokens_table", ">", 0), &big), None);
    assert_eq!(run(rule("request.context_items_text", ">=", 1), &body("short")), Some((400, "runaway_guard".to_string())));
}

#[test]
fn a_rule_on_ungranted_tool_outputs_blocks_and_an_unresolved_tool_is_never_granted() {
    let with_call = json!({"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]});
    let orphan = json!({"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [
        {"role": "user", "content": "go"},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "gone", "content": "ok"}]}]});
    let r = rule("request.tool_outputs_ungranted", ">=", 1);
    // the bundle has tool filtering in force and does not withhold Bash: a known tool is not ungranted
    assert_eq!(run(r.clone(), &with_call), None);
    // the tool that made the output is not in the request: never treated as granted
    assert_eq!(run(r, &orphan), Some((400, "runaway_guard".to_string())));
}
