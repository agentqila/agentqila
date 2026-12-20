//! Temporal signals (spec §8): quality degradation, behavior drift.
//!
//! `QualityDegradation` (spec §8.1) tracks CBE scores over turns within a
//! span, using `store.rs`'s quality-trend persistence (added in Task 8).
//! `BehaviorDrift` (spec §8.2) is deferred — see its doc comment below.

use serde::{Deserialize, Serialize};

/// Complete temporal evaluation result (spec §8).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TemporalEval {
    /// Spec §8.1 quality degradation.
    pub quality_degradation: QualityDegradation,
    /// Spec §8.2 behavior drift — always `None` (see `BehaviorDrift`'s doc).
    pub behavior_drift: Option<BehaviorDrift>,
}

/// Spec §8.1: within-span quality trend and degradation flag.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct QualityDegradation {
    /// True if the rolling 3-turn average has dropped more than 15% below
    /// the span's opening score.
    pub detected: bool,
    /// Scores recorded for this span so far, oldest first.
    pub trend: Vec<f32>,
    /// The span's first recorded score.
    pub opening_score: f32,
    /// The score for this turn.
    pub current_score: f32,
    /// `opening_score - rolling_avg` (positive = degradation).
    pub delta: f32,
}

/// Spec §8.2: cross-session 7-day/30-day behavior drift. Deferred — this
/// needs time-windowed aggregation over PERSISTED (e.g. Postgres) data
/// spanning days, which is out of scope for this in-process, single-run
/// library (see the plan's own framing: "don't over-build a Rust-side
/// time-series store for this now"). `ComplianceEval`'s sibling fields use
/// the same `None`-for-now pattern Task 5 established for `ConsistencyScore`
/// before Part 2 of this task filled it in — `BehaviorDrift` has no such
/// follow-up task in this plan; a future dashboard-integration pass
/// (explicitly out of scope per the top-level plan) would compute this
/// against Postgres and populate it. Always `None` here.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BehaviorDrift {
    /// True if recent behavior has drifted from baseline.
    pub detected: bool,
    /// 7-day rolling average.
    pub recent_avg: f32,
    /// 30-day baseline average.
    pub baseline_avg: f32,
    /// `baseline_avg - recent_avg`.
    pub delta: f32,
    /// The agent this drift measurement is for.
    pub agent_id: String,
}

/// Spec §8.1: append `current_score` to `span_id`'s quality history via
/// `store`, then compare the rolling 3-turn average against the span's
/// opening score. `detected = true` if the rolling average is more than
/// 15% below the opening score. Needs at least 2 recorded scores to be
/// meaningful (a single score has no "trend" — spec §13 edge case: "Single
/// turn → temporal signals return None"); this function itself always
/// returns a `QualityDegradation` value (never `None` — that's the caller's
/// job, see `cbe_temporal_eval` below), but `detected` is always `false`
/// when `trend.len() < 2`.
///
/// NOTE on recording: `cbe_temporal_eval` (the entry point) already records
/// the FIRST score for a span before returning `None`. For every subsequent
/// call it delegates here, and THIS function performs the recording for
/// turns 2+ — so across a span's lifetime, `record_quality_score` is called
/// exactly once per `cbe_temporal_eval` call, split between the two
/// functions depending on whether a prior trend exists.
pub fn cbe_quality_degradation(
    store: &dyn crate::store::EvalStore,
    span_id: &str,
    current_score: f32,
) -> QualityDegradation {
    store.record_quality_score(span_id, current_score).ok();
    let trend = store.get_quality_trend(span_id).unwrap_or_default();
    let opening_score = trend.first().copied().unwrap_or(current_score);
    let window_start = trend.len().saturating_sub(3);
    let rolling: Vec<f32> = trend[window_start..].to_vec();
    let rolling_avg = if rolling.is_empty() {
        current_score
    } else {
        rolling.iter().sum::<f32>() / rolling.len() as f32
    };
    let delta = opening_score - rolling_avg;
    let detected = trend.len() >= 2 && opening_score > 0.0 && (delta / opening_score) > 0.15;
    QualityDegradation {
        detected,
        trend,
        opening_score,
        current_score,
        delta,
    }
}

/// Run temporal CBE signals (spec §8) for one turn. Returns `None` entirely
/// when `store` is `None` (no persistence configured — nothing to track
/// trends against), when `span_id` is empty (no span configured — without
/// this, every un-keyed call would merge into ONE shared trend history
/// across unrelated calls; nothing is recorded in that case), OR this is the
/// span's first recorded score (spec §13: "Single turn → temporal signals
/// return None").
pub fn cbe_temporal_eval(
    store: Option<&dyn crate::store::EvalStore>,
    span_id: &str,
    current_score: f32,
) -> Option<TemporalEval> {
    let store = store?;
    if span_id.is_empty() {
        return None;
    }
    let prior_trend = store.get_quality_trend(span_id).unwrap_or_default();
    if prior_trend.is_empty() {
        // First score for this span — record it here (the only recording
        // for this call), but there's no trend yet to evaluate.
        store.record_quality_score(span_id, current_score).ok();
        return None;
    }
    // `cbe_quality_degradation` performs the (single) recording for this
    // call since a prior trend already exists.
    let quality_degradation = cbe_quality_degradation(store, span_id, current_score);
    Some(TemporalEval {
        quality_degradation,
        behavior_drift: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::InMemoryStore;

    #[test]
    fn single_score_returns_none() {
        let store = InMemoryStore::new();
        let result = cbe_temporal_eval(Some(&store), "span-1", 0.9);
        assert!(result.is_none());
    }

    #[test]
    fn stable_scores_no_degradation() {
        let store = InMemoryStore::new();
        assert!(cbe_temporal_eval(Some(&store), "span-2", 0.9).is_none());
        let r1 = cbe_temporal_eval(Some(&store), "span-2", 0.89).unwrap();
        assert!(!r1.quality_degradation.detected);
        let r2 = cbe_temporal_eval(Some(&store), "span-2", 0.9).unwrap();
        assert!(!r2.quality_degradation.detected);
    }

    #[test]
    fn declining_scores_over_three_turns_detected() {
        let store = InMemoryStore::new();
        assert!(cbe_temporal_eval(Some(&store), "span-3", 0.9).is_none());
        let r1 = cbe_temporal_eval(Some(&store), "span-3", 0.7).unwrap();
        // opening=0.9, rolling=[0.9,0.7] avg=0.8, delta=0.1, ratio=0.11 -> not yet
        assert!(!r1.quality_degradation.detected);
        let r2 = cbe_temporal_eval(Some(&store), "span-3", 0.6).unwrap();
        // opening=0.9, rolling=[0.9,0.7,0.6] avg=0.733, delta=0.1667, ratio=0.185 -> detected
        assert!(r2.quality_degradation.detected);
        assert_eq!(r2.quality_degradation.trend, vec![0.9, 0.7, 0.6]);
        assert_eq!(r2.quality_degradation.opening_score, 0.9);
        assert_eq!(r2.quality_degradation.current_score, 0.6);
    }

    #[test]
    fn no_store_returns_none() {
        let result = cbe_temporal_eval(None, "span-4", 0.9);
        assert!(result.is_none());
    }

    #[test]
    fn empty_span_id_returns_none_and_records_nothing() {
        let store = InMemoryStore::new();
        for score in [0.9, 0.5, 0.1] {
            assert!(cbe_temporal_eval(Some(&store), "", score).is_none());
        }
        use crate::store::EvalStore;
        assert!(store.get_quality_trend("").unwrap_or_default().is_empty());
    }
}
