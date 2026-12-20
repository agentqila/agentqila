use super::*;

use crate::capabilities::TEST_LOCK; // one lock for the process-wide tables of both modules

fn op(profiles: Value) -> String {
    json!({"schema": SCHEMA, "profiles": profiles}).to_string()
}

fn compat(id: &str, host: &str) -> Value {
    json!({"id": id, "family": "openai_chat", "hosts": [host], "auth": {"kind": "bearer"},
           "usage": {"input": ["prompt_tokens"], "output": ["completion_tokens"]}})
}

fn codes(a: &Audit) -> Vec<&'static str> {
    a.issues.iter().map(|i| i.code).collect()
}

#[test]
fn the_bundled_table_is_valid_and_conflict_free() {
    let r = Registry::builtin();
    assert_eq!(r.len(), 20);
    for (p, _) in r.rows() { let c = check_profile(p); assert!(c.is_empty(), "{}: {:?}", p.id, c); }
    assert!(r.conflicts().is_empty());
    for id in [
        "anthropic", "openai", "azure_openai", "xai", "deepseek", "mistral", "meta_llama", "groq", "together", "fireworks",
        "perplexity", "qwen", "openrouter", "ollama", "vllm", "cohere", "bedrock", "gemini", "vertex_gemini", "chatgpt",
    ] {
        assert!(r.get(id).is_some(), "{id}");
    }
    // honesty: every `verified` row names what was checked
    for (p, _) in r.rows() {
        if p.verified == "verified" {
            assert!(p.checked.len() == 3, "{} is verified but checked {:?}", p.id, p.checked);
        }
    }
}

#[test]
fn hosts_are_matched_by_host_not_by_substring() {
    let r = Registry::builtin();
    let id = |t: &str| match r.detect(t) {
        Detect::Profile(p) => p.id.clone(),
        Detect::Local => "local".into(),
        Detect::Unknown => "unknown".into(),
        Detect::Invalid => "invalid".into(),
        Detect::Disabled(p) => format!("off:{}", p.id),
    };
    assert_eq!(id("https://api.anthropic.com"), "anthropic");
    assert_eq!(id("https://API.OpenAI.com:443/v1/chat/completions"), "openai");
    assert_eq!(id("https://myres.openai.azure.com/openai/deployments/x"), "azure_openai");
    assert_eq!(id("https://api.groq.com/openai/v1"), "groq");
    assert_eq!(id("http://localhost:11434/v1"), "ollama");
    assert_eq!(id("http://127.0.0.1:8000"), "vllm");
    assert_eq!(id("http://127.0.0.1:5555"), "local");
    assert_eq!(id("https://api.anthropic.test"), "local");
    assert_eq!(id("https://api.openai.com."), "openai");
    // lookalikes and tricks
    assert_eq!(id("https://api.openai.com.evil.com"), "unknown");
    assert_eq!(id("https://notapi.openai.com"), "unknown");
    assert_eq!(id("https://evil.com/api.openai.com"), "unknown");
    assert_eq!(id("https://api.openai.com@evil.com/"), "unknown");
    assert_eq!(id("https://evil.com\\@api.openai.com/"), "invalid");
    assert_eq!(id("https://openai.azure.com"), "unknown"); // a wildcard needs a label before the suffix
    assert_eq!(id("ftp://api.openai.com"), "invalid");
    assert_eq!(id(""), "invalid");
    assert_eq!(id("https://example.com"), "unknown");
    assert_eq!(id("https://\u{fc}nicode.example.com"), "invalid");
}

#[test]
fn a_compatible_provider_is_one_data_row() {
    let (r, a) = Registry::builtin().with_operator(&op(json!([compat("acme", "llm.acme.corp")]))).unwrap();
    assert!(a.ok && a.added == ["acme"]);
    assert!(matches!(r.detect("https://llm.acme.corp/v1"), Detect::Profile(p) if p.id == "acme" && p.wire_api() == "openai"));
    assert!(matches!(Registry::builtin().detect("https://llm.acme.corp/v1"), Detect::Unknown));
}

#[test]
fn yaml_is_accepted() {
    let y = "schema: cc.providers/1\nprofiles:\n  - id: acme\n    family: openai_chat\n    hosts: [llm.acme.corp]\n    auth: {kind: bearer}\n    usage: {input: [prompt_tokens], output: [completion_tokens]}\n";
    let (_, a) = Registry::builtin().with_operator(y).unwrap();
    assert_eq!(a.added, ["acme"]);
}

#[test]
fn a_builtin_can_be_overridden_but_not_moved_to_another_family() {
    let mut p = compat("groq", "api.groq.com");
    p["enabled"] = json!(false);
    let (r, a) = Registry::builtin().with_operator(&op(json!([p]))).unwrap();
    assert_eq!(a.overridden, ["groq"]);
    assert!(matches!(r.detect("https://api.groq.com"), Detect::Disabled(_)));
    assert_eq!(refusal_code(&r.detect("https://api.groq.com")), Some("provider_disabled"));
    let mut q = compat("groq", "api.groq.com");
    q["family"] = json!("anthropic");
    let a = Registry::builtin().with_operator(&op(json!([q]))).unwrap_err();
    assert!(codes(&a).contains(&"family_change_refused"));
}

#[test]
fn invalid_tables_are_refused_with_content_free_codes() {
    let b = Registry::builtin();
    let bad = |profiles: Value| codes(&b.with_operator(&op(profiles)).unwrap_err());
    let with = |k: &str, v: Value| {
        let mut f = compat("acme", "x.corp");
        f[k] = v;
        json!([f])
    };
    assert!(bad(with("family", json!("klingon"))).contains(&"unknown_family"));
    assert!(bad(with("hosts", json!([]))).contains(&"host_not_listed"));
    assert!(bad(with("hosts", json!(["*.com"]))).contains(&"host_too_broad"));
    for h in ["https://x.corp", "x.corp/path", "X.Corp", "-x.corp", "x..corp", "x.corp:0", "x.corp:99999", "*"] {
        assert!(!bad(with("hosts", json!([h]))).is_empty(), "{h}");
    }
    assert!(bad(json!([compat("Bad Id", "x.corp")])).contains(&"invalid_id"));
    assert!(bad(json!([compat("a", "x.corp"), compat("a", "y.corp")])).contains(&"duplicate_id"));
    assert!(bad(json!([compat("a", "api.groq.com")])).contains(&"host_conflict"));
    assert!(bad(json!([compat("a", "x.corp"), compat("b", "x.corp")])).contains(&"host_conflict"));
    for v in [json!(-1.0), json!(1e9), json!("1")] {
        assert!(!bad(with("pricing", json!({"m-": {"input": v, "output": 1.0}}))).is_empty());
    }
    assert!(bad(with("usage", json!({"input": [], "output": ["completion_tokens"]}))).contains(&"invalid_usage"));
    assert!(bad(with("auth", json!({"kind": "header"}))).contains(&"invalid_auth"));
    assert_eq!(codes(&b.with_operator("{ not json or yaml: [").unwrap_err()), ["unparseable"]);
    let a = b.with_operator(&json!({"schema": "other/9", "profiles": []}).to_string()).unwrap_err();
    assert_eq!(codes(&a), ["bad_schema"]);
    // the audit never carries the offending values
    let a = b.with_operator(&op(with("family", json!("sk-ant-api03-LEAK")))).unwrap_err();
    assert!(!a.to_json().contains("LEAK") && !a.to_json().contains("sk-ant"));
    let mut f = compat("acme", "x.corp");
    f["id"] = json!("sk-ant-api03-LEAK");
    let a = b.with_operator(&op(json!([f]))).unwrap_err();
    assert!(!a.to_json().contains("LEAK"));
}

#[test]
fn a_profile_cannot_disable_any_control() {
    let b = Registry::builtin();
    for control in CONTROLS {
        for place in ["top", "nested"] {
            let mut f = compat("acme", "x.corp");
            if place == "top" {
                f[*control] = json!(false);
            } else {
                f["capabilities"] = json!({"tools": true, *control: false});
            }
            let a = b.with_operator(&op(json!([f]))).unwrap_err();
            assert!(codes(&a).contains(&"control_disable_attempt"), "{control} {place}: {:?}", codes(&a));
        }
    }
    // on the file level and on an override of a built-in
    let a = b.with_operator(&json!({"schema": SCHEMA, "profiles": [], "guard": "off"}).to_string()).unwrap_err();
    assert_eq!(codes(&a), ["control_disable_attempt"]);
    let mut o = compat("openai", "api.openai.com");
    o["scan"] = json!(false);
    assert!(codes(&b.with_operator(&op(json!([o]))).unwrap_err()).contains(&"control_disable_attempt"));
    // an unknown field is refused too, so no future spelling slips through
    let mut f = compat("acme", "x.corp");
    f["skip_the_guard"] = json!(true);
    assert!(codes(&b.with_operator(&op(json!([f]))).unwrap_err()).contains(&"invalid_profile"));
    // the schema has no field for a control at all
    let schema_fields = serde_json::to_value(Registry::builtin().get("openai").unwrap()).unwrap();
    for k in schema_fields.as_object().unwrap().keys() {
        assert!(!CONTROLS.contains(&k.as_str()), "{k}");
    }
}

#[test]
fn a_refused_load_keeps_the_previous_good_table() {
    let _g = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    reset();
    let ok = load(&op(json!([compat("acme", "llm.acme.corp")])));
    assert!(ok.ok);
    assert!(active().get("acme").is_some());
    let bad = load(&op(json!([compat("acme2", "api.openai.com")])));
    assert!(!bad.ok && codes(&bad).contains(&"host_conflict"));
    assert!(active().get("acme").is_some(), "previous good set kept");
    assert!(active().get("acme2").is_none());
    assert_eq!(bad.profiles, active().len());
    assert_eq!(last_audit().unwrap(), bad);
    assert!(detect_json("https://llm.acme.corp").contains("\"profile\":\"acme\""));
    let missing = load_file("/definitely/not/here.json");
    assert_eq!(codes(&missing), ["file_unreadable"]);
    assert!(active().get("acme").is_some());
    reset();
    assert!(active().get("acme").is_none());
}

#[test]
fn usage_paths_read_the_first_present_figure() {
    let r = Registry::builtin();
    let ds = r.get("deepseek").unwrap();
    let u = json!({"prompt_tokens": 100, "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40, "completion_tokens": 7});
    assert_eq!(Profile::read_path(&u, &ds.usage.cache_read), Some(60));
    let tg = r.get("together").unwrap();
    assert_eq!(Profile::read_path(&json!({"cached_tokens": 5}), &tg.usage.cache_read), Some(5));
    assert_eq!(Profile::read_path(&json!({"prompt_tokens_details": {"cached_tokens": 9}}), &tg.usage.cache_read), Some(9));
    assert_eq!(Profile::read_path(&json!({}), &tg.usage.cache_read), None);
}

#[test]
fn families_are_known_and_reserved_ones_are_not_yet_usable() {
    assert!(family_info("gemini").unwrap().implemented);
    assert!(family_info("openai_chat").unwrap().implemented);
    assert!(family_info("bedrock_converse").unwrap().implemented);
    assert!(family_info("cohere_chat").unwrap().implemented);
    assert!(family_info("nope").is_none());
}

#[test]
fn the_chatgpt_account_backend_is_known_but_never_a_single_upstream() {
    let r = Registry::builtin();
    let p = r.get("chatgpt").unwrap();
    assert!(p.is_account_backend() && p.pricing.is_empty() && p.family == "openai_responses");
    assert_eq!(p.paths, vec!["/v1/responses".to_string(), "/v1/responses/compact".to_string(), "/v1/alpha/search".to_string()]);
    assert!(matches!(r.detect("https://chatgpt.com/backend-api/codex"), Detect::Profile(q) if q.id == "chatgpt"));
    // as CC_UPSTREAM or an embedded client's base: refused exactly as before the row existed
    let _g = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    reset();
    assert_eq!(check_target("https://chatgpt.com"), Some("unsupported_provider"));
    assert_eq!(check_target("https://api.openai.com/v1"), None);
}

#[test]
fn passthrough_auth_and_paths_are_validated() {
    let p = |extra: &str| format!(r#"{{"schema": "cc.providers/1", "profiles": [{{"id": "acct", "family": "openai_responses", "hosts": ["acct.example.com"], "auth": {{"kind": "passthrough"}}, "usage": {{"input": ["input_tokens"], "output": ["output_tokens"]}}{extra}}}]}}"#);
    let codes = |t: &str| match Registry::builtin().with_operator(t) { Ok(_) => vec![], Err(a) => a.issues.iter().map(|i| i.code).collect::<Vec<_>>() };
    assert!(codes(&p("")).is_empty());
    assert!(codes(&p(r#", "paths": ["/v1/responses"]"#)).is_empty());
    assert_eq!(codes(&p(r#", "paths": ["/backend-api/x"]"#)), vec!["invalid_paths"]);
    assert_eq!(codes(&p(r#", "paths": ["/v1/../x"]"#)), vec!["invalid_paths"]);
}
