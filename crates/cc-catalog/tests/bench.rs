//! Warm decision latency (ignored by default; run in release):
//!     cargo test -p cc-catalog --release --test bench -- --ignored --nocapture
//! One organization, 20 catalogs of 10 namespaces (221 nodes), a principal with 5 grants. Timed: the whole JSON
//! call a binding makes, so the number is what a host pays. The warm path is the snapshot (hierarchy validated once
//! per hierarchy version); the stateless call re-reads all 221 nodes every time and is the cold fallback.
//! `token_check_warm_p95` times the direct `token_check` call a binding makes per request with cached facts.
//! `tool_filter_warm_p95` times contract 3's `tool_filter` over a warm snapshot with 1,000 registrations.
//! `gate_event_warm_p95` and `filter_request_50_tools_p95` time the tool gate (verdicts cached) per SSE event and per
//! request's tool fields.
//! `mcp_gate_decision_p95` times the MCP gate (contract 6) per gateway request: build the gate from a 1,000-tool approved
//! state and decide one `tools/call` over a real snapshot (target p95 <= 100 us); it also reports `tools/list`.
use serde_json::{json, Value};
use std::time::Instant;

fn request(op: &str) -> String {
    let mut nodes = vec![json!({"id": "org_default", "name": "Acme"})];
    for c in 0..20 {
        nodes.push(json!({"id": format!("cat_c{c}"), "parent": "org_default", "name": format!("Catalog {c}")}));
        for n in 0..10 {
            nodes.push(json!({"id": format!("ns_c{c}n{n}"), "parent": format!("cat_c{c}"), "name": format!("NS {n}")}));
        }
    }
    let grants: Vec<Value> = (0..5)
        .map(|i| json!({"scope": format!("cat_c{}", i * 3), "privilege": "read"}))
        .collect();
    json!({"v": 1, "op": op, "mode": "shared", "nodes": nodes,
           "principal": {"sub": "u", "role": "operator", "grants": grants},
           "scope": if op == "decide" { "ns_c9n4" } else { "org_default" }, "need": "read"})
    .to_string()
}

fn p95_us(req: &str, rounds: usize) -> f64 {
    for _ in 0..200 {
        std::hint::black_box(cc_catalog::api::handle(req));
    }
    let mut t: Vec<f64> = (0..rounds)
        .map(|_| {
            let s = Instant::now();
            std::hint::black_box(cc_catalog::api::handle(req));
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect();
    t.sort_by(|a, b| a.partial_cmp(b).unwrap());
    t[(rounds * 95 / 100).min(rounds - 1)]
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn stateless_decide_and_visible_p95_under_one_millisecond() {
    let (decide, visible) = (request("decide"), request("visible"));
    let d = p95_us(&decide, 5_000);
    let v = p95_us(&visible, 5_000);
    println!("cc-catalog 221 nodes: decide p95 {d:.1} us, visible p95 {v:.1} us");
    assert!(d < 1000.0, "decide p95 {d:.1} us");
    assert!(v < 1000.0, "visible p95 {v:.1} us");
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn warm_snapshot_decide_and_visible_p95_under_100_microseconds() {
    let full: Value = serde_json::from_str(&request("decide")).unwrap();
    let snap = cc_catalog::Snapshot::from_json("shared", &full["nodes"].to_string(), 1).unwrap();
    let per = |op: &str, scope: &str| {
        json!({"v": 1, "op": op, "principal": full["principal"], "scope": scope, "need": "read"})
            .to_string()
    };
    let (decide, visible) = (per("decide", "ns_c9n4"), per("visible", "org_default"));
    let time = |req: &str| {
        for _ in 0..200 {
            std::hint::black_box(snap.handle(req));
        }
        let mut t: Vec<f64> = (0..5_000)
            .map(|_| {
                let s = Instant::now();
                std::hint::black_box(snap.handle(req));
                s.elapsed().as_secs_f64() * 1e6
            })
            .collect();
        t.sort_by(|a, b| a.partial_cmp(b).unwrap());
        t[4_750]
    };
    let (d, v) = (time(&decide), time(&visible));
    println!("cc-catalog snapshot, 221 nodes: decide p95 {d:.1} us, visible p95 {v:.1} us");
    assert!(d < 100.0, "decide p95 {d:.1} us");
    assert!(v < 100.0, "visible p95 {v:.1} us");
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn token_check_warm_p95() {
    let m = cc_catalog::token_mint().unwrap();
    let facts: cc_catalog::TokenFacts = serde_json::from_value(json!({
        "hash": m.hash, "workspace": "ws_fin", "expires_at": i64::MAX, "revoked": false,
        "principal_status": "active", "workspace_status": "active",
        "memberships": [{"workspace": "ws_sup", "via": "grp_0123456789abcdef"},
                        {"workspace": "ws_fin", "ws_role": "user", "via": null}]}))
    .unwrap();
    let check = || cc_catalog::token_check(&m.token, Some(&facts), 1_790_000_000);
    assert!(check().allowed);
    for _ in 0..200 {
        std::hint::black_box(check());
    }
    let mut t: Vec<f64> = (0..5_000)
        .map(|_| {
            let s = Instant::now();
            std::hint::black_box(check());
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect();
    t.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let (p50, p95) = (t[2_500], t[4_750]);
    println!("cc-catalog token_check warm: p50 {p50:.2} us, p95 {p95:.2} us");
    assert!(p95 <= 20.0, "token_check p95 {p95:.2} us");
}

/// `tool_filter` over a warm snapshot (contract 3, spec 10: target p95 <= 100 us): 50 keys (30 registered tools,
/// 10 MCP tools, 10 unregistered) against 1,000 registrations over 50 schemas, a chain of one member with two
/// catalog grants. Timed: the direct call a binding's gate makes, and the JSON `handle` call.
#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn tool_filter_warm_p95() {
    let mut nodes = vec![json!({"id": "org_default", "name": "Acme"})];
    let mut bindings = vec![];
    for c in 0..5 {
        nodes.push(
            json!({"id": format!("cat_c{c}"), "parent": "org_default", "name": format!("C{c}")}),
        );
        bindings.push(json!({"workspace": "ws_fin", "catalog": format!("cat_c{c}")}));
        for n in 0..10 {
            nodes.push(json!({"id": format!("ns_c{c}n{n}"), "parent": format!("cat_c{c}"), "name": format!("N{n}")}));
        }
    }
    let registry: Vec<Value> = (0..1_000)
        .map(|i| {
            let (kind, name) = if i < 900 {
                ("tool", format!("tool_{}", i % 450))
            } else {
                ("mcp_server", format!("srv_{}", i - 900))
            };
            json!({"asset_id": format!("asset_{i:016x}"), "kind": kind, "name": name,
                   "namespace": format!("ns_c{}n{}", (i / 10) % 5, i % 10)})
        })
        .collect();
    let tools = json!({"registry": registry, "unregistered": "allow"}).to_string();
    let ws = json!({"workspaces": [{"id": "ws_fin", "name": "Finance"}], "bindings": bindings})
        .to_string();
    let snap = cc_catalog::Snapshot::from_parts_with_tools(
        "shared",
        &Value::Array(nodes).to_string(),
        &ws,
        1,
        Some(&tools),
    )
    .unwrap();
    let principal: cc_catalog::Principal2 = serde_json::from_value(json!({
        "sub": "fin-analyst", "role": "operator",
        "grants": [{"scope": "cat_c1", "privilege": "read"}, {"scope": "cat_c3", "privilege": "content"}],
        "memberships": [{"workspace": "ws_fin"}]}))
    .unwrap();
    let chain = vec![principal];
    let keys: Vec<String> = (0..30)
        .map(|k| format!("tool_{}", k * 13))
        .chain((0..10).map(|k| format!("mcp__srv_{}__op", k * 9)))
        .chain((0..10).map(|k| format!("free_{k}")))
        .collect();
    let f = snap.tool_filter("ws_fin", &chain, &keys);
    assert_eq!(f.allowed.len() + f.withheld.len(), 50);
    assert_eq!(f.unregistered.len(), 10);
    assert!(!f.withheld.is_empty() && f.allowed.len() > 10);
    let req =
        json!({"v": 3, "op": "tool_filter", "chain": chain, "workspace": "ws_fin", "tools": keys})
            .to_string();
    let time = |run: &dyn Fn()| {
        for _ in 0..200 {
            run();
        }
        let mut t: Vec<f64> = (0..5_000)
            .map(|_| {
                let s = Instant::now();
                run();
                s.elapsed().as_secs_f64() * 1e6
            })
            .collect();
        t.sort_by(|a, b| a.partial_cmp(b).unwrap());
        (t[2_500], t[4_750])
    };
    let (p50, p95) = time(&|| {
        std::hint::black_box(snap.tool_filter("ws_fin", &chain, &keys));
    });
    let (j50, j95) = time(&|| {
        std::hint::black_box(snap.handle(&req));
    });
    println!(
        "cc-catalog tool_filter, 50 keys, 1,000 registrations: p50 {p50:.1} us, p95 {p95:.1} us \
         (JSON handle: p50 {j50:.1} us, p95 {j95:.1} us; target p95 <= 100 us)"
    );
}

/// p50 and p95 in microseconds of `run(i)` over 5,000 timed iterations (200 discarded).
fn p50_p95(run: &mut dyn FnMut(usize)) -> (f64, f64) {
    for i in 0..200 {
        run(i);
    }
    let mut t: Vec<f64> = (200..5_200)
        .map(|i| {
            let s = Instant::now();
            run(i);
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect();
    t.sort_by(|a, b| a.partial_cmp(b).unwrap());
    (t[2_500], t[4_750])
}

fn bench_decider() -> cc_catalog::MapDecider {
    cc_catalog::MapDecider::from_json(
        r#"{"verdicts": {"refund_payment": {"allowed": false, "reason": "no_grant", "asset_id": "asset_01"},
                         "lookup_order": {"allowed": true, "reason": "grant"}}}"#,
    )
    .unwrap()
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn gate_event_warm_p95() {
    use cc_catalog::{Shape, ToolGate};
    let mut out = Vec::new();
    for (label, shape, make) in [
        (
            "anthropic tool content_block_start",
            Shape::AnthropicMessages,
            (|i: usize| {
                json!({"type": "content_block_start", "index": i, "content_block":
                       {"type": "tool_use", "id": format!("toolu_{i}"), "name": if i & 1 == 0 { "lookup_order" } else { "refund_payment" }, "input": {}}})
                .to_string()
            }) as fn(usize) -> String,
        ),
        (
            "anthropic input_json_delta",
            Shape::AnthropicMessages,
            (|_| {
                r#"{"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{\"id\": \"12"}}"#.to_owned()
            }) as fn(usize) -> String,
        ),
        (
            "openai chat tool_calls chunk",
            Shape::OpenaiChat,
            (|_| {
                r#"{"id": "c", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\"id\": 1"}}]}, "finish_reason": null}]}"#.to_owned()
            }) as fn(usize) -> String,
        ),
    ] {
        let payloads: Vec<String> = (0..5_200).map(make).collect();
        let mut g = ToolGate::new(bench_decider(), shape);
        // the call the deltas belong to has started (permitted)
        g.event(r#"{"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "name": "lookup_order"}}"#);
        g.event(r#"{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "lookup_order", "arguments": ""}}]}}]}"#);
        let (p50, p95) = p50_p95(&mut |i| {
            std::hint::black_box(g.event(&payloads[i]));
        });
        println!(
            "cc-catalog gate.event {label}: p50 {p50:.2} us, p95 {p95:.2} us (target p95 <= 20 us)"
        );
        out.push(p95);
    }
    assert!(out.iter().all(|p| p.is_finite()));
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn filter_request_50_tools_p95() {
    use cc_catalog::{Shape, ToolGate};
    let tools: Vec<Value> = (0..50)
        .map(|i| {
            let name = match i {
                7 => "refund_payment".to_owned(),
                _ => format!("tool_{i}"),
            };
            json!({"name": name, "description": "Does a thing with a fairly ordinary description of some length.",
                   "input_schema": {"type": "object", "properties": {"id": {"type": "string"}, "n": {"type": "integer"}}, "required": ["id"]}})
        })
        .collect();
    let fields = json!({"tools": tools, "tool_choice": {"type": "auto"}}).to_string();
    let mut g = ToolGate::new(bench_decider(), Shape::AnthropicMessages);
    let first: Value = serde_json::from_str(&g.filter_request(&fields)).unwrap();
    assert_eq!(first["report"]["allowed"], 49);
    let (p50, p95) = p50_p95(&mut |_| {
        std::hint::black_box(g.filter_request(&fields));
    });
    println!(
        "cc-catalog gate.filter_request, 50 tools (1 withheld): p50 {p50:.1} us, p95 {p95:.1} us"
    );
}

/// Linear in the tool count: 4,096 entries (the cap), all unregistered or all withheld (each its own key), filter in
/// under 50 ms; 20,000 entries are refused `invalid_tools` in under 50 ms.
#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn filter_request_at_the_cap_is_linear() {
    use cc_catalog::{MapDecider, Shape, ToolGate, MAX_TOOL_ENTRIES};
    let fields = |n: usize| {
        let tools: Vec<Value> = (0..n)
            .map(|i| json!({"name": format!("tool_{i}"), "input_schema": {"type": "object"}}))
            .collect();
        json!({ "tools": tools }).to_string()
    };
    let deciders = [
        ("all unregistered", r#"{}"#),
        (
            "all withheld",
            r#"{"default": {"allowed": false, "reason": "no_grant"}}"#,
        ),
    ];
    for (label, verdicts) in deciders {
        let body = fields(MAX_TOOL_ENTRIES);
        let mut g = ToolGate::new(
            MapDecider::from_json(verdicts).unwrap(),
            Shape::AnthropicMessages,
        );
        let t = Instant::now();
        let out: Value = serde_json::from_str(&g.filter_request(&body)).unwrap();
        let ms = t.elapsed().as_secs_f64() * 1e3;
        println!("cc-catalog gate.filter_request, {MAX_TOOL_ENTRIES} tools ({label}): {ms:.1} ms");
        assert_eq!(out["refuse"], Value::Null);
        assert!(ms < 50.0, "{label}: {ms} ms");
    }
    let body = fields(20_000);
    let mut g = ToolGate::new(bench_decider(), Shape::AnthropicMessages);
    let t = Instant::now();
    let out: Value = serde_json::from_str(&g.filter_request(&body)).unwrap();
    let ms = t.elapsed().as_secs_f64() * 1e3;
    println!("cc-catalog gate.filter_request, 20000 tools (refused): {ms:.1} ms");
    assert_eq!(out["refuse"], "invalid_tools");
    assert!(ms < 50.0, "20k: {ms} ms");
}

/// The MCP gate (contract 6, spec target: decision p95 <= 100 us): a `tools/call` decided over a real catalog
/// snapshot (1,000 registrations) against an approved snapshot of 1,000 tools, timed as a host pays it per gateway
/// request: build the gate from its state, decide the message. Also reported: answering `tools/list` from a
/// 1,000-tool probe (canonicalise, digest, one verdict per tool).
#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn mcp_gate_decision_p95() {
    use cc_catalog::{McpGate, McpSnapshot, SnapshotDecider};
    let mut nodes = vec![json!({"id": "org_default", "name": "Acme"})];
    let mut bindings = vec![];
    for c in 0..5 {
        nodes.push(
            json!({"id": format!("cat_c{c}"), "parent": "org_default", "name": format!("C{c}")}),
        );
        bindings.push(json!({"workspace": "ws_fin", "catalog": format!("cat_c{c}")}));
        for n in 0..10 {
            nodes.push(json!({"id": format!("ns_c{c}n{n}"), "parent": format!("cat_c{c}"), "name": format!("N{n}")}));
        }
    }
    let registry: Vec<Value> = (0..1_000)
        .map(|i| {
            let (kind, name) = match i {
                0 => ("mcp_server", "github".to_owned()),
                1..=99 => ("tool", format!("mcp__github__tool_{i}")),
                _ => ("tool", format!("tool_{i}")),
            };
            json!({"asset_id": format!("asset_{i:016x}"), "kind": kind, "name": name,
                   "namespace": format!("ns_c{}n{}", (i / 10) % 5, i % 10)})
        })
        .collect();
    let tools = json!({"registry": registry, "unregistered": "allow"}).to_string();
    let ws = json!({"workspaces": [{"id": "ws_fin", "name": "Finance"}], "bindings": bindings})
        .to_string();
    let snap = cc_catalog::Snapshot::from_parts_with_tools(
        "shared",
        &Value::Array(nodes).to_string(),
        &ws,
        1,
        Some(&tools),
    )
    .unwrap();
    let chain: Vec<cc_catalog::Principal2> = vec![serde_json::from_value(json!({
        "sub": "dev", "role": "operator",
        "grants": [{"scope": "cat_c0", "privilege": "read"}, {"scope": "cat_c3", "privilege": "read"}],
        "memberships": [{"workspace": "ws_fin"}]}))
    .unwrap()];
    let defs: Vec<Value> = (0..1_000)
        .map(|i| json!({"name": format!("tool_{i}"), "description": "Does one thing with a fairly ordinary description.",
                        "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}}))
        .collect();
    let probe =
        McpSnapshot::build(Some(&json!("GitHub.")), Some(&Value::Array(defs)), None).unwrap();
    let state = json!({"status": "approved", "observed_digest": probe.digest(),
                       "approved": {"digest": probe.digest(), "tools": probe.tool_names(), "prompts": [],
                                    "instructions": "GitHub."}})
    .to_string();
    let calls: Vec<String> = (0..5_200)
        .map(|i| {
            json!({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                   "params": {"name": format!("tool_{}", (i * 7) % 1_000), "arguments": {"id": "x"}}})
            .to_string()
        })
        .collect();
    let mut forwarded = 0;
    let (p50, p95) = p50_p95(&mut |i| {
        let mut g = McpGate::new(
            SnapshotDecider::new(&snap, "ws_fin", chain.clone()),
            "github",
            &state,
        )
        .unwrap();
        let out = g.client(&calls[i]);
        forwarded += usize::from(out.contains("\"forward\""));
        std::hint::black_box(out);
    });
    println!(
        "cc-catalog mcp_gate tools/call (new + client), 1,000-tool snapshot: p50 {p50:.1} us, p95 {p95:.1} us \
         (target p95 <= 100 us; {forwarded} of 5,200 forwarded)"
    );
    assert!(forwarded > 0 && forwarded < 5_200);
    assert!(p95 <= 100.0, "mcp gate decision p95 {p95:.1} us");
    let (n50, n95) = p50_p95(&mut |_| {
        std::hint::black_box(
            McpGate::new(
                SnapshotDecider::new(&snap, "ws_fin", chain.clone()),
                "github",
                &state,
            )
            .unwrap(),
        );
    });
    println!("cc-catalog mcp_gate new alone: p50 {n50:.1} us, p95 {n95:.1} us");
    let probe_json = probe.to_value().to_string();
    let mut g = McpGate::new(
        SnapshotDecider::new(&snap, "ws_fin", chain.clone()),
        "github",
        &state,
    )
    .unwrap();
    let mut t: Vec<f64> = (0..300)
        .map(|_| {
            let s = Instant::now();
            std::hint::black_box(g.list("1", "tools/list", &probe_json));
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect();
    t.sort_by(|a, b| a.partial_cmp(b).unwrap());
    println!(
        "cc-catalog mcp_gate tools/list from a 1,000-tool probe ({} KiB, verdicts cached): p50 {:.0} us, p95 {:.0} us",
        probe_json.len() / 1024,
        t[150],
        t[285]
    );
}
