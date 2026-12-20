//! Gateway decision latency (contract 3; ignored by default, run in release):
//!     cargo test -p cc-identity --release --test bench -- --ignored --nocapture --test-threads=1
//! Timed: the whole JSON call a binding makes per request, so the number is what a host pays.
//! `outbound_p95` — a managed Portkey request with 20 client headers (allow-listed, unknown, credentials, `X-CC-*`)
//! and a metadata merge; target p95 <= 20 us. `inbound_p95` — the heaviest inbound path (`asserted`: base64, HMAC,
//! canonical JSON, memberships); target p95 <= 50 us.
//! `runtime_verify_*` (contract 4) — an embedded host verifying a signed bundle (Ed25519, canonical re-encoding,
//! claims) and receiving its payload: 8 KiB target p95 <= 100 us, 512 KiB (the largest bundle) p95 <= 2 ms.
use serde_json::json;
use std::time::Instant;

fn p95_us(req: &str, rounds: usize) -> f64 {
    for _ in 0..500 {
        std::hint::black_box(cc_identity::api::handle(req));
    }
    let mut t: Vec<f64> = (0..rounds)
        .map(|_| {
            let s = Instant::now();
            std::hint::black_box(cc_identity::api::handle(req));
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect();
    t.sort_by(|a, b| a.total_cmp(b));
    t[(rounds * 95 / 100).min(rounds - 1)]
}

fn ok(answer: &str) {
    let v: serde_json::Value = serde_json::from_str(answer).unwrap();
    assert_eq!(v["ok"], true, "{answer}");
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn outbound_p95_under_20_microseconds() {
    let headers = json!([
        ["content-type", "application/json"],
        ["accept", "application/json"],
        ["user-agent", "sdk/1.2.3"],
        [
            "x-api-key",
            "ccwt_0123456789abcdef_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ],
        ["anthropic-version", "2023-06-01"],
        ["anthropic-beta", "prompt-caching-2024-07-31"],
        ["x-portkey-api-key", "pk-client"],
        ["x-portkey-virtual-key", "vk-client"],
        ["x-portkey-trace-id", "trace-123"],
        ["x-portkey-provider", "anthropic"],
        [
            "x-portkey-metadata",
            "{\"team\":\"a\",\"_user\":\"u1\",\"env\":\"prod\"}"
        ],
        ["x-portkey-cache-namespace", "ns"],
        ["x-portkey-retry-count", "2"],
        ["x-portkey-span-id", "s1"],
        ["x-portkey-custom-host", "https://elsewhere.example"],
        ["x-portkey-unknown", "1"],
        ["x-litellm-tags", "t"],
        ["X-CC-Project", "p"],
        ["X-CC-Conversation", "c"],
        ["accept-language", "en"]
    ]);
    let req = json!({"v": 3, "op": "gateway_outbound", "kind": "portkey", "mode": "managed", "family": "anthropic",
                     "headers": headers, "injected": {"key": "pk-managed", "virtual_key": "vk-team"},
                     "request_id": "3f2c9a1e-5b7d-4c8e-9f01-23456789abcd"})
    .to_string();
    ok(&cc_identity::api::handle(&req));
    let p = p95_us(&req, 20_000);
    println!("gateway_outbound p95 {p:.1} us");
    assert!(p <= 20.0, "gateway_outbound p95 {p:.1} us");
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn inbound_p95_under_50_microseconds() {
    use base64::Engine;
    let secret = base64::engine::general_purpose::STANDARD.encode([9u8; 32]);
    let sign = json!({"v": 3, "op": "gateway_assert_sign", "secret": secret, "gw": "gw_0123456789abcdef",
                      "sub": "pr_alice", "ws": "ws_eng", "iat": 1_700_000_000, "nonce": "AAECAwQFBgcICQoLDA0ODw"});
    let signed: serde_json::Value =
        serde_json::from_str(&cc_identity::api::handle(&sign.to_string())).unwrap();
    let req = json!({"v": 3, "op": "gateway_inbound",
        "gateway": {"id": "gw_0123456789abcdef", "inbound": true, "mode": "asserted",
                    "source_cidrs": ["10.0.0.0/8", "192.168.0.0/16", "2001:db8::/32"], "kind": "litellm"},
        "key": {"kind": "gateway_key", "principal": "sp_gw", "workspace": "ws_gw", "member_of": ["ws_gw", "ws_eng"]},
        "presented": {"user_token": 0, "assertion": 1},
        "user": {"principal": "pr_alice", "workspace": null, "member_of": ["ws_eng", "ws_ops"]},
        "assertion": signed["assertion"], "secret": secret, "now": 1_700_000_010,
        "source_ip": "192.168.4.5", "seen_nonce": false})
    .to_string();
    ok(&cc_identity::api::handle(&req));
    let p = p95_us(&req, 20_000);
    println!("gateway_inbound (asserted) p95 {p:.1} us");
    assert!(p <= 50.0, "gateway_inbound p95 {p:.1} us");
}

/// A signed bundle whose canonical payload is `size` bytes (a realistic head plus a padded body), and the
/// `runtime_verify` request a host makes for it.
fn runtime_verify_request(size: usize) -> String {
    use base64::Engine;
    let seed = base64::engine::general_purpose::STANDARD.encode([3u8; 32]);
    let keygen: serde_json::Value = serde_json::from_str(&cc_identity::api::handle(
        &json!({"v": 4, "op": "runtime_keygen", "seed": seed}).to_string(),
    ))
    .unwrap();
    let mut payload = json!({"v": 1, "iss": "inst_main", "aud": ["sp_app", "tok_alice"], "sub": "sp_app",
        "chain": ["sp_app"], "org": "org_acme", "workspace": "ws_eng", "policy_version": 7, "auth_epoch": 3,
        "iat": 1_700_000_000, "ttl_s": 120,
        "body": {"role": "member", "tools": (0..20).map(|i| format!("tool_{i}")).collect::<Vec<_>>(),
                 "rules": [], "pad": ""}});
    let base = payload.to_string().len();
    // Spread the pad over many small strings, as a real body is many small facts.
    let per = json!({"id": "r0000000", "level": "warn", "x": "ab"})
        .to_string()
        .len()
        + 1;
    let n = (size - base) * 9 / 10 / per;
    let rules: Vec<serde_json::Value> = (0..n)
        .map(|i| json!({"id": format!("r{i:07}"), "level": "warn", "x": "ab"}))
        .collect();
    payload["body"]["rules"] = serde_json::Value::Array(rules);
    let cur = payload.to_string().len();
    payload["body"]["pad"] = "p".repeat(size.saturating_sub(cur)).into();
    let len = payload.to_string().len();
    assert!(len.abs_diff(size) < 64, "payload {len} for {size}");
    let signed: serde_json::Value = serde_json::from_str(&cc_identity::api::handle(
        &json!({"v": 4, "op": "runtime_sign", "seed": seed, "kid": keygen["kid"], "kind": "bundle",
                "payload": payload})
        .to_string(),
    ))
    .unwrap();
    assert!(signed["token"].is_string(), "{signed}");
    json!({"v": 4, "op": "runtime_verify", "token": signed["token"],
           "keys": [{"kid": keygen["kid"], "public": keygen["public_b64"]}],
           "expect": {"kind": "bundle", "iss": "inst_main", "aud": ["sp_app", "tok_alice"], "now_server": 1_700_000_005}})
    .to_string()
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn runtime_verify_8_kib_p95_under_100_microseconds() {
    let req = runtime_verify_request(8 * 1024);
    ok(&cc_identity::api::handle(&req));
    let p = p95_us(&req, 5_000);
    println!(
        "runtime_verify 8 KiB p95 {p:.1} us (median {:.1} us)",
        p50_us(&req, 5_000)
    );
    assert!(p <= 100.0, "runtime_verify 8 KiB p95 {p:.1} us");
}

#[test]
#[ignore = "benchmark: run with --release -- --ignored"]
fn runtime_verify_512_kib_p95_under_2_milliseconds() {
    let req = runtime_verify_request(512 * 1024 - 64);
    ok(&cc_identity::api::handle(&req));
    let p = p95_us(&req, 300);
    println!(
        "runtime_verify 512 KiB p95 {p:.1} us (median {:.1} us)",
        p50_us(&req, 300)
    );
    assert!(p <= 2000.0, "runtime_verify 512 KiB p95 {p:.1} us");
}

fn p50_us(req: &str, rounds: usize) -> f64 {
    let mut t: Vec<f64> = (0..rounds)
        .map(|_| {
            let s = Instant::now();
            std::hint::black_box(cc_identity::api::handle(req));
            s.elapsed().as_secs_f64() * 1e6
        })
        .collect();
    t.sort_by(|a, b| a.total_cmp(b));
    t[rounds / 2]
}
