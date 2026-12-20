//! The tool-gate fixtures (`tests/tool_gate/G*.json`) through a [`ToolGate`] over a [`MapDecider`]. The same files run
//! through the Python and Node bindings (`ToolGate.from_verdicts`; `tests/conformance/run.mjs`).
//!
//! Fixture: `{name, shape, verdicts: {key: Verdict}, default?: Verdict, request?: {fields, expect, raw_contains?},
//! reply?: {body, expect}, events?: [{payload, expect}], finish?: expect}`, run in that order on one gate. `fields`,
//! `body` and `payload` are sent as given when they are strings (raw text, possibly malformed), else as their JSON
//! text. Before matching, the answer's `body` and each `events[].data` (JSON text) are decoded. `expect` uses the
//! `cc-rules` matcher: objects match the keys they name, arrays match element by element and length, `{"$absent":
//! true}` matches a missing or null value, `{"$contains": m}` an array with an element matching `m`, anything else
//! exactly. `raw_contains` must appear verbatim in the raw answer (permitted bytes kept).
use cc_catalog::tool_gate::{MapDecider, Shape, SnapshotDecider, ToolGate};
use cc_catalog::{Principal2, Snapshot};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

fn check(want: &Value, got: &Value, path: &str, errs: &mut Vec<String>) {
    let mut fail = |why: String| errs.push(format!("{path}: {why}"));
    if let Some(o) = want.as_object() {
        if let Some(m) = o.get("$contains") {
            let hit = got.as_array().is_some_and(|a| {
                a.iter().any(|g| {
                    let mut e = Vec::new();
                    check(m, g, path, &mut e);
                    e.is_empty()
                })
            });
            if !hit {
                fail(format!("no element matches {m}; got {got}"));
            }
            return;
        }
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

/// Decode the JSON-text members of an answer (`body`, `events[].data`).
fn decoded(raw: &str) -> Value {
    let mut v: Value = serde_json::from_str(raw).expect("answers are JSON");
    if let Some(b) = v.get("body").and_then(Value::as_str) {
        v["body"] = serde_json::from_str(b).expect("body is JSON text");
    }
    if let Some(evs) = v.get_mut("events").and_then(Value::as_array_mut) {
        for e in evs {
            if let Some(d) = e.get("data").and_then(Value::as_str) {
                e["data"] = serde_json::from_str(d).expect("event data is JSON text");
            }
        }
    }
    v
}

fn fixtures() -> Vec<PathBuf> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/tool_gate");
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    files
}

fn run(case: &Value, at: &str) -> Vec<String> {
    let shape = Shape::parse(case["shape"].as_str().unwrap_or("")).expect("shape");
    let verdicts = json!({"verdicts": case["verdicts"], "default": case.get("default").cloned().unwrap_or(Value::Null)});
    let decider = MapDecider::from_json(&verdicts.to_string()).expect("verdicts");
    let mut g = ToolGate::new(decider, shape);
    let mut errs = Vec::new();
    if let Some(r) = case.get("request") {
        let raw = g.filter_request(&text(&r["fields"]));
        check(
            &r["expect"],
            &decoded(&raw),
            &format!("{at} request"),
            &mut errs,
        );
        if let Some(s) = r.get("raw_contains").and_then(Value::as_str) {
            if !raw.contains(s) {
                errs.push(format!("{at} request: raw answer lacks {s}: {raw}"));
            }
        }
    }
    if let Some(r) = case.get("reply") {
        let raw = g.reply(&text(&r["body"]));
        check(
            &r["expect"],
            &decoded(&raw),
            &format!("{at} reply"),
            &mut errs,
        );
    }
    for (i, e) in case["events"].as_array().into_iter().flatten().enumerate() {
        let raw = g.event(&text(&e["payload"]));
        check(
            &e["expect"],
            &decoded(&raw),
            &format!("{at} event {}", i + 1),
            &mut errs,
        );
    }
    if let Some(f) = case.get("finish") {
        check(f, &decoded(&g.finish()), &format!("{at} finish"), &mut errs);
    }
    errs
}

#[test]
fn every_tool_gate_fixture_holds() {
    let files = fixtures();
    assert!(
        files.len() >= 22,
        "tool-gate fixtures missing: {}",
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
    assert!(bad(r#"{"$contains": {"x": 1}}"#, r#"[{"x": 2}]"#));
    assert!(!bad(r#"{"a": {"$absent": true}}"#, r#"{"b": 1}"#));
}

/// A gate over the snapshot decides exactly as `tool_filter` does: every contract-3 conformance case's keys, sent as
/// an Anthropic `tools[]`, are withheld with the same reasons and listed unregistered the same way.
#[test]
fn a_snapshot_gate_agrees_with_tool_filter() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut seen = 0;
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    for f in files {
        let case: Value = serde_json::from_str(&std::fs::read_to_string(&f).unwrap()).unwrap();
        let mut pairs = vec![case["request"].clone()];
        pairs.extend(
            case["also"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|a| a["request"].clone()),
        );
        for req in pairs {
            if req["op"] != "tool_filter" || req["v"] != 3 {
                continue;
            }
            let tools = json!({"registry": req.get("registry").cloned().unwrap_or(json!([])),
                               "unregistered": req.get("unregistered").cloned().unwrap_or(json!("allow"))});
            let parts = json!({"workspaces": req.get("workspaces").cloned().unwrap_or(json!([])),
                               "bindings": req.get("bindings").cloned().unwrap_or(json!([]))});
            let Ok(snap) = Snapshot::from_parts_with_tools(
                req["mode"].as_str().unwrap_or("shared"),
                &req["nodes"].to_string(),
                &parts.to_string(),
                1,
                Some(&tools.to_string()),
            ) else {
                continue;
            };
            let chain: Vec<Principal2> = match (req.get("chain"), req.get("principal")) {
                (Some(c), _) => serde_json::from_value(c.clone()).unwrap(),
                (None, Some(p)) => vec![serde_json::from_value(p.clone()).unwrap()],
                _ => continue,
            };
            let workspace = req["workspace"].as_str().unwrap_or("");
            let keys: Vec<String> = serde_json::from_value(req["tools"].clone()).unwrap();
            let want = snap.tool_filter(workspace, &chain, &keys);
            let mut g = ToolGate::new(
                SnapshotDecider::new(&snap, workspace, chain.clone()),
                Shape::AnthropicMessages,
            );
            let fields =
                json!({"tools": keys.iter().map(|k| json!({"name": k})).collect::<Vec<_>>()});
            let got: Value = serde_json::from_str(&g.filter_request(&fields.to_string())).unwrap();
            let at = f.display();
            assert_eq!(got["refuse"], Value::Null, "{at}");
            let held: Vec<(String, String)> = got["report"]["withheld"]
                .as_array()
                .unwrap()
                .iter()
                .map(|w| {
                    (
                        w["key"].as_str().unwrap().to_owned(),
                        w["reason"].as_str().unwrap().to_owned(),
                    )
                })
                .collect();
            let want_held: Vec<(String, String)> = want
                .withheld
                .iter()
                .map(|w| (w.key.clone(), w.reason.to_owned()))
                .collect();
            assert_eq!(held, want_held, "{at}");
            assert_eq!(
                got["report"]["unregistered"],
                json!(want.unregistered),
                "{at}"
            );
            // A whole MCP server (no tool list) passes exactly when `server_filter` allows it: every tool it could
            // expose would pass.
            let mut g = ToolGate::new(
                SnapshotDecider::new(&snap, workspace, chain.clone()),
                Shape::AnthropicMessages,
            );
            let whole =
                json!({"mcp_servers": [{"type": "url", "url": "https://x", "name": "github"}]});
            let got: Value = serde_json::from_str(&g.filter_request(&whole.to_string())).unwrap();
            let whole_server = snap.server_filter(workspace, &chain, &["github".to_owned()]);
            let passes = whole_server.withheld.is_empty();
            assert_eq!(got["changed"], !passes, "{at}");
            if !passes {
                assert_eq!(got["remove"], json!(["mcp_servers"]), "{at}");
            }
            seen += 1;
        }
    }
    assert!(seen >= 10, "contract-3 cases run: {seen}");
}
