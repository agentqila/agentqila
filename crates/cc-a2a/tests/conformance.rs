//! Contract 1 conformance cases (`tests/conformance/{card,methods,ids,parts,push}/*.json`), shared with the Python and
//! Node runners (Task 3). Each case is `{"name", "request" | "request_text", "expect", …}`: the answer of
//! `cc_a2a::handle` must contain every key of `expect` with the same value (objects compared the same way, recursively;
//! arrays and scalars exactly). Optional checks:
//! - `also`: more `{request | request_text, expect}` pairs of the same rule;
//! - `answer_json`: the answer's `answer` field is JSON text that must contain this object;
//! - `compare`: `{"request", "digest": "same" | "different"}`: the `digest` of this case's answer against another
//!   request's;
//! - `not_contains`: strings the answer text must not contain (refusals never echo input);
//! - `id_kind`: the answer's `id` has the shape of a gateway id of that kind.
//!
//! Every `card_republish` answer's `signing_input` must be the RFC 8785 form of its `card`.
//!
//! The suites: `tests/conformance/card`, `tests/conformance/methods`, `tests/conformance/ids`,
//! `tests/conformance/parts`, `tests/conformance/push` (the gate's own fixtures, `tests/conformance/gate`, run in
//! `tests/gate.rs`).
use cc_a2a::handle;
use cc_a2a::ids::{id_valid, IdKind};
use cc_a2a::json::jcs;
use serde_json::Value;
use std::fs;
use std::path::Path;

const SUITES: [&str; 5] = ["card", "methods", "ids", "parts", "push"];

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w
            .iter()
            .all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        _ => got == want,
    }
}

fn request_text(case: &Value) -> String {
    match (case.get("request"), case.get("request_text")) {
        (Some(r), None) => r.to_string(),
        (None, Some(Value::String(t))) => t.clone(),
        _ => panic!("a case needs exactly one of request / request_text"),
    }
}

fn answer(case: &Value) -> (String, Value) {
    let text = handle(&request_text(case));
    let v: Value = serde_json::from_str(&text).expect("handle answers JSON");
    (text, v)
}

fn check_one(file: &str, case: &Value) {
    let (text, got) = answer(case);
    let want = case.get("expect").expect("expect");
    assert!(contains(&got, want), "{file}: got {got}, want {want}");
    if let Some(Value::String(input)) = got.get("signing_input") {
        assert_eq!(input, &jcs(&got["card"]), "{file}: signing input");
    }
    if let Some(aj) = case.get("answer_json") {
        let a: Value = serde_json::from_str(got["answer"].as_str().expect("answer text"))
            .expect("answer JSON");
        assert!(contains(&a, aj), "{file}: answer {a}, want {aj}");
    }
    if let Some(Value::Array(nc)) = case.get("not_contains") {
        for s in nc {
            let s = s.as_str().expect("string");
            assert!(!text.contains(s), "{file}: answer echoes {s}");
        }
    }
    if let Some(Value::String(kind)) = case.get("id_kind") {
        let kind = if kind == "task" {
            IdKind::Task
        } else {
            IdKind::Context
        };
        assert!(
            id_valid(kind, got["id"].as_str().unwrap_or("")),
            "{file}: id shape {got}"
        );
    }
    if let Some(cmp) = case.get("compare") {
        let other = handle(&cmp["request"].to_string());
        let other: Value = serde_json::from_str(&other).expect("JSON");
        let (a, b) = (&got["digest"], &other["digest"]);
        assert!(
            a.is_string() && b.is_string(),
            "{file}: both must have digests: {got} / {other}"
        );
        match cmp["digest"].as_str() {
            Some("same") => assert_eq!(a, b, "{file}: digests differ"),
            Some("different") => assert_ne!(a, b, "{file}: digests equal"),
            _ => panic!("{file}: compare.digest"),
        }
    }
}

#[test]
fn conformance_cases() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut total = 0;
    for suite in SUITES {
        let mut files: Vec<_> = fs::read_dir(root.join(suite))
            .expect("suite dir")
            .map(|e| e.expect("entry").path())
            .filter(|p| p.extension().is_some_and(|e| e == "json"))
            .collect();
        files.sort();
        assert!(!files.is_empty(), "suite {suite} has no cases");
        for path in files {
            let file = format!("{suite}/{}", path.file_name().unwrap().to_string_lossy());
            let case: Value =
                serde_json::from_str(&fs::read_to_string(&path).expect("read")).expect("case JSON");
            check_one(&file, &case);
            if let Some(Value::Array(also)) = case.get("also") {
                for (i, extra) in also.iter().enumerate() {
                    check_one(&format!("{file} also[{i}]"), extra);
                }
            }
            total += 1;
        }
    }
    assert!(total >= 50, "only {total} cases");
}

/// Hostile input never panics and always answers JSON with `ok`.
#[test]
fn hostile_requests_answer_json() {
    let deep = format!("{}{}", "[".repeat(200), "]".repeat(200));
    let cases = [
        String::new(),
        "null".into(),
        "{}".into(),
        r#"{"v":1}"#.into(),
        r#"{"v":1,"op":"card_snapshot","card":"{\"name\":"}"#.into(),
        r#"{"v":1,"op":"card_snapshot","card":[]}"#.into(),
        format!(r#"{{"v":1,"op":"strip_metadata","value":{deep}}}"#),
        r#"{"v":1,"op":"method_check","message":"\u0000","version":null}"#.into(),
        r#"{"v":1,"op":"parts_classify","parts":[{"raw":"===="}]}"#.into(),
        r#"{"v":1,"op":"push_url","url":"https://é.example.com/","allowed_hosts":[".example.com"]}"#.into(),
        r#"{"v":1,"op":"id_check","caller":{},"items":[]}"#.into(),
        r#"{"v":1,"op":"card_diff","old":null,"new":"x"}"#.into(),
        r#"{"v":1.5,"op":"contract"}"#.into(),
    ];
    for c in cases {
        let v: Value = serde_json::from_str(&handle(&c)).expect("JSON");
        assert!(v.get("ok").is_some_and(Value::is_boolean), "{c}: {v}");
    }
}
