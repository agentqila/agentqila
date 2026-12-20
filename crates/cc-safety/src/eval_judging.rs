//! Evaluation judging switch: the registry of per-workspace settings, validation, `env > stored > default`
//! resolution, the org ceiling, and the gates that decide whether content may be judged.
//!
//! `evaluation_judging` is `off | metadata | content`. `metadata` (the default) computes mechanical metrics only: no
//! content is stored or judged and no judge is called. `content` also judges a sample of stored sessions, which needs
//! content storage for the scope, a readable (standard) privacy mode, a known judge price and a key in the environment.
//! The key itself is never a setting: only the NAME of the environment variable that holds it, and that name follows
//! the model-credential rule ([`crate::secret_ref`]): `CC_MODEL_SECRET_<NAME>` or a name the operator listed.

use crate::secret_ref::{self, Policy};
use std::collections::BTreeMap;

/// The three positions of the switch, narrowest first.
pub const MODES: [&str; 3] = ["off", "metadata", "content"];
/// Judge providers.
pub const PROVIDERS: [&str; 3] = ["anthropic", "openai_compatible", "local_ollama"];
/// Agent metrics a judge can score (rubrics in `eval_rubrics/`).
pub const AGENT_METRICS: [&str; 3] = ["plan_adherence", "task_completion", "answer_relevancy"];
/// Default judge model for Anthropic: Claude Haiku 5.5.
pub const DEFAULT_MODEL: &str = "claude-haiku-5-5";

/// USD per million tokens (input, output) of the models whose price is known. Source: the Claude API model table
/// (cached 2026-10-06); Haiku 5.5 is priced for prompts up to 100K tokens (judge prompts are far below that).
const PRICES: [(&str, f64, f64); 6] = [
    ("claude-haiku-5-5", 0.10, 0.50),
    ("claude-haiku-4-5", 1.00, 5.00),
    ("claude-sonnet-5-5", 2.00, 10.00),
    ("claude-sonnet-4-6", 3.00, 15.00),
    ("claude-opus-5-5", 4.00, 20.00),
    ("claude-opus-4-8", 5.00, 25.00),
];

/// What a setting holds.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Kind {
    /// One of a fixed set.
    Choice(&'static [&'static str]),
    /// Any subset of a fixed set, comma separated, at least one.
    Multi(&'static [&'static str]),
    /// Free text up to `max` characters.
    Text {
        /// Longest allowed.
        max: usize,
    },
    /// An http(s) URL, or empty.
    Url,
    /// The NAME of an environment variable.
    EnvName,
    /// A decimal number in `min..=max`.
    Decimal {
        /// Lowest allowed.
        min: f64,
        /// Highest allowed.
        max: f64,
    },
}

/// One setting.
#[derive(Debug, Clone, Copy)]
pub struct Def {
    /// Name, also the stored key.
    pub name: &'static str,
    /// Label shown on the page.
    pub label: &'static str,
    /// Environment variable that overrides (and locks) it.
    pub env: &'static str,
    /// Kind and limits.
    pub kind: Kind,
    /// Default when nothing else sets it.
    pub default: &'static str,
}

static REGISTRY: [Def; 10] = [
    Def { name: "evaluation_judging", label: "Evaluation judging", env: "CC_EVAL_JUDGING", kind: Kind::Choice(&MODES), default: "metadata" },
    Def { name: "judge_provider", label: "Judge provider", env: "CC_EVAL_JUDGE_PROVIDER", kind: Kind::Choice(&PROVIDERS), default: "anthropic" },
    Def { name: "judge_model", label: "Judge model", env: "CC_EVAL_JUDGE_MODEL", kind: Kind::Text { max: 120 }, default: DEFAULT_MODEL },
    Def { name: "judge_base_url", label: "Judge base URL", env: "CC_EVAL_JUDGE_BASE_URL", kind: Kind::Url, default: "" },
    Def { name: "judge_key_env", label: "Environment variable holding the key", env: "CC_EVAL_JUDGE_KEY_ENV", kind: Kind::EnvName, default: "ANTHROPIC_API_KEY" },
    Def { name: "judge_price_in", label: "Price in, USD per million tokens", env: "CC_EVAL_JUDGE_PRICE_IN", kind: Kind::Decimal { min: 0.0, max: 1000.0 }, default: "" },
    Def { name: "judge_price_out", label: "Price out, USD per million tokens", env: "CC_EVAL_JUDGE_PRICE_OUT", kind: Kind::Decimal { min: 0.0, max: 1000.0 }, default: "" },
    Def { name: "sample_rate", label: "Sample rate, percent of sessions", env: "CC_EVAL_SAMPLE_RATE", kind: Kind::Decimal { min: 0.0, max: 10.0 }, default: "2" },
    Def { name: "daily_cap_usd", label: "Daily cap, USD", env: "CC_EVAL_PROD_DAY_CAP_USD", kind: Kind::Decimal { min: 0.0, max: 25.0 }, default: "1.00" },
    Def { name: "metrics", label: "Agent metrics to judge", env: "CC_EVAL_JUDGE_METRICS", kind: Kind::Multi(&AGENT_METRICS), default: "plan_adherence,task_completion" },
];

/// The settings.
pub fn registry() -> &'static [Def] {
    &REGISTRY
}

/// One definition, or None for any other name (never editable).
pub fn find(name: &str) -> Option<&'static Def> {
    REGISTRY.iter().find(|d| d.name == name)
}

/// USD per million tokens (in, out) for a provider and model, or None when unknown. `local_ollama` is free;
/// `openai_compatible` is priced only by the two override values; `anthropic` by the table above.
pub fn price(provider: &str, model: &str, price_in: Option<f64>, price_out: Option<f64>) -> Option<(f64, f64)> {
    match provider {
        "local_ollama" => Some((0.0, 0.0)),
        "openai_compatible" => match (price_in, price_out) {
            (Some(i), Some(o)) if i.is_finite() && o.is_finite() && i >= 0.0 && o >= 0.0 && (i > 0.0 || o > 0.0) => Some((i, o)),
            _ => None,
        },
        "anthropic" => PRICES.iter().find(|p| p.0 == model.trim()).map(|p| (p.1, p.2)),
        _ => None,
    }
}

/// The Anthropic models whose price is known (the only ones `content` judging accepts for that provider).
pub fn known_models() -> Vec<&'static str> {
    PRICES.iter().map(|p| p.0).collect()
}

fn url_ok(u: &str) -> bool {
    let rest = match u.strip_prefix("https://").or_else(|| u.strip_prefix("http://")) {
        Some(r) => r,
        None => return false,
    };
    !rest.is_empty() && !rest.chars().any(|c| c.is_whitespace() || c == '@' || c == '?' || c == '#')
}

fn env_name_ok(v: &str) -> bool {
    let mut cs = v.chars();
    matches!(cs.next(), Some(c) if c.is_ascii_alphabetic() || c == '_')
        && v.len() <= 64
        && v.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// Why a key variable name is refused: the fixed code first, then what to do. Never a value.
fn key_env_refusal() -> String {
    format!(
        "{}: name a variable CC_MODEL_SECRET_<NAME>, or have the operator list the name in {}",
        secret_ref::REFUSED,
        secret_ref::MODEL_ENV_ALLOW_ENV
    )
}

/// Check a raw value. Ok is the canonical string to store; Err is `not_editable` for an unknown name, else the reason.
/// The key variable name is checked against this process's model-credential policy.
pub fn validate(name: &str, raw: &str) -> Result<String, String> {
    validate_with(name, raw, &Policy::model_from_env())
}

/// [`validate`] under an explicit credential policy.
pub fn validate_with(name: &str, raw: &str, policy: &Policy) -> Result<String, String> {
    let def = find(name).ok_or_else(|| "not_editable".to_string())?;
    let v = raw.trim();
    match def.kind {
        Kind::Choice(opts) => {
            if opts.contains(&v) { Ok(v.to_string()) } else { Err(format!("must be one of: {}", opts.join(", "))) }
        }
        Kind::Multi(opts) => {
            let mut out: Vec<&str> = Vec::new();
            for t in v.split(',').map(str::trim).filter(|t| !t.is_empty()) {
                if !opts.contains(&t) {
                    return Err(format!("unknown metric: {t}"));
                }
                if !out.contains(&t) {
                    out.push(t);
                }
            }
            if out.is_empty() { Err("choose at least one metric".to_string()) } else { Ok(out.join(",")) }
        }
        Kind::Text { max } => {
            if v.is_empty() || v.chars().count() > max || v.chars().any(char::is_control) {
                Err(format!("must be 1 to {max} characters, no control characters"))
            } else {
                Ok(v.to_string())
            }
        }
        Kind::Url => {
            if v.is_empty() || (v.len() <= 200 && url_ok(v)) { Ok(v.trim_end_matches('/').to_string()) } else { Err("must be an http(s) URL without credentials".to_string()) }
        }
        Kind::EnvName => {
            if !env_name_ok(v) {
                Err("must be the NAME of an environment variable (letters, digits, underscore), never the key itself".to_string())
            } else if !secret_ref::env_name_allowed(v, policy) {
                Err(key_env_refusal())
            } else {
                Ok(v.to_string())
            }
        }
        Kind::Decimal { min, max } => {
            if v.is_empty() && def.default.is_empty() {
                return Ok(String::new());
            }
            let n: f64 = v.parse().map_err(|_| "must be a number".to_string())?;
            if !n.is_finite() || n < min || n > max {
                return Err(format!("must be between {min} and {max}"));
            }
            Ok(format!("{n}"))
        }
    }
}

fn rank(mode: &str) -> usize {
    MODES.iter().position(|m| *m == mode).unwrap_or(0)
}

/// The effective value of one setting and where it came from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Resolved {
    /// Setting name.
    pub name: &'static str,
    /// Value in force.
    pub value: String,
    /// `env var`, `ui` or `default`.
    pub source: &'static str,
    /// True when an environment variable decides it, so the UI cannot change it.
    pub locked: bool,
    /// True when the org ceiling lowered it.
    pub clamped: bool,
}

fn set(s: Option<&String>) -> Option<String> {
    s.map(|v| v.trim().to_string()).filter(|v| !v.is_empty())
}

/// Resolve every setting: a valid set environment variable wins and locks it, then a valid stored value, then the
/// default. An invalid value is skipped, never used. The org ceiling (`off|metadata|content`) can only lower
/// `evaluation_judging` and `daily_cap_usd`/`sample_rate` are untouched by it; an unknown ceiling means no ceiling.
///
/// A key variable name the credential policy refuses is skipped like any invalid value. The default name is shown even
/// when it is not allowed; [`content_blockers`] and the judge builder refuse it at use.
pub fn resolve_all(env: &BTreeMap<String, String>, stored: &BTreeMap<String, String>, ceiling: &str) -> Vec<Resolved> {
    resolve_all_with(env, stored, ceiling, &Policy::model_from_env())
}

/// [`resolve_all`] under an explicit credential policy.
pub fn resolve_all_with(env: &BTreeMap<String, String>, stored: &BTreeMap<String, String>, ceiling: &str, policy: &Policy) -> Vec<Resolved> {
    REGISTRY
        .iter()
        .map(|d| {
            let pick = |raw: Option<String>| raw.and_then(|r| validate_with(d.name, &r, policy).ok());
            let (mut value, source, locked) = if let Some(v) = pick(set(env.get(d.env))) {
                (v, "env var", true)
            } else if let Some(v) = pick(set(stored.get(d.name))) {
                (v, "ui", false)
            } else {
                (d.default.to_string(), "default", false)
            };
            let mut clamped = false;
            if d.name == "evaluation_judging" && MODES.contains(&ceiling) && rank(&value) > rank(ceiling) {
                value = ceiling.to_string();
                clamped = true;
            }
            Resolved { name: d.name, value, source, locked, clamped }
        })
        .collect()
}

/// The facts a content-judging decision rests on.
#[derive(Debug, Clone, Default)]
pub struct Context {
    /// `standard | encrypted | sealed`.
    pub privacy_mode: String,
    /// Whether content storage is on for this scope (None: not known, treated as off).
    pub store_content: Option<bool>,
    /// The org ceiling.
    pub ceiling: String,
    /// Whether the environment variable named by `judge_key_env` is set on this host.
    pub key_set: bool,
}

/// Every reason `content` judging is not allowed for these settings (empty = allowed). Exact strings: the page shows them.
pub fn content_blockers(values: &BTreeMap<String, String>, ctx: &Context) -> Vec<String> {
    content_blockers_with(values, ctx, &Policy::model_from_env())
}

/// [`content_blockers`] under an explicit credential policy.
pub fn content_blockers_with(values: &BTreeMap<String, String>, ctx: &Context, policy: &Policy) -> Vec<String> {
    let get = |n: &str| values.get(n).map(String::as_str).unwrap_or("");
    let mut out = Vec::new();
    match ctx.privacy_mode.as_str() {
        "sealed" => out.push("Sealed privacy mode never sends content to a judge, so content judging is not allowed.".to_string()),
        "encrypted" => out.push("Encrypted privacy mode stores ciphertext that cannot be judged, so content judging is not allowed.".to_string()),
        "standard" => {}
        other => out.push(format!("The privacy mode '{other}' is not recognised, so content judging is not allowed.")),
    }
    if ctx.store_content != Some(true) {
        out.push("Content storage is off for this scope, so there is nothing to judge. Turn on content storage first.".to_string());
    }
    if MODES.contains(&ctx.ceiling.as_str()) && rank("content") > rank(&ctx.ceiling) {
        out.push(format!("The organisation ceiling is '{}', so this scope cannot go above it.", ctx.ceiling));
    }
    let provider = get("judge_provider");
    let num = |n: &str| get(n).parse::<f64>().ok();
    if price(provider, get("judge_model"), num("judge_price_in"), num("judge_price_out")).is_none() {
        out.push(format!(
            "The price per million tokens (in and out) for {provider} / {} is not known, so the daily cap cannot be enforced.",
            get("judge_model")
        ));
    }
    if provider == "openai_compatible" && get("judge_base_url").is_empty() {
        out.push("A base URL is required for an OpenAI-compatible judge.".to_string());
    }
    if provider != "local_ollama" && !secret_ref::env_name_allowed(get("judge_key_env"), policy) {
        out.push(format!("The environment variable {} may not be used as the judge key ({}).", get("judge_key_env"), key_env_refusal()));
    } else if provider != "local_ollama" && !ctx.key_set {
        out.push(format!("The environment variable {} is not set on the dashboard host, so the judge has no key.", get("judge_key_env")));
    }
    out
}

/// The mode actually in force: the resolved value, lowered to `metadata` with the blockers when `content` cannot run.
/// `(mode, reasons)`; reasons are empty unless it was lowered.
pub fn effective_mode(values: &BTreeMap<String, String>, ctx: &Context) -> (String, Vec<String>) {
    effective_mode_with(values, ctx, &Policy::model_from_env())
}

/// [`effective_mode`] under an explicit credential policy.
pub fn effective_mode_with(values: &BTreeMap<String, String>, ctx: &Context, policy: &Policy) -> (String, Vec<String>) {
    let want = values.get("evaluation_judging").map(String::as_str).unwrap_or("metadata");
    if want != "content" {
        return (want.to_string(), Vec::new());
    }
    let blockers = content_blockers_with(values, ctx, policy);
    if blockers.is_empty() { ("content".to_string(), blockers) } else { ("metadata".to_string(), blockers) }
}

/// Validate a change of one setting against the other values and the context. Ok is the canonical value to store.
/// Moving `evaluation_judging` to `content` is refused with the blockers joined; a value above the ceiling is refused.
pub fn check_change(name: &str, raw: &str, current: &BTreeMap<String, String>, ctx: &Context) -> Result<String, String> {
    check_change_with(name, raw, current, ctx, &Policy::model_from_env())
}

/// [`check_change`] under an explicit credential policy.
pub fn check_change_with(name: &str, raw: &str, current: &BTreeMap<String, String>, ctx: &Context, policy: &Policy) -> Result<String, String> {
    let v = validate_with(name, raw, policy)?;
    if name == "evaluation_judging" && v == "content" {
        let mut vals = current.clone();
        vals.insert(name.to_string(), v.clone());
        let b = content_blockers_with(&vals, ctx, policy);
        if !b.is_empty() {
            return Err(b.join(" "));
        }
    }
    Ok(v)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vals(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
        let mut m: BTreeMap<String, String> = registry().iter().map(|d| (d.name.to_string(), d.default.to_string())).collect();
        for (k, v) in pairs {
            m.insert((*k).to_string(), (*v).to_string());
        }
        m
    }
    // The existing tests describe an install whose operator listed the default key name (CC_MODEL_ENV_ALLOW): the
    // public functions are shadowed here with that explicit policy, so no test depends on the process environment.
    fn listed() -> Policy {
        Policy::model("", "ANTHROPIC_API_KEY")
    }
    fn validate(name: &str, raw: &str) -> Result<String, String> {
        validate_with(name, raw, &listed())
    }
    fn resolve_all(env: &BTreeMap<String, String>, stored: &BTreeMap<String, String>, ceiling: &str) -> Vec<Resolved> {
        resolve_all_with(env, stored, ceiling, &listed())
    }
    fn content_blockers(values: &BTreeMap<String, String>, ctx: &Context) -> Vec<String> {
        content_blockers_with(values, ctx, &listed())
    }
    fn effective_mode(values: &BTreeMap<String, String>, ctx: &Context) -> (String, Vec<String>) {
        effective_mode_with(values, ctx, &listed())
    }
    fn check_change(name: &str, raw: &str, current: &BTreeMap<String, String>, ctx: &Context) -> Result<String, String> {
        check_change_with(name, raw, current, ctx, &listed())
    }
    fn ok_ctx() -> Context {
        Context { privacy_mode: "standard".into(), store_content: Some(true), ceiling: "content".into(), key_set: true }
    }

    #[test]
    fn defaults_are_safe() {
        let r = resolve_all(&BTreeMap::new(), &BTreeMap::new(), "content");
        let g = |n: &str| r.iter().find(|x| x.name == n).unwrap().value.clone();
        assert_eq!(g("evaluation_judging"), "metadata");
        assert_eq!(g("sample_rate"), "2");
        assert_eq!(g("daily_cap_usd"), "1.00");
        assert_eq!(g("judge_model"), "claude-haiku-5-5");
        assert_eq!(g("judge_key_env"), "ANTHROPIC_API_KEY");
    }

    #[test]
    fn validation_rejects_bad_values() {
        assert!(validate("evaluation_judging", "on").is_err());
        assert!(validate("sample_rate", "10.5").is_err());
        assert!(validate("sample_rate", "-1").is_err());
        assert!(validate("daily_cap_usd", "25.01").is_err());
        assert_eq!(validate("daily_cap_usd", "25"), Ok("25".to_string()));
        assert!(validate("metrics", "plan_adherence,bogus").is_err());
        assert!(validate("metrics", "").is_err());
        assert_eq!(validate("metrics", "task_completion, task_completion,plan_adherence"), Ok("task_completion,plan_adherence".to_string()));
        assert!(validate("judge_base_url", "ftp://x").is_err());
        assert!(validate("judge_base_url", "https://user:p@host").is_err());
        assert_eq!(validate("judge_base_url", "https://api.example.com/"), Ok("https://api.example.com".to_string()));
        assert_eq!(validate("CC_SECRET", "x"), Err("not_editable".to_string()));
    }

    #[test]
    fn key_env_is_a_name_never_a_key() {
        assert!(validate("judge_key_env", "sk-ant-api03-abc").is_err());
        assert!(validate("judge_key_env", "my key").is_err());
        assert!(validate("judge_key_env", "1ABC").is_err());
        assert_eq!(validate("judge_key_env", "ANTHROPIC_API_KEY"), Ok("ANTHROPIC_API_KEY".to_string()));
    }

    /// Audit H1: the judge key variable follows the model-credential rule, so an admin cannot name an install secret.
    #[test]
    fn key_env_cannot_name_an_install_secret() {
        let strict = Policy::model("", "");
        for bad in ["CC_SECRET_KEY", "CC_ENCRYPTION_KEY", "CC_VAULT_KEY", "CC_METRICS_DSN", "PATH", "ANTHROPIC_API_KEY", "CC_MODEL_ENV_ALLOW"] {
            let e = validate_with("judge_key_env", bad, &strict).unwrap_err();
            assert!(e.starts_with("credential_reference_not_allowed"), "{bad}: {e}");
        }
        assert_eq!(validate_with("judge_key_env", "CC_MODEL_SECRET_JUDGE", &strict), Ok("CC_MODEL_SECRET_JUDGE".to_string()));
        // a stored name that is no longer allowed is skipped (the default shows); the default itself is refused at use
        let stored: BTreeMap<String, String> = [("judge_key_env".to_string(), "CC_SECRET_KEY".to_string())].into();
        let r = resolve_all_with(&BTreeMap::new(), &stored, "content", &strict);
        assert_eq!(r.iter().find(|x| x.name == "judge_key_env").unwrap().value, "ANTHROPIC_API_KEY");
        let b = content_blockers_with(&vals(&[]), &ok_ctx(), &strict);
        assert_eq!(b.len(), 1);
        assert!(b[0].contains("credential_reference_not_allowed") && b[0].contains("CC_MODEL_ENV_ALLOW"), "{b:?}");
        assert_eq!(effective_mode_with(&vals(&[("evaluation_judging", "content")]), &ok_ctx(), &strict).0, "metadata");
        // the operator lists the default name: allowed again; an install variable can never be listed
        let listed = Policy::model("", "ANTHROPIC_API_KEY, CC_SECRET_KEY");
        assert!(content_blockers_with(&vals(&[]), &ok_ctx(), &listed).is_empty());
        assert!(validate_with("judge_key_env", "CC_SECRET_KEY", &listed).is_err());
        // a local judge has no key, so the name does not matter
        let local = vals(&[("judge_provider", "local_ollama"), ("judge_model", "qwen")]);
        assert!(content_blockers_with(&local, &ok_ctx(), &strict).is_empty());
    }

    #[test]
    fn resolve_env_over_ui_over_default_and_ceiling_narrows() {
        let env: BTreeMap<String, String> = [("CC_EVAL_JUDGING".to_string(), "off".to_string())].into();
        let stored: BTreeMap<String, String> = [("evaluation_judging".to_string(), "content".to_string())].into();
        let r = resolve_all(&env, &stored, "content");
        let m = r.iter().find(|x| x.name == "evaluation_judging").unwrap();
        assert_eq!((m.value.as_str(), m.source, m.locked), ("off", "env var", true));
        let r = resolve_all(&BTreeMap::new(), &stored, "metadata");
        let m = r.iter().find(|x| x.name == "evaluation_judging").unwrap();
        assert_eq!((m.value.as_str(), m.source, m.clamped), ("metadata", "ui", true));
        // an invalid stored value is ignored, not used
        let bad: BTreeMap<String, String> = [("sample_rate".to_string(), "99".to_string())].into();
        let r = resolve_all(&BTreeMap::new(), &bad, "content");
        assert_eq!(r.iter().find(|x| x.name == "sample_rate").unwrap().value, "2");
    }

    #[test]
    fn haiku_price_is_known_and_unknown_models_are_not() {
        assert_eq!(price("anthropic", "claude-haiku-5-5", None, None), Some((0.10, 0.50)));
        assert_eq!(price("anthropic", "claude-mystery", None, None), None);
        assert!(known_models().contains(&DEFAULT_MODEL));
        assert!(known_models().iter().all(|m| price("anthropic", m, None, None).is_some()));
        assert_eq!(price("local_ollama", "x", None, None), Some((0.0, 0.0)));
        assert_eq!(price("openai_compatible", "x", None, None), None);
        assert_eq!(price("openai_compatible", "x", Some(1.0), Some(2.0)), Some((1.0, 2.0)));
        assert_eq!(price("openai_compatible", "x", Some(0.0), Some(0.0)), None);
    }

    #[test]
    fn content_needs_every_gate_with_exact_reasons() {
        let v = vals(&[]);
        assert!(content_blockers(&v, &ok_ctx()).is_empty());
        let sealed = Context { privacy_mode: "sealed".into(), ..ok_ctx() };
        assert_eq!(content_blockers(&v, &sealed), vec!["Sealed privacy mode never sends content to a judge, so content judging is not allowed.".to_string()]);
        let nostore = Context { store_content: Some(false), ..ok_ctx() };
        assert_eq!(content_blockers(&v, &nostore), vec!["Content storage is off for this scope, so there is nothing to judge. Turn on content storage first.".to_string()]);
        let unknown = Context { store_content: None, ..ok_ctx() };
        assert_eq!(content_blockers(&v, &unknown).len(), 1);
        let nokey = Context { key_set: false, ..ok_ctx() };
        assert_eq!(content_blockers(&v, &nokey), vec!["The environment variable ANTHROPIC_API_KEY is not set on the dashboard host, so the judge has no key.".to_string()]);
        let capped = Context { ceiling: "metadata".into(), ..ok_ctx() };
        assert!(content_blockers(&v, &capped)[0].starts_with("The organisation ceiling is 'metadata'"));
        let unpriced = vals(&[("judge_model", "claude-mystery")]);
        assert!(content_blockers(&unpriced, &ok_ctx())[0].contains("price per million tokens"));
        let local = vals(&[("judge_provider", "local_ollama"), ("judge_model", "qwen")]);
        assert!(content_blockers(&local, &Context { key_set: false, ..ok_ctx() }).is_empty());
    }

    #[test]
    fn check_change_refuses_content_without_gates_and_effective_mode_fails_closed() {
        let cur = vals(&[]);
        let sealed = Context { privacy_mode: "sealed".into(), ..ok_ctx() };
        assert!(check_change("evaluation_judging", "content", &cur, &sealed).is_err());
        assert_eq!(check_change("evaluation_judging", "content", &cur, &ok_ctx()), Ok("content".to_string()));
        assert_eq!(check_change("evaluation_judging", "metadata", &cur, &sealed), Ok("metadata".to_string()));
        let on = vals(&[("evaluation_judging", "content")]);
        let (m, why) = effective_mode(&on, &sealed);
        assert_eq!(m, "metadata");
        assert!(!why.is_empty());
        assert_eq!(effective_mode(&on, &ok_ctx()).0, "content");
        assert_eq!(effective_mode(&vals(&[("evaluation_judging", "off")]), &ok_ctx()).0, "off");
    }
}
