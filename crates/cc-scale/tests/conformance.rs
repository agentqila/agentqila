//! The conformance cases (`tests/conformance/{window,gauge,freshness,single_use,quota}/*.json`, written by
//! `make_cases.py`), run through `cc_scale::json` — the exact calls the Python and Node bindings make. Each case is
//! `{name, op, in, out}`; the answer must contain every key of `out` with the same value (objects compared the same
//! way, nested; arrays and scalars exactly). Times JSON cannot carry are the strings `"nan"`, `"inf"`, `"-inf"`; a
//! step's `raw` field is sent as that exact text.
use cc_scale::{gauge, json as sj, window, Hit};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

/// The case directories (also named so `scripts/check_parity.py` sees this runner).
const GROUPS: [&str; 5] = [
    "conformance/window",
    "conformance/gauge",
    "conformance/freshness",
    "conformance/single_use",
    "conformance/quota",
];

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w.iter().all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        (Value::Array(g), Value::Array(w)) => g.len() == w.len() && g.iter().zip(w).all(|(a, b)| contains(a, b)),
        (Value::Number(g), Value::Number(w)) => g.as_f64() == w.as_f64(),
        _ => got == want,
    }
}

fn num(v: &Value) -> f64 {
    match v.as_str() {
        Some("nan") => f64::NAN,
        Some("inf") => f64::INFINITY,
        Some("-inf") => f64::NEG_INFINITY,
        _ => v.as_f64().unwrap_or_else(|| panic!("not a number: {v}")),
    }
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v[k].as_str().unwrap_or_else(|| panic!("missing string {k} in {v}"))
}

fn int(v: &Value, k: &str) -> i64 {
    v[k].as_i64().unwrap_or_else(|| panic!("missing integer {k} in {v}"))
}

/// The document a step sends: its `raw` text, else its `field` serialized.
fn doc(step: &Value, field: &str) -> String {
    step["raw"].as_str().map_or_else(|| step[field].to_string(), str::to_string)
}

fn hit_value(h: Hit) -> Value {
    match h {
        Hit::Admit => json!("admit"),
        Hit::Refuse { retry_after } => json!({"retry_after": retry_after}),
    }
}

fn unit(r: Result<(), cc_scale::Error>) -> Value {
    r.map_or_else(|e| json!({"error": e.code()}), |()| json!("ok"))
}

fn text(r: Result<String, cc_scale::Error>) -> Value {
    r.map_or_else(|e| json!({"error": e.code()}), |t| serde_json::from_str(&t).expect("json"))
}

fn repeat(step: &Value, mut f: impl FnMut() -> Hit) -> Value {
    match step["times"].as_u64() {
        None => hit_value(f()),
        Some(n) => {
            let admitted = (0..n).filter(|_| f() == Hit::Admit).count();
            json!({"admitted": admitted, "refused": n as usize - admitted})
        }
    }
}

fn run_window(input: &Value) -> Value {
    let b = window::Book::new();
    let mut out = Vec::new();
    for st in input["steps"].as_array().expect("steps") {
        let r = match s(st, "op") {
            "hit" => repeat(st, || {
                b.hit(s(st, "scope"), s(st, "key"), sj::limit_of(int(st, "limit")), num(&st["now"]))
            }),
            "hit_in" => repeat(st, || {
                b.hit_in(s(st, "scope"), s(st, "group"), s(st, "member"), sj::limit_of(int(st, "limit")), num(&st["now"]))
            }),
            "view" => text(
                b.view(s(st, "scope"), s(st, "key"), sj::limit_of(int(st, "limit")), num(&st["now"]))
                    .map(|v| sj::view_text(&v)),
            ),
            "take" => serde_json::from_str(&sj::window_take_deltas(&b)).expect("json"),
            "restore" => unit(sj::window_restore_deltas(&b, &doc(st, "deltas"))),
            "set_shared" => unit(sj::window_set_shared(&b, &doc(st, "shared"), num(&st["read_at"]))),
            "status" => b.status(num(&st["now"])),
            other => panic!("unknown window step {other}"),
        };
        out.push(r);
    }
    json!({"results": out})
}

fn run_gauge(input: &Value) -> Value {
    let b = gauge::Book::new();
    let mut out = Vec::new();
    for st in input["steps"].as_array().expect("steps") {
        let r = match s(st, "op") {
            "enter" => repeat(st, || {
                let limit = st["limit"].as_i64().map(sj::limit_of);
                b.enter(s(st, "scope"), s(st, "key"), limit, num(&st["now"]))
            }),
            "leave" => json!(b.leave(s(st, "scope"), s(st, "key"))),
            "current" => serde_json::from_str(&sj::gauge_current(&b)).expect("json"),
            "view" => text(
                b.view(s(st, "scope"), s(st, "key"), sj::limit_of(int(st, "limit")), num(&st["now"]))
                    .map(|v| sj::view_text(&v)),
            ),
            "set_shared" => unit(sj::gauge_set_shared(&b, &doc(st, "shared"), num(&st["read_at"]))),
            "status" => b.status(num(&st["now"])),
            other => panic!("unknown gauge step {other}"),
        };
        out.push(r);
    }
    json!({"results": out})
}

fn run(op: &str, i: &Value) -> Value {
    match op {
        "window" => run_window(i),
        "gauge" => run_gauge(i),
        "freshness" => text(sj::freshness(&i.to_string())),
        "single_use" => sj::single_use_decide(i["local_hit"].as_bool().expect("local_hit"), s(i, "shared"))
            .map_or_else(|e| json!({"error": e.code()}), |o| json!({"outcome": o})),
        "single_use_digest" => sj::single_use_digest(s(i, "key"), s(i, "kind"), s(i, "value"))
            .map_or_else(|e| json!({"error": e.code()}), |d| json!({"digest": d})),
        "single_use_derive_key" => sj::single_use_derive_key(s(i, "key"))
            .map_or_else(|e| json!({"error": e.code()}), |k| json!({"key": k})),
        "single_use_fingerprint" => sj::single_use_fingerprint(s(i, "key"))
            .map_or_else(|e| json!({"error": e.code()}), |f| json!({"fp": f})),
        "conversation_digest" => sj::conversation_digest(s(i, "key"), s(i, "workspace"), s(i, "conversation"))
            .map_or_else(|e| json!({"error": e.code()}), |d| json!({"digest": d})),
        "quota_facts" => text(Ok(sj::quota_facts(int(i, "window_total"), int(i, "gauge_total")))),
        "quota_check" => text(sj::quota_check(
            &i["facts"].to_string(),
            &i["limits"].to_string(),
            i["streaming"].as_bool().expect("streaming"),
            num(&i["now"]),
        )),
        other => panic!("unknown op {other}"),
    }
}

#[test]
fn every_conformance_case_holds() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests");
    let mut total = 0;
    let mut failures = Vec::new();
    for group in GROUPS {
        let mut files: Vec<_> = fs::read_dir(root.join(group))
            .expect("case dir")
            .map(|e| e.expect("entry").path())
            .filter(|p| p.extension().is_some_and(|x| x == "json"))
            .collect();
        files.sort();
        assert!(!files.is_empty(), "no {group} cases");
        for f in files {
            let case: Value = serde_json::from_str(&fs::read_to_string(&f).expect("read")).expect("json");
            let got = run(s(&case, "op"), &case["in"]);
            if !contains(&got, &case["out"]) {
                failures.push(format!("{}: {}\n  want {}\n  got  {got}", f.display(), case["name"], case["out"]));
            }
            total += 1;
        }
    }
    assert!(total >= 60, "only {total} conformance cases");
    assert!(failures.is_empty(), "{} failure(s)\n{}", failures.len(), failures.join("\n"));
}
