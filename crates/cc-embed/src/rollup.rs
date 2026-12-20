//! Monitoring roll-ups and alert rules (enterprise model section 3, decision D-E2).
//!
//! Pure: facts in, verdict out. The control plane gathers content-free aggregate facts for one entity (an
//! organization, a department, a workspace or an application) and this module answers its status (green / amber /
//! red / unknown) with a fixed reason code and a human explanation per signal, the overall status (the worst signal),
//! the integration state of each application, the freshness of the facts, and the alerts the rules raise.
//!
//! Rules of the model:
//! - A signal the caller did not supply is `not_reported` (left out of the roll-up). A signal supplied with a missing
//!   or malformed fact is `unknown`, and `unknown` outranks `green`: missing facts never read as healthy.
//! - Thresholds are validated inputs with safe defaults ([`Thresholds::default`]); an unknown key or an out-of-range
//!   value is `invalid_thresholds`.
//! - Output is deterministic (signals in a fixed order, alerts sorted) and never echoes input text other than the
//!   opaque, validated entity ids the caller supplied as subjects.
//!
//! Ops through `application_config` (`crate::application::call`): `rollup_options` -> the closed lists (levels,
//! statuses, reason codes, alert rules, severities, windows) and the default thresholds; `rollup_evaluate` -> the
//! verdict for one entity.
use serde_json::{json, Map, Value};

/// The levels a roll-up is rendered at.
pub const LEVELS: [&str; 4] = ["org", "department", "workspace", "application"];
/// Statuses, best to worst (unknown sits between green and amber: it is never healthy).
pub const STATUSES: [&str; 4] = ["green", "unknown", "amber", "red"];
/// The time windows a monitoring view may ask for.
pub const WINDOWS: [&str; 3] = ["24h", "7d", "30d"];
/// Alert severities.
pub const SEVERITIES: [&str; 3] = ["info", "warning", "critical"];
/// The signals, in output order.
pub const SIGNALS: [&str; 9] = [
    "budget", "runs", "applications", "agents", "policy", "evaluation", "privacy", "identity", "conformance",
];
/// The closed list of reason codes.
pub const REASONS: [&str; 46] = [
    "ok", "facts_missing", "no_activity",
    "budget_ok", "budget_unset", "budget_warn", "budget_exceeded",
    "runs_ok", "failure_rate_elevated", "failure_rate_high",
    "apps_ok", "apps_none", "apps_awaiting", "apps_delayed", "apps_stale", "config_drift",
    "app_awaiting_connection", "app_connected", "app_first_run_captured", "app_delayed", "app_stale", "app_disabled",
    "agents_ok", "agents_none_expected", "agents_missing", "agents_none_connected",
    "policy_ok", "policy_would_deny", "policy_denied", "prohibited_evaluation",
    "evaluation_ok", "evaluation_none", "evaluation_gate_failed",
    "privacy_ok", "reident_pending", "privacy_mode_changed",
    "identity_ok", "credentials_expiring", "identities_disabled", "delegated_admin_changed",
    "conformance_ok", "conformance_deviations",
    "capability_degraded", "capability_suspended", "quality_breach", "quality_degraded",
];
/// Reasons of a green signal that is green only because nothing is set up (no budget, applications, registered agents
/// or evaluation runs). Such a signal carries `configured: false` so a UI never shows it as healthy.
pub const UNCONFIGURED_REASONS: [&str; 4] = ["budget_unset", "apps_none", "agents_none_expected", "evaluation_none"];
/// The alert rules.
pub const ALERT_RULES: [&str; 9] = [
    "application_stale", "budget_threshold", "capability_degraded", "repeated_would_deny", "credential_expiring",
    "evaluation_gate_failed", "privacy_mode_changed", "delegated_admin_changed", "quality_degraded",
];
/// Freshness states of the facts behind a roll-up.
pub const FRESHNESS: [&str; 4] = ["fresh", "aging", "stale", "unknown"];

const MAX_APPS: usize = 2_000;

/// Validated thresholds (all integers; percentages in whole per cent, rates in per mille).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Thresholds {
    /// An application with no activity for longer than this is `delayed`.
    pub delayed_after_s: i64,
    /// An application with no activity for longer than this is `stale` (alert `application_stale`).
    pub stale_after_s: i64,
    /// Budget burn at or above this per cent is amber (alert, warning).
    pub budget_warn_pct: i64,
    /// Budget burn at or above this per cent is red (alert, critical).
    pub budget_red_pct: i64,
    /// Failed runs per mille at or above this is amber.
    pub failure_amber_permille: i64,
    /// Failed runs per mille at or above this is red.
    pub failure_red_permille: i64,
    /// Would-deny calls at or above this count are `repeated_would_deny`.
    pub would_deny_repeat: i64,
    /// Facts younger than this are fresh.
    pub fresh_s: i64,
    /// Facts older than this are stale (between: aging).
    pub stale_facts_s: i64,
}

impl Default for Thresholds {
    fn default() -> Self {
        Thresholds {
            delayed_after_s: 300,
            stale_after_s: 900,
            budget_warn_pct: 80,
            budget_red_pct: 100,
            failure_amber_permille: 50,
            failure_red_permille: 200,
            would_deny_repeat: 5,
            fresh_s: 120,
            stale_facts_s: 900,
        }
    }
}

const DAY: i64 = 86_400;

fn threshold_bounds(key: &str) -> Option<(i64, i64)> {
    Some(match key {
        "delayed_after_s" | "stale_after_s" => (60, 30 * DAY),
        "budget_warn_pct" | "budget_red_pct" => (1, 1_000),
        "failure_amber_permille" | "failure_red_permille" => (1, 1_000),
        "would_deny_repeat" => (1, 1_000_000),
        "fresh_s" | "stale_facts_s" => (1, 30 * DAY),
        _ => return None,
    })
}

impl Thresholds {
    /// Parse `{key: int}` over the defaults; any unknown key, non-integer, out-of-range or inconsistent pair is refused.
    pub fn parse(value: Option<&Value>) -> Result<Self, &'static str> {
        let mut t = Thresholds::default();
        let Some(value) = value else { return Ok(t) };
        if value.is_null() {
            return Ok(t);
        }
        let map = value.as_object().ok_or("invalid_thresholds")?;
        for (k, v) in map {
            let (lo, hi) = threshold_bounds(k).ok_or("invalid_thresholds")?;
            let n = v.as_i64().filter(|n| (lo..=hi).contains(n)).ok_or("invalid_thresholds")?;
            match k.as_str() {
                "delayed_after_s" => t.delayed_after_s = n,
                "stale_after_s" => t.stale_after_s = n,
                "budget_warn_pct" => t.budget_warn_pct = n,
                "budget_red_pct" => t.budget_red_pct = n,
                "failure_amber_permille" => t.failure_amber_permille = n,
                "failure_red_permille" => t.failure_red_permille = n,
                "would_deny_repeat" => t.would_deny_repeat = n,
                "fresh_s" => t.fresh_s = n,
                _ => t.stale_facts_s = n,
            }
        }
        if t.delayed_after_s >= t.stale_after_s
            || t.budget_warn_pct > t.budget_red_pct
            || t.failure_amber_permille > t.failure_red_permille
            || t.fresh_s >= t.stale_facts_s
        {
            return Err("invalid_thresholds");
        }
        Ok(t)
    }

    fn value(&self) -> Value {
        json!({
            "delayed_after_s": self.delayed_after_s, "stale_after_s": self.stale_after_s,
            "budget_warn_pct": self.budget_warn_pct, "budget_red_pct": self.budget_red_pct,
            "failure_amber_permille": self.failure_amber_permille, "failure_red_permille": self.failure_red_permille,
            "would_deny_repeat": self.would_deny_repeat, "fresh_s": self.fresh_s, "stale_facts_s": self.stale_facts_s,
        })
    }
}

fn rank(status: &str) -> usize {
    STATUSES.iter().position(|s| *s == status).unwrap_or(1)
}

fn id_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= 64 && s.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.-:".contains(&b))
}

/// A non-negative integer fact, or None (missing or malformed).
fn count(m: &Map<String, Value>, key: &str) -> Option<i64> {
    m.get(key).and_then(Value::as_i64).filter(|n| *n >= 0)
}

/// An optional non-negative integer: Ok(None) when absent or null, Err when present and malformed.
fn opt_count(m: &Map<String, Value>, key: &str) -> Result<Option<i64>, ()> {
    match m.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v.as_i64().filter(|n| *n >= 0).map(Some).ok_or(()),
    }
}

struct Signal {
    status: &'static str,
    reason: &'static str,
    explanation: String,
}

fn sig(status: &'static str, reason: &'static str, explanation: String) -> Signal {
    Signal { status, reason, explanation }
}

fn missing() -> Signal {
    sig("unknown", "facts_missing", "Some facts for this signal are missing, so its health is not known.".into())
}

struct Alert {
    rule: &'static str,
    severity: &'static str,
    reason: &'static str,
    subject: Value,
    explanation: String,
}

fn pct(spent: i64, limit: i64) -> i64 {
    ((spent as i128 * 100) / (limit.max(1) as i128)).clamp(0, i64::MAX as i128) as i64
}

fn budget(m: &Map<String, Value>, t: &Thresholds, subject: &Value, alerts: &mut Vec<Alert>) -> Signal {
    let Some(spent) = count(m, "spent_micros") else { return missing() };
    let limit = match opt_count(m, "limit_micros") {
        Ok(Some(l)) if l > 0 => l,
        Ok(_) => return sig("green", "budget_unset", "No budget is set; spend is tracked but not limited.".into()),
        Err(()) => return missing(),
    };
    let p = pct(spent, limit);
    let forecast = count(m, "forecast_micros").map(|f| pct(f, limit));
    let tail = forecast.map(|f| format!(" (forecast {f}% by period end)")).unwrap_or_default();
    if p >= t.budget_red_pct {
        alerts.push(Alert { rule: "budget_threshold", severity: "critical", reason: "budget_exceeded",
            subject: subject.clone(), explanation: format!("Spend is at {p}% of the budget.") });
        return sig("red", "budget_exceeded", format!("Spend is at {p}% of the budget{tail}."));
    }
    if p >= t.budget_warn_pct {
        alerts.push(Alert { rule: "budget_threshold", severity: "warning", reason: "budget_warn",
            subject: subject.clone(), explanation: format!("Spend is at {p}% of the budget.") });
        return sig("amber", "budget_warn", format!("Spend is at {p}% of the budget{tail}."));
    }
    if forecast.is_some_and(|f| f >= t.budget_red_pct) {
        return sig("amber", "budget_warn", format!("Spend is at {p}% of the budget{tail}."));
    }
    sig("green", "budget_ok", format!("Spend is at {p}% of the budget{tail}."))
}

fn runs(m: &Map<String, Value>, t: &Thresholds) -> Signal {
    let (Some(total), Some(failed)) = (count(m, "total"), count(m, "failed")) else { return missing() };
    if failed > total {
        return missing();
    }
    if total == 0 {
        return sig("green", "no_activity", "No runs in this window.".into());
    }
    let rate = ((failed as i128 * 1000) / total as i128) as i64;
    let text = format!("{failed} of {total} runs failed ({}.{}%).", rate / 10, rate % 10);
    if rate >= t.failure_red_permille {
        sig("red", "failure_rate_high", text)
    } else if rate >= t.failure_amber_permille {
        sig("amber", "failure_rate_elevated", text)
    } else {
        sig("green", "runs_ok", text)
    }
}

/// One application's integration state and the alerts it raises.
fn app_state(a: &Map<String, Value>, t: &Thresholds, alerts: &mut Vec<Alert>) -> Result<Value, &'static str> {
    let id = a.get("id").and_then(Value::as_str).filter(|s| id_ok(s)).ok_or("invalid_facts")?;
    let subject = json!({"kind": "application", "id": id});
    let active = a.get("active").and_then(Value::as_bool);
    let heartbeat = opt_count(a, "heartbeat_age_s").map_err(|_| "invalid_facts")?;
    let last_run = opt_count(a, "last_run_age_s").map_err(|_| "invalid_facts")?;
    let ever_run = a.get("ever_run").and_then(Value::as_bool);
    let drift = opt_count(a, "config_drift").map_err(|_| "invalid_facts")?.unwrap_or(0);
    let would_deny = opt_count(a, "would_deny").map_err(|_| "invalid_facts")?.unwrap_or(0);
    let degraded = a.get("uses_degraded_capability").and_then(Value::as_bool).unwrap_or(false);
    let suspended = a.get("uses_suspended_capability").and_then(Value::as_bool).unwrap_or(false);
    let (state, status, reason): (&str, &str, &str) = match (active, ever_run) {
        (Some(false), _) => ("disabled", "green", "app_disabled"),
        (None, _) | (_, None) => ("unknown", "unknown", "facts_missing"),
        (Some(true), Some(ran)) => {
            let activity = match (heartbeat, last_run) {
                (Some(h), Some(r)) => Some(h.min(r)),
                (h, r) => h.or(r),
            };
            match activity {
                None => ("awaiting_connection", "amber", "app_awaiting_connection"),
                Some(age) if age > t.stale_after_s => ("stale", "red", "app_stale"),
                Some(age) if age > t.delayed_after_s => ("delayed", "amber", "app_delayed"),
                Some(_) if ran => ("first_run_captured", "green", "app_first_run_captured"),
                Some(_) => ("connected", "green", "app_connected"),
            }
        }
    };
    if state == "stale" {
        alerts.push(Alert { rule: "application_stale", severity: "warning", reason: "app_stale", subject: subject.clone(),
            explanation: format!("No heartbeat or run for more than {} minutes.", t.stale_after_s / 60) });
    }
    if suspended || degraded {
        let (sev, why) = if suspended { ("critical", "capability_suspended") } else { ("warning", "capability_degraded") };
        alerts.push(Alert { rule: "capability_degraded", severity: sev, reason: why, subject: subject.clone(),
            explanation: if suspended { "A capability this application uses is suspended.".into() }
                         else { "A capability this application uses is degraded.".into() } });
    }
    if would_deny >= t.would_deny_repeat {
        alerts.push(Alert { rule: "repeated_would_deny", severity: "warning", reason: "policy_would_deny",
            subject: subject.clone(), explanation: format!("{would_deny} calls would be denied by the use list.") });
    }
    let (status, reason) = if suspended && rank(status) < rank("red") {
        ("red", "capability_suspended")
    } else if degraded && rank(status) < rank("amber") {
        ("amber", "capability_degraded")
    } else if drift > 0 && rank(status) < rank("amber") {
        ("amber", "config_drift")
    } else {
        (status, reason)
    };
    Ok(json!({"id": id, "state": state, "status": status, "reason": reason, "config_drift": drift}))
}

fn applications(list: &[Value], t: &Thresholds, alerts: &mut Vec<Alert>) -> Result<(Signal, Vec<Value>), &'static str> {
    if list.len() > MAX_APPS {
        return Err("invalid_facts");
    }
    let mut states = Vec::with_capacity(list.len());
    for a in list {
        states.push(app_state(a.as_object().ok_or("invalid_facts")?, t, alerts)?);
    }
    states.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
    let n = |s: &str| states.iter().filter(|v| v["state"] == s).count();
    let worst = states.iter().map(|v| v["status"].as_str().unwrap_or("unknown")).max_by_key(|s| rank(s));
    let (stale, delayed, awaiting, unknown) = (n("stale"), n("delayed"), n("awaiting_connection"), n("unknown"));
    let drift = states.iter().filter(|v| v["reason"] == "config_drift").count();
    let total = states.len();
    let signal = match worst {
        None => sig("green", "apps_none", "No applications are registered.".into()),
        Some("red") => sig("red", if stale > 0 { "apps_stale" } else { "capability_suspended" },
            if stale > 0 { format!("{stale} of {total} applications are stale.") }
            else { "An application uses a suspended capability.".into() }),
        Some("amber") => {
            let reason = if delayed > 0 { "apps_delayed" } else if awaiting > 0 { "apps_awaiting" }
                         else if drift > 0 { "config_drift" } else { "capability_degraded" };
            sig("amber", reason, format!("{delayed} delayed, {awaiting} awaiting connection, {drift} with configuration drift, of {total}."))
        }
        Some("unknown") => sig("unknown", "facts_missing", format!("{unknown} of {total} applications have missing facts.")),
        Some(_) => sig("green", "apps_ok", format!("All {total} applications are connected or idle by choice.")),
    };
    Ok((signal, states))
}

fn agents(m: &Map<String, Value>) -> Signal {
    let (Some(expected), Some(connected)) = (count(m, "expected"), count(m, "connected")) else { return missing() };
    if expected == 0 {
        return sig("green", "agents_none_expected", format!("No registered agents; {connected} instances reporting."));
    }
    if connected == 0 {
        return sig("red", "agents_none_connected", format!("None of {expected} expected agents is connected."));
    }
    if connected < expected {
        return sig("amber", "agents_missing", format!("{connected} of {expected} expected agents are connected."));
    }
    sig("green", "agents_ok", format!("{connected} of {expected} expected agents are connected."))
}

fn policy(m: &Map<String, Value>, t: &Thresholds, subject: &Value, alerts: &mut Vec<Alert>) -> Signal {
    let (Some(would), Some(denied)) = (count(m, "would_deny"), count(m, "denied")) else { return missing() };
    let Ok(prohibited) = opt_count(m, "prohibited_evaluation") else { return missing() };
    let prohibited = prohibited.unwrap_or(0);
    if would >= t.would_deny_repeat {
        alerts.push(Alert { rule: "repeated_would_deny", severity: "warning", reason: "policy_would_deny",
            subject: subject.clone(), explanation: format!("{would} calls would be denied under the current policy.") });
    }
    let text = format!("{denied} denied, {would} would be denied, {prohibited} prohibited evaluation attempts.");
    if prohibited > 0 {
        sig("red", "prohibited_evaluation", text)
    } else if would >= t.would_deny_repeat {
        sig("amber", "policy_would_deny", text)
    } else if denied > 0 {
        sig("amber", "policy_denied", text)
    } else {
        sig("green", "policy_ok", text)
    }
}

fn evaluation(m: &Map<String, Value>, subject: &Value, alerts: &mut Vec<Alert>) -> Signal {
    let (Some(total), Some(failed)) = (count(m, "runs"), count(m, "failed")) else { return missing() };
    let Ok(suspended) = opt_count(m, "suspended_capabilities") else { return missing() };
    let Ok(degraded) = opt_count(m, "degraded_capabilities") else { return missing() };
    // online quality (evaluation v2, E5): `quality: {measured, items}`; the decisions are crate::quality's
    let (mut measured, mut quality): (i64, Vec<Value>) = (0, Vec::new());
    match m.get("quality") {
        None | Some(Value::Null) => {}
        Some(Value::Object(q)) => {
            let Ok(k) = opt_count(q, "measured") else { return missing() };
            measured = k.unwrap_or(0);
            let items = q.get("items").cloned().unwrap_or_else(|| json!([]));
            let Ok(decided) = crate::quality::decide(&json!({"items": items})) else { return missing() };
            quality = decided["results"].as_array().cloned().unwrap_or_default();
            quality.retain(|r| r["alert"] == true);
        }
        Some(_) => return missing(),
    }
    // worst first: breach before degraded, then the larger drop
    quality.sort_by(|a, b| {
        let key = |r: &Value| (if r["decision"] == "breach" { 0 } else { 1 }, -(r["drop"].as_f64().unwrap_or(0.0) * 1e6) as i64);
        key(a).cmp(&key(b))
    });
    for r in &quality {
        let breach = r["decision"] == "breach";
        alerts.push(Alert { rule: "quality_degraded", severity: if breach { "critical" } else { "warning" },
            reason: if breach { "quality_breach" } else { "quality_degraded" },
            subject: json!({"kind": "metric", "id": r["subject_id"]}), explanation: r["explanation"].as_str().unwrap_or("").to_string() });
    }
    if failed > 0 {
        alerts.push(Alert { rule: "evaluation_gate_failed", severity: "warning", reason: "evaluation_gate_failed",
            subject: subject.clone(), explanation: format!("{failed} evaluation runs failed.") });
    }
    let quality_text = |extra: usize| {
        let first = quality[0]["explanation"].as_str().unwrap_or("").to_string();
        if extra > 0 { format!("{first} {extra} more quality metric(s) are also affected.") } else { first }
    };
    if suspended.unwrap_or(0) > 0 {
        return sig("red", "capability_suspended", format!("{} capabilities in use are suspended.", suspended.unwrap_or(0)));
    }
    if quality.first().is_some_and(|r| r["decision"] == "breach") {
        return sig("red", "quality_breach", quality_text(quality.len() - 1));
    }
    if failed > 0 {
        return sig("amber", "evaluation_gate_failed", format!("{failed} of {total} evaluation runs failed."));
    }
    if !quality.is_empty() {
        return sig("amber", "quality_degraded", quality_text(quality.len() - 1));
    }
    if degraded.unwrap_or(0) > 0 {
        return sig("amber", "capability_degraded", format!("{} capabilities in use are degraded.", degraded.unwrap_or(0)));
    }
    if total == 0 && measured == 0 {
        return sig("green", "evaluation_none", "No evaluation runs in this window.".into());
    }
    if measured > 0 {
        return sig("green", "evaluation_ok", format!("{measured} quality metric(s) measured, none degraded or below a floor; {total} evaluation runs, none failed."));
    }
    sig("green", "evaluation_ok", format!("{total} evaluation runs, none failed."))
}

fn privacy(m: &Map<String, Value>, subject: &Value, alerts: &mut Vec<Alert>) -> Signal {
    let (Some(pending), Some(changes)) = (count(m, "pending_reident"), count(m, "mode_changes")) else { return missing() };
    if changes > 0 {
        alerts.push(Alert { rule: "privacy_mode_changed", severity: "info", reason: "privacy_mode_changed",
            subject: subject.clone(), explanation: format!("The telemetry mode changed {changes} times.") });
    }
    if pending > 0 {
        return sig("amber", "reident_pending", format!("{pending} re-identification requests await a decision."));
    }
    if changes > 0 {
        return sig("amber", "privacy_mode_changed", format!("The telemetry mode changed {changes} times in this window."));
    }
    sig("green", "privacy_ok", "No pending re-identification requests or mode changes.".into())
}

fn identity(m: &Map<String, Value>, subject: &Value, alerts: &mut Vec<Alert>) -> Signal {
    let (Some(expiring), Some(disabled)) = (count(m, "expiring_tokens"), count(m, "disabled_identities")) else {
        return missing();
    };
    let Ok(changes) = opt_count(m, "delegated_admin_changes") else { return missing() };
    let changes = changes.unwrap_or(0);
    if expiring > 0 {
        alerts.push(Alert { rule: "credential_expiring", severity: "warning", reason: "credentials_expiring",
            subject: subject.clone(), explanation: format!("{expiring} credentials expire soon.") });
    }
    if changes > 0 {
        alerts.push(Alert { rule: "delegated_admin_changed", severity: "info", reason: "delegated_admin_changed",
            subject: subject.clone(), explanation: format!("{changes} delegated administration changes.") });
    }
    let text = format!("{expiring} credentials expiring soon, {disabled} disabled identities, {changes} delegated admin changes.");
    if expiring > 0 {
        sig("amber", "credentials_expiring", text)
    } else if changes > 0 {
        sig("amber", "delegated_admin_changed", text)
    } else if disabled > 0 {
        sig("green", "identities_disabled", text)
    } else {
        sig("green", "identity_ok", text)
    }
}

fn conformance(m: &Map<String, Value>) -> Signal {
    let (Some(deviating), Some(would)) = (count(m, "deviating"), count(m, "would_deny")) else { return missing() };
    if deviating > 0 || would > 0 {
        return sig("amber", "conformance_deviations",
            format!("{deviating} workspaces or applications deviate from the department policy; {would} would be denied."));
    }
    sig("green", "conformance_ok", "Every workspace and application conforms to the department policy.".into())
}

fn freshness(now: i64, as_of: Option<i64>, t: &Thresholds) -> (&'static str, Option<i64>) {
    match as_of {
        Some(a) if a <= now => {
            let age = now - a;
            (if age <= t.fresh_s { "fresh" } else if age <= t.stale_facts_s { "aging" } else { "stale" }, Some(age))
        }
        _ => ("unknown", None),
    }
}

fn severity_rank(s: &str) -> usize {
    SEVERITIES.iter().position(|x| *x == s).unwrap_or(0)
}

/// The verdict for one entity. Input: `{level, now, as_of?, subject: {kind, id}, thresholds?, facts: {signal: {...}}}`.
pub fn evaluate(input: &Value) -> Result<Value, &'static str> {
    let m = input.as_object().ok_or("invalid_rollup")?;
    if m.keys().any(|k| !["level", "now", "as_of", "subject", "thresholds", "facts"].contains(&k.as_str())) {
        return Err("invalid_rollup");
    }
    let level = m.get("level").and_then(Value::as_str).filter(|l| LEVELS.contains(l)).ok_or("invalid_level")?;
    let now = m.get("now").and_then(Value::as_i64).filter(|n| *n > 0).ok_or("invalid_rollup")?;
    let as_of = match m.get("as_of") {
        None | Some(Value::Null) => None,
        Some(v) => Some(v.as_i64().ok_or("invalid_rollup")?),
    };
    let subject = {
        let s = m.get("subject").and_then(Value::as_object).ok_or("invalid_subject")?;
        let kind = s.get("kind").and_then(Value::as_str).filter(|k| LEVELS.contains(k)).ok_or("invalid_subject")?;
        let id = s.get("id").and_then(Value::as_str).filter(|i| id_ok(i)).ok_or("invalid_subject")?;
        if s.len() != 2 {
            return Err("invalid_subject");
        }
        json!({"kind": kind, "id": id})
    };
    let t = Thresholds::parse(m.get("thresholds"))?;
    let facts = m.get("facts").and_then(Value::as_object).ok_or("invalid_facts")?;
    if facts.keys().any(|k| !SIGNALS.contains(&k.as_str())) {
        return Err("invalid_facts");
    }
    let mut alerts: Vec<Alert> = Vec::new();
    let mut signals = Map::new();
    let mut apps: Vec<Value> = Vec::new();
    let mut not_reported = Vec::new();
    for name in SIGNALS {
        let Some(f) = facts.get(name) else {
            not_reported.push(Value::from(name));
            continue;
        };
        let s = if name == "applications" {
            match f.as_array() {
                Some(list) => {
                    let (s, states) = applications(list, &t, &mut alerts)?;
                    apps = states;
                    s
                }
                None => missing(),
            }
        } else {
            match f.as_object() {
                None => missing(),
                Some(o) => match name {
                    "budget" => budget(o, &t, &subject, &mut alerts),
                    "runs" => runs(o, &t),
                    "agents" => agents(o),
                    "policy" => policy(o, &t, &subject, &mut alerts),
                    "evaluation" => evaluation(o, &subject, &mut alerts),
                    "privacy" => privacy(o, &subject, &mut alerts),
                    "identity" => identity(o, &subject, &mut alerts),
                    _ => conformance(o),
                },
            }
        };
        let configured = !UNCONFIGURED_REASONS.contains(&s.reason);
        signals.insert(name.into(), json!({"status": s.status, "reason": s.reason, "explanation": s.explanation,
                                           "configured": configured}));
    }
    // the worst signal; between equals the first in SIGNALS order (budget before runs before applications ...)
    let worst = SIGNALS
        .iter()
        .enumerate()
        .filter_map(|(i, k)| signals.get(*k).map(|v| (rank(v["status"].as_str().unwrap_or("unknown")), i, v.clone())))
        .max_by(|a, b| a.0.cmp(&b.0).then_with(|| b.1.cmp(&a.1)));
    let (status, reason, explanation) = match worst {
        None => ("unknown", "facts_missing", "No facts were supplied, so health is not known.".to_string()),
        Some((0, _, _)) => ("green", "ok", "Every reported signal is healthy.".to_string()),
        Some((_, _, v)) => (
            STATUSES[rank(v["status"].as_str().unwrap_or("unknown"))],
            REASONS.iter().copied().find(|c| Some(*c) == v["reason"].as_str()).unwrap_or("facts_missing"),
            v["explanation"].as_str().unwrap_or("").to_string(),
        ),
    };
    let (fresh, age) = freshness(now, as_of, &t);
    alerts.sort_by(|a, b| {
        severity_rank(b.severity).cmp(&severity_rank(a.severity))
            .then_with(|| a.rule.cmp(b.rule))
            .then_with(|| a.subject.to_string().cmp(&b.subject.to_string()))
    });
    alerts.dedup_by(|a, b| a.rule == b.rule && a.subject == b.subject && a.reason == b.reason);
    let alerts: Vec<Value> = alerts
        .into_iter()
        .map(|a| json!({"rule": a.rule, "severity": a.severity, "reason": a.reason, "subject": a.subject,
                        "explanation": a.explanation}))
        .collect();
    Ok(json!({
        "level": level, "subject": subject, "status": status, "reason": reason, "explanation": explanation,
        "signals": signals, "not_reported": not_reported, "applications": apps, "alerts": alerts,
        "freshness": fresh, "facts_age_s": age, "as_of": as_of, "thresholds": t.value(),
    }))
}

/// The closed lists and default thresholds a view renders its dropdowns and legends from.
pub fn options() -> Value {
    json!({
        "levels": LEVELS, "statuses": STATUSES, "windows": WINDOWS, "severities": SEVERITIES, "signals": SIGNALS,
        "reasons": REASONS.as_slice(), "alert_rules": ALERT_RULES, "freshness": FRESHNESS,
        "app_states": ["awaiting_connection", "connected", "first_run_captured", "delayed", "stale", "disabled", "unknown"],
        "thresholds": Thresholds::default().value(),
    })
}

// ------------------------------------------------------------------------------------------------ alert evaluation job
/// Stored alert states (content-free alert episodes).
pub const ALERT_STATES: [&str; 3] = ["open", "acknowledged", "resolved"];
/// The scheduled evaluator's default interval (seconds).
pub const ALERT_JOB_INTERVAL_DEFAULT_S: i64 = 300;
/// The scheduled evaluator's interval bounds (seconds, inclusive).
pub const ALERT_JOB_INTERVAL_BOUNDS_S: (i64, i64) = (60, 86_400);

/// `{"interval_s": n}` (absent or null: the default) -> `{"interval_s": n}`; anything else is refused.
pub fn alert_job_options(input: &Value) -> Result<Value, &'static str> {
    let raw = input.get("interval_s").filter(|v| !v.is_null());
    let n = match raw {
        None => ALERT_JOB_INTERVAL_DEFAULT_S,
        Some(v) => v.as_i64().filter(|n| (ALERT_JOB_INTERVAL_BOUNDS_S.0..=ALERT_JOB_INTERVAL_BOUNDS_S.1).contains(n))
            .ok_or("invalid_alert_interval")?,
    };
    Ok(json!({"interval_s": n, "min_s": ALERT_JOB_INTERVAL_BOUNDS_S.0, "max_s": ALERT_JOB_INTERVAL_BOUNDS_S.1}))
}

/// One evaluation pass: `{"current": [key], "stored": [{"key", "state"}]}` -> `{"open": [key], "seen": [key],
/// "resolve": [key]}`. `open`: raised now and not stored, or stored resolved (re-opened; a notification is due);
/// `seen`: raised now and stored open or acknowledged (last_seen moves; an acknowledgement is kept, no notification);
/// `resolve`: stored open or acknowledged and no longer raised. Keys are deduplicated and sorted.
pub fn alert_transitions(input: &Value) -> Result<Value, &'static str> {
    use std::collections::{BTreeMap, BTreeSet};
    let current: BTreeSet<String> = input.get("current").and_then(Value::as_array).ok_or("invalid_alert_state")?
        .iter().map(|v| v.as_str().filter(|s| !s.is_empty() && s.len() <= 128).map(str::to_owned))
        .collect::<Option<_>>().ok_or("invalid_alert_state")?;
    let mut stored: BTreeMap<String, &str> = BTreeMap::new();
    for row in input.get("stored").and_then(Value::as_array).ok_or("invalid_alert_state")? {
        let key = row.get("key").and_then(Value::as_str).filter(|s| !s.is_empty() && s.len() <= 128).ok_or("invalid_alert_state")?;
        let state = row.get("state").and_then(Value::as_str).filter(|s| ALERT_STATES.contains(s)).ok_or("invalid_alert_state")?;
        stored.insert(key.to_owned(), ALERT_STATES.iter().find(|x| **x == state).copied().unwrap_or("open"));
    }
    let (mut open, mut seen, mut resolve) = (Vec::new(), Vec::new(), Vec::new());
    for k in &current {
        match stored.get(k) {
            None | Some(&"resolved") => open.push(k.clone()),
            Some(_) => seen.push(k.clone()),
        }
    }
    for (k, st) in &stored {
        if *st != "resolved" && !current.contains(k) {
            resolve.push(k.clone());
        }
    }
    Ok(json!({"open": open, "seen": seen, "resolve": resolve}))
}

/// A person's action on a stored alert: `{"state", "action": "acknowledge"|"resolve"}` -> `{"state": new}`.
/// Acknowledge: open -> acknowledged. Resolve: open or acknowledged -> resolved. Anything else is refused.
pub fn alert_action(input: &Value) -> Result<Value, &'static str> {
    let state = input.get("state").and_then(Value::as_str).ok_or("invalid_alert_state")?;
    let action = input.get("action").and_then(Value::as_str).ok_or("invalid_alert_action")?;
    let next = match (state, action) {
        ("open", "acknowledge") => "acknowledged",
        ("open" | "acknowledged", "resolve") => "resolved",
        (_, "acknowledge" | "resolve") => return Err("alert_transition_refused"),
        _ => return Err("invalid_alert_action"),
    };
    Ok(json!({"state": next}))
}

/// `application_config` actions of the roll-up family.
pub fn call(action: &str, input: Value) -> Result<Value, &'static str> {
    match action {
        "rollup_options" => Ok(options()),
        "rollup_evaluate" => evaluate(&input),
        "rollup_alert_job" => alert_job_options(&input),
        "rollup_alert_transitions" => alert_transitions(&input),
        "rollup_alert_action" => alert_action(&input),
        _ => Err("unknown_action"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn eval(facts: Value) -> Value {
        evaluate(&json!({"level": "workspace", "now": 1000, "as_of": 990,
                         "subject": {"kind": "workspace", "id": "ws_a"}, "facts": facts})).unwrap()
    }

    #[test]
    fn nothing_set_up_is_marked_not_configured() {
        let v = eval(json!({"budget": {"spent_micros": 1}, "applications": [], "agents": {"expected": 0, "connected": 2},
                            "evaluation": {"runs": 0, "failed": 0}, "runs": {"total": 0, "failed": 0}}));
        for k in ["budget", "applications", "agents", "evaluation"] {
            assert_eq!(v["signals"][k]["configured"], false, "{k}");
            assert_eq!(v["signals"][k]["status"], "green");
        }
        assert_eq!(v["signals"]["runs"]["configured"], true);
        let v = eval(json!({"budget": {"spent_micros": 1, "limit_micros": 100}, "evaluation": {"runs": 2, "failed": 0}}));
        assert_eq!(v["signals"]["budget"]["configured"], true);
        assert_eq!(v["signals"]["evaluation"]["configured"], true);
    }

    #[test]
    fn every_emitted_reason_is_in_the_closed_list() {
        let cases = [
            json!({"budget": {"spent_micros": 90, "limit_micros": 100}}),
            json!({"budget": {"spent_micros": 100, "limit_micros": 100}}),
            json!({"budget": {"spent_micros": 1}}),
            json!({"runs": {"total": 10, "failed": 3}}),
            json!({"runs": {"total": 0, "failed": 0}}),
            json!({"applications": [{"id": "a", "active": true, "ever_run": false}]}),
            json!({"applications": [{"id": "a", "active": true, "ever_run": true, "heartbeat_age_s": 2000}]}),
            json!({"agents": {"expected": 3, "connected": 0}}),
            json!({"policy": {"would_deny": 9, "denied": 1, "prohibited_evaluation": 1}}),
            json!({"evaluation": {"runs": 3, "failed": 1}}),
            json!({"privacy": {"pending_reident": 1, "mode_changes": 1}}),
            json!({"identity": {"expiring_tokens": 1, "disabled_identities": 1, "delegated_admin_changes": 1}}),
            json!({"conformance": {"deviating": 1, "would_deny": 0}}),
            json!({}),
        ];
        for c in cases {
            let v = eval(c);
            assert!(REASONS.contains(&v["reason"].as_str().unwrap()), "{v}");
            for (_, s) in v["signals"].as_object().unwrap() {
                assert!(REASONS.contains(&s["reason"].as_str().unwrap()), "{s}");
            }
            for a in v["alerts"].as_array().unwrap() {
                assert!(REASONS.contains(&a["reason"].as_str().unwrap()));
                assert!(ALERT_RULES.contains(&a["rule"].as_str().unwrap()));
            }
        }
    }

    #[test]
    fn budget_thresholds_and_alerts() {
        let v = eval(json!({"budget": {"spent_micros": 79, "limit_micros": 100}}));
        assert_eq!(v["status"], "green");
        assert!(v["alerts"].as_array().unwrap().is_empty());
        let v = eval(json!({"budget": {"spent_micros": 80, "limit_micros": 100}}));
        assert_eq!((v["status"].as_str(), v["reason"].as_str()), (Some("amber"), Some("budget_warn")));
        assert_eq!(v["alerts"][0]["severity"], "warning");
        let v = eval(json!({"budget": {"spent_micros": 100, "limit_micros": 100}}));
        assert_eq!((v["status"].as_str(), v["reason"].as_str()), (Some("red"), Some("budget_exceeded")));
        assert_eq!(v["alerts"][0]["severity"], "critical");
        // a custom threshold moves the line
        let v = evaluate(&json!({"level": "org", "now": 5, "subject": {"kind": "org", "id": "org_default"},
            "thresholds": {"budget_warn_pct": 50}, "facts": {"budget": {"spent_micros": 60, "limit_micros": 100}}})).unwrap();
        assert_eq!(v["reason"], "budget_warn");
    }

    #[test]
    fn missing_or_malformed_facts_are_never_green() {
        for f in [json!({"budget": {}}), json!({"runs": {"total": 3}}), json!({"runs": {"total": 1, "failed": 2}}),
                  json!({"agents": "x"}), json!({"applications": [{"id": "a", "active": true}]}),
                  json!({"budget": {"spent_micros": -1}}), json!({"applications": "nope"}), json!({})] {
            let v = eval(f.clone());
            assert_eq!(v["status"], "unknown", "{f} -> {v}");
        }
        // unknown outranks green
        let v = eval(json!({"runs": {"total": 5, "failed": 0}, "budget": {}}));
        assert_eq!(v["status"], "unknown");
        // but amber outranks unknown
        let v = eval(json!({"runs": {"total": 10, "failed": 1}, "budget": {}}));
        assert_eq!(v["status"], "amber");
    }

    #[test]
    fn application_integration_states() {
        let v = eval(json!({"applications": [
            {"id": "await", "active": true, "ever_run": false},
            {"id": "conn", "active": true, "ever_run": false, "heartbeat_age_s": 10},
            {"id": "first", "active": true, "ever_run": true, "last_run_age_s": 10},
            {"id": "delay", "active": true, "ever_run": true, "heartbeat_age_s": 400},
            {"id": "stale", "active": true, "ever_run": true, "heartbeat_age_s": 5000, "last_run_age_s": 6000},
            {"id": "off", "active": false, "ever_run": true},
        ]}));
        let states: Vec<(&str, &str)> = v["applications"].as_array().unwrap().iter()
            .map(|a| (a["id"].as_str().unwrap(), a["state"].as_str().unwrap())).collect();
        assert_eq!(states, vec![("await", "awaiting_connection"), ("conn", "connected"), ("delay", "delayed"),
                                ("first", "first_run_captured"), ("off", "disabled"), ("stale", "stale")]);
        assert_eq!((v["status"].as_str(), v["signals"]["applications"]["reason"].as_str()), (Some("red"), Some("apps_stale")));
        let stale: Vec<_> = v["alerts"].as_array().unwrap().iter().filter(|a| a["rule"] == "application_stale").collect();
        assert_eq!(stale.len(), 1);
        assert_eq!(stale[0]["subject"]["id"], "stale");
    }

    #[test]
    fn application_alert_rules() {
        let v = eval(json!({"applications": [
            {"id": "a", "active": true, "ever_run": true, "heartbeat_age_s": 1, "uses_suspended_capability": true, "would_deny": 7},
            {"id": "b", "active": true, "ever_run": true, "heartbeat_age_s": 1, "config_drift": 2},
        ]}));
        let rules: Vec<&str> = v["alerts"].as_array().unwrap().iter().map(|a| a["rule"].as_str().unwrap()).collect();
        assert_eq!(rules, vec!["capability_degraded", "repeated_would_deny"]);
        assert_eq!(v["applications"][0]["reason"], "capability_suspended");
        assert_eq!(v["applications"][1]["reason"], "config_drift");
    }

    #[test]
    fn other_alert_rules() {
        let v = eval(json!({
            "policy": {"would_deny": 5, "denied": 0},
            "evaluation": {"runs": 2, "failed": 1},
            "privacy": {"pending_reident": 0, "mode_changes": 1},
            "identity": {"expiring_tokens": 2, "disabled_identities": 0, "delegated_admin_changes": 1},
        }));
        let mut rules: Vec<&str> = v["alerts"].as_array().unwrap().iter().map(|a| a["rule"].as_str().unwrap()).collect();
        rules.sort();
        assert_eq!(rules, vec!["credential_expiring", "delegated_admin_changed", "evaluation_gate_failed",
                               "privacy_mode_changed", "repeated_would_deny"]);
        // below the repeat threshold: no alert
        let v = eval(json!({"policy": {"would_deny": 4, "denied": 0}}));
        assert!(v["alerts"].as_array().unwrap().is_empty());
        assert_eq!(v["status"], "green");
    }

    #[test]
    fn thresholds_are_validated() {
        for bad in [json!({"nope": 1}), json!({"stale_after_s": 1}), json!({"budget_warn_pct": "80"}),
                    json!({"delayed_after_s": 1000, "stale_after_s": 900}), json!({"budget_warn_pct": 101, "budget_red_pct": 100}), json!([1])] {
            assert_eq!(Thresholds::parse(Some(&bad)), Err("invalid_thresholds"), "{bad}");
        }
        assert_eq!(Thresholds::parse(None), Ok(Thresholds::default()));
    }

    #[test]
    fn freshness_states() {
        let f = |as_of: Value| evaluate(&json!({"level": "org", "now": 10_000, "as_of": as_of,
            "subject": {"kind": "org", "id": "o"}, "facts": {}})).unwrap()["freshness"].clone();
        assert_eq!(f(json!(9_990)), "fresh");
        assert_eq!(f(json!(9_500)), "aging");
        assert_eq!(f(json!(1)), "stale");
        assert_eq!(f(json!(20_000)), "unknown");
        assert_eq!(f(Value::Null), "unknown");
    }

    #[test]
    fn deterministic_and_does_not_echo() {
        let facts = json!({"applications": [{"id": "z", "active": true, "ever_run": false}, {"id": "a", "active": true, "ever_run": false}],
                           "runs": {"total": 1, "failed": 0}});
        assert_eq!(eval(facts.clone()), eval(facts));
        let secret = "SECRET-VALUE-123";
        let out = call("rollup_evaluate", json!({"level": "org", "now": 1, "subject": {"kind": "org", "id": "o"},
            "facts": {"runs": {"total": secret, "failed": 0}}})).unwrap().to_string();
        assert!(!out.contains(secret));
        assert_eq!(call("rollup_evaluate", json!({"level": secret})), Err("invalid_level"));
        assert_eq!(call("rollup_evaluate", json!({"level": "org", "now": 1, "subject": {"kind": "org", "id": "bad id!"}, "facts": {}})),
                   Err("invalid_subject"));
        assert_eq!(call("rollup_evaluate", json!({"level": "org", "now": 1, "subject": {"kind": "org", "id": "o"}, "facts": {"other": {}}})),
                   Err("invalid_facts"));
    }

    #[test]
    fn equal_statuses_report_the_first_signal_in_fixed_order() {
        let v = eval(json!({"budget": {"spent_micros": 90, "limit_micros": 100},
            "applications": [{"id": "a", "active": true, "ever_run": true, "heartbeat_age_s": 1, "config_drift": 1}]}));
        assert_eq!((v["status"].as_str(), v["reason"].as_str()), (Some("amber"), Some("budget_warn")));
    }

    #[test]
    fn alert_job_interval_is_validated() {
        assert_eq!(alert_job_options(&json!({})).unwrap()["interval_s"], 300);
        assert_eq!(alert_job_options(&json!({"interval_s": 60})).unwrap()["interval_s"], 60);
        assert!(alert_job_options(&json!({"interval_s": 59})).is_err());
        assert!(alert_job_options(&json!({"interval_s": "300"})).is_err());
    }

    #[test]
    fn alert_transitions_open_keep_and_resolve() {
        let out = alert_transitions(&json!({"current": ["a", "b", "c", "a"], "stored": [
            {"key": "b", "state": "acknowledged"}, {"key": "c", "state": "resolved"}, {"key": "d", "state": "open"},
            {"key": "e", "state": "resolved"}]})).unwrap();
        assert_eq!(out, json!({"open": ["a", "c"], "seen": ["b"], "resolve": ["d"]}));
        assert!(alert_transitions(&json!({"current": [""], "stored": []})).is_err());
        assert!(alert_transitions(&json!({"current": [], "stored": [{"key": "x", "state": "gone"}]})).is_err());
    }

    #[test]
    fn alert_actions() {
        assert_eq!(alert_action(&json!({"state": "open", "action": "acknowledge"})).unwrap()["state"], "acknowledged");
        assert_eq!(alert_action(&json!({"state": "acknowledged", "action": "resolve"})).unwrap()["state"], "resolved");
        assert_eq!(alert_action(&json!({"state": "resolved", "action": "acknowledge"})), Err("alert_transition_refused"));
        assert_eq!(alert_action(&json!({"state": "open", "action": "delete"})), Err("invalid_alert_action"));
    }

    #[test]
    fn options_are_the_closed_lists() {
        let o = options();
        assert_eq!(o["reasons"].as_array().unwrap().len(), REASONS.len());
        assert_eq!(o["windows"], json!(["24h", "7d", "30d"]));
    }

    fn q_item(metric: &str, cur: f64, prior: f64) -> Value {
        json!({"metric": metric, "workspace": "ws_a", "window": "7d", "floor": 0.8,
               "facts": {"current": {"value": cur, "n": 100}}, "prior": {"current": {"value": prior, "n": 100}}})
    }

    #[test]
    fn quality_data_makes_the_evaluation_signal_configured_and_alerts_through_the_rule() {
        // measured data, nothing wrong: configured green
        let v = eval(json!({"evaluation": {"runs": 0, "failed": 0, "quality": {"measured": 3, "items": []}}}));
        assert_eq!((v["signals"]["evaluation"]["configured"].clone(), v["signals"]["evaluation"]["status"].clone()), (json!(true), json!("green")));
        // a confirmed breach: red with the sentence, one alert on the new rule
        let v = eval(json!({"evaluation": {"runs": 0, "failed": 0, "quality": {"measured": 1, "items": [q_item("task_completion", 0.5, 0.52)]}}}));
        let e = &v["signals"]["evaluation"];
        assert_eq!((e["status"].as_str(), e["reason"].as_str(), e["configured"].as_bool()), (Some("red"), Some("quality_breach"), Some(true)));
        assert!(e["explanation"].as_str().unwrap().contains("Task completion is 0.50 over the last 7d (n=100), below the 0.80 floor"));
        let a = &v["alerts"][0];
        assert_eq!((a["rule"].as_str(), a["severity"].as_str(), a["reason"].as_str()), (Some("quality_degraded"), Some("critical"), Some("quality_breach")));
        assert_eq!(a["subject"], json!({"kind": "metric", "id": "ws_a:all:task_completion"}));
        // an unconfirmed breach (the prior evaluation was fine) is green and raises nothing
        let v = eval(json!({"evaluation": {"runs": 2, "failed": 0, "quality": {"measured": 1, "items": [q_item("task_completion", 0.5, 0.95)]}}}));
        assert_eq!(v["signals"]["evaluation"]["status"], "green");
        assert!(v["alerts"].as_array().unwrap().is_empty());
        // no evaluation runs and no quality data: still not configured
        let v = eval(json!({"evaluation": {"runs": 0, "failed": 0, "quality": {"measured": 0, "items": []}}}));
        assert_eq!(v["signals"]["evaluation"]["configured"], false);
        // malformed quality facts are never green
        assert_eq!(eval(json!({"evaluation": {"runs": 0, "failed": 0, "quality": "x"}}))["status"], "unknown");
    }
}
