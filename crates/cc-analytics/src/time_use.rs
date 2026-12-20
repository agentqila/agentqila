//! Where a run's wall-clock went: model working, tools acting, idle.
//!
//! Model working is the union of model-call intervals; tools acting is the
//! union of tool spans minus model working (a tool running while the model
//! streams counts once, as model working); idle is the rest of the run
//! window. Every interval is clipped to the run, so
//! `model_ms + tool_ms + idle_ms == wall_ms` exactly, for any input.
//! Parallelism is reported separately as `overlap_ms` (sum of individual
//! clipped durations minus their union).
//!
//! Idle gaps are bucketed `<30s`, `30s-5min`, `>5min` (30 s and 300 s go to
//! the higher bucket). A gap longer than the cache TTL (`ttl_5m_s`, or
//! 3600 s when an EARLIER call of the run wrote 1-hour cache, `prior_1h`) is charged the next model
//! call's `recache_if_expired_usd`: an ESTIMATE the host prices (cache-write tokens
//! x (write rate - read rate)), the cost avoided had the cache stayed warm.
//! Nothing is repriced here.

use serde::Serialize;
use std::collections::BTreeMap;

/// Bucket labels, shortest first.
pub const BUCKETS: [&str; 3] = ["<30s", "30s-5min", ">5min"];
const ONE_HOUR_TTL_S: i64 = 3600;

/// A half-open time interval in Unix milliseconds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, serde::Deserialize)]
pub struct Interval {
    /// Start, Unix ms.
    pub start_ms: i64,
    /// End, Unix ms.
    pub end_ms: i64,
}

/// One model call (`cc_llm_usage` row).
#[derive(Debug, Clone, PartialEq, Serialize, serde::Deserialize)]
pub struct ModelCall {
    /// `[created_at - latency_ms, created_at]`, or `None` when untimed.
    pub iv: Option<Interval>,
    /// Estimated cost of re-writing this call's cache write instead of reading it (host-priced counterfactual).
    pub recache_if_expired_usd: f64,
    /// Whether an EARLIER call of the same run wrote 1-hour cache (the conversation then holds a 1-hour cache: the
    /// expiry threshold for the gap before this call is 3600 s, not `ttl_5m_s`). Computed by the host.
    pub prior_1h: bool,
}

/// One tool span (root run and child runs alike).
#[derive(Debug, Clone, PartialEq, Serialize, serde::Deserialize)]
pub struct ToolSpan {
    /// Span interval.
    pub iv: Interval,
    /// `command_head`, or the tool name when that is absent.
    pub label: String,
}

/// One idle gap.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Gap {
    /// Gap start, Unix ms.
    pub start_ms: i64,
    /// Gap length, ms.
    pub ms: i64,
    /// One of [`BUCKETS`].
    pub bucket: &'static str,
    /// Longer than the TTL of the call after it.
    pub cache_expired: bool,
    /// The next call's estimated recache cost when expired, else 0.
    pub recache_usd: f64,
}

/// Time use of a run (or a day of runs).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TimeUse {
    /// Run window length, ms.
    pub wall_ms: i64,
    /// Union of model intervals, ms.
    pub model_ms: i64,
    /// Union of tool spans minus model working, ms.
    pub tool_ms: i64,
    /// Wall minus union of everything, ms.
    pub idle_ms: i64,
    /// Sum of individual durations minus their union, ms.
    pub overlap_ms: i64,
    /// Calls with no latency (no interval).
    pub untimed_calls: u64,
    /// `(label, gap count, total ms)` per bucket.
    pub buckets: [(&'static str, u64, i64); 3],
    /// Idle gaps in time order.
    pub gaps: Vec<Gap>,
    /// Sum of gap recache dollars.
    pub recache_usd: f64,
    /// `(label, summed tool ms, spans)`, slowest first, ties by label.
    pub slowest: Vec<(String, i64, u64)>,
}

impl TimeUse {
    fn empty() -> Self {
        TimeUse {
            wall_ms: 0,
            model_ms: 0,
            tool_ms: 0,
            idle_ms: 0,
            overlap_ms: 0,
            untimed_calls: 0,
            buckets: [(BUCKETS[0], 0, 0), (BUCKETS[1], 0, 0), (BUCKETS[2], 0, 0)],
            gaps: Vec::new(),
            recache_usd: 0.0,
            slowest: Vec::new(),
        }
    }
}

/// Bucket index of a gap length in ms.
fn bucket_of(ms: i64) -> usize {
    if ms >= 300_000 {
        2
    } else if ms >= 30_000 {
        1
    } else {
        0
    }
}

fn money(v: f64) -> f64 {
    if v.is_finite() && v > 0.0 { v } else { 0.0 }
}

/// Clip to the run window; `None` for inverted or out-of-window intervals.
/// Zero-length intervals inside the window are kept (they add no time).
fn clip(iv: Interval, run: (i64, i64)) -> Option<(i64, i64)> {
    if iv.end_ms < iv.start_ms {
        return None;
    }
    let s = iv.start_ms.max(run.0);
    let e = iv.end_ms.min(run.1);
    if e < s { None } else { Some((s, e)) }
}

/// Sort and merge into disjoint, non-touching intervals with positive length.
fn union(mut v: Vec<(i64, i64)>) -> Vec<(i64, i64)> {
    v.retain(|(s, e)| e > s);
    v.sort_unstable();
    let mut out: Vec<(i64, i64)> = Vec::with_capacity(v.len());
    for (s, e) in v {
        match out.last_mut() {
            Some(last) if s <= last.1 => last.1 = last.1.max(e),
            _ => out.push((s, e)),
        }
    }
    out
}

fn total(v: &[(i64, i64)]) -> i64 {
    v.iter().fold(0i64, |a, (s, e)| a.saturating_add(e - s))
}

/// Overlap length of two sorted, disjoint interval lists.
fn intersect(a: &[(i64, i64)], b: &[(i64, i64)]) -> i64 {
    let (mut i, mut j, mut acc) = (0, 0, 0i64);
    while i < a.len() && j < b.len() {
        let s = a[i].0.max(b[j].0);
        let e = a[i].1.min(b[j].1);
        if e > s {
            acc = acc.saturating_add(e - s);
        }
        if a[i].1 < b[j].1 { i += 1 } else { j += 1 }
    }
    acc
}

/// Time use of one run. Never panics: inverted intervals are dropped,
/// non-finite or negative costs count as 0, an inverted run is empty.
pub fn time_use(run: Interval, calls: &[ModelCall], tools: &[ToolSpan], ttl_5m_s: i64) -> TimeUse {
    let mut out = TimeUse::empty();
    out.untimed_calls = calls.iter().filter(|c| c.iv.is_none()).count() as u64;
    // Lengths must fit in i64: a run wider than i64::MAX ms (only reachable
    // with sentinel-like inputs) is narrowed to i64::MAX ms from its start,
    // so `end - start` below can never overflow.
    let r = (run.start_ms, run.end_ms.min(run.start_ms.saturating_add(i64::MAX)));
    if r.1 <= r.0 {
        return out;
    }
    let wall = r.1 - r.0;
    out.wall_ms = wall;

    // Timed calls clipped to the run, keeping their cost for recache.
    let mut timed: Vec<((i64, i64), &ModelCall)> =
        calls.iter().filter_map(|c| c.iv.and_then(|iv| clip(iv, r)).map(|iv| (iv, c))).collect();
    timed.sort_by_key(|(iv, _)| *iv);
    let model_iv: Vec<(i64, i64)> = timed.iter().map(|(iv, _)| *iv).collect();
    let tool_iv: Vec<((i64, i64), &str)> =
        tools.iter().filter_map(|t| clip(t.iv, r).map(|iv| (iv, t.label.as_str()))).collect();

    let sum_individual = total(&model_iv).saturating_add(total(&tool_iv.iter().map(|x| x.0).collect::<Vec<_>>()));
    let m = union(model_iv);
    let all = union(m.iter().copied().chain(tool_iv.iter().map(|x| x.0)).collect());
    let busy = total(&all);
    out.model_ms = total(&m);
    out.tool_ms = busy - out.model_ms;
    out.idle_ms = wall - busy;
    out.overlap_ms = sum_individual.saturating_sub(busy).max(0);

    // Gaps: complement of `all` inside the run, leading and trailing included.
    let mut cursor = r.0;
    let mut holes: Vec<(i64, i64)> = Vec::new();
    for &(s, e) in &all {
        if s > cursor {
            holes.push((cursor, s));
        }
        cursor = cursor.max(e);
    }
    if r.1 > cursor {
        holes.push((cursor, r.1));
    }
    let ttl5 = ttl_5m_s.max(0).saturating_mul(1000);
    let mut charged = vec![false; timed.len()];
    // Recache rules:
    // - the gap's "next call" is the first timed call starting at or after
    //   the gap start (`timed` is sorted by start). A positive-length call
    //   cannot start inside a hole, so this is the call after the hole, or a
    //   zero-length call inside it (which adds no busy time and so is charged
    //   by the hole that contains it);
    // - no charge when no timed call starts before the gap (a leading gap:
    //   nothing could have been cached yet);
    // - untimed calls have no position in time and are never charged;
    // - each call is charged at most once, to the gap right before it
    //   (gaps are walked backwards);
    // - gaps are idle-only: a long tool run plus short idle can expire the
    //   cache with no single gap > TTL, and that is intentionally not charged.
    let mut gaps: Vec<Gap> = Vec::with_capacity(holes.len());
    for &(s, e) in holes.iter().rev() {
        let ms = e - s;
        let i = timed.partition_point(|(iv, _)| iv.0 < s);
        let (mut expired, mut usd) = (false, 0.0);
        if i > 0 && i < timed.len() {
            let c = timed[i].1;
            let ttl = if c.prior_1h { ONE_HOUR_TTL_S.saturating_mul(1000) } else { ttl5 };
            if ms > ttl && !charged[i] {
                expired = true;
                usd = money(c.recache_if_expired_usd);
                charged[i] = true;
            }
        }
        gaps.push(Gap { start_ms: s, ms, bucket: BUCKETS[bucket_of(ms)], cache_expired: expired, recache_usd: usd });
    }
    gaps.reverse();
    for g in &gaps {
        let b = &mut out.buckets[bucket_of(g.ms)];
        b.1 += 1;
        b.2 = b.2.saturating_add(g.ms);
        out.recache_usd += g.recache_usd;
    }
    out.gaps = gaps;

    // Slowest: per label, the union of its spans minus model working, so
    // parallel same-label spans count once and time under model streaming
    // is not tool time. Each figure is therefore <= tool_ms.
    let mut by_label: BTreeMap<&str, Vec<(i64, i64)>> = BTreeMap::new();
    for (iv, label) in &tool_iv {
        by_label.entry(label).or_default().push(*iv);
    }
    out.slowest = by_label
        .into_iter()
        .map(|(l, v)| {
            let n = v.len() as u64;
            let u = union(v);
            (l.to_string(), total(&u) - intersect(&u, &m), n)
        })
        .collect();
    out.slowest.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    out
}

/// Sum per-run time use by day (`YYYY-MM-DD`), days in order.
///
/// The day is the caller's: a run crossing midnight is assigned wholly to
/// the day the caller gives it (the UTC start day), not split.
pub fn day_rollup(per_run: &[(String, TimeUse)]) -> Vec<(String, TimeUse)> {
    let mut days: BTreeMap<&str, (TimeUse, BTreeMap<String, (i64, u64)>)> = BTreeMap::new();
    for (day, t) in per_run {
        let (d, slow) = days.entry(day.as_str()).or_insert_with(|| (TimeUse::empty(), BTreeMap::new()));
        d.wall_ms = d.wall_ms.saturating_add(t.wall_ms);
        d.model_ms = d.model_ms.saturating_add(t.model_ms);
        d.tool_ms = d.tool_ms.saturating_add(t.tool_ms);
        d.idle_ms = d.idle_ms.saturating_add(t.idle_ms);
        d.overlap_ms = d.overlap_ms.saturating_add(t.overlap_ms);
        d.untimed_calls += t.untimed_calls;
        for i in 0..3 {
            d.buckets[i].1 += t.buckets[i].1;
            d.buckets[i].2 = d.buckets[i].2.saturating_add(t.buckets[i].2);
        }
        d.gaps.extend(t.gaps.iter().cloned());
        d.recache_usd += money(t.recache_usd);
        for (l, ms, n) in &t.slowest {
            let x = slow.entry(l.clone()).or_default();
            x.0 = x.0.saturating_add(*ms);
            x.1 += n;
        }
    }
    days.into_iter()
        .map(|(day, (mut d, slow))| {
            d.gaps.sort_by_key(|g| g.start_ms);
            d.slowest = slow.into_iter().map(|(l, (ms, n))| (l, ms, n)).collect();
            d.slowest.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
            (day.to_string(), d)
        })
        .collect()
}

#[cfg(test)]
mod tests {
    //! Decision 2 verified (2026-11-07): `cc_llm_usage.created_at` is
    //! `DEFAULT NOW()` (`metrics/schema.sql`) and the row is inserted by
    //! `_write()` at the end of `proxy/cc_proxy.py::_record_llm_usage`, after
    //! the reply completed (`latency_ms = trace.elapsed_ms()`). So a call's
    //! interval is `[created_at - latency_ms, created_at]`.
    use super::*;

    fn iv(s: i64, e: i64) -> Interval {
        Interval { start_ms: s, end_ms: e }
    }
    fn call(s: i64, e: i64, cost: f64, h: bool) -> ModelCall {
        ModelCall { iv: Some(iv(s, e)), recache_if_expired_usd: cost, prior_1h: h }
    }
    fn tool(s: i64, e: i64, l: &str) -> ToolSpan {
        ToolSpan { iv: iv(s, e), label: l.into() }
    }
    fn exact(t: &TimeUse) {
        assert_eq!(t.model_ms + t.tool_ms + t.idle_ms, t.wall_ms, "{t:?}");
        assert!(t.model_ms >= 0 && t.tool_ms >= 0 && t.idle_ms >= 0 && t.overlap_ms >= 0);
        assert_eq!(t.gaps.iter().map(|g| g.ms).sum::<i64>(), t.idle_ms);
    }

    #[test]
    fn no_spans_all_idle_one_trailing_gap() {
        let t = time_use(iv(0, 10_000), &[], &[], 300);
        assert_eq!((t.wall_ms, t.idle_ms, t.model_ms, t.tool_ms), (10_000, 10_000, 0, 0));
        assert_eq!(t.gaps.len(), 1);
        assert_eq!((t.gaps[0].start_ms, t.gaps[0].ms), (0, 10_000));
        exact(&t);
    }

    #[test]
    fn tool_inside_model_counts_once_as_model() {
        let t = time_use(iv(0, 100), &[call(10, 50, 0.0, false)], &[tool(20, 30, "cargo test")], 300);
        assert_eq!((t.model_ms, t.tool_ms, t.idle_ms, t.overlap_ms), (40, 0, 60, 10));
        exact(&t);
    }

    #[test]
    fn parallel_tools_counted_once() {
        let t = time_use(iv(0, 100), &[], &[tool(10, 50, "a"), tool(10, 50, "b")], 300);
        assert_eq!((t.tool_ms, t.overlap_ms, t.idle_ms), (40, 40, 60));
        exact(&t);
    }

    #[test]
    fn spans_clipped_to_run() {
        let t = time_use(iv(0, 100), &[call(-50, 10, 0.0, false)], &[tool(90, 500, "a")], 300);
        assert_eq!((t.model_ms, t.tool_ms, t.idle_ms), (10, 10, 80));
        assert_eq!(t.slowest, vec![("a".to_string(), 10, 1)]);
        exact(&t);
    }

    #[test]
    fn bucket_boundaries_go_higher() {
        for (gap, b) in [(29_999, "<30s"), (30_000, "30s-5min"), (299_999, "30s-5min"), (300_000, ">5min")] {
            let t = time_use(iv(0, gap + 10), &[], &[tool(gap, gap + 10, "a")], 300);
            assert_eq!(t.gaps.len(), 1);
            assert_eq!((t.gaps[0].ms, t.gaps[0].bucket), (gap, b));
            let i = BUCKETS.iter().position(|x| *x == b).unwrap();
            assert_eq!(t.buckets[i], (b, 1, gap));
        }
    }

    #[test]
    fn leading_and_trailing_gaps_count() {
        let t = time_use(iv(0, 100), &[call(40, 60, 0.0, false)], &[], 300);
        let g: Vec<(i64, i64)> = t.gaps.iter().map(|g| (g.start_ms, g.ms)).collect();
        assert_eq!(g, vec![(0, 40), (60, 40)]);
        exact(&t);
    }

    #[test]
    fn gap_over_ttl_charged_next_calls_miss_cost() {
        let calls = [call(0, 1000, 0.1, false), call(302_000, 303_000, 0.42, false)];
        let t = time_use(iv(0, 303_000), &calls, &[], 300);
        assert_eq!(t.gaps.len(), 1);
        assert_eq!(t.gaps[0].ms, 301_000);
        assert!(t.gaps[0].cache_expired);
        assert_eq!(t.gaps[0].recache_usd, 0.42);
        assert_eq!(t.recache_usd, 0.42);

        let calls = [call(0, 1000, 0.1, false), call(302_000, 303_000, 0.42, true)];
        let t = time_use(iv(0, 303_000), &calls, &[], 300);
        assert!(!t.gaps[0].cache_expired);
        assert_eq!(t.recache_usd, 0.0);
    }

    #[test]
    fn expiry_follows_the_earlier_cache_not_the_calls_own_write() {
        // 1-hour cache held (prior_1h), 10-min gap, next call writes only 5m: NOT expired.
        let calls = [call(0, 1000, 0.1, false), call(601_000, 602_000, 0.42, true)];
        let t = time_use(iv(0, 602_000), &calls, &[], 300);
        assert_eq!(t.gaps[0].ms, 600_000);
        assert!(!t.gaps[0].cache_expired && t.recache_usd == 0.0);
        // 5m-only conversation, 7-min gap, next call writes 1h itself (prior_1h false): expired.
        let calls = [call(0, 1000, 0.1, false), call(421_000, 422_000, 0.42, false)];
        let t = time_use(iv(0, 422_000), &calls, &[], 300);
        assert!(t.gaps[0].cache_expired);
        assert_eq!(t.recache_usd, 0.42);
        // with the 1-hour cache, a 70-minute gap does expire it
        let calls = [call(0, 1000, 0.1, false), call(4_201_000, 4_202_000, 0.42, true)];
        let t = time_use(iv(0, 4_202_000), &calls, &[], 300);
        assert!(t.gaps[0].cache_expired && t.recache_usd == 0.42);
    }

    #[test]
    fn gap_at_or_under_ttl_or_without_next_call_has_no_recache() {
        let calls = [call(0, 1000, 0.1, false), call(301_000, 302_000, 0.42, false)];
        let t = time_use(iv(0, 900_000), &calls, &[], 300);
        assert_eq!(t.gaps[0].ms, 300_000);
        assert!(!t.gaps[0].cache_expired);
        assert!(!t.gaps[1].cache_expired); // trailing: no call after it
        assert_eq!(t.recache_usd, 0.0);
    }

    #[test]
    fn a_call_is_charged_once_to_the_gap_right_before_it() {
        let calls = [call(0, 10, 0.0, false), call(1_000_000, 1_000_010, 0.5, false)];
        let tools = [tool(400_000, 400_010, "a")];
        let t = time_use(iv(0, 1_000_010), &calls, &tools, 300);
        assert_eq!(t.gaps.len(), 2);
        assert!(!t.gaps[0].cache_expired);
        assert!(t.gaps[1].cache_expired);
        assert_eq!(t.recache_usd, 0.5);
    }

    #[test]
    fn slowest_sorted_by_summed_ms_ties_by_label() {
        let tools = [tool(0, 10, "b"), tool(20, 30, "a"), tool(40, 45, "c"), tool(50, 80, "d"), tool(90, 95, "c")];
        let t = time_use(iv(0, 100), &[], &tools, 300);
        let s: Vec<(&str, i64, u64)> = t.slowest.iter().map(|(l, m, n)| (l.as_str(), *m, *n)).collect();
        assert_eq!(s, vec![("d", 30, 1), ("a", 10, 1), ("b", 10, 1), ("c", 10, 2)]);
    }

    #[test]
    fn odd_input_never_panics() {
        let t = time_use(iv(100, 0), &[call(0, 10, f64::NAN, false)], &[tool(0, 10, "a")], 300);
        assert_eq!(t, {
            let mut e = TimeUse::empty();
            e.untimed_calls = 0;
            e
        });
        let untimed = ModelCall { iv: None, recache_if_expired_usd: 1.0, prior_1h: false };
        let calls = [call(50, 10, 1.0, false), call(i64::MIN, i64::MAX, f64::INFINITY, false), untimed];
        let t = time_use(iv(i64::MIN, i64::MAX), &calls, &[tool(5, 5, "z")], -7);
        assert_eq!(t.untimed_calls, 1);
        exact(&t);
        let t = time_use(iv(0, 1_000_000), &[call(0, 1, 0.0, false), call(900_000, 900_001, f64::NAN, false)], &[], 300);
        assert_eq!(t.recache_usd, 0.0);
        exact(&t);
        let t = time_use(iv(0, 0), &[], &[], 300);
        assert_eq!((t.wall_ms, t.gaps.len()), (0, 0));
    }

    /// Seeded random loop (no proptest dev-dependency): random overlapping,
    /// parallel, zero-length, inverted and out-of-run intervals (child-run
    /// spans are just more tool spans). Checks exactness, and checks every
    /// figure against a per-millisecond brute force.
    #[test]
    fn property_model_plus_tool_plus_idle_is_wall() {
        let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut rnd = |n: i64| {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            ((seed >> 33) % n as u64) as i64
        };
        for _ in 0..2000 {
            let rs = rnd(200) - 50;
            let re = rs + rnd(400) - 20;
            let mut calls = Vec::new();
            for _ in 0..rnd(6) {
                let s = rnd(700) - 100;
                calls.push(if rnd(8) == 0 {
                    ModelCall { iv: None, recache_if_expired_usd: 0.1, prior_1h: false }
                } else {
                    call(s, s + rnd(150) - 20, 0.1, rnd(2) == 0)
                });
            }
            let mut tools = Vec::new();
            for _ in 0..rnd(8) {
                let s = rnd(700) - 100;
                tools.push(tool(s, s + rnd(150) - 20, ["a", "b", "c"][rnd(3) as usize]));
            }
            let t = time_use(iv(rs, re), &calls, &tools, 0);
            if re <= rs {
                assert_eq!(t.wall_ms, 0);
                assert!(t.gaps.is_empty());
                continue;
            }
            exact(&t);
            let inside = |x: i64, s: i64, e: i64| e >= s && x >= s && x < e;
            let (mut m, mut tl, mut idle, mut indiv) = (0, 0, 0, 0i64);
            for x in rs..re {
                let im = calls.iter().filter_map(|c| c.iv).any(|i| inside(x, i.start_ms, i.end_ms));
                let it = tools.iter().any(|tp| inside(x, tp.iv.start_ms, tp.iv.end_ms));
                indiv += calls.iter().filter_map(|c| c.iv).filter(|i| inside(x, i.start_ms, i.end_ms)).count() as i64;
                indiv += tools.iter().filter(|tp| inside(x, tp.iv.start_ms, tp.iv.end_ms)).count() as i64;
                if im { m += 1 } else if it { tl += 1 } else { idle += 1 }
            }
            assert_eq!((t.model_ms, t.tool_ms, t.idle_ms), (m, tl, idle));
            assert_eq!(t.overlap_ms, indiv - (m + tl));
            for g in &t.gaps {
                assert!(g.start_ms >= rs && g.start_ms + g.ms <= re && g.ms > 0);
            }
            // Brute-force gaps (maximal idle runs) and their bucket counts.
            let mut bf: Vec<(i64, i64)> = Vec::new();
            for x in rs..re {
                let busy = calls.iter().filter_map(|c| c.iv).any(|i| inside(x, i.start_ms, i.end_ms))
                    || tools.iter().any(|tp| inside(x, tp.iv.start_ms, tp.iv.end_ms));
                if !busy {
                    match bf.last_mut() {
                        Some(g) if g.0 + g.1 == x => g.1 += 1,
                        _ => bf.push((x, 1)),
                    }
                }
            }
            let got: Vec<(i64, i64)> = t.gaps.iter().map(|g| (g.start_ms, g.ms)).collect();
            assert_eq!(got, bf);
            for (i, b) in t.buckets.iter().enumerate() {
                let n = bf.iter().filter(|g| bucket_of(g.1) == i).count() as u64;
                let ms: i64 = bf.iter().filter(|g| bucket_of(g.1) == i).map(|g| g.1).sum();
                assert_eq!((b.1, b.2), (n, ms));
            }
            for sl in &t.slowest {
                assert!(sl.1 >= 0 && sl.1 <= t.tool_ms);
            }
        }
    }

    #[test]
    fn leading_gap_before_cold_first_call_charges_nothing() {
        let calls = [call(400_000, 401_000, 0.3, false), call(800_000, 801_000, 0.42, false)];
        let t = time_use(iv(0, 801_000), &calls, &[], 300);
        assert_eq!(t.gaps.len(), 2);
        assert!(!t.gaps[0].cache_expired);
        assert_eq!(t.gaps[0].recache_usd, 0.0);
        assert!(t.gaps[1].cache_expired);
        assert_eq!(t.gaps[1].recache_usd, 0.42);
        assert_eq!(t.recache_usd, 0.42);
    }

    #[test]
    fn one_hour_cache_expires_only_past_3600s() {
        let long = [call(0, 1000, 0.0, true), call(3_602_000, 3_603_000, 0.7, true)];
        let t = time_use(iv(0, 3_603_000), &long, &[], 300);
        assert!(t.gaps[0].cache_expired);
        assert_eq!(t.recache_usd, 0.7);
        let mid = [call(0, 1000, 0.0, true), call(1_000_000, 1_001_000, 0.7, true)];
        let t = time_use(iv(0, 1_001_000), &mid, &[], 300);
        assert!(!t.gaps[0].cache_expired);
        assert_eq!(t.recache_usd, 0.0);
    }

    #[test]
    fn zero_length_call_inside_a_hole_charges_that_gap() {
        // The zero-length call adds no busy time, so it does not split the hole;
        // it is the next call of the hole that contains it.
        let calls = [call(0, 10, 0.0, false), call(400_000, 400_000, 0.2, false)];
        let t = time_use(iv(0, 800_000), &calls, &[], 300);
        assert_eq!(t.gaps.len(), 1);
        assert!(t.gaps[0].cache_expired);
        assert_eq!(t.recache_usd, 0.2);
    }

    #[test]
    fn slowest_is_label_union_minus_model_time() {
        let par: Vec<ToolSpan> = (0..8).map(|_| tool(0, 10_000, "cargo test")).collect();
        let t = time_use(iv(0, 20_000), &[], &par, 300);
        assert_eq!(t.slowest, vec![("cargo test".to_string(), 10_000, 8)]);
        let t = time_use(iv(0, 100), &[call(0, 50, 0.0, false)], &[tool(10, 40, "a"), tool(60, 70, "b"), tool(80, 90, "b")], 300);
        assert_eq!(t.slowest, vec![("b".to_string(), 20, 2), ("a".to_string(), 0, 1)]);
        assert!(t.slowest.iter().map(|s| s.1).max().unwrap() <= t.tool_ms);
    }

    #[test]
    fn day_rollup_sums_per_day_in_order() {
        let a = time_use(iv(0, 100), &[call(0, 10, 0.0, false)], &[tool(20, 30, "x")], 300);
        let b = time_use(iv(0, 50), &[], &[tool(0, 5, "x"), tool(5, 25, "y")], 300);
        let rows = vec![("2026-11-07".to_string(), a.clone()), ("2026-11-06".to_string(), b.clone()),
            ("2026-11-07".to_string(), b.clone())];
        let d = day_rollup(&rows);
        assert_eq!(d.len(), 2);
        assert_eq!(d[0].0, "2026-11-06");
        let day = &d[1].1;
        assert_eq!(day.wall_ms, 150);
        assert_eq!(day.model_ms + day.tool_ms + day.idle_ms, day.wall_ms);
        assert_eq!(day.slowest, vec![("y".to_string(), 20, 1), ("x".to_string(), 15, 2)]);
        assert_eq!(day.gaps.len(), a.gaps.len() + b.gaps.len());
        assert!(day_rollup(&[]).is_empty());

        // Buckets and recache dollars sum across runs of a day.
        let c = time_use(iv(0, 701_000), &[call(0, 1000, 0.0, false), call(400_000, 401_000, 0.42, false)], &[], 300);
        let rows = vec![("d".to_string(), c.clone()), ("d".to_string(), c.clone())];
        let day = &day_rollup(&rows)[0].1;
        for i in 0..3 {
            assert_eq!(day.buckets[i], (BUCKETS[i], c.buckets[i].1 * 2, c.buckets[i].2 * 2));
        }
        assert_eq!(c.buckets[2], (">5min", 2, 699_000));
        assert!((day.recache_usd - 0.84).abs() < 1e-12);
    }
}
