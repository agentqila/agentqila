//! The decisions of the async evaluation pipeline: price tier, estimate, what to queue, the gates of one job, the spend
//! reservation, retries, backpressure and the pause after a judge outage. Pure functions; Python passes facts in.

use super::{ceilings, get, metric, metrics, num, parse_overrides, units_for, CHARS_PER_TOKEN, EXPECTED_OUT_TOKENS, LONG_TIER, MAX_PROMPT_TOKENS};
use crate::eval_judging as ej;
use std::collections::BTreeMap;

/// FNV-1a 64 of a string: the deterministic hash sampling uses (replicas agree).
fn fnv(s: &str) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in s.bytes() {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x0000_0100_0000_01b3);
    }
    h
}

/// Hundredths of a percent in `0..10000` for a key.
fn bucket(key: &str) -> f64 {
    (fnv(key) % 10_000) as f64 / 100.0
}

/// USD per million tokens (in, out) for a call with this many prompt tokens. Above `MAX_PROMPT_TOKENS` a model with a
/// long-prompt tier is priced at it; one without is priced as usual. The pipeline never RUNS such a call (`gate` skips
/// it as too_large): the tier exists so a size can never be billed at the short-prompt price by mistake.
pub fn price_at(provider: &str, model: &str, price_in: Option<f64>, price_out: Option<f64>, prompt_tokens: u64) -> Option<(f64, f64)> {
    if provider == "anthropic" && prompt_tokens > MAX_PROMPT_TOKENS {
        if let Some(t) = LONG_TIER.iter().find(|t| t.0 == model.trim()) {
            return Some((t.1, t.2));
        }
    }
    ej::price(provider, model, price_in, price_out)
}

/// The mode and sample rate one metric runs at: its override when narrower, else the workspace.
pub fn coverage_for(values: &BTreeMap<String, String>, metric_id: &str) -> (String, f64) {
    let ws_mode = get(values, "coverage_mode").to_string();
    let ws_rate = num(values, "coverage_sample_rate").unwrap_or(0.0);
    let ov = parse_overrides(get(values, "metric_overrides")).unwrap_or_default();
    match ov.get(metric_id) {
        Some(o) if o.coverage == "off" => ("off".into(), 0.0),
        Some(o) => {
            let cov = if o.coverage == "inherit" || super::mode_rank(&o.coverage) > super::mode_rank(&ws_mode) { ws_mode.clone() } else { o.coverage.clone() };
            let cap = if ws_mode == "sample" { ws_rate } else { 100.0 };
            (cov, o.sample_rate.unwrap_or(ws_rate).min(cap))
        }
        None => (ws_mode, ws_rate),
    }
}

/// Facts the estimate rests on.
#[derive(Debug, Clone, Default)]
pub struct EstimateFacts {
    /// Finished runs per day at current traffic.
    pub runs_per_day: f64,
    /// Average characters of evidence (input, answer, context, scrubbed) one run carries, each text cut at the cap.
    pub avg_evidence_chars: f64,
    /// Share of runs that failed or errored (0..1), for `always_include_failed`.
    pub failed_share: f64,
    /// Judge price (in, out) USD per million tokens.
    pub price: Option<(f64, f64)>,
}

/// One metric's line of the estimate.
#[derive(Debug, Clone, PartialEq)]
pub struct EstimateLine {
    /// Selectable id.
    pub metric: String,
    /// Share of runs evaluated (0..1).
    pub fraction: f64,
    /// Judge calls per evaluated run.
    pub calls: u32,
    /// USD per evaluated run.
    pub usd_per_run: f64,
    /// USD per day for this metric.
    pub usd_per_day: f64,
    /// Mode this metric runs at.
    pub coverage: String,
}

/// The estimate.
#[derive(Debug, Clone, PartialEq)]
pub struct Estimate {
    /// Lines, one per selected metric (a shared unit is counted once, on its first metric).
    pub lines: Vec<EstimateLine>,
    /// USD per day before any ceiling.
    pub usd_per_day: f64,
    /// USD per day after the daily and monthly ceilings (monthly divided by 30).
    pub usd_per_day_capped: f64,
    /// Whether a ceiling lowers it.
    pub capped: bool,
    /// Evaluated jobs per day.
    pub jobs_per_day: f64,
    /// The sentence the page shows.
    pub headline: String,
}

/// Cost of the selected metrics at current traffic. Err is the exact reason (an unknown price refuses).
pub fn estimate(values: &BTreeMap<String, String>, f: &EstimateFacts) -> Result<Estimate, String> {
    let (pin, pout) = f.price.ok_or_else(|| "The judge price per million tokens is not known, so no estimate can be made.".to_string())?;
    let selected: Vec<&str> = get(values, "coverage_metrics").split(',').map(str::trim).filter(|s| !s.is_empty()).collect();
    let always_failed = get(values, "always_include_failed") == "on";
    let mut lines: Vec<EstimateLine> = Vec::new();
    let mut seen_units: Vec<&str> = Vec::new();
    for id in &selected {
        let Some(m) = metric(id) else { continue };
        if seen_units.contains(&m.unit) {
            continue;
        }
        // a shared unit runs when ANY of its selected metrics is covered: take the widest
        let mut best = ("off".to_string(), 0.0_f64);
        for other in selected.iter().filter(|o| metric(o).map(|x| x.unit) == Some(m.unit)) {
            let (cov, rate) = coverage_for(values, other);
            let frac = fraction_of(&cov, rate, always_failed, f.failed_share);
            if frac > best.1 || (best.0 == "off" && cov != "off") {
                best = (cov, frac);
            }
        }
        seen_units.push(m.unit);
        let tokens = (f.avg_evidence_chars + f64::from(m.rubric_chars)) / CHARS_PER_TOKEN;
        let per_call = tokens * pin / 1e6 + EXPECTED_OUT_TOKENS * pout / 1e6;
        let usd_run = per_call * f64::from(m.calls);
        lines.push(EstimateLine { metric: (*id).to_string(), fraction: best.1, calls: m.calls, usd_per_run: usd_run, usd_per_day: usd_run * best.1 * f.runs_per_day, coverage: best.0 });
    }
    let total: f64 = lines.iter().map(|l| l.usd_per_day).sum();
    let jobs: f64 = lines.iter().map(|l| l.fraction * f.runs_per_day).sum();
    let (daily, monthly) = ceilings(values);
    let mut capped_total = total;
    if let Some(d) = daily {
        capped_total = capped_total.min(d);
    }
    if let Some(mo) = monthly {
        capped_total = capped_total.min(mo / 30.0);
    }
    let capped = capped_total + 1e-12 < total;
    let headline = if capped {
        format!("About ${total:.2} per day at current traffic; the spend ceiling holds it to ${capped_total:.2}.")
    } else if total < 0.005 {
        "Under $0.01 per day at current traffic.".to_string()
    } else {
        format!("About ${total:.2} per day at current traffic.")
    };
    Ok(Estimate { lines, usd_per_day: total, usd_per_day_capped: capped_total, capped, jobs_per_day: jobs, headline })
}

fn fraction_of(cov: &str, rate: f64, always_failed: bool, failed_share: f64) -> f64 {
    match cov {
        "off" => 0.0,
        "sample" => {
            let r = (rate / 100.0).clamp(0.0, 1.0);
            if always_failed { r + (1.0 - r) * failed_share.clamp(0.0, 1.0) } else { r }
        }
        _ => 1.0,
    }
}

/// Facts about one finished run, for deciding whether to queue it.
#[derive(Debug, Clone, Default)]
pub struct RunFacts {
    /// Run id.
    pub run_id: String,
    /// Agent name (empty when none).
    pub agent: String,
    /// The run had errors or was blocked.
    pub failed: bool,
    /// Jobs already queued today for this agent (for the per-agent minimum and stratified priority).
    pub agent_enqueued_today: u32,
}

/// One unit to queue.
#[derive(Debug, Clone, PartialEq)]
pub struct Planned {
    /// Unit to score (a key of the metric table).
    pub unit: String,
    /// Selected metric ids that asked for it.
    pub metrics: Vec<String>,
    /// Higher is claimed first.
    pub priority: i32,
    /// Why it was selected: `all`, `budget`, `sample`, `failed` or `agent_minimum`.
    pub why: String,
}

/// Which units to queue for a finished run. Sampling is a hash of the run id and metric: replicas agree and a metric
/// covered at 10% is a subset of the same metric at 20%.
pub fn plan_enqueue(values: &BTreeMap<String, String>, f: &RunFacts) -> Vec<Planned> {
    let selected: Vec<&str> = get(values, "coverage_metrics").split(',').map(str::trim).filter(|s| !s.is_empty()).collect();
    let always_failed = get(values, "always_include_failed") == "on";
    let min_agent = num(values, "min_per_agent").unwrap_or(0.0) as u32;
    let prio = get(values, "budget_priority");
    let mut out: Vec<Planned> = Vec::new();
    for unit in units_for(&selected) {
        let mut ids: Vec<String> = Vec::new();
        let mut why = "";
        for id in selected.iter().filter(|i| metric(i).map(|m| m.unit) == Some(unit)) {
            let (cov, rate) = coverage_for(values, id);
            let hit = match cov.as_str() {
                "off" => None,
                "all" => Some("all"),
                "budget" => Some("budget"),
                "sample" => {
                    if bucket(&format!("{}:{}", f.run_id, id)) < rate {
                        Some("sample")
                    } else if always_failed && f.failed {
                        Some("failed")
                    } else if !f.agent.is_empty() && f.agent_enqueued_today < min_agent {
                        Some("agent_minimum")
                    } else {
                        None
                    }
                }
                _ => None,
            };
            if let Some(w) = hit {
                ids.push((*id).to_string());
                if why.is_empty() {
                    why = w;
                }
            }
        }
        if ids.is_empty() {
            continue;
        }
        let mut priority = match prio {
            "failures_first" => if f.failed { 3 } else { 1 },
            "stratified" => if f.agent_enqueued_today < 5 { 3 } else if f.agent_enqueued_today < 20 { 2 } else { 1 },
            _ => 1,
        };
        if always_failed && f.failed {
            priority = priority.max(2);
        }
        out.push(Planned { unit: unit.to_string(), metrics: ids, priority, why: why.to_string() });
    }
    out
}

/// Facts the gates of one job rest on.
#[derive(Debug, Clone, Default)]
pub struct GateFacts {
    /// Coverage mode now (a job queued before the mode was turned off is skipped, not run).
    pub coverage_mode: String,
    /// Effective judging mode (`off | metadata | content`) from `eval_judging::effective_mode`.
    pub effective_mode: String,
    /// First reason the judging switch is not `content`, when it is not.
    pub effective_reason: String,
    /// `standard | encrypted | sealed`.
    pub privacy_mode: String,
    /// The client profile stores content (None: unknown client, treated as no).
    pub client_store_content: Option<bool>,
    /// The stored content is readable (redacted or tokenised), not ciphertext or absent.
    pub content_readable: bool,
    /// Which evidence keys exist for this run.
    pub evidence: BTreeMap<String, bool>,
    /// The unit to score.
    pub unit: String,
    /// Estimated prompt tokens of the largest call (scrubbed evidence plus rubric).
    pub prompt_tokens: u64,
}

/// What to do with a job.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GateOutcome {
    /// True: go on to the spend reservation and the judge call.
    pub run: bool,
    /// Job state when not run: `skipped_coverage_off`, `skipped_metadata`, `skipped_sealed`, `skipped_encrypted`,
    /// `skipped_no_content`, `skipped_not_measurable` or `skipped_too_large`; empty when run.
    pub state: String,
    /// Content-free reason: a `not_measurable_no_<key>` code, or the sentence the page shows.
    pub reason: String,
}

fn skip(state: &str, reason: &str) -> GateOutcome {
    GateOutcome { run: false, state: state.into(), reason: reason.into() }
}

/// The privacy and size gates, in order. Nothing here costs money: every skip is recorded by the caller.
pub fn gate(f: &GateFacts) -> GateOutcome {
    if f.coverage_mode == "off" {
        return skip("skipped_coverage_off", "Coverage was turned off before this job ran.");
    }
    match f.privacy_mode.as_str() {
        "sealed" => return skip("skipped_sealed", "Sealed privacy mode never sends content to a judge."),
        "encrypted" => return skip("skipped_encrypted", "Encrypted privacy mode stores ciphertext that cannot be judged."),
        "standard" => {}
        other => return skip("skipped_metadata", &format!("The privacy mode '{other}' is not recognised, so nothing is judged.")),
    }
    if f.effective_mode != "content" {
        let why = if f.effective_reason.is_empty() { format!("Evaluation judging is '{}', so no content is judged.", f.effective_mode) } else { f.effective_reason.clone() };
        return skip("skipped_metadata", &why);
    }
    if f.client_store_content != Some(true) {
        return skip("skipped_no_content", "The client profile does not store content, so there is nothing to judge.");
    }
    if !f.content_readable {
        return skip("skipped_no_content", "No readable stored content for this run.");
    }
    if let Some(m) = metrics().iter().find(|m| m.unit == f.unit) {
        for key in m.needs {
            if !f.evidence.get(*key).copied().unwrap_or(false) {
                let code = match *key {
                    "retrieval_context" => "not_measurable_no_context",
                    "tool_calls" => "not_measurable_no_tool_calls",
                    other => return skip("skipped_not_measurable", &format!("not_measurable_no_{other}")),
                };
                return skip("skipped_not_measurable", code);
            }
        }
    }
    if f.prompt_tokens > MAX_PROMPT_TOKENS {
        return skip("skipped_too_large", &format!("too_large: about {} prompt tokens is above the {} limit, so it is not billed at the long-prompt price.", f.prompt_tokens, MAX_PROMPT_TOKENS));
    }
    GateOutcome { run: true, state: String::new(), reason: String::new() }
}

/// Facts for one spend reservation (all amounts in USD, for the UTC day and month in force).
#[derive(Debug, Clone, Default)]
pub struct ReserveFacts {
    /// Settled spend today.
    pub spent_today: f64,
    /// Reserved by jobs in flight today.
    pub held_today: f64,
    /// Settled spend this month.
    pub spent_month: f64,
    /// Reserved by jobs in flight this month.
    pub held_month: f64,
    /// Daily ceiling.
    pub daily: Option<f64>,
    /// Monthly ceiling.
    pub monthly: Option<f64>,
    /// The reservation asked for.
    pub request: f64,
}

/// `(allowed, reason)`: reason is `daily` or `monthly` when refused. The sum of what is spent and held plus the request
/// must stay within the ceiling, so jobs racing near the limit cannot overspend.
pub fn reserve(f: &ReserveFacts) -> (bool, &'static str) {
    if let Some(d) = f.daily {
        if f.spent_today + f.held_today + f.request > d + 1e-9 {
            return (false, "daily");
        }
    }
    if let Some(m) = f.monthly {
        if f.spent_month + f.held_month + f.request > m + 1e-9 {
            return (false, "monthly");
        }
    }
    (true, "")
}

/// What to do with a failed attempt.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Retry {
    /// `queued` (try again after `delay_s`), `dead` (attempts used up) or `failed` (not worth retrying).
    pub state: String,
    /// Seconds until the next attempt.
    pub delay_s: u64,
    /// The error counts as a judge outage (feeds the pause).
    pub outage: bool,
}

/// Retry rule: transient judge errors back off exponentially (30 s doubling to 30 min, plus up to 9 s of job-specific
/// jitter) until `max_attempts`, then dead-letter; a refusal or a client error fails at once.
pub fn retry(attempt: u32, max_attempts: u32, error: &str, job_key: &str) -> Retry {
    let transient = matches!(error, "network" | "time_budget" | "bad_json" | "http_429" | "judge_unavailable" | "lost_claim")
        || error.strip_prefix("http_").and_then(|c| c.parse::<u32>().ok()).is_some_and(|c| (500..600).contains(&c));
    if !transient {
        return Retry { state: "failed".into(), delay_s: 0, outage: false };
    }
    let outage = error != "lost_claim";
    if attempt >= max_attempts {
        return Retry { state: "dead".into(), delay_s: 0, outage };
    }
    let base = 30u64.saturating_mul(1u64 << attempt.saturating_sub(1).min(10)).min(1800);
    Retry { state: "queued".into(), delay_s: base + fnv(job_key) % 10, outage }
}

/// One queued job as backpressure sees it.
#[derive(Debug, Clone)]
pub struct QueuedJob {
    /// Job id.
    pub id: i64,
    /// Priority (higher first).
    pub priority: i32,
    /// Seconds since it was queued.
    pub age_s: u64,
}

/// Jobs to skip as `skipped_backpressure` (recorded with the reason, never dropped silently): when the oldest job is
/// past `max_age_s`, the jobs past it whose priority is below the highest waiting; when all share one priority, only
/// those past twice the limit. Returns their ids.
pub fn backpressure(jobs: &[QueuedJob], max_age_s: u64) -> Vec<i64> {
    let oldest = jobs.iter().map(|j| j.age_s).max().unwrap_or(0);
    if jobs.is_empty() || oldest <= max_age_s {
        return Vec::new();
    }
    let top = jobs.iter().map(|j| j.priority).max().unwrap_or(0);
    let low = jobs.iter().map(|j| j.priority).min().unwrap_or(0);
    jobs.iter()
        .filter(|j| if top > low { j.priority < top && j.age_s > max_age_s } else { j.age_s > max_age_s.saturating_mul(2) })
        .map(|j| j.id)
        .collect()
}

/// Seconds the workers pause after this many judge outages in a row: none below 3, then 30 s doubling to 10 min.
pub fn pause_s(consecutive_outages: u32) -> u64 {
    if consecutive_outages < 3 { 0 } else { (30u64 << (consecutive_outages - 3).min(5)).min(600) }
}

/// Estimated prompt tokens of one call for evidence of this many characters (the same rule as the estimate).
pub fn prompt_tokens(evidence_chars: u64, rubric_chars: u64) -> u64 {
    ((evidence_chars + rubric_chars) as f64 / CHARS_PER_TOKEN).ceil() as u64
}
