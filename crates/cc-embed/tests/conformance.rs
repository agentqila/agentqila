//! The shared conformance cases (`tests/conformance/bundle`, `tests/conformance/ingest`, `tests/conformance/lease`,
//! `tests/conformance/tool_execute` and `tests/conformance/conversation`, `*.json`, written by `make_cases.py`
//! independently of this crate): `{name, why, op, in, out, exact, absent?}`. The request is `{"v": 1, "op": op, ...in}`;
//! the answer must equal `out` when `exact`, else contain it (objects key by key, arrays and scalars exactly); no string
//! of `absent` may appear in the answer's text (case-insensitive). The Python and Node bindings replay the same files.
use cc_embed::api::handle;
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

fn replay(sub: &str, min: usize) {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance").join(sub);
    let mut files: Vec<_> = fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    assert!(files.len() >= min, "{sub}: conformance cases missing");
    let mut failures = Vec::new();
    for f in files {
        let case: Value = serde_json::from_str(&fs::read_to_string(&f).unwrap()).unwrap();
        let mut req = serde_json::json!({"v": 1, "op": case["op"]});
        for (k, v) in case["in"].as_object().unwrap() {
            req[k] = v.clone();
        }
        let text = handle(&req.to_string());
        let got: Value = serde_json::from_str(&text).unwrap();
        let want = &case["out"];
        let ok = if case["exact"] == Value::Bool(true) { &got == want } else { contains(&got, want) };
        let lower = text.to_lowercase();
        let leaked: Vec<&str> = case["absent"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .filter(|s| lower.contains(&s.to_lowercase()))
            .collect();
        if !ok || !leaked.is_empty() {
            failures.push(format!(
                "{}: {}\n  want {want}\n  got  {got}\n  leaked {leaked:?}",
                f.display(),
                case["name"]
            ));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
fn every_bundle_case_holds() {
    replay("bundle", 40);
}

#[test]
fn every_ingest_case_holds() {
    replay("ingest", 20);
}

#[test]
fn every_lease_case_holds() {
    replay("lease", 20);
}

#[test]
fn every_tool_execute_case_holds() {
    replay("tool_execute", 30);
}

#[test]
fn every_conversation_case_holds() {
    replay("conversation", 10);
}
