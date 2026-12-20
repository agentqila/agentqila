//! Proxy-row adapter (slice O2): existing rows of one run -> [`Fact`]s, then the run's [`Assessment`].
//!
//! The rows are the ones the dashboard already reads (`cc_spans`, `cc_llm_usage`, 429 forward steps, debug holds,
//! `cc_a2a_tasks`, an embed `run_end`); the caller passes them as plain values, Unix ms, no content. Every fact the
//! adapter makes is `inferred` and `source: proxy`, except debug holds (`debug`), A2A task states (`a2a`) and the
//! embed `run_end` (`embed`), which a source reported explicitly (`observed`).

use crate::rules_stuck::Expectations;
use crate::state::{assess, fold, Activity, Assessment, Basis, Fact, Kind, Outcome, Source, Wait};
use serde::{Deserialize, Serialize};

/// A `cc_spans` row.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct SpanRow {
    /// Span id.
    pub span_id: String,
    /// `tool` for a tool call; anything else is a turn (the client's next model request is expected).
    pub kind: String,
    /// Tool name (validated by the caller; empty when invalid).
    #[serde(default)]
    pub name: String,
    /// Start, Unix ms.
    pub started_ms: i64,
    /// End, Unix ms (None = open).
    #[serde(default)]
    pub ended_ms: Option<i64>,
}

/// A `cc_llm_usage` row (written after the reply).
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct UsageRow {
    /// Row time, Unix ms.
    pub ts_ms: i64,
}

/// A forwarded step refused with 429.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct RateLimitRow {
    /// When, Unix ms.
    pub ts_ms: i64,
    /// Retry-After, seconds.
    #[serde(default)]
    pub retry_after_s: Option<i64>,
}

/// A debug hold (a held request waiting for a person).
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct HoldRow {
    /// Held id.
    pub held_id: String,
    /// Held at, Unix ms.
    pub held_ms: i64,
    /// Released at, Unix ms (None = still held).
    #[serde(default)]
    pub released_ms: Option<i64>,
}

/// A `cc_a2a_tasks` row seen from this run.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct A2aRow {
    /// Task id.
    pub task_id: String,
    /// `TASK_STATE_*`.
    pub state: String,
    /// `caller` (this run delegated the task) or `task` (this run executes it).
    pub role: String,
    /// Task created, Unix ms.
    pub created_ms: i64,
    /// Last state change, Unix ms.
    pub updated_ms: i64,
}

/// An embed `run_end`.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct RunEndRow {
    /// When, Unix ms.
    pub ts_ms: i64,
    /// `completed`, `failed` or `cancelled` (anything else is `completed`).
    #[serde(default)]
    pub outcome: String,
}

/// The rows of one run.
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
pub struct RunRows {
    /// Run id.
    pub run_id: String,
    /// Spans.
    #[serde(default)]
    pub spans: Vec<SpanRow>,
    /// Usage rows.
    #[serde(default)]
    pub usage: Vec<UsageRow>,
    /// 429 steps.
    #[serde(default)]
    pub rate_limits: Vec<RateLimitRow>,
    /// Debug holds.
    #[serde(default)]
    pub holds: Vec<HoldRow>,
    /// A2A tasks.
    #[serde(default)]
    pub a2a: Vec<A2aRow>,
    /// Embed run end.
    #[serde(default)]
    pub run_end: Option<RunEndRow>,
    /// Facts an embedded host or SDK reported (`cc_run_events`, slice O4), passed through as they are.
    #[serde(default)]
    pub facts: Vec<Fact>,
}

/// The facts of one run's rows at `now_ms` (a 429 wait ends at the next usage row, else once Retry-After passed).
///
/// Mapping: a turn span start is a model activity start (the client's request is expected); a usage row ends it
/// (the reply landed); a turn span end is progress; a tool span is a tool activity; a 429 is an inferred capacity
/// wait; a debug hold is an observed approval wait; an A2A task is an observed child wait (caller) or the run's own
/// user/approval wait or terminal (task); every span closed with no terminal event is `ended_unknown`.
pub fn facts(rows: &RunRows, now_ms: i64) -> Vec<Fact> {
    let base = |kind: Kind, ts: i64, source: Source, basis: Basis| Fact {
        kind, run_id: rows.run_id.clone(), parent_run_id: None, source, seq: 0, epoch: String::new(), ts, basis,
        activity: None, activity_id: None, tool: None, wait: None, wait_ref: None, outcome: None,
    };
    let proxy = |kind: Kind, ts: i64| base(kind, ts, Source::Proxy, Basis::Inferred);
    // (ts, rank within the same ms, fact): starts before ends, so a same-ms start/end pair closes
    let mut out: Vec<(i64, u8, Fact)> = Vec::new();
    for s in &rows.spans {
        if s.kind == "tool" {
            let tool = (!s.name.is_empty()).then(|| s.name.clone());
            out.push((s.started_ms, 0, Fact { activity: Some(Activity::Tool), activity_id: Some(s.span_id.clone()), tool, ..proxy(Kind::ActivityStart, s.started_ms) }));
            if let Some(e) = s.ended_ms {
                out.push((e, 2, Fact { activity: Some(Activity::Tool), activity_id: Some(s.span_id.clone()), ..proxy(Kind::ActivityEnd, e) }));
            }
        } else {
            out.push((s.started_ms, 0, Fact { activity: Some(Activity::Model), activity_id: Some(format!("turn:{}", s.span_id)), ..proxy(Kind::ActivityStart, s.started_ms) }));
            if let Some(e) = s.ended_ms {
                out.push((e, 3, proxy(Kind::Progress, e)));
            }
        }
    }
    for u in &rows.usage {
        out.push((u.ts_ms, 1, Fact { activity: Some(Activity::Model), ..proxy(Kind::ActivityEnd, u.ts_ms) }));
    }
    for r in &rows.rate_limits {
        out.push((r.ts_ms, 1, Fact { wait: Some(Wait::Capacity), ..proxy(Kind::WaitStart, r.ts_ms) }));
        let reply = rows.usage.iter().map(|u| u.ts_ms).filter(|&t| t > r.ts_ms).min();
        let retry = r.retry_after_s.map(|s| r.ts_ms + s.max(0) * 1000).filter(|&t| t <= now_ms);
        if let Some(e) = [reply, retry].into_iter().flatten().min() {
            out.push((e, 2, Fact { wait: Some(Wait::Capacity), ..proxy(Kind::WaitEnd, e) }));
        }
    }
    let all_closed = !rows.spans.is_empty() && rows.spans.iter().all(|s| s.ended_ms.is_some());
    if all_closed && rows.run_end.is_none() {
        let end = rows.spans.iter().filter_map(|s| s.ended_ms).chain(rows.usage.iter().map(|u| u.ts_ms)).max().unwrap_or(now_ms);
        out.push((end, 4, proxy(Kind::Terminal, end)));
    }
    let mut v: Vec<Fact> = sequence(out);

    let mut obs: Vec<(i64, u8, Fact)> = Vec::new();
    for h in &rows.holds {
        let w = |k: Kind, ts: i64| Fact { wait: Some(Wait::Approval), wait_ref: Some(h.held_id.clone()), ..base(k, ts, Source::Debug, Basis::Observed) };
        obs.push((h.held_ms, 0, w(Kind::WaitStart, h.held_ms)));
        if let Some(e) = h.released_ms {
            obs.push((e, 1, w(Kind::WaitEnd, e)));
        }
    }
    v.extend(sequence(obs));

    let mut a2a: Vec<(i64, u8, Fact)> = Vec::new();
    for t in &rows.a2a {
        let st = t.state.trim_start_matches("TASK_STATE_");
        let ended = match st {
            "COMPLETED" => Some(Outcome::Completed),
            "FAILED" | "REJECTED" => Some(Outcome::Failed),
            "CANCELED" | "CANCELLED" => Some(Outcome::Cancelled),
            _ => None,
        };
        let ob = |k: Kind, ts: i64| base(k, ts, Source::A2a, Basis::Observed);
        if t.role == "caller" {
            let w = |k: Kind, ts: i64| Fact { wait: Some(Wait::Child), wait_ref: Some(t.task_id.clone()), ..ob(k, ts) };
            a2a.push((t.created_ms, 0, w(Kind::WaitStart, t.created_ms)));
            if ended.is_some() {
                a2a.push((t.updated_ms, 1, w(Kind::WaitEnd, t.updated_ms)));
            }
        } else if let Some(o) = ended {
            a2a.push((t.updated_ms, 2, Fact { outcome: Some(o), ..ob(Kind::Terminal, t.updated_ms) }));
        } else {
            let wait = match st { "INPUT_REQUIRED" => Some(Wait::User), "AUTH_REQUIRED" => Some(Wait::Approval), _ => None };
            match wait {
                Some(w) => a2a.push((t.updated_ms, 0, Fact { wait: Some(w), wait_ref: Some(t.task_id.clone()), ..ob(Kind::WaitStart, t.updated_ms) })),
                None => a2a.push((t.updated_ms, 0, ob(Kind::Progress, t.updated_ms))),
            }
        }
    }
    v.extend(sequence(a2a));

    if let Some(e) = &rows.run_end {
        let o = match e.outcome.as_str() { "failed" => Outcome::Failed, "cancelled" | "canceled" => Outcome::Cancelled, _ => Outcome::Completed };
        v.push(Fact { outcome: Some(o), ..base(Kind::Terminal, e.ts_ms, Source::Embed, Basis::Observed) });
    }
    v.extend(rows.facts.iter().cloned());
    v
}

/// Facts of one source in (ts, rank) order, numbered 0.. (no gaps).
fn sequence(mut v: Vec<(i64, u8, Fact)>) -> Vec<Fact> {
    v.sort_by(|a, b| (a.0, a.1).cmp(&(b.0, b.1)).then_with(|| a.2.cmp(&b.2)));
    v.into_iter().enumerate().map(|(i, (_, _, mut f))| { f.seq = i as u64; f }).collect()
}

/// One run's assessment.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct RunAssessment {
    /// Run id.
    pub run_id: String,
    /// Assessment.
    #[serde(flatten)]
    pub assessment: Assessment,
}

/// Rows of many runs -> their assessments, in input order.
pub fn assess_rows(runs: &[RunRows], now_ms: i64, exp: &Expectations) -> Vec<RunAssessment> {
    runs.iter()
        .map(|r| RunAssessment { run_id: r.run_id.clone(), assessment: assess(&fold(&facts(r, now_ms)), now_ms, exp) })
        .collect()
}
