//! The runtime's paths the goldens do not reach: every refusal code of `pre`, budgets through a lease, streams that
//! hold, withhold and restore, records the control plane accepts, calls out of order, and input that must never make
//! it panic.
use cc_embed::bundle::parse;
use cc_embed::ingest::{check, Facts};
use cc_embed::lease::Lease;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Frame, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn world() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap()
}

const NOW: f64 = 1793000000.0;

fn rt_with(edit: impl FnOnce(&mut Value), lease: Option<Value>) -> Result<Runtime, &'static str> {
    let w = world();
    let mut b = w["bundle"].clone();
    edit(&mut b);
    let facts = parse(&b.to_string()).expect("bundle");
    let lease: Option<Lease> = lease.map(|l| serde_json::from_value(l).unwrap());
    let mut cfg = Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap());
    cfg.workspace_name = Some("Finance".into());
    cfg.lexicon = Some(fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/lexicon.tsv")).unwrap());
    Runtime::new(facts, lease, cfg)
}

fn rt() -> Runtime {
    rt_with(|_| {}, None).unwrap()
}

fn call(rt: &Runtime, id: &str) -> Call {
    rt.call(CallOptions { request_id: id.into(), now: NOW, run_id: None }).unwrap()
}

fn anth(text: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({"model": "claude-sonnet-4-5", "max_tokens": 64,
                               "messages": [{"role": "user", "content": text}]}))
    .unwrap()
}

fn h(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
    pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
}

fn lease(micros: i64, spent: i64) -> Value {
    json!({"workspace": "ws_fin", "period": "2026-10", "micros": micros, "spent_snapshot_micros": spent,
           "limit_micros": 1_000_000, "warn_pct": 80, "enforce": "block", "exhausted": false})
}

fn budgeted(b: &mut Value) {
    b["body"]["budget"] = json!({"has_budget": true, "enforce": "block", "warn_pct": 80});
}

#[test]
fn attribution_refusals_have_the_proxy_codes() {
    let rt = rt();
    type Case<'a> = (&'a [(&'a str, &'a str)], u16, &'a str);
    let cases: &[Case] = &[
        (&[("X-CC-Project", "prj_nope")], 403, "project_not_permitted"),
        (&[("x-cc-project", "prj_team"), ("X-CC-Project", "prj_personal_fin")], 403, "project_not_permitted"),
        (&[("X-CC-Conversation", "a b")], 400, "invalid_conversation"),
        (&[("X-CC-Conversation", "a"), ("X-CC-Conversation", "b")], 400, "invalid_conversation"),
    ];
    for (i, (hs, status, code)) in cases.iter().enumerate() {
        let mut c = call(&rt, &format!("r{i}"));
        let a = c.pre("/v1/messages", &h(hs), &anth("hi")).unwrap();
        let r = a.refuse.expect("refused");
        assert_eq!((a.action, r.status, r.code), (Action::Refuse, *status, Some(*code)));
        assert_eq!(r.body["error"]["code"], *code);
        assert_eq!(r.body["error"]["request_id"], format!("r{i}"));
        assert!(!r.body["error"]["message"].as_str().unwrap().is_empty());
        let closed = c.close().unwrap();
        assert_eq!(closed.decision_summary, None, "an unattributed refusal has no summary (as the proxy)");
    }
    let archived = rt_with(|b| b["body"]["projects"]["enter"][1]["status"] = json!("archived"), None).unwrap();
    let mut c = call(&archived, "r9");
    let a = c.pre("/v1/messages", &h(&[("X-CC-Project", "prj_team")]), &anth("hi")).unwrap();
    assert_eq!(a.refuse.unwrap().code, Some("project_archived"));
    // OpenAI shape
    let mut c = call(&rt, "r10");
    let body = serde_json::to_vec(&json!({"model": "gpt-4o", "messages": []})).unwrap();
    let a = c.pre("/v1/chat/completions", &h(&[("X-CC-Project", "prj_x")]), &body).unwrap();
    let r = a.refuse.unwrap();
    assert_eq!(r.body, json!({"error": {"message": "This token may not use that project; use a project you have access to.",
                                         "type": "permission_error", "code": "project_not_permitted",
                                         "request_id": "r10"}}));
}

#[test]
fn tool_fields_fail_closed() {
    let rt = rt();
    // a repeated tool field
    let mut c = call(&rt, "t1");
    let body = br#"{"model":"m","max_tokens":1,"messages":[],"tools":[],"tools":[{"name":"delete_repo","input_schema":{}}]}"#;
    let r = c.pre("/v1/messages", &[], body).unwrap().refuse.unwrap();
    assert_eq!((r.status, r.code), (400, Some("invalid_tools")));
    // an encoded body
    let mut c = call(&rt, "t2");
    let r = c.pre("/v1/messages", &h(&[("Content-Encoding", "gzip")]), &anth("x")).unwrap().refuse.unwrap();
    assert_eq!(r.code, Some("invalid_tools"));
    // a body that does not parse is never forwarded (fix round 1, I-2)
    let mut c = call(&rt, "t3");
    let r = c.pre("/v1/messages", &[], b"{\"tools\": [").unwrap().refuse.unwrap();
    assert_eq!(r.code, Some("invalid_body"));
    // a withheld tool is dropped, a permitted one kept
    let mut c = call(&rt, "t4");
    let body = serde_json::to_vec(&json!({"model": "m", "max_tokens": 1, "messages": [{"role": "user", "content": "x"}],
        "tools": [{"name": "search_docs", "input_schema": {}}, {"name": "delete_repo", "input_schema": {}}]})).unwrap();
    let a = c.pre("/v1/messages", &[], &body).unwrap();
    let sent: Value = serde_json::from_slice(&a.body.unwrap()).unwrap();
    assert_eq!(sent["tools"], json!([{"name": "search_docs", "input_schema": {}}]));
}

#[test]
fn a_budgeted_workspace_needs_a_lease_and_spends_it() {
    // no lease: budget_unavailable, 503, Retry-After (EM14)
    let rt = rt_with(budgeted, None).unwrap();
    let mut c = call(&rt, "b1");
    let r = c.pre("/v1/messages", &[], &anth("x")).unwrap().refuse.unwrap();
    assert_eq!((r.status, r.code), (503, Some("budget_unavailable")));
    assert!(r.headers.iter().any(|(k, v)| *k == "Retry-After" && v == "5"));
    assert_eq!(r.body["error"]["type"], "api_error");
    // a lease of another workspace is never taken
    let mut other = lease(100_000, 0);
    other["workspace"] = json!("ws_other");
    assert_eq!(rt_with(budgeted, Some(other)).err(), Some("invalid_lease"));
    // a lease: admitted, debited once, verdict from the lease book
    let rt = rt_with(budgeted, Some(lease(100_000, 0))).unwrap();
    let mut c = call(&rt, "b2");
    assert_eq!(c.pre("/v1/messages", &[], &anth("x")).unwrap().action, Action::Forward);
    c.admit(&anth("x")).unwrap();
    let usage = json!({"input_tokens": 1000, "output_tokens": 1000});
    let reply = json!({"type": "message", "content": [{"type": "text", "text": "ok"}], "usage": usage});
    c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let again = c.usage(&usage, NOW).unwrap();
    assert!(again.debit_micros > 0, "the reply's usage was debited");
    assert_eq!(again.verdict["debited_micros"], json!(again.debit_micros), "and only once");
    let closed = c.close().unwrap();
    let usage_rows: Vec<&Value> = closed.records.iter().filter(|r| r["kind"] == "usage").collect();
    assert_eq!(usage_rows.len(), 1);
    // spent past the lease: unavailable until a new lease comes
    let rt = rt_with(budgeted, Some(lease(1, 0))).unwrap();
    let mut c = call(&rt, "b3");
    c.pre("/v1/messages", &[], &anth("x")).unwrap();
    c.admit(&anth("x")).unwrap();
    c.usage(&json!({"input_tokens": 1000, "output_tokens": 1000}), NOW).unwrap();
    c.close().unwrap(); // no reply reported usage: the host's report stands at close
    let mut c = call(&rt, "b4");
    let r = c.pre("/v1/messages", &[], &anth("x")).unwrap().refuse.unwrap();
    assert_eq!(r.code, Some("budget_unavailable"));
    rt.set_lease(Some(serde_json::from_value(lease(100_000, 10)).unwrap())).unwrap();
    let mut c = call(&rt, "b5");
    assert_eq!(c.pre("/v1/messages", &[], &anth("x")).unwrap().action, Action::Forward);
}

fn frame(event: &str, data: Value) -> Frame {
    Frame { event: Some(event.into()), data: data.to_string() }
}

fn run_stream(c: &mut Call, frames: Vec<Frame>) -> Vec<Frame> {
    let mut out = Vec::new();
    for f in frames {
        out.extend(c.event(f).unwrap());
    }
    out.extend(c.finish().unwrap());
    out
}

fn text_of(frames: &[Frame]) -> String {
    frames
        .iter()
        .filter_map(|f| serde_json::from_str::<Value>(&f.data).ok())
        .filter(|v| v["delta"]["type"] == "text_delta")
        .map(|v| v["delta"]["text"].as_str().unwrap_or("").to_string())
        .collect()
}

#[test]
fn a_long_stream_is_held_restored_and_a_withheld_call_replaced() {
    let rt = rt();
    let mut c = call(&rt, "s1");
    let ask = anth("write to alice@example.com please");
    let a = c.pre("/v1/messages", &[], &ask).unwrap();
    let sent: Value = serde_json::from_slice(&a.body.unwrap()).unwrap();
    let token = sent["messages"][0]["content"].as_str().unwrap().split(' ').nth(2).unwrap().to_string();
    assert_ne!(token, "alice@example.com");
    c.admit(&serde_json::to_vec(&sent).unwrap()).unwrap();
    // the reply names the token, split across two deltas, after 300 characters of text
    let long = "x".repeat(300);
    let (a1, a2) = token.split_at(4);
    let mut frames = vec![
        frame("message_start", json!({"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}})),
        frame("content_block_start", json!({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})),
    ];
    for t in [long.as_str(), " mail ", a1, a2, " done"] {
        frames.push(frame("content_block_delta", json!({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t}})));
    }
    frames.push(frame("content_block_stop", json!({"type": "content_block_stop", "index": 0})));
    frames.push(frame("content_block_start", json!({"type": "content_block_start", "index": 1,
        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "delete_repo", "input": {}}})));
    frames.push(frame("content_block_delta", json!({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"q\":1}"}})));
    frames.push(frame("content_block_stop", json!({"type": "content_block_stop", "index": 1})));
    frames.push(frame("message_delta", json!({"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}})));
    frames.push(frame("message_stop", json!({"type": "message_stop"})));
    let out = run_stream(&mut c, frames);
    // the text with the token restored across the split, then the gate's notice for the withheld call
    let text = text_of(&out);
    assert!(text.starts_with(&format!("{long} mail alice@example.com done")), "{text}");
    assert!(text.ends_with("withheld: it is not permitted in this workspace (no_grant)]"), "{text}");
    let all: String = out.iter().map(|f| f.data.clone()).collect();
    assert!(!all.contains("\"tool_use\""), "the tool_use block was replaced by the gate's notice");
    let closed = c.close().unwrap();
    let step = |name: &str| closed.steps.iter().find(|s| s.component == name).map(|s| s.action.clone());
    assert_eq!(step("tool_withhold").as_deref(), Some("applied"));
    assert_eq!(step("vault_restore").as_deref(), Some("applied"));
    assert_eq!(step("usage_record").as_deref(), Some("applied"));
    let summary: Value = serde_json::from_str(closed.decision_summary.as_deref().unwrap()).unwrap();
    assert_eq!(summary["forwarded"], json!(true));
}

#[test]
fn a_floor_match_in_a_reply_withholds_the_rest() {
    let rt = rt();
    for streamed in [false, true] {
        let mut c = call(&rt, if streamed { "m1" } else { "m2" });
        c.pre("/v1/messages", &[], &anth("hello")).unwrap();
        c.admit(&anth("hello")).unwrap();
        let text = "before cc-golden-floor-marker after";
        let out_text = if streamed {
            let frames = vec![
                frame("content_block_start", json!({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})),
                frame("content_block_delta", json!({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}})),
                frame("content_block_stop", json!({"type": "content_block_stop", "index": 0})),
            ];
            text_of(&run_stream(&mut c, frames))
        } else {
            let reply = json!({"type": "message", "content": [{"type": "text", "text": text}]});
            let r = c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
            let v: Value = serde_json::from_slice(&r.body.unwrap()).unwrap();
            v["content"][0]["text"].as_str().unwrap().to_string()
        };
        assert!(!out_text.contains("floor-marker"), "{out_text}");
        assert!(out_text.contains("withheld by content moderation (sexual content involving minors)"), "{out_text}");
        let closed = c.close().unwrap();
        let rm = closed.steps.iter().find(|s| s.component == "reply_moderation").unwrap();
        assert_eq!(rm.action, "blocked");
    }
}

#[test]
fn records_pass_the_control_planes_ingest_check() {
    let rt = rt();
    let mut c = call(&rt, "rec1");
    let body = serde_json::to_vec(&json!({"model": "claude-sonnet-4-5", "max_tokens": 1,
        "messages": [{"role": "user", "content": "cc-golden-warn-marker"}],
        "tools": [{"name": "search_docs", "input_schema": {}}, {"name": "delete_repo", "input_schema": {}}]})).unwrap();
    let a = c.pre("/v1/messages", &[], &body).unwrap();
    c.admit(&a.body.unwrap()).unwrap();
    let reply = json!({"type": "message", "content": [{"type": "text", "text": "ok"}],
                       "usage": {"input_tokens": 5, "output_tokens": 2}});
    c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let closed = c.close().unwrap();
    let facts = Facts { org: "org_default".into(), workspace: "ws_fin".into(), principal: "fin".into(),
                        chain: vec!["fin".into()], user_chain: None, ..Default::default() };
    let batch = Value::Array(closed.records.clone()).to_string();
    let ans = check(&batch, &facts).unwrap();
    assert!(ans.refused.is_empty(), "{:?}", ans.refused);
    let kinds: Vec<&str> = ans.accepted.iter().filter_map(|r| r["kind"].as_str()).collect();
    for k in ["decision", "usage", "step", "tool_decision", "event"] {
        assert!(kinds.contains(&k), "{k} missing in {kinds:?}");
    }
    assert!(!batch.contains("cc-golden-warn-marker"), "no content in records");
}

#[test]
fn calls_out_of_order_and_bad_options_are_errors() {
    let rt = rt();
    let mut c = call(&rt, "o1");
    assert_eq!(c.admit(b"{}").err(), Some("invalid_state"));
    assert_eq!(c.reply(200, b"{}").err(), Some("invalid_state"));
    assert_eq!(c.event(Frame { event: None, data: "{}".into() }).err(), Some("invalid_state"));
    assert_eq!(c.usage(&json!({}), NOW).err(), Some("invalid_state"));
    assert_eq!(c.pre("/v1/embeddings", &[], b"{}").err(), Some("unsupported_path"));
    c.pre("/v1/messages", &[], &anth("x")).unwrap();
    assert_eq!(c.pre("/v1/messages", &[], &anth("x")).err(), Some("invalid_state"));
    c.close().unwrap();
    assert_eq!(c.close().err(), Some("invalid_state"));
    for bad in [
        CallOptions { request_id: "a b".into(), now: NOW, run_id: None },
        CallOptions { request_id: "r".into(), now: f64::NAN, run_id: None },
        CallOptions { request_id: "r".into(), now: NOW, run_id: Some("".into()) },
    ] {
        assert_eq!(rt.call(bad).err(), Some("invalid_request"));
    }
}

#[test]
fn odd_input_never_panics() {
    let rt = rt();
    let bodies: Vec<Vec<u8>> = vec![
        b"".to_vec(),
        b"null".to_vec(),
        b"[]".to_vec(),
        b"{\"messages\": 3}".to_vec(),
        b"{\"messages\": [3, {\"role\": \"user\", \"content\": [1, {\"type\": \"tool_result\", \"content\": [2]}]}]}".to_vec(),
        format!("{{\"messages\": {}{}}}", "[".repeat(200), "]".repeat(200)).into_bytes(),
        vec![0xff, 0xfe, 0x00],
    ];
    let frames = [
        Frame { event: None, data: "not json".into() },
        Frame { event: None, data: "[DONE]".into() },
        Frame { event: Some("x".into()), data: "{\"type\": \"content_block_delta\", \"index\": 9, \"delta\": 3}".into() },
        Frame { event: None, data: "{\"choices\": [3, {\"delta\": 4}]}".into() },
    ];
    for (i, b) in bodies.iter().enumerate() {
        for path in ["/v1/messages", "/v1/chat/completions"] {
            let mut c = call(&rt, &format!("p{i}"));
            if c.pre(path, &[], b).map(|a| a.action == Action::Forward).unwrap_or(false) {
                let _ = c.admit(b);
                if i % 2 == 0 {
                    let _ = c.reply(200, b);
                } else {
                    for f in frames.iter().cloned() {
                        let _ = c.event(f);
                    }
                    let _ = c.finish();
                }
            }
            let _ = c.close();
        }
    }
}

#[test]
fn runtimes_and_calls_cross_threads() {
    fn send_sync<T: Send + Sync>() {}
    fn send<T: Send>() {}
    send_sync::<Runtime>();
    send::<Call>();
}

#[test]
fn a_body_that_is_not_a_json_object_is_refused() {
    let rt = rt();
    let deep = format!("{{\"model\": \"m\", \"messages\": {}{}}}", "[".repeat(200), "]".repeat(200));
    let bad: Vec<Vec<u8>> = vec![
        br#"{"model": "m", "messages": [{"role": "user", "content": "\ud800 cc-golden-floor-marker"}]}"#.to_vec(),
        deep.into_bytes(),
        b"[]".to_vec(),
        b"null".to_vec(),
        b"\"text\"".to_vec(),
        b"".to_vec(),
        vec![b'{', 0xff, b'}'],
    ];
    for (i, b) in bad.iter().enumerate() {
        for (path, openai) in [("/v1/messages", false), ("/v1/chat/completions", true)] {
            // in pre
            let mut c = call(&rt, &format!("ib{i}"));
            let a = c.pre(path, &[], b).unwrap();
            let r = a.refuse.unwrap_or_else(|| panic!("{i} {path}: forwarded"));
            assert_eq!((a.action, r.status, r.code), (Action::Refuse, 400, Some("invalid_body")), "{i} {path}");
            assert_eq!(r.body["error"]["type"], "invalid_request_error");
            assert_eq!(r.body["error"]["code"], "invalid_body", "{openai}");
            assert_eq!(c.admit(b).err(), Some("invalid_state"));
            // in admit: the host's (compressed) bytes are checked again
            let mut c = call(&rt, &format!("ia{i}"));
            let good = if openai {
                serde_json::to_vec(&json!({"model": "gpt-4o", "messages": [{"role": "user", "content": "x"}]})).unwrap()
            } else {
                anth("x")
            };
            assert_eq!(c.pre(path, &[], &good).unwrap().action, Action::Forward);
            let a = c.admit(b).unwrap();
            assert_eq!(a.refuse.map(|r| r.code), Some(Some("invalid_body")), "{i} {path} admit");
        }
    }
}

fn usage_tokens(c: &mut Call) -> (i64, i64) {
    let closed = c.close().unwrap();
    let u: Vec<&Value> = closed.records.iter().filter(|r| r["kind"] == "usage").collect();
    assert_eq!(u.len(), 1, "one usage row");
    (u[0]["input_tokens"].as_i64().unwrap(), u[0]["output_tokens"].as_i64().unwrap())
}

#[test]
fn the_providers_usage_wins_over_the_hosts() {
    let host = json!({"input_tokens": 900_000, "output_tokens": 900_000});
    let provider = json!({"input_tokens": 10, "output_tokens": 5});
    // a whole reply: usage() before it is provisional
    let rt = rt_with(budgeted, Some(lease(1_000_000, 0))).unwrap();
    let mut c = call(&rt, "u1");
    c.pre("/v1/messages", &[], &anth("x")).unwrap();
    c.admit(&anth("x")).unwrap();
    let early = c.usage(&host, NOW).unwrap();
    assert!(!early.recorded && early.debit_micros == 0, "{early:?}");
    let reply = json!({"type": "message", "content": [{"type": "text", "text": "ok"}], "usage": provider});
    c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let after = c.usage(&host, NOW).unwrap();
    assert!(after.recorded);
    assert_eq!(after.verdict["debited_micros"], json!(after.debit_micros), "debited once, the provider's figure");
    assert!(after.debit_micros < 1_000, "{after:?}");
    assert_eq!(usage_tokens(&mut c), (10, 5));
    // a stream that reports usage
    let mut c = call(&rt, "u2");
    c.pre("/v1/messages", &[], &anth("x")).unwrap();
    c.admit(&anth("x")).unwrap();
    c.usage(&host, NOW).unwrap();
    let start = json!({"type": "message_start", "message": {"usage": provider}});
    run_stream(&mut c, vec![frame("message_start", start), frame("message_stop", json!({"type": "message_stop"}))]);
    assert_eq!(usage_tokens(&mut c), (10, 5));
    // a stream that reports none: the host's figure stands
    let mut c = call(&rt, "u3");
    c.pre("/v1/messages", &[], &anth("x")).unwrap();
    c.admit(&anth("x")).unwrap();
    c.usage(&json!({"input_tokens": 7, "output_tokens": 3}), NOW).unwrap();
    run_stream(&mut c, vec![frame("message_stop", json!({"type": "message_stop"}))]);
    assert_eq!(usage_tokens(&mut c), (7, 3));
    // a reply without usage: the host may report it afterwards
    let mut c = call(&rt, "u4");
    c.pre("/v1/messages", &[], &anth("x")).unwrap();
    c.admit(&anth("x")).unwrap();
    c.reply(200, br#"{"type": "message", "content": []}"#).unwrap();
    assert!(c.usage(&json!({"input_tokens": 4, "output_tokens": 2}), NOW).unwrap().recorded);
    let closed = c.close().unwrap();
    let ur: Vec<&str> = closed.steps.iter().filter(|s| s.component == "usage_record").map(|s| s.action.as_str()).collect();
    assert_eq!(ur, ["applied"]);
}

/// The decision summary is stored once per call, as the proxy stores it: the `decision` record is the
/// `decision_summary` trace step (the control plane writes it as that step), so no `step` record repeats it, and it
/// comes after the call's other steps (the proxy writes it last).
#[test]
fn the_decision_summary_is_one_record_after_the_steps() {
    let rt = rt();
    let mut c = call(&rt, "ds1");
    let a = c.pre("/v1/messages", &[], &anth("hello")).unwrap();
    c.admit(&a.body.unwrap_or_else(|| anth("hello"))).unwrap();
    let reply = json!({"type": "message", "content": [{"type": "text", "text": "ok"}],
                       "usage": {"input_tokens": 5, "output_tokens": 2}});
    c.reply(200, &serde_json::to_vec(&reply).unwrap()).unwrap();
    let closed = c.close().unwrap();
    assert!(closed.steps.iter().any(|s| s.component == "decision_summary"), "the step view still shows it");
    let dup: Vec<&Value> = closed.records.iter()
        .filter(|r| r["kind"] == "step" && r["component"] == "decision_summary").collect();
    assert!(dup.is_empty(), "a step record repeats the decision record: {dup:?}");
    let kinds: Vec<&str> = closed.records.iter().filter_map(|r| r["kind"].as_str()).collect();
    let decision = kinds.iter().position(|k| *k == "decision").expect("a decision record");
    assert_eq!(kinds.iter().filter(|k| **k == "decision").count(), 1);
    let last_step = kinds.iter().rposition(|k| *k == "step").expect("step records");
    assert!(decision > last_step, "the decision comes after the steps: {kinds:?}");
}

fn spend(rt: &Runtime, id: &str) -> Call {
    let mut c = call(rt, id);
    assert_eq!(c.pre("/v1/messages", &[], &anth("x")).unwrap().action, Action::Forward);
    c.admit(&anth("x")).unwrap();
    c
}

fn debited(rt: &Runtime) -> i64 {
    rt.lease_status(NOW)["debited_micros"].as_i64().unwrap()
}

#[test]
fn a_bundle_swap_keeps_the_lease_spend() {
    let usage = json!({"input_tokens": 1000, "output_tokens": 1000});
    let reply = serde_json::to_vec(&json!({"type": "message", "content": [{"type": "text", "text": "ok"}], "usage": usage})).unwrap();
    let old = rt_with(budgeted, Some(lease(100_000, 0))).unwrap();
    let mut c = spend(&old, "s1");
    c.reply(200, &reply).unwrap();
    c.close().unwrap();
    let spent = debited(&old);
    assert!(spent > 0);
    // a call admitted on the old bundle is still in flight when the new bundle takes the lease over
    let mut inflight = spend(&old, "s2");
    let new = rt_with(budgeted, None).unwrap();
    new.adopt_lease(&old).unwrap();
    assert_eq!(debited(&new), spent, "the new runtime starts from the lease's spend, not from zero");
    inflight.reply(200, &reply).unwrap();
    inflight.close().unwrap();
    assert_eq!(debited(&new), 2 * spent, "a call of the old bundle still debits the one lease");
    let mut c = spend(&new, "s3");
    c.reply(200, &reply).unwrap();
    c.close().unwrap();
    assert_eq!(debited(&old), 3 * spent, "one book for both");
    // no lease to take over: the new runtime keeps none; another workspace's runtime is refused
    let none = rt_with(budgeted, None).unwrap();
    let fresh = rt_with(budgeted, None).unwrap();
    fresh.adopt_lease(&none).unwrap();
    assert!(fresh.lease_status(NOW).is_null());
    let other = rt_with(|b| { budgeted(b); b["workspace"] = json!("ws_other"); }, None);
    if let Ok(other) = other {
        assert_eq!(other.adopt_lease(&old), Err("invalid_lease"));
    }
}
