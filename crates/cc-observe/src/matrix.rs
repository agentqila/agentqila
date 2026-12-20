//! Maths of the compression matrix (plan 2026-11-05, slice M4): the paired binary comparison of one cell, the planning
//! power note, the cost-weighted saving, and the verdict and recommended default of a (content type x technique) cell.
//!
//! Python runs the model calls and prints; every number and every label comes from here, once. Entry points are
//! reached through `quality_ab::call_json` (`matrix_paired`, `matrix_power`, `matrix_cost`, `matrix_cell`).

use serde_json::{json, Value};

/// Loss in points a phase-1 verdict must exclude to call a cell `safe`.
pub const SAFE_LOSS_POINTS: f64 = 5.0;
/// ORIGINAL pass rate at or above which a task set cannot show harm and the cell is `blind`.
pub const BLIND_PASS_RATE: f64 = 0.99;
/// Loss in points the positive control (the needed span deleted) must show, or the family is discarded.
pub const CONTROL_MIN_LOSS_POINTS: f64 = 80.0;
/// Token saving in percent at which a lossless, safe technique may be always on.
pub const ALWAYS_ON_MIN_SAVING_PCT: f64 = 10.0;
/// Token saving in percent under which a technique is not worth running (the never-grow gate's order of magnitude).
pub const NEVER_BELOW_SAVING_PCT: f64 = 2.0;

fn round(x: f64, places: i32) -> f64 {
    let m = 10f64.powi(places);
    (x * m).round() / m
}

fn num(v: &Value, k: &str) -> f64 {
    v.get(k).and_then(Value::as_f64).unwrap_or(0.0)
}

fn flags(v: &Value, k: &str) -> Vec<bool> {
    v.get(k).and_then(Value::as_array).map(|a| a.iter().map(|x| x.as_f64().unwrap_or(0.0) >= 0.5).collect()).unwrap_or_default()
}

/// Minimum detectable loss in points for a paired binary outcome: `196 * sqrt(d / n)` with `d` the discordant share.
/// With no discordant pair the bound is the rule of three, `300 / n`.
pub fn min_detectable_points(n: usize, discordant: usize) -> f64 {
    if n == 0 {
        return 100.0;
    }
    if discordant == 0 {
        return 300.0 / n as f64;
    }
    196.0 * (discordant as f64 / n as f64 / n as f64).sqrt()
}

/// Paired comparison of one arm against ORIGINAL. Input `{original: [0|1..], compressed: [0|1..], tolerance_points?}` (the
/// same tasks in the same order; a task sampled k times is passed as its mean pass share, any value in 0..1 counts as a pass
/// at 0.5 and above). Output: n, the two pass rates, `lost` (original passed, compressed failed), `gained`, discordant
/// share, delta in points with a 95% interval, `min_detectable_points`, and the harness verdict `safe` / `loss` / `unproven`.
/// The interval is the Wald interval for paired proportions; with no discordant pair it is the rule of three (`3 / n`).
pub fn paired(input: &Value) -> Value {
    let (o, c) = (flags(input, "original"), flags(input, "compressed"));
    let tol = input.get("tolerance_points").and_then(Value::as_f64).unwrap_or(SAFE_LOSS_POINTS);
    let n = o.len().min(c.len());
    if n == 0 {
        return json!({"n": 0, "verdict": "unproven", "note": "no paired tasks"});
    }
    let lost = (0..n).filter(|&i| o[i] && !c[i]).count();
    let gained = (0..n).filter(|&i| !o[i] && c[i]).count();
    let d = lost + gained;
    let nf = n as f64;
    let delta = (gained as f64 - lost as f64) / nf;
    let half = if d == 0 { 3.0 / nf } else { 1.96 * ((d as f64 - (gained as f64 - lost as f64).powi(2) / nf).max(0.0)).sqrt() / nf };
    let (lo, hi) = ((delta - half) * 100.0, (delta + half) * 100.0);
    let verdict = if n < 2 {
        "unproven"
    } else if lo > -tol {
        "safe"
    } else if hi < -tol {
        "loss"
    } else {
        "unproven"
    };
    let mdl = min_detectable_points(n, d);
    json!({
        "n": n, "original_pass_rate": round(o.iter().filter(|x| **x).count() as f64 / nf, 4),
        "compressed_pass_rate": round(c.iter().filter(|x| **x).count() as f64 / nf, 4),
        "lost": lost, "gained": gained, "discordant_share": round(d as f64 / nf, 4),
        "delta_points": round(delta * 100.0, 2), "ci_low": round(lo, 2), "ci_high": round(hi, 2),
        "min_detectable_points": round(mdl, 2), "tolerance_points": tol, "verdict": verdict,
        "power_note": format!("with {n} tasks and {d} discordant pairs a true loss smaller than about {:.1} points cannot be told apart from zero{}",
            mdl, if d == 0 { " (no pair differed: rule of three)" } else { "" }),
    })
}

/// Planning figure: tasks needed to detect a loss of `target_points` when a share `d` of tasks is discordant:
/// `n = d * (196 / target)^2`. Input `{target_points, discordant_share}`.
pub fn power(input: &Value) -> Value {
    let (t, d) = (num(input, "target_points"), num(input, "discordant_share"));
    if t <= 0.0 || !(0.0..=1.0).contains(&d) {
        return json!({"error": "target_points must be above 0 and discordant_share in 0..1"});
    }
    json!({"tasks_needed": ((d * (196.0 / t).powi(2)).ceil() as u64).max(1)})
}

/// Cost-weighted saving of replacing a block of `tokens_orig` tokens by `tokens_comp` tokens. Input
/// `{tokens_orig, tokens_comp, horizon_turns?, read_ratio?, write_ratio?}`. `fresh`: the block is compressed before its
/// first send, so every later turn reads the smaller cached block; the saving equals the token saving. `cached_prefix`:
/// the cut falls inside a prefix that is already cached, so the smaller block is written once (`write_ratio`) and then
/// read for `horizon_turns` turns, against reading the original `horizon_turns` times (`read_ratio`). Ratios are relative
/// to the fresh input price (defaults 0.1 read, 1.25 write). A negative figure means the cut costs more than it saves.
pub fn cost(input: &Value) -> Value {
    let (to, tc) = (num(input, "tokens_orig"), num(input, "tokens_comp"));
    let h = input.get("horizon_turns").and_then(Value::as_f64).unwrap_or(10.0).max(1.0);
    let read = input.get("read_ratio").and_then(Value::as_f64).unwrap_or(0.1);
    let write = input.get("write_ratio").and_then(Value::as_f64).unwrap_or(1.25);
    if to <= 0.0 {
        return json!({"fresh_pct": 0.0, "cached_prefix_pct": 0.0});
    }
    let fresh = (to - tc) / to * 100.0;
    // Nothing changed: the cached prefix is untouched, so there is no rewrite and no saving.
    if (to - tc).abs() < f64::EPSILON {
        return json!({"fresh_pct": 0.0, "cached_prefix_pct": 0.0, "horizon_turns": h, "break_even_turns": null});
    }
    let without = read * to * h;
    let with = write * tc + read * tc * h;
    json!({"fresh_pct": round(fresh, 2), "cached_prefix_pct": round((without - with) / without * 100.0, 2),
           "horizon_turns": h, "break_even_turns": round(if to > tc { write * tc / (read * (to - tc)) } else { f64::INFINITY }, 2)})
}

/// Verdict and recommended default of one cell. Input: `{lossless: bool, harness_verdict: "safe"|"loss"|"unproven"|...,
/// original_pass_rate, control_loss_points (null when the cell has no control), tokens_saved_pct, needs_query?: bool}`.
///
/// Verdict: `loss` when the harness says so; `blind` when ORIGINAL passes at `BLIND_PASS_RATE` or more (the set cannot show
/// harm, so it is never `safe`); `unproven` when the positive control lost under `CONTROL_MIN_LOSS_POINTS` or is missing,
/// or the harness could not clear the tolerance; else `safe`.
///
/// Default: `never` for a loss or a saving under `NEVER_BELOW_SAVING_PCT`; `always_on` for a lossless, safe cell saving at
/// least `ALWAYS_ON_MIN_SAVING_PCT`; `opt_in` for any other safe cell (a lossy technique is never `always_on` in v1);
/// `shadow_only` for everything unproven, blind or query-dependent.
pub fn cell(input: &Value) -> Value {
    let lossless = input.get("lossless").and_then(Value::as_bool).unwrap_or(false);
    let needs_query = input.get("needs_query").and_then(Value::as_bool).unwrap_or(false);
    let hv = input.get("harness_verdict").and_then(Value::as_str).unwrap_or("unproven");
    let orig = num(input, "original_pass_rate");
    let saved = num(input, "tokens_saved_pct");
    let control = input.get("control_loss_points").and_then(Value::as_f64);
    let (verdict, why) = if hv == "loss" {
        ("loss", "the paired interval lies below the tolerance")
    } else if orig >= BLIND_PASS_RATE {
        ("blind", "ORIGINAL passes everywhere: the set cannot show harm")
    } else if control.is_none_or(|c| c < CONTROL_MIN_LOSS_POINTS) {
        ("unproven", "the positive control did not show a loss of at least 80 points (or was not run)")
    } else if hv == "safe" {
        ("safe", "the interval excludes the tolerance")
    } else {
        ("unproven", "the interval does not exclude the tolerance")
    };
    let (default, dwhy) = if verdict == "loss" {
        ("never", "quality loss shown")
    } else if saved < NEVER_BELOW_SAVING_PCT {
        ("never", "saving under the gate")
    } else if verdict == "safe" && lossless && saved >= ALWAYS_ON_MIN_SAVING_PCT && !needs_query {
        ("always_on", "lossless, safe and saves at least 10%")
    } else if verdict == "safe" && !needs_query {
        ("opt_in", "safe on the tasks tried; lossy or small saving, never always on in v1")
    } else {
        ("shadow_only", "quality not shown safe, blind, or the technique needs the query")
    };
    json!({"verdict": verdict, "verdict_reason": why, "default": default, "default_reason": dwhy})
}


/// Lower edge of the band the ORIGINAL pass rate of a task set must sit in.
pub const BAND_LOW: f64 = 0.85;
/// Upper edge of that band.
pub const BAND_HIGH: f64 = 0.95;

/// Phase-0 calibration of one task set. Input `{pass_rate, n, knobs: {sizes: [tokens..], distractors}}` (the ORIGINAL arm's
/// pass rate on `n` tasks). Output: `status` (`in_band`, `too_easy`, `too_hard`; `blind` at `BLIND_PASS_RATE` or more), the
/// `suggest`ed knobs and a `note` with the sampling uncertainty of the rate. One step per call: a too-easy set gets two more
/// distractors (four if blind), and once it has eight, its sizes double (at most 32000 tokens); a too-hard set loses two
/// distractors, and once it has none, its sizes halve (at least 500). It only proposes: a new set version is written by hand.
pub fn calibrate(input: &Value) -> Value {
    let (p, n) = (num(input, "pass_rate"), num(input, "n"));
    let kn = input.get("knobs").cloned().unwrap_or(json!({}));
    let mut dist = kn.get("distractors").and_then(Value::as_i64).unwrap_or(0);
    let mut sizes: Vec<i64> = kn.get("sizes").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_i64).collect()).unwrap_or_default();
    let status = if p >= BLIND_PASS_RATE {
        "blind"
    } else if p > BAND_HIGH {
        "too_easy"
    } else if p < BAND_LOW {
        "too_hard"
    } else {
        "in_band"
    };
    match status {
        "blind" | "too_easy" => {
            if dist < 8 {
                dist += if status == "blind" { 4 } else { 2 };
            } else {
                sizes.iter_mut().for_each(|s| *s = (*s * 2).min(32_000));
            }
        }
        "too_hard" => {
            if dist > 0 {
                dist = (dist - 2).max(0);
            } else {
                sizes.iter_mut().for_each(|s| *s = (*s / 2).max(500));
            }
        }
        _ => {}
    }
    let se = if n > 0.0 { (p * (1.0 - p) / n).sqrt() * 196.0 } else { 100.0 };
    json!({"status": status, "suggest": {"sizes": sizes, "distractors": dist},
           "note": format!("ORIGINAL passes {:.1} percent of {} tasks (about +/- {:.1} points at 95 percent); target {:.0} to {:.0}",
                           p * 100.0, n as u64, se, BAND_LOW * 100.0, BAND_HIGH * 100.0)})
}

/// Operation dispatcher for the matrix ops.
pub fn call(op: &str, v: &Value) -> Option<Value> {
    Some(match op {
        "matrix_paired" => paired(v),
        "matrix_power" => power(v),
        "matrix_cost" => cost(v),
        "matrix_cell" => cell(v),
        "matrix_calibrate" => calibrate(v),
        _ => return None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flags_of(v: &[u8]) -> Value {
        json!(v.iter().map(|x| *x as f64).collect::<Vec<_>>())
    }

    #[test]
    fn identical_arms_have_a_rule_of_three_bound() {
        let ones = flags_of(&[1; 60]);
        let r = paired(&json!({"original": ones, "compressed": ones}));
        assert_eq!(r["lost"], 0);
        assert_eq!(r["ci_low"], -5.0);
        assert_eq!(r["min_detectable_points"], 5.0);
        // 60 tasks cannot exclude 5 points: strictly above is required
        assert_eq!(r["verdict"], "unproven");
        let big = flags_of(&[1; 150]);
        let r = paired(&json!({"original": big, "compressed": big}));
        assert_eq!(r["ci_low"], -2.0);
        assert_eq!(r["verdict"], "safe");
    }

    #[test]
    fn a_clear_loss_is_labelled_and_the_interval_is_hand_checked() {
        let o = flags_of(&[1; 60]);
        let mut c = vec![1u8; 60];
        c[..30].iter_mut().for_each(|x| *x = 0);
        let r = paired(&json!({"original": o, "compressed": flags_of(&c)}));
        // lost 30, gained 0: delta -50, half = 1.96 * sqrt(30 - 900/60) / 60 = 1.96 * 3.873 / 60 = 12.65 points
        assert_eq!(r["delta_points"], -50.0);
        assert!((r["ci_high"].as_f64().unwrap() - (-37.35)).abs() < 0.05, "{r}");
        assert_eq!(r["verdict"], "loss");
        assert_eq!(r["discordant_share"], 0.5);
    }

    #[test]
    fn gains_and_losses_cancel_in_the_delta() {
        let o = flags_of(&[1, 1, 0, 0, 1, 1, 1, 1, 1, 1]);
        let c = flags_of(&[0, 1, 1, 0, 1, 1, 1, 1, 1, 1]);
        let r = paired(&json!({"original": o, "compressed": c}));
        assert_eq!((r["lost"].as_u64(), r["gained"].as_u64()), (Some(1), Some(1)));
        assert_eq!(r["delta_points"], 0.0);
        assert_eq!(paired(&json!({"original": [], "compressed": []}))["verdict"], "unproven");
    }

    #[test]
    fn planning_values_match_the_plan_table() {
        // 1.96 * sqrt(0.08 / 125) = 4.96 points; 1.96 * sqrt(0.04 / 400) = 1.96
        assert!((min_detectable_points(125, 10) - 4.97).abs() < 0.02);
        assert!((min_detectable_points(400, 16) - 1.96).abs() < 0.01);
        assert_eq!(power(&json!({"target_points": 5.0, "discordant_share": 0.08}))["tasks_needed"], 123);
        assert_eq!(power(&json!({"target_points": 2.0, "discordant_share": 0.04}))["tasks_needed"], 385);
        assert!(power(&json!({"target_points": 0.0, "discordant_share": 0.1})).get("error").is_some());
    }

    #[test]
    fn cost_weighting_penalises_a_cut_inside_a_cached_prefix() {
        let f = cost(&json!({"tokens_orig": 1000.0, "tokens_comp": 500.0}));
        assert_eq!(f["fresh_pct"], 50.0);
        // without = 0.1*1000*10 = 1000; with = 1.25*500 + 0.1*500*10 = 1125 -> -12.5 percent
        assert_eq!(f["cached_prefix_pct"], -12.5);
        let g = cost(&json!({"tokens_orig": 1000.0, "tokens_comp": 100.0, "horizon_turns": 10}));
        // with = 125 + 100 = 225 -> 77.5
        assert_eq!(g["cached_prefix_pct"], 77.5);
        assert_eq!(cost(&json!({"tokens_orig": 0.0, "tokens_comp": 0.0}))["fresh_pct"], 0.0);
        // an unchanged block breaks no cache and saves nothing
        assert_eq!(cost(&json!({"tokens_orig": 500.0, "tokens_comp": 500.0}))["cached_prefix_pct"], 0.0);
    }

    #[test]
    fn verdict_and_default_follow_the_plan_rules() {
        let base = |lossless: bool, hv: &str, orig: f64, ctl: Value, saved: f64| {
            cell(&json!({"lossless": lossless, "harness_verdict": hv, "original_pass_rate": orig, "control_loss_points": ctl, "tokens_saved_pct": saved}))
        };
        let r = base(true, "safe", 0.9, json!(100.0), 40.0);
        assert_eq!((r["verdict"].as_str(), r["default"].as_str()), (Some("safe"), Some("always_on")));
        let r = base(false, "safe", 0.9, json!(100.0), 40.0);
        assert_eq!(r["default"], "opt_in");
        assert_eq!(base(true, "safe", 1.0, json!(100.0), 40.0)["verdict"], "blind");
        assert_eq!(base(true, "safe", 1.0, json!(100.0), 40.0)["default"], "shadow_only");
        assert_eq!(base(true, "safe", 0.9, json!(50.0), 40.0)["verdict"], "unproven");
        assert_eq!(base(true, "safe", 0.9, Value::Null, 40.0)["verdict"], "unproven");
        assert_eq!(base(true, "unproven", 0.9, json!(100.0), 40.0)["default"], "shadow_only");
        let r = base(false, "loss", 0.9, json!(100.0), 40.0);
        assert_eq!((r["verdict"].as_str(), r["default"].as_str()), (Some("loss"), Some("never")));
        assert_eq!(base(true, "safe", 0.9, json!(100.0), 1.0)["default"], "never");
        assert_eq!(base(true, "safe", 0.9, json!(100.0), 5.0)["default"], "opt_in");
        let q = cell(&json!({"lossless": false, "harness_verdict": "safe", "original_pass_rate": 0.9, "control_loss_points": 100.0, "tokens_saved_pct": 40.0, "needs_query": true}));
        assert_eq!(q["default"], "shadow_only");
    }

    #[test]
    fn calibration_proposes_one_step_towards_the_band() {
        let k = json!({"sizes": [1000, 4000], "distractors": 3});
        let c = |p: f64| calibrate(&json!({"pass_rate": p, "n": 40, "knobs": k}));
        assert_eq!(c(0.90)["status"], "in_band");
        assert_eq!(c(0.90)["suggest"], json!({"sizes": [1000, 4000], "distractors": 3}));
        assert_eq!(c(0.97)["status"], "too_easy");
        assert_eq!(c(0.97)["suggest"]["distractors"], 5);
        assert_eq!(c(1.0)["status"], "blind");
        assert_eq!(c(1.0)["suggest"]["distractors"], 7);
        assert_eq!(c(0.70)["status"], "too_hard");
        assert_eq!(c(0.70)["suggest"]["distractors"], 1);
        let hard = calibrate(&json!({"pass_rate": 0.5, "n": 40, "knobs": {"sizes": [1000, 4000], "distractors": 0}}));
        assert_eq!(hard["suggest"]["sizes"], json!([500, 2000]));
        let easy = calibrate(&json!({"pass_rate": 0.97, "n": 40, "knobs": {"sizes": [1000, 20000], "distractors": 8}}));
        assert_eq!(easy["suggest"]["sizes"], json!([2000, 32000]));
        assert!(c(0.9)["note"].as_str().unwrap().contains("95 percent"));
    }
}
