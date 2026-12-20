//! The gate fixtures (`tests/conformance/gate/*.json`), shared with the Python and Node runners: each runs its steps
//! on one [`A2aGate`] built from `state` with the test id source `seed` (or must be refused with `new_error`).
//!
//! Fixture: `{"name", "state", "seed", "new_error"?, "steps": [{"call", "args", "expect", "lacks"?}]}`. `call` is a
//! gate method (`prepare`, `decide`, `apply_packages`, `list_tasks`, `push_config`, `extended_card`, `server`,
//! `event`, `finish`); each of `args` is sent as given when it is a string, else as its JSON text, after every
//! `{"$var": name}` in it is replaced by the value bound to `name`. Before matching, the answer's JSON-text members
//! (`message`, `answer`, `data`, each of `before` and `events`) are decoded. `expect` matches as the MCP gate's
//! matcher (objects match the keys they name, arrays element by element and length, `{"$absent": true}` a missing or
//! null value) plus `{"$var": name}`: the first occurrence binds the value, later ones must equal it. No string of
//! `lacks` may appear in the raw answer.
use cc_a2a::A2aGate;
use serde_json::Value;
use std::collections::HashMap;
use std::path::{Path, PathBuf};

const MIN_CASES: usize = 60;

fn check(
    want: &Value,
    got: &Value,
    path: &str,
    vars: &mut HashMap<String, Value>,
    errs: &mut Vec<String>,
) {
    if let Some(o) = want.as_object() {
        if o.contains_key("$absent") {
            if !got.is_null() {
                errs.push(format!("{path}: want absent, got {got}"));
            }
            return;
        }
        if let Some(Value::String(name)) = o.get("$var") {
            match vars.get(name) {
                Some(v) if v != got => errs.push(format!("{path}: ${name} is {v}, got {got}")),
                Some(_) => {}
                None if got.is_null() => errs.push(format!("{path}: ${name} cannot bind null")),
                None => {
                    vars.insert(name.clone(), got.clone());
                }
            }
            return;
        }
        let Some(g) = got.as_object() else {
            errs.push(format!("{path}: want an object, got {got}"));
            return;
        };
        for (k, w) in o {
            check(
                w,
                g.get(k).unwrap_or(&Value::Null),
                &format!("{path}.{k}"),
                vars,
                errs,
            );
        }
        return;
    }
    if let Some(a) = want.as_array() {
        match got.as_array() {
            Some(g) if g.len() == a.len() => {
                for (i, (w, x)) in a.iter().zip(g).enumerate() {
                    check(w, x, &format!("{path}[{i}]"), vars, errs);
                }
            }
            _ => errs.push(format!("{path}: want {want}, got {got}")),
        }
        return;
    }
    if want != got {
        errs.push(format!("{path}: want {want}, got {got}"));
    }
}

fn substitute(v: &Value, vars: &HashMap<String, Value>) -> Value {
    match v {
        Value::Object(o) => {
            if let (1, Some(Value::String(name))) = (o.len(), o.get("$var")) {
                return vars
                    .get(name)
                    .cloned()
                    .unwrap_or_else(|| panic!("unbound ${name}"));
            }
            Value::Object(
                o.iter()
                    .map(|(k, x)| (k.clone(), substitute(x, vars)))
                    .collect(),
            )
        }
        Value::Array(a) => Value::Array(a.iter().map(|x| substitute(x, vars)).collect()),
        other => other.clone(),
    }
}

fn text(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn decoded(raw: &str) -> Value {
    let mut v: Value = serde_json::from_str(raw).expect("answers are JSON");
    for k in ["message", "answer", "data"] {
        if let Some(s) = v.get(k).and_then(Value::as_str) {
            v[k] = serde_json::from_str(s).expect("JSON text member");
        }
    }
    for k in ["before", "events"] {
        if let Some(Value::Array(a)) = v.get(k).cloned() {
            v[k] = Value::Array(
                a.iter()
                    .map(|s| serde_json::from_str(s.as_str().expect("text")).expect("JSON"))
                    .collect(),
            );
        }
    }
    v
}

fn call(g: &mut A2aGate, name: &str, a: &[String]) -> String {
    let arg = |i: usize| {
        a.get(i)
            .map(String::as_str)
            .unwrap_or_else(|| panic!("{name}: argument {i}"))
    };
    match name {
        "prepare" => g.prepare(arg(0), arg(1)),
        "decide" => g.decide(arg(0), arg(1)),
        "apply_packages" => g.apply_packages(arg(0)),
        "list_tasks" => g.list_tasks(arg(0)),
        "push_config" => g.push_config(arg(0)),
        "extended_card" => g.extended_card(arg(0), arg(1)),
        "server" => g.server(arg(0)),
        "event" => g.event(arg(0)),
        "finish" => g.finish(),
        other => panic!("unknown call {other}"),
    }
}

fn fixtures() -> Vec<PathBuf> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/gate");
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .expect("gate fixtures")
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    files.sort();
    files
}

fn run(case: &Value, at: &str) -> Vec<String> {
    let seed = case["seed"].as_u64().unwrap_or(1);
    let made = A2aGate::seeded(&text(&case["state"]), seed, cc_a2a::gate::TEST_IDS_TOKEN);
    if let Some(code) = case.get("new_error").and_then(Value::as_str) {
        return match made {
            Err(e) if e == code => vec![],
            Err(e) => vec![format!("{at}: new: want {code}, got {e}")],
            Ok(_) => vec![format!("{at}: new: want {code}, got a gate")],
        };
    }
    let mut g = match made {
        Ok(g) => g,
        Err(e) => return vec![format!("{at}: new refused the state: {e}")],
    };
    let mut errs = Vec::new();
    let mut vars = HashMap::new();
    for (i, step) in case["steps"].as_array().expect("steps").iter().enumerate() {
        let name = step["call"].as_str().expect("call");
        let args: Vec<String> = step
            .get("args")
            .and_then(Value::as_array)
            .map(|a| a.iter().map(|x| text(&substitute(x, &vars))).collect())
            .unwrap_or_default();
        let raw = call(&mut g, name, &args);
        let where_ = format!("{at} step {i} ({name})");
        for l in step
            .get("lacks")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            let l = l.as_str().expect("lacks string");
            if raw.contains(l) {
                errs.push(format!("{where_}: answer contains {l:?}"));
            }
        }
        check(
            &step["expect"],
            &decoded(&raw),
            &where_,
            &mut vars,
            &mut errs,
        );
    }
    errs
}

#[test]
fn gate_fixtures() {
    let files = fixtures();
    assert!(
        files.len() >= MIN_CASES,
        "only {} gate fixtures",
        files.len()
    );
    let mut errs = Vec::new();
    for f in &files {
        let case: Value =
            serde_json::from_str(&std::fs::read_to_string(f).unwrap()).expect("fixture JSON");
        errs.extend(run(&case, &f.file_name().unwrap().to_string_lossy()));
    }
    assert!(
        errs.is_empty(),
        "{} failure(s):\n{}",
        errs.len(),
        errs.join("\n")
    );
}
