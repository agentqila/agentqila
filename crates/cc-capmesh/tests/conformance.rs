//! Replays every vendored CapMesh golden vector (`tests/golden/*.json`, `{name, request, reply}`) through
//! `cc_capmesh::handle` and requires the identical reply. Provenance: `tests/golden/VENDORED.json`.
use serde_json::Value;
use std::path::PathBuf;

fn dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/golden")
}

#[test]
fn header_records_the_contract() {
    let h: Value = serde_json::from_str(&std::fs::read_to_string(dir().join("VENDORED.json")).unwrap()).unwrap();
    assert_eq!(h["contract"].as_u64(), Some(u64::from(cc_capmesh::CONTRACT)));
    assert_eq!(h["capmesh_commit"].as_str().map(str::len), Some(40));
    assert!(h["note"].as_str().unwrap().starts_with("VENDORED FROM"));
}

#[test]
fn every_golden_vector_replays() {
    let h: Value = serde_json::from_str(&std::fs::read_to_string(dir().join("VENDORED.json")).unwrap()).unwrap();
    let mut n = 0;
    for f in h["files"].as_array().unwrap() {
        let path = dir().join(f.as_str().unwrap());
        let doc: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        for case in doc["cases"].as_array().unwrap() {
            let got: Value = serde_json::from_str(&cc_capmesh::handle(&case["request"].to_string())).unwrap();
            assert_eq!(got, case["reply"], "{} / {}", path.display(), case["name"]);
            n += 1;
        }
    }
    assert_eq!(n, 37, "every vendored vector replayed");
}
