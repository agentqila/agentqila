//! The embedded runtime against the proxy goldens (`tests/runtime/*.json`, written by `scripts/goldens_to_fixtures.py`
//! from `python/tests/data/embedded_golden/proxy.json`): for every golden request, the runtime must forward the body
//! the proxy forwarded (compression aside), give the client the reply the proxy gave, record the same steps (of the
//! components it decides) and the same decision summary, byte for byte.
use cc_embed::bundle::parse;
use cc_embed::lease::Lease;
use cc_embed::runtime::{vault_key_from_hex, Action, CallOptions, Config, Frame, Runtime};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};

fn dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime")
}

fn load(name: &str) -> Value {
    serde_json::from_str(&fs::read_to_string(dir().join(name)).unwrap()).unwrap()
}

struct World {
    bundle: Value,
    now: f64,
    key: [u8; 32],
    name: String,
    lexicon: String,
    period: (String, String),
}

fn world() -> World {
    let w = load("world.json");
    let c = &w["config"];
    World {
        bundle: w["bundle"].clone(),
        now: c["now"].as_f64().unwrap(),
        key: vault_key_from_hex(c["vault_key"].as_str().unwrap()).unwrap(),
        name: c["workspace_name"].as_str().unwrap().to_string(),
        lexicon: fs::read_to_string(dir().join(c["lexicon"].as_str().unwrap())).unwrap(),
        period: (w["period"]["key"].as_str().unwrap().into(), w["period"]["end"].as_str().unwrap().into()),
    }
}

/// A runtime over the golden world, under its (the proxy's effective) secret and PII policy.
fn runtime(w: &World, setup: &Value) -> Runtime {
    let mut b = w.bundle.clone();
    if let Some(r) = setup.get("guard_rules") {
        b["body"]["guard"]["rules"] = r.clone();
    }
    if let Some(r) = setup.get("responses") {
        b["body"]["responses"] = r.clone();
    }
    if let Some(budget) = setup.get("budget") {
        b["body"]["budget"] = budget.clone();
    }
    let facts = parse(&b.to_string()).expect("the golden bundle parses");
    let lease: Option<Lease> = setup.get("lease").map(|l| serde_json::from_value(l.clone()).unwrap());
    let mut cfg = Config::new(w.key);
    cfg.workspace_name = Some(w.name.clone());
    cfg.lexicon = Some(w.lexicon.clone());
    Runtime::new(facts, lease, cfg).expect("runtime")
}

fn frame_of(v: &Value) -> Frame {
    let data = match &v["data"] {
        Value::String(s) => s.clone(),
        d => d.to_string(),
    };
    Frame { event: v["event"].as_str().map(str::to_string), data }
}

fn frame_value(f: &Frame) -> Value {
    json!({"event": f.event, "data": serde_json::from_str::<Value>(&f.data).unwrap_or_else(|_| Value::String(f.data.clone()))})
}

fn headers_of(case: &Value) -> Vec<(String, String)> {
    case["headers"]
        .as_array()
        .unwrap()
        .iter()
        .map(|h| (h[0].as_str().unwrap().to_string(), h[1].as_str().unwrap().to_string()))
        .collect()
}

/// One earlier turn of a conversation (e24) through `rt`: the whole call, its answers unchecked. The runtime keeps
/// what a call leaves behind (the run, the guard's history), as it does between a client's turns.
fn drive(rt: &Runtime, w: &World, request_id: String, case: &Value, turn: &Value) {
    let mut call = rt.call(CallOptions { request_id, now: w.now, run_id: None }).unwrap();
    let body = serde_json::to_vec(&turn["request"]).unwrap();
    let pre = call.pre(case["route"].as_str().unwrap(), &headers_of(case), &body).unwrap();
    let sent = pre.body.clone().unwrap_or(body);
    if pre.action == Action::Forward && call.admit(&sent).unwrap().refuse.is_none() {
        let raw = serde_json::to_vec(&turn["provider_reply"]["body"]).unwrap();
        call.reply(turn["provider_reply"]["status"].as_u64().unwrap() as u16, &raw).unwrap();
    }
    call.close().unwrap();
}

/// One golden through the runtime; the differences found (empty: identical).
fn replay(w: &World, case: &Value) -> Vec<String> {
    let id = case["id"].as_str().unwrap();
    let exp = &case["expect"];
    let mut bad = Vec::new();
    let rt = runtime(w, &case["setup"]);
    for (k, turn) in case["earlier"].as_array().into_iter().flatten().enumerate() {
        drive(&rt, w, format!("req-{id}-t{k}"), case, turn);
    }
    let mut call = rt.call(CallOptions { request_id: format!("req-{id}"), now: w.now, run_id: None }).unwrap();
    let headers = headers_of(case);
    // a retrieve (r21) has no request body
    let body = if case["request"].is_null() { Vec::new() } else { serde_json::to_vec(&case["request"]).unwrap() };
    let route = case["route"].as_str().unwrap();
    let expected_client = {
        let text = exp["client_reply"].to_string().replace("<period_end>", &w.period.1).replace("<period>", &w.period.0);
        serde_json::from_str::<Value>(&text).unwrap()
    };
    let pre = call.pre(route, &headers, &body).unwrap();
    let mut forwarded = pre.body.clone().unwrap_or(body);
    let mut refused = pre.refuse.clone();
    if pre.action == Action::Forward {
        let admit = call.admit(&forwarded).unwrap();
        if let Some(b) = admit.body {
            forwarded = b;
        }
        refused = admit.refuse;
    }
    let client: Value;
    match &refused {
        Some(r) => {
            if !exp["forwarded_body"].is_null() {
                bad.push("refused, the proxy forwarded".to_string());
            }
            client = json!({"status": r.status, "body": r.body});
            let got = json!({"status": r.status, "component": r.component, "code": r.code});
            if got != exp["refused"] {
                bad.push(format!("refused {got} != {}", exp["refused"]));
            }
        }
        None => {
            let fwd: Value = if forwarded.is_empty() { json!("") } else { serde_json::from_slice(&forwarded).unwrap() };
            if fwd != exp["forwarded_body"] {
                bad.push(format!("forwarded {fwd} != {}", exp["forwarded_body"]));
            }
            if !exp["refused"].is_null() {
                bad.push("forwarded, the proxy refused".into());
            }
            let p = &case["provider_reply"];
            let status = p["status"].as_u64().unwrap() as u16;
            if let (200, Value::Array(frames)) = (status, &p["body"]) {
                let mut out = Vec::new();
                for f in frames {
                    out.extend(call.event(frame_of(f)).unwrap());
                }
                out.extend(call.finish().unwrap());
                client = json!({"status": 200, "body": out.iter().map(frame_value).collect::<Vec<_>>()});
            } else {
                let raw = serde_json::to_vec(&p["body"]).unwrap();
                let r = call.reply(status, &raw).unwrap();
                assert!(r.refuse.is_none(), "{id}: reply refused");
                let sent = r.body.unwrap_or(raw);
                client = json!({"status": status, "body": serde_json::from_slice::<Value>(&sent).unwrap()});
            }
        }
    }
    // a refusal names its own call's id (the goldens write `<request_id>`)
    let mut client = client;
    if let Some(id_slot) = client.pointer_mut("/body/error/request_id").filter(|v| v.as_str() == Some(&format!("req-{id}"))) {
        *id_slot = json!("<request_id>");
    }
    if client != expected_client {
        bad.push(format!("client reply {client} != {expected_client}"));
    }
    let closed = call.close().unwrap();
    let steps: Value = closed.steps.iter().map(|s| json!([s.component, s.action])).collect();
    if steps != exp["steps"] {
        bad.push(format!("steps {steps} != {}", exp["steps"]));
    }
    if closed.decision_summary.as_deref() != exp["decision_summary"].as_str() {
        bad.push(format!("summary {:?} != {}", closed.decision_summary, exp["decision_summary"]));
    }
    bad.into_iter().map(|b| format!("{id}: {b}")).collect()
}

fn cases() -> Vec<Value> {
    let mut files: Vec<_> = fs::read_dir(dir())
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json") && p.file_name().is_some_and(|n| n != "world.json"))
        .collect();
    files.sort();
    files.iter().map(|f| serde_json::from_str(&fs::read_to_string(f).unwrap()).unwrap()).collect()
}

#[test]
fn every_golden_is_reproduced() {
    let w = world();
    let cases = cases();
    // one fixture per proxy golden (python/tests/data/embedded_golden/proxy.json): 67 (the corpus, e01-e25, r01-r22)
    let goldens: Value = serde_json::from_str(
        &fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/data/embedded_golden/proxy.json")).unwrap(),
    )
    .unwrap();
    let ids = |v: &[Value], key: &str| -> Vec<String> { v.iter().map(|e| e[key].as_str().unwrap().to_string()).collect() };
    let mut want = ids(goldens["entries"].as_array().unwrap(), "id");
    want.sort();
    assert_eq!(ids(&cases, "id"), want, "golden fixtures missing or extra (run scripts/goldens_to_fixtures.py)");
    assert_eq!(w.bundle["body"]["provider"], json!({"redact_pii": false, "on_secrets": "block"}), "effective policy");
    let bad: Vec<String> = cases.iter().flat_map(|c| replay(&w, c)).collect();
    assert!(bad.is_empty(), "{} difference(s):\n{}", bad.len(), bad.join("\n"));
}
