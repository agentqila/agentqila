//! Capabilities conformance: the shared fixture (`python/tests/fixtures/capabilities.json`) that Python and Node run
//! through their bindings runs here on the Rust evaluator directly.
use cc_policy::capabilities::evaluate_json;
use serde_json::Value;
use std::path::PathBuf;

fn fixture() -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/capabilities.json");
    serde_json::from_str(&std::fs::read_to_string(p).expect("fixture")).expect("fixture is JSON")
}

#[test]
fn decisions_match_the_fixture() {
    let f = fixture();
    let cases = f["decide"].as_array().unwrap();
    assert!(cases.len() >= 10);
    for c in cases {
        let name = c["name"].as_str().unwrap();
        let expect = c["expect"].as_object().unwrap();
        let ids: Vec<&String> = expect.keys().collect();
        let out: Value = serde_json::from_str(&evaluate_json(&c["levels"].to_string(), &serde_json::to_string(&ids).unwrap())).unwrap();
        assert_eq!(out["ok"], true, "{name}: {out}");
        for (id, want) in expect {
            let d = &out["decisions"][id];
            let want = want.as_array().unwrap();
            assert_eq!(d["enabled"], want[0], "{name} {id}");
            assert_eq!(d["level"], want[1], "{name} {id}");
            assert_eq!(d["rule"], want[2], "{name} {id}");
        }
    }
}

#[test]
fn refusals_match_the_fixture() {
    let f = fixture();
    let cases = f["refuse"].as_array().unwrap();
    assert!(cases.len() >= 100, "every control is tried");
    for c in cases {
        let name = c["name"].as_str().unwrap();
        let out: Value = serde_json::from_str(&evaluate_json(&c["levels"].to_string(), "[]")).unwrap();
        assert_eq!(out["ok"], false, "{name}: accepted but must be refused");
        let got: Vec<&str> = out["audit"]["issues"].as_array().unwrap().iter().map(|i| i["code"].as_str().unwrap()).collect();
        for want in c["codes"].as_array().unwrap() {
            assert!(got.contains(&want.as_str().unwrap()), "{name}: {got:?}");
        }
        // content-free: no pattern text in the audit
        let text = out["audit"].to_string();
        assert!(!text.contains("control:") && !text.contains("provider:"), "{name}: {text}");
    }
}
