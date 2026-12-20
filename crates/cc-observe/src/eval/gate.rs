//! Regression gate for CI (evaluation v2, phase E6).
//!
//! Compares a candidate run against a baseline run, metric by metric, and answers with one verdict per metric and an
//! overall verdict plus a deterministic exit code. Everything statistical is decided here; Python and the dashboard only
//! format the answer.
//!
//! Method (documented in docs/eval.md, "Regression gate"):
//! * Items are paired by `item_id`; only items scored in BOTH runs enter a metric's test. Deltas are `candidate - baseline`.
//! * Interval: percentile bootstrap (1000 resamples, 95%) of the mean delta with a fixed seed, so the same inputs always
//!   give the same answer.
//! * Test: exact two-sided sign test on the non-zero deltas. A metric is *significant* only when its 95% interval excludes
//!   zero AND its sign-test p-value, corrected across the metrics compared (Holm-Bonferroni, so that checking many
//!   metrics does not inflate false alarms), is below `alpha`. The interval itself is not widened by the correction.
//! * Effect size: a significant change counts only when it is larger than `effect_size` (improvements) or than the
//!   metric's `max_regression` (regressions, default `effect_size`). A real but tiny change is `unchanged`.
//! * Minimum items: fewer than `min_items` pairs is `not_enough_data`; no verdict is claimed from it.
//! * `unchanged` means "no significant change larger than the effect size was found", not "proven equal".
//! * Judge-scored metrics are compared only when both runs used the same set of (judge model, rubric id, rubric version);
//!   otherwise the metric is `not_comparable` with the reason. Dataset hashes must match too. Nothing is mixed silently.
//!
//! Output is ids, metric names, numbers and codes. No prompt, output or judge reason text enters or leaves here.

use std::collections::{BTreeMap, BTreeSet};

use serde_json::{json, Value};

use super::compare::sign_test_p;
use super::score::bootstrap_ci;
use super::DEFAULT_SEED;

/// Default minimum paired items for a verdict.
pub const DEFAULT_MIN_ITEMS: u32 = 10;
/// Default smallest change that matters (scores are 0..1).
pub const DEFAULT_EFFECT_SIZE: f64 = 0.05;
/// Default family-wise significance level.
pub const DEFAULT_ALPHA: f64 = 0.05;
/// Most regressed items listed per metric (the total is always reported).
pub const MAX_LISTED_ITEMS: usize = 50;
/// Exit code: nothing regressed.
pub const EXIT_PASS: u8 = 0;
/// Exit code: a metric regressed or fell under its floor.
pub const EXIT_REGRESSED: u8 = 1;
/// Exit code: the inputs could not be compared (and the policy fails on that).
pub const EXIT_NOT_COMPARABLE: u8 = 2;
/// Exit code: a required metric had too few items. (3, a capped run, is added by the CLI.)
pub const EXIT_NOT_ENOUGH_DATA: u8 = 4;

/// Paired items below which no sign test can reach significance at alpha 0.05 (six all-one-way pairs give p = 0.031).
pub const SIGNIFICANCE_FLOOR: u32 = 6;

const POLICY_KEYS: [&str; 10] = [
    "version", "min_items", "effect_size", "alpha", "floors", "max_regression", "required_metrics", "fail_on_not_comparable",
    "small_sample_guard", "$schema",
];

/// A validated gate policy.
#[derive(Debug, Clone, PartialEq)]
pub struct Policy {
    /// Minimum paired items per metric.
    pub min_items: u32,
    /// Smallest change that matters.
    pub effect_size: f64,
    /// Family-wise significance level.
    pub alpha: f64,
    /// Absolute floor on the candidate mean, per metric.
    pub floors: BTreeMap<String, f64>,
    /// Largest tolerated significant drop per metric (`*` is the default for the rest).
    pub max_regression: BTreeMap<String, f64>,
    /// Metrics that must reach a verdict (`*` = every metric seen).
    pub required: Vec<String>,
    /// Whether a metric that cannot be compared fails the gate (exit 2).
    pub fail_on_not_comparable: bool,
    /// Opt-in: below SIGNIFICANCE_FLOOR paired items a pass-to-fail flip or a mean drop of at least `effect_size` counts as
    /// regressed, as does a baseline-scored item the candidate left unscored (no significance claim is possible there). Never lowers `min_items`; off by default.
    pub small_sample_guard: bool,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            min_items: DEFAULT_MIN_ITEMS,
            effect_size: DEFAULT_EFFECT_SIZE,
            alpha: DEFAULT_ALPHA,
            floors: BTreeMap::new(),
            max_regression: BTreeMap::new(),
            required: Vec::new(),
            fail_on_not_comparable: true,
            small_sample_guard: false,
        }
    }
}

fn unit_map(v: Option<&Value>, key: &str) -> Result<BTreeMap<String, f64>, String> {
    match v {
        None | Some(Value::Null) => Ok(BTreeMap::new()),
        Some(Value::Object(o)) => o
            .iter()
            .map(|(k, x)| match x.as_f64() {
                Some(f) if f.is_finite() && (0.0..=1.0).contains(&f) && !k.is_empty() => Ok((k.clone(), f)),
                _ => Err(format!("policy.{key}['{k}'] must be a number from 0 to 1")),
            })
            .collect(),
        _ => Err(format!("policy.{key} must be an object of metric name -> number")),
    }
}

/// Validate a policy object. Unknown keys are refused (a typo must not silently weaken a gate). `null` or absent gives the
/// defaults.
pub fn parse_policy(v: Option<&Value>) -> Result<Policy, String> {
    let mut p = Policy::default();
    let o = match v {
        None | Some(Value::Null) => return Ok(p),
        Some(Value::Object(o)) => o,
        _ => return Err("policy must be an object".into()),
    };
    if let Some(k) = o.keys().find(|k| !POLICY_KEYS.contains(&k.as_str())) {
        return Err(format!("policy has an unknown key '{k}' (allowed: {})", POLICY_KEYS.join(", ")));
    }
    if let Some(x) = o.get("version") {
        if x.as_u64() != Some(1) {
            return Err("policy.version must be 1".into());
        }
    }
    if let Some(x) = o.get("min_items") {
        p.min_items = x
            .as_u64()
            .filter(|n| (2..=1_000_000).contains(n))
            .ok_or("policy.min_items must be a whole number from 2 to 1000000")? as u32;
    }
    if let Some(x) = o.get("effect_size") {
        p.effect_size = x.as_f64().filter(|f| (0.0..=1.0).contains(f)).ok_or("policy.effect_size must be a number from 0 to 1")?;
    }
    if let Some(x) = o.get("alpha") {
        p.alpha = x.as_f64().filter(|f| *f >= 0.001 && *f <= 0.2).ok_or("policy.alpha must be a number from 0.001 to 0.2")?;
    }
    p.floors = unit_map(o.get("floors"), "floors")?;
    p.max_regression = unit_map(o.get("max_regression"), "max_regression")?;
    if let Some(x) = o.get("required_metrics") {
        let arr = x.as_array().ok_or("policy.required_metrics must be a list of metric names")?;
        for m in arr {
            p.required.push(
                m.as_str().filter(|s| !s.is_empty()).ok_or("policy.required_metrics must be a list of metric names")?.to_string(),
            );
        }
    }
    if let Some(x) = o.get("fail_on_not_comparable") {
        p.fail_on_not_comparable = x.as_bool().ok_or("policy.fail_on_not_comparable must be true or false")?;
    }
    if let Some(x) = o.get("small_sample_guard") {
        p.small_sample_guard = x.as_bool().ok_or("policy.small_sample_guard must be true or false")?;
    }
    Ok(p)
}

#[derive(Debug, Clone)]
struct Cell {
    value: Option<f64>,
    pass: Option<bool>,
    judge: String,
}

type Side = BTreeMap<String, BTreeMap<String, Cell>>;

fn side(v: Option<&Value>, what: &str) -> Result<Side, String> {
    let arr = v.and_then(Value::as_array).ok_or_else(|| format!("'{what}' must be an array of score rows"))?;
    let mut out: Side = BTreeMap::new();
    for r in arr {
        let item = r.get("item_id").and_then(Value::as_str).ok_or("score row needs a string 'item_id'")?;
        let metric = r.get("metric").and_then(Value::as_str).ok_or("score row needs a string 'metric'")?;
        let value = match r.get("value") {
            None | Some(Value::Null) => None,
            Some(x) => Some(x.as_f64().ok_or("score row 'value' must be a number or null")?).filter(|f| f.is_finite()),
        };
        let s = |k: &str| match r.get(k) {
            None | Some(Value::Null) => String::new(),
            Some(Value::String(t)) => t.clone(),
            Some(x) => x.to_string(),
        };
        let judge = format!("{} / {} v{}", s("judge_model"), s("rubric_id"), s("rubric_version"));
        let cell = Cell { value, pass: r.get("pass").and_then(Value::as_bool), judge };
        if out.entry(metric.into()).or_default().insert(item.into(), cell).is_some() {
            return Err(format!("duplicate_row: metric {metric}, item {item}"));
        }
    }
    Ok(out)
}

fn judges(m: &BTreeMap<String, Cell>) -> BTreeSet<String> {
    m.values().filter(|c| c.value.is_some()).map(|c| c.judge.clone()).collect()
}

fn mean(xs: impl Iterator<Item = f64>) -> Option<f64> {
    let v: Vec<f64> = xs.collect();
    (!v.is_empty()).then(|| v.iter().sum::<f64>() / v.len() as f64)
}

struct Row {
    metric: String,
    verdict: &'static str,
    reason: String,
    detail: String,
    n: u32,
    base_mean: Option<f64>,
    cand_mean: Option<f64>,
    delta: Option<f64>,
    ci: Option<(f64, f64)>,
    p_sign: Option<f64>,
    p_adj: Option<f64>,
    judge_base: String,
    judge_cand: String,
    items: Vec<Value>,
    items_total: usize,
    flips: usize,
    unscored: usize,
    tested: bool,
}

fn judge_text(s: &BTreeSet<String>) -> String {
    s.iter().cloned().collect::<Vec<_>>().join("; ")
}

/// Run the gate. `v`: `base` and `cand` score rows (`item_id`, `metric`, `value`, optional `pass`, `judge_model`,
/// `rubric_id`, `rubric_version`), `base_hash` and `cand_hash` (dataset set hashes), optional `policy` and `seed`.
pub fn run(v: &Value) -> Result<Value, String> {
    let policy = parse_policy(v.get("policy"))?;
    let (base, cand) = (side(v.get("base"), "base")?, side(v.get("cand"), "cand")?);
    let hash = |k: &str| v.get(k).and_then(Value::as_str).map(str::to_string).ok_or_else(|| format!("'{k}' must be a string"));
    let (bh, ch) = (hash("base_hash")?, hash("cand_hash")?);
    let seed = v.get("seed").and_then(Value::as_u64).unwrap_or(DEFAULT_SEED);
    let metrics: BTreeSet<&String> = base.keys().chain(cand.keys()).collect();
    let empty = BTreeMap::new();
    let mut rows: Vec<Row> = Vec::new();
    for metric in metrics {
        let (bm, cm) = (base.get(metric.as_str()), cand.get(metric.as_str()));
        let (jb, jc) = (judges(bm.unwrap_or(&empty)), judges(cm.unwrap_or(&empty)));
        let mut row = Row {
            metric: metric.clone(),
            verdict: "not_comparable",
            reason: String::new(),
            detail: String::new(),
            n: 0,
            base_mean: bm.and_then(|m| mean(m.values().filter_map(|c| c.value))),
            cand_mean: cm.and_then(|m| mean(m.values().filter_map(|c| c.value))),
            delta: None,
            ci: None,
            p_sign: None,
            p_adj: None,
            judge_base: judge_text(&jb),
            judge_cand: judge_text(&jc),
            items: Vec::new(),
            items_total: 0,
            flips: 0,
            unscored: 0,
            tested: false,
        };
        if bh != ch {
            row.reason = "dataset_mismatch".into();
            row.detail = "the runs used different dataset content".into();
        } else if bm.is_none() {
            row.reason = "metric_missing_in_baseline".into();
            row.detail = "the baseline run has no scores for this metric".into();
        } else if cm.is_none() {
            row.reason = "metric_missing_in_candidate".into();
            row.detail = "the candidate run has no scores for this metric".into();
        } else if jb != jc {
            row.reason = "judge_changed".into();
            row.detail = format!("judge or rubric differs: baseline [{}] vs candidate [{}]", row.judge_base, row.judge_cand);
        } else {
            let (bm, cm) = (bm.unwrap_or(&empty), cm.unwrap_or(&empty));
            let mut deltas = Vec::new();
            let mut listed: Vec<(f64, String, &'static str)> = Vec::new();
            for (id, b) in bm {
                let Some(c) = cm.get(id) else { continue };
                match (b.value, c.value) {
                    (Some(x), Some(y)) => {
                        let d = y - x;
                        deltas.push(d);
                        let flip = b.pass == Some(true) && c.pass == Some(false);
                        row.flips += usize::from(flip);
                        if d < 0.0 && (flip || -d > policy.effect_size) {
                            listed.push((d, id.clone(), if flip { "pass_to_fail" } else { "score_drop" }));
                        }
                    }
                    (Some(_), None) => {
                        row.unscored += 1;
                        listed.push((-1.0, id.clone(), "unscored_in_candidate"))
                    }
                    _ => {}
                }
            }
            listed.sort_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
            row.items_total = listed.len();
            row.items = listed.iter().take(MAX_LISTED_ITEMS).map(|(d, id, why)| json!({"item_id": id, "delta": d, "reason": why})).collect();
            row.n = deltas.len() as u32;
            if row.n < policy.min_items && policy.small_sample_guard && row.n < SIGNIFICANCE_FLOOR && row.unscored > 0 {
                // a scored baseline item the candidate could not score is a loss the guard never lets pass
                row.verdict = "regressed";
                row.reason = "small_sample_guard".into();
                row.detail = format!("{} item(s) scored in the baseline were unscored in the candidate ({} paired)", row.unscored, row.n);
            } else if row.n < policy.min_items {
                row.verdict = "not_enough_data";
                row.reason = "too_few_items".into();
                row.detail = format!("{} paired item(s) scored in both runs; the policy needs {}", row.n, policy.min_items);
            } else {
                let m = deltas.iter().sum::<f64>() / deltas.len() as f64;
                row.delta = Some(m);
                row.ci = bootstrap_ci(&deltas, seed);
                let pos = deltas.iter().filter(|d| **d > 0.0).count() as u32;
                let neg = deltas.iter().filter(|d| **d < 0.0).count() as u32;
                row.p_sign = Some(sign_test_p(pos, neg));
                row.tested = true;
                row.verdict = "unchanged"; // refined below once the p-values are corrected across metrics
            }
        }
        rows.push(row);
    }
    // Holm-Bonferroni over the metrics that were tested
    let mut tested: Vec<usize> = (0..rows.len()).filter(|i| rows[*i].tested).collect();
    tested.sort_by(|a, b| {
        rows[*a].p_sign.unwrap_or(1.0).total_cmp(&rows[*b].p_sign.unwrap_or(1.0)).then_with(|| rows[*a].metric.cmp(&rows[*b].metric))
    });
    let m = tested.len();
    let mut running = 0.0f64;
    for (rank, i) in tested.iter().enumerate() {
        running = running.max(((m - rank) as f64 * rows[*i].p_sign.unwrap_or(1.0)).min(1.0));
        rows[*i].p_adj = Some(running);
    }
    let allowed = |metric: &str| {
        policy.max_regression.get(metric).or_else(|| policy.max_regression.get("*")).copied().unwrap_or(policy.effect_size)
    };
    for r in rows.iter_mut().filter(|r| r.tested) {
        let (d, (lo, hi)) = (r.delta.unwrap_or(0.0), r.ci.unwrap_or((0.0, 0.0)));
        let sig = r.p_adj.is_some_and(|p| p < policy.alpha);
        r.detail = format!("mean {d:+.3}, 95% interval [{lo:+.3}, {hi:+.3}], corrected p {:.4}", r.p_adj.unwrap_or(1.0));
        if policy.small_sample_guard && r.n < SIGNIFICANCE_FLOOR && (r.flips > 0 || r.unscored > 0 || (d < 0.0 && -d >= policy.effect_size)) {
            r.verdict = "regressed";
            r.reason = "small_sample_guard".into();
            r.detail = format!(
                "{} paired item(s), too few for a significance test: {} pass-to-fail flip(s), {} unscored in the candidate, mean {d:+.3} (guard: a flip, an unscored item or a drop of {} counts)",
                r.n, r.flips, r.unscored, policy.effect_size
            );
        } else if sig && hi < 0.0 && -d > allowed(&r.metric) {
            r.verdict = "regressed";
            r.reason = "significant_drop".into();
        } else if sig && lo > 0.0 && d > policy.effect_size {
            r.verdict = "improved";
            r.reason = "significant_gain".into();
        } else if sig && (hi < 0.0 || lo > 0.0) {
            r.reason = "change_below_effect_size".into();
        } else if (hi < 0.0 || lo > 0.0) && !sig {
            r.reason = "not_confirmed".into(); // the interval excludes zero but the corrected sign test does not confirm it
        } else if lo == 0.0 && hi == 0.0 {
            r.reason = "no_difference".into();
        } else {
            r.reason = "within_noise".into();
        }
    }
    let seen: Vec<String> = rows.iter().map(|r| r.metric.clone()).collect();
    let is_required = |m: &str| policy.required.iter().any(|r| r == "*" || r == m);
    let mut reasons: Vec<Value> = Vec::new();
    let (mut regressed, mut nc, mut ned) = (false, false, false);
    let mut out_rows = Vec::new();
    for r in &rows {
        let floor = policy.floors.get(&r.metric).copied();
        let floor_ok = match (floor, r.cand_mean) {
            (None, _) => None,
            (Some(f), Some(c)) => Some(c >= f),
            (Some(_), None) => Some(false),
        };
        let required = is_required(&r.metric);
        match r.verdict {
            "regressed" => {
                regressed = true;
                reasons.push(json!({"metric": r.metric, "code": "regressed", "message": format!("{}: {}", r.metric, r.detail), "blocking": true}));
            }
            "not_comparable" => {
                let blocking = policy.fail_on_not_comparable || required;
                nc |= blocking;
                reasons.push(json!({"metric": r.metric, "code": r.reason, "message": format!("{}: {}", r.metric, r.detail), "blocking": blocking}));
            }
            "not_enough_data" => {
                ned |= required;
                reasons.push(json!({"metric": r.metric, "code": r.reason, "message": format!("{}: {}", r.metric, r.detail), "blocking": required}));
            }
            _ => {}
        }
        if floor_ok == Some(false) {
            regressed = true;
            let shown = r.cand_mean.map_or("not measurable".to_string(), |c| format!("{c:.3}"));
            reasons.push(json!({"metric": r.metric, "code": "below_floor",
                "message": format!("{}: candidate mean {shown} is below the floor {}", r.metric, floor.unwrap_or(0.0)), "blocking": true}));
        }
        out_rows.push(json!({
            "metric": r.metric, "verdict": r.verdict, "reason": r.reason, "detail": r.detail, "paired_n": r.n,
            "base_mean": r.base_mean, "cand_mean": r.cand_mean, "delta": r.delta,
            "ci_low": r.ci.map(|c| c.0), "ci_high": r.ci.map(|c| c.1), "p_sign": r.p_sign, "p_corrected": r.p_adj,
            "floor": floor, "floor_ok": floor_ok, "max_regression": allowed(&r.metric), "required": required,
            "judge_base": r.judge_base, "judge_cand": r.judge_cand,
            "regressed_items": r.items, "regressed_items_total": r.items_total}));
    }
    for want in policy.required.iter().filter(|w| *w != "*" && !seen.contains(w)) {
        nc = true;
        reasons.push(json!({"metric": want, "code": "required_metric_missing",
            "message": format!("{want}: required by the policy but neither run scored it"), "blocking": true}));
        out_rows.push(json!({"metric": want, "verdict": "not_comparable", "reason": "required_metric_missing",
            "detail": "required by the policy but neither run scored it", "paired_n": 0, "required": true,
            "regressed_items": [], "regressed_items_total": 0}));
    }
    let (code, name) = if nc {
        (EXIT_NOT_COMPARABLE, "not_comparable")
    } else if regressed {
        (EXIT_REGRESSED, "regressed")
    } else if ned {
        (EXIT_NOT_ENOUGH_DATA, "not_enough_data")
    } else {
        (EXIT_PASS, "pass")
    };
    let count = |name: &str| rows.iter().filter(|r| r.verdict == name).count();
    Ok(json!({
        "verdict": name, "exit_code": code, "metrics": out_rows, "reasons": reasons,
        "counts": {"improved": count("improved"), "unchanged": count("unchanged"), "regressed": count("regressed"),
                   "not_enough_data": count("not_enough_data"), "not_comparable": count("not_comparable")},
        "policy": policy_json(&policy),
        "method": {"pairing": "item_id", "interval": "paired percentile bootstrap, 1000 resamples, 95%",
                   "test": "exact two-sided sign test on non-zero deltas",
                   "correction": "Holm-Bonferroni across the metrics tested (the interval is not widened)", "seed": seed,
                   "dataset_hash": ch}}))
}

fn policy_json(p: &Policy) -> Value {
    json!({"min_items": p.min_items, "effect_size": p.effect_size, "alpha": p.alpha, "floors": p.floors,
        "max_regression": p.max_regression, "required_metrics": p.required, "fail_on_not_comparable": p.fail_on_not_comparable,
        "small_sample_guard": p.small_sample_guard})
}

/// `gate_policy` op: validate a policy and return it with the defaults filled in.
pub fn policy_op(v: &Value) -> Result<Value, String> {
    Ok(policy_json(&parse_policy(v.get("policy"))?))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rows(metric: &str, vals: &[f64], judge: &str) -> Vec<Value> {
        vals.iter()
            .enumerate()
            .map(|(i, v)| {
                json!({"item_id": format!("i{i:02}"), "metric": metric, "value": v, "pass": *v >= 0.5,
                    "judge_model": judge, "rubric_id": "r", "rubric_version": 1})
            })
            .collect()
    }
    fn gate(base: Vec<Value>, cand: Vec<Value>, policy: Value) -> Value {
        run(&json!({"base": base, "cand": cand, "base_hash": "h", "cand_hash": "h", "policy": policy})).unwrap()
    }
    fn m0(g: &Value) -> &Value {
        &g["metrics"][0]
    }

    #[test]
    fn identical_runs_pass_and_are_unchanged() {
        let r = rows("a", &[1.0; 20], "j");
        let g = gate(r.clone(), r, json!({}));
        assert_eq!((g["verdict"].as_str(), g["exit_code"].as_u64()), (Some("pass"), Some(0)));
        assert_eq!(m0(&g)["verdict"], "unchanged");
    }

    #[test]
    fn a_significant_drop_regresses_and_lists_items() {
        let mut c = vec![1.0; 20];
        for x in c.iter_mut().take(6) {
            *x = 0.0;
        }
        let g = gate(rows("a", &[1.0; 20], "j"), rows("a", &c, "j"), json!({}));
        assert_eq!(g["exit_code"], 1);
        assert_eq!(m0(&g)["verdict"], "regressed");
        assert_eq!(m0(&g)["regressed_items_total"], 6);
        assert_eq!(m0(&g)["regressed_items"][0]["reason"], "pass_to_fail");
        assert_eq!(m0(&g)["regressed_items"][0]["item_id"], "i00");
    }

    #[test]
    fn a_drop_inside_the_tolerance_is_not_blocked() {
        let base = rows("a", &[1.0; 40], "j");
        let mut c = vec![1.0; 40];
        for x in c.iter_mut().take(8) {
            *x = 0.9;
        }
        // mean drop 0.02: significant by the sign test but below the 0.05 effect size
        let g = gate(base.clone(), rows("a", &c, "j"), json!({}));
        assert_eq!(m0(&g)["verdict"], "unchanged");
        assert_eq!(m0(&g)["reason"], "change_below_effect_size");
        let g = gate(base, rows("a", &c, "j"), json!({"max_regression": {"*": 0.0}}));
        assert_eq!(m0(&g)["verdict"], "regressed");
    }

    #[test]
    fn reasons_tell_identical_from_unconfirmed_from_noise() {
        let r = rows("a", &[1.0; 20], "j");
        assert_eq!(m0(&gate(r.clone(), r, json!({})))["reason"], "no_difference");
        // 4 drops of 20: the interval excludes zero but the sign test (p 0.125) does not confirm it
        let mut c = vec![1.0; 20];
        for x in c.iter_mut().take(4) {
            *x = 0.0;
        }
        let g = gate(rows("a", &[1.0; 20], "j"), rows("a", &c, "j"), json!({}));
        assert_eq!((m0(&g)["verdict"].as_str(), m0(&g)["reason"].as_str()), (Some("unchanged"), Some("not_confirmed")));
    }

    #[test]
    fn tiny_n_is_not_enough_data_and_exit_4_only_when_required() {
        let (b, c) = (rows("a", &[1.0; 4], "j"), rows("a", &[0.0; 4], "j"));
        let g = gate(b.clone(), c.clone(), json!({}));
        assert_eq!((m0(&g)["verdict"].as_str(), g["exit_code"].as_u64()), (Some("not_enough_data"), Some(0)));
        let g = gate(b, c, json!({"required_metrics": ["a"]}));
        assert_eq!((g["verdict"].as_str(), g["exit_code"].as_u64()), (Some("not_enough_data"), Some(4)));
    }

    #[test]
    fn judge_or_rubric_change_is_not_comparable() {
        let g = gate(rows("a", &[1.0; 20], "j1"), rows("a", &[1.0; 20], "j2"), json!({}));
        assert_eq!(
            (m0(&g)["verdict"].as_str(), m0(&g)["reason"].as_str(), g["exit_code"].as_u64()),
            (Some("not_comparable"), Some("judge_changed"), Some(2))
        );
        let g = gate(rows("a", &[1.0; 20], "j1"), rows("a", &[1.0; 20], "j2"), json!({"fail_on_not_comparable": false}));
        assert_eq!(g["exit_code"], 0);
        let mut c = rows("a", &[1.0; 20], "j");
        for r in c.iter_mut() {
            r["rubric_version"] = json!(2);
        }
        assert_eq!(m0(&gate(rows("a", &[1.0; 20], "j"), c, json!({})))["reason"], "judge_changed");
    }

    #[test]
    fn dataset_mismatch_and_missing_metric_are_not_comparable() {
        let r = rows("a", &[1.0; 12], "j");
        let g = run(&json!({"base": r, "cand": r, "base_hash": "x", "cand_hash": "y"})).unwrap();
        assert_eq!((m0(&g)["reason"].as_str(), g["exit_code"].as_u64()), (Some("dataset_mismatch"), Some(2)));
        let g = gate(r.clone(), r, json!({"required_metrics": ["zzz"]}));
        assert_eq!(g["exit_code"], 2);
    }

    #[test]
    fn floors_fail_even_without_a_regression() {
        let r = rows("a", &[0.6; 20], "j");
        let g = gate(r.clone(), r, json!({"floors": {"a": 0.8}}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["floor_ok"].as_bool()), (Some(1), Some(false)));
    }

    #[test]
    fn holm_correction_makes_borderline_metrics_stricter() {
        // 6 drops of 12 give p ~ 0.031: significant alone, not once three metrics are checked together
        let drops = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0];
        let base: Vec<Value> = ["a", "b", "c"].iter().flat_map(|m| rows(m, &[1.0; 12], "j")).collect();
        let cand: Vec<Value> = ["a", "b", "c"].iter().flat_map(|m| rows(m, &drops, "j")).collect();
        let g = gate(base, cand, json!({"min_items": 10}));
        assert!(m0(&g)["p_corrected"].as_f64().unwrap() > 0.05);
        assert_eq!(g["exit_code"], 0);
        let g = gate(rows("a", &[1.0; 12], "j"), rows("a", &drops, "j"), json!({}));
        assert_eq!(g["exit_code"], 1);
    }

    #[test]
    fn deterministic_and_policy_rejects_unknown_keys() {
        let (b, c) = (rows("a", &[1.0; 20], "j"), rows("a", &[0.7; 20], "j"));
        assert_eq!(gate(b.clone(), c.clone(), json!({})), gate(b, c, json!({})));
        assert!(parse_policy(Some(&json!({"min_item": 3}))).unwrap_err().contains("unknown key"));
        assert!(parse_policy(Some(&json!({"min_items": 1}))).is_err());
        assert!(parse_policy(Some(&json!({"floors": {"a": 2}}))).is_err());
        assert!(parse_policy(Some(&json!({"required_metrics": [1]}))).is_err());
        assert_eq!(parse_policy(None).unwrap(), Policy::default());
    }

    fn guard(base: &[f64], cand: &[f64], extra: Value) -> Value {
        let mut pol = json!({"min_items": 2, "small_sample_guard": true});
        pol.as_object_mut().unwrap().extend(extra.as_object().cloned().unwrap_or_default());
        gate(rows("a", base, "j"), rows("a", cand, "j"), pol)
    }

    #[test]
    fn the_small_sample_guard_is_off_by_default_and_validated() {
        assert!(!parse_policy(None).unwrap().small_sample_guard);
        assert!(parse_policy(Some(&json!({"small_sample_guard": "yes"}))).is_err());
        assert_eq!(policy_op(&json!({"policy": {"small_sample_guard": true}})).unwrap()["small_sample_guard"], true);
        // off: three cases that all collapse stay a pass, as before
        let g = gate(rows("a", &[1.0; 3], "j"), rows("a", &[0.0; 3], "j"), json!({"min_items": 2}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["verdict"].as_str()), (Some(0), Some("unchanged")));
    }

    #[test]
    fn the_guard_flags_a_flip_or_a_drop_of_the_effect_size_below_six_pairs() {
        for n in 2..=5 {
            let g = guard(&vec![1.0; n], &vec![0.0; n], json!({}));
            assert_eq!((g["exit_code"].as_u64(), m0(&g)["verdict"].as_str(), m0(&g)["reason"].as_str()), (Some(1), Some("regressed"), Some("small_sample_guard")), "n={n}");
        }
        // a drop with no flip (0.9 -> 0.6, both pass): mean drop 0.3 >= effect size 0.05
        let g = guard(&[0.9; 3], &[0.6; 3], json!({}));
        assert_eq!(g["exit_code"], 1);
        // exactly the effect size counts (>=), a little less does not
        let g = guard(&[0.9, 0.9], &[0.85, 0.85], json!({"effect_size": 0.05}));
        assert_eq!(g["exit_code"], 1);
        let g = guard(&[0.9, 0.9], &[0.86, 0.86], json!({"effect_size": 0.05}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["verdict"].as_str()), (Some(0), Some("unchanged")));
        // a flip on one of three with a small mean drop: pass-to-fail alone counts
        let g = guard(&[0.6, 1.0, 1.0], &[0.4, 1.0, 1.0], json!({"effect_size": 0.5}));
        assert_eq!(g["exit_code"], 1);
        // a gain or no change never regresses
        assert_eq!(guard(&[0.5; 4], &[0.9; 4], json!({}))["exit_code"], 0);
        assert_eq!(guard(&[0.9; 4], &[0.9; 4], json!({}))["exit_code"], 0);
    }

    #[test]
    fn the_guard_uses_the_effect_size_not_max_regression_and_keeps_floors() {
        let g = guard(&[0.9; 3], &[0.8; 3], json!({"max_regression": {"a": 0.5}}));
        assert_eq!(g["exit_code"], 1, "max_regression is not consulted below six pairs");
        let g = guard(&[0.9; 3], &[0.8; 3], json!({"effect_size": 0.2, "max_regression": {"a": 0.0}}));
        assert_eq!(g["exit_code"], 0, "a drop under effect_size is not flagged whatever max_regression says");
    }

    #[test]
    fn the_guard_respects_min_items_and_handles_zero_and_one_pair() {
        // fewer pairs than min_items stays not_enough_data (pass unless required), guard or not
        let g = guard(&[1.0; 3], &[0.0; 3], json!({"min_items": 4}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["verdict"].as_str()), (Some(0), Some("not_enough_data")));
        let g = guard(&[1.0; 3], &[0.0; 3], json!({"min_items": 4, "required_metrics": ["*"]}));
        assert_eq!(g["exit_code"], 4);
        // one pair, and zero pairs (candidate unscored): below min_items 2
        let g = guard(&[1.0], &[0.0], json!({"required_metrics": ["*"]}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["verdict"].as_str(), m0(&g)["paired_n"].as_u64()), (Some(4), Some("not_enough_data"), Some(1)));
        let unscored: Vec<Value> = (0..3).map(|i| json!({"item_id": format!("i{i:02}"), "metric": "a", "value": null, "judge_model": "j", "rubric_id": "r", "rubric_version": 1})).collect();
        // no pair at all: the judge sets differ (unscored cells carry none), so the existing not_comparable (exit 2) applies
        let g = gate(rows("a", &[1.0; 3], "j"), unscored, json!({"min_items": 2, "small_sample_guard": true, "required_metrics": ["*"]}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["paired_n"].as_u64()), (Some(2), Some(0)));
    }

    #[test]
    fn at_six_pairs_the_statistical_test_decides_and_the_guard_does_not_add() {
        let g = guard(&[1.0; 6], &[0.0; 6], json!({}));
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["reason"].as_str()), (Some(1), Some("significant_drop")));
        // six pairs, a tiny drop, a pass-to-fail on none: no significance, not flagged by the guard
        let g = guard(&[0.9; 6], &[0.89; 6], json!({}));
        assert_eq!(g["exit_code"], 0);
        // six pairs with one flip but a sign test that cannot confirm: the guard does not apply at six
        let g = guard(&[1.0, 1.0, 1.0, 1.0, 1.0, 0.6], &[1.0, 1.0, 1.0, 1.0, 1.0, 0.4], json!({}));
        assert_eq!(g["exit_code"], 0);
    }

    #[test]
    fn the_guard_needs_a_real_drop_when_effect_size_is_zero() {
        let z = json!({"effect_size": 0.0});
        // identical runs, and a mean change of exactly zero, are not regressions
        assert_eq!(guard(&[0.9; 3], &[0.9; 3], z.clone())["exit_code"], 0);
        assert_eq!(guard(&[0.75, 0.5, 0.9], &[0.5, 0.75, 0.9], z.clone())["exit_code"], 0);
        // a tiny real drop is
        let g = guard(&[0.9; 3], &[0.899; 3], z.clone());
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["reason"].as_str()), (Some(1), Some("small_sample_guard")));
        // a pass-to-fail flip regresses whatever the effect size and the mean
        assert_eq!(guard(&[0.6, 1.0, 1.0], &[0.4, 1.0, 1.0], z.clone())["exit_code"], 1);
        assert_eq!(guard(&[0.6, 0.5, 0.5], &[0.4, 0.9, 0.9], z)["exit_code"], 1);
    }

    #[test]
    fn a_scored_baseline_item_unscored_in_the_candidate_cannot_pass_the_guard() {
        let unscored = |i: usize| json!({"item_id": format!("i{i:02}"), "metric": "a", "value": null, "judge_model": "j", "rubric_id": "r", "rubric_version": 1});
        let pol = json!({"min_items": 2, "small_sample_guard": true});
        // 4 scored in both, one scored in the baseline but not in the candidate: n=4 < 6, no drop in the paired mean
        let base = rows("a", &[0.9; 5], "j");
        let mut cand = rows("a", &[0.9; 4], "j");
        cand.push(unscored(4));
        let g = gate(base.clone(), cand.clone(), pol.clone());
        assert_eq!((g["exit_code"].as_u64(), m0(&g)["reason"].as_str()), (Some(1), Some("small_sample_guard")));
        // guard off: unchanged behaviour (passes, as before)
        assert_eq!(gate(base, cand, json!({"min_items": 2})).get("exit_code").and_then(Value::as_u64), Some(0));
        // below min_items it still cannot pass: 1 paired + 1 unscored
        let g = gate(rows("a", &[0.9; 2], "j"), vec![rows("a", &[0.9], "j").remove(0), unscored(1)], pol.clone());
        assert_eq!(g["exit_code"], 1);
        // at six or more paired items the statistical test decides, the guard does not apply
        let mut cand6 = rows("a", &[0.9; 6], "j");
        cand6.push(unscored(6));
        assert_eq!(gate(rows("a", &[0.9; 7], "j"), cand6, pol)["exit_code"], 0);
    }
}
