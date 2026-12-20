//! Properties the fixtures cannot list one by one:
//!
//! - the host's [`BundleDecider`] answers every tool key and whole MCP server exactly as the control plane's
//!   catalog snapshot does for the same chain (asset ids outside the workspace's bound catalogs aside), over a registry
//!   built to hit every reading rule (servers named with `__`, a trailing `_`, shadowing, exact `mcp__` tools), both
//!   policies, one- and two-link chains;
//! - another workspace's marker strings never reach a bundle, whatever the input holds;
//! - the real 512 KiB cap;
//! - a lease book answers the proxy's budget verdict for the same spend;
//! - an ingest batch over 1 MiB is refused whole; `handle` never panics on mangled requests.
use cc_catalog::tool_gate::{SnapshotDecider, ToolDecider, ToolVerdict};
use cc_catalog::{Principal2, Snapshot};
use cc_embed::bundle::{self, BundleDecider, CompileInput};
use cc_embed::lease::{Lease, LeaseBook};
use cc_rules::budget::{BudgetBook, Enforce};
use serde_json::{json, Value};

fn principal(sub: &str, kind: &str, grants: &[(&str, &str)], ws: &[&str]) -> Value {
    json!({
        "sub": sub, "kind": kind, "role": "operator",
        "grants": grants.iter().map(|(s, p)| json!({"scope": s, "privilege": p})).collect::<Vec<_>>(),
        "memberships": ws.iter().map(|w| json!({"workspace": w})).collect::<Vec<_>>(),
    })
}

/// (name, kind, namespace) registrations that exercise every reading rule.
const REGS: &[(&str, &str, &str)] = &[
    ("search", "tool", "ns_a"),
    ("deploy", "tool", "ns_b"),
    ("mcp__srv__special", "tool", "ns_b"),
    ("mcp__x__y__z", "tool", "ns_a"),
    ("srv", "mcp_server", "ns_a"),
    ("srv_", "mcp_server", "ns_b"),
    ("srv__deep", "mcp_server", "ns_b"),
    ("a__b", "mcp_server", "ns_b"),
    ("a", "mcp_server", "ns_a"),
    ("lone", "mcp_server", "ns_b"),
    ("lone__x", "mcp_server", "ns_a"),
    ("q_", "mcp_server", "ns_a"),
    ("q__r", "mcp_server", "ns_b"),
    ("ZZ_OTHER_tool", "tool", "ns_zz_other"),
    ("ZZ_OTHER_srv", "mcp_server", "ns_zz_other"),
    ("srv", "mcp_server", "ns_zz_other"),
    ("Bad Server", "mcp_server", "ns_a"),
];

fn facts(policy: &str) -> Value {
    let registry: Vec<Value> = REGS
        .iter()
        .enumerate()
        .map(|(i, (name, kind, ns))| json!({"asset_id": format!("asset_r{i}"), "kind": kind, "name": name, "namespace": ns}))
        .collect();
    json!({
        "catalog": {
            "nodes": [
                {"id": "org_default", "name": "Org"},
                {"id": "cat_main", "parent": "org_default", "name": "Main"},
                {"id": "ns_a", "parent": "cat_main", "name": "A"},
                {"id": "ns_b", "parent": "cat_main", "name": "B"},
                {"id": "cat_zz_other", "parent": "org_default", "name": "ZZ_OTHER cat"},
                {"id": "ns_zz_other", "parent": "cat_zz_other", "name": "ZZ_OTHER ns"},
            ],
            "workspaces": {
                "workspaces": [{"id": "ws_main", "name": "Main"}, {"id": "ws_zz_other", "name": "ZZ_OTHER ws"}],
                "bindings": [{"workspace": "ws_main", "catalog": "cat_main"},
                             {"workspace": "ws_zz_other", "catalog": "cat_zz_other"}],
            },
            "tools": {"registry": registry, "unregistered": policy},
        },
        "settings": {"workspaces": [{"workspace": "ws_main", "placement": "proxy_or_embedded"},
                                    {"workspace": "ws_zz_other", "placement": "proxy_or_embedded"}]},
    })
}

fn chains() -> Vec<Vec<Value>> {
    let app = principal("sp_app", "service_principal", &[("ns_a", "read")], &["ws_main"]);
    let person = principal("alice", "user", &[("ns_a", "read"), ("ns_b", "read"), ("ns_zz_other", "read")], &["ws_main", "ws_zz_other"]);
    let viewer = principal("bob", "user", &[("ns_b", "browse")], &["ws_main"]);
    vec![vec![app.clone()], vec![person.clone()], vec![person, app.clone()], vec![viewer, app]]
}

fn compile_input(chain: &[Value], policy: &str) -> CompileInput {
    let aud: Vec<String> = chain.iter().map(|p| format!("tok_{}", p["sub"].as_str().unwrap())).collect();
    let req = json!({
        "workspace": "ws_main", "org": "org_default", "chain": chain,
        "issue": {"iss": "inst", "aud": aud, "credential_id": aud[0], "iat": 1, "policy_version": 1, "auth_epoch": 1},
        "workspace_facts": facts(policy),
    });
    serde_json::from_str(&req.to_string()).unwrap()
}

fn snapshot(policy: &str) -> Snapshot {
    let f = facts(policy);
    let c = &f["catalog"];
    Snapshot::from_parts_v5(
        "shared",
        &c["nodes"].to_string(),
        &c["workspaces"].to_string(),
        0,
        Some(&c["tools"].to_string()),
        None,
        None,
    )
    .unwrap()
}

/// The asset ids a bundle may carry: registrations in the workspace's bound catalog.
fn visible(v: &ToolVerdict) -> ToolVerdict {
    let mut v = v.clone();
    if let Some(a) = &v.asset_id {
        let i: usize = a.trim_start_matches("asset_r").parse().unwrap();
        if REGS[i].2 == "ns_zz_other" {
            v.asset_id = None;
        }
    }
    v
}

fn probes() -> (Vec<String>, Vec<String>) {
    let parts = ["srv", "srv_", "srv__deep", "a", "a__b", "a__b__c", "lone", "lone__x", "lone__y", "q", "q_", "q__r",
        "q__r__s", "x", "x__y", "ZZ_OTHER_srv", "ZZ_OTHER", "nobody", "srv___", "_", "__", "a_", "srv__", "Bad Server"];
    let tools = ["t", "special", "z", "y__z", "deep", "x", "_", "__"];
    let mut keys: Vec<String> = vec!["search", "deploy", "unknown", "ZZ_OTHER_tool", "mcp__", "mcp____x", "bad key"]
        .into_iter()
        .map(String::from)
        .collect();
    for p in parts {
        for t in tools {
            keys.push(format!("mcp__{p}__{t}"));
        }
    }
    (keys, parts.iter().map(|s| s.to_string()).collect())
}

#[test]
fn bundle_decider_answers_as_the_snapshot() {
    let (keys, servers) = probes();
    let mut compared = 0;
    for policy in ["allow", "withhold"] {
        let snap = snapshot(policy);
        for chain in chains() {
            let input = compile_input(&chain, policy);
            let payload = bundle::compile(&input).expect("compiles");
            let text = cc_identity::runtime_sign::canonical(&payload).unwrap();
            let facts = bundle::parse(&text).expect("parses");
            let host = BundleDecider::new(&facts);
            let links: Vec<Principal2> = serde_json::from_value(json!(chain)).unwrap();
            let cp = SnapshotDecider::new(&snap, "ws_main", links);
            for k in &keys {
                assert_eq!(host.decide(k), visible(&cp.decide(k)), "{policy} {:?} key {k}", chain_ids(&chain));
                compared += 1;
            }
            for s in &servers {
                assert_eq!(host.decide_server(s), visible(&cp.decide_server(s)), "{policy} {:?} server {s}", chain_ids(&chain));
                compared += 1;
            }
        }
    }
    assert!(compared > 1500, "{compared}");
}

fn chain_ids(chain: &[Value]) -> Vec<&str> {
    chain.iter().map(|p| p["sub"].as_str().unwrap()).collect()
}

#[test]
fn other_workspace_markers_never_reach_a_bundle() {
    for policy in ["allow", "withhold"] {
        for chain in chains() {
            let payload = bundle::compile(&compile_input(&chain, policy)).unwrap();
            let text = payload.to_string().to_lowercase();
            for marker in ["zz_other", "asset_r13", "asset_r14", "asset_r15", "cat_main", "ns_a\"", "ns_b"] {
                assert!(!text.contains(marker), "{marker} in {:?}", chain_ids(&chain));
            }
        }
    }
}

#[test]
fn the_real_cap_is_512_kib() {
    let chain = vec![principal("sp_app", "service_principal", &[("ns_a", "read")], &["ws_main"])];
    let mut input = compile_input(&chain, "allow");
    let mut f = facts("allow");
    let regs: Vec<Value> = (0..9000)
        .map(|i| json!({"asset_id": format!("asset_bulk{i}"), "kind": "tool", "name": format!("tool_{i}"), "namespace": "ns_a"}))
        .collect();
    f["catalog"]["tools"]["registry"] = json!(regs);
    input.workspace_facts = serde_json::from_str(&f.to_string()).unwrap();
    assert_eq!(bundle::compile(&input).err(), Some(bundle::Refusal::BundleTooLarge));
    // a smaller registry fits, and its canonical payload is within the cap
    f["catalog"]["tools"]["registry"] = json!(regs[..1000]);
    input.workspace_facts = serde_json::from_str(&f.to_string()).unwrap();
    let p = bundle::compile(&input).unwrap();
    assert!(cc_identity::runtime_sign::canonical(&p).unwrap().len() <= bundle::MAX_BUNDLE_BYTES);
}

/// The proxy's verdict for `spent` (a replica that just read the shared totals).
fn proxy_verdict(lease: &Lease, spent: i64, now: f64) -> String {
    let book = BudgetBook::new();
    let def = json!({"budgets": [{"workspace": lease.workspace, "enforce": lease.enforce, "warn_pct": lease.warn_pct,
                                  "limit_usd": format!("{}.{:02}", lease.limit_micros / 1_000_000, lease.limit_micros % 1_000_000 / 10_000)}]});
    book.load(&def.to_string()).unwrap();
    let shared = json!({"periods": [lease.period], "totals": [{"workspace": lease.workspace, "period": lease.period, "micros": spent}]});
    book.set_shared(&shared.to_string(), now).unwrap();
    cc_rules::budget::verdict_json(&book.check(&lease.workspace, now))
}

#[test]
fn a_lease_book_answers_the_proxys_verdict() {
    let now = 1_792_756_800.0; // 2026-10-23 12:00 UTC
    let mut compared = 0;
    for enforce in [Enforce::Block, Enforce::Warn] {
        for warn_pct in [1u8, 50, 75, 100] {
            for snapshot in [0i64, 1_000_000, 7_400_000, 9_999_999, 10_000_000, 12_000_000] {
                for debit in [0i64, 1, 100_000, 600_000, 2_599_999] {
                    let lease = Lease {
                        workspace: "ws_a".into(),
                        period: "2026-10".into(),
                        micros: 2_600_000,
                        spent_snapshot_micros: snapshot,
                        limit_micros: 10_000_000,
                        warn_pct,
                        enforce,
                        exhausted: false,
                    };
                    let mut book = LeaseBook::new(lease.clone()).unwrap();
                    book.debit_micros(debit);
                    let got = book.check(now);
                    assert_eq!(
                        cc_rules::budget::verdict_json(&got.verdict),
                        proxy_verdict(&lease, snapshot + debit, now),
                        "{enforce:?} {warn_pct} {snapshot} {debit}"
                    );
                    compared += 1;
                }
            }
        }
    }
    assert_eq!(compared, 240);
}

#[test]
fn known_exhaustion_is_sticky_within_a_lease_book() {
    let now = 1_792_756_800.0;
    let lease = Lease {
        workspace: "ws_a".into(),
        period: "2026-10".into(),
        micros: 0,
        spent_snapshot_micros: 10_000_000,
        limit_micros: 10_000_000,
        warn_pct: 80,
        enforce: Enforce::Block,
        exhausted: true,
    };
    let mut book = LeaseBook::new(lease).unwrap();
    assert_eq!(book.check(now).verdict.reason, "budget_exhausted");
    assert_eq!(book.check(now + 1.0).verdict.reason, "budget_exhausted");
}

#[test]
fn an_ingest_batch_over_one_mib_is_refused_whole() {
    let pad = "a".repeat(1024 * 1024);
    let req = json!({"v": 1, "op": "ingest_check", "batch": [{"kind": "step", "component": pad}],
                     "facts": {"org": "o", "workspace": "w", "principal": "p", "chain": ["p"]}});
    let out: Value = serde_json::from_str(&cc_embed::handle(&req.to_string())).unwrap();
    assert_eq!(out, json!({"ok": false, "error": "batch_too_large"}));
}

#[test]
fn handle_never_panics_on_mangled_requests() {
    let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut n = 0;
    for sub in ["bundle", "ingest", "lease"] {
        for e in std::fs::read_dir(dir.join(sub)).unwrap() {
            let case: Value = serde_json::from_str(&std::fs::read_to_string(e.unwrap().path()).unwrap()).unwrap();
            let mut req = json!({"v": 1, "op": case["op"]});
            for (k, v) in case["in"].as_object().unwrap() {
                req[k] = v.clone();
            }
            let text = req.to_string();
            // truncations and single-byte flips of every request: always a JSON answer, never a panic
            let step = (text.len() / 40).max(1);
            for cut in (0..text.len()).step_by(step) {
                let t = text.get(..cut).unwrap_or("");
                let _: Value = serde_json::from_str(&cc_embed::handle(t)).unwrap();
                let mut b = text.clone().into_bytes();
                b[cut] = b[cut].wrapping_add(1);
                if let Ok(s) = String::from_utf8(b) {
                    let _: Value = serde_json::from_str(&cc_embed::handle(&s)).unwrap();
                }
                n += 1;
            }
        }
    }
    assert!(n > 1000);
}
