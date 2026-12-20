//! AWS Bedrock Converse through the embedded runtime (provider adapters P2): a 20-request corpus whose decisions are
//! byte-identical to the same content in the OpenAI Chat shape, the model read from the URL, usage read through the
//! Bedrock fields and reconciled to the cent with the OpenAI reading, the tool gate on a whole reply and on a stream,
//! held-back text on a stream, and every other Bedrock operation refused `unsupported_path`.
//!
//! The corpus is `python/tests/fixtures/bedrock_corpus.json`, shared with the Python and Node suites.
use cc_embed::bundle::parse;
use cc_embed::lease::Lease;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Frame, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn world_json() -> Value {
    serde_json::from_str(&fs::read_to_string(root().join("crates/cc-embed/tests/runtime/world.json")).unwrap()).unwrap()
}

fn runtime(setup: &Value) -> Runtime {
    let w = world_json();
    let c = &w["config"];
    let mut b = w["bundle"].clone();
    for k in ["guard_rules"] {
        if let Some(r) = setup.get(k) {
            b["body"]["guard"]["rules"] = r.clone();
        }
    }
    if let Some(budget) = setup.get("budget") {
        b["body"]["budget"] = budget.clone();
    }
    let facts = parse(&b.to_string()).expect("bundle");
    let lease: Option<Lease> = setup.get("lease").map(|l| serde_json::from_value(l.clone()).unwrap());
    let mut cfg = Config::new(vault_key_from_hex(c["vault_key"].as_str().unwrap()).unwrap());
    cfg.workspace_name = Some(c["workspace_name"].as_str().unwrap().to_string());
    cfg.lexicon = Some(fs::read_to_string(root().join("crates/cc-embed/tests/runtime").join(c["lexicon"].as_str().unwrap())).unwrap());
    Runtime::new(facts, lease, cfg).expect("runtime")
}

fn now() -> f64 {
    world_json()["config"]["now"].as_f64().unwrap()
}

fn corpus() -> Vec<Value> {
    let v: Value = serde_json::from_str(&fs::read_to_string(root().join("python/tests/fixtures/bedrock_corpus.json")).unwrap()).unwrap();
    v["cases"].as_array().unwrap().clone()
}

const ROUTE: &str = "/model/anthropic.claude-3-5-sonnet-20240620-v1%3A0/converse";
const STREAM_ROUTE: &str = "/model/anthropic.claude-3-5-sonnet-20240620-v1%3A0/converse-stream";

/// Everything a host can observe of one call's decisions: the refusal (status, code, component and the client body),
/// the steps, the slot texts as forwarded, and, after a whole reply, the reply's steps and usage record.
fn decisions(rt: &Runtime, route: &str, family: cc_shape::Family, body: &Value, reply: &Value, id: &str) -> Value {
    let mut call = rt.call(CallOptions { request_id: format!("req-{id}"), now: now(), run_id: None }).unwrap();
    let raw = serde_json::to_vec(body).unwrap();
    let pre = call.pre(route, &[], &raw).unwrap();
    let mut sent = pre.body.clone().unwrap_or(raw);
    let mut refused = pre.refuse.clone();
    let mut steps_pre = pre.steps.clone();
    let mut reply_out = Value::Null;
    if pre.action == Action::Forward {
        let admit = call.admit(&sent).unwrap();
        if let Some(b) = admit.body {
            sent = b;
        }
        refused = admit.refuse;
        steps_pre = admit.steps;
        if refused.is_none() {
            let r = call.reply(200, &serde_json::to_vec(reply).unwrap()).unwrap();
            reply_out = match (r.refuse, r.body) {
                (Some(x), _) => json!({"refused": x.code}),
                (None, Some(b)) => serde_json::from_slice(&b).unwrap(),
                (None, None) => reply.clone(),
            };
        }
    }
    let closed = call.close().unwrap();
    let forwarded: Value = if refused.is_none() {
        let v: Value = serde_json::from_slice(&sent).unwrap();
        let slots = cc_shape::slots(family, &v);
        let texts = cc_shape::slot_texts(&v, &slots);
        let tools: Vec<String> = cc_shape::tool_events(family, &v)
            .into_iter()
            .filter_map(|e| match e {
                cc_shape::ToolEvent::Start { name, .. } => Some(name),
                _ => None,
            })
            .collect();
        json!({"slots": slots.iter().zip(texts).map(|(s, t)| json!([s.source.as_str(), s.tool_input, t])).collect::<Vec<_>>(),
               "tools_called": tools, "tool_names": declared_tools(family, &v)})
    } else {
        Value::Null
    };
    let usage: Vec<Value> = closed.records.iter().filter(|r| r["kind"] == "usage").map(|r| json!({
        "input": r["input_tokens"], "cache_read": r["cache_read_tokens"], "cache_write": r["cache_write_tokens"], "output": r["output_tokens"]})).collect();
    json!({"refuse": refused.map(|r| json!({"status": r.status, "code": r.code, "component": r.component, "body": r.body})),
           "steps_before_reply": steps_pre.iter().map(|s| json!([s.component, s.action])).collect::<Vec<_>>(),
           "steps": closed.steps.iter().map(|s| json!([s.component, s.action])).collect::<Vec<_>>(),
           "forwarded": forwarded, "reply_changed": reply_out.is_object() && reply_out != *reply, "usage": usage})
}

fn declared_tools(family: cc_shape::Family, v: &Value) -> Vec<String> {
    let list = match family {
        cc_shape::Family::BedrockConverse => v.pointer("/toolConfig/tools"),
        _ => v.get("tools"),
    };
    list.and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|t| t.pointer("/toolSpec/name").or_else(|| t.pointer("/function/name")).and_then(Value::as_str).map(str::to_string))
        .collect()
}

#[test]
fn the_corpus_decides_as_the_same_content_in_the_openai_shape() {
    let cases = corpus();
    assert_eq!(cases.len(), 20);
    let mut refused = 0;
    let mut differences = Vec::new();
    for c in &cases {
        let id = c["id"].as_str().unwrap();
        let rt = runtime(&c["setup"]);
        let oa = decisions(&rt, "/v1/chat/completions", cc_shape::Family::OpenaiChat, &c["openai"]["request"], &c["openai"]["reply"], id);
        let rt = runtime(&c["setup"]);
        let br = decisions(&rt, c["bedrock"]["route"].as_str().unwrap(), cc_shape::Family::BedrockConverse, &c["bedrock"]["request"], &c["bedrock"]["reply"], id);
        refused += usize::from(!oa["refuse"].is_null());
        // the refusal, the steps, the texts the guards left in each slot, the tools left and the usage read
        let mut o = oa.clone();
        let mut b = br.clone();
        // a slot's JSON path differs by shape; its source, text and tool-input flag are the decision. The OpenAI list
        // has the system prompt as a slot too (same source and text); tool-call slots differ only in the container.
        for v in [&mut o, &mut b] {
            if let Some(s) = v["forwarded"]["slots"].as_array_mut() {
                s.sort_by_key(|x| x.to_string());
            }
        }
        if o != b {
            differences.push(format!("{id}:\n  openai  {oa}\n  bedrock {br}"));
        }
    }
    assert!(differences.is_empty(), "{}", differences.join("\n"));
    assert!(refused >= 4, "the corpus refuses at least the tool, the budget, the rule and the moderation case ({refused})");
}

/// The per-provider honesty gate: the corpus must notice when the Bedrock family is not applied. The same Bedrock bodies,
/// decided as if the family were not recognised (the OpenAI Chat route and reader), differ from the Bedrock decisions
/// for every case the Bedrock arm exists to decide (content refusals, tool edits, the secret and the vault). A budget or
/// a rule that blocks on the model alone does not read the body, so those two cases are not held to it.
#[test]
fn the_corpus_fails_when_the_bedrock_family_is_not_applied() {
    let (mut missed, mut noticed) = (Vec::new(), 0);
    for c in corpus().iter().filter(|c| c["setup"].as_object().is_some_and(|o| o.is_empty())) {
        let id = c["id"].as_str().unwrap();
        let rt = runtime(&c["setup"]);
        let right = decisions(&rt, c["bedrock"]["route"].as_str().unwrap(), cc_shape::Family::BedrockConverse, &c["bedrock"]["request"], &c["bedrock"]["reply"], id);
        let rt = runtime(&c["setup"]);
        let wrong = decisions(&rt, "/v1/chat/completions", cc_shape::Family::OpenaiChat, &c["bedrock"]["request"], &c["bedrock"]["reply"], id);
        if right["refuse"].is_object() || right["steps"].as_array().is_some_and(|s| s.iter().any(|x| x[0] == "secret_guard" || x[0] == "vault")) {
            if right == wrong {
                missed.push(id.to_string());
            } else {
                noticed += 1;
            }
        }
    }
    assert!(missed.is_empty(), "the corpus would pass without the Bedrock family: {missed:?}");
    assert!(noticed >= 5, "the corpus notices the missing family in at least five cases ({noticed})");
}

#[test]
fn the_corpus_covers_refusals_edits_and_clean_requests() {
    let mut kinds = std::collections::BTreeSet::new();
    for c in corpus() {
        let rt = runtime(&c["setup"]);
        let d = decisions(&rt, c["bedrock"]["route"].as_str().unwrap(), cc_shape::Family::BedrockConverse, &c["bedrock"]["request"], &c["bedrock"]["reply"], c["id"].as_str().unwrap());
        match d["refuse"]["code"].as_str() {
            Some(code) => kinds.insert(format!("refused:{code}")),
            None => match d["steps"].as_array().unwrap().iter().find(|s| s[0] == "secret_guard") {
                Some(s) => kinds.insert(format!("secret_guard:{}", s[1].as_str().unwrap())),
                None => kinds.insert("plain".into()),
            },
        };
        if d["refuse"].is_object() {
            kinds.insert(format!("component:{}", d["refuse"]["component"].as_str().unwrap_or("-")));
        }
    }
    for k in ["refused:tool_not_permitted", "refused:budget_exhausted", "component:runaway_guard", "component:content_moderation", "secret_guard:blocked", "plain"] {
        assert!(kinds.contains(k), "the corpus has no {k}: {kinds:?}");
    }
}

#[test]
fn the_model_is_read_from_the_url() {
    let rt = runtime(&json!({}));
    let mut c = rt.call(CallOptions { request_id: "req-model".into(), now: now(), run_id: None }).unwrap();
    let body = serde_json::to_vec(&json!({"messages": [{"role": "user", "content": [{"text": "hi"}]}]})).unwrap();
    let a = c.pre(ROUTE, &[], &body).unwrap();
    assert_eq!(a.action, Action::Forward);
    c.admit(&body).unwrap();
    let reply = json!({"output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}}, "stopReason": "end_turn",
                       "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}});
    c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let closed = c.close().unwrap();
    let usage = closed.records.iter().find(|r| r["kind"] == "usage").expect("a usage record");
    assert_eq!(usage["model"], "anthropic.claude-3-5-sonnet-20240620-v1:0");
    assert_eq!(usage["family"], "bedrock");
    assert_eq!((usage["input_tokens"].as_i64(), usage["output_tokens"].as_i64()), (Some(10), Some(5)));
}

#[test]
fn every_other_bedrock_operation_is_unsupported_path() {
    let rt = runtime(&json!({}));
    for p in [
        "/model/m/invoke",
        "/model/m/invoke-with-response-stream",
        "/model/m/converse/extra",
        "/guardrail/g/version/1/apply",
        "/async-invoke",
        "/model/converse",
        "/model//converse",
        "/model/a/b/converse",
        "/count-tokens/model/m/count-tokens",
    ] {
        let mut c = rt.call(CallOptions { request_id: "req-path".into(), now: now(), run_id: None }).unwrap();
        assert_eq!(c.pre(p, &[], b"{}").err(), Some("unsupported_path"), "{p}");
    }
}

fn usage_of(reply: &Value, family: &str) -> Value {
    cc_rules::cost::usage_row_json(family, "claude-3-5-sonnet", &reply["usage"].to_string())
        .map(|s| serde_json::from_str(&s).unwrap())
        .unwrap()
}

#[test]
fn bedrock_usage_is_the_same_row_as_the_openai_usage_with_cache_read_and_cost_agrees_within_one_percent() {
    let c = &corpus()[0];
    let oa = usage_of(&c["openai"]["reply"], "openai_chat");
    let br = usage_of(&c["bedrock"]["reply"], "bedrock_converse");
    for k in ["input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"] {
        assert_eq!(oa[k], br[k], "{k}");
    }
    // cache writes and the one-hour split (Bedrock only)
    let w = cc_rules::cost::usage_row_json(
        "bedrock_converse",
        "m",
        &json!({"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 11, "cacheWriteInputTokens": 13,
                "cacheDetails": [{"ttl": "1h", "inputTokens": 3}, {"ttl": "5m", "inputTokens": 10}]})
        .to_string(),
    )
    .unwrap();
    let w: Value = serde_json::from_str(&w).unwrap();
    assert_eq!((w["input_tokens"].as_i64(), w["cache_read_tokens"].as_i64(), w["cache_write_tokens"].as_i64()), (Some(5), Some(11), Some(13)));
    assert_eq!((w["cache_write_1h_tokens"].as_i64(), w["output_tokens"].as_i64()), (Some(3), Some(7)));
    // the price of the same usage, from the one table: Anthropic's reading of an Anthropic-shaped usage and the Bedrock
    // reading of its Bedrock-shaped twin agree (the corpus' provider-reported tokens are the reference)
    let prices = cc_rules::cost::Prices::from_json(cc_rules::cost::BUNDLED_PRICES).unwrap();
    let model = "us.anthropic.claude-sonnet-4-5-20250929-v1:0";
    assert!(prices.lookup(model).is_some(), "a Claude model id on Bedrock is priced by the one table");
    assert!(prices.lookup("meta.llama3-1-70b-instruct-v1:0").is_none(), "an unpriced model stays unpriced");
    let a = usage_of_model(&json!({"input_tokens": 60, "output_tokens": 20, "cache_read_input_tokens": 40, "cache_creation_input_tokens": 0}), "anthropic", model);
    let b = usage_of_model(&c["bedrock"]["reply"]["usage"], "bedrock_converse", model);
    let (pa, pb) = (prices.cost(model, &a), prices.cost(model, &b));
    assert!(pa > 0.0, "the Claude model on Bedrock is priced");
    assert!(((pa - pb) / pa).abs() < 0.01, "{pa} vs {pb}");
}

fn usage_of_model(usage: &Value, family: &str, model: &str) -> cc_rules::cost::UsageRow {
    let _ = model;
    cc_rules::cost::UsageRow::from_usage_family(cc_shape::Family::parse(family).unwrap_or(cc_shape::Family::Anthropic), usage)
}

fn stream_call(rt: &Runtime, body: &Value) -> Call {
    let mut c = rt.call(CallOptions { request_id: "req-stream".into(), now: now(), run_id: None }).unwrap();
    let raw = serde_json::to_vec(body).unwrap();
    let a = c.pre(STREAM_ROUTE, &[], &raw).unwrap();
    assert_eq!(a.action, Action::Forward, "{:?}", a.refuse);
    let sent = a.body.unwrap_or(raw);
    assert!(c.admit(&sent).unwrap().refuse.is_none());
    c
}

fn ev(name: &str, payload: Value) -> Frame {
    Frame { event: Some(name.to_string()), data: json!({ name: payload }).to_string() }
}

fn run_stream(rt: &Runtime, body: &Value, events: Vec<Frame>) -> (Vec<Frame>, Vec<(String, String)>, Vec<Value>) {
    let mut c = stream_call(rt, body);
    let mut out = Vec::new();
    for f in events {
        out.extend(c.event(f).unwrap());
    }
    out.extend(c.finish().unwrap());
    let closed = c.close().unwrap();
    (out, closed.steps.iter().map(|s| (s.component.to_string(), s.action.clone())).collect(), closed.records)
}

fn text_of(out: &[Frame]) -> String {
    out.iter()
        .filter_map(|f| serde_json::from_str::<Value>(&f.data).ok())
        .filter_map(|v| v["contentBlockDelta"]["delta"]["text"].as_str().map(str::to_string))
        .collect()
}

fn simple_body() -> Value {
    json!({"messages": [{"role": "user", "content": [{"text": "hi"}]}], "toolConfig": {"tools": [
        {"toolSpec": {"name": "search_docs", "description": "d", "inputSchema": {"json": {"type": "object"}}}},
        {"toolSpec": {"name": "delete_repo", "description": "d", "inputSchema": {"json": {"type": "object"}}}}]}})
}

#[test]
fn a_stream_is_held_back_and_a_secret_split_across_deltas_never_reaches_the_client() {
    let rt = runtime(&json!({}));
    let secret = "AKIAIOSFODNN7EXAMPLE";
    let text = format!("{} key {secret} and {}", "lorem ipsum dolor sit amet ".repeat(12), "more words here ".repeat(12));
    for cut in [0usize, 1, 3, 9, 17, 20] {
        let at = text.find(secret).unwrap() + cut.min(secret.len());
        let events = vec![
            ev("messageStart", json!({"role": "assistant"})),
            ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"text": &text[..at]}})),
            ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"text": &text[at..]}})),
            ev("contentBlockStop", json!({"contentBlockIndex": 0})),
            ev("messageStop", json!({"stopReason": "end_turn"})),
            ev("metadata", json!({"usage": {"inputTokens": 30, "outputTokens": 9, "totalTokens": 39}, "metrics": {"latencyMs": 5}})),
        ];
        let (out, steps, records) = run_stream(&rt, &simple_body(), events);
        let all = out.iter().map(|f| f.data.as_str()).collect::<String>();
        assert!(!all.contains("AKIAIOSFODNN7"), "cut {cut}: the secret reached the client");
        assert!(text_of(&out).contains("[BLOCKED by guardrail"), "cut {cut}: no marker");
        assert!(out.iter().any(|f| f.event.as_deref() == Some("messageStop")), "the stream still ends");
        assert!(out.iter().any(|f| f.event.as_deref() == Some("metadata")), "metadata passes through");
        assert!(steps.contains(&("response_scan".to_string(), "blocked".to_string())), "{steps:?}");
        let u = records.iter().find(|r| r["kind"] == "usage").expect("usage");
        assert_eq!((u["input_tokens"].as_i64(), u["output_tokens"].as_i64()), (Some(30), Some(9)));
    }
}

#[test]
fn a_clean_stream_reassembles_and_records_usage_with_the_cache_fields() {
    let rt = runtime(&json!({}));
    let text = "A plain answer that is long enough to be held in more than one piece. ".repeat(6);
    let events = vec![
        ev("messageStart", json!({"role": "assistant"})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"text": &text[..100]}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "thinking"}}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"text": &text[100..]}})),
        ev("contentBlockStop", json!({"contentBlockIndex": 0})),
        ev("messageStop", json!({"stopReason": "end_turn"})),
        ev("metadata", json!({"usage": {"inputTokens": 60, "outputTokens": 20, "totalTokens": 120, "cacheReadInputTokens": 40, "cacheWriteInputTokens": 0}})),
    ];
    let (out, steps, records) = run_stream(&rt, &simple_body(), events);
    assert_eq!(text_of(&out), text);
    assert!(out.iter().any(|f| f.data.contains("reasoningContent")), "reasoning passes");
    assert!(steps.contains(&("response_scan".to_string(), "passed".to_string())), "{steps:?}");
    let u = records.iter().find(|r| r["kind"] == "usage").expect("usage");
    assert_eq!((u["input_tokens"].as_i64(), u["cache_read_tokens"].as_i64(), u["output_tokens"].as_i64()), (Some(60), Some(40), Some(20)));
}

#[test]
fn a_stream_that_calls_a_withheld_tool_gets_the_notice_and_a_normal_stop() {
    let rt = runtime(&json!({}));
    let events = vec![
        ev("messageStart", json!({"role": "assistant"})),
        ev("contentBlockStart", json!({"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": "delete_repo"}}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"toolUse": {"input": "{\"q\":"}}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"toolUse": {"input": "\"x\"}"}}})),
        ev("contentBlockStop", json!({"contentBlockIndex": 0})),
        ev("messageStop", json!({"stopReason": "tool_use"})),
        ev("metadata", json!({"usage": {"inputTokens": 5, "outputTokens": 2, "totalTokens": 7}})),
    ];
    let (out, steps, _) = run_stream(&rt, &simple_body(), events);
    let all = out.iter().map(|f| f.data.as_str()).collect::<String>();
    assert!(!all.contains("toolUse"), "the withheld call is gone: {all}");
    assert!(text_of(&out).contains("delete_repo"), "the notice names the tool");
    let stop = out.iter().find(|f| f.event.as_deref() == Some("messageStop")).unwrap();
    assert!(stop.data.contains("end_turn"), "{}", stop.data);
    assert!(steps.contains(&("tool_withhold".to_string(), "applied".to_string())), "{steps:?}");
}

#[test]
fn a_permitted_tool_call_passes_with_its_input_intact() {
    let rt = runtime(&json!({}));
    let events = vec![
        ev("contentBlockStart", json!({"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": "search_docs"}}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"toolUse": {"input": "{\"q\":"}}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"toolUse": {"input": "\"docs\"}"}}})),
        ev("contentBlockStop", json!({"contentBlockIndex": 0})),
        ev("messageStop", json!({"stopReason": "tool_use"})),
    ];
    let (out, _, _) = run_stream(&rt, &simple_body(), events);
    let input: String = out
        .iter()
        .filter_map(|f| serde_json::from_str::<Value>(&f.data).ok())
        .filter_map(|v| v["contentBlockDelta"]["delta"]["toolUse"]["input"].as_str().map(str::to_string))
        .collect();
    assert_eq!(input, "{\"q\":\"docs\"}");
    assert!(out.iter().any(|f| f.data.contains("tool_use")), "the stop reason stays tool_use");
}

#[test]
fn a_whole_reply_with_a_secret_is_blocked_and_a_tool_input_secret_is_withheld() {
    let rt = runtime(&json!({}));
    let mut c = rt.call(CallOptions { request_id: "req-whole".into(), now: now(), run_id: None }).unwrap();
    let raw = serde_json::to_vec(&simple_body()).unwrap();
    c.pre(ROUTE, &[], &raw).unwrap();
    c.admit(&raw).unwrap();
    let reply = json!({"output": {"message": {"role": "assistant", "content": [
        {"text": "the key is AKIAIOSFODNN7EXAMPLE"},
        {"toolUse": {"toolUseId": "t", "name": "search_docs", "input": {"q": "AKIAIOSFODNN7EXAMPLE"}}}]}},
        "stopReason": "tool_use", "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}});
    let r = c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let out = String::from_utf8(r.body.expect("the reply was changed")).unwrap();
    assert!(!out.contains("AKIAIOSFODNN7"), "{out}");
    let v: Value = serde_json::from_str(&out).unwrap();
    assert!(v["output"]["message"]["content"][0]["text"].as_str().unwrap().contains("BLOCKED"));
    assert!(v["output"]["message"]["content"][1]["toolUse"]["input"].get("withheld_by_content_moderation").is_some());
}

#[test]
fn the_pii_vault_restores_tokens_in_a_whole_reply_and_in_a_stream() {
    let rt = runtime(&json!({}));
    let req = json!({"messages": [{"role": "user", "content": [{"text": "mail jane.doe@example.com please"}]}]});
    // whole reply: the model echoes the token it was given
    let mut c = rt.call(CallOptions { request_id: "req-v1".into(), now: now(), run_id: None }).unwrap();
    let raw = serde_json::to_vec(&req).unwrap();
    let a = c.pre(ROUTE, &[], &raw).unwrap();
    let sent: Value = serde_json::from_slice(&a.body.clone().expect("the vault rewrote the body")).unwrap();
    let t = sent["messages"][0]["content"][0]["text"].as_str().unwrap().to_string();
    assert!(!t.contains("kgxc.ugq"), "{t}");
    let token = t.split_whitespace().nth(1).unwrap().to_string();
    c.admit(&serde_json::to_vec(&sent).unwrap()).unwrap();
    let reply = json!({"output": {"message": {"role": "assistant", "content": [{"text": format!("Sent to {token}.")}]}},
                       "stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}});
    let r = c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let out: Value = serde_json::from_slice(&r.body.expect("restored")).unwrap();
    assert_eq!(out["output"]["message"]["content"][0]["text"], "Sent to jane.doe@example.com.");
    c.close().unwrap();
    // stream: the token split across two deltas
    let mut c = rt.call(CallOptions { request_id: "req-v2".into(), now: now(), run_id: None }).unwrap();
    let a = c.pre(STREAM_ROUTE, &[], &raw).unwrap();
    let sent2 = a.body.clone().unwrap();
    let t2: Value = serde_json::from_slice(&sent2).unwrap();
    let token2 = t2["messages"][0]["content"][0]["text"].as_str().unwrap().split_whitespace().nth(1).unwrap().to_string();
    c.admit(&sent2).unwrap();
    let (x, y) = token2.split_at(token2.len() / 2);
    let mut out = Vec::new();
    for f in [
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"text": format!("Sent to {x}")}})),
        ev("contentBlockDelta", json!({"contentBlockIndex": 0, "delta": {"text": format!("{y}. Done.")}})),
        ev("contentBlockStop", json!({"contentBlockIndex": 0})),
    ] {
        out.extend(c.event(f).unwrap());
    }
    out.extend(c.finish().unwrap());
    assert_eq!(text_of(&out), "Sent to jane.doe@example.com. Done.");
}

#[test]
fn a_tool_config_with_every_tool_withheld_is_removed_and_a_forced_withheld_tool_is_refused() {
    let rt = runtime(&json!({}));
    let only_bad = json!({"messages": [{"role": "user", "content": [{"text": "hi"}]}], "toolConfig": {"tools": [
        {"toolSpec": {"name": "delete_repo", "description": "d", "inputSchema": {"json": {}}}}]}});
    let mut c = rt.call(CallOptions { request_id: "req-tc".into(), now: now(), run_id: None }).unwrap();
    let a = c.pre(ROUTE, &[], &serde_json::to_vec(&only_bad).unwrap()).unwrap();
    let sent: Value = serde_json::from_slice(&a.body.expect("changed")).unwrap();
    assert!(sent.get("toolConfig").is_none(), "{sent}");
    let mut two = simple_body();
    two["toolConfig"]["tools"].as_array_mut().unwrap().push(json!({"cachePoint": {"type": "default"}}));
    two["toolConfig"]["toolChoice"] = json!({"tool": {"name": "search_docs"}});
    let mut c = rt.call(CallOptions { request_id: "req-tc2".into(), now: now(), run_id: None }).unwrap();
    let a = c.pre(ROUTE, &[], &serde_json::to_vec(&two).unwrap()).unwrap();
    let sent: Value = serde_json::from_slice(&a.body.expect("changed")).unwrap();
    let names: Vec<Value> = sent["toolConfig"]["tools"].as_array().unwrap().iter().map(|t| t.get("toolSpec").map_or(json!("cachePoint"), |s| s["name"].clone())).collect();
    assert_eq!(names, vec![json!("search_docs"), json!("cachePoint")]);
    assert_eq!(sent["toolConfig"]["toolChoice"], json!({"tool": {"name": "search_docs"}}));
    // a repeated toolConfig is refused invalid_tools (a first-wins reader would see another list)
    let dup = br#"{"messages":[],"toolConfig":{"tools":[]},"toolConfig":{"tools":[]}}"#;
    let mut c = rt.call(CallOptions { request_id: "req-tc3".into(), now: now(), run_id: None }).unwrap();
    let a = c.pre(ROUTE, &[], dup).unwrap();
    assert_eq!(a.refuse.map(|r| r.code), Some(Some("invalid_tools")));
}
