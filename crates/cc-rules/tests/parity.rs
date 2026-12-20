//! Guard parity: every scenario recorded from the Python runaway guard
//! (`python/tests/fixtures/guard_vectors.json`, written by `python/tests/gen_guard_vectors.py`) replayed through
//! `RuleEngine` with the built-in rules configured from the scenario's settings. All mismatches are collected
//! (scenario / step / field / expected / got) and reported at once.
use cc_rules::{fingerprint_of_pieces, rules_from_limits, Fingerprint, RequestCtx, RuleEngine, UsageCtx};
use serde_json::{json, Map, Value};
use std::path::PathBuf;

fn vectors() -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/guard_vectors.json");
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {}: {e}", path.display()));
    serde_json::from_str(&text).expect("vectors are JSON")
}

fn s(v: &Value, k: &str) -> String {
    match v.get(k) {
        Some(Value::String(x)) => x.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

fn fp(spec: &Value) -> Option<Fingerprint> {
    if spec.is_null() {
        return None;
    }
    let pieces: Vec<(i64, String)> = spec["history"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| (p[0].as_i64().unwrap(), p[1].as_str().unwrap().to_string()))
        .collect();
    Some(fingerprint_of_pieces(&s(spec, "model"), &s(spec, "system"), &s(spec, "tools"), &pieces))
}

/// Recursive comparison; numbers compare by value (Python may write 0 where Rust writes 0.0).
fn diff(path: &str, want: &Value, got: &Value, out: &mut Vec<String>) {
    match (want, got) {
        (Value::Number(a), Value::Number(b)) => {
            if a.as_f64() != b.as_f64() {
                out.push(format!("{path}: expected {a}, got {b}"));
            }
        }
        (Value::Object(a), Value::Object(b)) => {
            for (k, va) in a {
                match b.get(k) {
                    Some(vb) => diff(&format!("{path}.{k}"), va, vb, out),
                    None => out.push(format!("{path}.{k}: expected {va}, missing")),
                }
            }
            for (k, vb) in b {
                if !a.contains_key(k) {
                    out.push(format!("{path}.{k}: unexpected {vb}"));
                }
            }
        }
        (Value::Array(a), Value::Array(b)) => {
            if a.len() != b.len() {
                out.push(format!("{path}: expected {} items {want}, got {} items {got}", a.len(), b.len()));
                return;
            }
            for (i, (va, vb)) in a.iter().zip(b).enumerate() {
                diff(&format!("{path}[{i}]"), va, vb, out);
            }
        }
        _ => {
            if want != got {
                out.push(format!("{path}: expected {want}, got {got}"));
            }
        }
    }
}

fn run_step(eng: &RuleEngine, op: &str, args: &Value, now: f64) -> Value {
    match op {
        "check" => {
            let ctx = RequestCtx {
                run_id: s(args, "run_id"),
                root_run_id: s(args, "root_run_id"),
                turn_seq: args["turn_seq"].as_i64().unwrap_or(0),
                conv: s(args, "conv"),
                model: s(args, "model"),
                body_bytes: args["body_bytes"].as_i64().unwrap_or(0),
                request_id: s(args, "request_id"),
                tool_use_id: s(args, "tool_use_id"),
                fingerprint: fp(&args["fingerprint"]),
                now,
                ..Default::default()
            };
            let out = eng.before_request(&ctx, &mut Value::Null);
            let g = out.guard.expect("before_request always carries the guard view");
            json!({
                "findings": g.findings.iter().map(|f| json!({"kind": f.kind, "action": f.action, "message": f.message,
                    "usd": cc_rules::pyfmt::py_round(f.usd, 6), "key": f.key})).collect::<Vec<_>>(),
                "events": serde_json::to_value(&g.events).unwrap(),
                "block": g.block.as_ref().map(|b| b.kind.clone()),
                "cache": g.cache, "runaway": g.runaway, "at": g.at,
            })
        }
        "record_usage" => {
            let meta = &args["meta"];
            let m = meta.as_object().unwrap();
            let ctx = UsageCtx {
                run_id: s(meta, "run_id"),
                root_run_id: s(meta, "root_run_id"),
                model: s(meta, "model"),
                client: s(meta, "client"),
                conv: m.contains_key("conv").then(|| s(meta, "conv")),
                usage: args["usage"].clone(),
                body_bytes: meta["request_bytes_sent"].as_i64().unwrap_or(0),
                guard_at: meta["guard_at"].as_f64(),
                fingerprint: fp(&meta["fingerprint"]),
                now,
                ..Default::default()
            };
            eng.after_response(&ctx);
            json!({})
        }
        "note_tool_call" => {
            eng.tool_call(&s(args, "run_id"), &s(args, "tool_use_id"), &s(args, "name"), &s(args, "ihash"), now);
            json!({})
        }
        "note_result" => {
            let is_error = args["is_error"].as_bool().unwrap_or(false);
            eng.tool_result(&s(args, "run_id"), &s(args, "tool_use_id"), is_error, now);
            json!({})
        }
        "apply_snapshot" => {
            if !args["settings"].is_null() {
                let rules = rules_from_limits(&legacy(&args["settings"])).expect("settings convert");
                eng.load_rules(&rules).expect("built-in rules load");
            }
            if let Some(stops) = args["stops"].as_array() {
                eng.set_stops(stops.iter().map(|x| x.as_str().unwrap().to_string()).collect());
            }
            if let Some(bases) = args["bases"].as_object() {
                for (root, b) in bases {
                    let runs: Map<String, Value> = b["runs"].as_object().cloned().unwrap_or_default();
                    let runs = runs.into_iter().map(|(k, v)| (k, v.as_f64().unwrap_or(0.0))).collect();
                    eng.set_base(root, b["family_cost"].as_f64().unwrap_or(0.0), b["turns"].as_i64().unwrap_or(0), runs);
                }
            }
            if let Some(day) = args["day"].as_array() {
                eng.set_day_base(day[0].as_str().unwrap(), day[1].as_f64().unwrap_or(0.0));
            }
            json!({"roots_needing_base": eng.roots_needing_base(50),
                   "day_needs_base": eng.day_needs_base().map(|(k, t)| json!([k, t]))})
        }
        "status" => eng.status(args.get("session").and_then(Value::as_str), now),
        "active_conversations" => eng.active_conversations(now),
        other => panic!("unknown op {other}"),
    }
}

/// The vectors record the Python guard, which warned on every request: the spend warnings run with
/// `repeat: every_request` here (their shipped default is now `crossing`).
fn legacy(settings: &Value) -> String {
    let mut out = settings.as_object().cloned().unwrap_or_default();
    let defaults = cc_rules::builtin::default_limits();
    for k in cc_rules::repeat::CROSSING_KINDS {
        let name = cc_rules::builtin::KINDS[k];
        let v = out.get(name).cloned().unwrap_or_else(|| defaults[name].clone());
        let a = v.as_array().expect("array settings");
        out.insert(name.to_string(), json!({"warn": a[0], "block": a.get(1).cloned().unwrap_or(Value::Null),
                                            "enabled": a.get(2).cloned().unwrap_or(json!(true)), "repeat": "every_request"}));
    }
    Value::Object(out).to_string()
}

#[test]
fn python_guard_vectors_replay_exactly() {
    let v = vectors();
    let prices = v["prices"].to_string();
    let offset = v["tz_offset_s"].as_i64().unwrap();
    let mut mismatches: Vec<String> = Vec::new();

    // Prices and defaults come out of the engine the way Python derived them.
    let eng = RuleEngine::new(10_000);
    eng.set_prices(&prices).expect("prices load");
    for (model, want) in v["cache_write_prices"].as_object().unwrap() {
        let (w5, w1) = eng.cache_write_prices(model);
        diff(&format!("cache_write_prices.{model}"), want, &json!([w5, w1]), &mut mismatches);
    }
    diff("defaults", &v["defaults"], &cc_rules::builtin::default_limits(), &mut mismatches);

    let mut steps_run = 0;
    for scn in v["scenarios"].as_array().unwrap() {
        let name = scn["name"].as_str().unwrap();
        let eng = RuleEngine::new(10_000);
        eng.set_prices(&prices).unwrap();
        eng.set_day_offset(offset);
        eng.load_rules(&rules_from_limits(&legacy(&scn["settings"])).unwrap()).unwrap();
        let stops: Vec<String> = scn["stops"].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect();
        if !stops.is_empty() {
            eng.set_stops(stops);
        }
        for (i, st) in scn["steps"].as_array().unwrap().iter().enumerate() {
            let op = st["op"].as_str().unwrap();
            let got = run_step(&eng, op, &st["args"], st["now"].as_f64().unwrap());
            diff(&format!("{name} step {i} ({op})"), &st["expect"], &got, &mut mismatches);
            steps_run += 1;
        }
    }
    assert!(steps_run > 200, "only {steps_run} steps replayed");
    eprintln!("parity: {steps_run} steps replayed, {} mismatches", mismatches.len());
    if !mismatches.is_empty() {
        let n = mismatches.len();
        let shown: Vec<&String> = mismatches.iter().take(80).collect();
        panic!("{n} mismatches (first {}):\n{}", shown.len(), shown.iter().map(|s| s.as_str()).collect::<Vec<_>>().join("\n"));
    }
}
