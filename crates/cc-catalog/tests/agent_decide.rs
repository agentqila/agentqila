//! Contract 7 conformance cases (`tests/conformance/agent_decide/*.json`): `agent_decide` and `namespace_read_for`,
//! and what contract 7 answers for the ops of earlier contracts. Each request through `api::handle` must contain
//! every key of `expect` with the same value (nested objects compared the same way); `also` carries more
//! `{request, expect}` pairs of the same rule. Every request is also answered by a `Snapshot` built from its world
//! fields, which must agree, except a request without `mode` that expects `missing_mode` (only the stateless call
//! has a mode to miss). A case may give `request_text` (raw JSON, e.g. a repeated key) in place of `request`.
use cc_catalog::api::handle;
use cc_catalog::Snapshot;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const WORLD: [&str; 8] = [
    "mode",
    "nodes",
    "workspaces",
    "bindings",
    "registry",
    "unregistered",
    "projects",
    "assets",
];

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w
            .iter()
            .all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        _ => got == want,
    }
}

/// A snapshot from the request's world fields, or the error the parts are refused with.
fn snapshot_of(request: &Value) -> Result<Snapshot, Value> {
    let mode = request
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("shared");
    let parts = json!({"workspaces": request.get("workspaces").cloned().unwrap_or(json!([])),
                       "bindings": request.get("bindings").cloned().unwrap_or(json!([]))});
    let tools =
        (request.get("registry").is_some() || request.get("unregistered").is_some()).then(|| {
            json!({"registry": request.get("registry").cloned().unwrap_or(json!([])),
                   "unregistered": request.get("unregistered").cloned().unwrap_or(json!("allow"))})
            .to_string()
        });
    let projects = request
        .get("projects")
        .map(|p| json!({"projects": p}).to_string());
    let assets = request
        .get("assets")
        .map(|a| json!({"assets": a}).to_string());
    Snapshot::from_parts_v5(
        mode,
        &request
            .get("nodes")
            .cloned()
            .unwrap_or(json!([]))
            .to_string(),
        &parts.to_string(),
        1,
        tools.as_deref(),
        projects.as_deref(),
        assets.as_deref(),
    )
    .map_err(|code| json!({"ok": false, "error": code}))
}

fn through_a_snapshot(request: &Value) -> Value {
    let snap = match snapshot_of(request) {
        Ok(s) => s,
        Err(e) => return e,
    };
    let mut r = request.clone();
    if let Some(o) = r.as_object_mut() {
        for k in WORLD {
            o.remove(k);
        }
    }
    serde_json::from_str(&snap.handle(&r.to_string())).unwrap()
}

fn cases() -> Vec<(String, Value)> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/agent_decide");
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    files
        .into_iter()
        .map(|f| {
            let case = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
            (f.display().to_string(), case)
        })
        .collect()
}

#[test]
fn there_are_at_least_thirty_cases() {
    assert!(cases().len() >= 30, "contract 7 conformance cases missing");
}

#[test]
fn every_agent_decide_case_holds() {
    for (file, case) in cases() {
        let name = case["name"].clone();
        if let Some(text) = case["request_text"].as_str() {
            let got: Value = serde_json::from_str(&handle(text)).unwrap();
            assert!(contains(&got, &case["expect"]), "{file}: {name} got {got}");
            let parsed: Value = serde_json::from_str(text).unwrap();
            let snap = snapshot_of(&parsed).unwrap();
            let dup = r#"{"v":7,"op":"agent_decide","workspace":"ws_ops","workspace":"ws_ops"}"#;
            let got: Value = serde_json::from_str(&snap.handle(dup)).unwrap();
            assert!(
                contains(&got, &case["expect"]),
                "{file} (snapshot): {name} got {got}"
            );
            continue;
        }
        let mut pairs = vec![(case["request"].clone(), case["expect"].clone())];
        for a in case["also"].as_array().into_iter().flatten() {
            pairs.push((a["request"].clone(), a["expect"].clone()));
        }
        for (request, expect) in pairs {
            let got: Value = serde_json::from_str(&handle(&request.to_string())).unwrap();
            assert!(contains(&got, &expect), "{file}: {name} got {got}");
            if expect["error"] == "missing_mode" {
                continue;
            }
            let snap = through_a_snapshot(&request);
            assert!(
                contains(&snap, &expect),
                "{file} (snapshot): {name} got {snap}"
            );
        }
    }
}

/// Every answer is deterministic and the same through `handle` twice (no hidden state).
#[test]
fn answers_are_deterministic() {
    for (_, case) in cases() {
        if let Some(r) = case.get("request").filter(|r| !r.is_null()) {
            let t = r.to_string();
            assert_eq!(handle(&t), handle(&t));
        }
    }
}
