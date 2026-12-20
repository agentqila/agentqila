//! The conformance cases (tests/conformance/*.json) through JsonEngine. The same files run against the Python,
//! Node and WASM bindings (python/tests/test_rules_conformance.py, tests/conformance/run.mjs).
use cc_rules::host::JsonEngine;
use serde_json::Value;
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
        .map(|p| {
            let name = p.file_name().unwrap().to_string_lossy().into_owned();
            (name, serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap())
        })
        .collect()
}

/// The matcher every runner implements identically (see the case format in the plan / Task 6).
fn check(want: &Value, got: &Value, path: &str, errs: &mut Vec<String>) {
    let mut fail = |why: String| errs.push(format!("{path}: {why}"));
    if let Some(o) = want.as_object() {
        if let Some(p) = o.get("$prefix") {
            let p = p.as_str().unwrap_or("");
            if !got.as_str().is_some_and(|g| g.starts_with(p)) {
                fail(format!("want a string starting with {p:?}, got {got}"));
            }
            return;
        }
        if let Some(n) = o.get("$gt").and_then(Value::as_f64) {
            if !got.as_f64().is_some_and(|g| g > n) {
                fail(format!("want > {n}, got {got}"));
            }
            return;
        }
        if let Some(n) = o.get("$gte").and_then(Value::as_f64) {
            if !got.as_f64().is_some_and(|g| g >= n) {
                fail(format!("want >= {n}, got {got}"));
            }
            return;
        }
        if let Some(m) = o.get("$contains") {
            let hit = got.as_array().is_some_and(|a| {
                a.iter().any(|g| {
                    let mut e = Vec::new();
                    check(m, g, path, &mut e);
                    e.is_empty()
                })
            });
            if !hit {
                fail(format!("no element matches {m}; got {got}"));
            }
            return;
        }
        if o.contains_key("$absent") {
            if !got.is_null() {
                fail(format!("want absent, got {got}"));
            }
            return;
        }
        let Some(g) = got.as_object() else {
            fail(format!("want an object, got {got}"));
            return;
        };
        for (k, w) in o {
            check(w, g.get(k).unwrap_or(&Value::Null), &format!("{path}.{k}"), errs);
        }
        return;
    }
    if let Some(a) = want.as_array() {
        match got.as_array() {
            Some(g) if g.len() == a.len() => {
                for (i, (w, x)) in a.iter().zip(g).enumerate() {
                    check(w, x, &format!("{path}[{i}]"), errs);
                }
            }
            _ => fail(format!("want {want}, got {got}")),
        }
        return;
    }
    if let (Some(w), Some(g)) = (want.as_f64(), got.as_f64()) {
        if (w - g).abs() > 1e-9 * w.abs().max(1.0) {
            fail(format!("want {w}, got {g}"));
        }
        return;
    }
    if want != got {
        fail(format!("want {want}, got {got}"));
    }
}

fn s<'a>(a: &'a Value, k: &str) -> &'a str {
    a.get(k).and_then(Value::as_str).unwrap_or("")
}

fn run(file: &str, case: &Value) -> Vec<String> {
    let e = JsonEngine::new(10_000);
    if let Some(p) = case.get("prices") {
        e.set_prices(&p.to_string()).unwrap();
    }
    e.load_rules(&case["rules"].to_string()).unwrap();
    let mut errs = Vec::new();
    for (i, step) in case["steps"].as_array().unwrap().iter().enumerate() {
        let call = step["call"].as_str().unwrap();
        let a = &step["args"];
        let now = a.get("now").and_then(Value::as_f64).unwrap_or(0.0);
        let got: Result<String, String> = match call {
            "before_request" => e.before_request(&a["ctx"].to_string(), &a["body"].to_string()),
            "after_response" => e.after_response(&a.to_string()),
            "tool_call" => e.tool_call(s(a, "run_id"), s(a, "tool_use_id"), s(a, "name"), &a["input"].to_string(), now),
            "tool_result" => e.tool_result(s(a, "run_id"), s(a, "tool_use_id"), a["is_error"].as_bool().unwrap_or(false), now),
            "tick" => e.tick(now),
            "set_stops" => e.set_stops(&a["ids"].to_string()).map(|_| "null".into()),
            "load_rules" => e.load_rules(&a["rules"].to_string()),
            "slot_wait" => {
                let root = if s(a, "root_run_id").is_empty() { s(a, "run_id") } else { s(a, "root_run_id") };
                e.slot_wait(s(a, "run_id"), root, s(a, "request_id"), now)
            }
            "request_done" => {
                let root = if s(a, "root_run_id").is_empty() { s(a, "run_id") } else { s(a, "root_run_id") };
                e.request_done(s(a, "run_id"), root, s(a, "request_id"));
                Ok("null".into())
            }
            other => panic!("{file}: unknown call {other}"),
        };
        let at = format!("{file} step {} ({call})", i + 1);
        match (got, step.get("expect_error").and_then(Value::as_bool).unwrap_or(false)) {
            (Ok(_), true) => errs.push(format!("{at}: expected an error")),
            (Err(_), true) => {}
            (Err(msg), false) => errs.push(format!("{at}: {msg}")),
            (Ok(text), false) => {
                if let Some(want) = step.get("expect") {
                    let v: Value = serde_json::from_str(&text).unwrap();
                    check(want, &v, &at, &mut errs);
                }
            }
        }
    }
    errs
}

#[test]
fn conformance_cases_pass_on_the_rust_engine() {
    let all = cases();
    assert!(all.len() >= 10, "conformance cases missing");
    let errs: Vec<String> = all.iter().flat_map(|(f, c)| run(f, c)).collect();
    assert!(errs.is_empty(), "{}", errs.join("\n"));
}

#[test]
fn the_matcher_rejects_what_it_should() {
    let j = |s: &str| -> Value { serde_json::from_str(s).unwrap() };
    let bad = |w: &str, g: &str| {
        let mut e = Vec::new();
        check(&j(w), &j(g), "$", &mut e);
        !e.is_empty()
    };
    assert!(bad(r#"{"a": 1}"#, r#"{"a": 2}"#));
    assert!(bad(r#"[1]"#, r#"[1, 2]"#));
    assert!(bad(r#"{"$contains": {"x": 1}}"#, r#"[{"x": 2}]"#));
    assert!(bad(r#"{"$prefix": "ab"}"#, r#""b""#));
    assert!(bad(r#"{"$gt": 0}"#, r#"0"#));
    assert!(bad(r#"{"$absent": true}"#, r#"1"#));
    assert!(!bad(r#"{"a": null}"#, r#"{}"#));
}
