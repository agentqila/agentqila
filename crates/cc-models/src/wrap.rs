//! Migration by wrapping: the settings that already choose a model, read as effective role bindings. Nothing here
//! changes what those settings do; they stay the inputs, and this is only how they are shown (and later deprecated).
//!
//! Inputs (resolved by their owners, `env > stored > default`): the evaluation judge settings (`judge_*`, `daily_cap_usd`,
//! `evaluation_judging`, named as in `cc_safety::eval_judging`), the clarity judge instance settings
//! (`CC_CLARITY_JUDGE_*`) and `CC_UPSTREAM`. Defaults come from the same registries, so an unset value reads the same here.

use crate::presets::{host_class, split_url};
use crate::{guard, recommend, roles, s};
use cc_safety::{eval_judging as ej, instance_settings as iset};
use serde_json::{json, Map, Value};

const DEFAULT_UPSTREAM: &str = "https://api.anthropic.com";
const OLLAMA: &str = "http://localhost:11434";

fn val(v: &Value, k: &str, default: &str) -> String {
    match v.get(k) {
        Some(Value::String(t)) if !t.trim().is_empty() => t.trim().to_string(),
        Some(Value::Number(n)) => n.to_string(),
        _ => default.to_string(),
    }
}

fn src(sources: &Value, k: &str) -> &'static str {
    match s(sources, k) {
        "env" => "env",
        "stored" => "stored",
        _ => "default",
    }
}

/// Data class for an endpoint of a provider that is not a hosted service: loopback is local, a private address is
/// self hosted, anything else (or nothing) is third party.
fn class_of(endpoint: &str) -> &'static str {
    match split_url(endpoint).map(|(_, h)| host_class(&h)) {
        Some("loopback") => "local",
        Some("private") => "self_hosted",
        _ => "third_party",
    }
}

fn num_or_null(v: &Value, k: &str) -> Value {
    val(v, k, "").parse::<f64>().ok().map(|f| json!(f)).unwrap_or(Value::Null)
}

fn source_of(sources: &Value, names: &[(&str, &str)]) -> Value {
    // names: (setting name shown, key in `sources`)
    let set: Vec<Value> = names.iter().filter(|(_, k)| src(sources, k) != "default").map(|(n, k)| json!({"name": n, "from": src(sources, k)})).collect();
    json!({"kind": if set.is_empty() { "default" } else { "settings" }, "set": set, "deprecated": true, "read_only": true})
}

pub fn effective(v: &Value) -> Value {
    let vals = v.get("values").unwrap_or(&Value::Null);
    let sources = v.get("sources").unwrap_or(&Value::Null);
    let policy = v.get("policy").filter(|p| !p.is_null());
    let mut conns: Vec<Value> = vec![];
    let mut binds: Vec<Value> = vec![];

    // ---- Judge: the evaluation judge settings
    let d = |n: &str| ej::find(n).map(|x| x.default).unwrap_or("");
    let provider = val(vals, "judge_provider", d("judge_provider"));
    let model = val(vals, "judge_model", d("judge_model"));
    let base = val(vals, "judge_base_url", d("judge_base_url"));
    let key_env = val(vals, "judge_key_env", d("judge_key_env"));
    let (pin, pout) = (val(vals, "judge_price_in", "").parse::<f64>().ok(), val(vals, "judge_price_out", "").parse::<f64>().ok());
    let mode_is_content = val(vals, "evaluation_judging", d("evaluation_judging")) == "content";
    let (cprov, endpoint, class, cred) = match provider.as_str() {
        "local_ollama" => {
            let ep = if base.is_empty() { OLLAMA.to_string() } else { base.clone() };
            let cl = class_of(&ep);
            ("ollama", ep, cl, String::new())
        }
        "openai_compatible" => ("openai_compatible", base.clone(), class_of(&base), format!("env:{key_env}")),
        _ => ("anthropic", if base.is_empty() { "https://api.anthropic.com".to_string() } else { base.clone() }, "third_party", format!("env:{key_env}")),
    };
    let known = ej::price(&provider, &model, pin, pout);
    let ct = match known {
        Some((i, o)) => json!({ model.clone(): {"price_in": i, "price_out": o} }),
        None => json!({ model.clone(): {"price_in": Value::Null, "price_out": Value::Null} }),
    };
    conns.push(json!({"connection_id": "settings:judge", "name": "Evaluation judge (from settings)", "provider": cprov, "endpoint": endpoint,
        "credential": cred, "data_class": class, "models": [model.clone()], "cost_table": ct, "enabled": true, "read_only": true,
        "content_allowed": if mode_is_content && class == "third_party" { "redacted" } else { "none" },
        "incomplete": cprov == "openai_compatible" && endpoint.is_empty()}));
    let mode = val(vals, "evaluation_judging", d("evaluation_judging"));
    binds.push(json!({"role": "judge", "scope": "instance", "connection_id": "settings:judge", "model": model, "fallback": Value::Null,
        "handling": if mode == "content" { "redacted" } else { "metadata_only" }, "active": mode == "content",
        "spend_cap_usd_day": num_or_null(vals, "daily_cap_usd").as_f64().or_else(|| d("daily_cap_usd").parse::<f64>().ok()),
        "timeout_s": Value::Null,
        "source": source_of(sources, &[("CC_EVAL_JUDGE_PROVIDER", "judge_provider"), ("CC_EVAL_JUDGE_MODEL", "judge_model"), ("CC_EVAL_JUDGE_BASE_URL", "judge_base_url"),
            ("CC_EVAL_JUDGE_KEY_ENV", "judge_key_env"), ("CC_EVAL_JUDGE_PRICE_IN", "judge_price_in"), ("CC_EVAL_JUDGE_PRICE_OUT", "judge_price_out"), ("CC_EVAL_JUDGING", "evaluation_judging")])}));

    // ---- Classifier: the prompt clarity judge (a local model that classifies a prompt; it was named a "judge")
    let cd = |n: &str| iset::find(n).map(|x| x.default).unwrap_or("");
    let url = val(vals, "CC_CLARITY_JUDGE_URL", cd("CC_CLARITY_JUDGE_URL"));
    let cmodel = val(vals, "CC_CLARITY_JUDGE_MODEL", cd("CC_CLARITY_JUDGE_MODEL"));
    let tmo = val(vals, "CC_CLARITY_JUDGE_TIMEOUT_S", cd("CC_CLARITY_JUDGE_TIMEOUT_S")).parse::<f64>().ok();
    conns.push(json!({"connection_id": "settings:clarity", "name": "Prompt clarity model (from settings)", "provider": "ollama", "endpoint": url,
        "credential": "", "data_class": class_of(&url), "models": [cmodel.clone()], "cost_table": {}, "enabled": true, "read_only": true}));
    binds.push(json!({"role": "classifier", "scope": "instance", "connection_id": "settings:clarity", "model": cmodel, "fallback": Value::Null,
        "handling": "full", "active": true, "spend_cap_usd_day": Value::Null, "timeout_s": tmo,
        "source": source_of(sources, &[("CC_CLARITY_JUDGE_URL", "CC_CLARITY_JUDGE_URL"), ("CC_CLARITY_JUDGE_MODEL", "CC_CLARITY_JUDGE_MODEL"), ("CC_CLARITY_JUDGE_TIMEOUT_S", "CC_CLARITY_JUDGE_TIMEOUT_S")])}));

    // ---- Upstream: where the agents' own traffic goes
    let up = val(vals, "CC_UPSTREAM", DEFAULT_UPSTREAM);
    let host = split_url(&up).map(|(_, h)| h).unwrap_or_default();
    let (uprov, uclass) = match host.as_str() {
        "api.anthropic.com" => ("anthropic", "third_party"),
        "api.openai.com" => ("openai", "third_party"),
        h if h.ends_with("openai.azure.com") => ("azure_openai", "third_party"),
        "api.mistral.ai" => ("mistral", "third_party"),
        "openrouter.ai" => ("openrouter", "third_party"),
        _ => ("openai_compatible", if host_class(&host) == "public" { "third_party" } else { "self_hosted" }),
    };
    conns.push(json!({"connection_id": "settings:upstream", "name": "Upstream (from settings)", "provider": uprov, "endpoint": up,
        "credential": "", "credential_note": "The client's own key is passed through.", "data_class": uclass, "models": [], "cost_table": {},
        "enabled": true, "read_only": true, "provider_guessed": uprov == "openai_compatible"}));
    binds.push(json!({"role": "upstream", "scope": "instance", "connection_id": "settings:upstream", "model": "", "model_note": "The client chooses the model per request.",
        "fallback": Value::Null, "handling": "full", "active": true, "spend_cap_usd_day": Value::Null, "timeout_s": Value::Null,
        "source": source_of(sources, &[("CC_UPSTREAM", "CC_UPSTREAM")])}));

    // The guard, when the caller gave the scope's policy: shown for each binding, never enforced here.
    if let Some(p) = policy {
        for b in binds.iter_mut() {
            let cid = s(b, "connection_id").to_string();
            let cl = conns.iter().find(|c| s(c, "connection_id") == cid).map(|c| s(c, "data_class").to_string()).unwrap_or_default();
            let cconn = conns.iter().find(|c| s(c, "connection_id") == cid).cloned().unwrap_or(Value::Null);
            let g = guard::decide(s(b, "role"), &cl, b.get("handling").and_then(Value::as_str), &guard::with_connection(p, &cconn));
            b.as_object_mut().unwrap().insert("guard".into(), g);
        }
    }
    json!({"connections": conns, "bindings": binds,
           "unmapped_roles": ["compressor", "router", "embedder", "shadow"],
           "not_mapped": ["CC_PROVIDERS_FILE", "CC_UPSTREAMS_FILE", "readiness_judge (cc.config.json)"]})
}

pub fn effective_op(v: &Value) -> Value {
    effective(v)
}

/// A plain account of one role: what it uses, why, what it may see, and what happens when it fails.
pub fn explain_op(v: &Value) -> Value {
    let b = v.get("binding").unwrap_or(&Value::Null);
    let c = v.get("connection").unwrap_or(&Value::Null);
    let policy = v.get("policy").unwrap_or(&Value::Null);
    let role = s(b, "role");
    let Some(spec) = roles::role_spec(role) else {
        return json!({"lines": ["Unknown role."], "allow": false});
    };
    let mut lines: Vec<String> = vec![];
    let mut m = Map::new();
    if b.is_null() || s(b, "connection_id").is_empty() {
        lines.push(format!("{}: not bound. {}", spec.label, if spec.fail_mode == "deterministic" { "The deterministic path is used." } else { "Nothing is configured." }));
        return json!({"lines": lines, "allow": false, "bound": false});
    }
    lines.push(format!("{}: {}", spec.label, spec.summary));
    let model = s(b, "model");
    lines.push(format!("Uses connection \"{}\" ({}, {}), model {}.", s(c, "name"), s(c, "provider"), s(c, "endpoint"), if model.is_empty() { "chosen per request" } else { model }));
    if let Some(from) = b.get("source").and_then(|x| x.get("set")).and_then(Value::as_array).filter(|a| !a.is_empty()) {
        let names: Vec<&str> = from.iter().filter_map(|x| x.get("name").and_then(Value::as_str)).collect();
        lines.push(format!("Set by existing settings ({}); these still win and will be deprecated.", names.join(", ")));
    } else if b.get("source").map_or(false, |x| s(x, "kind") == "default") {
        lines.push("Using the built-in default; nothing was set.".into());
    }
    let class = s(c, "data_class");
    lines.push(format!("Data class: {}.", class.replace('_', " ")));
    let g = guard::decide(role, class, b.get("handling").and_then(Value::as_str), &guard::with_connection(policy, c));
    lines.push(format!("May be sent: {} ({}).", s(&g, "handling").replace('_', " "), s(&g, "reason")));
    let (tier, why) = recommend::recommend(role, class, model);
    if tier != "n/a" {
        lines.push(format!("Recommendation: {} - {}", tier.replace('_', " "), why));
    }
    m.insert("recommendation".into(), json!({"tier": tier, "recommended": tier == "recommended", "reason": why}));
    match b.get("fallback").filter(|f| !f.is_null()) {
        Some(f) => lines.push(format!("Fallback: {} on {}.", s(f, "model"), s(f, "connection_id"))),
        None => lines.push(match spec.fail_mode {
            "deterministic" => "If it fails: falls back to the deterministic path; the request is never blocked.".into(),
            "skip" => "If it fails: no score this time; the job is retried.".into(),
            _ => "If it fails: the caller sees the error.".into(),
        }),
    }
    if let Some(cap) = b.get("spend_cap_usd_day").and_then(Value::as_f64) {
        lines.push(format!("Daily spend cap: {cap:.2} USD."));
    }
    m.insert("lines".into(), json!(lines));
    m.insert("allow".into(), g["allow"].clone());
    m.insert("guard".into(), g);
    m.insert("bound".into(), json!(true));
    Value::Object(m)
}
