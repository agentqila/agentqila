//! Judge calibration against human labels (plan 2026-11-07, Task 15, Decision 14).
//!
//! Agreement between a judge and a person is reported as raw agreement AND Cohen's kappa with the label count, per
//! (metric, rubric version, judge model): a new rubric version or a new judge model starts uncalibrated. Binary labels
//! (pass / fail) use plain kappa; ordinal 1-5 labels use quadratic-weighted kappa. Fewer than [`MIN_LABELS`] labels is
//! `too_few_labels`; kappa at or above [`KAPPA_BAR`] is `judge_ok`; anything else `needs_human_review`. Output is
//! numbers and names only.

use std::collections::BTreeMap;

/// Labels needed before a status other than `too_few_labels` is given.
pub const MIN_LABELS: usize = 30;
/// Kappa a judge needs for `judge_ok`.
pub const KAPPA_BAR: f64 = 0.6;

/// How disagreement is weighted.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Weighting {
    /// Agree or not.
    None,
    /// Squared distance between ordinal categories.
    Quadratic,
}

/// Kappa with the reason it is missing.
#[derive(Debug, Clone, PartialEq)]
pub struct KappaResult {
    /// Pairs used.
    pub n: usize,
    /// Cohen's kappa; `None` when it is not defined.
    pub kappa: Option<f64>,
    /// Why `kappa` is `None`: `no_pairs` or `no_variation` (both raters used one category throughout).
    pub reason: Option<&'static str>,
}

/// Cohen's kappa of `(judge, human)` label pairs. Categories are the labels themselves (small integers).
pub fn cohen_kappa(pairs: &[(u8, u8)], weighting: Weighting) -> KappaResult {
    let n = pairs.len();
    if n == 0 {
        return KappaResult { n, kappa: None, reason: Some("no_pairs") };
    }
    let cats: Vec<u8> = pairs.iter().flat_map(|p| [p.0, p.1]).collect::<std::collections::BTreeSet<_>>().into_iter().collect();
    let idx = |c: u8| cats.iter().position(|x| *x == c).unwrap_or(0);
    let k = cats.len();
    if k < 2 {
        return KappaResult { n, kappa: None, reason: Some("no_variation") };
    }
    let mut obs = vec![vec![0.0f64; k]; k];
    for (j, h) in pairs {
        obs[idx(*j)][idx(*h)] += 1.0;
    }
    let nf = n as f64;
    let rows: Vec<f64> = (0..k).map(|i| obs[i].iter().sum::<f64>()).collect();
    let cols: Vec<f64> = (0..k).map(|j| (0..k).map(|i| obs[i][j]).sum::<f64>()).collect();
    // v: disagreement weight between two category positions (0 on the diagonal)
    let v = |i: usize, j: usize| match weighting {
        Weighting::None => f64::from(i != j),
        Weighting::Quadratic => {
            let d = (f64::from(cats[i]) - f64::from(cats[j])) / (f64::from(cats[k - 1]) - f64::from(cats[0]));
            d * d
        }
    };
    let (mut o, mut e) = (0.0, 0.0);
    for i in 0..k {
        for j in 0..k {
            o += v(i, j) * obs[i][j] / nf;
            e += v(i, j) * rows[i] * cols[j] / (nf * nf);
        }
    }
    if e == 0.0 {
        return KappaResult { n, kappa: None, reason: Some("no_variation") };
    }
    KappaResult { n, kappa: Some(1.0 - o / e), reason: None }
}

/// Share of pairs where judge and human gave the same label; `None` without pairs.
pub fn raw_agreement(pairs: &[(u8, u8)]) -> Option<f64> {
    (!pairs.is_empty()).then(|| pairs.iter().filter(|p| p.0 == p.1).count() as f64 / pairs.len() as f64)
}

/// Label kind of a metric's human labels.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Kind {
    /// 0 = fail, 1 = pass.
    Binary,
    /// 1..=5.
    Ordinal,
}

/// One labelled cell.
#[derive(Debug, Clone, PartialEq)]
pub struct LabelRow {
    /// Metric name.
    pub metric: String,
    /// Rubric version the judge scored under.
    pub rubric_version: u32,
    /// Judge model.
    pub judge_model: String,
    /// Label kind.
    pub kind: Kind,
    /// The judge label.
    pub judge: u8,
    /// The human label.
    pub human: u8,
}

/// Calibration of one (metric, rubric version, judge model).
#[derive(Debug, Clone, PartialEq)]
pub struct Calibration {
    /// Metric name.
    pub metric: String,
    /// Rubric version.
    pub rubric_version: u32,
    /// Judge model.
    pub judge_model: String,
    /// Labels used.
    pub n: usize,
    /// Exact-agreement share.
    pub raw_agreement: Option<f64>,
    /// Cohen's kappa (quadratic-weighted for ordinal).
    pub kappa: Option<f64>,
    /// Why kappa is missing.
    pub kappa_reason: Option<&'static str>,
    /// `too_few_labels`, `judge_ok` or `needs_human_review`.
    pub status: &'static str,
    /// Rows of the confusion matrix as `(judge, human, count)`, sorted.
    pub confusion: Vec<(u8, u8, usize)>,
}

/// Group rows by (metric, rubric version, judge model) and calibrate each group. Rows whose labels are outside their
/// kind range are ignored (and counted nowhere): the caller validates labels at the door.
pub fn calibration(rows: &[LabelRow]) -> Vec<Calibration> {
    let mut groups: BTreeMap<(&str, u32, &str), (Kind, Vec<(u8, u8)>)> = BTreeMap::new();
    for r in rows {
        let ok = |l: u8| match r.kind {
            Kind::Binary => l <= 1,
            Kind::Ordinal => (1..=5).contains(&l),
        };
        if ok(r.judge) && ok(r.human) {
            groups.entry((r.metric.as_str(), r.rubric_version, r.judge_model.as_str())).or_insert((r.kind, Vec::new())).1.push((r.judge, r.human));
        }
    }
    groups
        .into_iter()
        .map(|((metric, rubric_version, judge_model), (kind, pairs))| {
            let k = cohen_kappa(&pairs, if kind == Kind::Ordinal { Weighting::Quadratic } else { Weighting::None });
            let status = if pairs.len() < MIN_LABELS {
                "too_few_labels"
            } else if k.kappa.is_some_and(|x| x >= KAPPA_BAR) {
                "judge_ok"
            } else {
                "needs_human_review"
            };
            let mut conf: BTreeMap<(u8, u8), usize> = BTreeMap::new();
            for p in &pairs {
                *conf.entry(*p).or_default() += 1;
            }
            Calibration {
                metric: metric.into(),
                rubric_version,
                judge_model: judge_model.into(),
                n: pairs.len(),
                raw_agreement: raw_agreement(&pairs),
                kappa: k.kappa,
                kappa_reason: k.reason,
                status,
                confusion: conf.into_iter().map(|((j, h), c)| (j, h, c)).collect(),
            }
        })
        .collect()
}

/// The calibration of one group, or an empty `too_few_labels` entry when it has no labels yet (a new rubric version or
/// judge model starts uncalibrated).
pub fn status_for(all: &[Calibration], metric: &str, rubric_version: u32, judge_model: &str) -> Calibration {
    all.iter()
        .find(|c| c.metric == metric && c.rubric_version == rubric_version && c.judge_model == judge_model)
        .cloned()
        .unwrap_or(Calibration {
            metric: metric.into(),
            rubric_version,
            judge_model: judge_model.into(),
            n: 0,
            raw_agreement: None,
            kappa: None,
            kappa_reason: Some("no_pairs"),
            status: "too_few_labels",
            confusion: vec![],
        })
}

/// The judge label for a stored score: binary = the pass flag (1/0); ordinal = `round(score * 4) + 1`.
pub fn judge_label(kind: Kind, score: f64, pass: Option<bool>) -> Option<u8> {
    match kind {
        Kind::Binary => pass.map(u8::from),
        Kind::Ordinal => (score.is_finite() && (0.0..=1.0).contains(&score)).then(|| (score * 4.0).round() as u8 + 1),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn close(a: Option<f64>, b: f64) {
        assert!((a.expect("defined") - b).abs() < 1e-9, "{a:?} vs {b}");
    }
    fn table(cells: &[((u8, u8), usize)]) -> Vec<(u8, u8)> {
        cells.iter().flat_map(|(p, n)| std::iter::repeat(*p).take(*n)).collect()
    }

    #[test]
    fn textbook_binary_kappa_examples() {
        // 20/5/10/15: po 0.7, pe 0.5 -> kappa 0.4
        let p = table(&[((1, 1), 20), ((1, 0), 5), ((0, 1), 10), ((0, 0), 15)]);
        close(cohen_kappa(&p, Weighting::None).kappa, 0.4);
        close(raw_agreement(&p), 0.7);
        // the Wikipedia 2x2 (45, 15, 25, 15): po 0.6, pe 0.54 -> kappa 0.1304...
        let p = table(&[((1, 1), 45), ((1, 0), 15), ((0, 1), 25), ((0, 0), 15)]);
        close(cohen_kappa(&p, Weighting::None).kappa, (0.6 - 0.54) / (1.0 - 0.54));
        // perfect agreement with variation is exactly 1; perfect disagreement is negative
        close(cohen_kappa(&table(&[((1, 1), 5), ((0, 0), 5)]), Weighting::None).kappa, 1.0);
        assert!(cohen_kappa(&table(&[((1, 0), 5), ((0, 1), 5)]), Weighting::None).kappa.unwrap() < 0.0);
    }

    #[test]
    fn quadratic_weighted_kappa_matches_the_hand_computation() {
        // 3 categories: (1,1)x2 (2,2)x2 (3,3)x2 (1,2)x1 (2,3)x1: observed disagreement 0.0625, expected 0.3203125
        let p = table(&[((1, 1), 2), ((2, 2), 2), ((3, 3), 2), ((1, 2), 1), ((2, 3), 1)]);
        close(cohen_kappa(&p, Weighting::Quadratic).kappa, 1.0 - 0.0625 / 0.3203125);
        // unweighted on the same pairs differs: po = 6/8, pe = (3*2+3*3+2*3)/64 = 21/64
        close(cohen_kappa(&p, Weighting::None).kappa, (0.75 - 21.0 / 64.0) / (1.0 - 21.0 / 64.0));
    }

    #[test]
    fn all_the_same_label_has_no_kappa_and_says_why() {
        let r = cohen_kappa(&table(&[((1, 1), 40)]), Weighting::None);
        assert_eq!((r.kappa, r.reason, r.n), (None, Some("no_variation"), 40));
        let r = cohen_kappa(&[], Weighting::None);
        assert_eq!((r.kappa, r.reason), (None, Some("no_pairs")));
        assert_eq!(raw_agreement(&[]), None);
        let r = cohen_kappa(&table(&[((3, 3), 10)]), Weighting::Quadratic);
        assert_eq!((r.kappa, r.reason), (None, Some("no_variation")));
    }

    fn rows(metric: &str, ver: u32, model: &str, kind: Kind, pairs: &[(u8, u8)]) -> Vec<LabelRow> {
        pairs
            .iter()
            .map(|(j, h)| LabelRow { metric: metric.into(), rubric_version: ver, judge_model: model.into(), kind, judge: *j, human: *h })
            .collect()
    }

    #[test]
    fn twenty_nine_labels_is_too_few_and_thirty_can_be_ok() {
        let agree = |n: usize| -> Vec<(u8, u8)> { (0..n).map(|i| if i % 2 == 0 { (1, 1) } else { (0, 0) }).collect() };
        let c = &calibration(&rows("m", 1, "j", Kind::Binary, &agree(29)))[0];
        assert_eq!((c.n, c.status), (29, "too_few_labels"));
        assert_eq!(c.kappa.map(|k| (k - 1.0).abs() < 1e-9), Some(true), "kappa is still reported with the count");
        let c = &calibration(&rows("m", 1, "j", Kind::Binary, &agree(30)))[0];
        assert_eq!(c.status, "judge_ok");
        assert_eq!(c.raw_agreement, Some(1.0));
    }

    #[test]
    fn a_weak_judge_needs_human_review_and_all_same_labels_too() {
        let mut p: Vec<(u8, u8)> = vec![(1, 1); 12];
        p.extend(vec![(0, 0); 8]);
        p.extend(vec![(1, 0); 6]);
        p.extend(vec![(0, 1); 6]);
        let c = &calibration(&rows("m", 1, "j", Kind::Binary, &p))[0];
        assert_eq!(c.n, 32);
        assert!(c.kappa.unwrap() < KAPPA_BAR && c.status == "needs_human_review");
        let c = &calibration(&rows("m", 1, "j", Kind::Binary, &vec![(1, 1); 40]))[0];
        assert_eq!((c.kappa, c.kappa_reason, c.status), (None, Some("no_variation"), "needs_human_review"));
    }

    #[test]
    fn ordinal_labels_use_quadratic_kappa_and_a_confusion_matrix() {
        let p: Vec<(u8, u8)> = (0..40)
            .map(|i| {
                let h = (i % 5 + 1) as u8;
                (if i % 8 == 0 { (h % 5) + 1 } else { h }, h)
            })
            .collect();
        let c = &calibration(&rows("answer_correctness", 2, "m1", Kind::Ordinal, &p))[0];
        assert_eq!((c.n, c.status), (40, "judge_ok"));
        let direct = cohen_kappa(&p, Weighting::Quadratic).kappa.unwrap();
        assert!((c.kappa.unwrap() - direct).abs() < 1e-12);
        assert_eq!(c.confusion.iter().map(|x| x.2).sum::<usize>(), 40);
        assert!(c.confusion.windows(2).all(|w| (w[0].0, w[0].1) < (w[1].0, w[1].1)), "sorted");
    }

    #[test]
    fn a_new_rubric_version_or_judge_model_starts_uncalibrated() {
        let good: Vec<(u8, u8)> = (0..40).map(|i| if i % 2 == 0 { (1, 1) } else { (0, 0) }).collect();
        let mut all = rows("m", 1, "j", Kind::Binary, &good);
        all.extend(rows("m", 2, "j", Kind::Binary, &good[..5]));
        let cal = calibration(&all);
        assert_eq!(cal.len(), 2);
        assert_eq!(status_for(&cal, "m", 1, "j").status, "judge_ok");
        assert_eq!(status_for(&cal, "m", 2, "j").status, "too_few_labels", "version 2 has 5 labels");
        let fresh = status_for(&cal, "m", 3, "j");
        assert_eq!((fresh.n, fresh.status, fresh.kappa), (0, "too_few_labels", None));
        assert_eq!(status_for(&cal, "m", 1, "other-model").n, 0, "another judge model starts over");
        assert_eq!(status_for(&cal, "other_metric", 1, "j").n, 0);
    }

    #[test]
    fn out_of_range_labels_are_ignored_and_groups_are_sorted() {
        let mut all = rows("b", 1, "j", Kind::Binary, &[(1, 1), (2, 1), (1, 7)]);
        all.extend(rows("a", 1, "j", Kind::Ordinal, &[(0, 3), (6, 3), (3, 3)]));
        let cal = calibration(&all);
        assert_eq!(cal.iter().map(|c| (c.metric.as_str(), c.n)).collect::<Vec<_>>(), vec![("a", 1), ("b", 1)]);
    }

    #[test]
    fn judge_label_from_a_stored_score() {
        assert_eq!(judge_label(Kind::Binary, 0.9, Some(true)), Some(1));
        assert_eq!(judge_label(Kind::Binary, 0.1, Some(false)), Some(0));
        assert_eq!(judge_label(Kind::Binary, 0.9, None), None, "no pass flag, no binary label");
        assert_eq!(judge_label(Kind::Ordinal, 0.0, None), Some(1));
        assert_eq!(judge_label(Kind::Ordinal, 0.75, None), Some(4));
        assert_eq!(judge_label(Kind::Ordinal, 1.0, None), Some(5));
        assert_eq!(judge_label(Kind::Ordinal, f64::NAN, None), None);
        assert_eq!(judge_label(Kind::Ordinal, 1.5, None), None);
    }
}
