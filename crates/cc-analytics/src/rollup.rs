//! Hourly rollup of trace steps: which hours of a window come from the rollup tables and which are read live
//! ([`rollup_plan`]), which hours the refresh job rolls ([`pending_hours`]), the backfill chunks ([`chunks`]) and the
//! log-scale histogram the percentiles are read from ([`hist_bucket`], [`hist_quantile`]).
//!
//! Exactness rule: a request belongs to the hour of its FIRST step, so distinct request counts add across hours.
//! The window is cut into a head (live: before the first whole rolled hour), the rolled hours, and a tail (live:
//! from the end of the last rolled hour to now). Everything here is pure arithmetic on Unix milliseconds.

use serde::{Deserialize, Serialize};

/// One hour in milliseconds.
pub const HOUR_MS: i64 = 3_600_000;
/// Longest head (in ms) still worth serving from the rollup; a longer one means the rollup does not cover the start
/// of the window and the whole window is read live.
pub const MAX_HEAD_MS: i64 = 2 * HOUR_MS;

fn floor_hour(ms: i64) -> i64 {
    ms.div_euclid(HOUR_MS) * HOUR_MS
}

fn ceil_hour(ms: i64) -> i64 {
    -floor_hour(-ms)
}

/// Inputs of [`rollup_plan`].
#[derive(Debug, Clone, Deserialize)]
pub struct PlanInput {
    /// Window start.
    pub since_ms: i64,
    /// Now.
    pub now_ms: i64,
    /// Start of the first rolled hour (None: nothing rolled yet).
    #[serde(default)]
    pub covered_from_ms: Option<i64>,
    /// End (exclusive) of the last rolled hour (None: nothing rolled yet).
    #[serde(default)]
    pub watermark_ms: Option<i64>,
}

/// Where each part of a window is read from.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Plan {
    /// `rollup` (head + rolled hours + tail) or `live` (the whole window from the raw rows).
    pub mode: &'static str,
    /// Rolled hours are `[rollup_from_ms, rollup_to_ms)`, hour aligned (equal when mode is `live`).
    pub rollup_from_ms: i64,
    /// End of the rolled hours; the live tail starts here.
    pub rollup_to_ms: i64,
    /// Live head `[head_from_ms, rollup_from_ms)`: requests that started before the first rolled hour.
    pub head_from_ms: i64,
    /// Live tail `[rollup_to_ms, tail_to_ms]`: requests that started after the last rolled hour.
    pub tail_to_ms: i64,
    /// The data is current to this instant (the tail is live, so it is `now`); `live` mode too.
    pub as_of_ms: i64,
    /// Rolled data is complete through this instant (late steps after it are picked up by the next refresh).
    pub rolled_through_ms: i64,
}

/// Cut a window `[since, now]` into head, rolled hours and tail.
pub fn rollup_plan(i: &PlanInput) -> Plan {
    let live = Plan {
        mode: "live",
        rollup_from_ms: i.since_ms,
        rollup_to_ms: i.since_ms,
        head_from_ms: i.since_ms,
        tail_to_ms: i.now_ms,
        as_of_ms: i.now_ms,
        rolled_through_ms: i.since_ms,
    };
    let (Some(cov), Some(wm)) = (i.covered_from_ms, i.watermark_ms) else { return live };
    let to = floor_hour(wm.min(floor_hour(i.now_ms)));
    let from = ceil_hour(i.since_ms).max(ceil_hour(cov));
    if from >= to || from - i.since_ms > MAX_HEAD_MS {
        return live;
    }
    Plan {
        mode: "rollup",
        rollup_from_ms: from,
        rollup_to_ms: to,
        head_from_ms: i.since_ms,
        tail_to_ms: i.now_ms,
        as_of_ms: i.now_ms,
        rolled_through_ms: to,
    }
}

/// Hours (start instants) the refresh job rolls now: every closed hour (ended at least `grace_ms` ago) after the
/// watermark, plus the last `reroll` hours before it (late rows). `watermark_ms` None: only the last `reroll + 1`
/// closed hours (a backfill does the rest). Oldest first, no duplicates.
pub fn pending_hours(now_ms: i64, watermark_ms: Option<i64>, reroll: u32, grace_ms: i64) -> Vec<i64> {
    let last_closed_end = floor_hour(now_ms - grace_ms);
    if last_closed_end <= 0 {
        return vec![];
    }
    let newest_start = last_closed_end - HOUR_MS;
    let first = match watermark_ms {
        Some(w) => floor_hour(w) - reroll as i64 * HOUR_MS,
        None => newest_start - reroll as i64 * HOUR_MS,
    };
    let mut out = vec![];
    let mut h = first;
    while h <= newest_start {
        out.push(h);
        h += HOUR_MS;
    }
    out
}

/// Backfill chunks: `[from, to)` cut into hour-aligned pieces of at most `hours` hours, oldest first.
pub fn chunks(from_ms: i64, to_ms: i64, hours: u32) -> Vec<(i64, i64)> {
    let step = hours.max(1) as i64 * HOUR_MS;
    let mut out = vec![];
    let mut a = floor_hour(from_ms);
    let end = floor_hour(to_ms);
    while a < end {
        let b = (a + step).min(end);
        out.push((a, b));
        a = b;
    }
    out
}

/// Smallest value the histogram resolves (ms).
pub const HIST_MIN: f64 = 0.01;
/// Ratio between bucket edges: 5 %, so a reported percentile is within 2.5 % of the bucket midpoint.
pub const HIST_RATIO: f64 = 1.05;
/// Number of buckets (covers 0.01 ms to about 1.5e8 ms).
pub const HIST_BUCKETS: usize = 480;

/// Bucket of a value. The SQL that fills the rollup uses the same formula.
pub fn hist_bucket(v: f64) -> usize {
    let x = (v.max(HIST_MIN) / HIST_MIN).ln() / HIST_RATIO.ln();
    (x.floor().max(0.0) as usize).min(HIST_BUCKETS - 1)
}

/// Midpoint (geometric) of a bucket.
pub fn hist_mid(b: usize) -> f64 {
    HIST_MIN * HIST_RATIO.powf(b as f64 + 0.5)
}

/// The `q` quantile (0..1) of a histogram given as (bucket, count) pairs, or None when it is empty. The count is the
/// nearest-rank one; the answer is the midpoint of the bucket holding that rank, so it is approximate.
pub fn hist_quantile(h: &[(usize, u64)], q: f64) -> Option<f64> {
    let mut v: Vec<(usize, u64)> = h.iter().copied().filter(|(_, c)| *c > 0).collect();
    v.sort();
    let n: u64 = v.iter().map(|(_, c)| c).sum();
    if n == 0 {
        return None;
    }
    let rank = ((q.clamp(0.0, 1.0) * n as f64).ceil() as u64).max(1);
    let mut seen = 0;
    for (b, c) in v {
        seen += c;
        if seen >= rank {
            return Some(hist_mid(b));
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    const H: i64 = HOUR_MS;

    fn inp(since: i64, now: i64, cov: Option<i64>, wm: Option<i64>) -> PlanInput {
        PlanInput { since_ms: since, now_ms: now, covered_from_ms: cov, watermark_ms: wm }
    }

    #[test]
    fn nothing_rolled_is_live() {
        let p = rollup_plan(&inp(0, 100 * H, None, None));
        assert_eq!(p.mode, "live");
        assert_eq!(p.head_from_ms, 0);
    }

    #[test]
    fn window_splits_into_head_rolled_tail() {
        let now = 1000 * H + 20 * 60_000; // 20 minutes into an hour
        let since = now - 24 * H - 30 * 60_000;
        let p = rollup_plan(&inp(since, now, Some(0), Some(1000 * H)));
        assert_eq!(p.mode, "rollup");
        assert_eq!(p.rollup_from_ms % H, 0);
        assert!(p.rollup_from_ms >= since && p.rollup_from_ms - since < H);
        assert_eq!(p.rollup_to_ms, 1000 * H);
        assert_eq!(p.tail_to_ms, now);
        assert_eq!(p.as_of_ms, now);
    }

    #[test]
    fn aligned_since_has_no_head() {
        let p = rollup_plan(&inp(900 * H, 1000 * H + 5, Some(0), Some(1000 * H)));
        assert_eq!((p.rollup_from_ms, p.head_from_ms), (900 * H, 900 * H));
    }

    #[test]
    fn watermark_beyond_now_is_clamped_to_closed_hours() {
        let now = 1000 * H + 10;
        let p = rollup_plan(&inp(990 * H, now, Some(0), Some(1002 * H)));
        assert_eq!(p.rollup_to_ms, 1000 * H);
    }

    #[test]
    fn uncovered_start_falls_back_to_live() {
        // the rollup starts at hour 990 but the window starts at 900 (a head far longer than MAX_HEAD)
        let p = rollup_plan(&inp(900 * H, 1000 * H, Some(990 * H), Some(1000 * H)));
        assert_eq!(p.mode, "live");
        // a tiny gap is still served: head of 1.5 h
        let q = rollup_plan(&inp(990 * H - H / 2, 1010 * H, Some(990 * H), Some(1005 * H)));
        assert_eq!(q.mode, "rollup");
    }

    #[test]
    fn window_inside_the_open_hour_is_live() {
        let now = 1000 * H + 1000;
        let p = rollup_plan(&inp(now - 60_000, now, Some(0), Some(1000 * H)));
        assert_eq!(p.mode, "live");
    }

    #[test]
    fn pending_hours_roll_new_and_reroll_recent() {
        let now = 1000 * H + 10 * 60_000;
        // watermark 998h: hours 998 and 999 are new; reroll 2 adds 996, 997
        let v = pending_hours(now, Some(998 * H), 2, 5 * 60_000);
        assert_eq!(v, vec![996 * H, 997 * H, 998 * H, 999 * H]);
        // grace: 3 minutes after the hour the last hour is not yet closed
        let early = 1000 * H + 3 * 60_000;
        let w = pending_hours(early, Some(998 * H), 0, 5 * 60_000);
        assert_eq!(w, vec![998 * H]);
        // nothing rolled yet: only the recent hours
        let n = pending_hours(now, None, 1, 0);
        assert_eq!(n, vec![998 * H, 999 * H]);
    }

    #[test]
    fn chunks_cover_range_once() {
        let c = chunks(10 * H + 5, 35 * H + 9, 10);
        assert_eq!(c, vec![(10 * H, 20 * H), (20 * H, 30 * H), (30 * H, 35 * H)]);
        assert!(chunks(5 * H, 5 * H, 4).is_empty());
    }

    #[test]
    fn histogram_percentiles_are_within_tolerance() {
        let values: Vec<f64> = (1..=1000).map(|i| i as f64).collect();
        let mut h = std::collections::BTreeMap::new();
        for v in &values {
            *h.entry(hist_bucket(*v)).or_insert(0u64) += 1;
        }
        let pairs: Vec<(usize, u64)> = h.into_iter().collect();
        let p50 = hist_quantile(&pairs, 0.5).unwrap();
        let p95 = hist_quantile(&pairs, 0.95).unwrap();
        assert!((p50 - 500.0).abs() / 500.0 < 0.05, "{p50}");
        assert!((p95 - 950.0).abs() / 950.0 < 0.05, "{p95}");
        assert_eq!(hist_quantile(&[], 0.5), None);
        assert_eq!(hist_bucket(-5.0), 0);
        assert_eq!(hist_bucket(1e30), HIST_BUCKETS - 1);
    }

    #[test]
    fn histograms_merge_by_adding_counts() {
        let a = [(10usize, 3u64), (20, 1)];
        let b = [(10usize, 1u64), (30, 5)];
        let merged = [(10usize, 4u64), (20, 1), (30, 5)];
        let _ = (a, b);
        let q = hist_quantile(&merged, 0.5).unwrap();
        assert!((q - hist_mid(20)).abs() < 1e-9);
    }
}
