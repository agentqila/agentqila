//! Provider profile conformance: the shared fixture (`python/tests/fixtures/provider_profiles.json`) that Python and
//! Node run through their bindings runs here on the Rust registry directly.
use cc_policy::providers::{Detect, Registry};
use serde_json::Value;
use std::path::PathBuf;

fn fixture() -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/provider_profiles.json");
    serde_json::from_str(&std::fs::read_to_string(p).expect("fixture")).expect("fixture is JSON")
}

fn describe(r: &Registry, target: &str) -> (&'static str, Option<String>) {
    match r.detect(target) {
        Detect::Profile(p) => ("profile", Some(p.id.clone())),
        Detect::Disabled(p) => ("disabled", Some(p.id.clone())),
        Detect::Local => ("local", None),
        Detect::Unknown => ("unknown", None),
        Detect::Invalid => ("invalid", None),
    }
}

#[test]
fn host_detection_matches_the_fixture() {
    let f = fixture();
    let r = Registry::builtin();
    let cases = f["detect"].as_array().unwrap();
    assert!(cases.len() >= 20);
    for c in cases {
        let t = c["target"].as_str().unwrap();
        let (status, profile) = describe(&r, t);
        assert_eq!(status, c["status"].as_str().unwrap(), "{t}");
        if let Some(want) = c["profile"].as_str() {
            assert_eq!(profile.as_deref(), Some(want), "{t}");
        }
        if let (Some(want), Detect::Profile(p)) = (c["wire_api"].as_str(), r.detect(t)) {
            assert_eq!(p.wire_api(), want, "{t}");
        }
    }
}

#[test]
fn operator_tables_match_the_fixture() {
    let f = fixture();
    for c in f["load"].as_array().unwrap() {
        let name = c["name"].as_str().unwrap();
        let base = Registry::builtin();
        let text = c["text"].to_string();
        match base.with_operator(&text) {
            Ok((r, a)) => {
                assert!(c["ok"].as_bool().unwrap(), "{name}: accepted but should be refused");
                let ids = |v: &Value| v.as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect::<Vec<_>>();
                assert_eq!(a.added, ids(&c["added"]), "{name}");
                assert_eq!(a.overridden, ids(&c["overridden"]), "{name}");
                if let Some(d) = c.get("then_detect") {
                    let (status, profile) = describe(&r, d["target"].as_str().unwrap());
                    assert_eq!(status, d["status"].as_str().unwrap(), "{name}");
                    assert_eq!(profile.as_deref(), d["profile"].as_str(), "{name}");
                }
            }
            Err(a) => {
                assert!(!c["ok"].as_bool().unwrap(), "{name}: refused {:?}", a.issues);
                let got: Vec<&str> = a.issues.iter().map(|i| i.code).collect();
                for want in c["codes"].as_array().unwrap() {
                    assert!(got.contains(&want.as_str().unwrap()), "{name}: {got:?}");
                }
            }
        }
    }
}
