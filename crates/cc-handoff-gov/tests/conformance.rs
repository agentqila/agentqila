//! The conformance cases (tests/conformance/*.json) through the Rust API. The same files run against the Python
//! binding (python/tests/test_handoff_gov_conformance.py) and the Node binding
//! (sdk/nodejs/test/handoff-gov-conformance.test.js).
//!
//! A case has `config` (a `GovernorConfig`), `key_hex` (the 32-byte project key), `policy` (null = the shipped
//! default) and `steps`, each one of:
//! - `seal`: a draft (items may be `{"$item": name, "pointer": "/json/pointer"}`), `now`, `as`, or `error` (the
//!   expected `SealError` code);
//! - `modify`: a stored value, `set` {pointer: value}, `as` (a host or attacker editing JSON);
//! - `import`: a stored package name or `{"raw": json}`, `recipient`, `now`, optional `as` (stores the released
//!   items), `expect`: `verdict`, `verified`, `reasons` (codes in order), `rules` (`rule_id@version` in order),
//!   `released_contains`, `released_excludes`, `record_excludes`, `label_present`;
//! - `compress`: an `$item` reference, `level`, `as`.
use cc_handoff_gov::*;
use serde_json::{json, Value};
use std::collections::HashMap;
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
        .map(|p| (p.file_name().unwrap().to_string_lossy().into_owned(), serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap()))
        .collect()
}

fn key(hex: &str) -> [u8; 32] {
    let mut k = [0u8; 32];
    for (i, b) in k.iter_mut().enumerate() {
        *b = u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).unwrap();
    }
    k
}

fn deref(vars: &HashMap<String, Value>, r: &Value) -> Value {
    let base = &vars[r["$item"].as_str().unwrap()];
    match r.get("pointer").and_then(Value::as_str) {
        Some(p) => base.pointer(p).unwrap().clone(),
        None => base.clone(),
    }
}

fn strs(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().map(|s| s.as_str().unwrap().to_string()).collect()).unwrap_or_default()
}

fn run(name: &str, case: &Value) {
    let cfg: GovernorConfig = serde_json::from_value(case["config"].clone()).unwrap();
    let policy = match &case["policy"] {
        Value::Null => HandoffPolicy::default_policy(),
        p => HandoffPolicy::load(&p.to_string()).unwrap(),
    };
    let g = Governor::new(cfg, &key(case["key_hex"].as_str().unwrap()), None, policy, [7u8; 16]).unwrap();
    let mut vars: HashMap<String, Value> = HashMap::new();
    // Every content string the case seals; no decision record may ever contain one (records are content-free).
    let mut sealed: Vec<String> = Vec::new();
    for (i, step) in case["steps"].as_array().unwrap().iter().enumerate() {
        let at = format!("{name} step {i}");
        let now = step["now"].as_u64().unwrap_or(0);
        if let Some(draft) = step.get("seal") {
            let mut draft = draft.clone();
            let items: Vec<Value> = draft["items"]
                .as_array()
                .unwrap()
                .iter()
                .map(|it| if it.get("$item").is_some() { deref(&vars, it) } else { it.clone() })
                .collect();
            for it in &items {
                if let Some(c) = it.get("content").and_then(Value::as_str) {
                    sealed.push(c.to_string());
                }
            }
            draft["items"] = Value::Array(items);
            let draft: PackageDraft = serde_json::from_value(draft).unwrap();
            match (g.seal(draft, now), step.get("error")) {
                (Ok(p), None) => {
                    vars.insert(step["as"].as_str().unwrap().into(), serde_json::to_value(p).unwrap());
                }
                (Err(e), Some(want)) => assert_eq!(e.code(), want.as_str().unwrap(), "{at}"),
                (Ok(_), Some(want)) => panic!("{at}: sealed, expected {want}"),
                (Err(e), None) => panic!("{at}: seal failed: {e}"),
            }
        } else if let Some(src) = step.get("modify") {
            let mut v = vars[src.as_str().unwrap()].clone();
            for (ptr, val) in step["set"].as_object().unwrap() {
                *v.pointer_mut(ptr).unwrap() = val.clone();
            }
            vars.insert(step["as"].as_str().unwrap().into(), v);
        } else if let Some(src) = step.get("import") {
            let package = match src {
                Value::String(n) => vars[n].to_string(),
                other => other["raw"].to_string(),
            };
            let d = g.import(&package, step["recipient"].as_str().unwrap(), now);
            let e = &step["expect"];
            assert_eq!(json!(d.verdict), e["verdict"], "{at} verdict");
            assert_eq!(d.verdict, d.record.verdict, "{at}");
            if let Some(v) = e.get("verified") {
                assert_eq!(json!(d.record.verified), *v, "{at} verified");
            }
            let codes: Vec<String> = d.record.reasons.iter().map(|r| r.code.clone()).collect();
            assert_eq!(codes, strs(&e["reasons"]), "{at} reasons");
            if let Some(rules) = e.get("rules") {
                let got: Vec<String> = d.record.reasons.iter().map(|r| format!("{}@{}", r.rule_id, r.rule_version)).collect();
                assert_eq!(got, strs(rules), "{at} rules");
            }
            let released: String = d.items.iter().map(|it| it.content.as_str()).collect::<Vec<_>>().join("\n");
            for s in strs(&e["released_contains"]) {
                assert!(released.contains(&s), "{at}: released lacks {s:?}");
            }
            for s in strs(&e["released_excludes"]) {
                assert!(!released.contains(&s), "{at}: released holds {s:?}");
            }
            let record = serde_json::to_string(&d.record).unwrap();
            for s in strs(&e["record_excludes"]) {
                assert!(!record.contains(&s), "{at}: record holds {s:?}");
            }
            for c in &sealed {
                assert!(!record.contains(c.as_str()), "{at}: record holds sealed content {c:?}");
            }
            if let Some(l) = e.get("label_present").and_then(Value::as_str) {
                assert!(d.record.items.iter().any(|o| o.labels.iter().any(|x| x == l)), "{at}: label {l} missing");
            }
            if d.verdict == Verdict::Block {
                assert!(d.items.is_empty() && d.vault_entries.is_empty(), "{at}: a block releases nothing");
            }
            if let Some(name) = step.get("as").and_then(Value::as_str) {
                vars.insert(name.into(), serde_json::to_value(&d.items).unwrap());
            }
        } else if let Some(r) = step.get("compress") {
            let item: Item = serde_json::from_value(deref(&vars, r)).unwrap();
            let c = compress_item(&item, step["level"].as_str().unwrap()).unwrap();
            vars.insert(step["as"].as_str().unwrap().into(), serde_json::to_value(c).unwrap());
        } else {
            panic!("{at}: unknown step");
        }
    }
}

#[test]
fn every_case_passes() {
    let all = cases();
    assert!(all.len() >= 8);
    for (name, case) in &all {
        run(name, case);
    }
}
