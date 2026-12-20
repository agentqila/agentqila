//! The shared conformance cases (`tests/conformance/*.json`): each request through `api::handle` must contain every
//! key of `expect` with the same value (nested objects compared the same way). A case may carry `also`, more
//! `{request, expect}` pairs that belong to the same rule. Every request is also answered by a `Snapshot` built from
//! its `nodes` (and, for contract 2, its `workspaces` and `bindings`; for contract 3, its `registry` and
//! `unregistered`; for contract 4, its `projects`; for contract 5, its `assets`), which must agree; a snapshot the
//! parts refuse answers `{"ok": false, "error": <code>}`, as the stateless call does. The Python binding replays the
//! same files (python/tests/test_catalog_core.py).
//! Cases 01-08 are contract 1 (R1) and never change; 09-20 are contract 2; 21-32 are contract 3 (`tool_filter`, `server_filter`); 33-42 are contract 4 (`prj_enter`, `prj_decide`, `projects_of`); 43-61 are contract 5 (asset grants: `asset_decide`, `assets_visible`, v5 visibility and tool verdicts); 62-63 are
//! contract 6 (`mcp_snapshot`, `mcp_diff`, stateless: the same through a snapshot).
use cc_catalog::api::handle;
use cc_catalog::Snapshot;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w
            .iter()
            .all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        _ => got == want,
    }
}

/// The same request against a snapshot: the per-snapshot fields move into the snapshot. A request without `mode`
/// (the token ops, which need no hierarchy) goes to an empty shared snapshot.
fn through_a_snapshot(request: &Value) -> Option<Value> {
    let mode = match request.get("mode") {
        Some(m) => m.as_str()?,
        None => "shared",
    };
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
    let snap = match Snapshot::from_parts_v5(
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
    ) {
        Ok(s) => s,
        Err(code) => return Some(json!({"ok": false, "error": code})),
    };
    let mut r = request.clone();
    for k in [
        "mode",
        "nodes",
        "workspaces",
        "bindings",
        "registry",
        "unregistered",
        "projects",
        "assets",
    ] {
        r.as_object_mut()?.remove(k);
    }
    serde_json::from_str(&snap.handle(&r.to_string())).ok()
}

#[test]
fn every_conformance_case_holds() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    assert!(files.len() >= 30, "conformance cases missing");
    for f in files {
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut pairs = vec![(case["request"].clone(), case["expect"].clone())];
        for a in case["also"].as_array().into_iter().flatten() {
            pairs.push((a["request"].clone(), a["expect"].clone()));
        }
        for (request, expect) in pairs {
            let got: Value = serde_json::from_str(&handle(&request.to_string())).unwrap();
            assert!(
                contains(&got, &expect),
                "{}: {} got {got}",
                f.display(),
                case["name"]
            );
            let snap = through_a_snapshot(&request)
                .unwrap_or_else(|| panic!("{}: no snapshot answer", f.display()));
            assert!(
                contains(&snap, &expect),
                "{} (snapshot): {} got {snap}",
                f.display(),
                case["name"]
            );
        }
    }
}

/// One asset in every namespace of the request's hierarchy (`asset_zz<i>`), and the request with every principal
/// and chain link also holding `manage` on each of them and on every registered tool asset.
fn with_asset_grants(request: &Value) -> (Vec<Value>, Value) {
    let assets: Vec<Value> = request["nodes"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|n| n["id"].as_str())
        .filter(|id| id.starts_with("ns_"))
        .enumerate()
        .map(|(i, ns)| json!({"id": format!("asset_zz{i}"), "namespace": ns}))
        .collect();
    let mut ids: Vec<Value> = assets.iter().map(|a| a["id"].clone()).collect();
    ids.extend(
        request["registry"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|r| r["asset_id"].clone()),
    );
    let mut r = request.clone();
    let grant = |p: &mut Value| {
        if let Some(obj) = p.as_object_mut() {
            let gs = obj.entry("grants").or_insert(json!([]));
            if let Some(gs) = gs.as_array_mut() {
                gs.extend(
                    ids.iter()
                        .map(|id| json!({"scope": id, "privilege": "manage"})),
                );
            }
        }
    };
    if let Some(p) = r.get_mut("principal") {
        grant(p);
    }
    if let Some(c) = r.get_mut("chain").and_then(Value::as_array_mut) {
        c.iter_mut().for_each(grant);
    }
    (assets, r)
}

/// Contract 5 never changes an older answer, and no namespace, catalog or org decision counts an asset grant (A2):
/// every v1-v4 request of the cases answers byte for byte the same with asset grants added to its principals,
/// statelessly and through a snapshot that also holds the assets; at v5 `decide`, `effective`, `ws_decide`, the
/// project ops and the token ops answer the same as at v4 with those grants added.
#[test]
fn asset_grants_change_no_older_answer_and_no_namespace_decision() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut seen = 0;
    for f in fs::read_dir(&dir).unwrap().map(|e| e.unwrap().path()) {
        if f.extension().is_none_or(|x| x != "json") {
            continue;
        }
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut requests = vec![case["request"].clone()];
        requests.extend(
            case["also"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|a| a["request"].clone()),
        );
        for request in requests {
            let v = request["v"].as_u64().unwrap_or(0);
            if !(1..=4).contains(&v) || request.get("assets").is_some() {
                continue;
            }
            seen += 1;
            let want = handle(&request.to_string());
            let (assets, granted) = with_asset_grants(&request);
            assert_eq!(handle(&granted.to_string()), want, "{}", f.display());
            let plain = through_a_snapshot(&request).unwrap();
            let mut with_part = granted.clone();
            with_part["assets"] = json!(assets);
            // a v1-v4 snapshot request is answered from the same snapshot with the assets part
            let snap_answer = through_a_snapshot(&with_part).unwrap();
            assert_eq!(snap_answer, plain, "{} (snapshot)", f.display());
            let op = request["op"].as_str().unwrap_or("");
            let same_at_v5 = [
                "decide",
                "effective",
                "ws_decide",
                "prj_enter",
                "prj_decide",
                "projects_of",
                "workspaces",
                "ws_admin",
                "token_parse",
                "token_check",
            ];
            if v == 4 && same_at_v5.contains(&op) {
                let mut v5 = with_part;
                v5["v"] = json!(5);
                let got: Value = serde_json::from_str(&handle(&v5.to_string())).unwrap();
                let want: Value = serde_json::from_str(&want).unwrap();
                assert_eq!(got, want, "{} (v5)", f.display());
            }
        }
    }
    assert!(seen >= 60, "older requests missing: {seen}");
}

/// The contract 6 handshake: every v5 request of the cases answers byte for byte the same at v6, statelessly and
/// through a snapshot, and the contract 6 ops do not exist at v5.
#[test]
fn contract_6_answers_every_v5_request_as_v5_does() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut seen = 0;
    for f in fs::read_dir(&dir).unwrap().map(|e| e.unwrap().path()) {
        if f.extension().is_none_or(|x| x != "json") {
            continue;
        }
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut requests = vec![case["request"].clone()];
        requests.extend(
            case["also"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|a| a["request"].clone()),
        );
        for request in requests {
            if request["v"] != 5 {
                continue;
            }
            seen += 1;
            let mut v6 = request.clone();
            v6["v"] = json!(6);
            assert_eq!(
                handle(&v6.to_string()),
                handle(&request.to_string()),
                "{}",
                f.display()
            );
            assert_eq!(
                through_a_snapshot(&v6),
                through_a_snapshot(&request),
                "{} (snapshot)",
                f.display()
            );
        }
    }
    assert!(seen >= 19, "v5 requests missing: {seen}");
    for op in ["mcp_snapshot", "mcp_diff"] {
        let r: Value = serde_json::from_str(&handle(
            &json!({"v": 5, "op": op, "mode": "shared", "nodes": []}).to_string(),
        ))
        .unwrap();
        assert_eq!(r["ok"], false, "{op} at v5");
        let r: Value =
            serde_json::from_str(&handle(&json!({"v": 6, "op": op, "tools": []}).to_string()))
                .unwrap();
        assert_ne!(r["error"], "unknown_op", "{op} at v6");
    }
}
