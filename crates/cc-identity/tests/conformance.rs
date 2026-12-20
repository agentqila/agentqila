//! The shared conformance cases (`tests/conformance/*.json`): each request through `api::handle` must contain every
//! key of `expect` with the same value (nested objects compared the same way; arrays and scalars exactly). A case may
//! carry `also`, more `{request, expect}` pairs that belong to the same rule. The Python and Node bindings replay the
//! same files. The JWT fixtures were signed once with throwaway keys: only the public JWKS and the tokens are kept.
use cc_identity::api::handle;
use serde_json::Value;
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
        }
    }
}

/// The contract 3 gateway cases (`tests/conformance/gateway/*.json`): `{name, op, in, out, also?: [{op?, in, out}]}`.
/// The request is `{"v": 3, "op": op, ...in}` (a `v` in `in` overrides 3) and the answer must equal `out` exactly:
/// header lists are what goes on the wire, so nothing extra may appear.
#[test]
fn every_gateway_case_holds() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/gateway");
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    assert!(files.len() >= 30, "gateway conformance cases missing");
    let mut failures = Vec::new();
    for f in files {
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut pairs = vec![(case["op"].clone(), case["in"].clone(), case["out"].clone())];
        for a in case["also"].as_array().into_iter().flatten() {
            let op = a.get("op").cloned().unwrap_or_else(|| case["op"].clone());
            pairs.push((op, a["in"].clone(), a["out"].clone()));
        }
        for (i, (op, input, out)) in pairs.into_iter().enumerate() {
            let mut req = serde_json::json!({"v": 3, "op": op});
            for (k, v) in input.as_object().unwrap() {
                req[k] = v.clone();
            }
            let got: Value = serde_json::from_str(&handle(&req.to_string())).unwrap();
            if got != out {
                failures.push(format!(
                    "{} #{i}: {}\n  want {out}\n  got  {got}",
                    f.display(),
                    case["name"]
                ));
            }
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// Contract 3 answers every version 1 and 2 op exactly as the version the case was written for does.
#[test]
fn contract_3_answers_older_ops_unchanged() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    for e in fs::read_dir(&dir).unwrap() {
        let p = e.unwrap().path();
        if p.extension().is_none_or(|x| x != "json") {
            continue;
        }
        let case: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        let mut reqs = vec![case["request"].clone()];
        reqs.extend(
            case["also"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|a| a["request"].clone()),
        );
        for req in reqs {
            let v = req["v"].as_u64();
            let v2_op = req["op"]
                .as_str()
                .is_some_and(|o| cc_identity::api::V2_OPS.contains(&o));
            // A version 2 op at version 1 is unknown there by design; contract 3 answers it as version 2 does.
            if !matches!(v, Some(1 | 2)) || (v == Some(1) && v2_op) {
                continue;
            }
            let mut at3 = req.clone();
            at3["v"] = 3.into();
            assert_eq!(
                handle(&req.to_string()),
                handle(&at3.to_string()),
                "{}",
                p.display()
            );
        }
    }
}

/// The contract 4 runtime signing cases (`tests/conformance/runtime/*.json`), same shape as the gateway cases with
/// version 4: `{"v": 4, "op": op, ...in}` must answer exactly `out`. The tokens were made independently of this crate
/// (Python `cryptography`, deterministic Ed25519 from fixed seeds), so the Rust signer and verifier are checked
/// against a second implementation of the same format.
#[test]
fn every_runtime_case_holds() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/runtime");
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    assert!(files.len() >= 25, "runtime conformance cases missing");
    let mut failures = Vec::new();
    for f in files {
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut pairs = vec![(case["op"].clone(), case["in"].clone(), case["out"].clone())];
        for a in case["also"].as_array().into_iter().flatten() {
            let op = a.get("op").cloned().unwrap_or_else(|| case["op"].clone());
            pairs.push((op, a["in"].clone(), a["out"].clone()));
        }
        for (i, (op, input, out)) in pairs.into_iter().enumerate() {
            let mut req = serde_json::json!({"v": 4, "op": op});
            for (k, v) in input.as_object().unwrap() {
                req[k] = v.clone();
            }
            let got: Value = serde_json::from_str(&handle(&req.to_string())).unwrap();
            if got != out {
                let mut g = got.to_string();
                g.truncate(600);
                failures.push(format!(
                    "{} #{i}: {}\n  want {}\n  got  {g}",
                    f.display(),
                    case["name"],
                    out.to_string().chars().take(600).collect::<String>()
                ));
            }
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// Contract 4 answers every version 1, 2 and 3 op byte for byte as the version the case was written for does: the
/// version 1 / 2 cases (a version 2 op sent at version 1 stays out, it is unknown there by design) and every
/// contract 3 gateway case.
#[test]
fn contract_4_answers_older_ops_unchanged() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut reqs = Vec::new();
    for e in fs::read_dir(&root).unwrap() {
        let p = e.unwrap().path();
        if p.extension().is_none_or(|x| x != "json") {
            continue;
        }
        let case: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        reqs.push((p.clone(), case["request"].clone()));
        for a in case["also"].as_array().into_iter().flatten() {
            reqs.push((p.clone(), a["request"].clone()));
        }
    }
    for e in fs::read_dir(root.join("gateway")).unwrap() {
        let p = e.unwrap().path();
        if p.extension().is_none_or(|x| x != "json") {
            continue;
        }
        let case: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        let mut pairs = vec![(case["op"].clone(), case["in"].clone())];
        for a in case["also"].as_array().into_iter().flatten() {
            let op = a.get("op").cloned().unwrap_or_else(|| case["op"].clone());
            pairs.push((op, a["in"].clone()));
        }
        for (op, input) in pairs {
            let mut req = serde_json::json!({"v": 3, "op": op});
            for (k, v) in input.as_object().unwrap() {
                req[k] = v.clone();
            }
            reqs.push((p.clone(), req));
        }
    }
    let mut compared = 0;
    for (p, req) in reqs {
        let v = req["v"].as_u64();
        let v2_op = req["op"]
            .as_str()
            .is_some_and(|o| cc_identity::api::V2_OPS.contains(&o));
        let v3_op = req["op"]
            .as_str()
            .is_some_and(|o| cc_identity::api::V3_OPS.contains(&o));
        if !matches!(v, Some(1..=3)) || (v == Some(1) && v2_op) || (v < Some(3) && v3_op) {
            continue;
        }
        let mut at4 = req.clone();
        at4["v"] = 4.into();
        assert_eq!(
            handle(&req.to_string()),
            handle(&at4.to_string()),
            "{}",
            p.display()
        );
        compared += 1;
    }
    assert!(compared >= 150, "only {compared} older requests replayed");
}

/// Every `{name, op, in, out, also?}` case of one suite directory, sent as `{"v": v, "op": op, ...in}`; the failures.
fn exact_suite(dir: &str, v: u64, min: usize) -> Vec<String> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join(dir);
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    assert!(files.len() >= min, "{} cases missing", dir.display());
    let mut failures = Vec::new();
    for f in files {
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut pairs = vec![(case["op"].clone(), case["in"].clone(), case["out"].clone())];
        for a in case["also"].as_array().into_iter().flatten() {
            let op = a.get("op").cloned().unwrap_or_else(|| case["op"].clone());
            pairs.push((op, a["in"].clone(), a["out"].clone()));
        }
        for (i, (op, input, out)) in pairs.into_iter().enumerate() {
            let mut req = serde_json::json!({"v": v, "op": op});
            for (k, x) in input.as_object().unwrap() {
                req[k] = x.clone();
            }
            let got: Value = serde_json::from_str(&handle(&req.to_string())).unwrap();
            if got != out {
                let mut g = got.to_string();
                g.truncate(600);
                failures.push(format!(
                    "{} #{i}: {}\n  want {}\n  got  {g}",
                    f.display(),
                    case["name"],
                    out.to_string().chars().take(600).collect::<String>()
                ));
            }
        }
    }
    failures
}

/// The contract 5 delegation cases (`tests/conformance/delegation/*.json`): tickets, pairwise ids, the delegation
/// assertion and the card signature, `{"v": 5, "op": op, ...in}` answering exactly `out`. They were made by
/// `make_cases.py` beside them (Python `cryptography` Ed25519, `blake3`, its own JCS; PyJWT verifies the assertions),
/// independently of this crate.
#[test]
fn every_delegation_case_holds() {
    let failures = exact_suite("tests/conformance/delegation", 5, 30);
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// The contract 5 ops are unknown at versions 1 to 4.
#[test]
fn delegation_ops_are_unknown_before_contract_5() {
    for v in 1..=4 {
        for op in cc_identity::api::V5_OPS {
            let got = handle(&format!(r#"{{"v":{v},"op":"{op}"}}"#));
            assert_eq!(got, r#"{"error":"unknown_op","ok":false}"#, "v{v} {op}");
        }
    }
}

/// Contract 5 answers every version 1 to 4 op byte for byte as the version the case was written for does: the version
/// 1 / 2 cases, every contract 3 gateway case and every contract 4 runtime case.
#[test]
fn contract_5_answers_older_ops_unchanged() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut reqs = Vec::new();
    for e in fs::read_dir(&root).unwrap() {
        let p = e.unwrap().path();
        if p.extension().is_none_or(|x| x != "json") {
            continue;
        }
        let case: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
        reqs.push((p.clone(), case["request"].clone()));
        for a in case["also"].as_array().into_iter().flatten() {
            reqs.push((p.clone(), a["request"].clone()));
        }
    }
    for (sub, v) in [("gateway", 3), ("runtime", 4)] {
        for e in fs::read_dir(root.join(sub)).unwrap() {
            let p = e.unwrap().path();
            if p.extension().is_none_or(|x| x != "json") {
                continue;
            }
            let case: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
            let mut pairs = vec![(case["op"].clone(), case["in"].clone())];
            for a in case["also"].as_array().into_iter().flatten() {
                let op = a.get("op").cloned().unwrap_or_else(|| case["op"].clone());
                pairs.push((op, a["in"].clone()));
            }
            for (op, input) in pairs {
                let mut req = serde_json::json!({"v": v, "op": op});
                for (k, x) in input.as_object().unwrap() {
                    req[k] = x.clone();
                }
                reqs.push((p.clone(), req));
            }
        }
    }
    let ops = |names: &[&str], req: &Value| req["op"].as_str().is_some_and(|o| names.contains(&o));
    let mut compared = 0;
    for (p, req) in reqs {
        let v = req["v"].as_u64();
        let v2_op = ops(&cc_identity::api::V2_OPS, &req);
        let v3_op = ops(&cc_identity::api::V3_OPS, &req);
        let v4_op = ops(&cc_identity::api::V4_OPS, &req);
        // An op sent below the version that adds it is unknown there by design; it stays out.
        if !matches!(v, Some(1..=4))
            || (v == Some(1) && v2_op)
            || (v < Some(3) && v3_op)
            || (v < Some(4) && v4_op)
        {
            continue;
        }
        let mut at5 = req.clone();
        at5["v"] = 5.into();
        let (old, new) = (handle(&req.to_string()), handle(&at5.to_string()));
        // Every older answer is deterministic except gateway_assert_sign without a nonce (it draws one).
        if req["op"] == "gateway_assert_sign" && req.get("nonce").is_none() {
            continue;
        }
        assert_eq!(old, new, "{}", p.display());
        compared += 1;
    }
    assert!(compared >= 250, "only {compared} older requests replayed");
}
