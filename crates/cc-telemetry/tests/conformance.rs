//! The conformance cases (tests/conformance/*.json) through the Rust API. The same files run against the Python
//! binding (python/tests/test_telemetry_conformance.py) and the Node binding
//! (sdk/nodejs/test/telemetry-conformance.test.js).
use cc_telemetry::catalog::{Catalog, Facts};
use cc_telemetry::classify::{classify, command_class, default_patterns};
use cc_telemetry::guard::{bounded_tool, model_name, ExportGuard};
use cc_telemetry::safety::allow_entry;
use serde_json::{json, Value};
use std::path::PathBuf;

fn cases() -> Vec<(String, Value)> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("conformance");
    let mut paths: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|p| (p.file_name().unwrap().to_string_lossy().into_owned(), serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap()))
        .collect()
}

fn pairs(case: &Value, key: &str) -> Vec<Vec<Value>> {
    case.get(key).and_then(Value::as_array).map(|a| a.iter().map(|p| p.as_array().unwrap().clone()).collect()).unwrap_or_default()
}

fn s(v: &Value) -> &str {
    v.as_str().unwrap()
}

#[test]
fn every_case_passes() {
    let all = cases();
    assert!(all.len() >= 2);
    for (name, case) in all {
        if let Some(steps) = case.get("filter").and_then(Value::as_array) {
            let facts: Facts = serde_json::from_value(case["facts"].clone()).unwrap();
            let key: Option<Vec<u8>> = case["key_hex"]
                .as_str()
                .map(|h| (0..h.len()).step_by(2).map(|i| u8::from_str_radix(&h[i..i + 2], 16).unwrap()).collect());
            let g = ExportGuard::new(Catalog::new(&facts), s(&case["level"]), key);
            for (i, st) in steps.iter().enumerate() {
                let out = g.filter(s(&st["signal"]), st["in"].as_object().unwrap());
                assert_eq!(Value::Object(out), st["out"], "{name} filter[{i}]");
                let dropped: Vec<Value> = g.take_dropped().into_iter().map(|(a, b, c, n)| json!([a, b, c, n])).collect();
                assert_eq!(Value::Array(dropped), st["dropped"], "{name} filter[{i}] dropped");
            }
        }
        for p in pairs(&case, "model_name") {
            assert_eq!(model_name(s(&p[0])), s(&p[1]), "{name} model {p:?}");
        }
        for p in pairs(&case, "bounded_tool") {
            assert_eq!(bounded_tool(s(&p[0])), s(&p[1]), "{name} tool {p:?}");
        }
        for p in pairs(&case, "command_class") {
            assert_eq!(command_class(s(&p[0])), s(&p[1]), "{name} class {p:?}");
        }
        for p in pairs(&case, "allow_entry") {
            assert_eq!(allow_entry(s(&p[0]), s(&p[1])).map(Value::from).unwrap_or(Value::Null), p[2], "{name} allow {p:?}");
        }
        for (i, c) in case.get("classify").and_then(Value::as_array).cloned().unwrap_or_default().iter().enumerate() {
            let body = &c["body"];
            let got = classify(&body, s(&c["client"]), s(&c["version"]), default_patterns(), false);
            let got = json!({"unclassified_errors": got.unclassified_errors, "interrupted": got.interrupted, "decisions": got.decisions});
            assert_eq!(got, c["want"], "{name} classify[{i}]");
        }
    }
}
