//! Compression-quality A/B harness maths (plan 2026-11-04): prompt pinning, mechanical checks, paired deltas with
//! 95% intervals, judge-versus-human agreement, review sampling, blind ordering, CBE correlation and the release gate.
//!
//! Python orchestrates (compile, call the model, store); every number the dashboard shows is computed here, once.
//! The entry point is [`call_json`]: operation name plus JSON in, JSON out.

use serde_json::{json, Map, Value};

/// Tolerated quality loss in points on the 0-100 scale (plan: "a loss larger than 2 points").
pub const TOLERANCE_POINTS: f64 = 2.0;
/// Judge-versus-human agreement needed before a judge may gate anything.
pub const AGREEMENT_BAR: f64 = 0.85;
/// Fewest human-labelled pairs for an agreement figure to count.
pub const MIN_LABELLED_PAIRS: usize = 30;
/// Below this Pearson correlation the CBE score is relabelled a heuristic only.
pub const CBE_CORRELATION_BAR: f64 = 0.5;

/// Hex blake3 of a prompt text: the pin stored with a golden task and re-verified on load.
pub fn pin_hash(text: &str) -> String {
    blake3::hash(text.as_bytes()).to_hex().to_string()
}

fn t_crit(df: usize) -> f64 {
    const T: [f64; 30] = [
        12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131,
        2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
    ];
    match df {
        0 => f64::INFINITY,
        1..=30 => T[df - 1],
        31..=60 => 2.0,
        61..=120 => 1.98,
        _ => 1.96,
    }
}

fn mean(v: &[f64]) -> f64 {
    v.iter().sum::<f64>() / v.len() as f64
}

fn sd(v: &[f64]) -> f64 {
    if v.len() < 2 {
        return 0.0;
    }
    let m = mean(v);
    (v.iter().map(|x| (x - m).powi(2)).sum::<f64>() / (v.len() - 1) as f64).sqrt()
}

fn round(x: f64, places: i32) -> f64 {
    let f = 10f64.powi(places);
    (x * f).round() / f
}

fn num_list(v: &Value) -> Vec<f64> {
    v.as_array().map(|a| a.iter().filter_map(Value::as_f64).collect()).unwrap_or_default()
}

fn text<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or("")
}

// ---------------------------------------------------------------- checks

/// Pull the JSON object an answer carries: the whole text, a fenced block, or the outermost braces.
fn answer_json(answer: &str) -> Option<Value> {
    let t = answer.trim();
    if let Ok(v) = serde_json::from_str::<Value>(t) {
        return Some(v);
    }
    let (s, e) = (t.find('{')?, t.rfind('}')?);
    if e > s {
        serde_json::from_str(&t[s..=e]).ok()
    } else {
        None
    }
}

/// Check types [`run_check`] supports; anything else scores 0 as "unknown check type".
pub const KNOWN_CHECK_TYPES: &[&str] = &["exact", "contains", "regex", "json_fields", "json_keys"];

/// Score an answer with a mechanical check: 0..1 and a short reason. Unknown check types score 0.
pub fn run_check(check: &Value, answer: &str) -> (f64, String) {
    let pass = |ok: bool, why: &str| (if ok { 1.0 } else { 0.0 }, why.to_string());
    match text(check, "type") {
        "exact" => pass(answer.trim() == text(check, "expected").trim(), "exact match"),
        "contains" => {
            let mut want: Vec<String> = check.get("all").and_then(Value::as_array).map(|a| {
                a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect()
            }).unwrap_or_default();
            if let Some(e) = check.get("expected").and_then(Value::as_str) {
                want.push(e.to_string());
            }
            if want.is_empty() {
                return (0.0, "check has nothing to look for".into());
            }
            let hit = want.iter().filter(|w| answer.contains(w.as_str())).count();
            (hit as f64 / want.len() as f64, format!("{hit} of {} required strings present", want.len()))
        }
        "regex" => match regex::Regex::new(text(check, "pattern")) {
            Ok(r) => pass(r.is_match(answer), "pattern match"),
            Err(_) => (0.0, "invalid pattern".into()),
        },
        "json_fields" => {
            let Some(exp) = check.get("expected").and_then(Value::as_object) else { return (0.0, "no expected fields".into()) };
            let Some(got) = answer_json(answer) else { return (0.0, "answer is not JSON".into()) };
            if exp.is_empty() {
                return (0.0, "no expected fields".into());
            }
            let hit = exp.iter().filter(|(k, v)| got.get(k.as_str()) == Some(*v)).count();
            (hit as f64 / exp.len() as f64, format!("{hit} of {} fields equal", exp.len()))
        }
        "json_keys" => {
            let Some(got) = answer_json(answer) else { return (0.0, "answer is not JSON".into()) };
            let req: Vec<&str> = check.get("required").and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).collect()).unwrap_or_default();
            if req.is_empty() {
                return (0.0, "no required keys".into());
            }
            let hit = req.iter().filter(|k| got.get(**k).is_some()).count();
            (hit as f64 / req.len() as f64, format!("{hit} of {} keys present", req.len()))
        }
        other => (0.0, format!("unknown check type '{other}'")),
    }
}

// ---------------------------------------------------------------- paired summary

struct Task {
    kind: String,
    level: String,
    delta_points: f64,
    noise_points: f64,
    var_o: f64,
    ko: usize,
    kc: usize,
    flipped: bool,
    tok_orig: f64,
    tok_comp: f64,
}

fn verdict(n: usize, ci_low: f64, ci_high: f64, tol: f64) -> &'static str {
    if n < 2 {
        "too_few"
    } else if ci_low > -tol {
        "safe"
    } else if ci_high < -tol {
        "loss"
    } else {
        "not_shown_safe"
    }
}

/// Run-to-run noise of the ORIGINAL arm from repeated samples. Input rows `{task_id, samples: [score, ...]}`. Measured
/// only when some task has at least two samples; with one sample per task the noise is NOT measured (not zero).
/// `flip_rate`: share of tasks whose repeats disagree; `mean_task_sd_points`: mean per-task sd of the score (0-100).
pub fn noise(input: &Value) -> Value {
    let rows: Vec<Vec<f64>> = input.get("rows").and_then(Value::as_array).into_iter().flatten()
        .map(|r| num_list(&r["samples"])).filter(|s| !s.is_empty()).collect();
    let rep: Vec<&Vec<f64>> = rows.iter().filter(|s| s.len() >= 2).collect();
    if rep.is_empty() {
        return json!({"measured": false, "label": "not measured (k=1)", "n_tasks": rows.len(), "k": rows.iter().map(Vec::len).max().unwrap_or(0),
            "flip_rate": null, "mean_task_sd_points": null});
    }
    let flips = rep.iter().filter(|s| s.iter().any(|x| (x - s[0]).abs() > 1e-9)).count();
    let sds: Vec<f64> = rep.iter().map(|s| sd(s) * 100.0).collect();
    json!({"measured": true, "label": "measured from repeats of the original prompt", "n_tasks": rep.len(),
        "k": rep.iter().map(|s| s.len()).max().unwrap_or(0), "flip_rate": round(flips as f64 / rep.len() as f64, 4),
        "mean_task_sd_points": round(mean(&sds), 2)})
}

fn group(tasks: &[&Task], tol: f64) -> Value {
    let d: Vec<f64> = tasks.iter().map(|t| t.delta_points).collect();
    let n = d.len();
    let m = mean(&d);
    let se = if n > 1 { sd(&d) / (n as f64).sqrt() } else { 0.0 };
    let half = if n > 1 { t_crit(n - 1) * se } else { 0.0 };
    let (lo, hi) = if n > 1 { (m - half, m + half) } else { (m, m) };
    let (to, tc): (f64, f64) = (tasks.iter().map(|t| t.tok_orig).sum(), tasks.iter().map(|t| t.tok_comp).sum());
    let saved_pct = if to > 0.0 { (to - tc) / to * 100.0 } else { 0.0 };
    let per_point = if m < 0.0 && to > tc { Some(round((to - tc) / n as f64 / -m, 1)) } else { None };
    // Noise of the original arm: measured only from repeats (k >= 2). Band = 95% sampling noise on the mean delta.
    let rep: Vec<&&Task> = tasks.iter().filter(|t| t.ko >= 2).collect();
    let measured = !rep.is_empty();
    let ko = tasks.iter().map(|t| t.ko).max().unwrap_or(1).max(1) as f64;
    let kc = tasks.iter().map(|t| t.kc).max().unwrap_or(1).max(1) as f64;
    let var_sum: f64 = tasks.iter().map(|t| t.var_o).sum();
    let se_noise = if n > 0 { (var_sum * (1.0 / ko + 1.0 / kc)).sqrt() / n as f64 * 100.0 } else { 0.0 };
    let band = 1.96 * se_noise;
    let flip = if measured { Some(round(rep.iter().filter(|t| t.flipped).count() as f64 / rep.len() as f64, 4)) } else { None };
    // Power: smallest true mean loss detectable (80% power, 5% two-sided) from the larger of the observed spread of the
    // paired deltas and the repeat noise; never finer than one task flipping once.
    let se_delta = if n > 1 { sd(&d) / (n as f64).sqrt() } else { 0.0 };
    let floor = if n > 0 { 100.0 / (n as f64 * ko.max(kc)) } else { 0.0 };
    let mde = (2.8 * se_delta.max(se_noise)).max(floor);
    let mut v = verdict(n, lo, hi, tol);
    if measured && (v == "safe" || v == "not_shown_safe") && m < 0.0 && -m <= band {
        v = "within_noise";
    }
    let power_note = if n < 2 {
        "too few tasks for a power estimate".to_string()
    } else {
        format!("with {n} tasks{} a mean loss smaller than about {:.1} points cannot be told apart from zero",
            if measured { " and the measured run-to-run noise" } else { " (noise not measured: k=1)" }, mde)
    };
    json!({
        "n": n, "mean_delta_points": round(m, 2), "ci_low": round(lo, 2), "ci_high": round(hi, 2),
        "noise_points": if measured { json!(round(mean(&rep.iter().map(|t| t.noise_points).collect::<Vec<_>>()), 2)) } else { Value::Null },
        "noise_measured": measured,
        "noise_label": if measured { "measured from repeats of the original prompt" } else { "not measured (k=1)" },
        "noise_band_points": if measured { json!(round(band, 2)) } else { Value::Null },
        "flip_rate": flip, "min_detectable_loss_points": round(mde, 2), "power_note": power_note,
        "tokens_original": to, "tokens_compressed": tc, "tokens_saved_pct": round(saved_pct, 1),
        "tokens_saved_per_point_lost": per_point,
        "verdict": v,
    })
}

/// Paired deltas (compressed minus original, 0-100 points) per level and per level x task kind, 95% t-interval,
/// tokens saved, and the judge's tally for tasks with no check. Input: `{tolerance_points?, rows: [...]}`; a row is
/// `{task_id, kind, level, method: "check"|"judge", orig_samples, comp_samples, tokens_orig, tokens_comp}` (check)
/// or `{..., judge: ["worse"|"same"|"better", ...]}` (judge: compressed relative to the original, after de-blinding).
pub fn summarize(input: &Value) -> Value {
    let tol = input.get("tolerance_points").and_then(Value::as_f64).unwrap_or(TOLERANCE_POINTS);
    let rows = input.get("rows").and_then(Value::as_array).cloned().unwrap_or_default();
    let mut tasks: Vec<Task> = vec![];
    let mut judge: Map<String, Value> = Map::new();
    let mut skipped = 0u64;
    for r in &rows {
        let (kind, level) = (text(r, "kind").to_string(), text(r, "level").to_string());
        if text(r, "method") == "judge" {
            let e = judge.entry(level.clone()).or_insert_with(|| json!({"worse": 0, "same": 0, "better": 0, "n": 0}));
            for v in r.get("judge").and_then(Value::as_array).into_iter().flatten().filter_map(Value::as_str) {
                if let Some(c) = e.get_mut(v) {
                    *c = json!(c.as_u64().unwrap_or(0) + 1);
                    e["n"] = json!(e["n"].as_u64().unwrap_or(0) + 1);
                }
            }
            continue;
        }
        let (o, c) = (num_list(&r["orig_samples"]), num_list(&r["comp_samples"]));
        if o.is_empty() || c.is_empty() {
            skipped += 1;
            continue;
        }
        tasks.push(Task {
            kind, level, delta_points: (mean(&c) - mean(&o)) * 100.0, noise_points: sd(&o) * 100.0,
            var_o: sd(&o).powi(2), ko: o.len(), kc: c.len(), flipped: o.iter().any(|x| (x - o[0]).abs() > 1e-9),
            tok_orig: r.get("tokens_orig").and_then(Value::as_f64).unwrap_or(0.0),
            tok_comp: r.get("tokens_comp").and_then(Value::as_f64).unwrap_or(0.0),
        });
    }
    let mut levels: Vec<String> = tasks.iter().map(|t| t.level.clone()).collect();
    levels.sort();
    levels.dedup();
    let mut out_levels = vec![];
    for l in &levels {
        let of_level: Vec<&Task> = tasks.iter().filter(|t| &t.level == l).collect();
        let mut kinds: Vec<&str> = of_level.iter().map(|t| t.kind.as_str()).collect();
        kinds.sort();
        kinds.dedup();
        let by_kind: Vec<Value> = kinds.iter().map(|k| {
            let ts: Vec<&Task> = of_level.iter().copied().filter(|t| t.kind == *k).collect();
            let mut g = group(&ts, tol);
            g["kind"] = json!(k);
            g
        }).collect();
        let mut g = group(&of_level, tol);
        g["level"] = json!(l);
        g["by_kind"] = json!(by_kind);
        g["label"] = json!(match g["verdict"].as_str().unwrap_or("") {
            "safe" => "No loss beyond tolerance shown",
            "loss" => "Quality loss beyond tolerance",
            "too_few" => "Too few tasks to say",
            "within_noise" => "Change is within run-to-run noise: not shown safe",
            _ => "Quality not shown safe",
        });
        out_levels.push(g);
    }
    json!({"tolerance_points": tol, "levels": out_levels, "judge": judge, "rows_skipped": skipped})
}

// ---------------------------------------------------------------- judge calibration

/// Judge-versus-human agreement per task kind. Input: `{bar?, min_pairs?, pairs: [{kind, judge, human}]}`.
/// A kind is `judge_ok` when it has enough labels and agrees at the bar, `needs_human_review` below the bar,
/// `too_few_labels` otherwise.
pub fn agreement(input: &Value) -> Value {
    let bar = input.get("bar").and_then(Value::as_f64).unwrap_or(AGREEMENT_BAR);
    let min = input.get("min_pairs").and_then(Value::as_u64).map(|x| x as usize).unwrap_or(MIN_LABELLED_PAIRS);
    let pairs = input.get("pairs").and_then(Value::as_array).cloned().unwrap_or_default();
    let status = |n: usize, a: usize| {
        if n < min { "too_few_labels" } else if a as f64 / n as f64 >= bar { "judge_ok" } else { "needs_human_review" }
    };
    let mut kinds: Vec<&str> = pairs.iter().map(|p| text(p, "kind")).collect();
    kinds.sort();
    kinds.dedup();
    let by_kind: Vec<Value> = kinds.iter().map(|k| {
        let ps: Vec<&Value> = pairs.iter().filter(|p| text(p, "kind") == *k).collect();
        let a = ps.iter().filter(|p| text(p, "judge") == text(p, "human")).count();
        json!({"kind": k, "n": ps.len(), "agreed": a, "agreement": round(a as f64 / ps.len() as f64, 3), "status": status(ps.len(), a)})
    }).collect();
    let a = pairs.iter().filter(|p| text(p, "judge") == text(p, "human")).count();
    json!({
        "bar": bar, "min_pairs": min, "n": pairs.len(), "agreed": a,
        "agreement": if pairs.is_empty() { Value::Null } else { json!(round(a as f64 / pairs.len() as f64, 3)) },
        "status": status(pairs.len(), a), "by_kind": by_kind,
    })
}

fn rank_key(seed: &str, id: &str) -> [u8; 8] {
    let h = blake3::hash(format!("{seed}|{id}").as_bytes());
    h.as_bytes()[..8].try_into().unwrap()
}

/// Which pairs a human labels: every check-versus-judge disagreement plus a deterministic stratified share of the
/// rest (`fraction`, default 10%, at least `min_pairs` overall). Input `{seed, fraction?, min_pairs?, pairs: [{id, kind, disagree}]}`.
pub fn review_sample(input: &Value) -> Value {
    let seed = text(input, "seed");
    let fraction = input.get("fraction").and_then(Value::as_f64).unwrap_or(0.1);
    let min = input.get("min_pairs").and_then(Value::as_u64).map(|x| x as usize).unwrap_or(MIN_LABELLED_PAIRS);
    let pairs = input.get("pairs").and_then(Value::as_array).cloned().unwrap_or_default();
    let mut chosen: Vec<String> = pairs.iter().filter(|p| p["disagree"].as_bool() == Some(true))
        .map(|p| text(p, "id").to_string()).collect();
    let rest: Vec<&Value> = pairs.iter().filter(|p| p["disagree"].as_bool() != Some(true)).collect();
    let target = ((pairs.len() as f64 * fraction).ceil() as usize).max(min).min(pairs.len());
    let mut kinds: Vec<&str> = rest.iter().map(|p| text(p, "kind")).collect();
    kinds.sort();
    kinds.dedup();
    let mut per_kind: Vec<Vec<&Value>> = kinds.iter().map(|k| {
        let mut v: Vec<&Value> = rest.iter().copied().filter(|p| text(p, "kind") == *k).collect();
        v.sort_by_key(|p| rank_key(seed, text(p, "id")));
        v
    }).collect();
    // round-robin over kinds so every kind is sampled before any is sampled twice
    let mut i = 0;
    while chosen.len() < target && per_kind.iter().any(|v| i < v.len()) {
        for v in per_kind.iter_mut() {
            if chosen.len() < target && i < v.len() {
                chosen.push(text(v[i], "id").to_string());
            }
        }
        i += 1;
    }
    json!({"ids": chosen, "target": target})
}

/// Blind, randomised presentation order for the judge: `original_is_a` per (seed, task, sample).
pub fn blind_order(input: &Value) -> Value {
    let h = blake3::hash(format!("{}|{}|{}", text(input, "seed"), text(input, "task_id"), input["sample"]).as_bytes());
    json!({"original_is_a": h.as_bytes()[0] % 2 == 0})
}

/// Map a judge answer ("A"/"B"/"same") to the compressed side's standing, undoing the blind order.
pub fn deblind(original_is_a: bool, answer: &str) -> &'static str {
    match (answer.trim().to_ascii_uppercase().as_str(), original_is_a) {
        ("A", true) | ("B", false) => "worse",
        ("A", false) | ("B", true) => "better",
        _ => "same",
    }
}

// ---------------------------------------------------------------- CBE correlation, gate

/// Pearson correlation of CBE score change and harness quality change. Input `{pairs: [{cbe_delta, quality_delta}]}`.
/// Below the bar (or with too few pairs) the CBE tile is a heuristic only.
pub fn correlation(input: &Value) -> Value {
    let pairs = input.get("pairs").and_then(Value::as_array).cloned().unwrap_or_default();
    let (x, y): (Vec<f64>, Vec<f64>) = pairs.iter().filter_map(|p| Some((p["cbe_delta"].as_f64()?, p["quality_delta"].as_f64()?))).unzip();
    let n = x.len();
    let (sx, sy) = (sd(&x), sd(&y));
    if n < 3 || sx == 0.0 || sy == 0.0 {
        return json!({"n": n, "r": Value::Null, "label": "heuristic_only", "reason": "not enough varied pairs to correlate"});
    }
    let (mx, my) = (mean(&x), mean(&y));
    let r = x.iter().zip(&y).map(|(a, b)| (a - mx) * (b - my)).sum::<f64>() / ((n - 1) as f64 * sx * sy);
    let ok = r >= CBE_CORRELATION_BAR;
    json!({"n": n, "r": round(r, 3), "label": if ok { "tracks_quality" } else { "heuristic_only" },
           "reason": if ok { "CBE tracks the measured quality change" } else { "CBE does not track the measured quality change closely enough" }})
}

/// Release gate over a [`summarize`] result: fail when a gated level's mean loss exceeds the tolerance.
/// Levels whose interval still includes a loss beyond tolerance only warn. Input `{summary, levels?}`.
pub fn gate(input: &Value) -> Value {
    let s = &input["summary"];
    let tol = s.get("tolerance_points").and_then(Value::as_f64).unwrap_or(TOLERANCE_POINTS);
    let only: Option<Vec<&str>> = input.get("levels").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).collect());
    let (mut failures, mut warnings) = (vec![], vec![]);
    for l in s["levels"].as_array().into_iter().flatten() {
        let name = text(l, "level");
        if only.as_ref().is_some_and(|o| !o.contains(&name)) {
            continue;
        }
        if l["mean_delta_points"].as_f64().unwrap_or(0.0) < -tol {
            failures.push(format!("{name}: mean change {} points is beyond the {tol}-point tolerance", l["mean_delta_points"]));
        } else if l["verdict"] != "safe" {
            warnings.push(format!("{name}: quality not shown safe ({})", l["verdict"].as_str().unwrap_or("")));
        }
    }
    json!({"pass": failures.is_empty(), "failures": failures, "warnings": warnings})
}

/// Spend limits for a harness run (owner decision 2026-11-04: $5 per run, $50 per month, both configurable).
/// Input `{requested_usd, run_cap_usd, month_cap_usd, month_spent_usd}`; the cap a run may use is the smallest of the
/// request, the per-run limit and what is left of the month. `blocked` when nothing is left or the request is not positive.
pub fn budget(input: &Value) -> Value {
    let f = |k: &str, d: f64| input.get(k).and_then(Value::as_f64).unwrap_or(d);
    let (req, run_cap, month_cap, spent) = (f("requested_usd", 0.0), f("run_cap_usd", 5.0), f("month_cap_usd", 50.0), f("month_spent_usd", 0.0));
    let left = (month_cap - spent).max(0.0);
    let allowed = req.min(run_cap).min(left).max(0.0);
    let (blocked, reason) = if req <= 0.0 {
        (true, "the spend cap must be above zero".to_string())
    } else if left <= 0.0 {
        (true, format!("the monthly quality-check budget of ${month_cap:.2} is used up"))
    } else if allowed < req {
        (false, if req > run_cap && run_cap <= left { format!("capped to the ${run_cap:.2} per-run limit") } else { format!("capped to the ${left:.2} left this month") })
    } else {
        (false, String::new())
    };
    json!({"allowed_cap_usd": round(allowed, 6), "month_left_usd": round(left, 6), "blocked": blocked, "reason": reason})
}

/// Operation dispatcher: `op` names a function above; input and output are JSON text.
pub fn call_json(op: &str, input: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(input).map_err(|e| format!("invalid JSON: {e}"))?;
    let out = match op {
        "pin" => json!({"hash": pin_hash(text(&v, "prompt"))}),
        "verify_pin" => json!({"ok": pin_hash(text(&v, "prompt")) == text(&v, "hash")}),
        "check" => {
            let (score, detail) = run_check(&v["check"], text(&v, "answer"));
            json!({"score": score, "detail": detail})
        }
        "summarize" => summarize(&v),
        "noise" => noise(&v),
        "agreement" => agreement(&v),
        "review_sample" => review_sample(&v),
        "blind_order" => blind_order(&v),
        "deblind" => json!({"compressed": deblind(v["original_is_a"].as_bool().unwrap_or(true), text(&v, "answer"))}),
        "correlation" => correlation(&v),
        "gate" => gate(&v),
        "budget" => budget(&v),
        other => match crate::matrix::call(other, &v) {
            Some(out) => out,
            None => return Err(format!("unknown quality_ab op '{other}'")),
        },
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(id: &str, kind: &str, level: &str, o: &[f64], c: &[f64]) -> Value {
        json!({"task_id": id, "kind": kind, "level": level, "method": "check", "orig_samples": o, "comp_samples": c,
               "tokens_orig": 1000, "tokens_comp": 600})
    }

    #[test]
    fn pin_is_stable_and_detects_change() {
        assert_eq!(pin_hash("a"), pin_hash("a"));
        assert_ne!(pin_hash("a"), pin_hash("b"));
        let r = call_json("verify_pin", &json!({"prompt": "x", "hash": pin_hash("y")}).to_string()).unwrap();
        assert!(r.contains("false"));
    }

    #[test]
    fn budget_limits_run_and_month() {
        let b = |r: f64, spent: f64| budget(&json!({"requested_usd": r, "run_cap_usd": 5.0, "month_cap_usd": 50.0, "month_spent_usd": spent}));
        assert_eq!(b(3.0, 0.0)["allowed_cap_usd"], 3.0);
        assert_eq!(b(9.0, 0.0)["allowed_cap_usd"], 5.0);
        assert_eq!(b(5.0, 47.0)["allowed_cap_usd"], 3.0);
        assert_eq!(b(5.0, 50.0)["blocked"], true);
        assert_eq!(b(0.0, 0.0)["blocked"], true);
    }

    #[test]
    fn checks_score_mechanically() {
        assert_eq!(run_check(&json!({"type": "exact", "expected": "42"}), " 42\n").0, 1.0);
        assert_eq!(run_check(&json!({"type": "contains", "all": ["a", "b"]}), "a only").0, 0.5);
        assert_eq!(run_check(&json!({"type": "regex", "pattern": r"^\d+$"}), "abc").0, 0.0);
        let c = json!({"type": "json_fields", "expected": {"name": "x", "n": 2}});
        assert_eq!(run_check(&c, "Here: ```json\n{\"name\":\"x\",\"n\":2}\n```").0, 1.0);
        assert_eq!(run_check(&c, "{\"name\":\"x\",\"n\":3}").0, 0.5);
        assert_eq!(run_check(&c, "no json").0, 0.0);
        assert_eq!(run_check(&json!({"type": "json_keys", "required": ["a"]}), "{\"a\":1}").0, 1.0);
        assert_eq!(run_check(&json!({"type": "nope"}), "x").0, 0.0);
    }

    #[test]
    fn identical_outcomes_are_safe_with_zero_delta() {
        let rows: Vec<Value> = (0..10).map(|i| row(&format!("t{i}"), "extract", "O1", &[1.0, 1.0], &[1.0, 1.0])).collect();
        let s = summarize(&json!({"rows": rows}));
        let l = &s["levels"][0];
        assert_eq!(l["mean_delta_points"], json!(0.0));
        assert_eq!(l["verdict"], json!("safe"));
        assert_eq!(l["tokens_saved_pct"], json!(40.0));
        assert!(l["tokens_saved_per_point_lost"].is_null());
    }

    #[test]
    fn clear_loss_is_labelled_and_priced_per_point() {
        let rows: Vec<Value> = (0..10).map(|i| row(&format!("t{i}"), "qa", "O3", &[1.0], &[0.8 + (i % 2) as f64 * 0.02])).collect();
        let s = summarize(&json!({"rows": rows}));
        let l = &s["levels"][0];
        assert_eq!(l["verdict"], json!("loss"));
        assert!(l["mean_delta_points"].as_f64().unwrap() < -15.0);
        assert!(l["tokens_saved_per_point_lost"].as_f64().unwrap() > 0.0);
        assert_eq!(l["label"], json!("Quality loss beyond tolerance"));
    }

    #[test]
    fn wide_interval_is_not_shown_safe() {
        let rows = vec![row("a", "qa", "O2", &[1.0], &[1.0]), row("b", "qa", "O2", &[1.0], &[0.0]), row("c", "qa", "O2", &[1.0], &[1.0])];
        let l = &summarize(&json!({"rows": rows}))["levels"][0];
        assert_eq!(l["verdict"], json!("not_shown_safe"));
        let one = &summarize(&json!({"rows": [row("a", "qa", "O2", &[1.0], &[1.0])]}))["levels"][0];
        assert_eq!(one["verdict"], json!("too_few"));
    }

    #[test]
    fn interval_matches_hand_computation() {
        // deltas 0, -10, -20 points: mean -10, sd 10, se 5.7735, t(2)=4.303 -> half 24.84
        let rows = vec![row("a", "k", "O1", &[1.0], &[1.0]), row("b", "k", "O1", &[1.0], &[0.9]), row("c", "k", "O1", &[1.0], &[0.8])];
        let l = &summarize(&json!({"rows": rows}))["levels"][0];
        assert_eq!(l["mean_delta_points"], json!(-10.0));
        assert!((l["ci_high"].as_f64().unwrap() - 14.84).abs() < 0.05);
        assert!((l["ci_low"].as_f64().unwrap() + 34.84).abs() < 0.05);
    }

    #[test]
    fn judge_rows_are_tallied_not_averaged() {
        let rows = vec![json!({"kind": "summarise", "level": "O1", "method": "judge", "judge": ["same", "worse", "same"]})];
        let s = summarize(&json!({"rows": rows}));
        assert_eq!(s["judge"]["O1"]["same"], json!(2));
        assert_eq!(s["judge"]["O1"]["n"], json!(3));
        assert!(s["levels"].as_array().unwrap().is_empty());
    }

    #[test]
    fn agreement_needs_labels_and_the_bar() {
        let mk = |n: usize, bad: usize| -> Value {
            let pairs: Vec<Value> = (0..n).map(|i| json!({"kind": "qa", "judge": "same", "human": if i < bad { "worse" } else { "same" }})).collect();
            agreement(&json!({"pairs": pairs}))
        };
        assert_eq!(mk(10, 0)["status"], json!("too_few_labels"));
        assert_eq!(mk(40, 2)["status"], json!("judge_ok"));
        assert_eq!(mk(40, 10)["status"], json!("needs_human_review"));
        assert_eq!(mk(40, 10)["by_kind"][0]["agreement"], json!(0.75));
    }

    #[test]
    fn review_sample_takes_every_disagreement_and_is_deterministic() {
        let pairs: Vec<Value> = (0..100).map(|i| json!({"id": format!("p{i}"), "kind": if i % 2 == 0 { "qa" } else { "sum" }, "disagree": i == 7 || i == 8})).collect();
        let a = review_sample(&json!({"seed": "s", "pairs": pairs}));
        let b = review_sample(&json!({"seed": "s", "pairs": pairs}));
        assert_eq!(a, b);
        let ids: Vec<&str> = a["ids"].as_array().unwrap().iter().map(|x| x.as_str().unwrap()).collect();
        assert!(ids.contains(&"p7") && ids.contains(&"p8"));
        assert_eq!(ids.len(), 30);
        assert!(ids.iter().any(|i| i[1..].parse::<usize>().unwrap() % 2 == 0) && ids.iter().any(|i| i[1..].parse::<usize>().unwrap() % 2 == 1));
    }

    #[test]
    fn blind_order_varies_and_deblind_undoes_it() {
        let firsts: Vec<bool> = (0..40).map(|i| blind_order(&json!({"seed": "s", "task_id": format!("t{i}"), "sample": 0}))["original_is_a"].as_bool().unwrap()).collect();
        assert!(firsts.iter().any(|b| *b) && firsts.iter().any(|b| !*b));
        assert_eq!(deblind(true, "A"), "worse");
        assert_eq!(deblind(false, "A"), "better");
        assert_eq!(deblind(false, "B"), "worse");
        assert_eq!(deblind(true, "same"), "same");
    }

    #[test]
    fn correlation_relabels_a_tile_that_does_not_track() {
        let tracking: Vec<Value> = (0..10).map(|i| json!({"cbe_delta": i as f64, "quality_delta": i as f64 * 2.0 + 1.0})).collect();
        assert_eq!(correlation(&json!({"pairs": tracking}))["label"], json!("tracks_quality"));
        let noise: Vec<Value> = [1.0, 1.0, -1.0, -1.0, 1.0, 1.0, -1.0, -1.0].iter().enumerate().map(|(i, q)| json!({"cbe_delta": if i % 2 == 0 { 1.0 } else { -1.0 }, "quality_delta": q})).collect();
        assert_eq!(correlation(&json!({"pairs": noise}))["label"], json!("heuristic_only"));
        assert_eq!(correlation(&json!({"pairs": []}))["label"], json!("heuristic_only"));
    }

    #[test]
    fn gate_fails_on_loss_and_only_warns_on_uncertainty() {
        let bad: Vec<Value> = (0..6).map(|i| row(&format!("t{i}"), "k", "O3", &[1.0], &[0.7 + i as f64 * 0.01])).collect();
        let s = summarize(&json!({"rows": bad}));
        let g = gate(&json!({"summary": s}));
        assert_eq!(g["pass"], json!(false));
        let unsure = summarize(&json!({"rows": [row("a", "k", "O1", &[1.0], &[1.0]), row("b", "k", "O1", &[1.0], &[0.0]), row("c", "k", "O1", &[1.0], &[1.0])]}));
        // mean -33.3 here, so gate only O2 (absent) passes; and a level with mean inside tolerance but wide CI warns
        assert_eq!(gate(&json!({"summary": unsure, "levels": ["O2"]}))["pass"], json!(true));
        let wide: Vec<Value> = [0.0, 0.04, -0.04, 0.0].iter().enumerate().map(|(i, d)| row(&format!("t{i}"), "k", "O1", &[0.5], &[0.5 + d])).collect();
        let g2 = gate(&json!({"summary": summarize(&json!({"rows": wide}))}));
        assert_eq!(g2["pass"], json!(true));
        assert_eq!(g2["warnings"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn unknown_op_is_an_error() {
        assert!(call_json("nope", "{}").is_err());
        assert!(call_json("pin", "not json").is_err());
    }

    #[test]
    fn noise_is_not_measured_at_k1_and_measured_from_repeats() {
        let one = noise(&json!({"rows": [{"task_id": "a", "samples": [1.0]}, {"task_id": "b", "samples": [0.0]}]}));
        assert_eq!(one["measured"], json!(false));
        assert!(one["flip_rate"].is_null());
        let rep = noise(&json!({"rows": [{"task_id": "a", "samples": [1.0, 0.0, 1.0]}, {"task_id": "b", "samples": [1.0, 1.0, 1.0]}]}));
        assert_eq!(rep["measured"], json!(true));
        assert_eq!(rep["flip_rate"], json!(0.5));
        assert!((rep["mean_task_sd_points"].as_f64().unwrap() - 28.87).abs() < 0.05);
        let s = summarize(&json!({"rows": [row("a", "k", "O1", &[1.0], &[1.0]), row("b", "k", "O1", &[1.0], &[1.0])]}));
        assert!(s["levels"][0]["noise_points"].is_null());
        assert_eq!(s["levels"][0]["noise_label"], json!("not measured (k=1)"));
    }

    #[test]
    fn delta_inside_the_noise_is_within_noise_not_safe() {
        let mut rows = vec![];
        for i in 0..20 {
            let o: &[f64] = if i < 6 { &[1.0, 0.0, 1.0] } else { &[1.0, 1.0, 1.0] };
            let c: &[f64] = if i == 7 { &[1.0, 1.0, 0.0] } else if i < 6 { &[1.0, 0.0, 1.0] } else { &[1.0, 1.0, 1.0] };
            rows.push(row(&format!("t{i}"), "k", "S", o, c));
        }
        let l = &summarize(&json!({"rows": rows}))["levels"][0];
        assert!(l["mean_delta_points"].as_f64().unwrap() < 0.0);
        assert_eq!(l["verdict"], json!("within_noise"));
        assert_eq!(l["noise_measured"], json!(true));
        assert!(l["power_note"].as_str().unwrap().contains("with 20 tasks"));
        assert!(l["min_detectable_loss_points"].as_f64().unwrap() >= 100.0 / 60.0);
        let same: Vec<Value> = (0..10).map(|i| row(&format!("t{i}"), "k", "S", &[1.0, 0.0], &[1.0, 0.0])).collect();
        assert_eq!(summarize(&json!({"rows": same}))["levels"][0]["verdict"], json!("safe"));
    }

    #[test]
    fn power_note_at_k1_says_noise_not_measured() {
        let rows: Vec<Value> = (0..10).map(|i| row(&format!("t{i}"), "k", "S", &[1.0], &[1.0])).collect();
        let l = &summarize(&json!({"rows": rows}))["levels"][0];
        assert!(l["power_note"].as_str().unwrap().contains("noise not measured"));
        assert_eq!(l["min_detectable_loss_points"], json!(10.0));
    }
}
