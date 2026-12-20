//! Expectations ("this is expected"): the rules that decide whether a detection may be kept out of the incident list.
//! Pure functions, no I/O, no clock (the caller passes `now`); the same inputs always give the same verdict.
//!
//! Design rules (they are the point; a wrong design hides real incidents):
//! * An expectation has a REQUIRED expiry (default 30 days, at most 180) and never acts at or after it.
//! * It covers a BAND, not the series: the detection's value must be on the expected side of the baseline and no
//!   further than the band's `limit`. A larger deviation on the same series is NOT suppressed; it opens an incident
//!   marked "exceeds expectation".
//! * Scope is explicit: one series and one scope (exact match of the incident signature), and optionally a recurrence
//!   window (days of the week and an hour range, UTC). The detection's whole window must lie inside the recurrence.
//! * A security detection (a guard stop of kind security) or a critical one is never suppressed.
//! * A revoked expectation is inert. A detection that started before the expectation was created is not covered.
//! * Among several expectations that cover a detection, the lowest id is credited (deterministic, order-free).

use serde::{Deserialize, Serialize};

pub const DEFAULT_DAYS: i64 = 30;
pub const MAX_DAYS: i64 = 180;
pub const MIN_DAYS: i64 = 1;
/// The default band: the largest observed value in the incident times this factor.
pub const DEFAULT_CAP_FACTOR: f64 = 1.5;
pub const MIN_CAP_FACTOR: f64 = 1.0;
pub const MAX_CAP_FACTOR: f64 = 5.0;
/// An expectation is shown for review when it lapses within this many days.
pub const REVIEW_WARN_DAYS: i64 = 7;
/// MADs added to the band when the band is built from the baseline median.
pub const MAD_MARGIN: f64 = 3.0;
const MAX_WINDOW_HOURS: i64 = 24 * 8;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Side {
    /// The value went above the baseline; the band is `(baseline, limit]`.
    Above,
    /// The value went below the baseline; the band is `[limit, baseline)`.
    Below,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CapMode {
    /// `limit` = the largest (smallest, for Below) observed value in the incident times (divided by) `cap_factor`.
    Observed,
    /// `limit` = `cap_factor` times the baseline median plus (minus) `MAD_MARGIN` MADs.
    Baseline,
}

/// Days of the week (0 = Monday .. 6 = Sunday, UTC) and an hour range `[start_hour, end_hour)`, hours 0..=24.
/// `start_hour > end_hour` wraps midnight: the part after midnight belongs to the day the range started on.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Recurrence {
    /// Empty = every day.
    #[serde(default)]
    pub days: Vec<u8>,
    pub start_hour: u8,
    pub end_hour: u8,
}

impl Recurrence {
    fn valid(&self) -> bool {
        self.days.iter().all(|d| *d <= 6) && self.start_hour <= 24 && self.end_hour <= 24 && self.start_hour != self.end_hour
    }

    fn has_day(&self, d: i64) -> bool {
        self.days.is_empty() || self.days.iter().any(|x| i64::from(*x) == d)
    }

    /// Is the hour that starts at epoch second `t` inside the recurrence?
    fn contains_hour(&self, t: i64) -> bool {
        let day = t.div_euclid(86_400);
        let dow = (day + 3).rem_euclid(7); // 1970-01-01 was a Thursday
        let hour = t.rem_euclid(86_400) / 3_600;
        let (s, e) = (i64::from(self.start_hour), i64::from(self.end_hour));
        if s < e {
            self.has_day(dow) && hour >= s && hour < e
        } else {
            // wraps midnight: [s, 24) of day D and [0, e) of day D + 1 are one range that belongs to D
            (self.has_day(dow) && hour >= s) || (self.has_day((dow + 6).rem_euclid(7)) && hour < e)
        }
    }

    /// Does the whole window `[start, end)` lie inside the recurrence? A window longer than 8 days never does.
    pub fn covers(&self, start: i64, end: i64) -> bool {
        let first = start - start.rem_euclid(3_600);
        let last = if end > start { end - 1 } else { start };
        if (last - first) / 3_600 > MAX_WINDOW_HOURS {
            return false;
        }
        let mut t = first;
        while t <= last {
            if !self.contains_hour(t) {
                return false;
            }
            t += 3_600;
        }
        true
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Expectation {
    pub id: i64,
    pub series: String,
    pub scope: String,
    pub side: Side,
    /// The edge of the band (see `Side`).
    pub limit: f64,
    pub created_at: i64,
    pub expires_at: i64,
    #[serde(default)]
    pub revoked: bool,
    #[serde(default)]
    pub window: Option<Recurrence>,
}

/// One detection (the `Anomaly` shape plus what the caller knows about it).
#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Detection {
    pub series: String,
    pub scope: String,
    pub window_start: i64,
    pub window_end: i64,
    pub observed: f64,
    pub baseline: f64,
    /// A guard stop of kind security is among what was counted.
    #[serde(default)]
    pub security: bool,
    /// Severity the caller already knows ("critical" is never suppressed).
    #[serde(default)]
    pub severity: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "verdict", rename_all = "snake_case")]
pub enum Verdict {
    /// Inside an expectation: store it as suppressed; open no incident, send no notice.
    Suppress { id: i64 },
    /// On an expectation's series, scope and time, but beyond its band: open the incident, marked "exceeds expectation".
    Exceeds { id: i64 },
    /// No expectation applies.
    None,
}

/// Which side of its baseline the detection is on (`None` when it equals it).
pub fn side_of(observed: f64, baseline: f64) -> Option<Side> {
    if observed > baseline {
        Some(Side::Above)
    } else if observed < baseline {
        Some(Side::Below)
    } else {
        None
    }
}

fn never_suppressed(d: &Detection) -> bool {
    d.security || d.severity.as_deref() == Some("critical")
}

fn live(e: &Expectation, d: &Detection, now: i64) -> bool {
    !e.revoked
        && e.series == d.series
        && e.scope == d.scope
        && now < e.expires_at
        && d.window_start < e.expires_at
        && d.window_start >= e.created_at
        && e.window.as_ref().is_none_or(|w| w.valid() && w.covers(d.window_start, d.window_end))
}

fn inside(e: &Expectation, d: &Detection) -> bool {
    if !d.observed.is_finite() || !e.limit.is_finite() {
        return false;
    }
    match (e.side, side_of(d.observed, d.baseline)) {
        (Side::Above, Some(Side::Above)) => d.observed <= e.limit,
        (Side::Below, Some(Side::Below)) => d.observed >= e.limit,
        _ => false,
    }
}

/// The verdict for one detection at time `now`. Suppress beats Exceeds; the lowest id wins within a kind.
pub fn evaluate(d: &Detection, expectations: &[Expectation], now: i64) -> Verdict {
    if never_suppressed(d) {
        return Verdict::None;
    }
    let mut suppress: Option<i64> = None;
    let mut exceeds: Option<i64> = None;
    for e in expectations.iter().filter(|e| live(e, d, now)) {
        if inside(e, d) {
            suppress = Some(suppress.map_or(e.id, |s| s.min(e.id)));
        } else if side_of(d.observed, d.baseline) == Some(e.side) {
            exceeds = Some(exceeds.map_or(e.id, |s| s.min(e.id)));
        }
    }
    match (suppress, exceeds) {
        (Some(id), _) => Verdict::Suppress { id },
        (None, Some(id)) => Verdict::Exceeds { id },
        _ => Verdict::None,
    }
}

/// An expectation as the user asked for it, before it is stored.
#[derive(Clone, Debug, Deserialize)]
pub struct NewExpectation {
    pub series: String,
    pub scope: String,
    /// The incident's detections: observed values and the baseline median / MAD of the newest one.
    pub observed: Vec<f64>,
    pub baseline: f64,
    #[serde(default)]
    pub mad: f64,
    #[serde(default)]
    pub days: Option<i64>,
    #[serde(default)]
    pub cap_factor: Option<f64>,
    #[serde(default)]
    pub cap_mode: Option<CapMode>,
    #[serde(default)]
    pub window: Option<Recurrence>,
    #[serde(default)]
    pub reason: String,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Refusal {
    UnknownSeries,
    BadDays,
    BadCap,
    BadWindow,
    NoObserved,
    NoReason,
}

impl Refusal {
    pub fn code(&self) -> &'static str {
        match self {
            Refusal::UnknownSeries => "unknown_series",
            Refusal::BadDays => "bad_days",
            Refusal::BadCap => "bad_cap",
            Refusal::BadWindow => "bad_window",
            Refusal::NoObserved => "no_observed",
            Refusal::NoReason => "reason_required",
        }
    }
}

/// The checked, normalised expectation (what is stored).
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Normalised {
    pub series: String,
    pub scope: String,
    pub side: Side,
    pub limit: f64,
    pub created_at: i64,
    pub expires_at: i64,
    pub days: i64,
    pub cap_factor: f64,
    pub cap_mode: CapMode,
    pub window: Option<Recurrence>,
}

/// Check the request and derive the band. The side is that of the incident's newest value against the baseline.
pub fn normalise(n: &NewExpectation, now: i64, known_series: impl Fn(&str) -> bool) -> Result<Normalised, Refusal> {
    if !known_series(&n.series) {
        return Err(Refusal::UnknownSeries);
    }
    if n.reason.trim().is_empty() {
        return Err(Refusal::NoReason);
    }
    let days = n.days.unwrap_or(DEFAULT_DAYS);
    if !(MIN_DAYS..=MAX_DAYS).contains(&days) {
        return Err(Refusal::BadDays);
    }
    let cap = n.cap_factor.unwrap_or(DEFAULT_CAP_FACTOR);
    if !cap.is_finite() || !(MIN_CAP_FACTOR..=MAX_CAP_FACTOR).contains(&cap) {
        return Err(Refusal::BadCap);
    }
    if let Some(w) = &n.window {
        if !w.valid() {
            return Err(Refusal::BadWindow);
        }
    }
    let obs: Vec<f64> = n.observed.iter().copied().filter(|x| x.is_finite()).collect();
    let Some(last) = obs.last().copied() else {
        return Err(Refusal::NoObserved);
    };
    if !n.baseline.is_finite() || !n.mad.is_finite() || n.mad < 0.0 {
        return Err(Refusal::NoObserved);
    }
    let side = side_of(last, n.baseline).unwrap_or(Side::Above);
    let mode = n.cap_mode.unwrap_or(CapMode::Observed);
    let hi = obs.iter().copied().fold(f64::MIN, f64::max);
    let lo = obs.iter().copied().fold(f64::MAX, f64::min);
    let limit = match (mode, side) {
        (CapMode::Observed, Side::Above) => hi * cap,
        (CapMode::Observed, Side::Below) => lo / cap,
        (CapMode::Baseline, Side::Above) => n.baseline * cap + MAD_MARGIN * n.mad,
        (CapMode::Baseline, Side::Below) => (n.baseline / cap - MAD_MARGIN * n.mad).max(0.0),
    };
    // The band never excludes the very values the user saw: widen to them when the chosen mode would cut them off.
    let limit = match side {
        Side::Above => limit.max(hi),
        Side::Below => limit.min(lo),
    };
    Ok(Normalised {
        series: n.series.clone(),
        scope: n.scope.clone(),
        side,
        limit,
        created_at: now,
        expires_at: now + days * 86_400,
        days,
        cap_factor: cap,
        cap_mode: mode,
        window: n.window.clone(),
    })
}

/// A renewal: the new expiry `days` from `now` (the same 1..=180 bounds as a new expectation).
pub fn renew(days: i64, now: i64) -> Result<i64, Refusal> {
    if !(MIN_DAYS..=MAX_DAYS).contains(&days) {
        return Err(Refusal::BadDays);
    }
    Ok(now + days * 86_400)
}

/// Days left before the expectation lapses (rounded up; 0 once lapsed).
pub fn days_left(e: &Expectation, now: i64) -> i64 {
    if now >= e.expires_at {
        0
    } else {
        (e.expires_at - now + 86_399) / 86_400
    }
}

/// Should the review list flag it: it lapses within `REVIEW_WARN_DAYS`, or has lapsed.
pub fn needs_review(e: &Expectation, now: i64) -> bool {
    !e.revoked && e.expires_at - now <= REVIEW_WARN_DAYS * 86_400
}

pub mod json {
    //! JSON entry point of the binding: `expectations_json(op, args)`. Errors are fixed codes.
    use super::*;
    use crate::{group, replay, Anomaly, Bucket};

    #[derive(Debug, PartialEq, Eq)]
    pub enum Error {
        BadOp,
        BadArgs,
        Refused(&'static str),
    }
    impl Error {
        pub fn code(&self) -> &'static str {
            match self {
                Error::BadOp => "bad_op",
                Error::BadArgs => "bad_args",
                Error::Refused(c) => c,
            }
        }
    }

    fn parse<'a, T: Deserialize<'a>>(s: &'a str) -> Result<T, Error> {
        serde_json::from_str(s).map_err(|_| Error::BadArgs)
    }
    fn out(v: serde_json::Value) -> Result<String, Error> {
        serde_json::to_string(&v).map_err(|_| Error::BadArgs)
    }

    #[derive(Deserialize)]
    struct NormArgs {
        #[serde(flatten)]
        new: NewExpectation,
        now: i64,
    }
    #[derive(Deserialize)]
    struct EvalArgs {
        detection: Detection,
        expectations: Vec<Expectation>,
        now: i64,
    }
    #[derive(Deserialize)]
    struct ReviewArgs {
        expectations: Vec<Expectation>,
        now: i64,
    }
    #[derive(Deserialize)]
    struct HB {
        t: i64,
        value: f64,
        #[serde(default = "one")]
        count: f64,
    }
    fn one() -> f64 {
        1.0
    }
    #[derive(Deserialize)]
    struct PreviewArgs {
        /// The candidate, already normalised by `normalise` (its `created_at` is ignored: the preview asks what it
        /// would have done had it existed over the whole period).
        candidate: Expectation,
        series: String,
        scope: String,
        history: Vec<HB>,
        #[serde(default)]
        overrides: String,
        now: i64,
        #[serde(default = "thirty")]
        days: i64,
    }
    fn thirty() -> i64 {
        30
    }

    pub fn expectations_json(op: &str, args: &str) -> Result<String, Error> {
        match op {
            "normalise" => {
                let a: NormArgs = parse(args)?;
                let n = normalise(&a.new, a.now, |s| crate::spec(s).is_some()).map_err(|e| Error::Refused(e.code()))?;
                out(serde_json::to_value(n).map_err(|_| Error::BadArgs)?)
            }
            "evaluate" => {
                let a: EvalArgs = parse(args)?;
                out(serde_json::to_value(evaluate(&a.detection, &a.expectations, a.now)).map_err(|_| Error::BadArgs)?)
            }
            "renew" => {
                #[derive(Deserialize)]
                struct A {
                    days: i64,
                    now: i64,
                }
                let a: A = parse(args)?;
                let at = renew(a.days, a.now).map_err(|e| Error::Refused(e.code()))?;
                out(serde_json::json!({"expires_at": at, "days": a.days}))
            }
            "review" => {
                let a: ReviewArgs = parse(args)?;
                let rows: Vec<_> = a
                    .expectations
                    .iter()
                    .map(|e| serde_json::json!({"id": e.id, "days_left": days_left(e, a.now), "needs_review": needs_review(e, a.now), "lapsed": a.now >= e.expires_at}))
                    .collect();
                out(serde_json::json!({"rows": rows, "warn_days": REVIEW_WARN_DAYS}))
            }
            "preview" => {
                let a: PreviewArgs = parse(args)?;
                let p = crate::json::resolve_params(&a.series, &a.overrides).map_err(|_| Error::BadArgs)?;
                let h: Vec<Bucket> = a.history.iter().map(|b| Bucket { t: b.t, value: b.value, count: b.count }).collect();
                let from = a.now - a.days.clamp(1, 90) * 86_400;
                let mut cand = a.candidate.clone();
                cand.created_at = i64::MIN / 2;
                cand.revoked = false;
                let all: Vec<Anomaly> = replay(&a.series, &a.scope, &h, &p).into_iter().filter(|x| x.window_end >= from).collect();
                let mut suppressed: Vec<bool> = Vec::new();
                let mut exceeds = 0usize;
                for x in &all {
                    let d = Detection {
                        series: x.series.clone(),
                        scope: x.scope.clone(),
                        window_start: x.window_start,
                        window_end: x.window_end,
                        observed: x.observed,
                        baseline: x.baseline,
                        security: false,
                        severity: None,
                    };
                    match evaluate(&d, std::slice::from_ref(&cand), a.now.min(cand.expires_at - 1)) {
                        Verdict::Suppress { .. } => suppressed.push(true),
                        Verdict::Exceeds { .. } => {
                            exceeds += 1;
                            suppressed.push(false)
                        }
                        Verdict::None => suppressed.push(false),
                    }
                }
                // Incidents: the detections grouped as the store would (same signature, 6 h gap). One is suppressed
                // only when every detection in it is.
                let groups = group(&all, crate::GROUP_GAP_SECS);
                let incidents = groups.len();
                let incidents_suppressed = groups
                    .iter()
                    .filter(|g| {
                        all.iter().zip(&suppressed).filter(|(x, _)| x.window_start >= g.first_seen && x.window_end <= g.last_seen).all(|(_, s)| *s)
                    })
                    .count();
                out(serde_json::json!({
                    "days": a.days.clamp(1, 90),
                    "detections": all.len(),
                    "detections_suppressed": suppressed.iter().filter(|s| **s).count(),
                    "detections_exceeding": exceeds,
                    "incidents": incidents,
                    "incidents_suppressed": incidents_suppressed,
                    "history_buckets": h.len(),
                }))
            }
            _ => Err(Error::BadOp),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::json::expectations_json;
    use super::*;

    const H: i64 = 3_600;
    const D: i64 = 86_400;
    // 2026-11-02 00:00:00 UTC, a Monday.
    const MON: i64 = 1_793_577_600;

    fn exp(id: i64) -> Expectation {
        Expectation { id, series: "cost_per_run".into(), scope: "a/b".into(), side: Side::Above, limit: 15.0, created_at: MON - 10 * D, expires_at: MON + 30 * D, revoked: false, window: None }
    }
    fn det(at: i64, observed: f64) -> Detection {
        Detection { series: "cost_per_run".into(), scope: "a/b".into(), window_start: at, window_end: at + H, observed, baseline: 5.0, security: false, severity: None }
    }

    #[test]
    fn monday_epoch_is_a_monday() {
        let r = Recurrence { days: vec![0], start_hour: 0, end_hour: 24 };
        assert!(r.covers(MON, MON + H));
        assert!(!r.covers(MON + D, MON + D + H));
    }

    #[test]
    fn inside_band_suppresses_beyond_cap_exceeds() {
        let es = [exp(1)];
        assert_eq!(evaluate(&det(MON, 10.0), &es, MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON, 15.0), &es, MON), Verdict::Suppress { id: 1 }); // the edge is inside
        assert_eq!(evaluate(&det(MON, 15.01), &es, MON), Verdict::Exceeds { id: 1 });
        // the other direction is a different change: not covered, not marked
        let mut below = det(MON, 1.0);
        below.baseline = 5.0;
        assert_eq!(evaluate(&below, &es, MON), Verdict::None);
        // a different scope or series is untouched
        let mut other = det(MON, 10.0);
        other.scope = "a/c".into();
        assert_eq!(evaluate(&other, &es, MON), Verdict::None);
        other = det(MON, 10.0);
        other.series = "latency_ms".into();
        assert_eq!(evaluate(&other, &es, MON), Verdict::None);
    }

    #[test]
    fn below_side_band() {
        let mut e = exp(1);
        e.side = Side::Below;
        e.limit = 2.0;
        let mut d = det(MON, 3.0);
        assert_eq!(evaluate(&d, &[e.clone()], MON), Verdict::Suppress { id: 1 });
        d.observed = 1.9;
        assert_eq!(evaluate(&d, &[e], MON), Verdict::Exceeds { id: 1 });
    }

    #[test]
    fn never_after_expiry_or_when_revoked_or_before_creation() {
        let e = exp(1);
        let end = e.expires_at;
        assert_eq!(evaluate(&det(end - H, 10.0), &[e.clone()], end - 1), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(end, 10.0), &[e.clone()], end - 1), Verdict::None); // detection at expiry
        assert_eq!(evaluate(&det(end - H, 10.0), &[e.clone()], end), Verdict::None); // tick at expiry
        let mut r = e.clone();
        r.revoked = true;
        assert_eq!(evaluate(&det(MON, 10.0), &[r], MON), Verdict::None);
        assert_eq!(evaluate(&det(e.created_at - 1, 10.0), &[e], MON), Verdict::None);
    }

    #[test]
    fn security_and_critical_are_never_suppressed() {
        let es = [exp(1)];
        let mut d = det(MON, 10.0);
        d.security = true;
        assert_eq!(evaluate(&d, &es, MON), Verdict::None);
        d.security = false;
        d.severity = Some("critical".into());
        assert_eq!(evaluate(&d, &es, MON), Verdict::None);
        d.severity = Some("confirmed".into());
        assert_eq!(evaluate(&d, &es, MON), Verdict::Suppress { id: 1 });
    }

    #[test]
    fn recurrence_days_and_hours() {
        let mut e = exp(1);
        e.window = Some(Recurrence { days: vec![0, 2], start_hour: 9, end_hour: 17 }); // Mon, Wed 09-17
        assert_eq!(evaluate(&det(MON + 9 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON + 16 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON + 17 * H, 10.0), &[e.clone()], MON), Verdict::None); // end is exclusive
        assert_eq!(evaluate(&det(MON + 8 * H, 10.0), &[e.clone()], MON), Verdict::None);
        assert_eq!(evaluate(&det(MON + D + 10 * H, 10.0), &[e.clone()], MON), Verdict::None); // Tuesday
        assert_eq!(evaluate(&det(MON + 2 * D + 10 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        // a detection whose window spills out of the range is not covered
        let mut wide = det(MON + 16 * H, 10.0);
        wide.window_end = MON + 18 * H;
        assert_eq!(evaluate(&wide, &[e], MON), Verdict::None);
    }

    #[test]
    fn recurrence_wraps_midnight_and_belongs_to_the_start_day() {
        let mut e = exp(1);
        e.window = Some(Recurrence { days: vec![0], start_hour: 22, end_hour: 6 }); // Monday 22:00 to Tuesday 06:00
        assert_eq!(evaluate(&det(MON + 22 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON + 23 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON + D, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 }); // Tue 00:00
        assert_eq!(evaluate(&det(MON + D + 5 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON + D + 6 * H, 10.0), &[e.clone()], MON), Verdict::None); // end exclusive
        assert_eq!(evaluate(&det(MON + 3 * H, 10.0), &[e.clone()], MON), Verdict::None); // Monday 03:00 is Sunday's tail
        assert_eq!(evaluate(&det(MON + D + 22 * H, 10.0), &[e.clone()], MON), Verdict::None); // Tuesday night
        // a window crossing midnight inside the range is covered whole
        let mut across = det(MON + 23 * H, 10.0);
        across.window_end = MON + D + 2 * H;
        assert_eq!(evaluate(&across, &[e], MON), Verdict::Suppress { id: 1 });
    }

    #[test]
    fn sunday_tail_wraps_to_monday_start() {
        // Sunday (6) night range: Sunday 22:00 .. Monday 06:00 UTC
        let mut e = exp(1);
        e.window = Some(Recurrence { days: vec![6], start_hour: 22, end_hour: 6 });
        assert_eq!(evaluate(&det(MON + 2 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        assert_eq!(evaluate(&det(MON - 2 * H, 10.0), &[e], MON), Verdict::Suppress { id: 1 });
    }

    #[test]
    fn every_day_when_no_days_given_and_bad_windows_never_match() {
        let mut e = exp(1);
        e.window = Some(Recurrence { days: vec![], start_hour: 0, end_hour: 24 });
        for k in 0..7 {
            assert_eq!(evaluate(&det(MON + k * D + 5 * H, 10.0), &[e.clone()], MON), Verdict::Suppress { id: 1 });
        }
        e.window = Some(Recurrence { days: vec![], start_hour: 5, end_hour: 5 });
        assert_eq!(evaluate(&det(MON + 5 * H, 10.0), &[e.clone()], MON), Verdict::None);
        e.window = Some(Recurrence { days: vec![9], start_hour: 0, end_hour: 24 });
        assert_eq!(evaluate(&det(MON, 10.0), &[e], MON), Verdict::None);
    }

    #[test]
    fn precedence_is_order_free_and_suppress_beats_exceeds() {
        let mut narrow = exp(7);
        narrow.limit = 8.0;
        let wide = exp(3);
        let d = det(MON, 10.0); // beyond 8, inside 15
        assert_eq!(evaluate(&d, &[narrow.clone(), wide.clone()], MON), Verdict::Suppress { id: 3 });
        assert_eq!(evaluate(&d, &[wide, narrow.clone()], MON), Verdict::Suppress { id: 3 });
        let mut n2 = narrow.clone();
        n2.id = 2;
        assert_eq!(evaluate(&d, &[narrow, n2], MON), Verdict::Exceeds { id: 2 });
    }

    fn new(observed: Vec<f64>) -> NewExpectation {
        NewExpectation { series: "cost_per_run".into(), scope: "a/b".into(), observed, baseline: 5.0, mad: 0.5, days: None, cap_factor: None, cap_mode: None, window: None, reason: "planned migration".into() }
    }
    fn known(s: &str) -> bool {
        crate::spec(s).is_some()
    }

    #[test]
    fn normalise_defaults_30_days_and_1_5x_largest_observed() {
        let n = normalise(&new(vec![8.0, 10.0]), MON, known).unwrap();
        assert_eq!(n.days, 30);
        assert_eq!(n.expires_at, MON + 30 * D);
        assert_eq!(n.side, Side::Above);
        assert!((n.limit - 15.0).abs() < 1e-9);
        assert_eq!(n.cap_factor, 1.5);
    }

    #[test]
    fn normalise_refuses_bad_input() {
        let ok = new(vec![10.0]);
        let mut x = ok.clone();
        x.days = Some(181);
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::BadDays);
        x.days = Some(180);
        assert!(normalise(&x, MON, known).is_ok());
        x.days = Some(0);
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::BadDays);
        x = ok.clone();
        x.cap_factor = Some(9.0);
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::BadCap);
        x.cap_factor = Some(f64::NAN);
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::BadCap);
        x = ok.clone();
        x.series = "nope".into();
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::UnknownSeries);
        x = ok.clone();
        x.reason = "  ".into();
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::NoReason);
        x = ok.clone();
        x.observed = vec![];
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::NoObserved);
        x = ok;
        x.window = Some(Recurrence { days: vec![7], start_hour: 0, end_hour: 5 });
        assert_eq!(normalise(&x, MON, known).unwrap_err(), Refusal::BadWindow);
    }

    #[test]
    fn baseline_mode_and_below_side() {
        let mut x = new(vec![9.0]);
        x.cap_mode = Some(CapMode::Baseline);
        let n = normalise(&x, MON, known).unwrap();
        assert!((n.limit - (5.0 * 1.5 + 3.0 * 0.5)).abs() < 1e-9 || n.limit >= 9.0);
        let mut b = new(vec![2.0]);
        b.baseline = 5.0;
        let n = normalise(&b, MON, known).unwrap();
        assert_eq!(n.side, Side::Below);
        assert!(n.limit <= 2.0);
    }

    #[test]
    fn the_band_always_includes_what_the_user_saw() {
        for mode in [CapMode::Observed, CapMode::Baseline] {
            let mut x = new(vec![30.0, 40.0]);
            x.cap_mode = Some(mode);
            x.cap_factor = Some(1.0);
            let n = normalise(&x, MON, known).unwrap();
            assert!(n.limit >= 40.0, "{mode:?} {}", n.limit);
        }
    }

    #[test]
    fn review_flags_the_last_week_and_the_lapsed() {
        let e = exp(1);
        assert!(!needs_review(&e, MON));
        assert!(needs_review(&e, e.expires_at - 7 * D));
        assert!(needs_review(&e, e.expires_at + 1));
        assert_eq!(days_left(&e, e.expires_at - 1), 1);
        assert_eq!(days_left(&e, e.expires_at), 0);
        let mut r = e;
        r.revoked = true;
        assert!(!needs_review(&r, MON + 29 * D));
    }

    // A tiny deterministic generator: the property tests need no extra crate and never flake.
    struct Lcg(u64);
    impl Lcg {
        fn next(&mut self) -> u64 {
            self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            self.0 >> 33
        }
        fn f(&mut self, lo: f64, hi: f64) -> f64 {
            lo + (self.next() % 1_000_000) as f64 / 1_000_000.0 * (hi - lo)
        }
        fn i(&mut self, lo: i64, hi: i64) -> i64 {
            lo + (self.next() % (hi - lo + 1) as u64) as i64
        }
    }
    fn random_exp(g: &mut Lcg, id: i64) -> Expectation {
        let created = MON + g.i(-20, 5) * D;
        Expectation {
            id,
            series: "cost_per_run".into(),
            scope: "a/b".into(),
            side: if g.i(0, 1) == 0 { Side::Above } else { Side::Below },
            limit: g.f(0.0, 30.0),
            created_at: created,
            expires_at: created + g.i(1, 180) * D,
            revoked: g.i(0, 9) == 0,
            window: if g.i(0, 1) == 0 { None } else { Some(Recurrence { days: (0..g.i(0, 3)).map(|_| g.i(0, 6) as u8).collect(), start_hour: g.i(0, 24) as u8, end_hour: g.i(0, 24) as u8 }) },
        }
    }

    #[test]
    fn property_never_beyond_cap_never_after_expiry_never_revoked_deterministic() {
        let mut g = Lcg(42);
        for _ in 0..4_000 {
            let es: Vec<Expectation> = (0..g.i(1, 4)).map(|k| random_exp(&mut g, k + 1)).collect();
            let at = MON + g.i(-30, 220) * D + g.i(0, 23) * H;
            let mut d = det(at, g.f(0.0, 40.0));
            d.baseline = g.f(0.0, 40.0);
            d.window_end = at + g.i(1, 30) * H;
            let now = at + g.i(0, 3) * D;
            let v = evaluate(&d, &es, now);
            // deterministic: the same inputs, and the inputs reversed, give the same verdict
            assert_eq!(v, evaluate(&d, &es, now));
            let mut rev = es.clone();
            rev.reverse();
            assert_eq!(v, evaluate(&d, &rev, now));
            if let Verdict::Suppress { id } = v {
                let e = es.iter().find(|e| e.id == id).unwrap();
                assert!(!e.revoked);
                assert!(now < e.expires_at && d.window_start < e.expires_at, "after expiry");
                assert!(d.window_start >= e.created_at);
                match e.side {
                    Side::Above => assert!(d.observed <= e.limit && d.observed > d.baseline, "beyond the cap"),
                    Side::Below => assert!(d.observed >= e.limit && d.observed < d.baseline, "beyond the cap"),
                }
                if let Some(w) = &e.window {
                    assert!(w.covers(d.window_start, d.window_end));
                }
                // the lowest credited id among all that cover it
                for o in es.iter().filter(|o| o.id < id) {
                    assert!(!matches!(evaluate(&d, std::slice::from_ref(o), now), Verdict::Suppress { .. }));
                }
            }
            // security always wins
            let mut s = d.clone();
            s.security = true;
            assert_eq!(evaluate(&s, &es, now), Verdict::None);
        }
    }

    #[test]
    fn property_recurrence_window_is_honoured() {
        let mut g = Lcg(7);
        for _ in 0..3_000 {
            let w = Recurrence { days: (0..g.i(0, 4)).map(|_| g.i(0, 6) as u8).collect(), start_hour: g.i(0, 23) as u8, end_hour: g.i(1, 24) as u8 };
            if !w.valid() {
                continue;
            }
            let t = MON + g.i(0, 14) * D + g.i(0, 23) * H;
            // the one-hour window covered iff the hour is in the range of the day (or of the previous day when wrapping)
            let dow = ((t.div_euclid(D) + 3).rem_euclid(7)) as u8;
            let prev = (dow + 6) % 7;
            let hour = ((t.rem_euclid(D)) / H) as u8;
            let in_day = |d: u8| w.days.is_empty() || w.days.contains(&d);
            let want = if w.start_hour < w.end_hour {
                in_day(dow) && hour >= w.start_hour && hour < w.end_hour
            } else {
                (in_day(dow) && hour >= w.start_hour) || (in_day(prev) && hour < w.end_hour)
            };
            assert_eq!(w.covers(t, t + H), want, "{w:?} at day {dow} hour {hour}");
        }
    }

    #[test]
    fn renew_keeps_the_bounds() {
        assert_eq!(renew(30, MON), Ok(MON + 30 * D));
        assert_eq!(renew(180, MON), Ok(MON + 180 * D));
        assert_eq!(renew(181, MON), Err(Refusal::BadDays));
        assert_eq!(renew(0, MON), Err(Refusal::BadDays));
        assert_eq!(expectations_json("renew", &format!(r#"{{"days":999,"now":{MON}}}"#)).unwrap_err().code(), "bad_days");
    }

    #[test]
    fn json_surface() {
        let r = expectations_json("normalise", &format!(r#"{{"series":"cost_per_run","scope":"a/b","observed":[10.0],"baseline":5.0,"mad":0.4,"reason":"x","now":{MON}}}"#)).unwrap();
        assert!(r.contains(r#""days":30"#) && r.contains(r#""limit":15.0"#), "{r}");
        assert_eq!(expectations_json("normalise", &format!(r#"{{"series":"cost_per_run","scope":"a","observed":[10.0],"baseline":5.0,"days":400,"reason":"x","now":{MON}}}"#)).unwrap_err().code(), "bad_days");
        assert_eq!(expectations_json("nope", "{}").unwrap_err().code(), "bad_op");
        assert_eq!(expectations_json("evaluate", "junk").unwrap_err().code(), "bad_args");
        let ev = format!(
            r#"{{"detection":{{"series":"cost_per_run","scope":"a/b","window_start":{MON},"window_end":{},"observed":10.0,"baseline":5.0}},"expectations":[{{"id":4,"series":"cost_per_run","scope":"a/b","side":"above","limit":15.0,"created_at":0,"expires_at":{}}}],"now":{MON}}}"#,
            MON + H,
            MON + D
        );
        let r = expectations_json("evaluate", &ev).unwrap();
        assert!(r.contains(r#""verdict":"suppress""#) && r.contains(r#""id":4"#), "{r}");
    }

    #[test]
    fn preview_counts_what_would_have_been_suppressed() {
        // 40 daily-ish hours of steady cost, with two spikes at 20.
        let mut hist = Vec::new();
        for i in 0..(30 * 24) {
            let spike = i == 500 || i == 700;
            hist.push(serde_json::json!({"t": MON - 40 * D + i * H, "value": if spike {20.0} else {5.0 + (i % 3) as f64 * 0.1}, "count": 5.0}));
        }
        let h = serde_json::to_string(&hist).unwrap();
        let cand = format!(r#"{{"id":0,"series":"tokens_per_request","scope":"all","side":"above","limit":25.0,"created_at":0,"expires_at":{}}}"#, MON + 30 * D);
        let args = format!(r#"{{"candidate":{cand},"series":"tokens_per_request","scope":"all","history":{h},"now":{},"days":30}}"#, MON);
        let r: serde_json::Value = serde_json::from_str(&expectations_json("preview", &args).unwrap()).unwrap();
        assert!(r["detections"].as_u64().unwrap() >= 1, "{r}");
        assert_eq!(r["detections"], r["detections_suppressed"], "{r}");
        assert_eq!(r["incidents"], r["incidents_suppressed"], "{r}");
        // a candidate with a tight band suppresses none and marks them exceeding
        let cand = format!(r#"{{"id":0,"series":"tokens_per_request","scope":"all","side":"above","limit":6.0,"created_at":0,"expires_at":{}}}"#, MON + 30 * D);
        let args = format!(r#"{{"candidate":{cand},"series":"tokens_per_request","scope":"all","history":{h},"now":{},"days":30}}"#, MON);
        let r: serde_json::Value = serde_json::from_str(&expectations_json("preview", &args).unwrap()).unwrap();
        assert_eq!(r["detections_suppressed"], 0, "{r}");
        assert_eq!(r["detections_exceeding"], r["detections"], "{r}");
    }
}
