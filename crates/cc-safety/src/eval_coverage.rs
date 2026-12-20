//! Async evaluation coverage (phase E8): how much of the finished traffic is judged, which metrics, the live cost
//! estimate, the privacy and size gates of one job, the spend reservation, retry and backpressure rules.
//!
//! Rust decides, Python carries facts. The settings follow the pattern of `eval_judging`: a registry, `validate`,
//! `env > stored > default` resolution, and a cross-field `check` that returns EVERY refusal reason as an exact string.
//! Coverage never widens eligibility: `gate` runs for every job and the judging switch, privacy mode, client profile and
//! the evidence a metric needs still decide.

use std::collections::BTreeMap;

/// Coverage modes, narrowest first.
pub const MODES: [&str; 4] = ["off", "sample", "budget", "all"];
/// Order in which a workspace may be narrowed per metric.
pub const OVERRIDE_MODES: [&str; 5] = ["inherit", "off", "sample", "budget", "all"];
/// Priority orders of the budget mode.
pub const PRIORITIES: [&str; 3] = ["newest_first", "failures_first", "stratified"];
/// Selectable metric ids.
pub const SELECTABLE: [&str; 7] =
    ["faithfulness", "groundedness", "answer_relevancy", "completeness", "context_relevance", "hallucination_judged", "plan_adherence"];
/// Most prompt tokens one judge call may carry: above this the job is skipped as `too_large`, never billed at the
/// long-prompt tier (Haiku 5.5 costs five times more above 100K prompt tokens).
pub const MAX_PROMPT_TOKENS: u64 = 100_000;
/// Characters per token the estimate and the size check assume (conservative: real text is about 4).
pub const CHARS_PER_TOKEN: f64 = 3.0;
/// Output tokens the estimate expects from one judge call (the reservation uses the call's `max_tokens`).
pub const EXPECTED_OUT_TOKENS: f64 = 150.0;
/// A job claimed and not finished within this many seconds is claimable again.
pub const VISIBILITY_TIMEOUT_S: u64 = 180;

/// USD per million tokens above the 100K prompt tier: (model, in, out).
const LONG_TIER: [(&str, f64, f64); 1] = [("claude-haiku-5-5", 0.50, 2.50)];

/// What a setting holds.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Kind {
    /// One of a fixed set.
    Choice(&'static [&'static str]),
    /// Any subset of a fixed set, at least one.
    Multi(&'static [&'static str]),
    /// Whole number in `min..=max`.
    Int {
        /// Lowest allowed.
        min: i64,
        /// Highest allowed.
        max: i64,
    },
    /// Decimal in `min..=max`; empty allowed when `optional`.
    Decimal {
        /// Lowest allowed.
        min: f64,
        /// Highest allowed.
        max: f64,
        /// Empty is allowed.
        optional: bool,
    },
    /// Per-metric overrides (JSON object), validated by `parse_overrides`.
    Overrides,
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

static REGISTRY: [Def; 14] = [
    Def { name: "coverage_mode", label: "Coverage", env: "CC_EVAL_COVERAGE_MODE", kind: Kind::Choice(&MODES), default: "sample" },
    Def { name: "coverage_sample_rate", label: "Sample rate, percent of finished runs", env: "CC_EVAL_COVERAGE_SAMPLE_RATE", kind: Kind::Decimal { min: 0.0, max: 100.0, optional: false }, default: "2" },
    Def { name: "min_per_agent", label: "At least this many runs per agent per day", env: "CC_EVAL_COVERAGE_MIN_PER_AGENT", kind: Kind::Int { min: 0, max: 1000 }, default: "1" },
    Def { name: "always_include_failed", label: "Always include failed or errored runs", env: "CC_EVAL_COVERAGE_ALWAYS_FAILED", kind: Kind::Choice(&["on", "off"]), default: "on" },
    Def { name: "budget_daily_usd", label: "Daily spend ceiling, USD", env: "CC_EVAL_COVERAGE_DAILY_USD", kind: Kind::Decimal { min: 0.0, max: 100000.0, optional: true }, default: "1.00" },
    Def { name: "budget_monthly_usd", label: "Monthly spend ceiling, USD", env: "CC_EVAL_COVERAGE_MONTHLY_USD", kind: Kind::Decimal { min: 0.0, max: 1000000.0, optional: true }, default: "" },
    Def { name: "budget_priority", label: "When the budget is short, evaluate first", env: "CC_EVAL_COVERAGE_PRIORITY", kind: Kind::Choice(&PRIORITIES), default: "newest_first" },
    Def { name: "no_ceiling_confirmed", label: "Run without a spend ceiling (confirmed)", env: "CC_EVAL_COVERAGE_NO_CEILING", kind: Kind::Choice(&["on", "off"]), default: "off" },
    Def { name: "no_ceiling_ack_usd", label: "Estimate acknowledged, USD per day", env: "CC_EVAL_COVERAGE_ACK_USD", kind: Kind::Decimal { min: 0.0, max: 10000000.0, optional: true }, default: "" },
    Def { name: "coverage_metrics", label: "Metrics to evaluate", env: "CC_EVAL_COVERAGE_METRICS", kind: Kind::Multi(&SELECTABLE), default: "answer_relevancy,completeness,plan_adherence" },
    Def { name: "metric_overrides", label: "Per-metric coverage", env: "CC_EVAL_COVERAGE_OVERRIDES", kind: Kind::Overrides, default: "{}" },
    Def { name: "worker_concurrency", label: "Parallel judge calls", env: "CC_EVAL_COVERAGE_CONCURRENCY", kind: Kind::Int { min: 1, max: 16 }, default: "2" },
    Def { name: "rate_limit_per_min", label: "Judge calls per minute", env: "CC_EVAL_COVERAGE_RATE_PER_MIN", kind: Kind::Int { min: 1, max: 600 }, default: "60" },
    Def { name: "queue_max_age_s", label: "Skip the oldest low-priority jobs after (seconds)", env: "CC_EVAL_COVERAGE_MAX_AGE_S", kind: Kind::Int { min: 60, max: 86400 }, default: "900" },
];

/// The settings.
pub fn registry() -> &'static [Def] {
    &REGISTRY
}

/// One definition, or None for any other name.
pub fn find(name: &str) -> Option<&'static Def> {
    REGISTRY.iter().find(|d| d.name == name)
}

/// A selectable metric and what it needs.
#[derive(Debug, Clone, Copy)]
pub struct MetricDef {
    /// Id shown and stored in the selection.
    pub id: &'static str,
    /// Label.
    pub label: &'static str,
    /// The unit that is queued and scored (groundedness is the faithfulness implementation).
    pub unit: &'static str,
    /// Evidence keys that must be present, else `not_measurable_no_<key>`.
    pub needs: &'static [&'static str],
    /// Judge calls one run costs at most (faithfulness extracts claims then checks each; about 6).
    pub calls: u32,
    /// Characters of rubric text added to each call.
    pub rubric_chars: u32,
    /// What it measures.
    pub note: &'static str,
}

static METRICS: [MetricDef; 7] = [
    MetricDef { id: "faithfulness", label: "Faithfulness", unit: "faithfulness", needs: &["response", "retrieval_context"], calls: 6, rubric_chars: 1400, note: "Claims in the answer that the retrieved context supports." },
    MetricDef { id: "groundedness", label: "Groundedness", unit: "faithfulness", needs: &["response", "retrieval_context"], calls: 6, rubric_chars: 1400, note: "Same scorer as faithfulness; one pass feeds both." },
    MetricDef { id: "answer_relevancy", label: "Answer relevancy", unit: "answer_relevancy", needs: &["input", "response"], calls: 1, rubric_chars: 1200, note: "Does the answer address the question." },
    MetricDef { id: "completeness", label: "Completeness", unit: "completeness", needs: &["input", "response"], calls: 2, rubric_chars: 1800, note: "Task completion, and conversation completeness when the run has several turns." },
    MetricDef { id: "context_relevance", label: "Context relevance", unit: "context_relevance", needs: &["input", "retrieval_context"], calls: 1, rubric_chars: 1200, note: "Is the retrieved context relevant to the question." },
    MetricDef { id: "hallucination_judged", label: "Hallucination (judged)", unit: "hallucination_judged", needs: &["response", "retrieval_context"], calls: 1, rubric_chars: 1200, note: "Statements the context does not support." },
    MetricDef { id: "plan_adherence", label: "Plan adherence", unit: "plan_adherence", needs: &["plan", "tool_calls"], calls: 1, rubric_chars: 1000, note: "Did tool execution follow the plan." },
];

/// The selectable metrics.
pub fn metrics() -> &'static [MetricDef] {
    &METRICS
}

/// One selectable metric.
pub fn metric(id: &str) -> Option<&'static MetricDef> {
    METRICS.iter().find(|m| m.id == id)
}

/// The units to queue for a selection: duplicates (faithfulness and groundedness) collapse to one.
pub fn units_for(selected: &[&str]) -> Vec<&'static str> {
    let mut out: Vec<&'static str> = Vec::new();
    for s in selected {
        if let Some(m) = metric(s) {
            if !out.contains(&m.unit) {
                out.push(m.unit);
            }
        }
    }
    out
}

fn mode_rank(m: &str) -> usize {
    OVERRIDE_MODES.iter().position(|x| *x == m).unwrap_or(0)
}

/// A parsed per-metric override.
#[derive(Debug, Clone, PartialEq)]
pub struct Override {
    /// `inherit | off | sample | budget | all`.
    pub coverage: String,
    /// Percent for `sample`.
    pub sample_rate: Option<f64>,
}

/// Parse the overrides JSON into `{metric: Override}` or the exact reason.
pub fn parse_overrides(raw: &str) -> Result<BTreeMap<String, Override>, String> {
    let v: serde_json::Value = serde_json::from_str(if raw.trim().is_empty() { "{}" } else { raw }).map_err(|_| "metric_overrides must be a JSON object".to_string())?;
    let obj = v.as_object().ok_or_else(|| "metric_overrides must be a JSON object".to_string())?;
    let mut out = BTreeMap::new();
    for (k, o) in obj {
        if metric(k).is_none() {
            return Err(format!("unknown metric: {k}"));
        }
        let cov = o.get("coverage").and_then(|x| x.as_str()).unwrap_or("inherit");
        if !OVERRIDE_MODES.contains(&cov) {
            return Err(format!("{k}: coverage must be one of: {}", OVERRIDE_MODES.join(", ")));
        }
        let rate = match o.get("sample_rate") {
            None | Some(serde_json::Value::Null) => None,
            Some(x) => match x.as_f64() {
                Some(n) if n.is_finite() && (0.0..=100.0).contains(&n) => Some(n),
                _ => return Err(format!("{k}: sample_rate must be between 0 and 100")),
            },
        };
        out.insert(k.clone(), Override { coverage: cov.to_string(), sample_rate: rate });
    }
    Ok(out)
}

/// Canonical JSON for the overrides (sorted keys, `inherit` rows without a rate dropped).
fn canon_overrides(m: &BTreeMap<String, Override>) -> String {
    let mut o = serde_json::Map::new();
    for (k, v) in m {
        if v.coverage == "inherit" && v.sample_rate.is_none() {
            continue;
        }
        let mut e = serde_json::Map::new();
        e.insert("coverage".into(), v.coverage.clone().into());
        if let Some(r) = v.sample_rate {
            e.insert("sample_rate".into(), serde_json::json!(r));
        }
        o.insert(k.clone(), e.into());
    }
    serde_json::Value::Object(o).to_string()
}

/// Check a raw value. Ok is the canonical string to store; Err is `not_editable` for an unknown name, else the reason.
pub fn validate(name: &str, raw: &str) -> Result<String, String> {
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
        Kind::Int { min, max } => {
            let n: i64 = v.parse().map_err(|_| "must be a whole number".to_string())?;
            if n < min || n > max { Err(format!("must be between {min} and {max}")) } else { Ok(n.to_string()) }
        }
        Kind::Decimal { min, max, optional } => {
            if v.is_empty() {
                return if optional { Ok(String::new()) } else { Err("must be a number".to_string()) };
            }
            let n: f64 = v.parse().map_err(|_| "must be a number".to_string())?;
            if !n.is_finite() || n < min || n > max { Err(format!("must be between {min} and {max}")) } else { Ok(format!("{n}")) }
        }
        Kind::Overrides => parse_overrides(v).map(|m| canon_overrides(&m)),
    }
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
}

fn set(s: Option<&String>) -> Option<String> {
    s.map(|v| v.trim().to_string()).filter(|v| !v.is_empty())
}

/// Resolve every setting: a valid environment variable wins and locks it, then a valid stored value, then the default.
/// An invalid value is skipped, never used.
pub fn resolve_all(env: &BTreeMap<String, String>, stored: &BTreeMap<String, String>) -> Vec<Resolved> {
    REGISTRY
        .iter()
        .map(|d| {
            let pick = |raw: Option<String>| raw.and_then(|r| validate(d.name, &r).ok());
            if let Some(v) = pick(set(env.get(d.env))) {
                Resolved { name: d.name, value: v, source: "env var", locked: true }
            } else if let Some(v) = stored.get(d.name).and_then(|r| validate(d.name, r).ok()) {
                Resolved { name: d.name, value: v, source: "ui", locked: false }
            } else {
                Resolved { name: d.name, value: d.default.to_string(), source: "default", locked: false }
            }
        })
        .collect()
}

fn num(values: &BTreeMap<String, String>, n: &str) -> Option<f64> {
    values.get(n).and_then(|v| v.trim().parse::<f64>().ok())
}

fn get<'a>(values: &'a BTreeMap<String, String>, n: &str) -> &'a str {
    values.get(n).map(String::as_str).unwrap_or("")
}

/// The spend ceilings in force: `(daily, monthly)`, each None when unset or zero.
pub fn ceilings(values: &BTreeMap<String, String>) -> (Option<f64>, Option<f64>) {
    let pos = |n: &str| num(values, n).filter(|x| *x > 0.0);
    (pos("budget_daily_usd"), pos("budget_monthly_usd"))
}

/// The facts a settings check rests on.
#[derive(Debug, Clone, Default)]
pub struct CheckContext {
    /// Whether the judge price is known (an unknown price refuses any mode but `off`).
    pub price_known: bool,
    /// The live estimate in USD per day at the settings being checked, when it could be computed.
    pub estimate_usd_per_day: Option<f64>,
}

/// Every reason these values are not allowed (empty = allowed). Exact strings: the page shows them.
pub fn check(values: &BTreeMap<String, String>, ctx: &CheckContext) -> Vec<String> {
    let mut out = Vec::new();
    let mode = get(values, "coverage_mode");
    let (daily, monthly) = ceilings(values);
    if mode != "off" && !ctx.price_known {
        out.push("The judge price per million tokens (in and out) is not known, so spend cannot be counted: coverage cannot be turned on until it is.".to_string());
    }
    if mode == "sample" && num(values, "coverage_sample_rate").unwrap_or(0.0) <= 0.0 {
        out.push("A sample rate of 0 evaluates nothing: use coverage off, or give a rate above 0.".to_string());
    }
    if mode == "budget" && daily.is_none() && monthly.is_none() {
        out.push("Budget coverage needs an amount per day or per month above 0.".to_string());
    }
    if mode == "all" && daily.is_none() && monthly.is_none() {
        if get(values, "no_ceiling_confirmed") != "on" {
            out.push("Evaluating every run needs a spend ceiling (per day or per month), or an explicit confirmation to run without one after reading the estimate.".to_string());
        } else {
            match (num(values, "no_ceiling_ack_usd"), ctx.estimate_usd_per_day) {
                (None, _) => out.push("Running without a spend ceiling needs the acknowledged estimate (USD per day) saved with the confirmation.".to_string()),
                (Some(a), Some(e)) if a + 0.005 < e => out.push(format!(
                    "The acknowledged estimate ${a:.2} per day is below the current estimate ${e:.2} per day: read the new figure and confirm again."
                )),
                _ => {}
            }
        }
    }
    if mode != "off" && units_for(&get(values, "coverage_metrics").split(',').map(str::trim).collect::<Vec<_>>()).is_empty() {
        out.push("Choose at least one metric to evaluate.".to_string());
    }
    match parse_overrides(get(values, "metric_overrides")) {
        Err(e) => out.push(e),
        Ok(map) => {
            let ws_rate = num(values, "coverage_sample_rate").unwrap_or(0.0);
            for (k, o) in &map {
                let cov = o.coverage.as_str();
                if cov != "inherit" && cov != "off" && mode_rank(cov) > mode_rank(mode) {
                    out.push(format!("{k}: coverage '{cov}' is above the workspace coverage '{mode}'; a metric can only be narrowed."));
                }
                if let Some(r) = o.sample_rate {
                    if mode == "sample" && r > ws_rate + 1e-9 {
                        out.push(format!("{k}: sample rate {r}% is above the workspace sample rate {ws_rate}%; a metric can only be narrowed."));
                    }
                    if cov != "sample" && cov != "inherit" {
                        out.push(format!("{k}: a sample rate only applies to coverage 'sample'."));
                    }
                }
            }
        }
    }
    out
}

/// Validate a change of one setting against the others: Ok is the canonical value to store. Cross-field problems are
/// reported by `check` (the caller runs it on the whole result).
pub fn check_change(name: &str, raw: &str) -> Result<String, String> {
    validate(name, raw)
}

pub mod run;

#[cfg(test)]
mod tests;
