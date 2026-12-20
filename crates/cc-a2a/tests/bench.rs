//! Gate latency (ignored by default; run in release):
//!     cargo test -p cc-a2a --release --test bench -- --ignored --nocapture
//! `decide_and_server_64k_p95`: one gateway request with a 64 KiB part towards the agent and a 64 KiB part back.
//! Timed: `decide` (lookups, parts, secret guard, forward) plus `server` (id mapping, reply secret scan, moderation,
//! side fields); building the gate and `prepare` are reported apart. The plan's target is p95 <= 150 us; it is
//! printed, not asserted, because it does not hold on this design (see the task 3 report):
//! - with a 64 KiB **binary** part each way (allowed, nothing scanned) the time is the gate's own work: the strict
//!   parse, the base64 check, the rewrite and the JSON text answers (a 64 KiB part is copied into JSON text twice per
//!   direction, the answer carrying the message as text);
//! - with 64 KiB of **text** each way the time adds `cc_safety`'s three scans of 64 KiB (request secret guard, reply
//!   secret guard, reply moderation), printed beside it as `scan floor`: that floor alone is above 150 us;
//! - a 4 KiB text message is printed for scale.
use cc_a2a::A2aGate;
use serde_json::json;
use std::time::Instant;

fn prose(bytes: usize) -> String {
    let words =
        "the quick brown fox jumps over the lazy dog while the agent plans a route to the airport ";
    words.repeat(bytes / words.len() + 1)[..bytes].to_string()
}

fn p95(mut t: Vec<f64>) -> f64 {
    t.sort_by(|a, b| a.partial_cmp(b).unwrap());
    t[(t.len() * 95 / 100).min(t.len() - 1)]
}

fn state(binary: bool) -> String {
    json!({"agent": "a2a_0123456789abcdef", "workspace": "ws_acme", "chain": ["p_alice"],
        "access": {"allowed": true, "reason": "grant", "depth": 1},
        "status": "approved", "approved": {"digest": "a".repeat(64), "extensions": []},
        "settings": {"on_secrets": null, "moderation": {"redact": [], "block": ["weapons"]},
                     "allow_binary_parts": binary, "file_url_hosts": []},
        "push_enabled": false})
    .to_string()
}

/// (new + prepare p95, decide + server p95) in microseconds.
fn run(state: &str, part: serde_json::Value, rounds: usize) -> (f64, f64) {
    let req = json!({"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
        "params": {"message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [part]}}})
    .to_string();
    let answer =
        json!({"jsonrpc": "2.0", "id": cc_a2a::gate::UPSTREAM_RPC_ID, "result": {"task": {"id": "up-t", "contextId": "up-c",
        "status": {"state": "TASK_STATE_COMPLETED"},
        "artifacts": [{"artifactId": "a1", "parts": [part]}]}}})
        .to_string();
    let headers = r#"{"A2A-Version":"1.0"}"#;
    let (mut setup, mut timed) = (Vec::with_capacity(rounds), Vec::with_capacity(rounds));
    for i in 0..rounds + 50 {
        let s = Instant::now();
        let mut g = A2aGate::new(state).unwrap();
        let p = g.prepare(&req, headers);
        let setup_us = s.elapsed().as_secs_f64() * 1e6;
        assert!(p.contains("\"lookup\""), "{p}");
        let s = Instant::now();
        let d = g.decide("{}", "null");
        let r = g.server(&answer);
        let us = s.elapsed().as_secs_f64() * 1e6;
        assert!(
            d.contains("\"forward\"") && r.contains("TASK_STATE_COMPLETED"),
            "{d} {r}"
        );
        if i >= 50 {
            setup.push(setup_us);
            timed.push(us);
        }
    }
    (p95(setup), p95(timed))
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn decide_and_server_64k_p95() {
    use base64::Engine as _;
    let raw = base64::engine::general_purpose::STANDARD.encode(vec![7u8; 64 * 1024]);
    let (bs, bt) = run(
        &state(true),
        json!({"raw": raw, "mediaType": "application/octet-stream"}),
        2_000,
    );
    println!("cc-a2a 64 KiB binary: new + prepare p95 {bs:.1} us, decide + server p95 {bt:.1} us (target 150)");
    let text = prose(64 * 1024);
    let (ts, tt) = run(&state(false), json!({"text": text}), 500);
    let m = cc_a2a::content::Moderation::from_names(&[], &["weapons".into()]).unwrap();
    let floor = p95((0..200)
        .map(|_| {
            let s = Instant::now();
            std::hint::black_box(cc_a2a::content::guard_request(&text, None));
            std::hint::black_box(cc_a2a::content::guard_reply(&text, None));
            std::hint::black_box(cc_a2a::content::moderate(&m, &text));
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect());
    println!("cc-a2a 64 KiB text: new + prepare p95 {ts:.1} us, decide + server p95 {tt:.1} us, scan floor p95 {floor:.1} us");
    let (ss, st) = run(&state(false), json!({"text": prose(4 * 1024)}), 2_000);
    println!("cc-a2a 4 KiB text: new + prepare p95 {ss:.1} us, decide + server p95 {st:.1} us");
    assert!(bt > 0.0 && tt > 0.0 && st > 0.0);
}
