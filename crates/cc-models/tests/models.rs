//! Behaviour tests for model connections and roles, through the same JSON entry point Python uses.

use cc_models::call_json;
use serde_json::{json, Value};

fn op(name: &str, v: Value) -> Value {
    serde_json::from_str(&call_json(name, &v.to_string()).expect("op ok")).expect("json")
}

fn conn(provider: &str, endpoint: &str, class: &str, cred: &str) -> Value {
    json!({"name": "c", "provider": provider, "endpoint": endpoint, "data_class": class, "credential": cred, "models": ["m"],
           "cost_table": {"m": {"price_in": 1.0, "price_out": 2.0}}, "region": "us-east-1", "project": "p"})
}

fn codes(v: &Value) -> Vec<String> {
    v["errors"].as_array().unwrap().iter().map(|e| e["code"].as_str().unwrap().to_string()).collect()
}

// ------------------------------------------------------------------------------------------------ validation

#[test]
fn connection_rejects_secret_values() {
    for bad in ["sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123", "AKIAABCDEFGHIJKLMNOP", "env:sk-abcdefghijklmnopqrstuvwxyz1234", "Bearer abcdefghijklmnopqrstu", "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8", "plainword"] {
        let r = op("validate_connection", conn("anthropic", "", "third_party", bad));
        assert_eq!(r["valid"], false, "{bad}");
        assert!(codes(&r).iter().any(|c| c.contains("secret") || c.contains("credential") || c.contains("reference")), "{bad}: {:?}", codes(&r));
        assert!(!r.to_string().contains(bad), "the value must never be echoed");
    }
    // a secret pasted into another field is refused too
    let mut c = conn("anthropic", "", "third_party", "env:CC_MODEL_SECRET_ANTHROPIC_API_KEY");
    c["models"] = json!(["sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123"]);
    assert_eq!(op("validate_connection", c)["valid"], false);
    // references are fine
    for ok in ["env:CC_MODEL_SECRET_ANTHROPIC_API_KEY", "env:CC_MODEL_SECRET_A1"] {
        assert_eq!(op("validate_connection", conn("anthropic", "", "third_party", ok))["valid"], true, "{ok}");
    }
}

#[test]
fn connection_endpoint_and_class_rules() {
    let v = |p: &str, e: &str, cl: &str, cr: &str| op("validate_connection", conn(p, e, cl, cr));
    assert!(codes(&v("anthropic", "", "local", "env:CC_MODEL_SECRET_K")).contains(&"hosted_provider_is_third_party".to_string()));
    assert!(codes(&v("ollama", "http://10.0.0.5:11434", "local", "")).contains(&"local_requires_loopback".to_string()));
    assert!(codes(&v("vllm", "https://models.example.com", "self_hosted", "")).contains(&"self_hosted_requires_private_endpoint".to_string()));
    assert!(codes(&v("openai_compatible", "http://models.example.com", "third_party", "")).contains(&"insecure_endpoint".to_string()));
    assert!(codes(&v("openai", "https://user:pw@api.openai.com", "third_party", "env:CC_MODEL_SECRET_K")).contains(&"bad_endpoint".to_string()));
    assert!(codes(&v("openai", "https://api.openai.com/?key=abc", "third_party", "env:CC_MODEL_SECRET_K")).contains(&"bad_endpoint".to_string()));
    assert!(codes(&v("openai", "https://api.openai.com", "third_party", "")).contains(&"credential_required".to_string()));
    assert_eq!(v("ollama", "", "", "")["valid"], true);
    assert_eq!(v("ollama", "", "", "")["normalized"]["data_class"], "local");
    assert_eq!(v("vllm", "http://10.0.0.5:8000", "", "")["normalized"]["data_class"], "self_hosted");
    let b = v("bedrock", "", "", "env:CC_MODEL_SECRET_AWS_PROFILE");
    assert_eq!(b["effective_endpoint"], "https://bedrock-runtime.us-east-1.amazonaws.com");
    assert!(codes(&op("validate_connection", json!({"name": "x", "provider": "bedrock", "credential": "env:CC_MODEL_SECRET_P"}))).contains(&"field_required".to_string()));
}

#[test]
fn cost_estimate_unknown_price_is_unknown_not_zero() {
    let mut c = conn("openai_compatible", "https://x.example.com", "third_party", "");
    c["cost_table"] = json!({});
    let r = op("cost_estimate", json!({"connection": c, "model": "m", "requests_per_day": 100, "avg_in_tokens": 1000, "avg_out_tokens": 100}));
    assert_eq!(r["known"], false);
    assert!(r["usd_per_day"].is_null());
    // an explicit 0/0 on a third party is also unknown, not free
    let mut z = c.clone();
    z["cost_table"] = json!({"m": {"price_in": 0.0, "price_out": 0.0}});
    assert_eq!(op("cost_estimate", json!({"connection": z, "model": "m", "requests_per_day": 1}))["known"], false);
    // a local model is free and known
    let l = conn("ollama", "http://localhost:11434", "local", "");
    let mut l2 = l.clone();
    l2["cost_table"] = json!({});
    let r = op("cost_estimate", json!({"connection": l2, "model": "m", "requests_per_day": 100, "avg_in_tokens": 1000}));
    assert_eq!(r["known"], true);
    assert_eq!(r["usd_per_day"], 0.0);
    // priced: 1000 in at 1.0 + 100 out at 2.0 per Mtok = 0.0012 per request
    let r = op("cost_estimate", json!({"connection": conn("openai", "", "third_party", "env:CC_MODEL_SECRET_K"), "model": "m", "requests_per_day": 10, "avg_in_tokens": 1000, "avg_out_tokens": 100}));
    assert!((r["usd_per_request"].as_f64().unwrap() - 0.0012).abs() < 1e-12);
    assert!((r["usd_per_day"].as_f64().unwrap() - 0.012).abs() < 1e-12);
    // the built-in Anthropic table fills a blank price
    let mut a = conn("anthropic", "", "third_party", "env:CC_MODEL_SECRET_K");
    a["cost_table"] = json!({});
    a["models"] = json!(["claude-haiku-5-5"]);
    assert_eq!(op("cost_estimate", json!({"connection": a, "model": "claude-haiku-5-5", "requests_per_day": 1}))["known"], true);
}

// ------------------------------------------------------------------------------------------------ guard

fn guard(role: &str, class: &str, policy: Value) -> Value {
    op("data_guard", json!({"role": role, "data_class": class, "policy": policy}))
}

#[test]
fn role_bind_data_class_table() {
    // (role, class, content_policy, third_party_content_allowed, third_party_full_allowed) -> (allow, handling)
    let rows: Vec<(&str, &str, &str, bool, bool, bool, &str)> = vec![
        ("classifier", "local", "full", false, false, true, "full"),
        ("classifier", "local", "redacted", false, false, false, "redacted"),
        ("classifier", "local", "metadata_only", false, false, false, "metadata_only"),
        ("classifier", "self_hosted", "full", false, false, true, "full"),
        ("classifier", "third_party", "full", false, false, false, "metadata_only"),
        ("classifier", "third_party", "full", true, false, false, "redacted"),
        ("classifier", "third_party", "full", true, true, true, "full"),
        ("judge", "third_party", "full", true, false, true, "redacted"),
        ("judge", "third_party", "redacted", true, false, true, "redacted"),
        ("judge", "third_party", "metadata_only", true, false, false, "metadata_only"),
        ("judge", "third_party", "full", false, false, false, "metadata_only"),
        ("judge", "local", "redacted", false, false, true, "redacted"),
        ("judge", "local", "metadata_only", false, false, false, "metadata_only"),
        ("router", "third_party", "metadata_only", false, false, true, "metadata_only"),
        ("router", "third_party", "full", false, false, true, "metadata_only"),
        ("compressor", "third_party", "full", true, false, false, "redacted"),
        ("compressor", "third_party", "full", true, true, true, "full"),
        ("embedder", "local", "full", false, false, true, "full"),
        ("upstream", "third_party", "metadata_only", false, false, true, "full"),
    ];
    for (role, class, cp, allow3, full3, want_allow, want_handling) in rows {
        let g = guard(role, class, json!({"content_policy": cp, "third_party_content_allowed": allow3, "third_party_full_allowed": full3}));
        assert_eq!(g["allow"], want_allow, "{role} {class} {cp} {allow3} {full3}: {g}");
        assert_eq!(g["handling"], want_handling, "{role} {class} {cp} {allow3} {full3}: {g}");
    }
    // no policy stated: metadata only
    assert_eq!(guard("judge", "local", json!({}))["allow"], false);
    // redaction unavailable: a third party gets nothing but metadata unless full was allowed
    let g = guard("judge", "third_party", json!({"content_policy": "full", "third_party_content_allowed": true, "redaction_available": false}));
    assert_eq!(g["code"], "redaction_unavailable");
}

#[test]
fn role_bind_refuses_content_to_third_party() {
    let mut c = conn("anthropic", "", "third_party", "env:CC_MODEL_SECRET_ANTHROPIC_API_KEY");
    c["models"] = json!(["claude-sonnet-5-5"]);
    c["cost_table"] = json!({});
    let b = json!({"role": "compressor", "connection_id": "c1", "model": "claude-sonnet-5-5"});
    let r = op("role_bind", json!({"binding": b, "connection": c, "policy": {"content_policy": "full", "third_party_content_allowed": false}}));
    assert_eq!(r["allow"], false);
    assert_eq!(r["code"], "third_party_content_forbidden");
    // a caller cannot grant it through the policy: only the connection's own `content_allowed` does
    let r = op("role_bind", json!({"binding": b, "connection": c, "policy": {"content_policy": "full", "third_party_content_allowed": true, "third_party_full_allowed": true}}));
    assert_eq!(r["code"], "third_party_content_forbidden");
    let mut allowed = c.clone();
    allowed["content_allowed"] = json!("redacted");
    let r = op("role_bind", json!({"binding": b, "connection": allowed, "policy": {"content_policy": "full"}}));
    assert_eq!(r["code"], "third_party_full_forbidden", "the compressor needs full text and only redacted is allowed: {r}");
    allowed["content_allowed"] = json!("full");
    let r = op("role_bind", json!({"binding": b, "connection": allowed, "policy": {"content_policy": "full"}}));
    assert_eq!(r["allow"], true, "{r}");
    // the same connection may take the Router: it needs metadata only
    let rb = json!({"role": "router", "connection_id": "c1", "model": "claude-sonnet-5-5"});
    let r = op("role_bind", json!({"binding": rb, "connection": c, "policy": {"content_policy": "metadata_only"}}));
    assert_eq!(r["allow"], true, "{r}");
}

#[test]
fn role_binding_and_fallback_table() {
    let local = conn("ollama", "http://localhost:11434", "local", "");
    let hosted = conn("openai", "", "third_party", "env:CC_MODEL_SECRET_OPENAI_API_KEY");
    let pol = json!({"content_policy": "full", "third_party_content_allowed": false});
    // classifier on a local model, fallback to a hosted one: the fallback is refused (content may not go there)
    let b = json!({"role": "classifier", "connection_id": "a", "model": "m", "fallback": {"connection_id": "b", "model": "m"}});
    let r = op("role_bind", json!({"binding": b, "connection": local, "fallback_connection": hosted, "policy": pol}));
    assert_eq!(r["allow"], false);
    assert_eq!(r["code"], "fallback_third_party_content_forbidden");
    // fallback to another local model: fine
    let r = op("role_bind", json!({"binding": b, "connection": local, "fallback_connection": local.clone(), "policy": pol}));
    assert_eq!(r["allow"], true, "{r}");
    // same target as fallback is a shape error
    let same = json!({"role": "classifier", "connection_id": "a", "model": "m", "fallback": {"connection_id": "a", "model": "m"}});
    assert_eq!(op("validate_binding", json!({"binding": same}))["valid"], false);
    // a model not in the connection's list
    let r = op("role_bind", json!({"binding": {"role": "classifier", "connection_id": "a", "model": "other"}, "connection": local, "policy": pol}));
    assert_eq!(r["code"], "model_not_in_connection");
    // Anthropic has no embeddings API
    let mut an = conn("anthropic", "", "third_party", "env:CC_MODEL_SECRET_K");
    an["models"] = json!(["claude-haiku-5-5"]);
    let r = op("role_bind", json!({"binding": {"role": "embedder", "connection_id": "a", "model": "claude-haiku-5-5"}, "connection": an, "policy": {"content_policy": "full", "third_party_content_allowed": true}}));
    assert_eq!(r["code"], "provider_lacks_role");
    // a hosted judge needs a known price
    let mut nop = hosted.clone();
    nop["cost_table"] = json!({});
    nop["content_allowed"] = json!("redacted");
    let r = op("role_bind", json!({"binding": {"role": "judge", "connection_id": "a", "model": "m"}, "connection": nop, "policy": {"content_policy": "full"}}));
    assert_eq!(r["code"], "price_required");
    // disabled connection
    let mut off = local.clone();
    off["enabled"] = json!(false);
    assert_eq!(op("role_bind", json!({"binding": {"role": "classifier", "connection_id": "a", "model": "m"}, "connection": off, "policy": pol}))["code"], "connection_disabled");
    // bad caps
    assert_eq!(op("validate_binding", json!({"binding": {"role": "judge", "connection_id": "a", "model": "m", "spend_cap_usd_day": -1}}))["valid"], false);
}

#[test]
fn fail_open_to_deterministic() {
    let r = |role: &str, p: &str, f: &str| op("resolve_attempt", json!({"role": role, "primary": p, "fallback": f}));
    assert_eq!(r("compressor", "ok", "none")["action"], "use_primary");
    assert_eq!(r("compressor", "timeout", "ok")["action"], "use_fallback");
    for status in ["timeout", "error", "over_budget", "unhealthy", "guard_denied"] {
        for role in ["compressor", "classifier", "router", "embedder"] {
            assert_eq!(r(role, status, "error")["action"], "fail_open_deterministic", "{role} {status}");
        }
    }
    assert_eq!(r("judge", "error", "none")["action"], "skip");
    assert_eq!(r("upstream", "error", "none")["action"], "error");
    assert_eq!(r("compressor", "timeout", "none")["counted"], true);
}

#[test]
fn spend_decision_table() {
    let s = |f: Value| op("spend_decision", f);
    assert_eq!(s(json!({"kill_switch": true, "data_class": "local"}))["code"], "kill_switch");
    assert_eq!(s(json!({"data_class": "third_party", "price_known": false}))["code"], "price_unknown");
    assert_eq!(s(json!({"data_class": "third_party", "price_known": false, "cap_usd_day": 1.0}))["code"], "price_unknown_cap");
    assert_eq!(s(json!({"data_class": "third_party", "price_known": true, "cap_usd_day": 1.0, "spent_today_usd": 0.99, "request_usd": 0.02}))["code"], "spend_cap");
    assert_eq!(s(json!({"data_class": "third_party", "price_known": true, "cap_usd_day": 1.0, "spent_today_usd": 0.5, "request_usd": 0.02}))["allow"], true);
    assert_eq!(s(json!({"data_class": "local"}))["allow"], true);
    assert_eq!(s(json!({"exempt": true, "data_class": "third_party"}))["code"], "exempt");
}

// ------------------------------------------------------------------------------------------------ discovery and Test

#[test]
fn discovery_parse_ollama_tags() {
    let body = json!({"models": [
        {"name": "qwen2.5:3b", "size": 1929912432u64, "details": {"parameter_size": "3.1B"}},
        {"name": "hf.co/apus-ailab/APUS-OpenJev-v1-4B-GGUF:Q8_0", "size": 4300000000u64, "details": {}},
        {"model": "llama3.1:8b"}]});
    let r = op("parse_discovery", json!({"kind": "ollama_tags", "body": body}));
    let m = r["models"].as_array().unwrap();
    assert_eq!(m.len(), 3);
    assert_eq!(m[0]["id"], "hf.co/apus-ailab/APUS-OpenJev-v1-4B-GGUF:Q8_0");
    assert_eq!(m[0]["params_b"], 4.0);
    let q = m.iter().find(|x| x["id"] == "qwen2.5:3b").unwrap();
    assert_eq!(q["size_bytes"], 1929912432u64);
    assert_eq!(q["params_b"], 3.1);
    assert_eq!(m.iter().find(|x| x["id"] == "llama3.1:8b").unwrap()["params_b"], 8.0);
    // garbage parses to nothing, never panics
    assert_eq!(op("parse_discovery", json!({"kind": "ollama_tags", "body": {"x": 1}}))["models"].as_array().unwrap().len(), 0);
}

#[test]
fn discovery_parse_openai_models() {
    let body = json!({"object": "list", "data": [{"id": "gpt-4o"}, {"id": "mistral-7b-instruct"}, {"id": "gpt-4o"}, {"nope": 1}]});
    let r = op("parse_discovery", json!({"kind": "openai_models", "body": body}));
    let ids: Vec<&str> = r["models"].as_array().unwrap().iter().map(|m| m["id"].as_str().unwrap()).collect();
    assert_eq!(ids, vec!["gpt-4o", "mistral-7b-instruct"]);
    assert!(call_json("parse_discovery", &json!({"kind": "weird", "body": {}}).to_string()).is_err());
}

#[test]
fn test_plan_and_classification() {
    let p = op("test_plan", json!({"connection": conn("openai", "", "third_party", "env:CC_MODEL_SECRET_OPENAI_API_KEY"), "model": "m"}));
    assert_eq!(p["url"], "https://api.openai.com/v1/chat/completions");
    assert_eq!(p["auth"]["scheme"], "bearer");
    assert_eq!(p["body"]["messages"][0]["content"], "ping", "the Test prompt is synthetic");
    assert!(!p.to_string().contains("sk-"));
    let p = op("test_plan", json!({"connection": conn("ollama", "", "local", ""), "model": "m"}));
    assert_eq!(p["url"], "http://localhost:11434/api/generate");
    assert_eq!(p["auth"]["scheme"], "none");
    assert_eq!(op("test_plan", json!({"connection": conn("bedrock", "", "third_party", "env:CC_MODEL_SECRET_P"), "model": "m"}))["supported"], false);
    for (status, err, want) in [(200, "", "ok"), (401, "", "auth"), (404, "", "not_found"), (429, "", "rate_limited"), (503, "", "server"), (0, "timeout", "timeout"), (0, "refused", "unreachable")] {
        let r = op("classify_test", json!({"status": if status == 0 { Value::Null } else { json!(status) }, "error": err, "latency_ms": 120}));
        assert_eq!(r["error_class"], want);
        assert_eq!(r["latency_bucket"], "fast");
    }
    assert_eq!(op("classify_test", json!({"status": 200, "latency_ms": 6000}))["latency_bucket"], "very_slow");
}

// ------------------------------------------------------------------------------------------------ recommendations and SLM

#[test]
fn recommended_table_golden() {
    let cases: Vec<(&str, &str, &str, &str)> = vec![
        ("classifier", "local", "qwen2.5:3b", "recommended"),
        ("classifier", "local", "hf.co/apus-ailab/APUS-OpenJev-v1-4B-GGUF:Q8_0", "recommended"),
        ("classifier", "local", "llama3.3:70b", "ok"),
        ("classifier", "third_party", "claude-haiku-5-5", "not_recommended"),
        ("compressor", "local", "llama3.1:8b", "recommended"),
        ("compressor", "third_party", "gpt-4o", "not_recommended"),
        ("judge", "third_party", "claude-sonnet-5-5", "recommended"),
        ("judge", "third_party", "claude-haiku-5-5", "ok"),
        ("judge", "local", "qwen2.5:3b", "not_recommended"),
        ("embedder", "local", "nomic-embed-text", "recommended"),
        ("embedder", "third_party", "gpt-4o", "not_recommended"),
        ("router", "local", "qwen2.5:3b", "not_recommended"),
        ("upstream", "third_party", "claude-sonnet-5-5", "n/a"),
    ];
    for (role, class, model, want) in cases {
        let r = op("recommend", json!({"role": role, "data_class": class, "model": model}));
        assert_eq!(r["tier"], want, "{role} {class} {model}");
    }
}

#[test]
fn slm_worth_it_table() {
    let base = json!({"samples": 200, "saved_tokens": 400.0, "latency_ms": 300.0, "cost_usd": 0.0, "quality_delta": 0.0, "upstream_price_in_per_mtok": 3.0});
    let with = |k: &str, v: Value| {
        let mut b = base.clone();
        b[k] = v;
        op("slm_worth_it", b)
    };
    assert_eq!(op("slm_worth_it", base.clone())["verdict"], "keep");
    assert_eq!(with("samples", json!(10))["code"], "too_few_samples");
    assert_eq!(with("quality_delta", json!(-0.1))["code"], "quality_regression");
    assert_eq!(with("quality_delta", json!(null))["code"], "no_quality_signal");
    assert_eq!(with("latency_ms", json!(2000.0))["code"], "too_slow");
    assert_eq!(with("saved_tokens", json!(10.0))["code"], "saves_too_little");
    // costs more than the tokens save: 400 * 3 / 1e6 = 0.0012
    assert_eq!(with("cost_usd", json!(0.01))["code"], "net_negative");
    assert_eq!(with("cost_usd", json!(0.0005))["verdict"], "keep");
    // unknown upstream price: free is kept, a cost cannot be valued
    let mut free = base.clone();
    free["upstream_price_in_per_mtok"] = Value::Null;
    assert_eq!(op("slm_worth_it", free.clone())["code"], "free_and_saves");
    free["cost_usd"] = json!(0.01);
    assert_eq!(op("slm_worth_it", free)["verdict"], "insufficient_data");
    assert_eq!(op("slm_worth_it", json!({"samples": 500}))["code"], "missing_facts");
}

// ------------------------------------------------------------------------------------------------ schema and wrapping

#[test]
fn preset_schema_golden() {
    let s = op("schema", json!({}));
    let ids: Vec<&str> = s["providers"].as_array().unwrap().iter().map(|p| p["id"].as_str().unwrap()).collect();
    assert_eq!(ids, ["anthropic", "openai", "azure_openai", "bedrock", "vertex", "mistral", "openrouter", "ollama", "lm_studio", "vllm", "litellm", "openai_compatible"]);
    let roles: Vec<&str> = s["roles"].as_array().unwrap().iter().map(|r| r["id"].as_str().unwrap()).collect();
    assert_eq!(roles, ["upstream", "judge", "compressor", "classifier", "router", "embedder", "shadow"]);
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/golden/schema.json");
    let got = serde_json::to_string_pretty(&s).unwrap();
    if std::env::var("UPDATE_GOLDEN").is_ok() {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, &got).unwrap();
    }
    let want = std::fs::read_to_string(&path).expect("golden file (run with UPDATE_GOLDEN=1 to write it)");
    assert_eq!(got.replace("\r\n", "\n"), want.replace("\r\n", "\n"), "the schema changed; review and rerun with UPDATE_GOLDEN=1");
    // every preset except the pass-through ones validates with its own example credential
    for p in s["providers"].as_array().unwrap() {
        let id = p["id"].as_str().unwrap();
        let ep = p["default_endpoint"].as_str().unwrap();
        let cred = p["credential_example"].as_str().unwrap();
        let mut c = conn(id, if ep.is_empty() { "https://example.openai.azure.com" } else { ep }, p["default_data_class"].as_str().unwrap(), cred);
        if id == "vertex" || id == "bedrock" {
            c["endpoint"] = json!("");
        }
        if cred.starts_with("file:") {
            // a file reference needs the operator's secrets directory (CC_MODEL_SECRETS_DIR), which a test run does not set
            assert_eq!(codes(&op("validate_connection", c)), vec!["credential_reference_not_allowed".to_string()], "{id}");
            continue;
        }
        assert_eq!(op("validate_connection", c.clone())["valid"], true, "{id}: {}", op("validate_connection", c));
    }
}

#[test]
fn effective_bindings_defaults_and_settings() {
    let r = op("effective_bindings", json!({"values": {}, "sources": {}}));
    let b = |role: &str| r["bindings"].as_array().unwrap().iter().find(|b| b["role"] == role).unwrap().clone();
    assert_eq!(b("judge")["model"], "claude-haiku-5-5");
    assert_eq!(b("judge")["handling"], "metadata_only");
    assert_eq!(b("judge")["source"]["kind"], "default");
    assert_eq!(b("classifier")["model"], "hf.co/apus-ailab/APUS-OpenJev-v1-4B-GGUF:Q8_0");
    assert_eq!(b("classifier")["timeout_s"], 120.0);
    assert_eq!(b("upstream")["connection_id"], "settings:upstream");
    let conns = r["connections"].as_array().unwrap();
    let up = conns.iter().find(|c| c["connection_id"] == "settings:upstream").unwrap();
    assert_eq!(up["provider"], "anthropic");
    assert_eq!(up["data_class"], "third_party");
    let cl = conns.iter().find(|c| c["connection_id"] == "settings:clarity").unwrap();
    assert_eq!(cl["data_class"], "local");

    let r = op("effective_bindings", json!({
        "values": {"judge_provider": "local_ollama", "judge_model": "qwen2.5:7b", "evaluation_judging": "content", "CC_UPSTREAM": "http://10.1.2.3:4000", "daily_cap_usd": "2.5"},
        "sources": {"judge_provider": "env", "judge_model": "stored", "evaluation_judging": "env", "CC_UPSTREAM": "env"},
        "policy": {"content_policy": "full"}}));
    let b = |role: &str| r["bindings"].as_array().unwrap().iter().find(|b| b["role"] == role).unwrap().clone();
    assert_eq!(b("judge")["handling"], "redacted");
    assert_eq!(b("judge")["active"], true);
    assert_eq!(b("judge")["spend_cap_usd_day"], 2.5);
    assert_eq!(b("judge")["guard"]["allow"], true);
    assert_eq!(b("judge")["source"]["set"].as_array().unwrap().len(), 3);
    let j = r["connections"].as_array().unwrap().iter().find(|c| c["connection_id"] == "settings:judge").unwrap().clone();
    assert_eq!(j["provider"], "ollama");
    assert_eq!(j["data_class"], "local");
    let u = r["connections"].as_array().unwrap().iter().find(|c| c["connection_id"] == "settings:upstream").unwrap().clone();
    assert_eq!(u["data_class"], "self_hosted");
    assert_eq!(u["provider_guessed"], true);
}

#[test]
fn explain_is_plain() {
    let r = op("effective_bindings", json!({"values": {"judge_model": "claude-sonnet-5-5"}, "sources": {"judge_model": "env"}}));
    let b = r["bindings"].as_array().unwrap().iter().find(|b| b["role"] == "judge").unwrap().clone();
    let c = r["connections"].as_array().unwrap().iter().find(|c| c["connection_id"] == "settings:judge").unwrap().clone();
    let e = op("explain", json!({"binding": b, "connection": c, "policy": {"content_policy": "full"}}));
    let text = e["lines"].as_array().unwrap().iter().map(|l| l.as_str().unwrap()).collect::<Vec<_>>().join("\n");
    assert!(text.contains("Judge"), "{text}");
    assert!(text.contains("CC_EVAL_JUDGE_MODEL"), "{text}");
    assert!(text.contains("third party"), "{text}");
    assert_eq!(e["allow"], false, "no admin allow for third party content");
    assert_eq!(op("explain", json!({"binding": {"role": "compressor"}, "connection": {}}))["bound"], false);
    // the recommendation is data too (the page renders the badge from it, it decides nothing)
    assert_eq!(e["recommendation"]["tier"], "recommended");
    assert_eq!(e["recommendation"]["recommended"], true);
}

#[test]
fn wrapped_judge_content_mode_is_the_admin_allow() {
    // evaluation_judging=content on a hosted judge is the existing explicit decision to send (scrubbed) text: it reads as content_allowed=redacted
    let r = op("effective_bindings", json!({"values": {"evaluation_judging": "content"}, "sources": {"evaluation_judging": "env"}, "policy": {"content_policy": "full"}}));
    let j = r["bindings"].as_array().unwrap().iter().find(|b| b["role"] == "judge").unwrap().clone();
    assert_eq!(j["guard"]["allow"], true, "{j}");
    assert_eq!(j["guard"]["handling"], "redacted");
}

#[test]
fn scope_policy_follows_protection() {
    let p = |mode: &str, store: Value, ceiling: &str| op("scope_policy", json!({"privacy_mode": mode, "content_storage": store, "ceiling": ceiling}))["content_policy"].clone();
    assert_eq!(p("standard", json!(true), "content"), "full");
    assert_eq!(p("standard", json!(true), ""), "full");
    assert_eq!(p("standard", json!(false), "content"), "metadata_only");
    assert_eq!(p("standard", Value::Null, "content"), "metadata_only");
    assert_eq!(p("sealed", json!(true), "content"), "metadata_only");
    assert_eq!(p("encrypted", json!(true), "content"), "metadata_only");
    assert_eq!(p("standard", json!(true), "metadata"), "metadata_only");
}

// ------------------------------------------------------------------------------------------------ credential references (audit H1)

/// A credential reference may only name `CC_MODEL_SECRET_<NAME>` (or an operator-listed variable) or a file inside the
/// operator's secrets directory: an admin must not be able to send an install secret to an endpoint of their choice.
#[test]
fn credential_reference_cannot_name_an_install_secret_or_an_arbitrary_file() {
    for bad in ["env:CC_SECRET_KEY", "env:CC_ENCRYPTION_KEY", "env:CC_VAULT_KEY", "env:CC_METRICS_DSN", "env:CC_PROXY_DSN", "env:ANTHROPIC_API_KEY", "env:PATH",
                "env:cc_model_secret_x", "env:CC_MODEL_SECRETS_DIR", "env:CC_MODEL_ENV_ALLOW", "env:CC_MODEL_SECRET_", "file:/run/secrets/cc_secret_key",
                "file:/etc/passwd", "file:C:/Windows/win.ini", "file:../x", "file:key"] {
        let r = op("validate_connection", conn("openai", "", "third_party", bad));
        assert_eq!(r["valid"], false, "{bad}");
        assert_eq!(codes(&r), vec!["credential_reference_not_allowed".to_string()], "{bad}");
        assert_eq!(r["normalized"]["credential"], "", "{bad}");
        let p = op("credential_plan", json!({"ref": bad}));
        assert_eq!((p["ok"].as_bool(), p["code"].as_str()), (Some(false), Some("credential_reference_not_allowed")), "{bad}");
        // a refused reference is never turned into a request
        assert_eq!(op("test_plan", json!({"connection": conn("openai", "", "third_party", bad), "model": "m"}))["supported"], false, "{bad}");
    }
    let ok = op("validate_connection", conn("openai", "", "third_party", "env:CC_MODEL_SECRET_OPENAI"));
    assert_eq!((ok["valid"].as_bool(), ok["normalized"]["credential"].as_str()), (Some(true), Some("env:CC_MODEL_SECRET_OPENAI")));
    assert_eq!(op("credential_plan", json!({"ref": "env:CC_MODEL_SECRET_OPENAI"})), json!({"ok": true, "scheme": "env", "name": "CC_MODEL_SECRET_OPENAI"}));
    assert_eq!(op("credential_plan", json!({"ref": ""})), json!({"ok": true, "scheme": "none"}));
}

/// Audit M8: a Test the outbound URL guard refused is its own class, with nothing sent.
#[test]
fn a_test_the_outbound_guard_refused_has_its_own_class() {
    let r = op("classify_test", json!({"status": null, "error": "url_refused", "latency_ms": 1}));
    assert_eq!((r["ok"].as_bool(), r["error_class"].as_str()), (Some(false), Some("endpoint_refused")));
}
