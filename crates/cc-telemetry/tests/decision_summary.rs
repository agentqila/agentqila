//! The decision-summary fixtures (tests/decision_summary/*.json). The same files run against the Python binding
//! (python/tests/test_gateway_core.py) and the Node binding (sdk/nodejs/test/gateway-conformance.test.js).
//! `steps_*.json` are the step-normaliser cases (`decision_steps`: the proxy's identity and trace steps -> the summary
//! input), their `out` generated from the Python normaliser before it moved here; the others are summary cases.
//! Run: `CC_REGEN=1 cargo test -p cc-telemetry --test decision_summary` rewrites the `out` fields of the summary
//! cases and the `summary` fields of the step cases (review the diff).
use cc_telemetry::decision::{decision_steps, decision_summary};
use serde_json::Value;
use std::path::PathBuf;

/// The fixture files, sorted: the step cases (`steps_*`) or the summary cases.
fn fixtures(steps: bool) -> Vec<PathBuf> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("decision_summary");
    let mut paths: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .filter(|p| p.file_name().unwrap().to_string_lossy().starts_with("steps_") == steps)
        .collect();
    paths.sort();
    paths
}

#[test]
fn every_decision_summary_case_holds() {
    let paths = fixtures(false);
    let regen = std::env::var("CC_REGEN").is_ok();
    let mut base: Option<String> = None;
    for p in paths {
        let mut case: Value = serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap();
        let mut outs = vec![];
        for run in case["runs"].as_array_mut().unwrap() {
            let input = match run.get("raw") {
                Some(r) => r.as_str().unwrap().to_string(),
                None => run["steps"].to_string(),
            };
            let got = decision_summary(&input);
            if let Some(code) = run.get("error") {
                assert_eq!(got, Err(code.as_str().unwrap().to_string()), "{p:?}");
                continue;
            }
            let got = got.unwrap();
            if regen {
                run["out"] = Value::String(got.clone());
            }
            assert_eq!(got, run["out"].as_str().unwrap(), "{p:?}");
            outs.push(got);
        }
        if regen {
            std::fs::write(&p, serde_json::to_string_pretty(&case).unwrap() + "\n").unwrap();
        }
        if case.get("same").is_some() {
            assert!(outs.windows(2).all(|w| w[0] == w[1]), "{p:?} must be identical");
        }
        if case.get("base").is_some() {
            base = Some(outs[0].clone());
        }
        if case.get("differs").is_some() {
            assert_ne!(Some(&outs[0]), base.as_ref(), "{p:?} must differ from the base");
        }
    }
    assert!(base.is_some());
}

#[test]
fn every_decision_steps_case_holds() {
    let paths = fixtures(true);
    assert!(paths.len() >= 6, "{paths:?}");
    let regen = std::env::var("CC_REGEN").is_ok();
    for p in paths {
        let mut case: Value = serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap();
        assert_eq!(case["op"], "decision_steps", "{p:?}");
        for c in case["cases"].as_array_mut().unwrap() {
            let name = c["name"].as_str().unwrap().to_string();
            let got = decision_steps(&c["identity"].to_string(), &c["steps"].to_string());
            if let Some(code) = c.get("error") {
                assert_eq!(got, Err(code.as_str().unwrap().to_string()), "{p:?} {name}");
                continue;
            }
            let got: Value = serde_json::from_str(&got.unwrap_or_else(|e| panic!("{p:?} {name}: {e}"))).unwrap();
            assert_eq!(got, c["out"], "{p:?} {name}");
            let summary = decision_summary(&got.to_string()).ok();
            if regen {
                c["summary"] = summary.clone().map_or(Value::Null, Value::String);
            }
            assert_eq!(summary.as_deref(), c["summary"].as_str(), "{p:?} {name}");
        }
        if regen {
            std::fs::write(&p, serde_json::to_string_pretty(&case).unwrap() + "
").unwrap();
        }
    }
}
