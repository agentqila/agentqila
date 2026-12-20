//! The MCP gate fixtures (`tests/mcp_gate/*.json`, contract 6): each runs its steps on one [`McpGate`], over a
//! [`MapDecider`] of fixed verdicts (`M*`) or over a real catalog [`Snapshot`] through a [`SnapshotDecider`] (`S*`).
//! The same files run through the Python and Node bindings.
//!
//! Fixture: `{name, server, state, new_error?, steps: [{in, out, raw_lacks?, raw_message?}]}` plus either `verdicts`
//! (`{key: Verdict}`), `default?` and `servers?` (`{server: Verdict}`, the server-level verdicts) for a `MapDecider`,
//! or `snapshot` (`{mode, nodes, workspaces, bindings, registry, unregistered, assets}`), `chain` and `workspace` for
//! a snapshot decider. `new_error` is the code `McpGate::new` must refuse the state with. A step's `in` is one of
//! `{"client": msg}`, `{"server": msg}`, `{"list": {"id", "method", "snapshot"}}` or `{"op": request}` (through
//! `api::handle` and an empty snapshot's `handle`, which must agree); a string is sent as given (raw text), anything
//! else as its JSON text. Before matching, the answer's `message` and `answer` (JSON text) are decoded. `out` uses the
//! tool-gate matcher (objects match the keys they name, arrays element by element and length, `{"$absent": true}` a
//! missing or null value). `raw_lacks` must not appear in the raw answer; `raw_message` must equal the raw `message`.
use cc_catalog::api::handle;
use cc_catalog::mcp_gate::McpGate;
use cc_catalog::tool_gate::{MapDecider, SnapshotDecider, ToolDecider};
use cc_catalog::{Principal2, Snapshot};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

fn check(want: &Value, got: &Value, path: &str, errs: &mut Vec<String>) {
    let mut fail = |why: String| errs.push(format!("{path}: {why}"));
    if let Some(o) = want.as_object() {
        if o.contains_key("$absent") {
            if !got.is_null() {
                fail(format!("want absent, got {got}"));
            }
            return;
        }
        let Some(g) = got.as_object() else {
            fail(format!("want an object, got {got}"));
            return;
        };
        for (k, w) in o {
            check(
                w,
                g.get(k).unwrap_or(&Value::Null),
                &format!("{path}.{k}"),
                errs,
            );
        }
        return;
    }
    if let Some(a) = want.as_array() {
        match got.as_array() {
            Some(g) if g.len() == a.len() => {
                for (i, (w, x)) in a.iter().zip(g).enumerate() {
                    check(w, x, &format!("{path}[{i}]"), errs);
                }
            }
            _ => fail(format!("want {want}, got {got}")),
        }
        return;
    }
    if want != got {
        fail(format!("want {want}, got {got}"));
    }
}

fn text(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn decoded(raw: &str) -> Value {
    let mut v: Value = serde_json::from_str(raw).expect("answers are JSON");
    for k in ["message", "answer"] {
        if let Some(s) = v.get(k).and_then(Value::as_str) {
            v[k] = serde_json::from_str(s).expect("message and answer are JSON text");
        }
    }
    v
}

fn fixtures() -> Vec<PathBuf> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/mcp_gate");
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    files
}

fn world(case: &Value) -> Snapshot {
    let w = &case["snapshot"];
    let parts = json!({"workspaces": w["workspaces"], "bindings": w["bindings"]});
    let tools = json!({"registry": w["registry"], "unregistered": w["unregistered"]});
    let assets = json!({"assets": w["assets"]});
    Snapshot::from_parts_v5(
        w["mode"].as_str().unwrap(),
        &w["nodes"].to_string(),
        &parts.to_string(),
        1,
        Some(&tools.to_string()),
        None,
        Some(&assets.to_string()),
    )
    .expect("fixture snapshot")
}

fn chain(case: &Value) -> Vec<Principal2> {
    serde_json::from_value(case["chain"].clone()).expect("chain")
}

fn decider(case: &Value) -> Box<dyn ToolDecider> {
    if case.get("snapshot").is_some() {
        Box::new(SnapshotDecider::new(
            world(case),
            case["workspace"].as_str().unwrap(),
            chain(case),
        ))
    } else {
        let v = json!({"verdicts": case["verdicts"], "default": case["default"],
                       "servers": case.get("servers").cloned().unwrap_or(json!({}))});
        Box::new(MapDecider::from_json(&v.to_string()).expect("verdicts"))
    }
}

fn empty_snapshot() -> Snapshot {
    Snapshot::from_parts_v5(
        "shared",
        "[]",
        r#"{"workspaces": [], "bindings": []}"#,
        1,
        None,
        None,
        None,
    )
    .unwrap()
}

fn run(case: &Value, at: &str) -> Vec<String> {
    let mut errs = Vec::new();
    let server = case["server"].as_str().unwrap();
    let made = McpGate::new(decider(case), server, &case["state"].to_string());
    if let Some(code) = case.get("new_error").and_then(Value::as_str) {
        match made {
            Err(e) if e == code => {}
            Err(e) => errs.push(format!("{at}: new: want {code}, got {e}")),
            Ok(_) => errs.push(format!("{at}: new: want {code}, got a gate")),
        }
        return errs;
    }
    let mut g = match made {
        Ok(g) => g,
        Err(e) => return vec![format!("{at}: new refused the state: {e}")],
    };
    let empty = empty_snapshot();
    for (i, s) in case["steps"].as_array().into_iter().flatten().enumerate() {
        let input = &s["in"];
        let raw = if let Some(m) = input.get("client") {
            g.client(&text(m))
        } else if let Some(m) = input.get("server") {
            g.server(&text(m))
        } else if let Some(l) = input.get("list") {
            g.list(
                &l["id"].to_string(),
                l["method"].as_str().unwrap(),
                &text(&l["snapshot"]),
            )
        } else if let Some(r) = input.get("op") {
            let a = handle(&text(r));
            let b = empty.handle(&text(r));
            if a != b {
                errs.push(format!("{at} step {i}: handle {a} != snapshot {b}"));
            }
            a
        } else {
            errs.push(format!("{at} step {i}: unknown input"));
            continue;
        };
        check(
            &s["out"],
            &decoded(&raw),
            &format!("{at} step {i}"),
            &mut errs,
        );
        if let Some(lack) = s.get("raw_lacks").and_then(Value::as_str) {
            if raw.contains(lack) {
                errs.push(format!("{at} step {i}: raw answer holds {lack}: {raw}"));
            }
        }
        if let Some(m) = s.get("raw_message").and_then(Value::as_str) {
            let got: Value = serde_json::from_str(&raw).unwrap();
            if got["message"].as_str() != Some(m) {
                errs.push(format!(
                    "{at} step {i}: message is not the client's bytes: {}",
                    got["message"]
                ));
            }
        }
    }
    errs
}

#[test]
fn every_mcp_gate_fixture_holds() {
    let files = fixtures();
    assert!(
        files.len() >= 24,
        "mcp-gate fixtures missing: {}",
        files.len()
    );
    let mut errs = Vec::new();
    for f in &files {
        let case: Value = serde_json::from_str(&std::fs::read_to_string(f).unwrap()).unwrap();
        errs.extend(run(&case, &f.file_name().unwrap().to_string_lossy()));
    }
    assert!(errs.is_empty(), "{}", errs.join("\n"));
}

#[test]
fn the_matcher_fails_when_it_should() {
    let bad = |w: &str, g: &str| {
        let mut e = Vec::new();
        check(
            &serde_json::from_str(w).unwrap(),
            &serde_json::from_str(g).unwrap(),
            "$",
            &mut e,
        );
        !e.is_empty()
    };
    assert!(bad(r#"{"a": 1}"#, r#"{"a": 2}"#));
    assert!(bad(r#"[1]"#, r#"[1, 2]"#));
    assert!(bad(r#"{"$absent": true}"#, "1"));
    assert!(!bad(r#"{"a": {"$absent": true}}"#, r#"{"b": 1}"#));
}

/// Every tool name a snapshot fixture mentions (in a probe snapshot or a call) is decided by the gate exactly as
/// `tool_filter_v5` decides `mcp__<server>__<name>`: a call is refused with the same reason, asset and failing link
/// iff the filter withholds it, and the list holds it iff the filter allows it.
#[test]
fn the_gate_agrees_with_tool_filter_v5() {
    let mut seen = 0;
    for f in fixtures() {
        let case: Value = serde_json::from_str(&std::fs::read_to_string(&f).unwrap()).unwrap();
        if case.get("snapshot").is_none() {
            continue;
        }
        let snap = world(&case);
        let ws = case["workspace"].as_str().unwrap();
        let server = case["server"].as_str().unwrap();
        let mut names: Vec<String> = Vec::new();
        let mut tools: Vec<Value> = Vec::new();
        for s in case["steps"].as_array().unwrap() {
            if let Some(l) = s["in"].get("list") {
                for t in l["snapshot"]["tools"].as_array().into_iter().flatten() {
                    names.push(t["name"].as_str().unwrap().to_owned());
                }
            }
            if let Some(n) = s["in"]["client"]["params"]["name"].as_str() {
                names.push(n.to_owned());
            }
        }
        names.sort();
        names.dedup();
        for n in &names {
            tools.push(json!({"name": n}));
        }
        let probe = json!({"instructions": null, "tools": tools, "prompts": []});
        let built: Value = serde_json::from_str(&handle(
            &json!({"v": 6, "op": "mcp_snapshot", "tools": tools}).to_string(),
        ))
        .unwrap();
        let state = json!({"status": "approved", "observed_digest": built["digest"],
                           "approved": {"digest": built["digest"], "tools": names, "prompts": []}});
        let mut g = McpGate::new(
            SnapshotDecider::new(&snap, ws, chain(&case)),
            server,
            &state.to_string(),
        )
        .unwrap();
        let listed: Value = decoded(&g.list("1", "tools/list", &probe.to_string()))["answer"]
            ["result"]["tools"]
            .clone();
        for n in &names {
            let key = format!("mcp__{server}__{n}");
            let want = snap.tool_filter_v5(ws, &chain(&case), std::slice::from_ref(&key));
            let got = decoded(&g.client(
                &json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": n}})
                    .to_string(),
            ));
            let in_list = listed.as_array().unwrap().iter().any(|t| t["name"] == *n);
            match want.withheld.first() {
                Some(w) => {
                    assert_eq!(got["action"], "answer", "{key}");
                    assert_eq!(got["answer"]["error"]["message"], w.reason, "{key}");
                    assert_eq!(got["records"][0]["asset_id"], json!(w.asset_id), "{key}");
                    assert_eq!(
                        got["records"][0]["chain_failed"],
                        json!(w.chain_failed),
                        "{key}"
                    );
                    assert!(!in_list, "{key}");
                }
                None => {
                    assert_eq!(got["action"], "forward", "{key}");
                    assert!(in_list, "{key}");
                }
            }
            seen += 1;
        }
    }
    assert!(seen >= 8, "names compared: {seen}");
}
