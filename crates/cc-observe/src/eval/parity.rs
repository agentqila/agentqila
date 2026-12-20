//! Metric parity against another tool's judge scores (Confident AI parity, slice 3): Spearman rank correlation, pass/fail
//! agreement with Cohen's kappa, and the `measured`/`unmeasured` status. Every number is computed here; Python only reads
//! recorded files and calls this. Nothing is `measured` unless the run is live AND the metric has at least [`MIN_LIVE_N`]
//! scored pairs: an offline fixture can never change the status.
//!
//! "Live" is never a caller-supplied flag. A run is live only when its RECORD proves it: every row carries a non-empty
//! `judge_model` and a non-empty `receipt_id` (the provider's own response id of the judge call, with `receipt_at`), all
//! rows name the same judge model, and no receipt id repeats. A `"live": true` in the input is only a claim: without
//! receipts it yields `no_receipts`. Rust cannot see the network, so the receipts are evidence of a recorded run, not a
//! cryptographic proof; the run record the CLI writes keeps them (with both raw outputs) so a reviewer can check them.

use serde_json::{json, Value};

/// Pairs a metric needs in a live run before it may be `measured`.
pub const MIN_LIVE_N: usize = 30;
/// Most rows one call takes.
pub const MAX_ROWS: usize = 100_000;

use std::collections::{BTreeMap, BTreeSet};

use super::calibrate::{cohen_kappa, Weighting};

/// Average ranks (ties share the mean of their positions), 1-based.
fn average_ranks(x: &[f64]) -> Vec<f64> {
    let mut idx: Vec<usize> = (0..x.len()).collect();
    idx.sort_by(|&a, &b| x[a].total_cmp(&x[b]));
    let mut ranks = vec![0.0; x.len()];
    let mut i = 0;
    while i < idx.len() {
        let mut j = i;
        while j + 1 < idx.len() && x[idx[j + 1]] == x[idx[i]] {
            j += 1;
        }
        let avg = (i + j) as f64 / 2.0 + 1.0;
        for &k in &idx[i..=j] {
            ranks[k] = avg;
        }
        i = j + 1;
    }
    ranks
}

/// Spearman rank correlation (Pearson on average ranks). `Err(reason)` when it is not defined.
pub fn spearman(x: &[f64], y: &[f64]) -> Result<f64, &'static str> {
    if x.len() != y.len() {
        return Err("length_mismatch");
    }
    if x.len() < 3 {
        return Err("too_few");
    }
    let (rx, ry) = (average_ranks(x), average_ranks(y));
    let n = x.len() as f64;
    let (mx, my) = (rx.iter().sum::<f64>() / n, ry.iter().sum::<f64>() / n);
    let (mut cov, mut vx, mut vy) = (0.0, 0.0, 0.0);
    for (a, b) in rx.iter().zip(&ry) {
        cov += (a - mx) * (b - my);
        vx += (a - mx) * (a - mx);
        vy += (b - my) * (b - my);
    }
    if vx == 0.0 || vy == 0.0 {
        return Err("zero_variance");
    }
    Ok((cov / (vx * vy).sqrt()).clamp(-1.0, 1.0))
}

#[derive(Default)]
struct Group {
    rows: usize,
    paired: Vec<(f64, f64)>,
    /// (deepeval pass, aq pass) for pairs with both thresholds.
    passes: Vec<(bool, bool)>,
}

/// Seconds of provider clock skew allowed around the run window.
const PROVIDER_SKEW_S: f64 = 300.0;

/// `YYYYMMDD` or `YYYY-MM-DD`: the date suffix of a model snapshot name.
fn is_date(s: &str) -> bool {
    let b = s.as_bytes();
    match b.len() {
        8 => b.iter().all(u8::is_ascii_digit),
        10 => b.iter().enumerate().all(|(i, c)| if i == 4 || i == 7 { *c == b'-' } else { c.is_ascii_digit() }),
        _ => false,
    }
}

/// The reported model is the configured one, or the configured name plus `-latest` or `-<date>` (a snapshot of it).
/// `gpt-4o-mini` is another model, not a snapshot of `gpt-4o`. Case does not matter.
fn model_matches(configured: &str, reported: &str) -> bool {
    let (c, r) = (configured.to_ascii_lowercase(), reported.to_ascii_lowercase());
    match r.strip_prefix(&format!("{c}-")) {
        _ if r == c => true,
        Some(suffix) => suffix == "latest" || is_date(suffix),
        None => false,
    }
}

/// An ISO-8601 / RFC 3339 time with an explicit zone (`2026-12-14T00:00:00Z`, `...+05:30`, optional fraction) as epoch
/// seconds. `None` for anything else (no zone, bad ranges, junk).
fn iso_epoch(t: &str) -> Option<f64> {
    let b = t.as_bytes();
    let num = |from: usize, len: usize| -> Option<i64> {
        let sl = b.get(from..from + len)?;
        sl.iter().all(u8::is_ascii_digit).then(|| sl.iter().fold(0i64, |a, c| a * 10 + i64::from(c - b'0')))
    };
    if b.len() < 20 || b[4] != b'-' || b[7] != b'-' || !matches!(b[10], b'T' | b't' | b' ') || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let (y, mo, d, h, mi, sec) = (num(0, 4)?, num(5, 2)?, num(8, 2)?, num(11, 2)?, num(14, 2)?, num(17, 2)?);
    let leap = (y % 4 == 0 && y % 100 != 0) || y % 400 == 0;
    let dim = [31, if leap { 29 } else { 28 }, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    if !(1..=12).contains(&mo) || d < 1 || d > dim[(mo - 1) as usize] || h > 23 || mi > 59 || sec > 59 {
        return None;
    }
    let mut i = 19;
    let mut frac = 0.0;
    if b[i] == b'.' {
        let start = i + 1;
        i = start;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if i == start {
            return None;
        }
        frac = format!("0.{}", &t[start..i]).parse::<f64>().ok()?;
    }
    let offset = match b.get(i..)? {
        [b'Z'] | [b'z'] => 0,
        [sign @ (b'+' | b'-'), ..] if b.len() == i + 6 && b[i + 3] == b':' => {
            let (oh, om) = (num(i + 1, 2)?, num(i + 4, 2)?);
            if oh > 23 || om > 59 {
                return None;
            }
            let o = oh * 3600 + om * 60;
            if *sign == b'+' { o } else { -o }
        }
        _ => return None,
    };
    // days from civil (Howard Hinnant)
    let y2 = if mo <= 2 { y - 1 } else { y };
    let era = y2.div_euclid(400);
    let yoe = y2 - era * 400;
    let doy = (153 * (mo + if mo > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    Some((days * 86_400 + h * 3600 + mi * 60 + sec - offset) as f64 + frac)
}

/// A provider time as epoch seconds: a number, or a numeric string. `None` for anything else.
fn epoch(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        Value::String(t) => t.trim().parse::<f64>().ok().or_else(|| iso_epoch(t.trim())),
        _ => None,
    }
    .filter(|f| f.is_finite())
}

/// `Ok(())` when the run record proves a live run, else the stable reason it does not. Besides the receipts it checks the
/// reported model against the configured one (`model_mismatch`: equal, or the configured name plus `-latest` or a `-date`
/// snapshot suffix; a row with no configured model fails too), that each receipt time lies in the run window when the record gives one (`receipt_out_of_window`; the provider
/// time with 300 s of skew, the local time exactly), and the caller's `record_modified` verdict (the hash check). These
/// catch edits and accidents, not forgery.
fn live_evidence(rows: &[Value], claimed: bool, v: &Value) -> Result<(), &'static str> {
    let text = |r: &Value, k: &str| r.get(k).and_then(Value::as_str).map(str::trim).filter(|t| !t.is_empty()).map(str::to_string);
    if v.get("record_modified").and_then(Value::as_bool) == Some(true) {
        return Err("record_modified");
    }
    let any_receipt = rows.iter().any(|r| text(r, "receipt_id").is_some());
    if !any_receipt {
        return Err(if claimed { "no_receipts" } else { "not_live" });
    }
    let window = v.get("window").and_then(|w| Some((w.get("start")?.as_f64()?, w.get("end")?.as_f64()?)));
    let mut models = BTreeSet::new();
    let mut ids = BTreeSet::new();
    for r in rows {
        let (Some(id), Some(model)) = (text(r, "receipt_id"), text(r, "judge_model")) else { return Err("missing_receipt") };
        // a live record names the configured model on every row: a row that does not cannot be checked, so it fails
        match text(r, "configured_model") {
            Some(cfg) if model_matches(&cfg, &model) => {}
            _ => return Err("model_mismatch"),
        }
        if let Some((start, end)) = window {
            let provider = r.get("receipt_at").filter(|t| !t.is_null() && t.as_str().map_or(true, |s| !s.trim().is_empty()));
            if let Some(t) = provider {
                match epoch(t) {
                    Some(f) if f >= start - PROVIDER_SKEW_S && f <= end + PROVIDER_SKEW_S => {}
                    _ => return Err("receipt_out_of_window"),
                }
            }
            if let Some(l) = r.get("receipt_local_epoch").filter(|t| !t.is_null()) {
                match epoch(l) {
                    Some(f) if f >= start && f <= end => {}
                    _ => return Err("receipt_out_of_window"),
                }
            }
        }
        models.insert(model);
        if !ids.insert(id.to_lowercase()) {
            return Err("duplicate_receipt");
        }
    }
    if models.len() > 1 {
        return Err("judge_not_pinned");
    }
    Ok(())
}

fn score_field(r: &Value, key: &str) -> Result<Option<f64>, String> {
    match r.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(x) => match x.as_f64() {
            Some(f) if f.is_finite() && (0.0..=1.0).contains(&f) => Ok(Some(f)),
            _ => Err(format!("invalid_score: '{key}' must be a number in [0, 1] or null")),
        },
    }
}

/// Parity of recorded scores of two judges, per metric. Input: `{"rows":[{item_id, metric, deepeval_score,
/// deepeval_threshold, aq_score, aq_threshold}], "live": bool}`; a null score is unscored and excluded (counted).
/// Scores and thresholds are in [0, 1] (anything else is `invalid_score`); a null threshold is allowed and leaves the pair
/// out of the pass agreement.
pub fn parity(v: &Value) -> Result<Value, String> {
    let rows = v.get("rows").and_then(Value::as_array).ok_or("invalid_rows: 'rows' must be an array")?;
    if rows.len() > MAX_ROWS {
        return Err(format!("too_many_rows: more than {MAX_ROWS} rows"));
    }
    let claimed = v.get("live").and_then(Value::as_bool).unwrap_or(false);
    let evidence = live_evidence(rows, claimed, v);
    let live = evidence.is_ok();
    // a live run that stopped early (cost ceiling, error) covers only part of the dataset: it is never measured
    let evidence = match evidence {
        Ok(()) if v.get("incomplete").and_then(Value::as_bool) == Some(true) => Err("run_incomplete"),
        other => other,
    };
    let mut groups: BTreeMap<String, Group> = BTreeMap::new();
    let mut seen: BTreeSet<(String, String)> = BTreeSet::new();
    for r in rows {
        let id = r.get("item_id").and_then(Value::as_str).ok_or("invalid_rows: every row needs a string 'item_id'")?;
        let metric = r.get("metric").and_then(Value::as_str).ok_or("invalid_rows: every row needs a string 'metric'")?;
        if !seen.insert((metric.to_string(), id.to_string())) {
            return Err("duplicate_item_id: an item id appears twice under one metric".into());
        }
        let (de, aq) = (score_field(r, "deepeval_score")?, score_field(r, "aq_score")?);
        let (dt, at) = (score_field(r, "deepeval_threshold")?, score_field(r, "aq_threshold")?);
        let g = groups.entry(metric.to_string()).or_default();
        g.rows += 1;
        if let (Some(d), Some(a)) = (de, aq) {
            g.paired.push((d, a));
            // DeepEval's own verdict (an imported run carries one) wins over the threshold comparison
            let dpass = match r.get("deepeval_pass") {
                None | Some(Value::Null) => None,
                Some(Value::Bool(b)) => Some(*b),
                Some(_) => return Err("invalid_rows: 'deepeval_pass' must be a boolean or null".into()),
            };
            if let (Some(dp), Some(at)) = (dpass, at) {
                g.passes.push((dp, a >= at));
            } else if let (Some(dt), Some(at)) = (dt, at) {
                g.passes.push((d >= dt, a >= at));
            }
        }
    }
    let metrics: Vec<Value> = groups
        .iter()
        .map(|(name, g)| {
            let n = g.paired.len();
            let (x, y): (Vec<f64>, Vec<f64>) = g.paired.iter().copied().unzip();
            let sp = spearman(&x, &y);
            let (mut bp, mut dof, mut aof, mut bf) = (0, 0, 0, 0);
            for (d, a) in &g.passes {
                match (d, a) {
                    (true, true) => bp += 1,
                    (true, false) => dof += 1,
                    (false, true) => aof += 1,
                    (false, false) => bf += 1,
                }
            }
            let labels: Vec<(u8, u8)> = g.passes.iter().map(|(d, a)| (u8::from(*d), u8::from(*a))).collect();
            let k = cohen_kappa(&labels, Weighting::None);
            let total = g.passes.len();
            let (status, reason) = if let Err(why) = evidence {
                ("unmeasured", why)
            } else if n < MIN_LIVE_N {
                ("unmeasured", "n_below_30")
            } else if sp.is_err() || k.kappa.is_none() {
                ("measured", "live_n_ok_stat_undefined")
            } else {
                ("measured", "live_n_ok")
            };
            json!({
                "metric": name, "n": n, "n_rows": g.rows, "excluded_unscored": g.rows - n,
                "spearman": sp.ok(), "spearman_reason": sp.err(),
                "pass_agreement": {"n": total, "both_pass": bp, "deepeval_only": dof, "aq_only": aof, "both_fail": bf,
                    "percent": (total > 0).then(|| (bp + bf) as f64 / total as f64)},
                "kappa": k.kappa, "kappa_reason": k.reason,
                "status": status, "status_reason": reason,
            })
        })
        .collect();
    let no_claim = !metrics.iter().any(|m| m["status"] == "measured");
    Ok(json!({"metrics": metrics, "mode": if live { "live" } else { "offline" }, "no_claim": no_claim}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(id: &str, m: &str, de: Value, aq: Value) -> Value {
        json!({"item_id": id, "metric": m, "deepeval_score": de, "deepeval_threshold": 0.5, "aq_score": aq, "aq_threshold": 0.5})
    }
    /// `live == true` stands for a run that really was live: every row gets the judge identity and a distinct call receipt.
    fn run(rows: Vec<Value>, live: bool) -> Result<Value, String> {
        let rows: Vec<Value> = if live { rows.into_iter().map(receipted).collect() } else { rows };
        parity(&json!({"rows": rows, "live": live}))
    }
    fn receipted(mut r: Value) -> Value {
        let id = format!("resp-{}-{}", r["metric"].as_str().unwrap_or(""), r["item_id"].as_str().unwrap_or(""));
        r["judge_model"] = json!("judge-1");
        r["configured_model"] = json!("judge-1");
        r["receipt_id"] = json!(id);
        r["receipt_at"] = json!(null);
        r
    }
    fn status(out: &Value, name: &str) -> (Value, Value) {
        let m = metric(out, name);
        (m["status"].clone(), m["status_reason"].clone())
    }
    fn metric(out: &Value, name: &str) -> Value {
        out["metrics"].as_array().unwrap().iter().find(|m| m["metric"] == name).cloned().unwrap()
    }
    fn near(a: &Value, b: f64) {
        assert!((a.as_f64().expect("a number") - b).abs() < 1e-9, "{a} vs {b}");
    }

    #[test]
    fn parity_identical_scores_spearman_one() {
        let rows = (0..6).map(|i| row(&format!("i{i}"), "m", json!(i as f64 / 10.0), json!(i as f64 / 10.0))).collect();
        near(&metric(&run(rows, false).unwrap(), "m")["spearman"], 1.0);
    }

    #[test]
    fn spearman_hand_values() {
        // x=[1..5]/10, y=[2,1,4,3,5]/10: sum d^2 = 4, rho = 1 - 6*4/(5*24) = 0.8
        let ys = [0.2, 0.1, 0.4, 0.3, 0.5];
        let rows = (0..5).map(|i| row(&format!("i{i}"), "m", json!((i as f64 + 1.0) / 10.0), json!(ys[i]))).collect();
        near(&metric(&run(rows, false).unwrap(), "m")["spearman"], 0.8);
        // ties, average ranks: x ranks [1,2.5,2.5,4], y ranks [1,2,3,4]; cov 4.5, vx 4.5, vy 5 -> 4.5/sqrt(22.5) = 3/sqrt(10)
        let xs = [0.1, 0.2, 0.2, 0.3];
        let rows = (0..4).map(|i| row(&format!("i{i}"), "m", json!(xs[i]), json!((i as f64 + 1.0) / 10.0))).collect();
        near(&metric(&run(rows, false).unwrap(), "m")["spearman"], 3.0 / 10f64.sqrt());
        // perfectly reversed -> -1
        let rows = (0..4).map(|i| row(&format!("i{i}"), "m", json!(i as f64 / 10.0), json!(1.0 - i as f64 / 10.0))).collect();
        near(&metric(&run(rows, false).unwrap(), "m")["spearman"], -1.0);
    }

    #[test]
    fn undefined_cases_are_null_with_a_reason_never_nan() {
        let c = (0..5).map(|i| row(&format!("i{i}"), "m", json!(0.7), json!(i as f64 / 10.0))).collect();
        let m = metric(&run(c, false).unwrap(), "m");
        assert!(m["spearman"].is_null());
        assert_eq!(m["spearman_reason"], json!("zero_variance"));
        let two = vec![row("a", "m", json!(0.1), json!(0.2)), row("b", "m", json!(0.3), json!(0.9))];
        let m = metric(&run(two, false).unwrap(), "m");
        assert!(m["spearman"].is_null());
        assert_eq!(m["spearman_reason"], json!("too_few"));
        assert!(!run(vec![], false).unwrap().to_string().contains("NaN"));
    }

    #[test]
    fn unscored_rows_are_excluded_and_counted() {
        let mut rows: Vec<Value> = (0..5).map(|i| row(&format!("i{i}"), "m", json!(i as f64 / 10.0), json!(i as f64 / 10.0))).collect();
        rows.push(row("n1", "m", Value::Null, json!(0.4)));
        rows.push(row("n2", "m", json!(0.4), Value::Null));
        let m = metric(&run(rows, false).unwrap(), "m");
        assert_eq!((m["n"].clone(), m["n_rows"].clone(), m["excluded_unscored"].clone()), (json!(5), json!(7), json!(2)));
        near(&m["spearman"], 1.0);
    }

    #[test]
    fn duplicate_ids_and_bad_input_are_named_errors() {
        let e = run(vec![row("a", "m", json!(1), json!(1)), row("a", "m", json!(0.2), json!(0.2))], false).unwrap_err();
        assert!(e.starts_with("duplicate_item_id"), "{e}");
        // same id under another metric is fine
        assert!(run(vec![row("a", "m", json!(1), json!(1)), row("a", "k", json!(0.2), json!(0.2))], false).is_ok());
        let e = parity(&json!({"rows": "x"})).unwrap_err();
        assert!(e.starts_with("invalid_rows"), "{e}");
        let e = run(vec![row("a", "m", json!("0.5"), json!(1))], false).unwrap_err();
        assert!(e.starts_with("invalid_score"), "{e}");
        let big: Vec<Value> = (0..MAX_ROWS + 1).map(|i| row(&i.to_string(), "m", json!(1), json!(1))).collect();
        let e = run(big, false).unwrap_err();
        assert!(e.starts_with("too_many_rows"), "{e}");
    }

    #[test]
    fn agreement_table_and_kappa_hand_values() {
        // 4 both pass, 1 de only, 1 aq only, 4 both fail: po = 0.8, pe = 0.5*0.5 + 0.5*0.5 = 0.5, kappa = 0.6
        let mut rows = vec![];
        for i in 0..4 { rows.push(row(&format!("bp{i}"), "m", json!(0.9), json!(0.9))); }
        rows.push(row("do", "m", json!(0.9), json!(0.1)));
        rows.push(row("ao", "m", json!(0.1), json!(0.9)));
        for i in 0..4 { rows.push(row(&format!("bf{i}"), "m", json!(0.1), json!(0.1))); }
        let m = metric(&run(rows, false).unwrap(), "m");
        let a = &m["pass_agreement"];
        assert_eq!((a["both_pass"].clone(), a["deepeval_only"].clone(), a["aq_only"].clone(), a["both_fail"].clone()), (json!(4), json!(1), json!(1), json!(4)));
        near(&a["percent"], 0.8);
        near(&m["kappa"], 0.6);
    }

    #[test]
    fn kappa_degenerate_all_one_class_reports_percent_only() {
        let rows = (0..6).map(|i| row(&format!("i{i}"), "m", json!(0.9), json!(0.8))).collect();
        let m = metric(&run(rows, false).unwrap(), "m");
        assert!(m["kappa"].is_null());
        assert_eq!(m["kappa_reason"], json!("no_variation"));
        near(&m["pass_agreement"]["percent"], 1.0);
    }

    #[test]
    fn parity_status_requires_live_and_n30() {
        let mk = |n: usize| (0..n).map(|i| row(&format!("i{i}"), "m", json!(i as f64 / 100.0), json!(i as f64 / 100.0))).collect::<Vec<_>>();
        let m = metric(&run(mk(29), true).unwrap(), "m");
        assert_eq!((m["status"].clone(), m["status_reason"].clone()), (json!("unmeasured"), json!("n_below_30")));
        let m = metric(&run(mk(30), true).unwrap(), "m");
        assert_eq!(m["status"], json!("measured"));
        let out = run(mk(30), false).unwrap();
        let m = metric(&out, "m");
        assert_eq!((m["status"].clone(), m["status_reason"].clone()), (json!("unmeasured"), json!("not_live")));
        assert_eq!(out["mode"], json!("offline"));
        assert_eq!(run(mk(30), true).unwrap()["mode"], json!("live"));
    }

    fn rows_n(n: usize, m: &str) -> Vec<Value> {
        (0..n).map(|i| row(&format!("{m}{i}"), m, json!(i as f64 / 40.0), json!(i as f64 / 40.0))).collect()
    }

    #[test]
    fn scores_and_thresholds_outside_zero_one_are_invalid_score() {
        for bad in [json!(-0.1), json!(1.1), json!(30), json!(-1e-9)] {
            let e = run(vec![row("a", "m", bad.clone(), json!(0.5))], false).unwrap_err();
            assert!(e.starts_with("invalid_score"), "deepeval {bad}: {e}");
            let e = run(vec![row("a", "m", json!(0.5), bad.clone())], false).unwrap_err();
            assert!(e.starts_with("invalid_score"), "aq {bad}: {e}");
            let mut r = row("a", "m", json!(0.5), json!(0.5));
            r["deepeval_threshold"] = bad.clone();
            assert!(run(vec![r], false).unwrap_err().starts_with("invalid_score"), "deepeval threshold {bad}");
            let mut r = row("a", "m", json!(0.5), json!(0.5));
            r["aq_threshold"] = bad.clone();
            assert!(run(vec![r], false).unwrap_err().starts_with("invalid_score"), "aq threshold {bad}");
        }
        // the closed ends are fine
        assert!(run(vec![row("a", "m", json!(0.0), json!(1.0))], false).is_ok());
    }

    #[test]
    fn null_thresholds_are_allowed_and_leave_the_agreement_out() {
        let rows: Vec<Value> = (0..6)
            .map(|i| json!({"item_id": format!("i{i}"), "metric": "m", "deepeval_score": i as f64 / 10.0, "deepeval_threshold": null,
                            "aq_score": i as f64 / 10.0}))
            .collect();
        let m = metric(&run(rows, false).unwrap(), "m");
        near(&m["spearman"], 1.0);
        assert_eq!(m["pass_agreement"]["n"], json!(0));
        assert!(m["pass_agreement"]["percent"].is_null());
        assert!(m["kappa"].is_null());
        assert_eq!(m["kappa_reason"], json!("no_pairs"));
    }

    #[test]
    fn live_must_be_the_json_bool_true() {
        for live in [json!("true"), json!(1), json!("yes"), json!(null)] {
            let out = parity(&json!({"rows": rows_n(40, "m"), "live": live})).unwrap();
            let m = metric(&out, "m");
            assert_eq!((m["status"].clone(), m["status_reason"].clone()), (json!("unmeasured"), json!("not_live")), "live={live}");
            assert_eq!(out["mode"], json!("offline"));
        }
    }

    #[test]
    fn the_gate_is_per_metric() {
        let mut rows = rows_n(30, "a");
        rows.extend(rows_n(29, "b"));
        let out = run(rows, true).unwrap();
        assert_eq!(metric(&out, "a")["status"], json!("measured"));
        let b = metric(&out, "b");
        assert_eq!((b["status"].clone(), b["status_reason"].clone()), (json!("unmeasured"), json!("n_below_30")));
        // unscored rows do not count towards n
        let mut rows = rows_n(29, "c");
        rows.push(row("c_null", "c", Value::Null, json!(0.5)));
        let c = metric(&run(rows, true).unwrap(), "c");
        assert_eq!((c["n"].clone(), c["status"].clone()), (json!(29), json!("unmeasured")));
    }

    #[test]
    fn binary_and_heavy_tie_spearman_hand_values() {
        // binary: x ranks [2,2,2,5,5,5], y ranks [2,2,5,2,5,5]: cov 4.5, vx = vy = 13.5, rho = 1/3 (the phi coefficient)
        let xs = [0.0, 0.0, 0.0, 1.0, 1.0, 1.0];
        let ys = [0.0, 0.0, 1.0, 0.0, 1.0, 1.0];
        let rows = (0..6).map(|i| row(&format!("i{i}"), "m", json!(xs[i]), json!(ys[i]))).collect();
        near(&metric(&run(rows, false).unwrap(), "m")["spearman"], 1.0 / 3.0);
        // five tied at 0.5 and one at 0.9 against 0.1..0.6: cov 7.5, vx 7.5, vy 17.5 -> sqrt(3/7)
        let xs = [0.5, 0.5, 0.5, 0.5, 0.5, 0.9];
        let rows = (0..6).map(|i| row(&format!("i{i}"), "m", json!(xs[i]), json!((i as f64 + 1.0) / 10.0))).collect();
        near(&metric(&run(rows, false).unwrap(), "m")["spearman"], (3.0f64 / 7.0).sqrt());
    }

    #[test]
    fn one_sided_constant_pass_labels_give_kappa_zero() {
        // deepeval passes everything; aq passes 5 and fails 5: po = 0.5, pe = 1*0.5 + 0*0.5 = 0.5 -> kappa 0
        let rows: Vec<Value> = (0..10).map(|i| row(&format!("i{i}"), "m", json!(0.9), json!(if i < 5 { 0.9 } else { 0.1 }))).collect();
        let m = metric(&run(rows, false).unwrap(), "m");
        near(&m["kappa"], 0.0);
        assert!(m["kappa_reason"].is_null());
        near(&m["pass_agreement"]["percent"], 0.5);
        assert_eq!(m["pass_agreement"]["deepeval_only"], json!(5));
    }

    #[test]
    fn measured_with_an_undefined_statistic_says_so() {
        // 30 live pairs but every deepeval score is tied: spearman is undefined, the status reason must say so
        let rows: Vec<Value> = (0..30).map(|i| row(&format!("i{i}"), "m", json!(0.7), json!(i as f64 / 100.0))).collect();
        let m = metric(&run(rows, true).unwrap(), "m");
        assert_eq!(m["status"], json!("measured"));
        assert!(m["spearman"].is_null());
        assert_eq!(m["status_reason"], json!("live_n_ok_stat_undefined"));
        let m = metric(&run(rows_n(30, "k"), true).unwrap(), "k");
        assert_eq!(m["status_reason"], json!("live_n_ok"));
    }

    #[test]
    fn output_carries_no_claim_until_something_is_measured() {
        let off = run(rows_n(40, "m"), false).unwrap();
        assert_eq!(off["no_claim"], json!(true));
        let on = run(rows_n(40, "m"), true).unwrap();
        assert_eq!(on["no_claim"], json!(false));
        let few = run(rows_n(10, "m"), true).unwrap();
        assert_eq!(few["no_claim"], json!(true));
    }

    #[test]
    fn a_live_claim_without_receipts_is_no_receipts() {
        let out = parity(&json!({"rows": rows_n(40, "m"), "live": true})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("no_receipts")));
        assert_eq!(out["mode"], json!("offline"));
        assert_eq!(out["no_claim"], json!(true));
        // judge identity alone is not a receipt
        let rows: Vec<Value> = rows_n(40, "m").into_iter().map(|mut r| { r["judge_model"] = json!("j"); r }).collect();
        let out = parity(&json!({"rows": rows, "live": true})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("no_receipts")));
    }

    #[test]
    fn full_receipts_make_the_run_live_without_any_flag() {
        let rows: Vec<Value> = rows_n(30, "m").into_iter().map(receipted).collect();
        let out = parity(&json!({"rows": rows})).unwrap();
        assert_eq!(out["mode"], json!("live"));
        assert_eq!(metric(&out, "m")["status"], json!("measured"));
        // ... and `"live": false` cannot hide them, nor a flag invent them
        let rows: Vec<Value> = rows_n(30, "m").into_iter().map(receipted).collect();
        assert_eq!(parity(&json!({"rows": rows, "live": false})).unwrap()["mode"], json!("live"));
        let rows: Vec<Value> = rows_n(30, "m").into_iter().map(receipted).collect();
        assert_eq!(status(&parity(&json!({"rows": rows})).unwrap(), "m").0, json!("measured"));
    }

    #[test]
    fn one_missing_or_blank_receipt_unmeasures_the_whole_run() {
        let bad: Vec<Box<dyn Fn(&mut Value)>> = vec![
            Box::new(|r| { r.as_object_mut().unwrap().remove("receipt_id"); }),
            Box::new(|r| r["receipt_id"] = json!("")),
            Box::new(|r| r["receipt_id"] = json!("   ")),
            Box::new(|r| r["receipt_id"] = json!(null)),
            Box::new(|r| r["receipt_id"] = json!(12345)),
            Box::new(|r| r["judge_model"] = json!("")),
            Box::new(|r| { r.as_object_mut().unwrap().remove("judge_model"); }),
        ];
        for (i, f) in bad.iter().enumerate() {
            let mut rows: Vec<Value> = rows_n(30, "a").into_iter().chain(rows_n(30, "b")).map(receipted).collect();
            f(&mut rows[7]);
            let out = parity(&json!({"rows": rows, "live": true})).unwrap();
            assert_eq!(status(&out, "a"), (json!("unmeasured"), json!("missing_receipt")), "case {i}");
            assert_eq!(status(&out, "b"), (json!("unmeasured"), json!("missing_receipt")), "case {i}");
            assert_eq!(out["mode"], json!("offline"), "case {i}");
        }
    }

    #[test]
    fn the_judge_must_be_pinned_and_receipts_distinct() {
        let mut rows: Vec<Value> = rows_n(40, "m").into_iter().map(receipted).collect();
        rows[3]["judge_model"] = json!("judge-2");
        rows[3]["configured_model"] = json!("judge-2");
        let out = parity(&json!({"rows": rows, "live": true})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("judge_not_pinned")));
        let mut rows: Vec<Value> = rows_n(40, "m").into_iter().map(receipted).collect();
        rows[5]["receipt_id"] = rows[4]["receipt_id"].clone();
        let out = parity(&json!({"rows": rows, "live": true})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("duplicate_receipt")));
        // a different case or padding of the same id is still the same receipt
        let mut rows: Vec<Value> = rows_n(40, "m").into_iter().map(receipted).collect();
        rows[5]["receipt_id"] = json!(format!("  {}  ", rows[4]["receipt_id"].as_str().unwrap()));
        assert_eq!(status(&parity(&json!({"rows": rows})).unwrap(), "m").1, json!("duplicate_receipt"));
    }

    #[test]
    fn complete_receipts_below_30_stay_unmeasured_with_n_below_30() {
        let rows: Vec<Value> = rows_n(29, "m").into_iter().map(receipted).collect();
        let out = parity(&json!({"rows": rows})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("n_below_30")));
        assert_eq!(out["mode"], json!("live"));
        assert_eq!(out["no_claim"], json!(true));
    }

    #[test]
    fn deepeval_pass_flag_overrides_the_threshold_comparison() {
        let mut rows = vec![];
        for i in 0..4 {
            let mut r = row(&format!("i{i}"), "m", json!(0.9), json!(0.9));
            r["deepeval_pass"] = json!(i < 2); // deepeval's own verdict: 2 pass, 2 fail although the scores say pass
            rows.push(r);
        }
        let a = metric(&run(rows, false).unwrap(), "m")["pass_agreement"].clone();
        assert_eq!((a["both_pass"].clone(), a["aq_only"].clone(), a["n"].clone()), (json!(2), json!(2), json!(4)));
    }

    #[test]
    fn an_incomplete_live_run_is_never_measured() {
        let rows: Vec<Value> = rows_n(40, "m").into_iter().map(receipted).collect();
        let out = parity(&json!({"rows": rows, "incomplete": true})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("run_incomplete")));
        assert_eq!(out["mode"], json!("live"));
        assert_eq!(out["no_claim"], json!(true));
        let rows: Vec<Value> = rows_n(40, "m").into_iter().map(receipted).collect();
        assert_eq!(status(&parity(&json!({"rows": rows, "incomplete": false})).unwrap(), "m").0, json!("measured"));
    }

    #[test]
    fn a_modified_record_is_never_measured() {
        let rows: Vec<Value> = rows_n(40, "m").into_iter().map(receipted).collect();
        let out = parity(&json!({"rows": rows, "record_modified": true})).unwrap();
        assert_eq!(status(&out, "m"), (json!("unmeasured"), json!("record_modified")));
        assert_eq!(out["no_claim"], json!(true));
        // even a record stripped of every receipt reports the modification first
        let out = parity(&json!({"rows": rows_n(40, "m"), "live": true, "record_modified": true})).unwrap();
        assert_eq!(status(&out, "m").1, json!("record_modified"));
    }

    #[test]
    fn the_reported_model_must_match_the_configured_one() {
        let with = |cfg: &str, rep: &str| -> Value {
            let rows: Vec<Value> = rows_n(30, "m")
                .into_iter()
                .map(receipted)
                .map(|mut r| { r["configured_model"] = json!(cfg); r["judge_model"] = json!(rep); r })
                .collect();
            parity(&json!({"rows": rows})).unwrap()
        };
        let ok = |cfg: &str, rep: &str| assert_eq!(status(&with(cfg, rep), "m").0, json!("measured"), "{cfg} vs {rep}");
        let bad = |cfg: &str, rep: &str, why: &str| assert_eq!(status(&with(cfg, rep), "m").1, json!(why), "{cfg} vs {rep}");
        ok("gpt-4o", "gpt-4o");
        ok("gpt-4o", "gpt-4o-2024-08-06");
        ok("gpt-4o", "gpt-4o-20240806");
        ok("gpt-4o", "gpt-4o-latest");
        ok("claude-sonnet", "claude-sonnet-20250101");
        ok("GPT-4o", "gpt-4o-2024-08-06"); // case does not matter
        ok("gpt-4o", "GPT-4O-LATEST");
        for rep in ["gpt-4o-mini", "gpt-4o-audio-preview", "gpt-4o-2024-08", "gpt-4o-2024-8-06", "gpt-4o-2024-08-061", "gpt-4o-2024080", "gpt-4o-202408066", "gpt-4o-", "gpt-4ox", "gpt-4", "claude-x", "gpt-4o-2024-0a-06", "gpt-4o-latest2"] {
            bad("gpt-4o", rep, "model_mismatch");
        }
        bad("gpt-4o", "", "missing_receipt");
        // a live record row with no configured model cannot be checked, so it fails
        let rows: Vec<Value> = rows_n(30, "m").into_iter().map(receipted).map(|mut r| { r.as_object_mut().unwrap().remove("configured_model"); r }).collect();
        assert_eq!(status(&parity(&json!({"rows": rows})).unwrap(), "m").1, json!("model_mismatch"));
    }

    #[test]
    fn receipt_times_must_lie_inside_the_run_window() {
        let mk = |f: &dyn Fn(&mut Value)| -> Value {
            let mut rows: Vec<Value> = rows_n(30, "m").into_iter().map(receipted).collect();
            for r in rows.iter_mut() { r["receipt_at"] = json!(1500); r["receipt_local_epoch"] = json!(1500.5); }
            f(&mut rows[3]);
            parity(&json!({"rows": rows, "window": {"start": 1000.0, "end": 2000.0}})).unwrap()
        };
        assert_eq!(status(&mk(&|_| {}), "m").0, json!("measured"));
        assert_eq!(status(&mk(&|r| r["receipt_at"] = json!("1500")), "m").0, json!("measured"));
        assert_eq!(status(&mk(&|r| r["receipt_at"] = json!(2200)), "m").0, json!("measured"), "300 s of provider clock skew is allowed");
        for bad in [json!(2400), json!(100), json!("abc"), json!(-5)] {
            assert_eq!(status(&mk(&|r| r["receipt_at"] = bad.clone()), "m").1, json!("receipt_out_of_window"), "{bad}");
        }
        assert_eq!(status(&mk(&|r| r["receipt_local_epoch"] = json!(2000.5)), "m").1, json!("receipt_out_of_window"));
        // a row with no provider time (null / empty) is allowed: only the local time is then recorded
        assert_eq!(status(&mk(&|r| r["receipt_at"] = json!(null)), "m").0, json!("measured"));
        assert_eq!(status(&mk(&|r| r["receipt_at"] = json!("")), "m").0, json!("measured"));
    }

    #[test]
    fn iso_8601_receipt_times_are_read_like_epochs() {
        // 2026-12-14T00:00:00Z = 1797206400
        let mk = |at: Value| -> Value {
            let mut rows: Vec<Value> = rows_n(30, "m").into_iter().map(receipted).collect();
            rows[2]["receipt_at"] = at;
            parity(&json!({"rows": rows, "window": {"start": 1797206000.0, "end": 1797207000.0}})).unwrap()
        };
        for ok in ["2026-12-14T00:00:00Z", "2026-12-14T00:05:00.250Z", "2026-12-14T05:30:00+05:30", "2026-12-13T19:00:00-05:00", "2026-12-14t00:00:00z"] {
            assert_eq!(status(&mk(json!(ok)), "m").0, json!("measured"), "{ok}");
        }
        for bad in ["2026-12-14T09:00:00Z", "2001-01-01T00:00:00Z", "garbage", "2026-13-14T00:00:00Z", "2026-12-32T00:00:00Z", "2026-12-14T25:00:00Z", "2026-12-14", "2026-12-14T00:00:00", "2026-12-14T00:00:00+99:00"] {
            assert_eq!(status(&mk(json!(bad)), "m").1, json!("receipt_out_of_window"), "{bad}");
        }
    }
}
