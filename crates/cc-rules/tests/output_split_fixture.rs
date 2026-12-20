//! The shared fixture `python/tests/fixtures/output_split.json`, also checked by Python (`test_output_split_binding.py`).
//! The Node binding has no separate check: it calls the same `split_output_json` / `classify_harness` as these.
use cc_rules::output_split::{classify_harness, split_output_json};
use serde_json::Value;
use std::path::PathBuf;

#[test]
fn output_split_matches_the_shared_fixture() {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/output_split.json");
    let v: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
    for c in v["cases"].as_array().unwrap() {
        let name = c["name"].as_str().unwrap();
        let got = split_output_json(c["family"].as_str().unwrap(), c["usage_json"].as_str().unwrap(), &c["blocks"].to_string()).unwrap();
        let got: Value = serde_json::from_str(&got).unwrap();
        assert_eq!(got, c["expect"], "case {name}");
    }
    for h in v["harness"].as_array().unwrap() {
        assert_eq!(classify_harness(h["ua"].as_str().unwrap()), h["label"], "ua {}", h["ua"]);
    }
}