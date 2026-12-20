//! Quality drift per (client, agent, metric) from judged production scores (plan 2026-11-07, Task 14, Decision 16).
//!
//! Rows are judged scores in 0..1 tagged `recent` (the last 24 h) or baseline (the 7 days before). A group alerts when
//! both windows have at least `min_samples` scored rows and the recent mean is more than `threshold_points` (on a
//! 0..100 scale) below the baseline mean. A group short of samples never alerts and is counted, not dropped. Output is
//! names and numbers only.

use std::collections::BTreeMap;

/// Windows and limits. Defaults follow Decision 16: 20 samples each side, 10 points.
#[derive(Debug, Clone, PartialEq)]
pub struct DriftCfg {
    /// Scored rows needed in each window.
    pub min_samples: u32,
    /// Drop, in points of 100, that raises an alert.
    pub threshold_points: f64,
}

impl Default for DriftCfg {
    fn default() -> Self {
        Self { min_samples: 20, threshold_points: 10.0 }
    }
}

/// One judged production score.
#[derive(Debug, Clone, PartialEq)]
pub struct DriftRow {
    /// Client (the empty string is the unknown client).
    pub client: String,
    /// Agent id.
    pub agent: String,
    /// Metric name.
    pub metric: String,
    /// True for the recent window, false for the baseline window.
    pub recent: bool,
    /// Score 0..1; non-finite values are ignored.
    pub value: f64,
}

/// A (client, agent, metric) whose recent mean dropped.
#[derive(Debug, Clone, PartialEq)]
pub struct DriftAlert {
    /// Client.
    pub client: String,
    /// Agent id.
    pub agent: String,
    /// Metric.
    pub metric: String,
    /// Mean of the recent window.
    pub recent_mean: f64,
    /// Mean of the baseline window.
    pub baseline_mean: f64,
    /// Baseline minus recent, in points of 100.
    pub delta_points: f64,
    /// Recent rows.
    pub recent_n: u32,
    /// Baseline rows.
    pub baseline_n: u32,
}

/// What a drift pass found.
#[derive(Debug, Clone, PartialEq)]
pub struct DriftResult {
    /// Alerts, sorted by (client, agent, metric).
    pub alerts: Vec<DriftAlert>,
    /// Groups with enough samples in both windows.
    pub groups_checked: u32,
    /// Groups with too few samples in a window (never alerted).
    pub groups_insufficient: u32,
    /// Scored rows per client over both windows; the values sum to the number of finite rows.
    pub rows_per_client: BTreeMap<String, u32>,
}

/// Find drifting groups. Deterministic: no clock, no randomness.
pub fn detect(rows: &[DriftRow], cfg: &DriftCfg) -> DriftResult {
    // (client, agent, metric) -> (recent values, baseline values)
    let mut groups: BTreeMap<(&str, &str, &str), (Vec<f64>, Vec<f64>)> = BTreeMap::new();
    let mut rows_per_client: BTreeMap<String, u32> = BTreeMap::new();
    for r in rows.iter().filter(|r| r.value.is_finite()) {
        let g = groups.entry((r.client.as_str(), r.agent.as_str(), r.metric.as_str())).or_default();
        if r.recent { g.0.push(r.value) } else { g.1.push(r.value) }
        *rows_per_client.entry(r.client.clone()).or_default() += 1;
    }
    let mean = |v: &[f64]| v.iter().sum::<f64>() / v.len() as f64;
    let (mut alerts, mut checked, mut insufficient) = (Vec::new(), 0u32, 0u32);
    for ((client, agent, metric), (recent, base)) in groups {
        if recent.len() < cfg.min_samples as usize || base.len() < cfg.min_samples as usize || cfg.min_samples == 0 && (recent.is_empty() || base.is_empty()) {
            insufficient += 1;
            continue;
        }
        checked += 1;
        let (rm, bm) = (mean(&recent), mean(&base));
        let delta = (bm - rm) * 100.0;
        if delta > cfg.threshold_points + 1e-9 {
            alerts.push(DriftAlert {
                client: client.into(), agent: agent.into(), metric: metric.into(), recent_mean: rm, baseline_mean: bm,
                delta_points: delta, recent_n: recent.len() as u32, baseline_n: base.len() as u32,
            });
        }
    }
    DriftResult { alerts, groups_checked: checked, groups_insufficient: insufficient, rows_per_client }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rows(client: &str, agent: &str, metric: &str, recent: bool, vals: &[f64]) -> Vec<DriftRow> {
        vals.iter().map(|v| DriftRow { client: client.into(), agent: agent.into(), metric: metric.into(), recent, value: *v }).collect()
    }
    fn cfg() -> DriftCfg {
        DriftCfg::default()
    }

    #[test]
    fn a_drop_over_ten_points_with_enough_samples_alerts_per_client_agent_metric() {
        let mut r = rows("codex", "a1", "answer_correctness", false, &[0.9; 25]);
        r.extend(rows("codex", "a1", "answer_correctness", true, &[0.7; 22]));
        r.extend(rows("claude_code", "a1", "answer_correctness", false, &[0.9; 25]));
        r.extend(rows("claude_code", "a1", "answer_correctness", true, &[0.9; 22]));
        let d = detect(&r, &cfg());
        assert_eq!(d.alerts.len(), 1);
        let a = &d.alerts[0];
        assert_eq!((a.client.as_str(), a.agent.as_str(), a.metric.as_str()), ("codex", "a1", "answer_correctness"));
        assert!((a.delta_points - 20.0).abs() < 1e-9 && a.recent_n == 22 && a.baseline_n == 25);
        assert_eq!(d.groups_checked, 2, "the stable client was checked and did not alert");
    }

    #[test]
    fn exactly_the_threshold_does_not_alert_and_just_over_does() {
        let mut r = rows("c", "a", "m", false, &[0.8; 20]);
        r.extend(rows("c", "a", "m", true, &[0.7; 20]));
        assert!(detect(&r, &cfg()).alerts.is_empty(), "a 10 point drop is not more than 10");
        let mut r = rows("c", "a", "m", false, &[0.8; 20]);
        r.extend(rows("c", "a", "m", true, &[0.69; 20]));
        assert_eq!(detect(&r, &cfg()).alerts.len(), 1);
    }

    #[test]
    fn too_few_samples_in_either_window_never_alerts_and_is_counted() {
        let mut r = rows("c", "a", "m", false, &[0.9; 19]);
        r.extend(rows("c", "a", "m", true, &[0.1; 30]));
        let d = detect(&r, &cfg());
        assert!(d.alerts.is_empty() && d.groups_insufficient == 1 && d.groups_checked == 0);
        let mut r = rows("c", "a", "m", false, &[0.9; 30]);
        r.extend(rows("c", "a", "m", true, &[0.1; 5]));
        assert!(detect(&r, &cfg()).alerts.is_empty());
        let only_recent = rows("c", "a", "m", true, &[0.1; 30]);
        let d = detect(&only_recent, &cfg());
        assert!(d.alerts.is_empty() && d.groups_insufficient == 1, "no baseline at all is insufficient, not a drop");
    }

    #[test]
    fn an_improvement_is_not_an_alert() {
        let mut r = rows("c", "a", "m", false, &[0.5; 20]);
        r.extend(rows("c", "a", "m", true, &[0.9; 20]));
        assert!(detect(&r, &cfg()).alerts.is_empty());
    }

    #[test]
    fn per_client_counts_partition_the_total() {
        let mut r = Vec::new();
        for (c, n) in [("codex", 7usize), ("claude_code", 11), ("", 3)] {
            r.extend(rows(c, "a", "m", true, &vec![0.5; n]));
            r.extend(rows(c, "a", "m", false, &vec![0.5; n]));
        }
        r.push(DriftRow { client: "codex".into(), agent: "a".into(), metric: "m".into(), recent: true, value: f64::NAN });
        let d = detect(&r, &cfg());
        assert_eq!(d.rows_per_client.values().sum::<u32>(), 42, "7+11+3 rows in each window; the non-finite one is not counted");
        assert_eq!(d.rows_per_client["codex"], 14);
        assert_eq!(d.rows_per_client[""], 6, "the unknown client has its own entry");
    }

    #[test]
    fn alerts_are_sorted_and_deterministic_and_metrics_are_independent() {
        let mut r = Vec::new();
        for (c, a, m) in [("z", "a", "m1"), ("a", "b", "m2"), ("a", "a", "m2"), ("a", "a", "m1")] {
            r.extend(rows(c, a, m, false, &[0.9; 20]));
            r.extend(rows(c, a, m, true, &[0.5; 20]));
        }
        r.extend(rows("a", "a", "m3", false, &[0.9; 20]));
        r.extend(rows("a", "a", "m3", true, &[0.9; 20]));
        let d = detect(&r, &cfg());
        let keys: Vec<_> = d.alerts.iter().map(|x| (x.client.clone(), x.agent.clone(), x.metric.clone())).collect();
        assert_eq!(keys, vec![("a".into(), "a".into(), "m1".into()), ("a".into(), "a".into(), "m2".into()),
                              ("a".into(), "b".into(), "m2".into()), ("z".into(), "a".into(), "m1".into())]);
        assert_eq!(detect(&r, &cfg()), d);
    }

    #[test]
    fn a_stricter_config_changes_the_verdict() {
        let mut r = rows("c", "a", "m", false, &[0.8; 5]);
        r.extend(rows("c", "a", "m", true, &[0.7; 5]));
        let strict = DriftCfg { min_samples: 5, threshold_points: 5.0 };
        assert_eq!(detect(&r, &strict).alerts.len(), 1);
        assert!(detect(&r, &cfg()).alerts.is_empty());
    }
}
