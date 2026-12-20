//! Interventions (slice O5, plan 3.6): which controls a run offers, request validation, the verification verdict and
//! the blocking path. A control appears only when it is supported for the run; never a Stop that only changes a label.

use crate::state::StateName;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// What the caller knows about the run beyond its state.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct ControlCtx {
    /// The run's assessed state.
    pub state: StateName,
    /// An outbound notification channel is configured for the workspace.
    #[serde(default)]
    pub notify_channel: bool,
    /// The held request id when the run waits on a debug hold.
    #[serde(default)]
    pub held_ref: Option<String>,
    /// Now, Unix ms.
    #[serde(default)]
    pub now_ms: i64,
    /// The run's newest notify_owner, Unix ms (per-run cooldown).
    #[serde(default)]
    pub last_notify_ms: Option<i64>,
    /// Notifications SENT for the workspace in the last hour, stuck alerts included (the shared cap).
    #[serde(default)]
    pub sent_last_hour: u32,
    /// The workspace's hourly cap (the stuck-alert `notify_per_hour`).
    #[serde(default = "default_per_hour")]
    pub notify_per_hour: u32,
    /// The newest identical request on this run, Unix ms (double-submit window).
    #[serde(default)]
    pub last_same_ms: Option<i64>,
}

fn default_per_hour() -> u32 {
    5
}

/// One notify_owner per run per this many seconds.
pub const NOTIFY_COOLDOWN_S: i64 = 600;
/// An identical request within this many seconds is a double submit.
pub const DEDUPE_S: i64 = 60;

/// One control.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Control {
    /// Action id.
    pub action: &'static str,
    /// Button text.
    pub label: &'static str,
    /// `post` (POST /api/runs/{id}/interventions) or `link` (opens the page that does it).
    pub kind: &'static str,
    /// Page path of a link (without the workspace prefix).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub href: Option<String>,
}

/// The controls of a run.
pub fn controls(c: &ControlCtx) -> Vec<Control> {
    use StateName::*;
    let ended = matches!(c.state, Completed | Failed | Cancelled | EndedUnknown);
    let mut out = Vec::new();
    if c.notify_channel && !ended && c.state != Unknown {
        out.push(Control { action: "notify_owner", label: "Notify workspace owners", kind: "post", href: None });
    }
    if c.state == PossiblyStalled {
        out.push(Control { action: "mark_expected", label: "Mark as expected", kind: "post", href: None });
    }
    if c.state == WaitingApproval {
        if let Some(h) = c.held_ref.as_deref().filter(|h| !h.is_empty()) {
            out.push(Control { action: "review_held", label: "Review held request", kind: "link", href: Some(format!("/debug?held={h}")) });
        }
    }
    if matches!(c.state, PossiblyStalled | WaitingCapacity) {
        out.push(Control { action: "change_budget", label: "Change budget or policy", kind: "link", href: Some("/budget".into()) });
    }
    out
}

/// An intervention request.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Request {
    /// Action id.
    pub action: String,
    /// Reason (mark_expected).
    #[serde(default)]
    pub reason: String,
    /// Expiry in days (mark_expected, 1..=30).
    #[serde(default)]
    pub expires_days: Option<u32>,
}

/// Whether `r` may be recorded for a run in context `c` (a fixed refusal code otherwise).
pub fn validate(c: &ControlCtx, r: &Request) -> Result<(), &'static str> {
    if !controls(c).iter().any(|x| x.kind == "post" && x.action == r.action) {
        return Err("not_supported");
    }
    if r.action == "notify_owner"
        && (c.last_notify_ms.is_some_and(|t| c.now_ms - t < NOTIFY_COOLDOWN_S * 1000) || c.sent_last_hour >= c.notify_per_hour)
    {
        return Err("rate_limited");
    }
    if c.last_same_ms.is_some_and(|t| c.now_ms - t < DEDUPE_S * 1000) {
        return Err("duplicate");
    }
    if r.action == "mark_expected" {
        if r.reason.trim().is_empty() {
            return Err("reason_required");
        }
        if r.reason.chars().count() > MAX_REASON {
            return Err("reason_too_long");
        }
        if r.reason.chars().any(char::is_control) {
            return Err("bad_reason");
        }
        match r.expires_days {
            None | Some(0) => return Err("expiry_required"),
            Some(d) if d > MAX_EXPIRY_DAYS => return Err("expiry_too_long"),
            _ => {}
        }
    }
    Ok(())
}

/// The longest reason, characters.
pub const MAX_REASON: usize = 200;
/// The longest "expected" period, days.
pub const MAX_EXPIRY_DAYS: u32 = 30;

/// The outcome of an intervention.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(missing_docs)]
pub enum Verdict { ProgressSeenAfter, RunEndedAfter, NoProgressWithinWindow, Pending }

/// The verdict of an intervention at `at_ms` with a `window_s` window, at `now_ms`, from the run's newest progress and
/// end. Pure.
pub fn verify(at_ms: i64, window_s: i64, now_ms: i64, last_progress_ms: Option<i64>, ended_ms: Option<i64>) -> Verdict {
    let end = at_ms + window_s * 1000;
    if ended_ms.is_some_and(|e| e >= at_ms && e <= end) {
        Verdict::RunEndedAfter
    } else if last_progress_ms.is_some_and(|p| p > at_ms && p <= end) {
        Verdict::ProgressSeenAfter
    } else if now_ms >= end {
        Verdict::NoProgressWithinWindow
    } else {
        Verdict::Pending
    }
}

/// Hops followed at most.
pub const MAX_DEPTH: usize = 8;

/// One hop of a blocking path.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Hop {
    /// Run id.
    pub run_id: String,
    /// Its state.
    pub state: StateName,
    /// What it waits on (approval / held / child id), the last hop only.
    pub wait_ref: Option<String>,
}

/// From `run` down through waiting children to the deepest waiting descendant and its wait_ref (depth cap MAX_DEPTH).
pub fn blocking_path(run: &str, children: &BTreeMap<String, Vec<String>>, states: &BTreeMap<String, (StateName, Option<String>)>) -> Vec<Hop> {
    use StateName::*;
    let waiting = |s: StateName| matches!(s, WaitingApproval | WaitingUser | WaitingChild | WaitingCapacity | PossiblyStalled);
    let state_of = |id: &str| states.get(id).map(|x| x.0).unwrap_or(Unknown);
    let mut path = vec![Hop { run_id: run.to_string(), state: state_of(run), wait_ref: None }];
    let mut seen = std::collections::BTreeSet::from([run.to_string()]);
    let mut cur = run.to_string();
    while path.len() <= MAX_DEPTH && state_of(&cur) == WaitingChild {
        let next = children.get(&cur).and_then(|cs| cs.iter().find(|c| !seen.contains(*c) && waiting(state_of(c))));
        let Some(n) = next.cloned() else { break };
        seen.insert(n.clone());
        path.push(Hop { run_id: n.clone(), state: state_of(&n), wait_ref: None });
        cur = n;
    }
    if let Some(last) = path.last_mut() {
        last.wait_ref = states.get(&last.run_id).and_then(|x| x.1.clone());
    }
    path
}
