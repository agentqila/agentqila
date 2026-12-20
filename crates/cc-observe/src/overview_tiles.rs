//! Severity rules for the Overview "Evaluation" and "Observability" tiles.
//!
//! Python gathers the aggregates (SQL); this module decides the state and the one-line "watch for". A tile with
//! nothing measured is `needs_data`, never a green "ok".

use serde::{Deserialize, Serialize};

/// Below this average quality (0..1) the Evaluation tile asks for a look.
pub const QUALITY_WATCH_BELOW: f64 = 0.6;
/// Below this share of calls scored (0..100) the average may not represent the traffic.
pub const COVERAGE_WATCH_BELOW_PCT: f64 = 10.0;
/// Requests-ok share (0..100): below `OK_WATCH_BELOW_PCT` watch, below `OK_ACT_BELOW_PCT` act.
pub const OK_WATCH_BELOW_PCT: f64 = 99.0;
/// See [`OK_WATCH_BELOW_PCT`].
pub const OK_ACT_BELOW_PCT: f64 = 95.0;
/// p95 latency above this many milliseconds is worth a look.
pub const P95_WATCH_ABOVE_MS: f64 = 30_000.0;

/// Aggregates of the Evaluation tile.
#[derive(Debug, Deserialize)]
pub struct EvalIn {
    /// Calls with a quality score in the window.
    pub scored: u64,
    /// All LLM calls in the window.
    pub calls: u64,
    /// Average overall score (0..1), when any was scored.
    pub avg: Option<f64>,
    /// Agents with a quality drift alert now; `None` when drift is not computed for this view.
    pub drift_agents: Option<u64>,
}

/// Aggregates of the Observability tile.
#[derive(Debug, Deserialize)]
pub struct ObsIn {
    /// Requests that reached an outcome in the window.
    pub requests: u64,
    /// Of those, requests that failed.
    pub errors: u64,
    /// p95 latency in ms, when any latency was recorded.
    pub p95_ms: Option<f64>,
}

/// A tile's state: `needs_data`, `ok`, `watch` or `act`, plus the one-line "watch for".
#[derive(Debug, PartialEq, Serialize)]
pub struct TileState {
    /// `needs_data`, `ok`, `watch` or `act`.
    pub state: &'static str,
    /// One line: what to watch for.
    pub watch: String,
}

fn st(state: &'static str, watch: impl Into<String>) -> TileState {
    TileState { state, watch: watch.into() }
}

/// State of the Evaluation tile.
pub fn evaluation_state(i: &EvalIn) -> TileState {
    if i.scored == 0 || i.avg.is_none() {
        return st("needs_data", "No call was scored in this window: the average is not available.");
    }
    if let Some(n) = i.drift_agents.filter(|n| *n > 0) {
        return st("act", format!("Quality dropped for {n} agent{}: open the alerts.", if n == 1 { "" } else { "s" }));
    }
    let cov = if i.calls == 0 { 0.0 } else { i.scored as f64 / i.calls as f64 * 100.0 };
    if i.avg.unwrap_or(0.0) < QUALITY_WATCH_BELOW {
        return st("watch", "Average score is low, but it is a word-overlap heuristic estimate, not a measured failure: check the lowest scored calls before acting.");
    }
    if cov < COVERAGE_WATCH_BELOW_PCT {
        return st("watch", format!("Only {cov:.0}% of calls are scored: the average may not represent your traffic."));
    }
    st("ok", "No quality drop; scores are estimates, not a guarantee.")
}

/// State of the Observability tile.
pub fn observability_state(i: &ObsIn) -> TileState {
    if i.requests == 0 {
        return st("needs_data", "No request finished in this window.");
    }
    let ok = (i.requests.saturating_sub(i.errors)) as f64 / i.requests as f64 * 100.0;
    if ok < OK_ACT_BELOW_PCT {
        return st("act", format!("{:.1}% of requests failed: open the runs with errors.", 100.0 - ok));
    }
    if ok < OK_WATCH_BELOW_PCT {
        return st("watch", format!("{:.1}% of requests failed.", 100.0 - ok));
    }
    if i.p95_ms.is_some_and(|p| p > P95_WATCH_ABOVE_MS) {
        return st("watch", "Slow tail: p95 latency is above 30 s.");
    }
    st("ok", "Failures and latency are within range.")
}

/// JSON entry point for the bindings: `{"evaluation": EvalIn, "observability": ObsIn}` (either may be absent)
/// to `{"evaluation": TileState, "observability": TileState}`.
pub fn tile_states_json(input: &str) -> Result<String, String> {
    #[derive(Deserialize)]
    struct In {
        evaluation: Option<EvalIn>,
        observability: Option<ObsIn>,
    }
    #[derive(Serialize)]
    struct Out {
        #[serde(skip_serializing_if = "Option::is_none")]
        evaluation: Option<TileState>,
        #[serde(skip_serializing_if = "Option::is_none")]
        observability: Option<TileState>,
    }
    let i: In = serde_json::from_str(input).map_err(|e| format!("invalid tile input: {e}"))?;
    let out = Out { evaluation: i.evaluation.as_ref().map(evaluation_state), observability: i.observability.as_ref().map(observability_state) };
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ev(scored: u64, calls: u64, avg: Option<f64>, drift: Option<u64>) -> TileState {
        evaluation_state(&EvalIn { scored, calls, avg, drift_agents: drift })
    }

    #[test]
    fn nothing_scored_needs_data() {
        assert_eq!(ev(0, 50, None, Some(0)).state, "needs_data");
    }

    #[test]
    fn drift_acts_even_with_a_good_average() {
        let s = ev(40, 50, Some(0.9), Some(2));
        assert_eq!(s.state, "act");
        assert!(s.watch.contains("2 agents"));
    }

    #[test]
    fn low_average_or_low_coverage_watches() {
        assert_eq!(ev(40, 50, Some(0.5), Some(0)).state, "watch");
        assert!(ev(40, 50, Some(0.5), Some(0)).watch.contains("word-overlap heuristic estimate"));
        let s = ev(2, 100, Some(0.9), None);
        assert_eq!(s.state, "watch");
        assert!(s.watch.contains("2%"));
    }

    #[test]
    fn healthy_is_ok() {
        assert_eq!(ev(40, 50, Some(0.9), Some(0)).state, "ok");
    }

    #[test]
    fn observability_thresholds() {
        let o = |requests, errors, p95_ms| observability_state(&ObsIn { requests, errors, p95_ms });
        assert_eq!(o(0, 0, None).state, "needs_data");
        assert_eq!(o(100, 10, Some(10.0)).state, "act");
        assert_eq!(o(100, 3, Some(10.0)).state, "watch");
        assert_eq!(o(100, 0, Some(31_000.0)).state, "watch");
        assert_eq!(o(100, 0, None).state, "ok");
    }

    #[test]
    fn json_entry_point_and_bad_input() {
        let out = tile_states_json(r#"{"observability":{"requests":10,"errors":0,"p95_ms":5}}"#).unwrap();
        assert!(out.contains(r#""state":"ok""#) && !out.contains("evaluation"));
        assert!(tile_states_json("nope").is_err());
    }
}
