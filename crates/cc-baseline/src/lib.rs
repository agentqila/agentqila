//! Robust anomaly detector (plan 2026-11-05, Part 2, D1-D3). Pure functions over a series of time buckets; no I/O,
//! no clock, no randomness: the same history and parameters give the same anomalies.
//!
//! Rule for one bucket `i` (a "hit"): the bucket has at least `min_count` observations, the trailing `window` buckets
//! before it (quiet buckets skipped, not zero) hold at least `min_history` usable points, its robust z-score
//! `(x - median) / max(1.4826 * MAD, min_scale)` (on `ln(x + log_offset)` when `log_scale`) is above `sensitivity`
//! (or below minus it when `direction` allows), it moves at least `floor_abs` from the baseline median and, for an
//! upward move, reaches `floor_value`. In `Quantile` mode the z rule is replaced by "above the `q` quantile of the
//! window". An anomaly is raised when `consecutive` hits are adjacent; one anomaly per episode (a quiet bucket
//! neither extends nor breaks an episode).

pub mod expectations;
pub mod ladder;
pub mod lifecycle;

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Contract version of the JSON shapes below; the binding reports it so a stale core fails closed.
pub const CONTRACT: u32 = 1;
/// Contract version that adds the incident lifecycle (`lifecycle`, `json::lifecycle_json`, `json::trailing_json`).
pub const CONTRACT_LIFECYCLE: u32 = 2;
/// Contract version that adds expectations (`expectations`, `expectations::json::expectations_json`) and the owner and
/// escalation rules of the lifecycle (`lifecycle` ops `assign`, `escalate`, `escalation_hours`).
pub const CONTRACT_EXPECTATIONS: u32 = 3;
const MAD_TO_SIGMA: f64 = 1.4826;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Direction {
    Up,
    Down,
    Both,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Mode {
    Robust,
    Quantile { q: f64 },
}

/// One time bucket. `t` is the bucket start (epoch seconds), `count` the observations behind `value`.
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub struct Bucket {
    pub t: i64,
    pub value: f64,
    pub count: f64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Params {
    pub mode: Mode,
    pub sensitivity: f64,
    pub window: usize,
    pub min_history: usize,
    pub consecutive: usize,
    pub min_count: f64,
    pub floor_abs: f64,
    pub floor_value: f64,
    pub log_scale: bool,
    pub log_offset: f64,
    pub min_scale: f64,
    pub direction: Direction,
    /// Width of one bucket in seconds; sets `window_end` of an anomaly. 0 = per event.
    pub grain_secs: i64,
}

impl Default for Params {
    fn default() -> Self {
        Params {
            mode: Mode::Robust,
            sensitivity: 4.0,
            window: 14,
            min_history: 7,
            consecutive: 1,
            min_count: 0.0,
            floor_abs: 0.0,
            floor_value: 0.0,
            log_scale: false,
            log_offset: 1.0,
            min_scale: 0.0,
            direction: Direction::Up,
            grain_secs: 86_400,
        }
    }
}

/// Sensitivity presets of the UI: Low 5, Normal 4, High 3.
pub fn sensitivity_preset(name: &str) -> Option<f64> {
    match name {
        "low" => Some(5.0),
        "normal" => Some(4.0),
        "high" => Some(3.0),
        _ => None,
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Anomaly {
    pub series: String,
    pub scope: String,
    /// Start of the first bucket of the episode.
    pub window_start: i64,
    /// End of the bucket that completed the consecutive rule.
    pub window_end: i64,
    /// Value of the bucket that raised it.
    pub observed: f64,
    /// Baseline median (original scale).
    pub baseline: f64,
    pub robust_z: f64,
    /// Median absolute deviation of the baseline window (original scale); 0 for old rows.
    #[serde(default)]
    pub mad: f64,
    /// Index of the raising bucket in the (time-sorted) history passed in.
    pub index: usize,
}

/// One entry of the series catalogue: data, not code.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct SeriesSpec {
    pub id: &'static str,
    pub title: &'static str,
    pub unit: &'static str,
    pub params: Params,
}

/// The default series (plan table (b)). Windows and minimums are in buckets of the series' grain.
pub fn catalogue() -> Vec<SeriesSpec> {
    let hour = 3_600;
    let day = 86_400;
    let base = Params::default();
    vec![
        SeriesSpec {
            id: "cost_per_run",
            title: "Cost per run",
            unit: "usd",
            params: Params {
                window: 200,
                min_history: 30,
                log_scale: true,
                log_offset: 0.01,
                min_scale: 0.1,
                floor_value: 1.0,
                grain_secs: 0,
                ..base.clone()
            },
        },
        SeriesSpec {
            id: "tokens_per_request",
            title: "Tokens per request",
            unit: "tokens",
            params: Params {
                window: 14 * 24,
                min_history: 7 * 24,
                min_count: 5.0,
                log_scale: true,
                log_offset: 1.0,
                min_scale: 0.1,
                grain_secs: hour,
                ..base.clone()
            },
        },
        SeriesSpec {
            id: "latency_ms",
            title: "Latency (mean)",
            unit: "ms",
            params: Params {
                window: 14 * 24,
                min_history: 7 * 24,
                min_count: 5.0,
                consecutive: 3,
                log_scale: true,
                log_offset: 1.0,
                min_scale: 0.1,
                grain_secs: hour,
                ..base.clone()
            },
        },
        SeriesSpec {
            id: "cache_miss_rate",
            title: "Cache-miss rate",
            unit: "fraction",
            params: Params {
                window: 14 * 24,
                min_history: 7 * 24,
                min_count: 5.0,
                consecutive: 2,
                floor_abs: 0.10,
                min_scale: 0.02,
                grain_secs: hour,
                ..base.clone()
            },
        },
        SeriesSpec {
            id: "compression_ratio",
            title: "Compression ratio",
            unit: "fraction",
            params: Params {
                window: 14,
                min_history: 7,
                min_scale: 0.02,
                direction: Direction::Both,
                grain_secs: day,
                ..base.clone()
            },
        },
        SeriesSpec {
            id: "guard_blocks",
            title: "Guard blocks",
            unit: "count",
            params: Params {
                mode: Mode::Quantile { q: 0.99 },
                window: 14 * 24,
                min_history: 7 * 24,
                floor_value: 5.0,
                grain_secs: hour,
                ..base.clone()
            },
        },
        SeriesSpec {
            id: "tool_error_rate",
            title: "Tool error rate",
            unit: "fraction",
            params: Params {
                window: 14 * 24,
                min_history: 7 * 24,
                min_count: 10.0,
                consecutive: 2,
                min_scale: 0.02,
                grain_secs: hour,
                ..base
            },
        },
    ]
}

pub fn spec(id: &str) -> Option<SeriesSpec> {
    catalogue().into_iter().find(|s| s.id == id)
}

fn median_sorted(v: &[f64]) -> f64 {
    let n = v.len();
    if n % 2 == 1 {
        v[n / 2]
    } else {
        (v[n / 2 - 1] + v[n / 2]) / 2.0
    }
}

fn quantile_sorted(v: &[f64], q: f64) -> f64 {
    // Nearest rank, upper: a value must beat this to be "above the quantile".
    let idx = ((q.clamp(0.0, 1.0) * v.len() as f64).ceil() as usize).clamp(1, v.len()) - 1;
    v[idx]
}

fn transform(p: &Params, x: f64) -> f64 {
    if p.log_scale {
        (x.max(0.0) + p.log_offset.max(1e-12)).ln()
    } else {
        x
    }
}

struct Baseline {
    median_t: f64,
    scale: f64,
    median_raw: f64,
    mad_raw: f64,
    quantile_raw: f64,
}

fn baseline(p: &Params, hist: &[&Bucket]) -> Baseline {
    let mut t: Vec<f64> = hist.iter().map(|b| transform(p, b.value)).collect();
    t.sort_by(|a, b| a.total_cmp(b));
    let med = median_sorted(&t);
    let mut dev: Vec<f64> = t.iter().map(|x| (x - med).abs()).collect();
    dev.sort_by(|a, b| a.total_cmp(b));
    let mad = median_sorted(&dev);
    let mut raw: Vec<f64> = hist.iter().map(|b| b.value).collect();
    raw.sort_by(|a, b| a.total_cmp(b));
    let med_raw = median_sorted(&raw);
    let mut rdev: Vec<f64> = raw.iter().map(|x| (x - med_raw).abs()).collect();
    rdev.sort_by(|a, b| a.total_cmp(b));
    let q = match p.mode {
        Mode::Quantile { q } => q,
        Mode::Robust => 0.5,
    };
    Baseline {
        median_t: med,
        scale: (MAD_TO_SIGMA * mad).max(p.min_scale).max(1e-12),
        median_raw: med_raw,
        mad_raw: median_sorted(&rdev),
        quantile_raw: quantile_sorted(&raw, q),
    }
}

/// Outcome of judging one bucket against its trailing window.
struct Eval {
    hit: bool,
    z: f64,
    base: Baseline,
}

fn is_quiet(params: &Params, b: &Bucket) -> bool {
    !b.value.is_finite() || !b.count.is_finite() || b.count < params.min_count
}

/// Judge bucket `i` of the sorted history `h`; `None` when it is quiet or the window has too little history.
fn evaluate(h: &[Bucket], i: usize, params: &Params) -> Option<Eval> {
    let min_hist = params.min_history.max(3);
    let cap = params.window.max(min_hist);
    let b = h[i];
    if is_quiet(params, &b) {
        return None;
    }
    let mut win: Vec<&Bucket> = Vec::with_capacity(cap);
    let mut j = i;
    while j > 0 && win.len() < cap {
        j -= 1;
        if !is_quiet(params, &h[j]) {
            win.push(&h[j]);
        }
    }
    if win.len() < min_hist {
        return None;
    }
    let base = baseline(params, &win);
    let z = (transform(params, b.value) - base.median_t) / base.scale;
    let diff = b.value - base.median_raw;
    let up = diff > 0.0 && b.value >= params.floor_value;
    let down = diff < 0.0;
    let dir_ok = match params.direction {
        Direction::Up => up,
        Direction::Down => down,
        Direction::Both => up || down,
    };
    let stat = match params.mode {
        Mode::Robust => match params.direction {
            Direction::Up => z > params.sensitivity,
            Direction::Down => -z > params.sensitivity,
            Direction::Both => z.abs() > params.sensitivity,
        },
        Mode::Quantile { .. } => b.value > base.quantile_raw,
    };
    Some(Eval { hit: dir_ok && stat && diff.abs() >= params.floor_abs, z, base })
}

fn sorted(history: &[Bucket]) -> Vec<Bucket> {
    let mut h: Vec<Bucket> = history.to_vec();
    h.sort_by_key(|b| b.t);
    h
}

/// The anomalies `params` would have raised over `history` (sorted by `t` first, stable). Non-finite values and
/// buckets under `min_count` are quiet: skipped, never zero.
pub fn replay(series: &str, scope: &str, history: &[Bucket], params: &Params) -> Vec<Anomaly> {
    let h = sorted(history);
    let consecutive = params.consecutive.max(1);
    let mut out = Vec::new();
    let mut run = 0usize;
    let mut run_start = 0i64;
    let mut raised = false;
    for i in 0..h.len() {
        let b = h[i];
        if is_quiet(params, &b) {
            continue;
        }
        let Some(ev) = evaluate(&h, i, params) else {
            run = 0;
            raised = false;
            continue;
        };
        if ev.hit {
            if run == 0 {
                run_start = b.t;
                raised = false;
            }
            run += 1;
            if run >= consecutive && !raised {
                raised = true;
                out.push(Anomaly {
                    series: series.to_string(),
                    scope: scope.to_string(),
                    window_start: run_start,
                    window_end: b.t + params.grain_secs,
                    observed: b.value,
                    baseline: ev.base.median_raw,
                    robust_z: ev.z,
                    mad: ev.base.mad_raw,
                    index: i,
                });
            }
        } else {
            run = 0;
            raised = false;
        }
    }
    out
}

/// How many judged buckets at the end of `history` (starting at or after `since`) are inside the baseline, counted
/// back from the newest until the first hit. Quiet buckets and buckets with too little history are skipped (neither
/// counted nor breaking the count). This is the auto-resolve input.
pub fn trailing_in_baseline(history: &[Bucket], params: &Params, since: i64) -> usize {
    let h = sorted(history);
    let mut n = 0usize;
    for i in (0..h.len()).rev() {
        if h[i].t < since {
            break;
        }
        match evaluate(&h, i, params) {
            Some(ev) if ev.hit => break,
            Some(_) => n += 1,
            None => {}
        }
    }
    n
}

/// Incident signature (plan (c)): one incident per series and scope. The 6 h proximity is `group`'s job.
pub fn signature(series: &str, scope: &str) -> String {
    format!("{series}|{scope}")
}

/// Signature of an event cluster (guard, quality, cache events of one kind for one agent).
pub fn event_signature(kind: &str, agent: &str) -> String {
    format!("event:{kind}|{agent}")
}

/// Grouping window for the same signature: 6 hours.
pub const GROUP_GAP_SECS: i64 = 6 * 3_600;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Group {
    pub signature: String,
    pub first_seen: i64,
    pub last_seen: i64,
    pub anomalies: usize,
}

/// What the store will do with these anomalies: anomalies of one signature starting within `gap_secs` of the group's
/// last end join one group (an open incident); otherwise a new group starts. Sorted by `first_seen`.
pub fn group(anomalies: &[Anomaly], gap_secs: i64) -> Vec<Group> {
    let mut by_sig: BTreeMap<String, Vec<&Anomaly>> = BTreeMap::new();
    for a in anomalies {
        by_sig.entry(signature(&a.series, &a.scope)).or_default().push(a);
    }
    let mut out = Vec::new();
    for (sig, mut v) in by_sig {
        v.sort_by_key(|a| a.window_start);
        let mut cur: Option<Group> = None;
        for a in v {
            match cur.as_mut() {
                Some(g) if a.window_start - g.last_seen <= gap_secs => {
                    g.last_seen = g.last_seen.max(a.window_end);
                    g.anomalies += 1;
                }
                _ => {
                    if let Some(g) = cur.take() {
                        out.push(g);
                    }
                    cur = Some(Group {
                        signature: sig.clone(),
                        first_seen: a.window_start,
                        last_seen: a.window_end,
                        anomalies: 1,
                    });
                }
            }
        }
        out.extend(cur);
    }
    out.sort_by(|a, b| a.first_seen.cmp(&b.first_seen).then_with(|| a.signature.cmp(&b.signature)));
    out
}

pub mod json {
    //! JSON entry points shared by the Python binding. Errors are fixed codes, never the input.
    use super::*;

    #[derive(Debug, PartialEq, Eq)]
    pub enum Error {
        BadSeries,
        BadHistory,
        BadParams,
    }
    impl Error {
        pub fn code(&self) -> &'static str {
            match self {
                Error::BadSeries => "bad_series",
                Error::BadHistory => "bad_history",
                Error::BadParams => "bad_params",
            }
        }
    }

    pub fn catalogue_json() -> String {
        serde_json::to_string(&catalogue()).unwrap_or_else(|_| "[]".into())
    }

    /// Catalogue defaults of `series` with the object `overrides` (any `Params` fields; "" for none) merged on.
    pub fn resolve_params(series: &str, overrides: &str) -> Result<Params, Error> {
        let base = spec(series).ok_or(Error::BadSeries)?.params;
        let o = overrides.trim();
        if o.is_empty() {
            return Ok(base);
        }
        let mut v = serde_json::to_value(&base).map_err(|_| Error::BadParams)?;
        let ov: serde_json::Value = serde_json::from_str(o).map_err(|_| Error::BadParams)?;
        let (Some(dst), Some(src)) = (v.as_object_mut(), ov.as_object()) else {
            return Err(Error::BadParams);
        };
        for (k, x) in src {
            dst.insert(k.clone(), x.clone());
        }
        let p: Params = serde_json::from_value(v).map_err(|_| Error::BadParams)?;
        if !p.sensitivity.is_finite() || p.sensitivity <= 0.0 {
            return Err(Error::BadParams);
        }
        Ok(p)
    }

    fn one() -> f64 {
        1.0
    }

    #[derive(Deserialize)]
    struct B {
        t: i64,
        value: f64,
        #[serde(default = "one")]
        count: f64,
    }

    /// `history` is JSON `[{t, value, count}]` (`count` defaults to 1).
    pub fn replay_json(series: &str, scope: &str, history: &str, overrides: &str) -> Result<String, Error> {
        let p = resolve_params(series, overrides)?;
        let h: Vec<B> = serde_json::from_str(history).map_err(|_| Error::BadHistory)?;
        let h: Vec<Bucket> = h.into_iter().map(|b| Bucket { t: b.t, value: b.value, count: b.count }).collect();
        serde_json::to_string(&replay(series, scope, &h, &p)).map_err(|_| Error::BadHistory)
    }

    /// Judged buckets at the end of `history` inside the baseline since `since` (epoch seconds): a JSON integer.
    pub fn trailing_json(series: &str, history: &str, overrides: &str, since: i64) -> Result<String, Error> {
        let p = resolve_params(series, overrides)?;
        let h: Vec<B> = serde_json::from_str(history).map_err(|_| Error::BadHistory)?;
        let h: Vec<Bucket> = h.into_iter().map(|b| Bucket { t: b.t, value: b.value, count: b.count }).collect();
        Ok(trailing_in_baseline(&h, &p, since).to_string())
    }

    pub fn group_json(anomalies: &str, gap_secs: i64) -> Result<String, Error> {
        let a: Vec<Anomaly> = serde_json::from_str(anomalies).map_err(|_| Error::BadHistory)?;
        serde_json::to_string(&group(&a, gap_secs)).map_err(|_| Error::BadHistory)
    }
}
