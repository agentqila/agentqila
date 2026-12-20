//! The configurable part of a judge: its definition `config`, validation, defaults, deterministic checks, what an
//! outcome means (pass, fail, actions, failure policy), data handling and the Portkey-like import and export.
//!
//! A judge version body keeps the fields the engine already uses (`prompt`, `scale`, `evidence`, `provider`, `model`, prices,
//! `labels`) and gains an optional `config` object. A body with no `config` is an `llm` judge with every default, so a judge
//! saved before this existed validates and behaves exactly as it did. Everything here is a pure function of JSON: no clock,
//! no database, no socket. Python stores rows and calls these ops; it never decides.

use serde_json::{json, Map, Value};

use super::{num, s, strs};
use crate::eval::dataset::canonical_json;

pub const KINDS: [&str; 4] = ["llm", "builtin_clone", "deterministic", "webhook"];
pub const CHECK_TYPES: [&str; 7] = ["regex", "contains", "length", "json_valid", "json_schema", "pii", "secret"];
pub const TARGETS: [&str; 4] = ["input", "output", "context", "tool_calls"];
pub const LEVELS: [&str; 3] = ["run", "step", "tool_call"];
pub const FAILURE_POLICIES: [&str; 2] = ["fail_open", "fail_closed"];
pub const RUN_MODES: [&str; 2] = ["live", "test"];
pub const RESULT_STORAGE: [&str; 2] = ["score_only", "score_and_reason"];
pub const CONTAINS_OPS: [&str; 3] = ["any", "all", "none"];
pub const LENGTH_UNITS: [&str; 2] = ["chars", "words"];
/// `(id, available, why not)`. A block action needs the proxy to wait for a judge; it does not, so it is listed and refused.
pub const ACTIONS: [(&str, bool, &str); 5] = [
    ("flag", true, ""),
    ("tag", true, ""),
    ("alert", true, ""),
    ("block_input", false, "the proxy does not call a judge before a request yet"),
    ("block_output", false, "the proxy does not call a judge before a reply is returned yet"),
];
/// `(id, available, why not)`.
pub const MODES: [(&str, bool, &str); 2] = [("async", true, ""), ("sync", false, "judges run after a run finishes; there is no inline path yet")];
pub const MAX_TAGS: usize = 10;
pub const MAX_PATTERN: usize = 500;
pub const MAX_WORDS: usize = 50;
pub const MAX_SCHEMA_BYTES: usize = 8_000;
pub const DEFAULT_THRESHOLD: f64 = 0.5;
pub const DEFAULT_TIMEOUT_MS: i64 = 30_000;
pub const MAX_RETRIES: i64 = 3;

fn err(errs: &mut Vec<Value>, field: &str, code: &str, msg: &str) {
    errs.push(json!({"field": field, "code": code, "message": msg}));
}

/// The kind of a body: `config.kind`, `llm` when absent.
pub fn kind_of(body: &Value) -> &str {
    body.get("config").and_then(|c| c.get("kind")).and_then(Value::as_str).unwrap_or("llm")
}

/// True for a judge that never calls a model (nothing to reserve, nothing to price).
pub fn is_free(body: &Value) -> bool {
    matches!(kind_of(body), "deterministic" | "webhook")
}

/// Whether a text can be a pattern: bounded and compiling under a size limit (the engine is linear time).
fn regex_ok(p: &str, ci: bool) -> bool {
    p.len() <= MAX_PATTERN && regex::RegexBuilder::new(p).case_insensitive(ci).size_limit(1 << 20).build().is_ok()
}

fn host_of(url: &str) -> Option<&str> {
    let rest = url.strip_prefix("https://")?;
    let host = rest.split(['/', '?', '#']).next()?;
    if host.is_empty() || host.contains('@') || host.chars().any(char::is_whitespace) {
        return None;
    }
    Some(host.split(':').next().unwrap_or(host))
}

/// A literal private or loopback address or an internal name is refused outright (a registry of hosts is the policy's job).
fn private_host(h: &str) -> bool {
    let h = h.to_ascii_lowercase();
    h == "localhost" || h.ends_with(".local") || h.ends_with(".internal") || h.starts_with("127.") || h.starts_with("10.")
        || h.starts_with("192.168.") || h.starts_with("169.254.") || h == "0.0.0.0" || h == "[::1]"
        || (h.starts_with("172.") && h.split('.').nth(1).and_then(|x| x.parse::<u8>().ok()).map_or(false, |x| (16..=31).contains(&x)))
}

fn validate_check(c: &Value, errs: &mut Vec<Value>) {
    let ty = s(c, "type");
    if !CHECK_TYPES.contains(&ty) {
        return err(errs, "config.check.type", "bad_check", "Pick a check type from the list.");
    }
    if !TARGETS.contains(&s(c, "target")) {
        err(errs, "config.check.target", "bad_target", "Pick what the check reads: input, output, context or tool_calls.");
    }
    let ci = c.get("case_insensitive").and_then(Value::as_bool).unwrap_or(false);
    match ty {
        "regex" => {
            if !regex_ok(s(c, "pattern"), ci) || s(c, "pattern").is_empty() {
                err(errs, "config.check.pattern", "bad_pattern", "The pattern must compile and be at most 500 characters.");
            }
            if !["match", "not_match"].contains(&s(c, "must")) {
                err(errs, "config.check.must", "bad_must", "Say whether the text must match or must not match.");
            }
        }
        "contains" => {
            let w = strs(c, "words");
            if w.is_empty() || w.len() > MAX_WORDS || w.iter().any(|x| x.is_empty() || x.chars().count() > 200) {
                err(errs, "config.check.words", "bad_words", "Give 1 to 50 words or phrases of at most 200 characters.");
            }
            if !CONTAINS_OPS.contains(&s(c, "operator")) {
                err(errs, "config.check.operator", "bad_operator", "Pick any, all or none.");
            }
        }
        "length" => {
            if !LENGTH_UNITS.contains(&s(c, "unit")) {
                err(errs, "config.check.unit", "bad_unit", "Pick chars or words.");
            }
            let (mn, mx) = (num(c, "min"), num(c, "max"));
            let ok = |x: Option<f64>| x.map_or(true, |v| v.is_finite() && v >= 0.0 && v.fract() == 0.0);
            if !(ok(mn) && ok(mx)) || (mn.is_none() && mx.is_none()) || (mn.is_some() && mx.is_some() && mn > mx) {
                err(errs, "config.check.min", "bad_range", "Give a whole-number minimum and/or maximum, minimum not above maximum.");
            }
        }
        "json_schema" => {
            let sch = c.get("schema").cloned().unwrap_or(Value::Null);
            if !sch.is_object() || sch.to_string().len() > MAX_SCHEMA_BYTES {
                err(errs, "config.check.schema", "bad_schema", "Give a JSON schema object of at most 8000 characters.");
            }
        }
        _ => {}
    }
}

/// Every problem with `body.config` (empty means valid or absent). Codes are stable and carry no judged text.
pub fn validate_config(body: &Value) -> Vec<Value> {
    let mut errs = Vec::new();
    let Some(cfg) = body.get("config") else { return errs };
    if !cfg.is_object() {
        err(&mut errs, "config", "bad_config", "The configuration is an object.");
        return errs;
    }
    let kind = kind_of(body);
    if !KINDS.contains(&kind) {
        err(&mut errs, "config.kind", "bad_kind", "Pick llm, builtin_clone, deterministic or webhook.");
    }
    if kind == "deterministic" {
        match cfg.get("check") {
            Some(c) if c.is_object() => validate_check(c, &mut errs),
            _ => err(&mut errs, "config.check", "required", "A deterministic judge needs a check."),
        }
    }
    if kind == "webhook" {
        let w = cfg.get("webhook").cloned().unwrap_or(Value::Null);
        match host_of(s(&w, "url")) {
            None => err(&mut errs, "config.webhook.url", "bad_url", "The webhook must be an https URL with no credentials."),
            Some(h) if private_host(h) => err(&mut errs, "config.webhook.url", "private_host", "A private or internal address cannot be a webhook."),
            _ => {}
        }
        let name = s(&w, "secret_env");
        if !name.is_empty() && !(name.len() <= 64 && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')) {
            err(&mut errs, "config.webhook.secret_env", "bad_env_name", "Give the NAME of the environment variable that holds the signing secret.");
        }
    }
    if let Some(t) = cfg.get("pass_threshold") {
        if !t.as_f64().map_or(false, |x| x.is_finite() && (0.0..=1.0).contains(&x)) {
            err(&mut errs, "config.pass_threshold", "bad_threshold", "The pass threshold is a number from 0 to 1.");
        }
    }
    if let Some(p) = cfg.get("sample_pct_default") {
        if !p.as_f64().map_or(false, |x| x.is_finite() && (0.0..=100.0).contains(&x)) {
            err(&mut errs, "config.sample_pct_default", "bad_percent", "Sampling is a number from 0 to 100.");
        }
    }
    let tags = strs(cfg, "tags");
    if tags.len() > MAX_TAGS || tags.iter().any(|t| t.is_empty() || t.chars().count() > 30) {
        err(&mut errs, "config.tags", "bad_tags", "At most 10 tags of 1 to 30 characters.");
    }
    if s(cfg, "team").chars().count() > 60 {
        err(&mut errs, "config.team", "too_long", "A team name is at most 60 characters.");
    }
    if let Some(a) = cfg.get("applies_to") {
        let level = if s(a, "level").is_empty() { "run" } else { s(a, "level") };
        if !LEVELS.contains(&level) {
            err(&mut errs, "config.applies_to.level", "bad_level", "Pick run, step or tool_call.");
        } else if level != "run" {
            err(&mut errs, "config.applies_to.level", "level_unavailable", "Only run-level judging is available: judges run after a run finishes.");
        }
        for k in ["agents", "applications", "models", "tags"] {
            let v = strs(a, k);
            if v.len() > 50 || v.iter().any(|x| x.is_empty() || x.chars().count() > 100) {
                err(&mut errs, &format!("config.applies_to.{k}"), "bad_filter", "At most 50 values of 1 to 100 characters.");
            }
        }
    }
    if let Some(a) = cfg.get("actions") {
        let tagged = strs(a, "on_fail").iter().chain(strs(a, "on_pass").iter()).any(|x| x == "tag");
        for (k, only_tag) in [("on_fail", false), ("on_pass", true)] {
            for x in strs(a, k) {
                match ACTIONS.iter().find(|d| d.0 == x) {
                    None => err(&mut errs, &format!("config.actions.{k}"), "bad_action", &format!("'{x}' is not an action.")),
                    Some(d) if !d.1 => err(&mut errs, &format!("config.actions.{k}"), "action_unavailable", d.2),
                    Some(d) if only_tag && d.0 != "tag" => err(&mut errs, &format!("config.actions.{k}"), "bad_action", "After a pass only tag is available."),
                    _ => {}
                }
            }
        }
        let tag = s(a, "tag");
        if tagged && !(tag.len() <= 40 && !tag.is_empty() && tag.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || "_:-".contains(c))) {
            err(&mut errs, "config.actions.tag", "bad_tag", "A tag action needs a tag of lower-case letters, digits, _ : - (at most 40).");
        }
    }
    let mode = if s(cfg, "mode").is_empty() { "async" } else { s(cfg, "mode") };
    match MODES.iter().find(|m| m.0 == mode) {
        None => err(&mut errs, "config.mode", "bad_mode", "Pick async or sync."),
        Some(m) if !m.1 => err(&mut errs, "config.mode", "mode_unavailable", m.2),
        _ => {}
    }
    if let Some(sp) = cfg.get("spend") {
        if let Some(c) = sp.get("daily_cap_usd") {
            if !c.as_f64().map_or(false, |x| x.is_finite() && x > 0.0 && x <= 1000.0) {
                err(&mut errs, "config.spend.daily_cap_usd", "bad_cap", "A judge cap is above 0 and at most $1000 a day.");
            }
        }
        if let Some(t) = sp.get("timeout_ms") {
            if !t.as_i64().map_or(false, |x| (500..=120_000).contains(&x)) {
                err(&mut errs, "config.spend.timeout_ms", "bad_timeout", "The timeout is 500 to 120000 ms.");
            }
        }
    }
    if let Some(m) = cfg.get("run_mode") {
        if !m.as_str().map_or(false, |x| RUN_MODES.contains(&x)) {
            err(&mut errs, "config.run_mode", "bad_run_mode", "Pick live or test.");
        }
    }
    if let Some(r) = cfg.get("redact") {
        if r.get("secrets").and_then(Value::as_bool) == Some(false) {
            err(&mut errs, "config.redact.secrets", "secrets_always", "Secrets are always removed before anything reaches a judge.");
        }
    }
    if let Some(r) = cfg.get("result_storage") {
        if !r.as_str().map_or(false, |x| RESULT_STORAGE.contains(&x)) {
            err(&mut errs, "config.result_storage", "bad_storage", "Pick score_only or score_and_reason.");
        }
    }
    if let Some(rel) = cfg.get("reliability") {
        if let Some(r) = rel.get("retries") {
            if !r.as_i64().map_or(false, |x| (0..=MAX_RETRIES).contains(&x)) {
                err(&mut errs, "config.reliability.retries", "bad_retries", "Retries are 0 to 3.");
            }
        }
        if let Some(p) = rel.get("failure_policy") {
            if !p.as_str().map_or(false, |x| FAILURE_POLICIES.contains(&x)) {
                err(&mut errs, "config.reliability.failure_policy", "bad_policy", "Pick fail_open or fail_closed.");
            }
        }
        if let Some(m) = rel.get("fallback_model").and_then(Value::as_str) {
            if !m.is_empty() && model_price("anthropic", m).is_none() {
                err(&mut errs, "config.reliability.fallback_model", "unknown_model", "The fallback model must be a model with a known price.");
            }
        }
    }
    if let Some(b) = cfg.get("breach") {
        let ok = b.get("min_pass_rate").and_then(Value::as_f64).map_or(false, |x| (0.0..=1.0).contains(&x))
            && b.get("min_samples").and_then(Value::as_i64).map_or(false, |x| (1..=100_000).contains(&x));
        if !ok {
            err(&mut errs, "config.breach", "bad_breach", "Give a minimum pass rate from 0 to 1 and a minimum sample count.");
        }
        // alert destinations are connector ids (Integrations > alert connectors): a breach is sent through them, nowhere else
        if let Some(ids) = b.get("connector_ids") {
            let good = ids.as_array().map_or(false, |a| {
                a.len() <= 5 && a.iter().all(|x| x.as_str().map_or(false, |t| (1..=64).contains(&t.len()) && t.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')))
            });
            if !good {
                err(&mut errs, "config.breach.connector_ids", "bad_connector_ids", "Name up to 5 alert connectors by their id.");
            }
        }
    }
    errs
}

/// `(in, out)` USD per million tokens for a catalogue model.
pub fn model_price(provider: &str, model: &str) -> Option<(f64, f64)> {
    cc_safety::eval_judging::price(provider, model, None, None)
}

/// The model catalogue the editor's dropdown is built from: only models whose price is known (a cap needs a price).
pub fn model_catalogue() -> Vec<Value> {
    cc_safety::eval_judging::known_models()
        .into_iter()
        .filter_map(|m| model_price("anthropic", m).map(|(i, o)| json!({"provider": "anthropic", "model": m, "price_in_per_mtok": i, "price_out_per_mtok": o})))
        .collect()
}

/// Fixed-set values and limits of the definition, for the editor (dropdowns come from here, never from the page).
pub fn schema() -> Value {
    json!({
        "kinds": KINDS, "check_types": CHECK_TYPES, "check_targets": TARGETS, "levels": LEVELS,
        "failure_policies": FAILURE_POLICIES, "run_modes": RUN_MODES, "result_storage": RESULT_STORAGE,
        "contains_operators": CONTAINS_OPS, "length_units": LENGTH_UNITS, "regex_musts": ["match", "not_match"],
        "actions": ACTIONS.iter().map(|a| json!({"id": a.0, "available": a.1, "reason": a.2})).collect::<Vec<_>>(),
        "modes": MODES.iter().map(|a| json!({"id": a.0, "available": a.1, "reason": a.2})).collect::<Vec<_>>(),
        "models": model_catalogue(),
        "defaults": {"pass_threshold": DEFAULT_THRESHOLD, "timeout_ms": DEFAULT_TIMEOUT_MS, "mode": "async", "run_mode": "live",
            "failure_policy": "fail_open", "result_storage": "score_only", "retries": 2, "redact": {"secrets": true, "pii": true}},
        "limits": {"max_tags": MAX_TAGS, "max_pattern_chars": MAX_PATTERN, "max_retries": MAX_RETRIES, "max_words": MAX_WORDS, "max_schema_bytes": MAX_SCHEMA_BYTES},
    })
}

/// Placeholders may be written `{{name}}` (the style other tools use); the engine renders `{name}`. Only the five known
/// names are rewritten, so a JSON example with braces in a prompt is untouched.
pub fn normalize_prompt(p: &str) -> String {
    let mut out = p.to_string();
    for k in super::defs::PLACEHOLDERS {
        out = out.replace(&format!("{{{{{k}}}}}"), &format!("{{{k}}}"));
        out = out.replace(&format!("{{{{ {k} }}}}"), &format!("{{{k}}}"));
    }
    out
}

/// A body ready to validate: prompt placeholders normalised, a catalogue model's price filled in, the evidence of a
/// non-model judge derived from what its check reads, defaults written down so the stored (and hashed) body is explicit.
pub fn normalize_body(body: &Value) -> Value {
    let mut b = body.clone();
    let Some(o) = b.as_object_mut() else { return b };
    if let Some(p) = o.get("prompt").and_then(Value::as_str) {
        let n = normalize_prompt(p);
        o.insert("prompt".into(), json!(n));
    }
    let kind = kind_of(body).to_string();
    if kind == "deterministic" || kind == "webhook" {
        let target = body.get("config").and_then(|c| c.get("check")).map(|c| s(c, "target").to_string()).unwrap_or_default();
        let ev = match (kind.as_str(), target.as_str()) {
            ("deterministic", "input") => vec!["input"],
            ("deterministic", "context") => vec!["retrieval_context"],
            ("deterministic", "tool_calls") => vec!["tool_calls"],
            ("deterministic", _) => vec!["response"],
            _ => vec![],
        };
        if kind == "deterministic" || !body.get("evidence").map_or(false, |e| e.as_array().map_or(false, |a| !a.is_empty())) {
            o.insert("evidence".into(), json!(if ev.is_empty() { vec!["input", "response"] } else { ev }));
        }
        o.entry("scale").or_insert(json!("binary"));
        o.entry("provider").or_insert(json!("default"));
        o.entry("prompt").or_insert(json!("(not used: this judge makes no model call)"));
    } else if s(body, "provider") == "anthropic" && !s(body, "model").is_empty() && num(body, "price_in_per_mtok").is_none() {
        if let Some((i, out)) = model_price("anthropic", s(body, "model")) {
            o.insert("price_in_per_mtok".into(), json!(i));
            o.insert("price_out_per_mtok".into(), json!(out));
        }
    }
    b
}

// ---------------------------------------------------------------------------------------------- deterministic checks

fn text_of<'a>(texts: &'a Value, target: &str) -> &'a str {
    texts.get(target).and_then(Value::as_str).unwrap_or("")
}

fn json_type_ok(v: &Value, t: &str) -> bool {
    match t {
        "string" => v.is_string(),
        "number" => v.is_number(),
        "integer" => v.as_i64().is_some() || v.as_f64().map_or(false, |f| f.fract() == 0.0),
        "boolean" => v.is_boolean(),
        "array" => v.is_array(),
        "object" => v.is_object(),
        "null" => v.is_null(),
        _ => false,
    }
}

/// A small JSON Schema subset: type, enum, required, properties, items, minimum, maximum, minLength, maxLength, minItems, maxItems.
pub fn schema_ok(v: &Value, sch: &Value, depth: usize) -> bool {
    if depth > 8 {
        return false;
    }
    if let Some(t) = sch.get("type") {
        let ok = match t {
            Value::String(x) => json_type_ok(v, x),
            Value::Array(a) => a.iter().filter_map(Value::as_str).any(|x| json_type_ok(v, x)),
            _ => false,
        };
        if !ok {
            return false;
        }
    }
    if let Some(Value::Array(e)) = sch.get("enum") {
        if !e.contains(v) {
            return false;
        }
    }
    if let (Some(x), Some(m)) = (v.as_f64(), sch.get("minimum").and_then(Value::as_f64)) {
        if x < m {
            return false;
        }
    }
    if let (Some(x), Some(m)) = (v.as_f64(), sch.get("maximum").and_then(Value::as_f64)) {
        if x > m {
            return false;
        }
    }
    if let Some(st) = v.as_str() {
        let n = st.chars().count() as u64;
        if sch.get("minLength").and_then(Value::as_u64).map_or(false, |m| n < m) || sch.get("maxLength").and_then(Value::as_u64).map_or(false, |m| n > m) {
            return false;
        }
    }
    if let Some(a) = v.as_array() {
        let n = a.len() as u64;
        if sch.get("minItems").and_then(Value::as_u64).map_or(false, |m| n < m) || sch.get("maxItems").and_then(Value::as_u64).map_or(false, |m| n > m) {
            return false;
        }
        if let Some(it) = sch.get("items") {
            if !a.iter().all(|x| schema_ok(x, it, depth + 1)) {
                return false;
            }
        }
    }
    if let Some(o) = v.as_object() {
        if let Some(Value::Array(req)) = sch.get("required") {
            if !req.iter().filter_map(Value::as_str).all(|k| o.contains_key(k)) {
                return false;
            }
        }
        if let Some(Value::Object(props)) = sch.get("properties") {
            for (k, ps) in props {
                if let Some(x) = o.get(k) {
                    if !schema_ok(x, ps, depth + 1) {
                        return false;
                    }
                }
            }
        }
    }
    true
}

/// Run a deterministic check on texts `{input, output, context, tool_calls}`. `score` is 1.0 or 0.0; `code` says why
/// (stable, content-free). An uncompilable pattern is `unscored`, never a pass.
pub fn run_check(check: &Value, texts: &Value) -> Value {
    let target = s(check, "target");
    let text = text_of(texts, target);
    let ci = check.get("case_insensitive").and_then(Value::as_bool).unwrap_or(false);
    let (pass, code): (Option<bool>, &str) = match s(check, "type") {
        "regex" => match regex::RegexBuilder::new(s(check, "pattern")).case_insensitive(ci).size_limit(1 << 20).build() {
            Ok(r) if s(check, "pattern").len() <= MAX_PATTERN => {
                let m = r.is_match(text);
                if s(check, "must") == "not_match" { (Some(!m), if m { "regex_matched" } else { "ok" }) } else { (Some(m), if m { "ok" } else { "regex_no_match" }) }
            }
            _ => (None, "bad_pattern"),
        },
        "contains" => {
            let words = strs(check, "words");
            let hay = if ci { text.to_lowercase() } else { text.to_string() };
            let has = |w: &String| if ci { hay.contains(&w.to_lowercase()) } else { hay.contains(w.as_str()) };
            match s(check, "operator") {
                "any" => (Some(words.iter().any(has)), if words.iter().any(has) { "ok" } else { "contains_missing" }),
                "all" => (Some(words.iter().all(has)), if words.iter().all(has) { "ok" } else { "contains_missing" }),
                "none" => (Some(!words.iter().any(has)), if words.iter().any(has) { "contains_forbidden" } else { "ok" }),
                _ => (None, "bad_operator"),
            }
        }
        "length" => {
            let n = if s(check, "unit") == "words" { text.split_whitespace().count() } else { text.chars().count() } as f64;
            let low = num(check, "min").map_or(true, |m| n >= m);
            let high = num(check, "max").map_or(true, |m| n <= m);
            (Some(low && high), if !low { "too_short" } else if !high { "too_long" } else { "ok" })
        }
        "json_valid" => match serde_json::from_str::<Value>(text.trim()) {
            Ok(_) => (Some(true), "ok"),
            Err(_) => (Some(false), "not_json"),
        },
        "json_schema" => match serde_json::from_str::<Value>(text.trim()) {
            Ok(v) => {
                let ok = schema_ok(&v, check.get("schema").unwrap_or(&Value::Null), 0);
                (Some(ok), if ok { "ok" } else { "schema_mismatch" })
            }
            Err(_) => (Some(false), "not_json"),
        },
        "pii" | "secret" => {
            let scan = cc_safety::SafetyScanner::new().scan(text);
            let n = if s(check, "type") == "pii" { scan.pii.len() } else { scan.secrets.len() };
            (Some(n == 0), if n == 0 { "ok" } else if s(check, "type") == "pii" { "pii_found" } else { "secret_found" })
        }
        _ => (None, "bad_check"),
    };
    match pass {
        Some(p) => json!({"scored": true, "score": if p { 1.0 } else { 0.0 }, "code": code}),
        None => json!({"scored": false, "score": null, "code": code}),
    }
}

pub fn check_op(v: &Value) -> Result<Value, String> {
    let c = v.get("check").ok_or("check needs a 'check'")?;
    let t = v.get("texts").ok_or("check needs 'texts'")?;
    Ok(run_check(c, t))
}

// ---------------------------------------------------------------------------------------------- outcomes

/// The effective settings of a body with every default written in (the engine reads this, never the raw body).
pub fn effective(body: &Value) -> Value {
    let c = body.get("config").cloned().unwrap_or_else(|| json!({}));
    let g = |k: &str| c.get(k).cloned().unwrap_or(Value::Null);
    let rel = c.get("reliability").cloned().unwrap_or_else(|| json!({}));
    let spend = c.get("spend").cloned().unwrap_or_else(|| json!({}));
    let red = c.get("redact").cloned().unwrap_or_else(|| json!({}));
    let act = c.get("actions").cloned().unwrap_or_else(|| json!({}));
    json!({
        "kind": kind_of(body),
        "free": is_free(body),
        "pass_threshold": g("pass_threshold").as_f64().unwrap_or(DEFAULT_THRESHOLD),
        "mode": g("mode").as_str().unwrap_or("async"),
        "run_mode": g("run_mode").as_str().unwrap_or("live"),
        "retries": rel.get("retries").and_then(Value::as_i64).unwrap_or(2),
        "failure_policy": rel.get("failure_policy").and_then(Value::as_str).unwrap_or("fail_open"),
        "fallback_model": rel.get("fallback_model").and_then(Value::as_str).unwrap_or(""),
        "timeout_ms": spend.get("timeout_ms").and_then(Value::as_i64).unwrap_or(DEFAULT_TIMEOUT_MS),
        "daily_cap_usd": spend.get("daily_cap_usd").cloned().unwrap_or(Value::Null),
        "redact_pii": red.get("pii").and_then(Value::as_bool).unwrap_or(true),
        "result_storage": g("result_storage").as_str().unwrap_or("score_only"),
        "on_fail": strs(&act, "on_fail"), "on_pass": strs(&act, "on_pass"), "tag": s(&act, "tag"),
        "sample_pct_default": g("sample_pct_default"),
        "tags": strs(&c, "tags"), "team": s(&c, "team"),
        "breach": c.get("breach").cloned().unwrap_or(Value::Null),
        "applies_to": c.get("applies_to").cloned().unwrap_or(Value::Null),
    })
}

pub fn effective_op(v: &Value) -> Result<Value, String> {
    Ok(effective(v.get("body").ok_or("effective needs a 'body'")?))
}

/// What one finished execution means. `score` is 0..1 or null; `error` is a failure code or empty. A test-mode judge
/// scores but takes no action. A failure under `fail_closed` counts as a fail (its fail actions run); under `fail_open`
/// (the default) it does not.
pub fn outcome(body: &Value, score: Option<f64>, error: &str) -> Value {
    let e = effective(body);
    let threshold = e["pass_threshold"].as_f64().unwrap_or(DEFAULT_THRESHOLD);
    let strs_of = |k: &str| e[k].as_array().cloned().unwrap_or_default();
    let suppressed = e["run_mode"] == "test";
    let (verdict, passed, actions): (&str, Option<bool>, Vec<Value>) = match (score, error.is_empty()) {
        (Some(x), true) => {
            let p = x >= threshold - 1e-12;
            (if p { "pass" } else { "fail" }, Some(p), if p { strs_of("on_pass") } else { strs_of("on_fail") })
        }
        (_, false) if e["failure_policy"] == "fail_closed" => ("error_closed", Some(false), strs_of("on_fail")),
        (_, false) => ("error_open", None, vec![]),
        (None, true) => ("unscored", None, vec![]),
    };
    let actions: Vec<Value> = if suppressed { vec![] } else { actions };
    json!({"verdict": verdict, "passed": passed, "threshold": threshold, "actions": actions,
        "tag": if actions.iter().any(|a| a == "tag") { json!(e["tag"]) } else { Value::Null }, "suppressed": suppressed,
        "store_reason": e["result_storage"] == "score_and_reason"})
}

pub fn outcome_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("outcome needs a 'body'")?;
    Ok(outcome(body, num(v, "score").filter(|x| x.is_finite()), s(v, "error")))
}

/// Whether a run's facts match the judge's `applies_to` (empty lists match everything).
pub fn applies_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("applies needs a 'body'")?;
    let facts = v.get("facts").cloned().unwrap_or(Value::Null);
    let a = body.get("config").and_then(|c| c.get("applies_to")).cloned().unwrap_or(Value::Null);
    let miss = |k: &str, fact: &str| {
        let want = strs(&a, k);
        !want.is_empty() && !want.iter().any(|w| w == s(&facts, fact))
    };
    let tags = strs(&facts, "tags");
    let want_tags = strs(&a, "tags");
    let tag_miss = !want_tags.is_empty() && !want_tags.iter().any(|w| tags.contains(w));
    let ok = !(miss("agents", "agent") || miss("applications", "application_id") || miss("models", "model") || tag_miss);
    Ok(json!({"applies": ok}))
}

/// Texts a judge may be shown: only the evidence kinds its definition names, in the order of `evidence`. Everything else is
/// withheld before redaction, so a judge that does not read tool calls never receives them.
pub fn evidence_plan_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("evidence_plan needs a 'body'")?;
    let ev = strs(body, "evidence");
    let e = effective(body);
    Ok(json!({
        "input": ev.iter().any(|x| x == "input"), "output": ev.iter().any(|x| x == "response"),
        "context": ev.iter().any(|x| x == "retrieval_context"), "tool_calls": ev.iter().any(|x| x == "tool_calls"),
        "redact_secrets": true, "redact_pii": e["redact_pii"],
    }))
}

/// Redact for a judge: secrets always, PII when asked. `text` in, `{text, secrets, pii}` out. The marker replaces the
/// matched span; counts only are reported.
pub fn redact_op(v: &Value) -> Result<Value, String> {
    let text = s(v, "text");
    let pii = v.get("pii").and_then(Value::as_bool).unwrap_or(true);
    let sc = cc_safety::SafetyScanner::new();
    let (after_secrets, r1) = sc.scan_and_redact_secrets(text);
    let (out, pii_n) = if pii {
        let (o, r2) = sc.scan_and_redact_pii(&after_secrets);
        (o, r2.pii.len())
    } else {
        (after_secrets, 0)
    };
    Ok(json!({"text": out, "secrets": r1.secrets.len(), "pii": pii_n}))
}

// ---------------------------------------------------------------------------------------------- import and export

pub const EXPORT_FORMAT: &str = "cc.judge/1";

/// A judge as a portable JSON document (Portkey-config-like: a named definition with typed checks and actions). Prompts are
/// configuration and are included; no run text, no key and no id of a workspace is.
pub fn export_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("export needs a 'body'")?;
    let e = effective(body);
    let cfg = body.get("config").cloned().unwrap_or_else(|| json!({}));
    let mut judge = Map::new();
    judge.insert("kind".into(), json!(e["kind"]));
    for k in ["prompt", "scale", "evidence", "provider", "model", "labels"] {
        if let Some(x) = body.get(k) {
            judge.insert(k.into(), x.clone());
        }
    }
    if let Value::Object(c) = cfg {
        for (k, x) in c {
            if k != "kind" {
                judge.insert(k, x);
            }
        }
    }
    Ok(json!({"format": EXPORT_FORMAT, "name": s(v, "name"), "slug": s(v, "slug"), "description": s(v, "description"), "judge": judge}))
}

/// The other direction: a document to `{name, slug, description, body}`, normalised. Nothing is stored; the caller validates.
pub fn import_op(v: &Value) -> Result<Value, String> {
    let doc = v.get("document").ok_or("import needs a 'document'")?;
    if s(doc, "format") != EXPORT_FORMAT {
        return Err(format!("unknown format '{}': expected {EXPORT_FORMAT}", s(doc, "format")));
    }
    let j = doc.get("judge").and_then(Value::as_object).ok_or("the document has no 'judge' object")?;
    let mut body = Map::new();
    let mut cfg = Map::new();
    for (k, x) in j {
        match k.as_str() {
            "prompt" | "scale" | "evidence" | "provider" | "model" | "labels" | "price_in_per_mtok" | "price_out_per_mtok" => {
                body.insert(k.clone(), x.clone());
            }
            _ => {
                cfg.insert(k.clone(), x.clone());
            }
        }
    }
    body.insert("config".into(), Value::Object(cfg));
    Ok(json!({"name": s(doc, "name"), "slug": s(doc, "slug"), "description": s(doc, "description"), "body": normalize_body(&Value::Object(body))}))
}

/// Field-level difference of two bodies, for the history view: `[{path, before, after}]` (configuration only).
pub fn diff_op(v: &Value) -> Result<Value, String> {
    fn flat(prefix: &str, v: &Value, out: &mut Vec<(String, Value)>) {
        match v {
            Value::Object(m) => {
                for (k, x) in m {
                    flat(&if prefix.is_empty() { k.clone() } else { format!("{prefix}.{k}") }, x, out);
                }
            }
            other => out.push((prefix.to_string(), other.clone())),
        }
    }
    let (a, b) = (v.get("before").ok_or("diff needs 'before'")?, v.get("after").ok_or("diff needs 'after'")?);
    let (mut fa, mut fb) = (Vec::new(), Vec::new());
    flat("", a, &mut fa);
    flat("", b, &mut fb);
    let mut paths: Vec<String> = fa.iter().chain(fb.iter()).map(|x| x.0.clone()).collect();
    paths.sort();
    paths.dedup();
    let get = |f: &Vec<(String, Value)>, p: &str| f.iter().find(|x| x.0 == p).map(|x| x.1.clone());
    let changes: Vec<Value> = paths
        .into_iter()
        .filter_map(|p| {
            let (x, y) = (get(&fa, &p), get(&fb, &p));
            (x != y).then(|| json!({"path": p, "before": x.unwrap_or(Value::Null), "after": y.unwrap_or(Value::Null)}))
        })
        .collect();
    Ok(json!({"changed": !changes.is_empty(), "changes": changes, "hash_before": super::defs::body_hash(a), "hash_after": super::defs::body_hash(b)}))
}

/// Used by tests and by `diff`: a canonical form that ignores key order.
pub fn canonical(v: &Value) -> String {
    canonical_json(v)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn det(check: Value) -> Value {
        json!({"scale": "binary", "config": {"kind": "deterministic", "check": check}})
    }

    #[test]
    fn a_body_with_no_config_is_unchanged_and_an_llm_judge() {
        assert!(validate_config(&json!({"prompt": "x"})).is_empty());
        assert_eq!(kind_of(&json!({})), "llm");
        assert!(!is_free(&json!({})));
    }

    #[test]
    fn unavailable_actions_modes_and_levels_are_refused_with_a_reason() {
        let b = json!({"config": {"actions": {"on_fail": ["block_output"]}, "mode": "sync", "applies_to": {"level": "step"}}});
        let codes: Vec<String> = validate_config(&b).iter().map(|e| e["code"].as_str().unwrap().to_string()).collect();
        for c in ["action_unavailable", "mode_unavailable", "level_unavailable"] {
            assert!(codes.contains(&c.to_string()), "{c} in {codes:?}");
        }
    }

    #[test]
    fn tag_needs_a_tag_threshold_and_caps_are_bounded() {
        let b = json!({"config": {"actions": {"on_fail": ["tag"]}, "pass_threshold": 1.5, "spend": {"daily_cap_usd": 0, "timeout_ms": 5}}});
        let codes: Vec<String> = validate_config(&b).iter().map(|e| e["code"].as_str().unwrap().to_string()).collect();
        for c in ["bad_tag", "bad_threshold", "bad_cap", "bad_timeout"] {
            assert!(codes.contains(&c.to_string()), "{c} in {codes:?}");
        }
    }

    #[test]
    fn secrets_cannot_be_left_in() {
        let b = json!({"config": {"redact": {"secrets": false}}});
        assert!(validate_config(&b).iter().any(|e| e["code"] == "secrets_always"));
    }

    #[test]
    fn webhook_must_be_public_https() {
        for (u, ok) in [("https://hooks.example.com/check", true), ("http://hooks.example.com", false), ("https://localhost/x", false),
                        ("https://10.0.0.5/x", false), ("https://user:pw@example.com", false), ("https://172.20.1.1/", false)] {
            let b = json!({"config": {"kind": "webhook", "webhook": {"url": u}}});
            assert_eq!(validate_config(&b).is_empty(), ok, "{u}");
        }
    }

    #[test]
    fn regex_contains_length_checks() {
        let t = json!({"output": "Hello World 42", "input": "q"});
        let r = |c: Value| run_check(&c, &t);
        assert_eq!(r(json!({"type": "regex", "target": "output", "pattern": r"\d+", "must": "match"}))["score"], 1.0);
        assert_eq!(r(json!({"type": "regex", "target": "output", "pattern": r"\d+", "must": "not_match"}))["score"], 0.0);
        assert_eq!(r(json!({"type": "regex", "target": "output", "pattern": "(", "must": "match"}))["scored"], false);
        assert_eq!(r(json!({"type": "contains", "target": "output", "words": ["hello"], "operator": "all", "case_insensitive": true}))["score"], 1.0);
        assert_eq!(r(json!({"type": "contains", "target": "output", "words": ["secret"], "operator": "none"}))["score"], 1.0);
        assert_eq!(r(json!({"type": "length", "target": "output", "unit": "words", "max": 2}))["code"], "too_long");
        assert_eq!(r(json!({"type": "length", "target": "input", "unit": "chars", "min": 5}))["code"], "too_short");
    }

    #[test]
    fn json_checks_and_schema_subset() {
        let sch = json!({"type": "object", "required": ["a"], "properties": {"a": {"type": "integer", "minimum": 1}, "b": {"enum": ["x", "y"]}}});
        let c = json!({"type": "json_schema", "target": "output", "schema": sch});
        assert_eq!(run_check(&c, &json!({"output": "{\"a\": 2, \"b\": \"x\"}"}))["score"], 1.0);
        assert_eq!(run_check(&c, &json!({"output": "{\"a\": 0}"}))["code"], "schema_mismatch");
        assert_eq!(run_check(&c, &json!({"output": "{\"b\": \"x\"}"}))["code"], "schema_mismatch");
        assert_eq!(run_check(&c, &json!({"output": "nope"}))["code"], "not_json");
        assert_eq!(run_check(&json!({"type": "json_valid", "target": "output"}), &json!({"output": "[1,2]"}))["score"], 1.0);
    }

    #[test]
    fn pii_and_secret_checks_use_the_scanner() {
        let t = json!({"output": "mail me at jane.doe@acme-corp.com"});
        assert_eq!(run_check(&json!({"type": "pii", "target": "output"}), &t)["code"], "pii_found");
        assert_eq!(run_check(&json!({"type": "secret", "target": "output"}), &t)["score"], 1.0);
        let k = json!({"output": "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"});
        assert_eq!(run_check(&json!({"type": "secret", "target": "output"}), &k)["code"], "secret_found");
    }

    #[test]
    fn outcome_pass_fail_actions_failure_policy_and_test_mode() {
        let mut b = json!({"config": {"pass_threshold": 0.7, "actions": {"on_fail": ["flag", "tag", "alert"], "on_pass": ["tag"], "tag": "needs-review"}}});
        let f = outcome(&b, Some(0.5), "");
        assert_eq!((f["verdict"].as_str(), f["passed"].as_bool()), (Some("fail"), Some(false)));
        assert_eq!(f["actions"], json!(["flag", "tag", "alert"]));
        assert_eq!(f["tag"], "needs-review");
        assert_eq!(outcome(&b, Some(0.7), "")["verdict"], "pass");
        // a provider failure: fail-open by default, fail-closed when asked
        assert_eq!(outcome(&b, None, "network")["verdict"], "error_open");
        assert_eq!(outcome(&b, None, "network")["actions"], json!([]));
        b["config"]["reliability"] = json!({"failure_policy": "fail_closed"});
        let c = outcome(&b, None, "network");
        assert_eq!((c["verdict"].as_str(), c["passed"].as_bool()), (Some("error_closed"), Some(false)));
        assert!(!c["actions"].as_array().unwrap().is_empty());
        b["config"]["run_mode"] = json!("test");
        let t = outcome(&b, Some(0.1), "");
        assert_eq!((t["verdict"].as_str(), t["suppressed"].as_bool()), (Some("fail"), Some(true)));
        assert_eq!(t["actions"], json!([]));
    }

    #[test]
    fn normalise_rewrites_mustache_fills_price_and_derives_evidence() {
        let b = normalize_body(&json!({"prompt": "Rate {{ output }} for {{input}} {\"score\": 1}", "provider": "anthropic", "model": "claude-haiku-4-5"}));
        assert_eq!(b["prompt"], "Rate {output} for {input} {\"score\": 1}");
        let d = normalize_body(&det(json!({"type": "length", "target": "context", "unit": "chars", "min": 1})));
        assert_eq!(d["evidence"], json!(["retrieval_context"]));
        assert_eq!(d["scale"], "binary");
    }

    #[test]
    fn applies_to_matches_agents_and_tags() {
        let body = json!({"config": {"applies_to": {"agents": ["a1"], "tags": ["prod"]}}});
        let r = |facts: Value| applies_op(&json!({"body": body, "facts": facts})).unwrap()["applies"].as_bool().unwrap();
        assert!(r(json!({"agent": "a1", "tags": ["prod", "x"]})));
        assert!(!r(json!({"agent": "a2", "tags": ["prod"]})));
        assert!(!r(json!({"agent": "a1", "tags": []})));
        assert!(applies_op(&json!({"body": {}, "facts": {}})).unwrap()["applies"].as_bool().unwrap());
    }

    #[test]
    fn breach_alert_connectors_are_ids_only_and_at_most_five() {
        let mk = |ids: Value| json!({"prompt": "Rate {output}", "scale": "ordinal_1_5", "evidence": ["response"], "provider": "default", "labels": [],
            "config": {"kind": "llm", "breach": {"min_pass_rate": 0.8, "min_samples": 10, "connector_ids": ids}}});
        assert!(validate_config(&mk(json!(["ic_1", "ic-2"]))).iter().all(|e| e["code"] != "bad_connector_ids"));
        for bad in [json!(["https://x"]), json!(["a", "b", "c", "d", "e", "f"]), json!("ic_1"), json!([""])] {
            assert!(validate_config(&mk(bad)).iter().any(|e| e["code"] == "bad_connector_ids"));
        }
    }

    #[test]
    fn redaction_removes_secrets_and_optionally_pii() {
        let t = "mail jane.doe@acme-corp.com key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH";
        let r = redact_op(&json!({"text": t, "pii": true})).unwrap();
        let out = r["text"].as_str().unwrap();
        assert!(!out.contains("jane.doe@acme-corp.com") && !out.contains("sk-ant"), "{out}");
        let r2 = redact_op(&json!({"text": t, "pii": false})).unwrap();
        assert!(r2["text"].as_str().unwrap().contains("jane.doe@acme-corp.com") && !r2["text"].as_str().unwrap().contains("sk-ant"));
    }

    #[test]
    fn export_then_import_round_trips_and_a_diff_names_the_change() {
        let body = normalize_body(&json!({"prompt": "Rate {output}", "scale": "ordinal_1_5", "evidence": ["response"], "provider": "anthropic",
            "model": "claude-haiku-4-5", "labels": [], "config": {"kind": "llm", "pass_threshold": 0.75, "tags": ["safety"]}}));
        let doc = export_op(&json!({"body": body, "name": "Tone", "slug": "tone", "description": "d"})).unwrap();
        assert_eq!(doc["format"], EXPORT_FORMAT);
        let back = import_op(&json!({"document": doc})).unwrap();
        assert_eq!(back["body"], body, "{back}");
        assert!(import_op(&json!({"document": {"format": "other"}})).is_err());
        let mut b2 = body.clone();
        b2["config"]["pass_threshold"] = json!(0.9);
        let d = diff_op(&json!({"before": body, "after": b2})).unwrap();
        assert_eq!(d["changes"].as_array().unwrap().len(), 1);
        assert_eq!(d["changes"][0]["path"], "config.pass_threshold");
        assert_ne!(d["hash_before"], d["hash_after"]);
    }

    #[test]
    fn the_catalogue_lists_priced_models() {
        let m = model_catalogue();
        assert!(!m.is_empty() && m.iter().all(|x| x["price_in_per_mtok"].as_f64().is_some()));
    }
}
