//! Incident lifecycle (plan 2026-11-05, Part 2 (c)): the rules the store applies, as pure functions. No I/O, no clock.
//!
//! * Status: `open -> acknowledged -> resolved`; `open -> resolved` is allowed (a person closing it, or auto-resolve);
//!   `resolved -> open` is a reopen (new matching anomaly within 24 h, or a person). Nothing else.
//! * Merge: a new anomaly joins the unresolved incident of the same signature when it starts within the grouping gap
//!   (6 h) of that incident's last sighting; an older unresolved one is closed (superseded) and a new one opened; a
//!   resolved one reopens when it was resolved less than 24 h ago, else a new incident opens.
//! * Auto-resolve: after `AUTO_RESOLVE_BUCKETS` (6) judged buckets in a row inside the baseline, with no new linked event.
//! * Severity: Suspected (one anomaly) < Confirmed (a guard stop, a quality trip, or 3+ anomalies) < Critical
//!   (security class, such as a denied-tool burst). It only rises while an incident is unresolved.

use serde::{Deserialize, Serialize};

pub const AUTO_RESOLVE_BUCKETS: usize = 6;
pub const REOPEN_WINDOW_SECS: i64 = 24 * 3_600;
pub const CONFIRMED_ANOMALIES: usize = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    Open,
    Acknowledged,
    Resolved,
}

impl Status {
    pub fn parse(s: &str) -> Option<Status> {
        match s {
            "open" => Some(Status::Open),
            "acknowledged" => Some(Status::Acknowledged),
            "resolved" => Some(Status::Resolved),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Severity {
    Suspected,
    Confirmed,
    Critical,
}

impl Severity {
    pub fn parse(s: &str) -> Option<Severity> {
        match s {
            "suspected" => Some(Severity::Suspected),
            "confirmed" => Some(Severity::Confirmed),
            "critical" => Some(Severity::Critical),
            _ => None,
        }
    }
    pub fn as_str(self) -> &'static str {
        match self {
            Severity::Suspected => "suspected",
            Severity::Confirmed => "confirmed",
            Severity::Critical => "critical",
        }
    }
}

/// Is `from -> to` a legal status change? The event kind it writes is `event_kind`.
pub fn can_transition(from: Status, to: Status) -> bool {
    matches!(
        (from, to),
        (Status::Open, Status::Acknowledged)
            | (Status::Open, Status::Resolved)
            | (Status::Acknowledged, Status::Resolved)
            | (Status::Resolved, Status::Open)
    )
}

/// Event kind written for a legal change (`None` for an illegal one).
pub fn event_kind(from: Status, to: Status, auto: bool) -> Option<&'static str> {
    if !can_transition(from, to) {
        return None;
    }
    Some(match (to, auto) {
        (Status::Acknowledged, _) => "acknowledged",
        (Status::Resolved, true) => "auto_resolved",
        (Status::Resolved, false) => "resolved",
        (Status::Open, _) => "reopened",
    })
}

/// What is known about the incident of the same signature, if any.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
pub struct Existing {
    pub status: Status,
    /// End of the last sighting (epoch seconds).
    pub last_seen: i64,
    /// When it was resolved (epoch seconds), for a resolved one.
    #[serde(default)]
    pub resolved_at: Option<i64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    /// No usable incident: open a new one.
    New,
    /// Join the unresolved incident.
    Attach,
    /// The unresolved incident is too old to join: close it (superseded), then open a new one.
    SupersedeThenNew,
    /// Reopen the incident resolved within the reopen window and attach.
    Reopen,
}

/// What to do with an anomaly that starts at `start`, given the incident of its signature. `now` is the tick time.
pub fn decide(existing: Option<&Existing>, start: i64, now: i64, gap_secs: i64) -> Decision {
    match existing {
        None => Decision::New,
        Some(e) => match e.status {
            Status::Open | Status::Acknowledged => {
                if start - e.last_seen <= gap_secs {
                    Decision::Attach
                } else {
                    Decision::SupersedeThenNew
                }
            }
            Status::Resolved => match e.resolved_at {
                Some(r) if now - r < REOPEN_WINDOW_SECS && start >= r - gap_secs => Decision::Reopen,
                _ => Decision::New,
            },
        },
    }
}

/// Auto-resolve rule: enough judged buckets in a row inside the baseline and nothing new linked since.
pub fn should_auto_resolve(in_baseline_buckets: usize, new_linked_events: usize) -> bool {
    in_baseline_buckets >= AUTO_RESOLVE_BUCKETS && new_linked_events == 0
}

/// Severity of an incident from what is attached to it.
pub fn severity(anomalies: usize, guard_stop: bool, quality_trip: bool, security: bool) -> Severity {
    if security {
        Severity::Critical
    } else if guard_stop || quality_trip || anomalies >= CONFIRMED_ANOMALIES {
        Severity::Confirmed
    } else {
        Severity::Suspected
    }
}

/// An unresolved incident never goes down in severity; true when `new` is an escalation of `old`.
pub fn escalates(old: Severity, new: Severity) -> bool {
    new > old
}

// --- owners and escalation (contract 3) -------------------------------------------------------------------------------

/// Hours an incident may stay open and unacknowledged before the one-time escalation (`CC_INCIDENT_ESCALATE_H`).
pub const DEFAULT_ESCALATE_HOURS: i64 = 24;
pub const MAX_ESCALATE_HOURS: i64 = 24 * 30;
pub const MAX_OWNER_ID_LEN: usize = 255;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OwnerType {
    User,
    Group,
    Unassigned,
}

impl OwnerType {
    pub fn parse(s: &str) -> Option<OwnerType> {
        match s {
            "user" => Some(OwnerType::User),
            "group" => Some(OwnerType::Group),
            "unassigned" => Some(OwnerType::Unassigned),
            _ => None,
        }
    }
    pub fn as_str(self) -> &'static str {
        match self {
            OwnerType::User => "user",
            OwnerType::Group => "group",
            OwnerType::Unassigned => "unassigned",
        }
    }
}

/// The checked owner of an assignment: `Err(code)` with a fixed code, `Ok((type, id, changed))` otherwise. A resolved
/// incident takes no owner; `unassigned` takes no id; a user or group needs a clean id. `changed` is false when the
/// owner is the one it already has (assigning twice writes one event).
pub fn check_assign(
    status: Status,
    owner_type: &str,
    owner_id: &str,
    current_type: &str,
    current_id: &str,
) -> Result<(OwnerType, String, bool), &'static str> {
    let t = OwnerType::parse(owner_type).ok_or("bad_owner_type")?;
    if status == Status::Resolved {
        return Err("illegal_transition");
    }
    let id = owner_id.trim();
    match t {
        OwnerType::Unassigned if !id.is_empty() => return Err("bad_owner"),
        OwnerType::User | OwnerType::Group if id.is_empty() || id.len() > MAX_OWNER_ID_LEN || id.chars().any(|c| c.is_control()) => {
            return Err("bad_owner")
        }
        _ => {}
    }
    let (cur_t, cur_id) = (OwnerType::parse(current_type).unwrap_or(OwnerType::Unassigned), current_id.trim());
    let same = cur_t == t && (t == OwnerType::Unassigned || cur_id == id);
    Ok((t, id.to_string(), !same))
}

/// Parse `CC_INCIDENT_ESCALATE_H`: empty or junk gives the default (24); `0` or `off` switches escalation off (0);
/// anything else is clamped to 1..=720.
pub fn escalation_hours(raw: &str) -> i64 {
    let r = raw.trim().to_ascii_lowercase();
    if r.is_empty() {
        return DEFAULT_ESCALATE_HOURS;
    }
    if r == "off" || r == "0" {
        return 0;
    }
    match r.parse::<i64>() {
        Ok(n) if n >= 1 => n.min(MAX_ESCALATE_HOURS),
        _ => DEFAULT_ESCALATE_HOURS,
    }
}

/// Should the one-time escalation fire now: the incident is open (never acknowledged, not resolved), has been open
/// since `open_since` for at least `hours`, and has not been escalated before. `hours == 0` is off.
pub fn should_escalate(status: Status, open_since: i64, already_escalated: bool, now: i64, hours: i64) -> bool {
    hours > 0 && status == Status::Open && !already_escalated && now - open_since >= hours * 3_600
}

/// A run that may have caused or contributed to a detection: its id, what it cost and when it ended (epoch seconds).
#[derive(Clone, Debug, serde::Deserialize)]
pub struct RunRef {
    pub run_id: String,
    #[serde(default)]
    pub cost_usd: f64,
    #[serde(default)]
    pub at: i64,
}

/// The one run a detection is tagged with. A cost-per-run detection is about one expensive run: the costliest (the latest on a
/// tie). Every other series is an aggregate with no single run: the most recent contributing run (the costliest on a tie).
/// No candidate, or an empty id: None (the page shows no run chip).
pub fn primary_run(series: &str, runs: &[RunRef]) -> Option<String> {
    let by_cost = series == "cost_per_run";
    runs.iter()
        .filter(|r| !r.run_id.trim().is_empty())
        .max_by(|a, b| {
            let (ka, kb) = if by_cost { ((a.cost_usd, a.at as f64), (b.cost_usd, b.at as f64)) } else { ((a.at as f64, a.cost_usd), (b.at as f64, b.cost_usd)) };
            ka.0.total_cmp(&kb.0).then(ka.1.total_cmp(&kb.1))
        })
        .map(|r| r.run_id.clone())
}

pub mod json {
    //! JSON entry point shared by the Python binding: `lifecycle_json(op, args)`. Errors are fixed codes.
    use super::*;
    use crate::{spec, Anomaly};

    #[derive(Debug, PartialEq, Eq)]
    pub enum Error {
        BadOp,
        BadArgs,
    }
    impl Error {
        pub fn code(&self) -> &'static str {
            match self {
                Error::BadOp => "bad_op",
                Error::BadArgs => "bad_args",
            }
        }
    }

    #[derive(Deserialize)]
    struct TransitionArgs {
        from: String,
        to: String,
        #[serde(default)]
        auto: bool,
    }
    #[derive(Deserialize)]
    struct DecideArgs {
        #[serde(default)]
        existing: Option<Existing>,
        start: i64,
        now: i64,
        #[serde(default = "default_gap")]
        gap_secs: i64,
    }
    fn default_gap() -> i64 {
        crate::GROUP_GAP_SECS
    }
    #[derive(Deserialize)]
    struct ResolveArgs {
        in_baseline: usize,
        #[serde(default)]
        new_linked: usize,
    }
    #[derive(Deserialize)]
    struct SeverityArgs {
        anomalies: usize,
        #[serde(default)]
        guard_stop: bool,
        #[serde(default)]
        quality_trip: bool,
        #[serde(default)]
        security: bool,
        #[serde(default)]
        current: Option<String>,
    }

    #[derive(Deserialize)]
    struct PrimaryRunArgs {
        series: String,
        runs: Vec<RunRef>,
    }

    fn parse<'a, T: Deserialize<'a>>(s: &'a str) -> Result<T, Error> {
        serde_json::from_str(s).map_err(|_| Error::BadArgs)
    }
    fn out(v: serde_json::Value) -> Result<String, Error> {
        serde_json::to_string(&v).map_err(|_| Error::BadArgs)
    }

    pub fn lifecycle_json(op: &str, args: &str) -> Result<String, Error> {
        match op {
            "transition" => {
                let a: TransitionArgs = parse(args)?;
                let (f, t) = (Status::parse(&a.from).ok_or(Error::BadArgs)?, Status::parse(&a.to).ok_or(Error::BadArgs)?);
                out(serde_json::json!({"ok": can_transition(f, t), "event": event_kind(f, t, a.auto)}))
            }
            "decide" => {
                let a: DecideArgs = parse(args)?;
                let d = decide(a.existing.as_ref(), a.start, a.now, a.gap_secs);
                out(serde_json::json!({"decision": d}))
            }
            "auto_resolve" => {
                let a: ResolveArgs = parse(args)?;
                out(serde_json::json!({"resolve": should_auto_resolve(a.in_baseline, a.new_linked), "needed": AUTO_RESOLVE_BUCKETS}))
            }
            "severity" => {
                let a: SeverityArgs = parse(args)?;
                let mut s = severity(a.anomalies, a.guard_stop, a.quality_trip, a.security);
                let mut escalated = false;
                if let Some(cur) = a.current.as_deref() {
                    let cur = Severity::parse(cur).ok_or(Error::BadArgs)?;
                    escalated = escalates(cur, s);
                    s = s.max(cur); // never down
                }
                out(serde_json::json!({"severity": s.as_str(), "escalated": escalated}))
            }
            "assign" => {
                #[derive(Deserialize)]
                struct A {
                    status: String,
                    owner_type: String,
                    #[serde(default)]
                    owner_id: String,
                    #[serde(default)]
                    current_type: String,
                    #[serde(default)]
                    current_id: String,
                }
                let a: A = parse(args)?;
                let st = Status::parse(&a.status).ok_or(Error::BadArgs)?;
                match check_assign(st, &a.owner_type, &a.owner_id, &a.current_type, &a.current_id) {
                    Ok((t, id, changed)) => out(serde_json::json!({"ok": true, "owner_type": t.as_str(), "owner_id": id, "changed": changed})),
                    Err(code) => out(serde_json::json!({"ok": false, "code": code})),
                }
            }
            "escalate" => {
                #[derive(Deserialize)]
                struct A {
                    status: String,
                    open_since: i64,
                    #[serde(default)]
                    already_escalated: bool,
                    now: i64,
                    hours: i64,
                }
                let a: A = parse(args)?;
                let st = Status::parse(&a.status).ok_or(Error::BadArgs)?;
                out(serde_json::json!({"escalate": should_escalate(st, a.open_since, a.already_escalated, a.now, a.hours)}))
            }
            "escalation_hours" => {
                #[derive(Deserialize)]
                struct A {
                    #[serde(default)]
                    raw: String,
                }
                let a: A = parse(args)?;
                out(serde_json::json!({"hours": escalation_hours(&a.raw)}))
            }
            "explain" => {
                let a: Anomaly = parse(args)?;
                out(explain(&a))
            }
            "primary_run" => {
                let a: PrimaryRunArgs = parse(args)?;
                out(serde_json::json!({"run_id": primary_run(&a.series, &a.runs)}))
            }
            _ => Err(Error::BadOp),
        }
    }

    fn money(x: f64) -> String {
        if x.abs() >= 100.0 { format!("${x:.0}") } else { format!("${x:.2}") }
    }

    /// Format `x` in the series' unit.
    pub fn fmt_value(unit: &str, x: f64) -> String {
        match unit {
            "usd" => money(x),
            "fraction" => format!("{:.1}%", x * 100.0),
            "ms" => format!("{x:.0} ms"),
            "tokens" => format!("{x:.0} tokens"),
            "count" => format!("{x:.0}"),
            _ => format!("{x:.2}"),
        }
    }

    /// Plain-words explanation of one anomaly: what happened, versus what, why it matters, what to do. JS renders it.
    pub fn explain(a: &Anomaly) -> serde_json::Value {
        let sp = spec(&a.series);
        let (title, unit) = sp.as_ref().map(|s| (s.title, s.unit)).unwrap_or(("This measure", ""));
        let (why, todo): (&str, Vec<&str>) = match a.series.as_str() {
            "cost_per_run" => (
                "A run that costs far more than its usual cost burns budget; a loop or an oversized context is the usual cause.",
                vec!["Open the linked runs and look at the largest turns.", "Check the Safety page for a loop or limit rule that did not fire.", "If this was planned, mark it as expected."],
            ),
            "tokens_per_request" => (
                "Requests carrying many more tokens than usual cost more and answer slower; something is adding context.",
                vec!["Look at what changed in the prompt or the files the agent reads.", "Check compression is still on for these requests."],
            ),
            "latency_ms" => (
                "Slower answers hold up every agent that waits for them; the provider or the request size changed.",
                vec!["Compare with the provider status page.", "Check whether the requests grew (tokens per request)."],
            ),
            "cache_miss_rate" => (
                "Cache misses re-bill the whole prefix at the full price; a changed system prompt or tool list is the usual cause.",
                vec!["Open the Cache page and read the miss reasons.", "Look for a prompt or tool-list change in the last hours."],
            ),
            "compression_ratio" => (
                "A change in how much the compressor saves means the content mix changed, or the compressor stopped working.",
                vec!["Open the Savings page for the affected days.", "Check the compression level has not been changed."],
            ),
            "guard_blocks" => (
                "A burst of guard blocks means an agent keeps hitting a rule, often a loop.",
                vec!["Open the Safety page and read the blocked requests.", "Stop or fix the agent that is retrying."],
            ),
            "tool_error_rate" => (
                "Tools failing far more than usual waste turns and money, and often point at a broken integration.",
                vec!["Open the Tools page and find the failing tool.", "Check the tool's server or credentials."],
            ),
            _ => ("The measure moved far outside its usual range.", vec!["Open the linked runs and compare with the days before."]),
        };
        let delta = a.observed - a.baseline;
        let dir = if delta >= 0.0 { "above" } else { "below" };
        let spread = if a.mad > 0.0 { format!(", with a typical spread (MAD) of {}", fmt_value(unit, a.mad)) } else { String::new() };
        serde_json::json!({
            "what": format!("{title} reached {} ({}) in this window.", fmt_value(unit, a.observed), a.scope_label()),
            "versus": format!(
                "Its own recent median is {}{spread}. The new value is {} {dir} the median, {:.1} robust deviations away.",
                fmt_value(unit, a.baseline), fmt_value(unit, delta.abs()), a.robust_z.abs()
            ),
            "why": why,
            "todo": todo,
            "observed": a.observed,
            "baseline": a.baseline,
            "mad": a.mad,
            "robust_z": a.robust_z,
            "unit": unit,
            "title": title,
        })
    }

    trait ScopeLabel {
        fn scope_label(&self) -> String;
    }
    impl ScopeLabel for Anomaly {
        fn scope_label(&self) -> String {
            if self.scope.is_empty() || self.scope == "all" { "all traffic".into() } else { self.scope.clone() }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::json::lifecycle_json;
    use super::*;

    const H: i64 = 3_600;

    #[test]
    fn primary_run_picks_one_run_or_none() {
        let runs = r#"[{"run_id":"a","cost_usd":1.0,"at":300},{"run_id":"b","cost_usd":9.0,"at":100},{"run_id":"c","cost_usd":2.0,"at":200}]"#;
        let pick = |series: &str, runs: &str| -> serde_json::Value {
            serde_json::from_str::<serde_json::Value>(&lifecycle_json("primary_run", &format!(r#"{{"series":"{series}","runs":{runs}}}"#)).unwrap()).unwrap()["run_id"].clone()
        };
        assert_eq!(pick("cost_per_run", runs), "b", "the costliest run for a cost-per-run detection");
        assert_eq!(pick("guard_blocks", runs), "a", "the most recent run for an aggregate");
        assert_eq!(pick("guard_blocks", "[]"), serde_json::Value::Null, "no run: no tag");
        assert_eq!(pick("guard_blocks", r#"[{"run_id":""}]"#), serde_json::Value::Null);
    }

    #[test]
    fn transitions_allowed_and_refused() {
        use Status::*;
        for (f, t, ok) in [
            (Open, Acknowledged, true),
            (Open, Resolved, true),
            (Acknowledged, Resolved, true),
            (Resolved, Open, true),
            (Acknowledged, Open, false),
            (Resolved, Acknowledged, false),
            (Open, Open, false),
            (Resolved, Resolved, false),
        ] {
            assert_eq!(can_transition(f, t), ok, "{f:?}->{t:?}");
            assert_eq!(event_kind(f, t, false).is_some(), ok);
        }
        assert_eq!(event_kind(Open, Resolved, true), Some("auto_resolved"));
        assert_eq!(event_kind(Open, Resolved, false), Some("resolved"));
        assert_eq!(event_kind(Resolved, Open, true), Some("reopened"));
    }

    #[test]
    fn merge_rule_six_hours_and_reopen_window() {
        let open = Existing { status: Status::Open, last_seen: 100 * H, resolved_at: None };
        assert_eq!(decide(None, 0, 0, 6 * H), Decision::New);
        assert_eq!(decide(Some(&open), 106 * H, 106 * H, 6 * H), Decision::Attach); // exactly 6 h after
        assert_eq!(decide(Some(&open), 100 * H + 30 * 60, 101 * H, 6 * H), Decision::Attach);
        assert_eq!(decide(Some(&open), 106 * H + 1, 107 * H, 6 * H), Decision::SupersedeThenNew);
        let ack = Existing { status: Status::Acknowledged, ..open };
        assert_eq!(decide(Some(&ack), 101 * H, 101 * H, 6 * H), Decision::Attach);
        let done = Existing { status: Status::Resolved, last_seen: 100 * H, resolved_at: Some(110 * H) };
        assert_eq!(decide(Some(&done), 111 * H, 112 * H, 6 * H), Decision::Reopen);
        assert_eq!(decide(Some(&done), 111 * H, 133 * H, 6 * H), Decision::Reopen); // 23 h
        assert_eq!(decide(Some(&done), 111 * H, 134 * H, 6 * H), Decision::New); // 24 h passed
        let no_time = Existing { status: Status::Resolved, last_seen: 0, resolved_at: None };
        assert_eq!(decide(Some(&no_time), 5, 5, 6 * H), Decision::New);
    }

    #[test]
    fn auto_resolve_needs_six_quiet_buckets_and_nothing_new() {
        assert!(!should_auto_resolve(5, 0));
        assert!(should_auto_resolve(6, 0));
        assert!(should_auto_resolve(40, 0));
        assert!(!should_auto_resolve(6, 1));
    }

    #[test]
    fn severity_ladder_and_never_down() {
        assert_eq!(severity(1, false, false, false), Severity::Suspected);
        assert_eq!(severity(2, false, false, false), Severity::Suspected);
        assert_eq!(severity(3, false, false, false), Severity::Confirmed);
        assert_eq!(severity(1, true, false, false), Severity::Confirmed);
        assert_eq!(severity(1, false, true, false), Severity::Confirmed);
        assert_eq!(severity(1, false, false, true), Severity::Critical);
        assert!(escalates(Severity::Suspected, Severity::Confirmed));
        assert!(!escalates(Severity::Critical, Severity::Confirmed));
        let r = lifecycle_json("severity", r#"{"anomalies":1,"current":"confirmed"}"#).unwrap();
        assert!(r.contains(r#""severity":"confirmed""#) && r.contains(r#""escalated":false"#), "{r}");
        let r = lifecycle_json("severity", r#"{"anomalies":4,"current":"suspected"}"#).unwrap();
        assert!(r.contains(r#""escalated":true"#), "{r}");
    }

    #[test]
    fn json_surface_refuses_junk_with_fixed_codes() {
        assert_eq!(lifecycle_json("nope", "{}").unwrap_err().code(), "bad_op");
        assert_eq!(lifecycle_json("transition", "not json").unwrap_err().code(), "bad_args");
        assert_eq!(lifecycle_json("transition", r#"{"from":"x","to":"open"}"#).unwrap_err().code(), "bad_args");
        let r = lifecycle_json("transition", r#"{"from":"acknowledged","to":"open"}"#).unwrap();
        assert!(r.contains(r#""ok":false"#), "{r}");
    }

    #[test]
    fn explain_is_plain_and_uses_the_unit() {
        let a = r#"{"series":"cache_miss_rate","scope":"all","window_start":0,"window_end":3600,"observed":0.38,"baseline":0.04,"robust_z":9.5,"mad":0.01,"index":3}"#;
        let r = lifecycle_json("explain", a).unwrap();
        assert!(r.contains("38.0%") && r.contains("4.0%") && r.contains("Cache-miss rate"), "{r}");
        let a = r#"{"series":"nonsense","scope":"","window_start":0,"window_end":1,"observed":2.0,"baseline":1.0,"robust_z":5.0,"index":0}"#;
        assert!(lifecycle_json("explain", a).unwrap().contains("This measure"));
    }

    #[test]
    fn assign_rules() {
        use Status::*;
        assert_eq!(check_assign(Open, "user", "ana", "unassigned", ""), Ok((OwnerType::User, "ana".to_string(), true)));
        assert_eq!(check_assign(Acknowledged, "group", "grp_1", "user", "ana"), Ok((OwnerType::Group, "grp_1".to_string(), true)));
        assert_eq!(check_assign(Open, "user", " ana ", "user", "ana"), Ok((OwnerType::User, "ana".to_string(), false))); // same owner: no event
        assert_eq!(check_assign(Open, "unassigned", "", "user", "ana"), Ok((OwnerType::Unassigned, String::new(), true)));
        assert_eq!(check_assign(Open, "unassigned", "", "", ""), Ok((OwnerType::Unassigned, String::new(), false)));
        assert_eq!(check_assign(Resolved, "user", "ana", "", ""), Err("illegal_transition"));
        assert_eq!(check_assign(Open, "robot", "x", "", ""), Err("bad_owner_type"));
        assert_eq!(check_assign(Open, "user", "", "", ""), Err("bad_owner"));
        assert_eq!(check_assign(Open, "unassigned", "ana", "", ""), Err("bad_owner"));
        assert_eq!(check_assign(Open, "user", "a\u{7}b", "", ""), Err("bad_owner"));
        assert_eq!(check_assign(Open, "user", &"x".repeat(256), "", ""), Err("bad_owner"));
        let r = lifecycle_json("assign", r#"{"status":"open","owner_type":"user","owner_id":"ana"}"#).unwrap();
        assert!(r.contains(r#""changed":true"#), "{r}");
        let r = lifecycle_json("assign", r#"{"status":"resolved","owner_type":"user","owner_id":"ana"}"#).unwrap();
        assert!(r.contains(r#""ok":false"#) && r.contains("illegal_transition"), "{r}");
    }

    #[test]
    fn escalation_is_one_time_open_and_unacknowledged_only() {
        use Status::*;
        let h = 24;
        assert!(!should_escalate(Open, 0, false, 24 * H - 1, h));
        assert!(should_escalate(Open, 0, false, 24 * H, h));
        assert!(!should_escalate(Open, 0, true, 100 * H, h)); // already done: once
        assert!(!should_escalate(Acknowledged, 0, false, 100 * H, h));
        assert!(!should_escalate(Resolved, 0, false, 100 * H, h));
        assert!(!should_escalate(Open, 0, false, 100 * H, 0)); // off
        assert_eq!(escalation_hours(""), 24);
        assert_eq!(escalation_hours("6"), 6);
        assert_eq!(escalation_hours("off"), 0);
        assert_eq!(escalation_hours("0"), 0);
        assert_eq!(escalation_hours("junk"), 24);
        assert_eq!(escalation_hours("-3"), 24);
        assert_eq!(escalation_hours("99999"), 720);
        let r = lifecycle_json("escalate", r#"{"status":"open","open_since":0,"now":90000,"hours":24}"#).unwrap();
        assert!(r.contains(r#""escalate":true"#), "{r}");
        assert!(lifecycle_json("escalation_hours", r#"{"raw":"12"}"#).unwrap().contains("12"));
    }
}
