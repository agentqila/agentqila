//! The shared four-argument `decide` fixtures (`fixtures/decide/*.json` at the repository root): each case's request
//! goes through `decide::handle` and must contain every key of `expect` (arrays and scalars compared exactly). The
//! Python binding (python/tests/test_decide_fixtures.py) and the Node binding (sdk/nodejs/test/decide-fixtures.test.js)
//! replay the same files and must give the same answers; they carry the JSON, the core decides.
use cc_catalog::decide::handle;
use serde_json::Value;
use std::fs;
use std::path::Path;

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w.iter().all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        _ => got == want,
    }
}

#[test]
fn every_decide_fixture_holds() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../fixtures/decide");
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    assert!(files.len() >= 5, "fixture files missing");
    let mut cases = 0;
    for f in files {
        let file: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        for case in file["cases"].as_array().unwrap() {
            let got: Value = serde_json::from_str(&handle(&case["request"].to_string())).unwrap();
            assert!(contains(&got, &case["expect"]), "{}: {} got {got}", f.display(), case["name"]);
            cases += 1;
        }
    }
    assert!(cases >= 90, "only {cases} cases");
}
