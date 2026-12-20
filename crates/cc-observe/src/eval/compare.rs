//! Paired eval run comparison and quality gate (plan 2026-11-07, Task 3).
//!
//! Two runs are compared per metric on the items present in BOTH with a scored value in both
//! (paired by `item_id`). Differences are `cand - base`. The verdict needs both a bootstrap CI
//! of the mean difference that excludes 0 and a two-sided exact sign test below
//! [`SIGN_ALPHA`]; anything else inside the noise is `within_noise` (never "no change").
//! Fewer than `min_pairs` pairs is `too_few`. Runs on different dataset hashes are refused.
//! Output is numbers and metric names only.

use std::collections::{BTreeMap, BTreeSet};

use super::score::{bootstrap_ci, MetricAgg, ScoreRow};

/// Two-sided significance level of the sign test.
pub const SIGN_ALPHA: f64 = 0.05;

/// Why a comparison was refused.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompareError {
    /// The runs were made on different dataset set hashes: different items are not comparable.
    DatasetMismatch {
        /// Base run dataset hash.
        base: String,
        /// Candidate run dataset hash.
        cand: String,
    },
    /// A run has two rows for the same (metric, item): the pairing would be ambiguous.
    DuplicateRow {
        /// Metric of the duplicate.
        metric: String,
        /// Item id of the duplicate.
        item_id: String,
    },
}

impl std::fmt::Display for CompareError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::DatasetMismatch { base, cand } => write!(f, "dataset_mismatch: base {base} vs candidate {cand}"),
            Self::DuplicateRow { metric, item_id } => write!(f, "duplicate_row: metric {metric}, item {item_id}"),
        }
    }
}

/// One metric's paired comparison.
#[derive(Debug, Clone, PartialEq)]
pub struct Comparison {
    /// Metric name.
    pub metric: String,
    /// Items scored in both runs (the only ones used).
    pub paired_n: u32,
    /// Items present in the base run only (reported, not used).
    pub only_base: u32,
    /// Items present in the candidate run only (reported, not used).
    pub only_cand: u32,
    /// Items in both runs but unscored in at least one (excluded).
    pub unscored_pairs: u32,
    /// Mean of `cand - base` over the pairs (0 when there are none).
    pub mean_delta: f64,
    /// Bootstrap CI of the mean difference; both 0 with fewer than 2 pairs (see `verdict`).
    pub ci_low: f64,
    /// Upper CI bound.
    pub ci_high: f64,
    /// Two-sided exact sign test p-value (ties dropped); 1 with no non-zero difference.
    pub p_sign: f64,
    /// `better`, `worse`, `within_noise` or `too_few`.
    pub verdict: &'static str,
}

/// Exact two-sided binomial sign-test p-value for `pos` and `neg` non-zero differences.
pub fn sign_test_p(pos: u32, neg: u32) -> f64 {
    let n = (pos as usize) + (neg as usize);
    if n == 0 {
        return 1.0;
    }
    let k = pos.min(neg) as usize;
    let ln2n = n as f64 * std::f64::consts::LN_2;
    let (mut ln_c, mut tail) = (0.0f64, 0.0f64); // ln C(n,0) = 0
    for i in 0..=k {
        if i > 0 {
            ln_c += ((n - i + 1) as f64 / i as f64).ln();
        }
        tail += (ln_c - ln2n).exp();
    }
    (2.0 * tail).min(1.0)
}

type PerMetric<'a> = BTreeMap<&'a str, BTreeMap<&'a str, Option<f64>>>;

fn index(rows: &[ScoreRow]) -> Result<PerMetric<'_>, CompareError> {
    let mut m: PerMetric = BTreeMap::new();
    for r in rows {
        let v = r.value.filter(|v| v.is_finite());
        if m.entry(&r.metric).or_default().insert(&r.item_id, v).is_some() {
            return Err(CompareError::DuplicateRow { metric: r.metric.clone(), item_id: r.item_id.clone() });
        }
    }
    Ok(m)
}

fn cnt(n: usize) -> u32 {
    u32::try_from(n).unwrap_or(u32::MAX)
}

/// Paired comparison per metric (metrics present in either run), sorted by metric name.
/// `base_hash` / `cand_hash` are the dataset set hashes of the two runs.
pub fn compare(
    base_hash: &str,
    base: &[ScoreRow],
    cand_hash: &str,
    cand: &[ScoreRow],
    min_pairs: u32,
    seed: u64,
) -> Result<Vec<Comparison>, CompareError> {
    if base_hash != cand_hash {
        return Err(CompareError::DatasetMismatch { base: base_hash.into(), cand: cand_hash.into() });
    }
    let (b, c) = (index(base)?, index(cand)?);
    let metrics: BTreeSet<&str> = b.keys().chain(c.keys()).copied().collect();
    let empty = BTreeMap::new();
    let mut out = Vec::new();
    for metric in metrics {
        let (bm, cm) = (b.get(metric).unwrap_or(&empty), c.get(metric).unwrap_or(&empty));
        let (mut deltas, mut unscored_pairs) = (Vec::new(), 0u32);
        for (id, bv) in bm {
            if let Some(cv) = cm.get(id) {
                match (bv, cv) {
                    (Some(x), Some(y)) => deltas.push(y - x),
                    _ => unscored_pairs += 1,
                }
            }
        }
        let only_base = cnt(bm.keys().filter(|k| !cm.contains_key(*k)).count());
        let only_cand = cnt(cm.keys().filter(|k| !bm.contains_key(*k)).count());
        let n = deltas.len();
        let mean_delta = if n > 0 { deltas.iter().sum::<f64>() / n as f64 } else { 0.0 };
        let (ci_low, ci_high) = bootstrap_ci(&deltas, seed).unwrap_or((0.0, 0.0));
        let pos = cnt(deltas.iter().filter(|d| **d > 0.0).count());
        let neg = cnt(deltas.iter().filter(|d| **d < 0.0).count());
        let p_sign = sign_test_p(pos, neg);
        let verdict = if cnt(n) < min_pairs.max(2) {
            "too_few"
        } else if ci_low > 0.0 && p_sign < SIGN_ALPHA {
            "better"
        } else if ci_high < 0.0 && p_sign < SIGN_ALPHA {
            "worse"
        } else {
            "within_noise"
        };
        out.push(Comparison {
            metric: metric.to_string(),
            paired_n: cnt(n),
            only_base,
            only_cand,
            unscored_pairs,
            mean_delta,
            ci_low,
            ci_high,
            p_sign,
            verdict,
        });
    }
    Ok(out)
}

/// One line of a gate result.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GateReason {
    /// Metric concerned.
    pub metric: String,
    /// `below_threshold`, `not_measurable`, `regression`, `drop_within_noise`, `drop_too_few_pairs`.
    pub code: &'static str,
    /// Human text (numbers and metric names only).
    pub message: String,
    /// True when this reason fails the gate; false for an informational note.
    pub blocking: bool,
}

/// Gate verdict: `pass` is false iff some reason is blocking.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GateResult {
    /// Whether the gate passes.
    pub pass: bool,
    /// All reasons, blocking first.
    pub reasons: Vec<GateReason>,
}

/// Quality gate. A threshold applies to a metric's aggregate MEAN: `per_metric[name]` if set,
/// else `fail_under`. A metric with a threshold but no scored rows fails as `not_measurable`
/// (nothing scored must not pass). A per-metric threshold for a metric with no aggregate also
/// fails `not_measurable`. With `max_regression` and comparisons: a metric whose mean dropped
/// by more than it FAILS only when the verdict is `worse`; a larger drop inside the noise (or
/// with too few pairs) passes with a note.
pub fn gate(
    aggs: &[MetricAgg],
    cmp: Option<&[Comparison]>,
    fail_under: Option<f64>,
    per_metric: &BTreeMap<String, f64>,
    max_regression: Option<f64>,
) -> GateResult {
    let mut reasons: Vec<GateReason> = Vec::new();
    let block = |metric: &str, code: &'static str, message: String| GateReason {
        metric: metric.into(),
        code,
        message,
        blocking: true,
    };
    if aggs.is_empty() && fail_under.is_some() {
        reasons.push(block("*", "not_measurable", "nothing was scored, so the --fail-under threshold cannot be checked".to_string()));
    }
    let mut seen = BTreeSet::new();
    for a in aggs {
        seen.insert(a.metric.as_str());
        let Some(t) = per_metric.get(&a.metric).copied().or(fail_under) else { continue };
        match a.mean {
            None => reasons.push(block(&a.metric, "not_measurable", format!("{}: no scored rows, threshold {t} not checkable", a.metric))),
            Some(m) if m < t => reasons.push(block(&a.metric, "below_threshold", format!("{}: mean {m:.3} below {t}", a.metric))),
            Some(_) => {}
        }
    }
    for name in per_metric.keys().filter(|k| !seen.contains(k.as_str())) {
        reasons.push(block(name, "not_measurable", format!("{name}: threshold set but the metric was not scored")));
    }
    let mut notes = Vec::new();
    if let (Some(maxr), Some(cmps)) = (max_regression, cmp) {
        for c in cmps.iter().filter(|c| -c.mean_delta > maxr) {
            let drop = -c.mean_delta;
            match c.verdict {
                "worse" => reasons.push(block(&c.metric, "regression", format!("{}: dropped {drop:.3} (> {maxr}), CI excludes 0", c.metric))),
                "too_few" => notes.push(GateReason {
                    metric: c.metric.clone(),
                    code: "drop_too_few_pairs",
                    blocking: false,
                    message: format!("{}: dropped {drop:.3} (> {maxr}) but only {} pairs; not judged", c.metric, c.paired_n),
                }),
                _ => notes.push(GateReason {
                    metric: c.metric.clone(),
                    code: "drop_within_noise",
                    blocking: false,
                    message: format!("{}: drop {drop:.3} (> {maxr}) within noise", c.metric),
                }),
            }
        }
    }
    reasons.extend(notes);
    GateResult { pass: !reasons.iter().any(|r| r.blocking), reasons }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::eval::score::aggregate;

    fn rows(metric: &str, vals: &[(String, Option<f64>)]) -> Vec<ScoreRow> {
        vals.iter()
            .map(|(id, v)| ScoreRow {
                item_id: id.clone(),
                metric: metric.into(),
                value: *v,
                unscored_code: v.is_none().then(|| "x".into()),
            })
            .collect()
    }
    fn series(n: usize, f: impl Fn(usize) -> f64) -> Vec<(String, Option<f64>)> {
        (0..n).map(|i| (format!("i{i}"), Some(f(i)))).collect()
    }

    #[test]
    fn uniform_shift_is_better() {
        let b = rows("m", &series(40, |i| 0.3 + (i % 5) as f64 * 0.1));
        let c = rows("m", &series(40, |i| 0.4 + (i % 5) as f64 * 0.1));
        let r = compare("h", &b, "h", &c, 10, 7).unwrap();
        assert_eq!(r[0].verdict, "better");
        assert!((r[0].mean_delta - 0.1).abs() < 1e-9);
        assert_eq!(r[0].paired_n, 40);
    }

    #[test]
    fn symmetric_noise_is_within_noise() {
        let b = rows("m", &series(40, |_| 0.5));
        let c = rows("m", &series(40, |i| if i % 2 == 0 { 0.6 } else { 0.4 }));
        let r = compare("h", &b, "h", &c, 10, 7).unwrap();
        assert_eq!(r[0].verdict, "within_noise");
    }

    #[test]
    fn uniform_drop_is_worse_and_few_pairs_is_too_few() {
        let b = rows("m", &series(40, |_| 0.8));
        let c = rows("m", &series(40, |_| 0.6));
        assert_eq!(compare("h", &b, "h", &c, 10, 1).unwrap()[0].verdict, "worse");
        let b = rows("m", &series(9, |_| 0.8));
        let c = rows("m", &series(9, |_| 0.2));
        assert_eq!(compare("h", &b, "h", &c, 10, 1).unwrap()[0].verdict, "too_few");
    }

    #[test]
    fn pairs_by_item_id_only_and_reports_unpaired() {
        let mut bv = series(12, |_| 0.5);
        bv.push(("only_b".into(), Some(0.0)));
        let mut cv = series(12, |_| 0.6);
        cv.push(("only_c1".into(), Some(1.0)));
        cv.push(("only_c2".into(), Some(1.0)));
        cv[0].1 = None; // unscored on one side
        let r = compare("h", &rows("m", &bv), "h", &rows("m", &cv), 10, 1).unwrap();
        assert_eq!((r[0].paired_n, r[0].only_base, r[0].only_cand, r[0].unscored_pairs), (11, 1, 2, 1));
        assert!((r[0].mean_delta - 0.1).abs() < 1e-9, "unpaired items must not move the delta");
    }

    #[test]
    fn dataset_mismatch_refused_and_duplicates_refused() {
        let b = rows("m", &series(12, |_| 0.5));
        assert!(matches!(compare("h1", &b, "h2", &b, 10, 1), Err(CompareError::DatasetMismatch { .. })));
        let mut d = b.clone();
        d.push(b[0].clone());
        assert!(matches!(compare("h", &d, "h", &b, 10, 1), Err(CompareError::DuplicateRow { .. })));
    }

    #[test]
    fn sign_test_values() {
        assert_eq!(sign_test_p(0, 0), 1.0);
        assert!((sign_test_p(5, 5) - 1.0).abs() < 1e-12);
        assert!((sign_test_p(8, 0) - 2.0 / 256.0).abs() < 1e-12);
        assert!((sign_test_p(1, 9) - 22.0 / 1024.0).abs() < 1e-12);
        assert!(sign_test_p(50_000, 49_000) <= 1.0);
    }

    #[test]
    fn metrics_only_in_one_run_are_too_few_with_all_unpaired() {
        let b = rows("a", &series(12, |_| 0.5));
        let c = rows("b", &series(12, |_| 0.5));
        let r = compare("h", &b, "h", &c, 10, 1).unwrap();
        assert_eq!(r.len(), 2);
        assert!(r.iter().all(|x| x.verdict == "too_few" && x.paired_n == 0));
        assert_eq!((r[0].only_base, r[1].only_cand), (12, 12));
    }

    fn agg(metric: &str, vals: &[f64]) -> MetricAgg {
        let rs: Vec<ScoreRow> = vals
            .iter()
            .enumerate()
            .map(|(i, v)| ScoreRow { item_id: format!("i{i}"), metric: metric.into(), value: Some(*v), unscored_code: None })
            .collect();
        aggregate(&rs, &BTreeMap::new(), 1).remove(0)
    }
    fn cmpv(metric: &str, delta: f64, verdict: &'static str) -> Comparison {
        Comparison {
            metric: metric.into(),
            paired_n: 40,
            only_base: 0,
            only_cand: 0,
            unscored_pairs: 0,
            mean_delta: delta,
            ci_low: delta - 0.1,
            ci_high: delta + 0.1,
            p_sign: 0.5,
            verdict,
        }
    }

    #[test]
    fn fail_under_uses_the_aggregate_mean_and_per_metric_overrides() {
        let a = [agg("m", &[0.9, 0.5]), agg("n", &[0.4, 0.4])]; // m mean 0.7, n mean 0.4
        let none = BTreeMap::new();
        assert!(gate(&a, None, Some(0.6), &BTreeMap::from([("n".to_string(), 0.3)]), None).pass);
        let g = gate(&a, None, Some(0.6), &none, None);
        assert!(!g.pass && g.reasons.len() == 1 && g.reasons[0].metric == "n" && g.reasons[0].code == "below_threshold");
        assert!(gate(&a, None, None, &none, None).pass, "no thresholds, no gate");
    }

    #[test]
    fn unmeasurable_metric_with_a_threshold_fails() {
        let unscored = vec![ScoreRow { item_id: "i".into(), metric: "m".into(), value: None, unscored_code: Some("x".into()) }];
        let a = aggregate(&unscored, &BTreeMap::new(), 1);
        let g = gate(&a, None, Some(0.5), &BTreeMap::new(), None);
        assert!(!g.pass && g.reasons[0].code == "not_measurable");
        let g = gate(&[], None, None, &BTreeMap::from([("ghost".to_string(), 0.5)]), None);
        assert!(!g.pass && g.reasons[0].code == "not_measurable");
    }

    #[test]
    fn a_threshold_with_zero_aggregates_is_blocking_not_measurable() {
        let none = BTreeMap::new();
        let g = gate(&[], None, Some(0.8), &none, None);
        assert!(!g.pass && g.reasons[0].code == "not_measurable" && g.reasons[0].blocking, "global fail_under, nothing scored");
        assert!(gate(&[], None, None, &none, None).pass, "no threshold, nothing to gate");
        assert!(gate(&[], None, None, &none, Some(0.1)).pass, "max_regression alone needs no aggregate");
    }

    #[test]
    fn drop_within_noise_passes_with_a_note_and_a_real_drop_fails() {
        let a = [agg("m", &[0.9, 0.9])];
        let none = BTreeMap::new();
        let g = gate(&a, Some(&[cmpv("m", -0.05, "within_noise")]), None, &none, Some(0.02));
        assert!(g.pass);
        assert_eq!(g.reasons[0].code, "drop_within_noise");
        assert!(!g.reasons[0].blocking);
        let g = gate(&a, Some(&[cmpv("m", -0.05, "worse")]), None, &none, Some(0.02));
        assert!(!g.pass && g.reasons[0].code == "regression");
        let g = gate(&a, Some(&[cmpv("m", -0.05, "too_few")]), None, &none, Some(0.02));
        assert!(g.pass && g.reasons[0].code == "drop_too_few_pairs");
        let g = gate(&a, Some(&[cmpv("m", -0.01, "worse")]), None, &none, Some(0.02));
        assert!(g.pass && g.reasons.is_empty(), "a significant but small drop is within the allowance");
    }
}
