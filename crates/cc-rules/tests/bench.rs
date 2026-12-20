//! Latency benchmark (ignored by default; run in release):
//!     cargo test -p cc-rules --release --test bench -- --ignored --nocapture
//! 50 user rules plus the built-ins, a 3 MB request (1500 history pieces of 2 KB, as the Python guard's perf
//! baseline), the previous request's state committed. Like the baseline, the fingerprint is taken before the timed
//! call (the proxy takes it once per request); its own cost is reported separately.
use cc_rules::{fingerprint_of, RequestCtx, RuleEngine, UsageCtx};
use serde_json::{json, Value};
use std::time::Instant;

const T0: f64 = 1_791_779_400.0;

fn body() -> Value {
    let messages: Vec<Value> = (0..1500)
        .map(|i| {
            let role = if i % 2 == 0 { "user" } else { "assistant" };
            json!({"role": role, "content": [{"type": "text", "text": format!("{i:05} {}", "x".repeat(2043))}]})
        })
        .collect();
    json!({"model": "claude-opus-5-5", "max_tokens": 32000, "system": "s".repeat(20_000),
           "tools": [{"name": "t", "description": "d".repeat(20_000)}], "messages": messages})
}

fn rules() -> Value {
    let metrics = [
        ("session.cost_usd", json!(1000.0)),
        ("request.est_cost_usd", json!(50.0)),
        ("request.input_tokens_est", json!(5_000_000)),
        ("session.turns", json!(500)),
        ("day.cost_usd", json!(5000.0)),
        ("session.requests_per_min", json!(1000)),
        ("tool.loop_repeats", json!(9)),
        ("request.cache_loss_usd", json!(100.0)),
        ("global.requests", json!(1_000_000)),
        ("session.idle_s", json!(100_000)),
    ];
    let mut out = Vec::new();
    for i in 0..50 {
        let (m, v) = &metrics[i % metrics.len()];
        let when = if i % 3 == 0 {
            json!({"all": [{"metric": m, "op": ">=", "value": v},
                           {"metric": "request.model", "op": "starts_with", "value": "claude-opus"},
                           {"not": {"metric": "request.client", "op": "in", "value": ["x", "y"]}}]})
        } else if i % 3 == 1 {
            json!({"any": [{"metric": m, "op": ">=", "value": v},
                           {"metric": "request.model", "op": "matches", "value": "^gpt-[0-9]+"}]})
        } else {
            json!({"metric": m, "op": ">=", "value": v})
        };
        // a few rules always match (a warning with a cooldown), as a real set would
        let when = if i % 10 == 9 { json!({"metric": "request.tools_count", "op": ">=", "value": 1}) } else { when };
        out.push(json!({"id": format!("r{i}"), "on": "before_request", "when": when,
                        "then": [{"action": "warn"}], "cooldown_s": 600, "priority": i}));
    }
    Value::Array(out)
}

fn pct(sorted: &[f64], p: f64) -> f64 {
    sorted[((sorted.len() as f64 * p) as usize).saturating_sub(1).min(sorted.len() - 1)]
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn before_request_p50_under_half_a_millisecond_with_50_rules() {
    let e = RuleEngine::new(10_000);
    e.set_prices(r#"{"claude-opus-5-5": {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_write": 5.0}}"#).unwrap();
    let summary = e.load_rules(&rules().to_string()).unwrap();
    assert_eq!(summary.user, 50);
    let mut b = body();
    let bytes = b.to_string().len();
    assert!(bytes > 3_000_000, "{bytes}");

    let ctx = |fp| RequestCtx {
        run_id: "root".into(),
        root_run_id: "root".into(),
        turn_seq: 2,
        conv: "c1".into(),
        model: "claude-opus-5-5".into(),
        client: "claude_code".into(),
        body_bytes: bytes as i64,
        request_id: "perf".into(),
        now: T0 + 30.0,
        fingerprint: Some(fp),
        ..Default::default()
    };
    e.before_request(&ctx(fingerprint_of(&b)), &mut b);
    e.after_response(&UsageCtx {
        run_id: "root".into(),
        root_run_id: "root".into(),
        model: "claude-opus-5-5".into(),
        conv: Some("c1".into()),
        usage: json!({"input_tokens": 100, "output_tokens": 400, "cache_creation_input_tokens": 750_000}),
        body_bytes: bytes as i64,
        fingerprint: Some(fingerprint_of(&b)),
        now: T0,
        ..Default::default()
    });

    let (calls, warmup) = (500, 5);
    let mut times = Vec::with_capacity(calls);
    let mut fp_times = Vec::with_capacity(calls);
    for i in 0..calls + warmup {
        let t = Instant::now();
        let fp = fingerprint_of(&b); // a fresh, equal fingerprint per request: the history compare can't short-circuit
        let fp_ms = t.elapsed().as_secs_f64() * 1000.0;
        let c = ctx(fp);
        let t = Instant::now();
        let out = e.before_request(&c, &mut b);
        let ms = t.elapsed().as_secs_f64() * 1000.0;
        assert_eq!(out.guard.as_ref().unwrap().cache["action"], "passed");
        if i >= warmup {
            times.push(ms);
            fp_times.push(fp_ms);
        }
    }
    times.sort_by(|a, b| a.partial_cmp(b).unwrap());
    fp_times.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let (p50, p95) = (pct(&times, 0.5), pct(&times, 0.95));
    println!(
        "before_request: p50 {p50:.4} ms, p95 {p95:.4} ms ({calls} calls, 50 user rules + built-ins, {bytes} bytes); \
         fingerprint_of: p50 {:.4} ms, p95 {:.4} ms",
        pct(&fp_times, 0.5),
        pct(&fp_times, 0.95)
    );
    assert!(p50 < 0.5, "before_request p50 {p50:.4} ms >= 0.5 ms");
}

/// 200 budgets loaded, the shared totals read, a few charges unflushed: the warm state of a proxy replica.
fn warm_book() -> cc_rules::BudgetBook {
    let b = cc_rules::BudgetBook::new();
    b.set_prices(r#"{"claude-opus-5-5": {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_write": 5.0}}"#).unwrap();
    let budgets: Vec<Value> = (0..200)
        .map(|i| json!({"workspace": format!("ws_{i:03}"), "limit_usd": "500.00", "warn_pct": 80,
                        "enforce": if i % 2 == 0 { "block" } else { "warn" }}))
        .collect();
    assert_eq!(b.load(&json!({"version": 1, "fail": "open", "budgets": budgets}).to_string()).unwrap(), 200);
    let period = cc_rules::period_of(T0).key;
    let totals: Vec<Value> =
        (0..200).map(|i| json!({"workspace": format!("ws_{i:03}"), "period": period, "micros": i * 1_000_000})).collect();
    b.set_shared(&json!({"periods": [period], "totals": totals}).to_string(), T0).unwrap();
    for i in 0..200 {
        b.charge(&format!("ws_{i:03}"), "claude-opus-5-5", r#"{"input_tokens": 1000, "output_tokens": 100}"#, T0).unwrap();
    }
    b
}

fn report_us(name: &str, mut us: Vec<f64>) -> f64 {
    us.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let (p50, p95, p99) = (pct(&us, 0.5), pct(&us, 0.95), pct(&us, 0.99));
    println!("{name}: p50 {p50:.2} µs, p95 {p95:.2} µs, p99 {p99:.2} µs ({} iterations, 200 budgets)", us.len());
    p95
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn budget_check_warm_p95() {
    let b = warm_book();
    let names: Vec<String> = (0..200).map(|i| format!("ws_{i:03}")).collect();
    let (iters, warmup) = (5_000, 500);
    let mut us = Vec::with_capacity(iters);
    for i in 0..iters + warmup {
        let ws = &names[i % names.len()];
        let t = Instant::now();
        let v = b.check(ws, T0 + 1.0);
        let e = t.elapsed().as_secs_f64() * 1e6;
        std::hint::black_box(&v);
        if i >= warmup {
            us.push(e);
        }
    }
    // target (spec §9): p95 ≤ 20 µs; a gate once baselined
    report_us("budget check", us);
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn budget_charge_warm_p95() {
    let b = warm_book();
    let names: Vec<String> = (0..200).map(|i| format!("ws_{i:03}")).collect();
    let usage = r#"{"input_tokens": 1200, "output_tokens": 350, "cache_read_input_tokens": 40000, "cache_creation_input_tokens": 800}"#;
    let (iters, warmup) = (5_000, 500);
    let mut us = Vec::with_capacity(iters);
    for i in 0..iters + warmup {
        let ws = &names[i % names.len()];
        let t = Instant::now();
        let m = b.charge(ws, "claude-opus-5-5", usage, T0 + 1.0).unwrap();
        let e = t.elapsed().as_secs_f64() * 1e6;
        std::hint::black_box(m);
        if i >= warmup {
            us.push(e);
        }
    }
    // target (spec §9): p95 ≤ 20 µs; a gate once baselined
    report_us("budget charge", us);
}

/// Gateway reconciliation (C3 R3, Task 2): 100,000 rows on each side through the JSON entry point (parse included),
/// a third matched by `cc_request_id`, a third by call id, a third by fingerprint. Target ≤ 5 s.
#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn reconcile_100k_rows_each_side() {
    let n = 100_000usize;
    let t0 = 1_791_779_400_000i64;
    let mut cc = Vec::with_capacity(n);
    let mut gw = Vec::with_capacity(n);
    for i in 0..n {
        let at = t0 + (i as i64) * 50;
        let (input, output) = (1000 + i as i64, 100 + (i % 7) as i64);
        let way = i % 3;
        let mut c = json!({"request_id": format!("req_{i}"), "model": "claude-opus-5-5", "input_tokens": input,
                           "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": output, "at_ms": at,
                           "merged_metadata": way == 0});
        let mut g = json!({"gw_id": format!("gw_{i}"), "model": "anthropic/claude-opus-5-5", "input_tokens": input,
                           "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": output,
                           "cost_micros": input * 4 + output * 20, "cache_hit": false, "at_ms": at + 700});
        match way {
            0 => g["cc_request_id"] = json!(format!("req_{i}")),
            1 => {
                c["gateway_call_id"] = json!(format!("call_{i}"));
                g["call_id"] = json!(format!("call_{i}"));
            }
            _ => {}
        }
        cc.push(c);
        gw.push(g);
    }
    let (cc, gw) = (Value::Array(cc).to_string(), Value::Array(gw).to_string());
    let prices = r#"{"claude-opus-5-5": {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_write": 5.0}}"#;
    let t = Instant::now();
    let out = cc_rules::api::reconcile_json(&cc, &gw, prices, "{}").unwrap();
    let secs = t.elapsed().as_secs_f64();
    let r: Value = serde_json::from_str(&out).unwrap();
    println!("reconcile: {n} rows each side in {secs:.3} s; matched_by {}", r["matched_by"]);
    assert_eq!(r["matched"], json!(n));
    assert_eq!(r["verdict"], "ok");
    assert!(secs <= 5.0, "reconcile took {secs:.3} s > 5 s");
}
