//! Deterministic production-trace sampling (plan 2026-11-07, Task 12, Decision 15).
//!
//! The choice is a pure function of the trace id, so replicas given the same candidates pick the same traces. Default
//! rate 2% per (client, agent), at least one trace per (client, agent) per day, at most `day_cap` (200) per workspace
//! per day. Output is ids only.

use crate::quality_ab::pin_hash;
use std::collections::BTreeSet;

/// Default share of traces judged.
pub const DEFAULT_RATE: f64 = 0.02;
/// Default most traces judged per workspace per day.
pub const DEFAULT_DAY_CAP: u32 = 200;

/// A trace that could be sampled.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Candidate {
    /// Trace id (the stored packet id).
    pub id: String,
    /// Client; the empty string is the unknown client.
    pub client: String,
    /// Agent id.
    pub agent: String,
}

/// Position of a trace id in `[0, 1)`: the first 8 bytes of its blake3 hash. Stable across processes and replicas.
pub fn position(trace_id: &str) -> f64 {
    let h = pin_hash(trace_id);
    let n = u64::from_str_radix(&h[..16], 16).unwrap_or(u64::MAX);
    n as f64 / (u64::MAX as f64 + 1.0)
}

/// Would this trace be sampled on its own? True when it is under `rate` and the day still has room.
pub fn select(trace_id: &str, rate: f64, day_count: u32, day_cap: u32) -> bool {
    day_count < day_cap && position(trace_id) < rate.clamp(0.0, 1.0)
}

/// The traces to judge from a batch of candidates: every trace under `rate`, plus the lowest-positioned trace of each
/// (client, agent) group that has none and is not in `done_groups`, in position order, cut to what is left of
/// `day_cap` after `day_count` already judged today. The same set whatever the order of `candidates`.
pub fn select_batch(candidates: &[Candidate], rate: f64, day_count: u32, day_cap: u32, done_groups: &BTreeSet<(String, String)>) -> Vec<String> {
    let room = day_cap.saturating_sub(day_count) as usize;
    let rate = if rate.is_nan() { 0.0 } else { rate.clamp(0.0, 1.0) };
    let mut ranked: Vec<(f64, &Candidate)> = candidates.iter().map(|c| (position(&c.id), c)).collect();
    ranked.sort_by(|x, y| x.0.total_cmp(&y.0).then_with(|| x.1.id.cmp(&y.1.id)));
    ranked.dedup_by(|x, y| x.1.id == y.1.id);
    let mut picked: Vec<&Candidate> = ranked.iter().filter(|(p, _)| *p < rate).map(|(_, c)| *c).collect();
    // the floor: a group with nothing under the rate (and nothing earlier today) gets its lowest-positioned trace
    let mut have: BTreeSet<(&str, &str)> = picked.iter().map(|c| (c.client.as_str(), c.agent.as_str())).collect();
    for (_, c) in &ranked {
        let key = (c.client.as_str(), c.agent.as_str());
        if !have.contains(&key) && !done_groups.contains(&(c.client.clone(), c.agent.clone())) {
            have.insert(key);
            picked.push(c);
        }
    }
    picked.sort_by(|x, y| position(&x.id).total_cmp(&position(&y.id)).then_with(|| x.id.cmp(&y.id)));
    picked.into_iter().take(room).map(|c| c.id.clone()).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cands(n: usize) -> Vec<Candidate> {
        (0..n)
            .map(|i| Candidate { id: format!("trace-{i:05}"), client: ["codex", "claude_code", ""][i % 3].into(), agent: format!("a{}", i % 2) })
            .collect()
    }
    fn none() -> BTreeSet<(String, String)> {
        BTreeSet::new()
    }

    #[test]
    fn position_is_stable_and_in_the_unit_interval() {
        assert_eq!(position("x"), position("x"));
        assert_ne!(position("x"), position("y"));
        for i in 0..200 {
            let p = position(&format!("t{i}"));
            assert!((0.0..1.0).contains(&p));
        }
    }

    #[test]
    fn two_replicas_pick_the_same_traces_whatever_their_order() {
        let a = cands(2000);
        let mut b = a.clone();
        b.reverse();
        let (x, y) = (select_batch(&a, 0.05, 0, 200, &none()), select_batch(&b, 0.05, 0, 200, &none()));
        assert_eq!(x, y);
        assert!(!x.is_empty());
        let mut sorted = x.clone();
        sorted.sort_by(|p, q| position(p).total_cmp(&position(q)));
        assert_eq!(x, sorted, "position order");
    }

    #[test]
    fn the_share_is_close_to_the_rate_over_many_traces() {
        let n = 20_000usize;
        let hit = (0..n).filter(|i| select(&format!("t{i}"), 0.02, 0, u32::MAX)).count();
        let share = hit as f64 / n as f64;
        assert!((share - 0.02).abs() < 0.006, "{share}");
        assert!(!select("t1", 0.0, 0, 200) && select("t1", 1.0, 0, 200));
    }

    #[test]
    fn the_daily_cap_is_respected_and_what_was_already_judged_counts() {
        let a = cands(3000);
        assert_eq!(select_batch(&a, 1.0, 0, 200, &none()).len(), 200);
        assert_eq!(select_batch(&a, 1.0, 150, 200, &none()).len(), 50);
        assert!(select_batch(&a, 1.0, 200, 200, &none()).is_empty());
        assert!(!select("t1", 1.0, 200, 200));
    }

    #[test]
    fn every_client_agent_group_gets_at_least_one_per_day() {
        let a = cands(60); // 6 groups of 10; a rate of zero would pick none
        let got = select_batch(&a, 0.0, 0, 200, &none());
        assert_eq!(got.len(), 6, "one per (client, agent)");
        let groups: BTreeSet<_> = got.iter().map(|id| { let c = a.iter().find(|c| &c.id == id).unwrap(); (c.client.clone(), c.agent.clone()) }).collect();
        assert_eq!(groups.len(), 6);
        // a group that already had one today is not topped up
        let done: BTreeSet<(String, String)> = [("codex".to_string(), "a0".to_string())].into_iter().collect();
        assert_eq!(select_batch(&a, 0.0, 0, 200, &done).len(), 5);
        // the cap wins over the one-per-group floor
        assert_eq!(select_batch(&a, 0.0, 197, 200, &none()).len(), 3);
    }

    #[test]
    fn a_group_with_a_rate_hit_gets_no_extra_floor_trace() {
        let a = cands(600);
        let at_one = select_batch(&a, 1.0, 0, 10_000, &none());
        assert_eq!(at_one.len(), 600, "everything under rate 1, no duplicates");
        let mut dedup = at_one.clone();
        dedup.sort();
        dedup.dedup();
        assert_eq!(dedup.len(), at_one.len());
    }

    #[test]
    fn empty_input_and_a_bad_rate_are_safe() {
        assert!(select_batch(&[], 0.5, 0, 200, &none()).is_empty());
        assert_eq!(select_batch(&cands(10), f64::NAN, 0, 200, &none()).len(), 6.min(10), "a NaN rate samples nothing but the floor");
        assert_eq!(select_batch(&cands(10), 7.0, 0, 200, &none()).len(), 10, "a rate above 1 is 1");
        assert_eq!(select_batch(&cands(10), -1.0, 0, 200, &none()).len(), 6);
    }
}
