//! Request-thread cost of telemetry (ignored by default; run in release):
//!     cargo test -p cc-telemetry --release --test bench -- --ignored --nocapture
//! A 3 MB request (1500 history pieces of 2 KB, as the cc-rules bench) whose newest turn carries 20 tool results:
//! classify (the only telemetry work on the request thread besides one queue put) must stay far inside the
//! proxy's p50 < 5 ms added-latency budget. build_request runs on the writer thread; it is reported, not gated.
use cc_telemetry::catalog::{Catalog, Facts};
use cc_telemetry::classify::{classify, default_patterns};
use cc_telemetry::guard::ExportGuard;
use cc_telemetry::records::{build_request, RequestFacts};
use serde_json::{json, Value};
use std::time::Instant;

fn body() -> Value {
    let mut messages: Vec<Value> = (0..1500)
        .map(|i| {
            let role = if i % 2 == 0 { "user" } else { "assistant" };
            json!({"role": role, "content": [{"type": "text", "text": format!("{i:05} {}", "x".repeat(2043))}]})
        })
        .collect();
    messages.push(json!({"role": "assistant", "content": (0..20).map(|i| json!({"type": "tool_use", "id": format!("t{i}"),
        "name": "Bash", "input": {"command": "git status"}})).collect::<Vec<_>>()}));
    messages.push(json!({"role": "user", "content": (0..20).map(|i| json!({"type": "tool_result", "tool_use_id": format!("t{i}"),
        "content": "x".repeat(2000)})).collect::<Vec<_>>()}));
    json!({"model": "claude-opus-5-5", "messages": messages})
}

fn p50(mut v: Vec<f64>) -> f64 {
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    v[v.len() / 2]
}

#[test]
#[ignore]
fn classify_p50_is_far_inside_the_request_budget() {
    let b = body();
    let pats = default_patterns();
    for _ in 0..20 {
        classify(&&b, "claude_code", "2.1.291", pats, false);
    }
    let ts: Vec<f64> = (0..200).map(|_| {
        let t0 = Instant::now();
        let c = classify(&&b, "claude_code", "2.1.291", pats, false);
        assert_eq!(c.decisions.len(), 20);
        t0.elapsed().as_secs_f64() * 1000.0
    }).collect();
    let m = p50(ts);
    println!("classify p50 {m:.4} ms");
    assert!(m < 0.5, "classify p50 {m} ms");

    let g = ExportGuard::new(Catalog::new(&Facts { components: vec!["forward".into()], actions: vec!["passed".into()] }), "debug", Some(vec![7; 32]));
    let f: RequestFacts = serde_json::from_value(json!({"client": "claude_code", "provider": "anthropic", "model": "claude-opus-5-5",
        "started_at": 1.0, "marks": {"send": 3.0, "done": 90.0}, "run_id": "r", "request_id": "q",
        "steps": (0..18).map(|_| json!({"component": "forward", "action": "passed"})).collect::<Vec<_>>(),
        "usage": {"input_tokens": 1, "output_tokens": 1}, "cost_usd": 0.1,
        "decisions": (0..20).map(|_| json!({"tool": "Bash", "command_class": "git status", "outcome": "approved", "gap_ms": 10})).collect::<Vec<_>>()})).unwrap();
    let ts: Vec<f64> = (0..200).map(|_| { let t0 = Instant::now(); build_request(&g, &f); t0.elapsed().as_secs_f64() * 1000.0 }).collect();
    println!("build_request (writer thread) p50 {:.4} ms", p50(ts));
}
