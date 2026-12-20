//! Judge drift: a score distribution that moved, a version that scores differently from the one before it, and a provider
//! alias that now answers with another model. Alerts only above the coverage floor, so a quiet judge never cries wolf.

use serde_json::{json, Value};

/// Fewest scored runs of one judge version before its own time series can alarm.
pub const MIN_SCORED: usize = 100;
/// Fewest scored runs on each side of a version-to-version comparison.
pub const MIN_PER_VERSION: usize = 30;
/// A shift of this many points (0-1 scale, so 0.10 is ten points) is an alert.
pub const SHIFT_POINTS: f64 = 0.10;

fn mean(x: &[f64]) -> f64 {
    x.iter().sum::<f64>() / x.len() as f64
}

/// `versions`: `[{version, scores: [0..1 in time order], models: [model ids returned]}]` of one judge. Alerts:
/// `score_shift` (second half of a version's scores vs the first, at least 100 scored), `version_shift` (a version's mean vs
/// the previous version's, at least 30 scored each) and `model_changed` (a version answered by more than one model).
pub fn drift_op(v: &Value) -> Result<Value, String> {
    let versions = v.get("versions").and_then(Value::as_array).ok_or("drift needs 'versions'")?;
    let mut alerts: Vec<Value> = Vec::new();
    let mut prev: Option<(i64, Vec<f64>)> = None;
    let mut sorted: Vec<&Value> = versions.iter().collect();
    sorted.sort_by_key(|x| x.get("version").and_then(Value::as_i64).unwrap_or(0));
    for ver in sorted {
        let n = ver.get("version").and_then(Value::as_i64).unwrap_or(0);
        let scores: Vec<f64> = ver.get("scores").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_f64).collect()).unwrap_or_default();
        if scores.len() >= MIN_SCORED {
            let half = scores.len() / 2;
            let delta = mean(&scores[half..]) - mean(&scores[..half]);
            if delta.abs() >= SHIFT_POINTS - 1e-12 {
                alerts.push(json!({"kind": "score_shift", "version": n, "delta": delta, "scored": scores.len()}));
            }
        }
        if let Some((pn, ps)) = &prev {
            if scores.len() >= MIN_PER_VERSION && ps.len() >= MIN_PER_VERSION {
                let delta = mean(&scores) - mean(ps);
                if delta.abs() >= SHIFT_POINTS - 1e-12 {
                    alerts.push(json!({"kind": "version_shift", "version": n, "against": pn, "delta": delta}));
                }
            }
        }
        let mut models: Vec<String> = ver.get("models").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).filter(|m| !m.is_empty()).map(str::to_string).collect()).unwrap_or_default();
        models.sort();
        models.dedup();
        if models.len() > 1 {
            alerts.push(json!({"kind": "model_changed", "version": n, "models": models}));
        }
        if !scores.is_empty() {
            prev = Some((n, scores));
        }
    }
    Ok(json!({"alerts": alerts, "min_scored": MIN_SCORED, "min_per_version": MIN_PER_VERSION, "shift_points": SHIFT_POINTS}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ver(n: i64, scores: Vec<f64>, models: &[&str]) -> Value {
        json!({"version": n, "scores": scores, "models": models})
    }

    #[test]
    fn a_ten_point_drop_inside_two_hundred_scores_is_flagged_and_a_stable_judge_is_not() {
        let mut s = vec![0.80; 100];
        s.extend(vec![0.68; 100]);
        let r = drift_op(&json!({"versions": [ver(1, s, &["m"])]})).unwrap();
        assert_eq!(r["alerts"][0]["kind"], "score_shift");
        let calm = (0..200).map(|i| if i % 2 == 0 { 0.8 } else { 0.78 }).collect::<Vec<_>>();
        assert!(drift_op(&json!({"versions": [ver(1, calm, &["m"])]})).unwrap()["alerts"].as_array().unwrap().is_empty());
    }

    #[test]
    fn below_the_coverage_floor_nothing_alarms() {
        let mut s = vec![0.9; 40];
        s.extend(vec![0.1; 40]);
        assert!(drift_op(&json!({"versions": [ver(1, s, &["m"])]})).unwrap()["alerts"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_new_version_that_scores_differently_and_a_changed_model_alias_are_flagged() {
        let r = drift_op(&json!({"versions": [ver(1, vec![0.8; 40], &["m-1"]), ver(2, vec![0.6; 40], &["m-1", "m-2"])]})).unwrap();
        let kinds: Vec<&str> = r["alerts"].as_array().unwrap().iter().map(|a| a["kind"].as_str().unwrap()).collect();
        assert!(kinds.contains(&"version_shift") && kinds.contains(&"model_changed"));
    }
}
