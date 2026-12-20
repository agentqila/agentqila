//! Anthropic streamed text held for the secret guard with `cc_safety::stream_hold` (C3 R3 Task 4 fix round 1, I-4,
//! overriding CT4 for the release point only): a secret longer than the 256-character tail (a quoted `token = "…"`
//! value, an `sk-` run, URL userinfo, a Bearer token) is never released before it is scanned whole, at any split; an
//! unclosed quoted value at the end of the block is withheld.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Frame, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;
const MARKER: &str = "[BLOCKED by guardrail 'secrets/detected']";

fn rt() -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let facts = parse(&w["bundle"].to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

fn call(rt: &Runtime) -> Call {
    let mut c = rt.call(CallOptions { request_id: "req-a".into(), now: NOW, run_id: None }).unwrap();
    let body = serde_json::to_vec(&json!({"model": "claude-sonnet-4-5", "max_tokens": 64, "stream": true,
                                         "messages": [{"role": "user", "content": "hi"}]})).unwrap();
    let a = c.pre("/v1/messages", &[], &body).unwrap();
    assert_eq!(a.action, Action::Forward);
    let sent = a.body.unwrap_or(body);
    c.admit(&sent).unwrap();
    c
}

fn ev(name: &str, v: Value) -> Frame {
    Frame { event: Some(name.into()), data: v.to_string() }
}

fn provider(pieces: &[&str]) -> Vec<Frame> {
    let mut out = vec![
        ev("message_start", json!({"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 3}}})),
        ev("content_block_start", json!({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})),
    ];
    for p in pieces {
        out.push(ev("content_block_delta", json!({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": p}})));
    }
    out.push(ev("content_block_stop", json!({"type": "content_block_stop", "index": 0})));
    out.push(ev("message_delta", json!({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}})));
    out.push(ev("message_stop", json!({"type": "message_stop"})));
    out
}

fn run(frames: Vec<Frame>) -> (String, String) {
    let mut c = call(&rt());
    let mut out = Vec::new();
    for f in frames {
        out.extend(c.event(f).unwrap());
    }
    out.extend(c.finish().unwrap());
    let text: String = out
        .iter()
        .filter_map(|f| serde_json::from_str::<Value>(&f.data).ok())
        .filter_map(|v| v["delta"]["text"].as_str().map(str::to_string))
        .collect();
    let steps = c.close().unwrap().steps;
    (text, steps.iter().find(|s| s.component == "response_scan").unwrap().action.clone())
}

fn filler(n: usize) -> String {
    "lorem ipsum dolor sit amet, ".repeat(n / 28 + 1)[..n].to_string()
}

#[test]
fn a_long_secret_split_anywhere_is_never_released() {
    let long: String = (0..300).map(|i| (b'A' + (i * 7 % 26) as u8) as char).collect::<String>() + "7";
    for (kind, secret) in [
        ("generic", format!("token = \"{long}\"")),
        ("sk", format!("sk-{long}")),
        ("url", format!("postgres://admin:{long}@db.internal/x")),
        ("bearer", format!("Bearer {long}")),
    ] {
        let text = format!("{} {secret} done {}", filler(280), filler(280));
        for k in 1..text.len() {
            for cuts in [vec![k], vec![k, k + 3, k + 9]] {
                let mut pieces = Vec::new();
                let mut at = 0;
                for c in cuts.into_iter().filter(|&c| c < text.len()) {
                    pieces.push(&text[at..c]);
                    at = c;
                }
                pieces.push(&text[at..]);
                let (sent, action) = run(provider(&pieces));
                for w in long.as_bytes().windows(6) {
                    let w = std::str::from_utf8(w).unwrap();
                    assert!(!sent.contains(w), "{kind} k={k}: {w} was released");
                }
                assert!(sent.contains(MARKER) && action == "blocked", "{kind} k={k}");
            }
        }
    }
}

#[test]
fn an_unclosed_quoted_value_at_the_end_of_a_block_is_withheld() {
    let text = format!("{} token = \"abcdEFGH1234", filler(200));
    let (sent, action) = run(provider(&[&text[..150], &text[150..]]));
    assert!(sent.ends_with(MARKER) && !sent.contains("abcdEFGH"), "{sent}");
    assert_eq!(action, "blocked");
}
