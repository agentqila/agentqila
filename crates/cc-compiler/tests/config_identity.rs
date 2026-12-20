//! With no configuration set the steps behave exactly as before the configuration object existed: the outputs of
//! the fixed determinism corpus are the committed golden's (`determinism_golden.json`, written before the object),
//! and applying the parsed defaults (what the proxy does at start) changes nothing. A non-default value does change
//! the outputs it governs, and the checkpoint fingerprint with it.

use cc_compiler::config::{apply, current, parse, CompressionConfig};
use cc_compiler::process::{compat, process_uncached, ProcessRequest};
use serde_json::Value;
use std::path::PathBuf;

fn load(name: &str) -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("data").join(name);
    serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
}

fn digests() -> Vec<(String, String)> {
    let corpus = load("determinism_corpus.json");
    let texts = corpus["texts"].as_object().unwrap();
    corpus["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|it| {
            let p = &it["params"];
            let s = |k: &str| p[k].as_str().unwrap();
            let b = |k: &str| p[k].as_bool().unwrap();
            let text = texts[it["text"].as_str().unwrap()].as_str().unwrap();
            let req = ProcessRequest {
                text,
                source_type: s("source_type"),
                source_name: s("source_name"),
                level: s("level"),
                dict_compress_enabled: b("dict_compress_enabled"),
                shorthand_enabled: b("shorthand_enabled"),
                safety_enabled: b("safety_enabled"),
                model: s("model"),
                redact_pii: b("redact_pii"),
                task: p["task"].as_str(),
                reuse_scope: None,
                budgets: None,
            };
            (it["id"].as_str().unwrap().to_string(), blake3::hash(process_uncached(&req).output.as_bytes()).to_hex().to_string())
        })
        .collect()
}

#[test]
fn defaults_reproduce_the_golden_and_a_changed_value_changes_the_fingerprint() {
    let golden = load("determinism_golden.json");
    let want: Vec<(String, String)> = golden["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| (i["id"].as_str().unwrap().into(), i["output_blake3"].as_str().unwrap().into()))
        .collect();
    assert_eq!(current(), CompressionConfig::default());
    assert_eq!(digests(), want, "no configuration set");
    let fp_default = compat();
    let (cfg, warnings) = parse(&|_| None, None);
    assert!(warnings.is_empty());
    apply(cfg);
    assert_eq!(digests(), want, "the parsed defaults applied");
    assert_eq!(compat(), fp_default, "the defaults keep the fingerprint it always had");
    // a smaller tool budget selects earlier: some output changes, and the fingerprint with it
    let (cfg, _) = parse(&|_| None, Some(r#"{"budget_tool_tokens": 300, "log_min_run": 3}"#));
    apply(cfg);
    assert_ne!(digests(), want);
    assert_ne!(compat(), fp_default);
    apply(CompressionConfig::default());
    assert_eq!(digests(), want);
}
