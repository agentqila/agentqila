//! The run-state reducer (plan 3.1-3.3): `Fact` -> `RunState` (pure, time-free) and `assess` (applies time).
//!
//! A `Fact` is the `cc/run-state-event/v1` contract event; proxy-derived facts (span open/close, usage rows, 429
//! steps, debug holds, A2A task states) take the same shape with `source: proxy|debug|a2a` (the O2 adapter).
//! Stall thresholds come from [`crate::rules_stuck`], so a run the reducer calls `possibly_stalled` is one the
//! stuck-alert rules would raise.

use crate::rules_stuck::{severity, Expectations};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

/// Event kind.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind { ActivityStart, ActivityEnd, WaitStart, WaitEnd, Heartbeat, Progress, Terminal }

/// Who reported the fact.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Source { Embed, HostHook, A2a, McpGateway, Proxy, Debug }

/// Whether a source reported the fact explicitly or it was derived from proxy rows.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Basis { Observed, Inferred }

/// Activity kind.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Activity { Model, Tool, Subagent }

/// Wait reason.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Wait { User, Approval, Child, Capacity }

/// Terminal outcome.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome { Completed, Failed, Cancelled }

/// One fact (`cc/run-state-event/v1`). Validation (uuid, lengths, no content) is the ingest's job (O4);
/// `correlation` is not needed by the reducer and is ignored.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct Fact {
    /// Kind.
    pub kind: Kind,
    /// Run id.
    pub run_id: String,
    /// Parent run id.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parent_run_id: Option<String>,
    /// Source.
    pub source: Source,
    /// Sequence number per (source, epoch).
    pub seq: u64,
    /// Host process instance; a new epoch is a restart.
    #[serde(default)]
    pub epoch: String,
    /// Host clock, Unix ms.
    pub ts: i64,
    /// Observed or inferred.
    pub basis: Basis,
    /// Activity kind (activity_*).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub activity: Option<Activity>,
    /// Span id / tool_use_id / request id.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub activity_id: Option<String>,
    /// Tool name.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool: Option<String>,
    /// Wait reason (wait_*).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub wait: Option<Wait>,
    /// Approval id / child run id / held id.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub wait_ref: Option<String>,
    /// Terminal outcome.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub outcome: Option<Outcome>,
}

/// An open activity.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OpenActivity {
    /// Kind.
    pub activity: Activity,
    /// Id (empty when the source gave none).
    pub id: String,
    /// Tool name.
    pub tool: Option<String>,
    /// Start, Unix ms.
    pub start_ms: i64,
    /// Basis of the start.
    pub basis: Basis,
}

/// An open wait.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OpenWait {
    /// Reason.
    pub wait: Wait,
    /// Reference (empty when none).
    pub wait_ref: String,
    /// Start, Unix ms.
    pub start_ms: i64,
    /// Basis.
    pub basis: Basis,
}

/// The time-free state of one run after some facts.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct RunState {
    /// Run id (empty before the first fact).
    pub run_id: String,
    /// Current epoch.
    pub epoch: String,
    /// Facts applied.
    pub facts: u32,
    /// First fact, Unix ms.
    pub first_ms: Option<i64>,
    /// Newest progress (activity start/end, wait end, progress), Unix ms. Heartbeats never move it.
    pub last_progress_ms: Option<i64>,
    /// Newest heartbeat, Unix ms.
    pub last_liveness_ms: Option<i64>,
    /// Kind of the newest closed activity (`model` = the last event was a model reply).
    pub last_ended: Option<Activity>,
    /// Open activities, oldest first.
    pub open: Vec<OpenActivity>,
    /// Open waits, oldest first.
    pub waits: Vec<OpenWait>,
    /// Terminal outcome (None = ended without a terminal event, e.g. spans closed by the reaper), time, basis.
    pub terminal: Option<(Option<Outcome>, i64, Basis)>,
    /// Activities closed by a restart (`interrupted_by_restart`).
    pub interrupted: u32,
    /// Missing sequence numbers seen.
    pub seq_gaps: u64,
    /// Whether any fact was observed (not inferred).
    pub any_observed: bool,
    /// Last seq per source in this epoch.
    #[serde(skip)]
    pub last_seq: BTreeMap<Source, u64>,
    /// Ids ended before their start arrived (the late start is dropped).
    #[serde(skip)]
    pub ended_ids: BTreeSet<String>,
}

/// Ended ids kept for dropping late starts (the set is cleared beyond this).
pub const MAX_ENDED_IDS: usize = 1024;

fn note_ended(s: &mut RunState, id: &str) {
    if id.is_empty() {
        return;
    }
    if s.ended_ids.len() >= MAX_ENDED_IDS {
        s.ended_ids.clear();
    }
    s.ended_ids.insert(id.to_string());
}

fn progress(s: &mut RunState, ts: i64) {
    s.last_progress_ms = Some(s.last_progress_ms.map_or(ts, |p| p.max(ts)));
}

/// One fact applied to a state. Pure.
///
/// Rules (plan 3.3): observed beats inferred for the same activity; heartbeats never move the progress clock; an
/// end without a start is accepted and the late start dropped; a new epoch closes open activities and waits as
/// `interrupted_by_restart`; seq gaps are tolerated and counted; approval and user waits are never inferred.
pub fn reduce(prev: &RunState, ev: &Fact) -> RunState {
    let mut s = prev.clone();
    if s.facts > 0 && ev.epoch != s.epoch {
        s.interrupted += (s.open.len() + s.waits.len()) as u32;
        s.open.clear();
        s.waits.clear();
        s.last_seq.clear();
    }
    if s.run_id.is_empty() {
        s.run_id = ev.run_id.clone();
    }
    s.epoch = ev.epoch.clone();
    s.facts += 1;
    s.first_ms = Some(s.first_ms.map_or(ev.ts, |f| f.min(ev.ts)));
    s.any_observed |= ev.basis == Basis::Observed;
    match s.last_seq.get(&ev.source) {
        Some(&last) if ev.seq > last => {
            s.seq_gaps += ev.seq - last - 1;
            s.last_seq.insert(ev.source, ev.seq);
        }
        Some(_) => {}
        None => {
            s.last_seq.insert(ev.source, ev.seq);
        }
    }
    if s.terminal.is_some() {
        return s; // facts after the end do not reopen the run
    }
    let id = ev.activity_id.clone().unwrap_or_default();
    match ev.kind {
        Kind::ActivityStart => {
            let Some(act) = ev.activity else { return s };
            progress(&mut s, ev.ts);
            if !id.is_empty() && s.ended_ids.contains(&id) {
                return s;
            }
            if let Some(o) = s.open.iter_mut().find(|o| !id.is_empty() && o.id == id) {
                if ev.basis == Basis::Observed && o.basis == Basis::Inferred {
                    *o = OpenActivity { activity: act, id, tool: ev.tool.clone(), start_ms: ev.ts, basis: ev.basis };
                }
                return s;
            }
            s.open.push(OpenActivity { activity: act, id, tool: ev.tool.clone(), start_ms: ev.ts, basis: ev.basis });
        }
        Kind::ActivityEnd => {
            progress(&mut s, ev.ts);
            let pos = if id.is_empty() {
                s.open.iter().rposition(|o| Some(o.activity) == ev.activity)
            } else {
                s.open.iter().position(|o| o.id == id)
            };
            let act = pos.map(|i| s.open.remove(i).activity).or(ev.activity);
            if act.is_some() {
                s.last_ended = act;
            }
            note_ended(&mut s, &id);
        }
        Kind::WaitStart => {
            let Some(w) = ev.wait else { return s };
            if ev.basis == Basis::Inferred && matches!(w, Wait::Approval | Wait::User) {
                return s;
            }
            let r = ev.wait_ref.clone().unwrap_or_default();
            if let Some(o) = s.waits.iter_mut().find(|o| o.wait == w && o.wait_ref == r) {
                if ev.basis == Basis::Observed {
                    o.basis = Basis::Observed;
                }
                return s;
            }
            s.waits.push(OpenWait { wait: w, wait_ref: r, start_ms: ev.ts, basis: ev.basis });
        }
        Kind::WaitEnd => {
            progress(&mut s, ev.ts);
            let r = ev.wait_ref.clone().unwrap_or_default();
            let pos = s.waits.iter().position(|o| Some(o.wait) == ev.wait && o.wait_ref == r)
                .or_else(|| s.waits.iter().rposition(|o| ev.wait.is_none() || Some(o.wait) == ev.wait));
            if let Some(i) = pos {
                s.waits.remove(i);
            }
        }
        Kind::Heartbeat => {
            s.last_liveness_ms = Some(s.last_liveness_ms.map_or(ev.ts, |l| l.max(ev.ts)));
        }
        Kind::Progress => progress(&mut s, ev.ts),
        Kind::Terminal => {
            s.terminal = Some((ev.outcome, ev.ts, ev.basis));
            s.open.clear();
            s.waits.clear();
        }
    }
    s
}

/// The order `fold` applies facts in: epochs by their first fact's time, then time, then seq, then observed first
/// (sources do not share a seq space, so time leads), then the whole fact: a total order, so `fold` is permutation
/// invariant. Duplicates by (source, epoch, seq) are dropped.
pub fn order(facts: &[Fact]) -> Vec<Fact> {
    let mut first: BTreeMap<&str, i64> = BTreeMap::new();
    for f in facts {
        let e = first.entry(f.epoch.as_str()).or_insert(f.ts);
        *e = (*e).min(f.ts);
    }
    let mut v: Vec<&Fact> = facts.iter().collect();
    v.sort_by(|a, b| {
        (first[a.epoch.as_str()], &a.epoch, a.ts, a.seq, a.basis)
            .cmp(&(first[b.epoch.as_str()], &b.epoch, b.ts, b.seq, b.basis))
            .then_with(|| a.cmp(b))
    });
    let mut seen: BTreeSet<(Source, &str, u64)> = BTreeSet::new();
    v.into_iter().filter(|f| seen.insert((f.source, f.epoch.as_str(), f.seq))).cloned().collect()
}

/// All facts of one run, ordered and de-duplicated ([`order`]), then reduced.
pub fn fold(facts: &[Fact]) -> RunState {
    order(facts).iter().fold(RunState::default(), |s, f| reduce(&s, f))
}

/// The assessed state name.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
#[allow(missing_docs)]
pub enum StateName {
    Generating, ToolRunning, Running, WaitingApproval, WaitingUser, WaitingChild, WaitingCapacity,
    PossiblyStalled, Disconnected, Completed, Failed, Cancelled, EndedUnknown, Unknown,
}

/// Confidence of an assessment.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(missing_docs)]
pub enum Confidence { High, Medium, Low }

/// The threshold an assessment applied.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Threshold {
    /// Seconds.
    pub value_s: i64,
    /// Which setting: `tool_min`, `tools[<name>]`, `agent_min`, `model_min`, `heartbeat`.
    pub rule: String,
}

/// A state at a moment.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Assessment {
    /// State.
    pub state: StateName,
    /// Observed or inferred.
    pub basis: Basis,
    /// Confidence.
    pub confidence: Confidence,
    /// Cause of `possibly_stalled`: `tool_over_limit`, `no_model_reply`, `agent_quiet` (stuck detectors tool/model/agent).
    pub cause: Option<&'static str>,
    /// Since when the state holds, Unix ms.
    pub since_ms: Option<i64>,
    /// Newest progress, Unix ms.
    pub last_progress_ms: Option<i64>,
    /// Newest heartbeat, Unix ms.
    pub last_liveness_ms: Option<i64>,
    /// Threshold applied.
    pub threshold: Option<Threshold>,
    /// `warn`/`critical` for `possibly_stalled` (the stuck-alert rule).
    pub severity: Option<&'static str>,
    /// Telemetry the integration does not send (named in the UI).
    pub missing: Vec<&'static str>,
}

/// Heartbeats are expected every this many ms; missing for 3 intervals is `disconnected`.
pub const HEARTBEAT_INTERVAL_MS: i64 = 30_000;

fn confidence(b: Basis) -> Confidence {
    if b == Basis::Observed { Confidence::High } else { Confidence::Medium }
}

fn set(a: &mut Assessment, st: StateName, b: Basis, since: i64) {
    a.state = st;
    a.basis = b;
    a.confidence = confidence(b);
    a.since_ms = Some(since);
}

/// The state at `now_ms` under `exp`. Pure.
///
/// Precedence: terminal, an open wait, a missing heartbeat (`disconnected`), open activities (tool, sub-agent,
/// model), then the quiet after the last activity. Thresholds are the stuck-alert rules: a tool over its limit is the
/// `tool` detector, no model reply after a tool result is `model`, quiet after a model reply is `agent`.
pub fn assess(state: &RunState, now_ms: i64, exp: &Expectations) -> Assessment {
    let mut missing = vec![];
    if state.last_liveness_ms.is_none() {
        missing.push("heartbeat");
    }
    if !state.any_observed {
        missing.push("wait_events");
    }
    let mut a = Assessment {
        state: StateName::Unknown, basis: Basis::Inferred, confidence: Confidence::Low, cause: None, since_ms: None,
        last_progress_ms: state.last_progress_ms, last_liveness_ms: state.last_liveness_ms, threshold: None,
        severity: None, missing,
    };
    let Some(first) = state.first_ms else { return a };
    if let Some((o, at, b)) = state.terminal {
        let st = match o {
            Some(Outcome::Completed) => StateName::Completed,
            Some(Outcome::Failed) => StateName::Failed,
            Some(Outcome::Cancelled) => StateName::Cancelled,
            None => StateName::EndedUnknown,
        };
        set(&mut a, st, b, at);
        return a;
    }
    if let Some(w) = state.waits.last() {
        let st = match w.wait {
            Wait::User => StateName::WaitingUser,
            Wait::Approval => StateName::WaitingApproval,
            Wait::Child => StateName::WaitingChild,
            Wait::Capacity => StateName::WaitingCapacity,
        };
        set(&mut a, st, w.basis, w.start_ms);
        return a;
    }
    if let Some(l) = state.last_liveness_ms {
        if now_ms - l > 3 * HEARTBEAT_INTERVAL_MS {
            set(&mut a, StateName::Disconnected, Basis::Inferred, l);
            a.threshold = Some(Threshold { value_s: 3 * HEARTBEAT_INTERVAL_MS / 1000, rule: "heartbeat".into() });
            return a;
        }
    }
    let alive = state.last_liveness_ms.is_some();
    let stall = |a: &mut Assessment, cause: &'static str, since: i64, lim: u32, rule: String| {
        a.state = StateName::PossiblyStalled;
        a.basis = Basis::Inferred;
        a.confidence = if alive { Confidence::Medium } else { Confidence::Low };
        a.cause = Some(cause);
        a.since_ms = Some(since);
        a.severity = Some(severity((now_ms - since) / 1000, lim));
        a.threshold = Some(Threshold { value_s: lim as i64 * 60, rule });
    };
    let over = |since: i64, lim: u32| now_ms - since >= lim as i64 * 60_000;
    if let Some(t) = state.open.iter().find(|o| o.activity == Activity::Tool) {
        let name = t.tool.clone().unwrap_or_default();
        let lim = exp.tool_limit(&name);
        let rule = if exp.tools.contains_key(&name) { format!("tools[{name}]") } else { "tool_min".into() };
        if over(t.start_ms, lim) {
            stall(&mut a, "tool_over_limit", t.start_ms, lim, rule);
        } else {
            set(&mut a, StateName::ToolRunning, t.basis, t.start_ms);
            a.threshold = Some(Threshold { value_s: lim as i64 * 60, rule });
        }
        return a;
    }
    if let Some(c) = state.open.iter().find(|o| o.activity == Activity::Subagent) {
        set(&mut a, StateName::WaitingChild, c.basis, c.start_ms);
        return a;
    }
    if let Some(m) = state.open.iter().find(|o| o.activity == Activity::Model) {
        if over(m.start_ms, exp.model_min) {
            stall(&mut a, "no_model_reply", m.start_ms, exp.model_min, "model_min".into());
        } else {
            set(&mut a, StateName::Generating, m.basis, m.start_ms);
        }
        return a;
    }
    let since = state.last_progress_ms.unwrap_or(first);
    if matches!(state.last_ended, Some(Activity::Tool) | Some(Activity::Subagent)) {
        // after a tool result the client's next model request is expected (presumed in flight)
        if over(since, exp.model_min) {
            stall(&mut a, "no_model_reply", since, exp.model_min, "model_min".into());
        } else {
            set(&mut a, StateName::Generating, Basis::Inferred, since);
        }
    } else {
        // reducer runs carry no client or agent type yet (O2 adds them): the base agent limit applies
        let lim = exp.agent_limit("", "");
        if over(since, lim) {
            stall(&mut a, "agent_quiet", since, lim, "agent_min".into());
        } else {
            set(&mut a, StateName::Running, Basis::Inferred, since);
        }
    }
    a
}
