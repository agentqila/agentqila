//! Per-prompt outcome segments, the waste index and the prompt-score
//! versus outcome relation.
//!
//! Structure only: every input and output is numbers, ids and fixed words.
//! No prompt text enters or leaves this module (plan Decision 14); the turn
//! `kind` is read only to compare it with `"human"` and is never copied out.
//!
//! A segment runs from one human prompt to the next human prompt (or run
//! end). Other turns (`agent_message`, `continued`, ...) fold into the
//! preceding human segment; turns before the first human prompt fold into
//! the first human segment (which then starts at the earliest turn); only a
//! run with no human turn opens a standalone segment.
//!
//! Sub-agent attribution contract: `turns` holds ONLY the root run's own
//! turns (never child-run turns); `spawns` holds ONLY direct children, whose
//! `subtree_cost_usd` and `calls` already include their descendants. The
//! run total to compare segment sums against is the root-plus-descendants
//! rollup. Attribution is by time containment: a spawn belongs to the
//! segment whose `[start, next start)` holds its start; spawns before the
//! first segment start go to the first segment.
//! Odd input never panics: NaN, infinite or negative numbers count as 0.

use serde::Serialize;

/// The `prompt_kind` that starts a segment.
pub const HUMAN: &str = "human";

/// Fewest segments needed for a waste index.
pub const MIN_SEGMENTS_FOR_INDEX: usize = 20;

/// Reason code when [`waste_index`] returns `None`.
pub const REASON_TOO_FEW_SEGMENTS: &str = "too_few_segments";

/// Default fewest scored prompts per client for a score relation.
pub const MIN_SCORED_PROMPTS: u64 = 20;

/// The next human prompt arriving sooner than this after the last reply
/// marks the segment `rework_suspected` (119 s yes, 120 s no).
pub const REWORK_GAP_S: f64 = 120.0;

/// Verdict when there are too few scored prompts.
pub const VERDICT_NOT_ENOUGH: &str = "not enough scored prompts";
/// Verdict for a negative correlation of at least weak-band size.
pub const VERDICT_LOW_SCORE_MORE_WASTE: &str = "low score → higher waste";
/// Verdict for a positive correlation of at least weak-band size.
pub const VERDICT_HIGH_SCORE_MORE_WASTE: &str = "high score → higher waste";
/// Verdict when |rho| < 0.2 or rho is undefined (a constant series).
pub const VERDICT_NO_CLEAR_RELATION: &str = "no clear relation";

/// One root-run turn as loaded by the dashboard.
#[derive(Debug, Clone, PartialEq)]
pub struct Turn {
    /// Turn sequence number in the run.
    pub turn_seq: u32,
    /// `prompt_kind` from span metadata (`human`, `agent_message`, ...).
    pub kind: String,
    /// Turn start, Unix ms.
    pub start_ms: i64,
    /// Time of the turn's last model reply, Unix ms.
    pub last_reply_ms: Option<i64>,
    /// Cost of the turn's own model calls, USD.
    pub cost_usd: f64,
    /// Model calls in the turn.
    pub calls: u64,
    /// Failed tool calls.
    pub tool_errors: u64,
    /// Repeated tool calls (same tool + command head / Read target).
    pub repeated_calls: u64,
    /// Whether the turn was a retry.
    pub retried: bool,
    /// Cost of cache misses, USD.
    pub cache_miss_usd: f64,
    /// Idle time from time-use, ms.
    pub idle_ms: Option<i64>,
    /// Whether the turn was an ask-first clarification reply.
    pub asked_first: bool,
}

/// One sub-agent run spawned by the root run.
#[derive(Debug, Clone, PartialEq)]
pub struct Spawn {
    /// Child start, Unix ms.
    pub started_ms: i64,
    /// Cost of the child and its descendants, USD.
    pub subtree_cost_usd: f64,
    /// Model calls of the child and its descendants.
    pub calls: u64,
    /// Whether the child was redone.
    pub redone: bool,
}

/// Raw outcome components of one human prompt.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Segment {
    /// Run id.
    pub run_id: String,
    /// `turn_seq` of the human prompt that opens the segment.
    pub turn_seq: u32,
    /// Client the run came from.
    pub client: String,
    /// Turn cost plus spawned sub-agent subtree cost, USD.
    pub cost_usd: f64,
    /// Turn model calls plus spawned sub-agent calls.
    pub model_calls: u64,
    /// Turns in the segment.
    pub turns: u32,
    /// Segment start to next human prompt (or run end, or last reply), ms.
    pub wall_ms: i64,
    /// Sum of turn idle ms; `None` when no turn has it.
    pub idle_ms: Option<i64>,
    /// Failed tool calls.
    pub tool_errors: u64,
    /// Repeated tool calls.
    pub repeated_tool_calls: u64,
    /// Retried turns.
    pub retried_turns: u32,
    /// Cache-miss cost, USD.
    pub cache_miss_usd: f64,
    /// Sub-agents spawned inside the segment.
    pub subagents: u32,
    /// Of those, redone.
    pub redone_subagents: u32,
    /// Seconds from the segment's last reply to the next human prompt;
    /// `None` for the last segment.
    pub next_human_gap_s: Option<f64>,
    /// Next prompt within [`REWORK_GAP_S`] or next segment has a retry.
    pub rework_suspected: bool,
    /// Any turn was an ask-first clarification reply.
    pub asked_first: bool,
    /// Clarity score of the prompt, filled in by the caller.
    pub score: Option<i16>,
}

/// Score versus waste relation for one client.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ScoreRelation {
    /// Scored segments used.
    pub n: u64,
    /// Spearman rank correlation; `None` below the minimum or when undefined.
    pub rho: Option<f64>,
    /// `weak` (< 0.2), `moderate` (< 0.5) or `strong`.
    pub band: Option<&'static str>,
    /// One of the `VERDICT_*` words.
    pub verdict: Option<&'static str>,
    /// `(bucket, count, median cost USD, rework rate 0..1)` for `<40`,
    /// `40-69`, `>=70`.
    pub buckets: Vec<(&'static str, u64, f64, f64)>,
}

fn clean(v: f64) -> f64 {
    if v.is_finite() && v > 0.0 { v } else { 0.0 }
}

fn cmp_f(a: &f64, b: &f64) -> std::cmp::Ordering {
    a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal)
}

fn median(v: &mut [f64]) -> f64 {
    if v.is_empty() {
        return 0.0;
    }
    v.sort_by(cmp_f);
    let n = v.len();
    if n % 2 == 1 { v[n / 2] } else { (v[n / 2 - 1] + v[n / 2]) / 2.0 }
}

/// Split a root run into per-human-prompt segments.
///
/// Turns are ordered by `(start_ms, turn_seq)`. `wall_ms` runs to the next
/// human prompt, else `run_end_ms`, else the last reply (or last turn start).
/// `next_human_gap_s` is measured from the segment's last reply (its last
/// turn start when no reply was recorded). A negative gap (the user typed
/// before the last reply: an interrupt) is clamped to 0 and so counts as a
/// rework signal; clock skew is the only case where that misleads. Spawn
/// cost and calls are added to the segment's `cost_usd` and `model_calls`.
pub fn segments(run_id: &str, client: &str, turns: &[Turn], spawns: &[Spawn], run_end_ms: Option<i64>) -> Vec<Segment> {
    let mut order: Vec<&Turn> = turns.iter().collect();
    order.sort_by_key(|t| (t.start_ms, t.turn_seq));
    let mut segs: Vec<Segment> = Vec::new();
    let mut starts: Vec<i64> = Vec::new();
    let mut last_seen: Vec<i64> = Vec::new();
    // Leading non-human turns fold into the first human segment, which then
    // starts at the earliest turn; only a run with no human turn at all
    // opens a standalone segment at its first turn.
    let first_human = order.iter().position(|t| t.kind == HUMAN);
    for (i, t) in order.iter().enumerate() {
        let opens_first = i == 0;
        if opens_first || (t.kind == HUMAN && Some(i) != first_human) {
            let seq = match (opens_first, first_human) {
                (true, Some(h)) => order[h].turn_seq,
                _ => t.turn_seq,
            };
            segs.push(Segment {
                run_id: run_id.to_string(),
                turn_seq: seq,
                client: client.to_string(),
                cost_usd: 0.0,
                model_calls: 0,
                turns: 0,
                wall_ms: 0,
                idle_ms: None,
                tool_errors: 0,
                repeated_tool_calls: 0,
                retried_turns: 0,
                cache_miss_usd: 0.0,
                subagents: 0,
                redone_subagents: 0,
                next_human_gap_s: None,
                rework_suspected: false,
                asked_first: false,
                score: None,
            });
            starts.push(t.start_ms);
            last_seen.push(t.start_ms);
        }
        let k = segs.len() - 1;
        let s = &mut segs[k];
        s.cost_usd += clean(t.cost_usd);
        s.model_calls = s.model_calls.saturating_add(t.calls);
        s.turns = s.turns.saturating_add(1);
        if let Some(i) = t.idle_ms {
            s.idle_ms = Some(s.idle_ms.unwrap_or(0).saturating_add(i.max(0)));
        }
        s.tool_errors = s.tool_errors.saturating_add(t.tool_errors);
        s.repeated_tool_calls = s.repeated_tool_calls.saturating_add(t.repeated_calls);
        s.retried_turns = s.retried_turns.saturating_add(u32::from(t.retried));
        s.cache_miss_usd += clean(t.cache_miss_usd);
        s.asked_first |= t.asked_first;
        last_seen[k] = last_seen[k].max(t.start_ms).max(t.last_reply_ms.unwrap_or(i64::MIN));
    }
    if segs.is_empty() {
        return segs;
    }
    for sp in spawns {
        // Segment whose range [start_k, start_k+1) holds the spawn; earlier
        // spawns go to the first segment.
        let k = starts.partition_point(|&st| st <= sp.started_ms).saturating_sub(1);
        let s = &mut segs[k];
        s.cost_usd += clean(sp.subtree_cost_usd);
        s.model_calls = s.model_calls.saturating_add(sp.calls);
        s.subagents = s.subagents.saturating_add(1);
        s.redone_subagents = s.redone_subagents.saturating_add(u32::from(sp.redone));
    }
    let n = segs.len();
    for k in 0..n {
        let end = if k + 1 < n { starts[k + 1] } else { run_end_ms.unwrap_or(last_seen[k]) };
        segs[k].wall_ms = end.saturating_sub(starts[k]).max(0);
        if k + 1 < n {
            let gap = (starts[k + 1].saturating_sub(last_seen[k]).max(0)) as f64 / 1000.0;
            segs[k].next_human_gap_s = Some(gap);
            segs[k].rework_suspected = gap < REWORK_GAP_S || segs[k + 1].retried_turns > 0;
        }
    }
    segs
}

/// Mid-rank percentile (0-100): `(below + 0.5 * equal_others) / (n - 1) * 100`.
/// The strict minimum is 0, the strict maximum 100, a constant series 50.
/// A single value is defined as 50 (the middle; nothing to compare with).
fn percentile_ranks(v: &[f64]) -> Vec<f64> {
    let n = v.len();
    if n < 2 {
        return vec![50.0; n];
    }
    let mut sorted = v.to_vec();
    sorted.sort_by(cmp_f);
    v.iter()
        .map(|x| {
            let below = sorted.partition_point(|y| y < x);
            let equal = sorted.partition_point(|y| y <= x) - below - 1;
            (below as f64 + 0.5 * equal as f64) / (n - 1) as f64 * 100.0
        })
        .collect()
}

fn ratio(num: f64, den: f64) -> f64 {
    if den > 0.0 { clean(num / den) } else { 0.0 }
}

/// Waste index 0-100 per segment (lower is better), or `None` with fewer
/// than [`MIN_SEGMENTS_FOR_INDEX`] segments ([`REASON_TOO_FEW_SEGMENTS`]).
///
/// Mean of five percentile ranks: cost, tool errors per call, repeated
/// calls per call, cache-miss share of cost, and rework (fixed 0 or 100).
/// Side effect: NaN, infinite or negative `cost_usd` and `cache_miss_usd`
/// in the caller's `segs` are cleaned to 0 in place. When this returns
/// `None`, callers (Task 7) must emit [`REASON_TOO_FEW_SEGMENTS`] next to
/// the raw components.
pub fn waste_index(segs: &mut [Segment]) -> Option<Vec<f64>> {
    if segs.len() < MIN_SEGMENTS_FOR_INDEX {
        return None;
    }
    for s in segs.iter_mut() {
        s.cost_usd = clean(s.cost_usd);
        s.cache_miss_usd = clean(s.cache_miss_usd);
    }
    let col = |f: &dyn Fn(&Segment) -> f64| percentile_ranks(&segs.iter().map(f).collect::<Vec<_>>());
    let cost = col(&|s| s.cost_usd);
    let err = col(&|s| ratio(s.tool_errors as f64, s.model_calls as f64));
    let rep = col(&|s| ratio(s.repeated_tool_calls as f64, s.model_calls as f64));
    let miss = col(&|s| ratio(s.cache_miss_usd, s.cost_usd));
    Some(
        segs.iter()
            .enumerate()
            .map(|(i, s)| {
                let rework = if s.rework_suspected { 100.0 } else { 0.0 };
                ((cost[i] + err[i] + rep[i] + miss[i] + rework) / 5.0).clamp(0.0, 100.0)
            })
            .collect(),
    )
}

/// Spearman relation between clarity score and waste index for one
/// client's segments (`index[i]` belongs to `segs[i]`). Below `min_n`
/// scored segments (at least 2) it reports [`VERDICT_NOT_ENOUGH`] and no
/// rho; buckets are always returned. When `segs` and `index` differ in
/// length the pairing is unknown, so it reports `n = 0` and
/// [`VERDICT_NOT_ENOUGH`] instead of truncating.
pub fn score_relation(segs: &[Segment], index: &[f64], min_n: u64) -> ScoreRelation {
    let segs = if segs.len() == index.len() { segs } else { &[] };
    let pairs: Vec<(&Segment, f64, f64)> = segs
        .iter()
        .zip(index.iter())
        .filter_map(|(s, &w)| s.score.filter(|_| w.is_finite()).map(|sc| (s, f64::from(sc), w)))
        .collect();
    let n = pairs.len() as u64;
    let bucket = |name: &'static str, lo: f64, hi: f64| {
        let inb: Vec<&(&Segment, f64, f64)> = pairs.iter().filter(|p| p.1 >= lo && p.1 < hi).collect();
        let mut costs: Vec<f64> = inb.iter().map(|p| clean(p.0.cost_usd)).collect();
        let rework = inb.iter().filter(|p| p.0.rework_suspected).count();
        let rate = if inb.is_empty() { 0.0 } else { rework as f64 / inb.len() as f64 };
        (name, inb.len() as u64, median(&mut costs), rate)
    };
    let buckets = vec![
        bucket("<40", f64::NEG_INFINITY, 40.0),
        bucket("40-69", 40.0, 70.0),
        bucket(">=70", 70.0, f64::INFINITY),
    ];
    if n < min_n.max(2) {
        return ScoreRelation { n, rho: None, band: None, verdict: Some(VERDICT_NOT_ENOUGH), buckets };
    }
    let xs: Vec<f64> = pairs.iter().map(|p| p.1).collect();
    let ys: Vec<f64> = pairs.iter().map(|p| p.2).collect();
    let rho = spearman(&xs, &ys);
    let (band, verdict) = match rho {
        None => (None, VERDICT_NO_CLEAR_RELATION),
        Some(r) => {
            let (b, v) = band_verdict(r);
            (Some(b), v)
        }
    };
    ScoreRelation { n, rho, band, verdict: Some(verdict), buckets }
}

/// Band and verdict for rho (Decision 13): weak < 0.2 <= moderate < 0.5 <= strong.
fn band_verdict(r: f64) -> (&'static str, &'static str) {
    let a = r.abs();
    let band = if a < 0.2 { "weak" } else if a < 0.5 { "moderate" } else { "strong" };
    let verdict = if a < 0.2 {
        VERDICT_NO_CLEAR_RELATION
    } else if r < 0.0 {
        VERDICT_LOW_SCORE_MORE_WASTE
    } else {
        VERDICT_HIGH_SCORE_MORE_WASTE
    };
    (band, verdict)
}

/// 1-based ranks, ties get the average of the ranks they span.
fn avg_ranks(v: &[f64]) -> Vec<f64> {
    let mut idx: Vec<usize> = (0..v.len()).collect();
    idx.sort_by(|&a, &b| cmp_f(&v[a], &v[b]));
    let mut ranks = vec![0.0; v.len()];
    let mut i = 0;
    while i < idx.len() {
        let mut j = i;
        while j + 1 < idx.len() && v[idx[j + 1]] == v[idx[i]] {
            j += 1;
        }
        let r = (i + j) as f64 / 2.0 + 1.0;
        for &k in &idx[i..=j] {
            ranks[k] = r;
        }
        i = j + 1;
    }
    ranks
}

/// Spearman rho (Pearson on average ranks); `None` when undefined
/// (fewer than 2 points, unequal lengths or a constant series).
fn spearman(x: &[f64], y: &[f64]) -> Option<f64> {
    if x.len() != y.len() || x.len() < 2 {
        return None;
    }
    let (rx, ry) = (avg_ranks(x), avg_ranks(y));
    let m = (x.len() as f64 + 1.0) / 2.0;
    let (mut cov, mut vx, mut vy) = (0.0, 0.0, 0.0);
    for (a, b) in rx.iter().zip(ry.iter()) {
        cov += (a - m) * (b - m);
        vx += (a - m) * (a - m);
        vy += (b - m) * (b - m);
    }
    if vx <= 0.0 || vy <= 0.0 {
        return None;
    }
    let r = (cov / (vx * vy).sqrt()).clamp(-1.0, 1.0);
    r.is_finite().then_some(r)
}

/// Run Advisor `prompt_rework`: fewest rework-suspected segments in one run.
pub const MIN_REWORK_SEGMENTS: usize = 2;
/// Run Advisor `low_score_waste`: a clarity score below this is "low".
pub const LOW_CLARITY_BELOW: i16 = 40;
/// Run Advisor `low_score_waste`: a waste index at or above this is "high".
pub const HIGH_WASTE_MIN: f64 = 75.0;

/// What the Run Advisor takes from one run's segments (turn numbers only).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct AdvisorSignals {
    /// Turns of the rework-suspected segments (reported only from [`MIN_REWORK_SEGMENTS`] of them).
    pub rework_turns: Vec<u32>,
    /// Turns whose clarity is under [`LOW_CLARITY_BELOW`] and whose waste index is at least [`HIGH_WASTE_MIN`].
    pub low_score_waste_turns: Vec<u32>,
    /// Turns whose clarity is under [`LOW_CLARITY_BELOW`] (judged or not).
    pub low_clarity_turns: Vec<u32>,
    /// Whether a waste index existed (without one `low_score_waste` cannot be judged).
    pub waste_index_known: bool,
}

/// Advisor signals of segments with their waste index (`index[i]` for `segs[i]`; `None` or mismatched: no index).
pub fn advisor_signals(segs: &[Segment], index: Option<&[f64]>) -> AdvisorSignals {
    let rework: Vec<u32> = segs.iter().filter(|s| s.rework_suspected).map(|s| s.turn_seq).collect();
    let ix = index.filter(|i| i.len() == segs.len());
    let low: Vec<u32> = match ix {
        Some(ix) => segs
            .iter()
            .zip(ix)
            .filter(|(s, w)| s.score.is_some_and(|c| c < LOW_CLARITY_BELOW) && w.is_finite() && **w >= HIGH_WASTE_MIN)
            .map(|(s, _)| s.turn_seq)
            .collect(),
        None => Vec::new(),
    };
    AdvisorSignals {
        rework_turns: if rework.len() >= MIN_REWORK_SEGMENTS { rework } else { Vec::new() },
        low_score_waste_turns: low,
        low_clarity_turns: segs.iter().filter(|s| s.score.is_some_and(|c| c < LOW_CLARITY_BELOW)).map(|s| s.turn_seq).collect(),
        waste_index_known: ix.is_some(),
    }
}

/// One client's headline figures over its segments.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Summary {
    /// Segments (human prompts).
    pub segments: u64,
    /// Median segment cost, USD.
    pub median_cost: f64,
    /// Median model calls per segment.
    pub median_calls: f64,
    /// Tool errors per model call over all segments (can exceed 1).
    pub tool_error_rate: f64,
    /// Share of segments with `rework_suspected`.
    pub rework_rate: f64,
    /// Share of segments with an ask-first reply.
    pub asked_first_rate: f64,
    /// Share of segments that spawned at least one sub-agent.
    pub delegation_rate: f64,
    /// Median waste index; `None` without an index (too few segments).
    pub waste_index_median: Option<f64>,
}

/// Headline figures of `segs` (`index` is the waste index, if there is one).
pub fn summarize(segs: &[Segment], index: Option<&[f64]>) -> Summary {
    let n = segs.len();
    let share = |k: usize| if n == 0 { 0.0 } else { k as f64 / n as f64 };
    let mut costs: Vec<f64> = segs.iter().map(|s| clean(s.cost_usd)).collect();
    let mut calls: Vec<f64> = segs.iter().map(|s| s.model_calls as f64).collect();
    let total_calls: u64 = segs.iter().fold(0u64, |a, s| a.saturating_add(s.model_calls));
    let total_errors: u64 = segs.iter().fold(0u64, |a, s| a.saturating_add(s.tool_errors));
    let waste = index.filter(|i| i.len() == n && n > 0).map(|i| {
        let mut v: Vec<f64> = i.iter().map(|x| clean(*x)).collect();
        median(&mut v)
    });
    Summary {
        segments: n as u64,
        median_cost: median(&mut costs),
        median_calls: median(&mut calls),
        tool_error_rate: ratio(total_errors as f64, total_calls as f64),
        rework_rate: share(segs.iter().filter(|s| s.rework_suspected).count()),
        asked_first_rate: share(segs.iter().filter(|s| s.asked_first).count()),
        delegation_rate: share(segs.iter().filter(|s| s.subagents > 0).count()),
        waste_index_median: waste,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn turn(seq: u32, kind: &str, start: i64, reply: Option<i64>, cost: f64, calls: u64) -> Turn {
        Turn {
            turn_seq: seq,
            kind: kind.into(),
            start_ms: start,
            last_reply_ms: reply,
            cost_usd: cost,
            calls,
            tool_errors: 0,
            repeated_calls: 0,
            retried: false,
            cache_miss_usd: 0.0,
            idle_ms: None,
            asked_first: false,
        }
    }

    fn spawn(at: i64, cost: f64, calls: u64, redone: bool) -> Spawn {
        Spawn { started_ms: at, subtree_cost_usd: cost, calls, redone }
    }

    #[test]
    fn prompt_outcome_folds_agent_turns_and_attributes_spawns() {
        let turns = vec![
            turn(1, "human", 0, Some(10_000), 1.0, 2),
            turn(2, "agent_message", 12_000, Some(20_000), 0.5, 1),
            turn(3, "human", 300_000, Some(310_000), 2.0, 3),
            turn(4, "continued", 311_000, Some(330_000), 0.25, 1),
        ];
        let spawns = vec![spawn(305_000, 4.0, 5, true), spawn(5_000, 0.5, 1, false)];
        let segs = segments("r1", "claude-code", &turns, &spawns, Some(400_000));
        assert_eq!(segs.len(), 2);
        // seg 1: turns 1+2 = 1.0 + 0.5 + spawn 0.5 = 2.0; calls 2+1+1 = 4.
        assert_eq!(segs[0].turn_seq, 1);
        assert_eq!(segs[0].turns, 2);
        assert!((segs[0].cost_usd - 2.0).abs() < 1e-9);
        assert_eq!(segs[0].model_calls, 4);
        assert_eq!(segs[0].subagents, 1);
        assert_eq!(segs[0].wall_ms, 300_000);
        // gap = (300_000 - 20_000) / 1000 = 280 s -> not rework.
        assert_eq!(segs[0].next_human_gap_s, Some(280.0));
        assert!(!segs[0].rework_suspected);
        // seg 2: 2.0 + 0.25 + spawn 4.0 = 6.25; calls 3+1+5 = 9.
        assert!((segs[1].cost_usd - 6.25).abs() < 1e-9);
        assert_eq!(segs[1].model_calls, 9);
        assert_eq!((segs[1].subagents, segs[1].redone_subagents), (1, 1));
        assert_eq!(segs[1].wall_ms, 100_000);
        assert_eq!(segs[1].next_human_gap_s, None);
        // M5: sums equal run totals (turns 3.75 + spawns 4.5 = 8.25; calls 7+6 = 13).
        let cost: f64 = segs.iter().map(|s| s.cost_usd).sum();
        let calls: u64 = segs.iter().map(|s| s.model_calls).sum();
        assert!((cost - 8.25).abs() < 1e-9);
        assert_eq!(calls, 13);
    }

    #[test]
    fn prompt_outcome_rework_gap_boundary_and_retry() {
        let at = |gap_ms: i64| {
            let t = vec![turn(1, "human", 0, Some(1_000), 1.0, 1), turn(2, "human", 1_000 + gap_ms, None, 1.0, 1)];
            segments("r", "c", &t, &[], None)
        };
        assert!(at(119_000)[0].rework_suspected);
        assert!(!at(120_000)[0].rework_suspected);
        // Retry in the next segment marks the previous one.
        let mut t = vec![turn(1, "human", 0, Some(1_000), 1.0, 1), turn(2, "human", 900_000, None, 1.0, 1)];
        t[1].retried = true;
        let s = segments("r", "c", &t, &[], None);
        assert!(s[0].rework_suspected);
        assert_eq!(s[1].retried_turns, 1);
        assert!(!s[1].rework_suspected);
    }

    #[test]
    fn prompt_outcome_empty_one_and_bad_numbers() {
        assert!(segments("r", "c", &[], &[], None).is_empty());
        let mut t = turn(1, "human", 0, None, f64::NAN, 1);
        t.cache_miss_usd = -3.0;
        t.idle_ms = Some(-5);
        let s = segments("r", "c", &[t], &[spawn(0, f64::INFINITY, 0, false)], None);
        assert_eq!(s.len(), 1);
        assert_eq!(s[0].cost_usd, 0.0);
        assert_eq!(s[0].cache_miss_usd, 0.0);
        assert_eq!(s[0].idle_ms, Some(0));
        assert_eq!(s[0].next_human_gap_s, None);
        assert!(!s[0].rework_suspected);
    }

    #[test]
    fn prompt_outcome_output_holds_no_input_content() {
        let turns = vec![
            turn(1, "TOPSECRET_PROMPT", 0, Some(1), 1.0, 1),
            turn(2, "human", 10, Some(20), 1.0, 1),
            turn(3, "TOPSECRET_PROMPT", 30, Some(40), 1.0, 1),
        ];
        let segs = segments("r", "c", &turns, &[], None);
        let json = serde_json::to_string(&segs).unwrap();
        assert!(!json.contains("TOPSECRET"));
        assert_eq!(segs.len(), 1);
        let rel = score_relation(&segs, &[0.0; 1], 20);
        assert!(!serde_json::to_string(&rel).unwrap().contains("TOPSECRET"));
    }

    fn many(n: usize) -> Vec<Segment> {
        let turns: Vec<Turn> =
            (0..n).map(|i| turn(i as u32, "human", i as i64 * 1_000_000, Some(i as i64 * 1_000_000 + 1), 1.0, 1)).collect();
        segments("r", "c", &turns, &[], None)
    }

    #[test]
    fn prompt_outcome_waste_index_needs_twenty() {
        assert_eq!(waste_index(&mut many(19)), None);
        assert_eq!(waste_index(&mut []), None);
        let mut segs = many(20);
        // Constant inputs, mid-rank ties: each value has 0 below and 19 equal
        // -> (0 + 0.5*19)/19*100 = 50 per column; rework 0.
        // index = (50+50+50+50+0)/5 = 40.
        let idx = waste_index(&mut segs).unwrap();
        assert!(idx.iter().all(|v| (v - 40.0).abs() < 1e-9));
        // Outlier: cost 19 below -> 100, errors/call 100, repeated (all 0)
        // 50, cache share (all 0) 50, rework 100 -> (100+100+50+50+100)/5 = 80.
        segs[3].cost_usd = 9.0;
        segs[3].tool_errors = 1;
        segs[3].rework_suspected = true;
        let idx = waste_index(&mut segs).unwrap();
        assert!((idx[3] - 80.0).abs() < 1e-9);
        // Others: cost and errors 0 below, 18 equal -> 0.5*18/19*100 = 47.368421;
        // repeated 50, cache 50, rework 0 -> (2*47.368421 + 100)/5 = 38.947368.
        let other = (2.0 * (900.0 / 19.0) + 100.0) / 5.0;
        assert!((idx[0] - other).abs() < 1e-9);
        assert!((idx[0] - 38.947).abs() < 1e-3);
        assert!(idx.iter().all(|v| (0.0..=100.0).contains(v)));
        // Extremes: strictly-lowest 0, strictly-highest 100; one value 50.
        assert_eq!(percentile_ranks(&[1.0, 2.0, 3.0]), vec![0.0, 50.0, 100.0]);
        assert_eq!(percentile_ranks(&[7.0]), vec![50.0]);
    }

    #[test]
    fn prompt_outcome_leading_turns_fold_into_first_human() {
        let turns = vec![
            turn(1, "X", 0, Some(5), 1.0, 1),
            turn(2, "human", 10, Some(20), 2.0, 2),
            turn(3, "X", 30, Some(40), 4.0, 4),
        ];
        let segs = segments("r", "c", &turns, &[spawn(-50, 0.5, 1, false)], None);
        assert_eq!(segs.len(), 1);
        assert_eq!(segs[0].turn_seq, 2);
        assert_eq!(segs[0].turns, 3);
        // 1 + 2 + 4 + spawn 0.5 = 7.5; calls 1+2+4+1 = 8; wall 0 -> 40 = 40.
        assert!((segs[0].cost_usd - 7.5).abs() < 1e-9);
        assert_eq!(segs[0].model_calls, 8);
        assert_eq!(segs[0].subagents, 1);
        assert_eq!(segs[0].wall_ms, 40);
        // Leading turns then a second human: still two segments, first starts at 0.
        let mut t2 = turns.clone();
        t2.push(turn(4, "human", 1_000_000, None, 1.0, 1));
        let s2 = segments("r", "c", &t2, &[], None);
        assert_eq!(s2.len(), 2);
        assert_eq!(s2[0].wall_ms, 1_000_000);
        // No human turn at all: one standalone segment.
        let s3 = segments("r", "c", &[turn(9, "X", 0, None, 1.0, 1)], &[], None);
        assert_eq!((s3.len(), s3[0].turn_seq), (1, 9));
    }

    #[test]
    fn prompt_outcome_partition_run() {
        // Contract: only root turns; spawns are direct children whose subtree
        // cost already holds the grandchild. Root self 3.0 (1.0 + 2.0);
        // child self 1.0 + grandchild 0.5 -> child subtree 1.5.
        // Rollup total = 3.0 + 1.0 + 0.5 = 4.5; calls 1+2 + (2+1) = 6.
        let turns = vec![turn(1, "human", 0, Some(10), 1.0, 1), turn(2, "human", 500_000, Some(500_010), 2.0, 2)];
        let segs = segments("r", "c", &turns, &[spawn(500_005, 1.5, 3, false)], None);
        let cost: f64 = segs.iter().map(|s| s.cost_usd).sum();
        assert!((cost - 4.5).abs() < 1e-9);
        assert_eq!(segs.iter().map(|s| s.model_calls).sum::<u64>(), 6);
        assert!((segs[1].cost_usd - 3.5).abs() < 1e-9);
    }

    #[test]
    fn prompt_outcome_negative_gap_is_rework() {
        // Next prompt at 3 s, last reply at 5 s: gap -2 s clamps to 0 -> rework.
        let t = vec![turn(1, "human", 0, Some(5_000), 1.0, 1), turn(2, "human", 3_000, None, 1.0, 1)];
        let s = segments("r", "c", &t, &[], None);
        assert_eq!(s[0].next_human_gap_s, Some(0.0));
        assert!(s[0].rework_suspected);
    }

    #[test]
    fn prompt_outcome_band_boundaries() {
        assert_eq!(band_verdict(0.1999), ("weak", VERDICT_NO_CLEAR_RELATION));
        assert_eq!(band_verdict(-0.2), ("moderate", VERDICT_LOW_SCORE_MORE_WASTE));
        assert_eq!(band_verdict(0.2), ("moderate", VERDICT_HIGH_SCORE_MORE_WASTE));
        assert_eq!(band_verdict(0.4999), ("moderate", VERDICT_HIGH_SCORE_MORE_WASTE));
        assert_eq!(band_verdict(0.5), ("strong", VERDICT_HIGH_SCORE_MORE_WASTE));
        assert_eq!(band_verdict(-0.5), ("strong", VERDICT_LOW_SCORE_MORE_WASTE));
    }

    #[test]
    fn prompt_outcome_relation_positive_moderate() {
        // 20 segments, score 4i (ranks i+1). Waste y = 11-i for i<12, 31-i
        // for i>=12: two reversed blocks of 12 and 8, no ties.
        // d = 2j-11 (block 12): 2*(1+9+25+49+81+121) = 572;
        // d = 2j-7 (block 8): 2*(1+9+25+49) = 168; sum d^2 = 740.
        // rho = 1 - 6*740/(20*399) = 1 - 4440/7980 = 0.443609 -> moderate, positive.
        let mut segs = many(20);
        let mut idx = Vec::new();
        for (i, s) in segs.iter_mut().enumerate() {
            s.score = Some(i as i16 * 4);
            idx.push(if i < 12 { 11.0 - i as f64 } else { 31.0 - i as f64 });
        }
        let r = score_relation(&segs, &idx, MIN_SCORED_PROMPTS);
        assert!((r.rho.unwrap() - (1.0 - 4440.0 / 7980.0)).abs() < 1e-9);
        assert_eq!(r.band, Some("moderate"));
        assert_eq!(r.verdict, Some(VERDICT_HIGH_SCORE_MORE_WASTE));
    }

    #[test]
    fn prompt_outcome_relation_length_mismatch() {
        let (segs, idx) = scored();
        let r = score_relation(&segs, &idx[..23], MIN_SCORED_PROMPTS);
        assert_eq!((r.n, r.rho, r.band), (0, None, None));
        assert_eq!(r.verdict, Some(VERDICT_NOT_ENOUGH));
    }

    #[test]
    fn prompt_outcome_waste_index_huge_input() {
        let mut segs = many(2_000);
        for (i, s) in segs.iter_mut().enumerate() {
            s.cost_usd = (i % 37) as f64 * 1e12;
            s.model_calls = u64::MAX;
            s.tool_errors = u64::MAX;
        }
        let idx = waste_index(&mut segs).unwrap();
        assert!(idx.iter().all(|v| v.is_finite() && (0.0..=100.0).contains(v)));
    }

    /// 24 scored segments: scores < 40 cost 3x and carry high waste.
    fn scored() -> (Vec<Segment>, Vec<f64>) {
        let mut segs = many(24);
        let mut idx = Vec::new();
        for (i, s) in segs.iter_mut().enumerate() {
            let score = (i as i16) * 4; // 0..92
            s.score = Some(score);
            s.cost_usd = if score < 40 { 3.0 } else { 1.0 };
            s.rework_suspected = score < 40 && i % 2 == 0;
            idx.push(100.0 - score as f64);
        }
        (segs, idx)
    }

    #[test]
    fn prompt_outcome_relation_negative_with_buckets() {
        let (segs, idx) = scored();
        let r = score_relation(&segs, &idx, MIN_SCORED_PROMPTS);
        assert_eq!(r.n, 24);
        // waste = 100 - score exactly, so ranks reverse: rho = -1.
        assert!((r.rho.unwrap() + 1.0).abs() < 1e-9);
        assert_eq!(r.band, Some("strong"));
        assert_eq!(r.verdict, Some(VERDICT_LOW_SCORE_MORE_WASTE));
        // <40: scores 0..36 -> i 0..9 (10 segs), cost 3, rework i even = 5/10.
        assert_eq!(r.buckets[0], ("<40", 10, 3.0, 0.5));
        // 40-69: 40..68 -> 8 segs; >=70: 72..92 -> 6 segs.
        assert_eq!(r.buckets[1], ("40-69", 8, 1.0, 0.0));
        assert_eq!(r.buckets[2], (">=70", 6, 1.0, 0.0));
    }

    #[test]
    fn prompt_outcome_relation_too_few_scored() {
        let (mut segs, idx) = scored();
        for s in segs.iter_mut().skip(19) {
            s.score = None;
        }
        let r = score_relation(&segs, &idx, MIN_SCORED_PROMPTS);
        assert_eq!(r.n, 19);
        assert_eq!(r.rho, None);
        assert_eq!(r.band, None);
        assert_eq!(r.verdict, Some(VERDICT_NOT_ENOUGH));
    }

    #[test]
    fn prompt_outcome_spearman_ties_use_average_ranks() {
        // x = [1,2,2,3], y = [1,2,3,4]; ranks x = [1,2.5,2.5,4], y = [1,2,3,4].
        // mean 2.5; dx = [-1.5,0,0,1.5], dy = [-1.5,-.5,.5,1.5];
        // cov = 2.25+0+0+2.25 = 4.5; sx^2 = 4.5; sy^2 = 5 -> rho = 4.5/sqrt(22.5) = 0.948683.
        let rho = spearman(&[1.0, 2.0, 2.0, 3.0], &[1.0, 2.0, 3.0, 4.0]).unwrap();
        assert!((rho - 4.5 / 22.5f64.sqrt()).abs() < 1e-9);
        // Constant series: undefined, no NaN.
        assert_eq!(spearman(&[5.0; 4], &[1.0, 2.0, 3.0, 4.0]), None);
        assert_eq!(spearman(&[], &[]), None);
    }

    #[test]
    fn prompt_outcome_relation_constant_scores_no_nan() {
        let (mut segs, idx) = scored();
        for s in segs.iter_mut() {
            s.score = Some(50);
        }
        let r = score_relation(&segs, &idx, MIN_SCORED_PROMPTS);
        assert_eq!(r.rho, None);
        assert_eq!(r.verdict, Some(VERDICT_NO_CLEAR_RELATION));
    }

    #[test]
    fn prompt_outcome_summary_rates_and_empty() {
        let turns = vec![
            turn(1, "human", 0, Some(1_000), 1.0, 2),
            turn(2, "human", 10_000, Some(11_000), 3.0, 4),
            turn(3, "human", 500_000, Some(501_000), 2.0, 4),
        ];
        let segs = segments("r", "c", &turns, &[spawn(10_500, 1.0, 1, false)], None);
        let s = summarize(&segs, None);
        assert_eq!(s.segments, 3);
        assert!((s.median_cost - 2.0).abs() < 1e-9); // 1.0, 4.0, 2.0
        assert!((s.median_calls - 4.0).abs() < 1e-9); // 2, 5, 4
        assert!((s.rework_rate - 1.0 / 3.0).abs() < 1e-9); // first gap 9 s
        assert!((s.delegation_rate - 1.0 / 3.0).abs() < 1e-9);
        assert_eq!(s.waste_index_median, None);
        let idx = [10.0, 30.0, 20.0];
        assert_eq!(summarize(&segs, Some(&idx)).waste_index_median, Some(20.0));
        assert_eq!(summarize(&segs, Some(&idx[..2])).waste_index_median, None); // mismatched length: no claim
        let e = summarize(&[], None);
        assert_eq!((e.segments, e.median_cost, e.tool_error_rate, e.rework_rate), (0, 0.0, 0.0, 0.0));
    }

    #[test]
    fn prompt_outcome_advisor_signals_thresholds() {
        let mk = |seq: u32, score: Option<i16>, rework: bool| {
            let mut s = segments("r", "c", &[turn(seq, "human", 0, None, 1.0, 1)], &[], None).remove(0);
            s.score = score;
            s.rework_suspected = rework;
            s
        };
        let one = vec![mk(1, Some(10), true), mk(2, Some(80), false)];
        assert!(advisor_signals(&one, None).rework_turns.is_empty()); // one rework: below 2
        let two = vec![mk(1, None, true), mk(2, Some(39), true), mk(3, Some(40), false), mk(4, Some(39), false)];
        let a = advisor_signals(&two, Some(&[10.0, 75.0, 99.0, 74.9]));
        assert_eq!(a.rework_turns, vec![1, 2]);
        assert_eq!(a.low_score_waste_turns, vec![2]); // 39 and 75 yes; 40 no; 74.9 no
        assert!(a.waste_index_known);
        assert_eq!(a.low_clarity_turns, vec![2, 4]);
        let none = advisor_signals(&two, None);
        assert!(!none.waste_index_known && none.low_score_waste_turns.is_empty());
        assert!(!advisor_signals(&two, Some(&[1.0])).waste_index_known); // mismatched length: no claim
    }
}
