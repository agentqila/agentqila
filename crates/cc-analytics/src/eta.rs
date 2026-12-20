//! Run ETA: how much longer will this run take, in *active* time, and how sure are we.
//!
//! Decisions (docs/superpowers/plans/2026-11-05-run-eta-and-incidents.md, Part 1):
//!
//! - The unit is a run measured in active time: the sum of the gaps between consecutive requests that are at most
//!   `max_gap_s` (300 s), plus the last request's latency. Longer gaps are a person thinking or a cache wait and
//!   count as zero ([`active_time`]).
//! - Groups, coarse to fine: all runs, `origin`, `origin/client`, `+agent_type`, `+name`. The finest group with at
//!   least `min_n` runs and `min_survivors` runs still longer than the elapsed time answers. The all-runs group is
//!   only ever a parent for shrinkage, so a main session with a thin `origin` group says "not enough history".
//! - The answer is the conditional empirical quantiles of the remaining time of the survivors (`D - elapsed`),
//!   blended toward the parent group with weight `w = survivors / (survivors + prior)`.
//! - A time-split calibration ([`calibrate`]) trains on the older runs and scores the newest ones: the share of
//!   checks whose true remaining time fell in the claimed 80% interval, per group. A group outside 75-85% shows no
//!   interval; the page prints the track record ("right N of M").
//! - States: `estimate`, `maybe_waiting` (180-300 s silent, countdown frozen), `waiting` / `waiting_on_subagent`
//!   (over 300 s silent, no countdown), `not_enough_history`, `inactive` (silent beyond the waiting window),
//!   `unavailable` (set by the caller when anything fails).
//!
//! Durations, counts and labels only. No content.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// The binding surface version the Python side checks at import (fails closed to "unavailable" otherwise).
pub const ETA_CONTRACT: u32 = 1;

/// Tunables. Every field has a default so a partial JSON object is fine.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct EtaConfig {
    /// Gaps up to this many seconds count as work (plan P1).
    pub max_gap_s: f64,
    /// Silence below this is `computing`; from here to `live_window_s` it is `maybe_waiting` (plan P7).
    pub maybe_waiting_s: f64,
    /// Silence above this is `waiting`. This is also the recent-activity window that defines "live".
    pub live_window_s: f64,
    /// Silence above this and the run is `inactive` (nothing is shown).
    pub waiting_window_s: f64,
    /// Minimum runs in a group.
    pub min_n: usize,
    /// Minimum runs in a group still longer than the elapsed time.
    pub min_survivors: usize,
    /// Prior strength of the shrinkage toward the parent group.
    pub prior: f64,
    /// Try these prior strengths on the time split and keep the best calibrated (empty = use `prior`).
    pub prior_candidates: Vec<f64>,
    /// Lower and upper quantile of the claimed interval (0.10 and 0.90 is an 80% interval).
    pub q_lo: f64,
    /// See `q_lo`.
    pub q_hi: f64,
    /// Share of the newest runs held out for scoring.
    pub holdout: f64,
    /// Elapsed active times (seconds) at which a held-out run is scored.
    pub check_grid_s: Vec<f64>,
    /// Fewest checks a group needs before its coverage counts as measured.
    pub cal_min_checks: usize,
    /// Accepted coverage band for an interval to be shown.
    pub cal_lo: f64,
    /// See `cal_lo`.
    pub cal_hi: f64,
    /// Runs whose last activity is this recent (seconds before `now`) are still going: left out of history.
    pub history_exclude_recent_s: f64,
}

impl Default for EtaConfig {
    fn default() -> Self {
        EtaConfig {
            max_gap_s: 300.0,
            maybe_waiting_s: 180.0,
            live_window_s: 300.0,
            waiting_window_s: 3600.0,
            min_n: 30,
            min_survivors: 20,
            prior: 20.0,
            prior_candidates: vec![10.0, 20.0, 40.0],
            q_lo: 0.10,
            q_hi: 0.90,
            holdout: 0.30,
            check_grid_s: vec![0.0, 30.0, 120.0, 600.0, 1800.0, 7200.0],
            cal_min_checks: 20,
            cal_lo: 0.75,
            cal_hi: 0.85,
            history_exclude_recent_s: 300.0,
        }
    }
}

/// One finished (or long idle) run of the history: group labels, start time, request times.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct HistRun {
    /// `cc_runs.origin` (human, subagent, unknown, ...).
    pub origin: String,
    /// `cc_runs.client`.
    pub client: String,
    /// `cc_runs.agent_type`.
    pub agent_type: String,
    /// `cc_runs.agent_name`.
    pub name: String,
    /// Run start, Unix seconds (orders the time split).
    pub started_at: f64,
    /// Request times, Unix seconds.
    pub ts: Vec<f64>,
    /// Latency of the last request, seconds.
    pub last_latency_s: f64,
}

/// One run that may still be going.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct LiveRun {
    /// Run id (echoed back).
    pub run_id: String,
    /// Parent run id, when it is a sub-agent.
    pub parent_run_id: String,
    /// `cc_runs.origin`.
    pub origin: String,
    /// `cc_runs.client`.
    pub client: String,
    /// `cc_runs.agent_type`.
    pub agent_type: String,
    /// `cc_runs.agent_name`.
    pub name: String,
    /// Run start, Unix seconds (used when there are no request times).
    pub started_at: f64,
    /// Request times, Unix seconds.
    pub ts: Vec<f64>,
    /// Latency of the last request, seconds.
    pub last_latency_s: f64,
}

fn clean(ts: &[f64]) -> Vec<f64> {
    let mut v: Vec<f64> = ts.iter().copied().filter(|x| x.is_finite()).collect();
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    v
}

/// Active time of a run: the gaps between consecutive request times that are at most `max_gap_s`, plus the last
/// request's latency (capped at one hour). Order of `ts` does not matter; a longer gap is idle and counts zero.
pub fn active_time(ts: &[f64], last_latency_s: f64, max_gap_s: f64) -> f64 {
    let v = clean(ts);
    let mut t = 0.0;
    for w in v.windows(2) {
        let d = w[1] - w[0];
        if d > 0.0 && d <= max_gap_s {
            t += d;
        }
    }
    if !v.is_empty() && last_latency_s.is_finite() && last_latency_s > 0.0 {
        t += last_latency_s.min(3600.0);
    }
    t
}

#[derive(Debug, Clone)]
struct Prepared {
    chain: Vec<(usize, String)>,
    started_at: f64,
    d: f64,
}

fn part(s: &str) -> &str {
    if s.is_empty() {
        "-"
    } else {
        s
    }
}

/// The group chain of a run, coarse to fine: (level, label). Level 0 is all runs.
fn chain_of(origin: &str, client: &str, agent_type: &str, name: &str) -> Vec<(usize, String)> {
    let mut c = vec![(0, "all runs".to_string())];
    let l1 = part(origin).to_string();
    let l2 = format!("{} / {}", l1, part(client));
    c.push((1, l1));
    c.push((2, l2.clone()));
    let mut l3 = l2;
    if !agent_type.is_empty() {
        l3 = format!("{} / {}", l3, agent_type);
        c.push((3, l3.clone()));
    }
    if !name.is_empty() {
        c.push((4, format!("{} / {}", l3, name)));
    }
    c
}

fn gkey(level: usize, label: &str) -> String {
    format!("{level}|{label}")
}

/// Linear-interpolated quantile (type 7) of the values `sorted[from..]` minus `e`.
fn q_tail(sorted: &[f64], from: usize, e: f64, q: f64) -> f64 {
    let t = &sorted[from..];
    let n = t.len();
    debug_assert!(n > 0);
    if n == 1 {
        return (t[0] - e).max(0.0);
    }
    let pos = q.clamp(0.0, 1.0) * (n - 1) as f64;
    let lo = pos.floor() as usize;
    let hi = (lo + 1).min(n - 1);
    let f = pos - lo as f64;
    ((t[lo] + (t[hi] - t[lo]) * f) - e).max(0.0)
}

#[derive(Debug, Clone, Default)]
struct Group {
    level: usize,
    label: String,
    durs: Vec<f64>, // sorted ascending
}

impl Group {
    fn survivors_from(&self, e: f64) -> usize {
        // index of the first duration strictly greater than e
        self.durs.partition_point(|&x| x <= e)
    }
}

/// Coverage of the claimed interval for one group on the held-out runs.
#[derive(Debug, Clone, Default, Serialize, PartialEq)]
pub struct CalEntry {
    /// Group label.
    pub label: String,
    /// Group level (0 all, 1 origin, 2 +client, 3 +agent_type, 4 +name).
    pub level: usize,
    /// Held-out checks that this group answered.
    pub checks: usize,
    /// Checks whose true remaining time was inside the interval.
    pub hits: usize,
    /// Checks where the run ended before the interval's low end (the estimate was too slow).
    pub below: usize,
    /// Checks where the run lasted past the interval's high end (the estimate was too fast).
    pub above: usize,
    /// `hits / checks` (0 when no checks).
    pub coverage: f64,
    /// Median interval width (p90 - p10) over the checks, seconds.
    pub median_width_s: f64,
    /// Median true remaining time over the checks, seconds.
    pub median_remaining_s: f64,
    /// Whether `coverage` lies in the accepted band with enough checks (the interval may be shown).
    pub calibrated: bool,
}

/// The time-split calibration result.
#[derive(Debug, Clone, Default, Serialize, PartialEq)]
pub struct Calibration {
    /// Runs in the training part.
    pub train_runs: usize,
    /// Runs in the held-out part.
    pub test_runs: usize,
    /// The prior strength used (the best of the candidates on this split).
    pub prior: f64,
    /// All held-out checks together.
    pub overall: CalEntry,
    /// One entry per group, by label key.
    pub groups: BTreeMap<String, CalEntry>,
    /// Checks that no group could answer (not enough history).
    pub skipped: usize,
    /// Overall coverage per candidate prior (prior -> coverage).
    pub prior_tried: Vec<(f64, f64)>,
}

/// The fitted model: sorted active durations per group and the calibration of each group.
#[derive(Debug, Clone)]
pub struct EtaModel {
    cfg: EtaConfig,
    groups: BTreeMap<String, Group>,
    /// Runs in the history.
    pub runs: usize,
    cal: Calibration,
}

/// Why a group could not answer.
#[derive(Debug, Clone, PartialEq)]
enum Miss {
    Few(usize),
    Past(usize),
}

struct Answer {
    key: String,
    label: String,
    level: usize,
    n: usize,
    survivors: usize,
    p10: f64,
    p50: f64,
    p90: f64,
}

fn prepare(hist: &[HistRun], cfg: &EtaConfig, now: Option<f64>) -> Vec<Prepared> {
    let mut v: Vec<Prepared> = Vec::new();
    for h in hist {
        let ts = clean(&h.ts);
        let Some(&last) = ts.last() else { continue };
        if let Some(now) = now {
            if now - last < cfg.history_exclude_recent_s {
                continue; // may still be running: its duration is not final
            }
        }
        let d = active_time(&ts, h.last_latency_s, cfg.max_gap_s);
        if d <= 0.0 {
            continue;
        }
        v.push(Prepared { chain: chain_of(&h.origin, &h.client, &h.agent_type, &h.name), started_at: h.started_at, d });
    }
    v
}

fn build_groups(rows: &[Prepared]) -> BTreeMap<String, Group> {
    let mut groups: BTreeMap<String, Group> = BTreeMap::new();
    for r in rows {
        for (level, label) in &r.chain {
            groups
                .entry(gkey(*level, label))
                .or_insert_with(|| Group { level: *level, label: label.clone(), durs: Vec::new() })
                .durs
                .push(r.d);
        }
    }
    for g in groups.values_mut() {
        g.durs.sort_by(|a, b| a.partial_cmp(b).unwrap());
    }
    groups
}

fn answer(
    groups: &BTreeMap<String, Group>,
    cfg: &EtaConfig,
    prior: f64,
    chain: &[(usize, String)],
    e: f64,
) -> Result<Answer, Miss> {
    // finest first; level 0 never answers on its own
    let ok = |g: &Group| g.durs.len() >= cfg.min_n && g.durs.len() - g.survivors_from(e) >= cfg.min_survivors;
    let mut best_n = 0usize;
    let mut any_few = false;
    let mut found: Option<(usize, &Group)> = None;
    for (idx, (level, label)) in chain.iter().enumerate().rev() {
        if *level == 0 {
            break;
        }
        let Some(g) = groups.get(&gkey(*level, label)) else { continue };
        best_n = best_n.max(g.durs.len());
        if g.durs.len() < cfg.min_n {
            any_few = true;
        }
        if ok(g) {
            found = Some((idx, g));
            break;
        }
    }
    let Some((idx, g)) = found else {
        return Err(if any_few || best_n < cfg.min_n { Miss::Few(best_n) } else { Miss::Past(best_n) });
    };
    let from = g.survivors_from(e);
    let surv = g.durs.len() - from;
    let mut q = [
        q_tail(&g.durs, from, e, cfg.q_lo),
        q_tail(&g.durs, from, e, 0.5),
        q_tail(&g.durs, from, e, cfg.q_hi),
    ];
    // nearest coarser group that can answer is the parent
    for (level, label) in chain[..idx].iter().rev() {
        let Some(p) = groups.get(&gkey(*level, label)) else { continue };
        if ok(p) {
            let pf = p.survivors_from(e);
            let w = surv as f64 / (surv as f64 + prior);
            let pq = [
                q_tail(&p.durs, pf, e, cfg.q_lo),
                q_tail(&p.durs, pf, e, 0.5),
                q_tail(&p.durs, pf, e, cfg.q_hi),
            ];
            for i in 0..3 {
                q[i] = w * q[i] + (1.0 - w) * pq[i];
            }
            break;
        }
    }
    Ok(Answer {
        key: gkey(g.level, &g.label),
        label: g.label.clone(),
        level: g.level,
        n: g.durs.len(),
        survivors: surv,
        p10: q[0],
        p50: q[1],
        p90: q[2],
    })
}

fn median(v: &mut [f64]) -> f64 {
    if v.is_empty() {
        return 0.0;
    }
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    v[v.len() / 2]
}

struct Acc {
    label: String,
    level: usize,
    checks: usize,
    hits: usize,
    below: usize,
    above: usize,
    widths: Vec<f64>,
    rem: Vec<f64>,
}

fn finish(a: Acc, cfg: &EtaConfig) -> CalEntry {
    let coverage = if a.checks == 0 { 0.0 } else { a.hits as f64 / a.checks as f64 };
    let mut w = a.widths;
    let mut r = a.rem;
    CalEntry {
        label: a.label,
        level: a.level,
        checks: a.checks,
        hits: a.hits,
        below: a.below,
        above: a.above,
        coverage,
        median_width_s: median(&mut w),
        median_remaining_s: median(&mut r),
        calibrated: a.checks >= cfg.cal_min_checks && coverage >= cfg.cal_lo && coverage <= cfg.cal_hi,
    }
}

fn score(rows: &[Prepared], cfg: &EtaConfig, prior: f64) -> Calibration {
    let mut sorted: Vec<&Prepared> = rows.iter().collect();
    sorted.sort_by(|a, b| a.started_at.partial_cmp(&b.started_at).unwrap());
    let split = ((sorted.len() as f64) * (1.0 - cfg.holdout)).floor() as usize;
    let train: Vec<Prepared> = sorted[..split].iter().map(|p| (*p).clone()).collect();
    let groups = build_groups(&train);
    let mut by: BTreeMap<String, Acc> = BTreeMap::new();
    let mut all = Acc { label: "all checked runs".into(), level: 0, checks: 0, hits: 0, below: 0, above: 0, widths: vec![], rem: vec![] };
    let mut skipped = 0usize;
    for r in &sorted[split..] {
        for &e in &cfg.check_grid_s {
            if r.d <= e {
                continue; // the run was already over: nobody asks at this point
            }
            match answer(&groups, cfg, prior, &r.chain, e) {
                Err(_) => skipped += 1,
                Ok(a) => {
                    let rem = r.d - e;
                    let hit = rem >= a.p10 && rem <= a.p90;
                    let acc = by.entry(a.key.clone()).or_insert_with(|| Acc {
                        label: a.label.clone(),
                        level: a.level,
                        checks: 0,
                        hits: 0,
                        below: 0,
                        above: 0,
                        widths: vec![],
                        rem: vec![],
                    });
                    for x in [acc, &mut all] {
                        x.checks += 1;
                        x.hits += hit as usize;
                        x.below += (rem < a.p10) as usize;
                        x.above += (rem > a.p90) as usize;
                        x.widths.push(a.p90 - a.p10);
                        x.rem.push(rem);
                    }
                }
            }
        }
    }
    Calibration {
        train_runs: split,
        test_runs: sorted.len() - split,
        prior,
        overall: finish(all, cfg),
        groups: by.into_iter().map(|(k, v)| (k, finish(v, cfg))).collect(),
        skipped,
        prior_tried: vec![],
    }
}

/// Train on the older runs, score the newest `holdout` share. Tries each prior candidate and keeps the one whose
/// overall coverage is closest to the claimed level (`q_hi - q_lo`).
pub fn calibrate(hist: &[HistRun], cfg: &EtaConfig) -> Calibration {
    calibrate_prepared(&prepare(hist, cfg, None), cfg)
}

fn calibrate_prepared(rows: &[Prepared], cfg: &EtaConfig) -> Calibration {
    let target = cfg.q_hi - cfg.q_lo;
    let cands: Vec<f64> = if cfg.prior_candidates.is_empty() { vec![cfg.prior] } else { cfg.prior_candidates.clone() };
    let mut best: Option<Calibration> = None;
    let mut tried = vec![];
    for p in cands {
        let c = score(rows, cfg, p);
        tried.push((p, c.overall.coverage));
        let better = match &best {
            None => true,
            Some(b) => (c.overall.coverage - target).abs() < (b.overall.coverage - target).abs(),
        };
        if better {
            best = Some(c);
        }
    }
    let mut c = best.unwrap_or_default();
    c.prior_tried = tried;
    c
}

/// Track record shown on the page: "right `right` of `of` times".
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct TrackRecord {
    /// Checks inside the interval.
    pub right: usize,
    /// Checks made.
    pub of: usize,
}

/// What the page shows for one run.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Estimate {
    /// Run id (echoed).
    pub run_id: String,
    /// What the run is doing, whatever the estimate: `computing`, `maybe_waiting`, `waiting`, `inactive`.
    pub activity: String,
    /// `estimate`, `maybe_waiting`, `waiting`, `waiting_on_subagent`, `not_enough_history`, `inactive`.
    pub state: String,
    /// Active time so far, seconds.
    pub elapsed_active_s: f64,
    /// Seconds since the last request.
    pub idle_s: f64,
    /// Time of the last request, Unix seconds (for "idle since").
    pub last_activity: f64,
    /// Remaining active time, 10th percentile (only when the interval is shown).
    pub p10_s: Option<f64>,
    /// Remaining active time, median.
    pub p50_s: Option<f64>,
    /// Remaining active time, 90th percentile (only when the interval is shown).
    pub p90_s: Option<f64>,
    /// Whether the interval may be shown (the group is calibrated).
    pub interval_shown: bool,
    /// Group label that answered (or that the run belongs to).
    pub group: Option<String>,
    /// Group level (1 origin ... 4 name).
    pub group_level: Option<usize>,
    /// Runs in that group.
    pub n: usize,
    /// Runs in that group still going at this elapsed time.
    pub survivors: usize,
    /// Minimum runs needed (shown with `n` when history is short).
    pub min_n: usize,
    /// `few_runs` or `past_history` when the state is `not_enough_history`.
    pub reason: Option<String>,
    /// `high`, `medium`, `low`.
    pub confidence: Option<String>,
    /// Right N of M on held-out runs.
    pub track_record: Option<TrackRecord>,
    /// Held-out coverage of the claimed interval for the group.
    pub coverage: Option<f64>,
    /// Longest median remaining time among this run's computing sub-agents (parents only).
    pub longest_child_s: Option<f64>,
}

impl Estimate {
    fn blank(run: &LiveRun, state: &str, elapsed: f64, idle: f64, last: f64, min_n: usize) -> Estimate {
        Estimate {
            run_id: run.run_id.clone(),
            state: state.into(),
            activity: String::new(),
            elapsed_active_s: elapsed,
            idle_s: idle,
            last_activity: last,
            p10_s: None,
            p50_s: None,
            p90_s: None,
            interval_shown: false,
            group: None,
            group_level: None,
            n: 0,
            survivors: 0,
            min_n,
            reason: None,
            confidence: None,
            track_record: None,
            coverage: None,
            longest_child_s: None,
        }
    }
}

impl EtaModel {
    /// Fit on the history and calibrate. `now` (Unix seconds) leaves out runs that may still be going.
    pub fn build(hist: &[HistRun], cfg: &EtaConfig, now: f64) -> EtaModel {
        let rows = prepare(hist, cfg, Some(now));
        let cal = calibrate_prepared(&rows, cfg);
        let mut cfg = cfg.clone();
        if cal.prior > 0.0 {
            cfg.prior = cal.prior;
        }
        EtaModel { groups: build_groups(&rows), runs: rows.len(), cal, cfg }
    }

    /// The calibration (coverage per group) computed when the model was built.
    pub fn calibration(&self) -> &Calibration {
        &self.cal
    }

    /// The configuration in force (the prior is the calibrated one).
    pub fn config(&self) -> &EtaConfig {
        &self.cfg
    }

    /// One run's estimate at `now` (Unix seconds). Does not know about sub-agents; see [`EtaModel::estimate_batch`].
    pub fn estimate(&self, run: &LiveRun, now: f64) -> Estimate {
        self.estimate_inner(run, now, false)
    }

    fn estimate_inner(&self, run: &LiveRun, now: f64, children_computing: bool) -> Estimate {
        let mut out = self.estimate_core(run, now, children_computing);
        let cfg = &self.cfg;
        out.activity = if out.idle_s > cfg.waiting_window_s {
            "inactive"
        } else if out.idle_s > cfg.live_window_s {
            "waiting"
        } else if out.idle_s > cfg.maybe_waiting_s {
            "maybe_waiting"
        } else {
            "computing"
        }
        .into();
        out
    }

    fn estimate_core(&self, run: &LiveRun, now: f64, children_computing: bool) -> Estimate {
        let cfg = &self.cfg;
        let ts = clean(&run.ts);
        let last = ts.last().copied().unwrap_or(run.started_at);
        let idle = (now - last).max(0.0);
        let base = active_time(&ts, run.last_latency_s, cfg.max_gap_s);
        if idle > cfg.waiting_window_s {
            return Estimate::blank(run, "inactive", base, idle, last, cfg.min_n);
        }
        if idle > cfg.live_window_s {
            let s = if children_computing { "waiting_on_subagent" } else { "waiting" };
            return Estimate::blank(run, s, base, idle, last, cfg.min_n);
        }
        let (state, e) = if idle > cfg.maybe_waiting_s {
            (if children_computing { "waiting_on_subagent" } else { "maybe_waiting" }, base)
        } else {
            ("estimate", base + idle)
        };
        if state == "waiting_on_subagent" {
            return Estimate::blank(run, state, base, idle, last, cfg.min_n);
        }
        let chain = chain_of(&run.origin, &run.client, &run.agent_type, &run.name);
        let mut out = Estimate::blank(run, state, e, idle, last, cfg.min_n);
        match answer(&self.groups, cfg, cfg.prior, &chain, e) {
            Err(m) => {
                out.state = "not_enough_history".into();
                match m {
                    Miss::Few(n) => {
                        out.n = n;
                        out.reason = Some("few_runs".into());
                    }
                    Miss::Past(n) => {
                        out.n = n;
                        out.reason = Some("past_history".into());
                    }
                }
            }
            Ok(a) => {
                out.group = Some(a.label.clone());
                out.group_level = Some(a.level);
                out.n = a.n;
                out.survivors = a.survivors;
                out.p50_s = Some(a.p50);
                let cal = self.cal.groups.get(&a.key);
                if let Some(c) = cal {
                    out.track_record = Some(TrackRecord { right: c.hits, of: c.checks });
                    out.coverage = Some(c.coverage);
                }
                if cal.is_some_and(|c| c.calibrated) {
                    out.interval_shown = true;
                    out.p10_s = Some(a.p10);
                    out.p90_s = Some(a.p90);
                    out.confidence = Some(if a.n >= 100 { "high" } else { "medium" }.into());
                } else {
                    out.confidence = Some("low".into());
                }
            }
        }
        out
    }

    /// Estimates for a set of runs. A parent that is silent while a sub-agent in the set is computing is
    /// `waiting_on_subagent`; a parent also gets `longest_child_s`, the longest median remaining of its computing
    /// children.
    pub fn estimate_batch(&self, runs: &[LiveRun], now: f64) -> Vec<Estimate> {
        let cfg = &self.cfg;
        let mut computing_children: BTreeMap<&str, Vec<usize>> = BTreeMap::new();
        for (i, r) in runs.iter().enumerate() {
            if r.parent_run_id.is_empty() {
                continue;
            }
            let last = clean(&r.ts).last().copied().unwrap_or(r.started_at);
            if (now - last).max(0.0) <= cfg.live_window_s {
                computing_children.entry(r.parent_run_id.as_str()).or_default().push(i);
            }
        }
        let mut out: Vec<Estimate> = runs
            .iter()
            .map(|r| self.estimate_inner(r, now, computing_children.contains_key(r.run_id.as_str())))
            .collect();
        for (i, r) in runs.iter().enumerate() {
            if let Some(kids) = computing_children.get(r.run_id.as_str()) {
                let m = kids.iter().filter_map(|&k| out[k].p50_s).fold(None, |a: Option<f64>, x| Some(a.map_or(x, |y| y.max(x))));
                out[i].longest_child_s = m;
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // deterministic generator: no external crates
    struct Lcg(u64);
    impl Lcg {
        fn next(&mut self) -> f64 {
            self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            ((self.0 >> 11) as f64) / ((1u64 << 53) as f64)
        }
        fn normal(&mut self) -> f64 {
            let (a, b) = (self.next().max(1e-12), self.next());
            (-2.0 * a.ln()).sqrt() * (2.0 * std::f64::consts::PI * b).cos()
        }
        fn lognormal(&mut self, mu: f64, sigma: f64) -> f64 {
            (mu + sigma * self.normal()).exp()
        }
    }

    /// A run whose active duration is `d`: requests every 10 s, the last latency 2 s.
    fn run_of(origin: &str, client: &str, agent: &str, start: f64, d: f64) -> HistRun {
        let n = ((d - 2.0).max(0.0) / 10.0).floor() as usize;
        let mut ts: Vec<f64> = (0..=n).map(|i| start + i as f64 * 10.0).collect();
        if ts.is_empty() {
            ts.push(start);
        }
        HistRun {
            origin: origin.into(),
            client: client.into(),
            agent_type: agent.into(),
            name: String::new(),
            started_at: start,
            ts,
            last_latency_s: 2.0,
        }
    }

    fn gen(rng: &mut Lcg, n: usize, origin: &str, mu: f64, sigma: f64, t0: f64) -> Vec<HistRun> {
        (0..n)
            .map(|i| {
                let d = rng.lognormal(mu, sigma).clamp(15.0, 50_000.0);
                run_of(origin, "claude_code", "general-purpose", t0 + i as f64 * 600.0, d)
            })
            .collect()
    }

    #[test]
    fn idle_gap_is_excluded_and_last_latency_added() {
        // gaps 10, 20, 900 (idle), 30 ; last latency 5
        let ts = [0.0, 10.0, 30.0, 930.0, 960.0];
        assert_eq!(active_time(&ts, 5.0, 300.0), 10.0 + 20.0 + 30.0 + 5.0);
        // exactly at the threshold counts as work
        assert_eq!(active_time(&[0.0, 300.0], 0.0, 300.0), 300.0);
        assert_eq!(active_time(&[0.0, 300.5], 0.0, 300.0), 0.0);
        assert_eq!(active_time(&[], 5.0, 300.0), 0.0);
        assert_eq!(active_time(&[f64::NAN, 1.0], 2.0, 300.0), 2.0);
    }

    #[test]
    fn active_time_properties() {
        let mut rng = Lcg(7);
        for _ in 0..300 {
            let n = (rng.next() * 30.0) as usize + 1;
            let mut t = 0.0;
            let mut ts = vec![];
            for _ in 0..n {
                t += rng.lognormal(2.5, 1.5);
                ts.push(t);
            }
            let lat = rng.next() * 20.0;
            let a = active_time(&ts, lat, 300.0);
            // never more than the wall span plus the last latency
            assert!(a <= (ts[n - 1] - ts[0]) + lat + 1e-9);
            assert!(a >= 0.0);
            // order does not matter
            let mut rev = ts.clone();
            rev.reverse();
            assert!((active_time(&rev, lat, 300.0) - a).abs() < 1e-9);
            // adding a later request never lowers it
            let mut more = ts.clone();
            more.push(ts[n - 1] + rng.next() * 100.0);
            assert!(active_time(&more, lat, 300.0) >= a - 1e-9);
            // a bigger threshold never lowers it
            assert!(active_time(&ts, lat, 600.0) >= a - 1e-9);
        }
    }

    #[test]
    fn quantile_matches_known_values() {
        let v: Vec<f64> = (1..=101).map(|x| x as f64).collect();
        assert_eq!(q_tail(&v, 0, 0.0, 0.5), 51.0);
        assert!((q_tail(&v, 0, 0.0, 0.1) - 11.0).abs() < 1e-9);
        // conditioning: values above 50 minus 50
        let from = v.partition_point(|&x| x <= 50.0);
        assert_eq!(q_tail(&v, from, 50.0, 0.0), 1.0);
        assert_eq!(q_tail(&v, from, 50.0, 1.0), 51.0);
    }

    #[test]
    fn recovers_known_quantiles_of_a_synthetic_group() {
        // uniform durations 100..=1100 s, 1001 runs: remaining at e=0 has p50 about 600
        let hist: Vec<HistRun> =
            (0..1001).map(|i| run_of("subagent", "claude_code", "general-purpose", i as f64 * 1000.0, 100.0 + i as f64)).collect();
        let cfg = EtaConfig { prior_candidates: vec![], ..EtaConfig::default() };
        let m = EtaModel::build(&hist, &cfg, 1e9);
        let live = LiveRun {
            run_id: "r".into(),
            origin: "subagent".into(),
            client: "claude_code".into(),
            agent_type: "general-purpose".into(),
            ts: vec![1e9 - 5.0],
            last_latency_s: 0.0,
            started_at: 1e9 - 5.0,
            ..Default::default()
        };
        let e = m.estimate(&live, 1e9);
        assert_eq!(e.state, "estimate");
        let p50 = e.p50_s.unwrap();
        // elapsed 5 s: survivors are everything above 5 s, remaining median about 600 - 5
        assert!((p50 - 595.0).abs() < 15.0, "p50 {p50}");
        assert_eq!(e.group.as_deref(), Some("subagent / claude_code / general-purpose"));
    }

    #[test]
    fn conditional_on_elapsed_not_typical() {
        // durations: 400 runs of 60 s and 100 runs of 6000 s. A run already at 1000 s can only be a long one.
        let mut hist: Vec<HistRun> = (0..400).map(|i| run_of("subagent", "c", "", i as f64 * 100.0, 60.0)).collect();
        hist.extend((0..100).map(|i| run_of("subagent", "c", "", 50000.0 + i as f64 * 100.0, 6000.0)));
        let cfg = EtaConfig { prior_candidates: vec![], ..EtaConfig::default() };
        let m = EtaModel::build(&hist, &cfg, 1e9);
        let mk = |el: f64| LiveRun {
            run_id: "r".into(),
            origin: "subagent".into(),
            client: "c".into(),
            ts: (0..=(el / 10.0) as usize).map(|i| 1e9 - el + i as f64 * 10.0).collect(),
            last_latency_s: 0.0,
            started_at: 1e9 - el,
            ..Default::default()
        };
        let late = m.estimate(&mk(1000.0), 1e9 + 0.0);
        let p50 = late.p50_s.unwrap();
        assert!(p50 > 4000.0 && p50 < 6100.0, "late p50 {p50}");
        assert_eq!(late.survivors, 100);
    }

    #[test]
    fn survivor_fallback_goes_to_parent_then_to_not_enough() {
        let mut rng = Lcg(3);
        // fine group: 40 runs (short, all under 100 s); parent origin group: 40 fine + 200 long runs
        let mut hist: Vec<HistRun> = (0..40).map(|i| run_of("subagent", "c", "fine", i as f64, 30.0 + rng.next() * 60.0)).collect();
        hist.extend((0..200).map(|i| run_of("subagent", "c", "other", 1000.0 + i as f64, 500.0 + rng.next() * 1000.0)));
        let cfg = EtaConfig { prior_candidates: vec![], ..EtaConfig::default() };
        let m = EtaModel::build(&hist, &cfg, 1e9);
        let mk = |el: f64| LiveRun {
            run_id: "r".into(),
            origin: "subagent".into(),
            client: "c".into(),
            agent_type: "fine".into(),
            ts: (0..=(el / 10.0) as usize).map(|i| 1e9 - el + i as f64 * 10.0).collect(),
            started_at: 1e9 - el,
            ..Default::default()
        };
        // at 20 s the fine group has all 40 survivors: it answers
        assert_eq!(m.estimate(&mk(20.0), 1e9).group.as_deref(), Some("subagent / c / fine"));
        // at 200 s the fine group has no survivors: the client level answers
        let e = m.estimate(&mk(200.0), 1e9);
        assert_eq!(e.group.as_deref(), Some("subagent / c"));
        // at 100000 s nobody has survivors
        let e = m.estimate(&mk(100_000.0), 1e9);
        assert_eq!(e.state, "not_enough_history");
        assert_eq!(e.reason.as_deref(), Some("past_history"));
    }

    fn live_at(origin: &str, last_ago: f64, now: f64) -> LiveRun {
        LiveRun {
            run_id: "r".into(),
            origin: origin.into(),
            client: "claude_code".into(),
            agent_type: "general-purpose".into(),
            ts: vec![now - last_ago - 60.0, now - last_ago - 30.0, now - last_ago],
            started_at: now - last_ago - 60.0,
            ..Default::default()
        }
    }

    fn big_model(now: f64) -> EtaModel {
        let mut rng = Lcg(11);
        let mut hist = gen(&mut rng, 600, "subagent", 5.0, 1.2, 0.0);
        // a handful of human main sessions: too few
        hist.extend(gen(&mut rng, 6, "human", 9.0, 1.0, 0.0));
        EtaModel::build(&hist, &EtaConfig::default(), now)
    }

    #[test]
    fn states_follow_the_silence() {
        let now = 1e8;
        let m = big_model(now);
        assert_eq!(m.estimate(&live_at("subagent", 10.0, now), now).state, "estimate");
        assert_eq!(m.estimate(&live_at("subagent", 179.0, now), now).state, "estimate");
        let mw = m.estimate(&live_at("subagent", 200.0, now), now);
        assert_eq!(mw.state, "maybe_waiting");
        assert!(mw.p50_s.is_some(), "frozen countdown still has a figure");
        let w = m.estimate(&live_at("subagent", 301.0, now), now);
        assert_eq!(w.state, "waiting");
        assert!(w.p50_s.is_none() && w.p10_s.is_none() && w.p90_s.is_none());
        assert_eq!(w.last_activity, now - 301.0);
        assert_eq!(m.estimate(&live_at("subagent", 4000.0, now), now).state, "inactive");
    }

    #[test]
    fn countdown_is_frozen_while_maybe_waiting() {
        let now = 1e8;
        let m = big_model(now);
        let a = m.estimate(&live_at("subagent", 190.0, now), now);
        let b = m.estimate(&live_at("subagent", 280.0, now + 90.0), now + 90.0);
        // same run, 90 s later, still silent: identical figures
        assert_eq!(a.state, "maybe_waiting");
        assert_eq!(b.state, "maybe_waiting");
        assert_eq!(a.p50_s, b.p50_s);
        assert_eq!(a.elapsed_active_s, b.elapsed_active_s);
    }

    #[test]
    fn no_countdown_across_a_gap_above_the_threshold() {
        let now = 1e8;
        let m = big_model(now);
        for ago in [301.0, 400.0, 1000.0, 3000.0] {
            let e = m.estimate(&live_at("subagent", ago, now), now);
            assert!(e.p50_s.is_none(), "silence {ago}");
        }
    }

    #[test]
    fn main_sessions_and_empty_history_show_not_enough() {
        let now = 1e8;
        let m = big_model(now);
        let e = m.estimate(&live_at("human", 10.0, now), now);
        assert_eq!(e.state, "not_enough_history");
        assert_eq!(e.reason.as_deref(), Some("few_runs"));
        assert_eq!(e.n, 6);
        assert!(e.p50_s.is_none());
        // a fresh database: zero estimates, whatever the run
        let empty = EtaModel::build(&[], &EtaConfig::default(), now);
        for o in ["subagent", "human", "unknown"] {
            assert_eq!(empty.estimate(&live_at(o, 10.0, now), now).state, "not_enough_history");
        }
    }

    #[test]
    fn parent_waits_on_a_computing_child() {
        let now = 1e8;
        let m = big_model(now);
        let mut parent = live_at("subagent", 600.0, now);
        parent.run_id = "p".into();
        let mut child = live_at("subagent", 20.0, now);
        child.run_id = "c".into();
        child.parent_run_id = "p".into();
        let out = m.estimate_batch(&[parent.clone(), child.clone()], now);
        assert_eq!(out[0].state, "waiting_on_subagent");
        assert_eq!(out[0].longest_child_s, out[1].p50_s);
        assert!(out[0].longest_child_s.is_some());
        // child idle too: the parent is plainly waiting
        let mut idle_child = child;
        idle_child.ts = vec![now - 900.0];
        let out = m.estimate_batch(&[parent, idle_child], now);
        assert_eq!(out[0].state, "waiting");
    }

    #[test]
    fn recent_runs_are_left_out_of_history() {
        let now = 1e6;
        let mut rng = Lcg(5);
        let mut hist = gen(&mut rng, 100, "subagent", 5.0, 1.0, 0.0);
        // 100 more that ended 10 s ago: they may still be going
        for h in gen(&mut rng, 100, "subagent", 5.0, 1.0, 0.0) {
            let shift = now - 10.0 - h.ts.last().copied().unwrap();
            hist.push(HistRun { ts: h.ts.iter().map(|t| t + shift).collect(), ..h });
        }
        let m = EtaModel::build(&hist, &EtaConfig::default(), now);
        assert_eq!(m.runs, 100);
    }

    #[test]
    fn quantiles_are_ordered_and_non_negative() {
        let mut rng = Lcg(21);
        let hist = gen(&mut rng, 400, "subagent", 5.5, 1.5, 0.0);
        let cfg = EtaConfig::default();
        let m = EtaModel::build(&hist, &cfg, 1e9);
        let rows = prepare(&hist, &cfg, Some(1e9));
        let groups = build_groups(&rows);
        let chain = chain_of("subagent", "claude_code", "general-purpose", "");
        for _ in 0..300 {
            let el = rng.lognormal(4.0, 1.5);
            if let Ok(a) = answer(&groups, &cfg, m.cfg.prior, &chain, el) {
                assert!(a.p10 >= 0.0 && a.p10 <= a.p50 + 1e-9 && a.p50 <= a.p90 + 1e-9, "{} {} {}", a.p10, a.p50, a.p90);
            }
        }
    }

    #[test]
    fn calibration_covers_about_eighty_percent_on_a_heavy_tailed_set() {
        let mut rng = Lcg(99);
        // two sub-agent kinds with different scales and a heavy tail, interleaved in time
        let mut hist = vec![];
        for i in 0..1500 {
            let (agent, mu) = if rng.next() < 0.6 { ("general-purpose", 5.0) } else { ("Explore", 4.2) };
            let d = rng.lognormal(mu, 1.6).clamp(15.0, 80_000.0);
            hist.push(run_of("subagent", "claude_code", agent, i as f64 * 600.0, d));
        }
        let c = calibrate(&hist, &EtaConfig::default());
        assert_eq!(c.train_runs, 1050);
        assert_eq!(c.test_runs, 450);
        assert!(c.overall.checks > 500, "checks {}", c.overall.checks);
        assert!(c.overall.coverage > 0.75 && c.overall.coverage < 0.85, "overall {}", c.overall.coverage);
        for (k, g) in &c.groups {
            if g.checks >= 100 {
                assert!(g.coverage > 0.70 && g.coverage < 0.90, "{k}: {}", g.coverage);
            }
        }
        assert_eq!(c.prior_tried.len(), 3);
    }

    #[test]
    fn a_group_outside_the_band_shows_no_interval() {
        // train period: runs are short; later runs are 10x longer, so the old quantiles miss badly
        let mut rng = Lcg(5);
        let mut hist = vec![];
        for i in 0..800 {
            hist.push(run_of("subagent", "c", "", i as f64, rng.lognormal(4.0, 0.4)));
        }
        for i in 800..1200 {
            hist.push(run_of("subagent", "c", "", i as f64, rng.lognormal(6.5, 0.4)));
        }
        let now = 1e9;
        let m = EtaModel::build(&hist, &EtaConfig::default(), now);
        let g = m.calibration().groups.values().find(|g| g.level == 2).unwrap();
        assert!(!g.calibrated, "coverage {}", g.coverage);
        let live = LiveRun {
            run_id: "r".into(),
            origin: "subagent".into(),
            client: "c".into(),
            ts: vec![now - 30.0, now - 5.0],
            started_at: now - 30.0,
            ..Default::default()
        };
        let e = m.estimate(&live, now);
        assert_eq!(e.state, "estimate");
        assert!(!e.interval_shown && e.p10_s.is_none() && e.p90_s.is_none());
        assert_eq!(e.confidence.as_deref(), Some("low"));
        assert!(e.track_record.is_some());
    }
}
