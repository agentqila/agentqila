//! The Runs operations queue (slice O3, plan 3.5): assessed runs -> one view's rows plus the count of every view.

use crate::proxy_facts::RunAssessment;
use crate::state::{Confidence, StateName};
use serde::Serialize;

/// The views (URL `?view=`).
pub const VIEWS: [&str; 4] = ["needs-me", "waiting", "stalled", "all"];

/// The view a state belongs to (`all` holds every run).
pub fn view_of(s: StateName) -> Option<&'static str> {
    match s {
        StateName::WaitingApproval | StateName::WaitingUser => Some("needs-me"),
        StateName::WaitingChild | StateName::WaitingCapacity => Some("waiting"),
        StateName::PossiblyStalled => Some("stalled"),
        _ => None,
    }
}

/// Rows per view.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct Counts {
    /// `needs-me`.
    #[serde(rename = "needs-me")]
    pub needs_me: usize,
    /// `waiting`.
    pub waiting: usize,
    /// `stalled`.
    pub stalled: usize,
    /// `all`.
    pub all: usize,
}

/// One queue row.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct QueueRow {
    /// The run and its assessment.
    #[serde(flatten)]
    pub run: RunAssessment,
    /// Time in state, seconds (None when the state has no start).
    pub age_s: Option<i64>,
}

/// A view's rows.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Queue {
    /// The view.
    pub view: String,
    /// Rows per view.
    pub counts: Counts,
    /// Rows of `view`: needs-me and waiting oldest first; stalled by confidence (medium before low), then oldest.
    pub rows: Vec<QueueRow>,
}

/// The rows of `view` (an unknown view is `all`).
pub fn queue(runs: Vec<RunAssessment>, view: &str, now_ms: i64) -> Queue {
    let view = if VIEWS.contains(&view) { view } else { "all" };
    let mut counts = Counts { all: runs.len(), ..Counts::default() };
    for r in &runs {
        match view_of(r.assessment.state) {
            Some("needs-me") => counts.needs_me += 1,
            Some("waiting") => counts.waiting += 1,
            Some("stalled") => counts.stalled += 1,
            _ => {}
        }
    }
    let rank = |c: Confidence| match c { Confidence::High => 0, Confidence::Medium => 1, Confidence::Low => 2 };
    let mut rows: Vec<QueueRow> = runs
        .into_iter()
        .filter(|r| view == "all" || view_of(r.assessment.state) == Some(view))
        .map(|r| QueueRow { age_s: r.assessment.since_ms.map(|s| (now_ms - s).max(0) / 1000), run: r })
        .collect();
    let since = |r: &QueueRow| r.run.assessment.since_ms.unwrap_or(i64::MAX);
    rows.sort_by(|a, b| {
        let c = if view == "stalled" { rank(a.run.assessment.confidence).cmp(&rank(b.run.assessment.confidence)) } else { std::cmp::Ordering::Equal };
        c.then_with(|| since(a).cmp(&since(b))).then_with(|| a.run.run_id.cmp(&b.run.run_id))
    });
    Queue { view: view.to_string(), counts, rows }
}
