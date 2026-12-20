//! Latency of the warm call path (plan Task 4): `pre` + `admit` + `finish` on a 20-message request with 10 tools,
//! p95 <= 300 µs. Run in release: `cargo test -p cc-embed --release --test runtime_bench -- --ignored --nocapture`.
use cc_embed::bundle::parse;
use cc_embed::runtime::{CallOptions, Config, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::time::Instant;

fn request() -> Vec<u8> {
    let mut messages = Vec::new();
    for i in 0..20 {
        let role = if i % 2 == 0 { "user" } else { "assistant" };
        let text = format!("message {i}: please look at the build log and tell me which step failed and why; ").repeat(3);
        messages.push(json!({"role": role, "content": text}));
    }
    let mut tools = vec![json!({"name": "search_docs", "description": "Search.", "input_schema": {"type": "object"}})];
    for i in 1..10 {
        tools.push(json!({"name": format!("tool_{i}"), "description": "A tool.", "input_schema": {"type": "object"}}));
    }
    serde_json::to_vec(&json!({"model": "claude-sonnet-4-5", "max_tokens": 1024, "messages": messages, "tools": tools, "stream": true}))
        .unwrap()
}

#[test]
#[ignore = "latency bench: run in release with --ignored"]
fn pre_admit_finish_p95_is_under_300_us() {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let b = w["bundle"].clone();
    let facts = parse(&b.to_string()).unwrap();
    let rt = Runtime::new(facts, None, Config::new([7; 32])).unwrap();
    let body = request();
    let now = w["config"]["now"].as_f64().unwrap();
    let mut times = Vec::new();
    for i in 0..2_200 {
        let t = Instant::now();
        let mut c = rt.call(CallOptions { request_id: format!("req-{i}"), now, run_id: Some("run-bench".into()) }).unwrap();
        let a = c.pre("/v1/messages", &[], &body).unwrap();
        let sent = a.body.unwrap_or_else(|| body.clone());
        c.admit(&sent).unwrap();
        c.finish().unwrap();
        let el = t.elapsed();
        let _ = c.close();
        if i >= 200 {
            times.push(el.as_secs_f64() * 1e6);
        }
    }
    times.sort_by(f64::total_cmp);
    let p50 = times[times.len() / 2];
    let p95 = times[times.len() * 95 / 100];
    println!("pre+admit+finish: p50 {p50:.1} µs, p95 {p95:.1} µs ({} bytes)", body.len());
    assert!(p95 <= 300.0, "p95 {p95:.1} µs");
}

