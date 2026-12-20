//! Online quality decisions (evaluation v2, phase E5): per-metric floors and degradation rules.
//!
//! Python loads FACTS (a metric's value and sample size in the current window, in the equal window before it, in the
//! trailing 28 days, and the same three one step earlier) and the configured thresholds; this module DECIDES. No I/O, no
//! clock, no panics on any input. The decision is one of:
//!
//! | decision          | meaning |
//! |-------------------|---------|
//! | `not_measured`    | no observation in the current window, or the threshold is invalid. Never a guess. |
//! | `not_enough_data` | fewer observations than `min_n`: no alert can come from a tiny sample. |
//! | `breach`          | the value is below the floor and the 95 % interval around it lies wholly below the floor. |
//! | `degraded`        | the value fell more than `margin` against the previous equal window or the trailing 28 days AND the fall is significant. |
//! | `ok`              | measured, enough data, nothing wrong (or nothing could be compared: `no_baseline`). |
//!
//! Tests used (documented, simple, one-sided where a direction is asked):
//! - Proportion metrics (tool success, cache reads, ...): the 95 % Wilson interval for the floor; the pooled
//!   two-proportion z test for the fall against a reference window.
//! - Mean metrics (judged 0-1 scores): value +- 1.96 se for the floor; Welch's z (normal approximation, n >= min_n >= 5
//!   per side) for the fall. The standard deviation comes from the facts; when it is absent the largest value a 0-1
//!   variable can have (0.5) is used, which can only make the test more cautious.
//! - A fall is significant when z >= 1.645 (one-sided 5 %).
//!
//! Hysteresis: the same decision is made on the facts one step earlier (`prior`). `alert` is true only when the current
//! decision is `breach`/`degraded` AND the prior one was too (it persisted over two evaluations). A breach is also held
//! while the value is still within `RECOVERY` above the floor, so a value hovering at the floor does not flap.

use serde_json::{json, Map, Value};

/// The metrics that may carry thresholds: name, label, kind (`proportion` or `mean`).
pub const METRICS: [(&str, &str, &str); 10] = [
    ("tool_success", "Tool success", "proportion"),
    ("tool_call_validity", "Tool call validity", "proportion"),
    ("no_rework", "No rework loops", "proportion"),
    ("cache_read_share", "Cache reads", "proportion"),
    ("plan_adherence", "Plan adherence", "mean"),
    ("task_completion", "Task completion", "mean"),
    ("answer_relevancy", "Answer relevancy", "mean"),
    ("tool_call_correctness", "Tool call correctness", "mean"),
    ("step_efficiency", "Step efficiency", "mean"),
    ("trajectory_match", "Trajectory match", "mean"),
];
/// The decisions, worst first.
pub const DECISIONS: [&str; 5] = ["breach", "degraded", "ok", "not_enough_data", "not_measured"];
/// Default margin (a fall of this much, as a 0-1 share, is a degradation when significant).
pub const DEFAULT_MARGIN: f64 = 0.10;
/// Default minimum observations (per side of a comparison).
pub const DEFAULT_MIN_N: i64 = 30;
/// A breach is held until the value is this far above the floor.
pub const RECOVERY: f64 = 0.02;
/// One-sided 5 % critical value.
const Z_ONE_SIDED: f64 = 1.645;
/// Two-sided 95 % critical value.
const Z_INTERVAL: f64 = 1.96;
/// Most items one call decides.
pub const MAX_ITEMS: usize = 400;

fn kind_of(metric: &str) -> Option<&'static str> {
    METRICS.iter().find(|m| m.0 == metric).map(|m| m.2)
}

/// The closed lists a settings page renders from.
pub fn options() -> Value {
    json!({
        "metrics": METRICS.iter().map(|m| json!({"metric": m.0, "label": m.1, "kind": m.2})).collect::<Vec<_>>(),
        "decisions": DECISIONS, "default_margin": DEFAULT_MARGIN, "default_min_n": DEFAULT_MIN_N, "recovery": RECOVERY,
        "margin_bounds": [0.01, 0.5], "min_n_bounds": [5, 10_000],
        "baselines": ["previous", "trailing_28d"],
    })
}

fn num(v: Option<&Value>) -> Option<f64> {
    v.and_then(Value::as_f64).filter(|x| x.is_finite())
}

/// One threshold config `{enabled?, floor?, margin?, min_n?}` validated; `null` fields are left out. Err is a code.
pub fn validate(metric: &str, cfg: &Value) -> Result<Value, &'static str> {
    kind_of(metric).ok_or("unknown_metric")?;
    let m = cfg.as_object().ok_or("invalid_threshold")?;
    if m.keys().any(|k| !["enabled", "floor", "margin", "min_n"].contains(&k.as_str())) {
        return Err("invalid_threshold");
    }
    let mut out = Map::new();
    for (k, v) in m {
        if v.is_null() {
            continue;
        }
        match k.as_str() {
            "enabled" => {
                out.insert(k.clone(), Value::Bool(v.as_bool().ok_or("invalid_enabled")?));
            }
            "floor" => {
                let f = num(Some(v)).filter(|f| (0.0..=1.0).contains(f)).ok_or("floor_out_of_range")?;
                out.insert(k.clone(), json!(f));
            }
            "margin" => {
                let f = num(Some(v)).filter(|f| (0.01..=0.5).contains(f)).ok_or("margin_out_of_range")?;
                out.insert(k.clone(), json!(f));
            }
            _ => {
                let n = v.as_i64().filter(|n| (5..=10_000).contains(n)).ok_or("min_n_out_of_range")?;
                out.insert(k.clone(), json!(n));
            }
        }
    }
    Ok(Value::Object(out))
}

/// Effective configs (`{"metrics": [..]}`): `{"defaults": {metric: cfg}, "agents": {agent: {metric: cfg}}, "agent": "" | name}` -> a list of
/// `{metric, enabled, floor, margin, min_n, source}`. An agent's own field beats the workspace default field by field;
/// `source` is `agent` when any field came from the agent's override, else `workspace` (set) or `default` (nothing set).
pub fn resolve(input: &Value) -> Result<Value, &'static str> {
    let defaults = input.get("defaults").and_then(Value::as_object).ok_or("invalid_threshold")?;
    let agent = input.get("agent").and_then(Value::as_str).unwrap_or("");
    let agents = input.get("agents").and_then(Value::as_object);
    let own = if agent.is_empty() { None } else { agents.and_then(|a| a.get(agent)).and_then(Value::as_object) };
    let mut out = Vec::new();
    for (metric, label, kind) in METRICS {
        let d = defaults.get(metric).filter(|v| v.is_object()).map(|v| validate(metric, v)).transpose()?;
        let a = own.and_then(|o| o.get(metric)).filter(|v| v.is_object()).map(|v| validate(metric, v)).transpose()?;
        let pick = |k: &str| a.as_ref().and_then(|x| x.get(k)).or_else(|| d.as_ref().and_then(|x| x.get(k))).cloned();
        let source = if a.as_ref().is_some_and(|x| !x.as_object().is_some_and(Map::is_empty)) {
            "agent"
        } else if d.as_ref().is_some_and(|x| !x.as_object().is_some_and(Map::is_empty)) {
            "workspace"
        } else {
            "default"
        };
        out.push(json!({"metric": metric, "label": label, "kind": kind, "enabled": pick("enabled").and_then(|v| v.as_bool()).unwrap_or(false),
                        "floor": pick("floor").unwrap_or(Value::Null), "margin": pick("margin").unwrap_or(json!(DEFAULT_MARGIN)),
                        "min_n": pick("min_n").unwrap_or(json!(DEFAULT_MIN_N)), "source": source}));
    }
    Ok(json!({"metrics": out}))
}

#[derive(Clone, Copy)]
struct Fig {
    value: f64,
    n: i64,
    sd: Option<f64>,
}

fn fig(v: Option<&Value>) -> Option<Fig> {
    let o = v?.as_object()?;
    let n = o.get("n").and_then(Value::as_i64).filter(|n| *n > 0)?;
    let value = num(o.get("value")).filter(|x| (0.0..=1.0).contains(x))?;
    Some(Fig { value, n, sd: num(o.get("sd")).filter(|s| (0.0..=0.5).contains(s)) })
}

fn wilson(p: f64, n: f64) -> (f64, f64) {
    let z2 = Z_INTERVAL * Z_INTERVAL;
    let denom = 1.0 + z2 / n;
    let centre = (p + z2 / (2.0 * n)) / denom;
    let half = Z_INTERVAL * ((p * (1.0 - p) / n + z2 / (4.0 * n * n)).sqrt()) / denom;
    ((centre - half).max(0.0), (centre + half).min(1.0))
}

fn interval(kind: &str, f: &Fig) -> (f64, f64) {
    let n = f.n as f64;
    if kind == "proportion" {
        wilson(f.value, n)
    } else {
        let half = Z_INTERVAL * f.sd.unwrap_or(0.5) / n.sqrt();
        ((f.value - half).max(0.0), (f.value + half).min(1.0))
    }
}

/// z of the fall from `reference` to `current` (positive when the value fell).
fn fall_z(kind: &str, reference: &Fig, current: &Fig) -> (f64, f64) {
    let diff = reference.value - current.value;
    let (n1, n2) = (reference.n as f64, current.n as f64);
    let se = if kind == "proportion" {
        let pooled = (reference.value * n1 + current.value * n2) / (n1 + n2);
        (pooled * (1.0 - pooled) * (1.0 / n1 + 1.0 / n2)).sqrt()
    } else {
        let (s1, s2) = (reference.sd.unwrap_or(0.5), current.sd.unwrap_or(0.5));
        (s1 * s1 / n1 + s2 * s2 / n2).sqrt()
    };
    let z = if se > 0.0 { diff / se } else if diff > 0.0 { f64::INFINITY } else { 0.0 };
    (diff, z)
}

struct Verdict {
    decision: &'static str,
    reason: &'static str,
    value: Option<f64>,
    n: i64,
    reference: Option<(&'static str, f64, i64)>,
    drop: Option<f64>,
    z: Option<f64>,
}

struct Cfg {
    floor: Option<f64>,
    margin: f64,
    min_n: i64,
}

fn verdict(kind: &str, cfg: &Cfg, facts: &Value, held: bool) -> Verdict {
    let none = |decision, reason, value, n| Verdict { decision, reason, value, n, reference: None, drop: None, z: None };
    let Some(cur) = fig(facts.get("current")) else { return none("not_measured", "no_observations", None, 0) };
    if cur.n < cfg.min_n {
        return none("not_enough_data", "below_min_n", Some(cur.value), cur.n);
    }
    let mut below_floor_unproven = false;
    if let Some(floor) = cfg.floor {
        let (_, high) = interval(kind, &cur);
        if cur.value < floor && high < floor {
            return Verdict { decision: "breach", reason: "below_floor", value: Some(cur.value), n: cur.n, reference: None,
                             drop: Some(floor - cur.value), z: None };
        }
        if held && cur.value < floor + RECOVERY {
            return Verdict { decision: "breach", reason: "below_floor_recovering", value: Some(cur.value), n: cur.n, reference: None,
                             drop: Some((floor - cur.value).max(0.0)), z: None };
        }
        below_floor_unproven = cur.value < floor;
    }
    let mut compared = false;
    let mut best: Option<Verdict> = None;
    for (name, key, reason) in [("previous", "previous", "dropped_vs_previous"), ("trailing_28d", "baseline", "dropped_vs_baseline")] {
        let Some(r) = fig(facts.get(key)).filter(|r| r.n >= cfg.min_n) else { continue };
        compared = true;
        let (diff, z) = fall_z(kind, &r, &cur);
        if diff > cfg.margin && z >= Z_ONE_SIDED && best.as_ref().map_or(true, |b| diff > b.drop.unwrap_or(0.0)) {
            best = Some(Verdict { decision: "degraded", reason, value: Some(cur.value), n: cur.n, reference: Some((name, r.value, r.n)),
                                  drop: Some(diff), z: Some(z) });
        }
    }
    if let Some(b) = best {
        return b;
    }
    let reason = if below_floor_unproven { "below_floor_not_significant" } else if !compared && cfg.floor.is_none() { "no_baseline" } else { "within_thresholds" };
    none("ok", reason, Some(cur.value), cur.n)
}

fn cfg_of(item: &Map<String, Value>) -> Result<Cfg, ()> {
    let floor = match item.get("floor") {
        None | Some(Value::Null) => None,
        Some(v) => Some(num(Some(v)).filter(|f| (0.0..=1.0).contains(f)).ok_or(())?),
    };
    let margin = match item.get("margin") {
        None | Some(Value::Null) => DEFAULT_MARGIN,
        Some(v) => num(Some(v)).filter(|f| (0.01..=0.5).contains(f)).ok_or(())?,
    };
    let min_n = match item.get("min_n") {
        None | Some(Value::Null) => DEFAULT_MIN_N,
        Some(v) => v.as_i64().filter(|n| (5..=10_000).contains(n)).ok_or(())?,
    };
    Ok(Cfg { floor, margin, min_n })
}

fn fmt(x: f64) -> String {
    format!("{:.2}", x)
}

fn label_of(metric: &str) -> &'static str {
    METRICS.iter().find(|m| m.0 == metric).map_or("metric", |m| m.1)
}

fn explain(metric: &str, window: &str, cfg: &Cfg, v: &Verdict) -> String {
    let name = label_of(metric);
    let val = v.value.map(fmt).unwrap_or_default();
    match v.reason {
        "no_observations" => format!("{name} was not measured in the last {window}."),
        "below_min_n" => format!("{name}: not enough data in the last {window} (n={}, at least {} needed).", v.n, cfg.min_n),
        "below_floor" | "below_floor_recovering" => format!(
            "{name} is {val} over the last {window} (n={}), below the {} floor{}.", v.n, fmt(cfg.floor.unwrap_or(0.0)),
            if v.reason == "below_floor" { "" } else { " (held until it is clearly back above it)" }),
        "dropped_vs_previous" | "dropped_vs_baseline" => {
            let (what, rv, rn) = v.reference.map_or(("", 0.0, 0), |r| (r.0, r.1, r.2));
            let against = if what == "previous" { format!("the previous {window}") } else { "the trailing 28 days".to_string() };
            format!("{name} fell {} to {val} over the last {window} (n={}) from {} (n={rn}) in {against}.", fmt(v.drop.unwrap_or(0.0)), v.n, fmt(rv))
        }
        "below_floor_not_significant" => format!("{name} is {val} (n={}), under the floor but not by more than chance allows yet.", v.n),
        "no_baseline" => format!("{name} is {val} over the last {window} (n={}); no earlier window to compare with yet.", v.n),
        _ => format!("{name} is {val} over the last {window} (n={}), within its thresholds.", v.n),
    }
}

fn safe_id(s: &str) -> String {
    s.chars().map(|c| if c.is_ascii_alphanumeric() || "_.-".contains(c) { c } else { '_' }).collect()
}

fn fnv(s: &str) -> u32 {
    s.bytes().fold(0x811c_9dc5u32, |h, b| (h ^ u32::from(b)).wrapping_mul(0x0100_0193))
}

/// The id of a metric alert subject: `workspace:agent:metric`, 64 characters at most, id-shaped; a long or odd one is cut
/// and given a hash of the original so two different agents never share an alert.
pub fn subject_id(workspace: &str, agent: &str, metric: &str) -> String {
    let full = format!("{workspace}\u{1f}{agent}\u{1f}{metric}");
    let (ws, ag) = (safe_id(workspace), if agent.is_empty() { "all".to_string() } else { safe_id(agent) });
    let plain = format!("{ws}:{ag}:{metric}");
    if plain.len() <= 64 && ws == workspace && (agent.is_empty() || ag == agent) {
        return plain;
    }
    let cut = |s: &str, n: usize| s.chars().take(n).collect::<String>();
    format!("{}:{}:{}:{:08x}", cut(&ws, 14), cut(&ag, 14), cut(metric, 14), fnv(&full))
}

fn decide_item(item: &Value) -> Value {
    let Some(o) = item.as_object() else { return json!({"decision": "not_measured", "reason": "invalid_threshold", "alert": false}) };
    let metric = o.get("metric").and_then(Value::as_str).unwrap_or("");
    let agent = o.get("agent").and_then(Value::as_str).unwrap_or("");
    let workspace = o.get("workspace").and_then(Value::as_str).unwrap_or("");
    let window = o.get("window").and_then(Value::as_str).filter(|w| w.len() <= 8 && !w.is_empty()).unwrap_or("7d");
    let base = |decision: &str, reason: &str, text: String| json!({
        "metric": metric, "agent": agent, "workspace": workspace, "decision": decision, "reason": reason, "alert": false,
        "severity": null, "value": null, "n": 0, "floor": null, "margin": null, "min_n": null, "reference": null, "drop": null, "z": null,
        "explanation": text, "subject_id": subject_id(workspace, agent, metric), "window": window});
    let Some(kind) = kind_of(metric) else { return base("not_measured", "unknown_metric", "This metric has no quality thresholds.".into()) };
    let Ok(cfg) = cfg_of(o) else { return base("not_measured", "invalid_threshold", format!("{}: the threshold is not valid.", label_of(metric))) };
    let empty = json!({});
    let facts = o.get("facts").filter(|f| f.is_object()).unwrap_or(&empty);
    let prior = o.get("prior").filter(|f| f.is_object()).map(|p| verdict(kind, &cfg, p, false));
    let held = prior.as_ref().is_some_and(|p| p.decision == "breach");
    let v = verdict(kind, &cfg, facts, held);
    let bad = |d: &str| d == "breach" || d == "degraded";
    let alert = bad(v.decision) && prior.as_ref().is_some_and(|p| bad(p.decision));
    let severity = match v.decision { "breach" => json!("critical"), "degraded" => json!("warning"), _ => Value::Null };
    let mut text = explain(metric, window, &cfg, &v);
    if bad(v.decision) && !alert {
        text.push_str(" Waiting for the next evaluation to confirm before alerting.");
    }
    let mut out = base(v.decision, v.reason, text);
    out["alert"] = json!(alert);
    out["severity"] = severity;
    out["value"] = v.value.map_or(Value::Null, |x| json!((x * 10_000.0).round() / 10_000.0));
    out["n"] = json!(v.n);
    out["floor"] = cfg.floor.map_or(Value::Null, |f| json!(f));
    out["margin"] = json!(cfg.margin);
    out["min_n"] = json!(cfg.min_n);
    out["reference"] = v.reference.map_or(Value::Null, |r| json!({"baseline": r.0, "value": r.1, "n": r.2}));
    out["drop"] = v.drop.map_or(Value::Null, |x| json!((x * 10_000.0).round() / 10_000.0));
    out["z"] = v.z.filter(|z| z.is_finite()).map_or(Value::Null, |z| json!((z * 100.0).round() / 100.0));
    out
}

/// `{"items": [{metric, agent?, workspace?, window?, floor?, margin?, min_n?, facts: {current, previous?, baseline?},
/// prior?: {current, previous?, baseline?}}]}` -> `{"results": [...], "worst": decision}`. A figure is
/// `{value, n, sd?}`. Disabled metrics are not sent (the caller filters); every item sent is decided.
pub fn decide(input: &Value) -> Result<Value, &'static str> {
    let items = input.get("items").and_then(Value::as_array).ok_or("invalid_quality")?;
    if items.len() > MAX_ITEMS {
        return Err("too_many_items");
    }
    let results: Vec<Value> = items.iter().map(decide_item).collect();
    let rank = |d: &str| DECISIONS.iter().position(|x| *x == d).unwrap_or(DECISIONS.len());
    let worst = results.iter().filter_map(|r| r["decision"].as_str()).min_by_key(|d| rank(d)).unwrap_or("not_measured");
    Ok(json!({"results": results, "worst": worst}))
}

/// `application_config` actions of the quality family.
pub fn call(action: &str, input: &Value) -> Result<Value, &'static str> {
    match action {
        "quality_options" => Ok(options()),
        "quality_validate" => {
            let metric = input.get("metric").and_then(Value::as_str).ok_or("unknown_metric")?;
            validate(metric, input.get("config").unwrap_or(&Value::Null))
        }
        "quality_resolve" => resolve(input),
        "quality_decide" => decide(input),
        _ => Err("unknown_action"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(item: Value) -> Value {
        decide(&json!({"items": [item]})).unwrap()["results"][0].clone()
    }
    fn f(value: f64, n: i64) -> Value {
        json!({"value": value, "n": n})
    }
    fn item(metric: &str, cur: Value, prev: Value, base: Value, floor: Option<f64>) -> Value {
        json!({"metric": metric, "workspace": "ws_a", "window": "7d", "floor": floor, "facts": {"current": cur, "previous": prev, "baseline": base}})
    }

    #[test]
    fn zero_data_is_not_measured() {
        let r = d(item("tool_success", Value::Null, Value::Null, Value::Null, Some(0.9)));
        assert_eq!((r["decision"].as_str(), r["reason"].as_str(), r["alert"].as_bool()), (Some("not_measured"), Some("no_observations"), Some(false)));
        let r = d(item("tool_success", f(0.5, 0), Value::Null, Value::Null, Some(0.9)));
        assert_eq!(r["decision"], "not_measured");
    }

    #[test]
    fn tiny_samples_never_alert() {
        let mut it = item("tool_success", f(0.0, 5), f(1.0, 200), f(1.0, 900), Some(0.9));
        it["prior"] = it["facts"].clone();
        let r = d(it);
        assert_eq!((r["decision"].as_str(), r["alert"].as_bool()), (Some("not_enough_data"), Some(false)));
        assert!(r["explanation"].as_str().unwrap().contains("n=5"));
    }

    #[test]
    fn breach_needs_the_interval_below_the_floor() {
        // 0.70 with n=100: Wilson upper ~0.78 < 0.8 -> breach
        assert_eq!(d(item("tool_success", f(0.70, 100), Value::Null, Value::Null, Some(0.8)))["decision"], "breach");
        // 0.78 with n=40: upper ~0.89 >= 0.8 -> not proven
        let r = d(item("tool_success", f(0.78, 40), Value::Null, Value::Null, Some(0.8)));
        assert_eq!((r["decision"].as_str(), r["reason"].as_str()), (Some("ok"), Some("below_floor_not_significant")));
        // at or above the floor
        assert_eq!(d(item("tool_success", f(0.85, 100), Value::Null, Value::Null, Some(0.8)))["reason"], "within_thresholds");
    }

    #[test]
    fn mean_metrics_use_the_standard_deviation_or_the_cautious_bound() {
        let mut it = item("task_completion", f(0.62, 45), Value::Null, Value::Null, Some(0.8));
        // worst-case sd 0.5: half width 1.96*0.5/sqrt(45)=0.146 -> upper 0.766 < 0.8: breach
        assert_eq!(d(it.clone())["decision"], "breach");
        it["facts"]["current"]["sd"] = json!(0.4);
        assert_eq!(d(it.clone())["decision"], "breach");
        it["facts"]["current"] = json!({"value": 0.74, "n": 45, "sd": 0.5});
        assert_eq!(d(it)["decision"], "ok");
    }

    #[test]
    fn degradation_needs_margin_and_significance() {
        // 0.60 vs 0.85 previous, n 100 each: z ~ 3.7, drop .25 > .10
        let r = d(item("tool_success", f(0.60, 100), f(0.85, 100), Value::Null, None));
        assert_eq!((r["decision"].as_str(), r["reason"].as_str()), (Some("degraded"), Some("dropped_vs_previous")));
        assert_eq!(r["reference"]["baseline"], "previous");
        assert!(r["explanation"].as_str().unwrap().contains("fell 0.25 to 0.60 over the last 7d (n=100)"));
        // a 0.08 drop is under the margin even though n is large
        assert_eq!(d(item("tool_success", f(0.80, 5000), f(0.88, 5000), Value::Null, None))["decision"], "ok");
        // a 0.12 drop with n=30 each is not significant (z ~ 1.2)
        assert_eq!(d(item("tool_success", f(0.70, 30), f(0.82, 30), Value::Null, None))["decision"], "ok");
        // drop against the 28 day baseline when the previous window has gaps (n below the minimum)
        let r = d(item("tool_success", f(0.60, 100), f(0.9, 3), f(0.85, 800), None));
        assert_eq!((r["decision"].as_str(), r["reason"].as_str()), (Some("degraded"), Some("dropped_vs_baseline")));
    }

    #[test]
    fn newly_enabled_metric_has_no_baseline_and_says_so() {
        let r = d(item("tool_success", f(0.9, 100), Value::Null, Value::Null, None));
        assert_eq!((r["decision"].as_str(), r["reason"].as_str()), (Some("ok"), Some("no_baseline")));
        // with a floor it is checked against the floor alone
        let r = d(item("tool_success", f(0.95, 100), Value::Null, Value::Null, Some(0.9)));
        assert_eq!(r["reason"], "within_thresholds");
    }

    #[test]
    fn an_alert_needs_two_evaluations_in_a_row() {
        let cur = json!({"current": f(0.60, 100), "previous": f(0.85, 100)});
        let mut it = json!({"metric": "tool_success", "workspace": "w", "facts": cur.clone()});
        let r = d(it.clone());
        assert_eq!((r["decision"].as_str(), r["alert"].as_bool()), (Some("degraded"), Some(false)));
        assert!(r["explanation"].as_str().unwrap().contains("confirm"));
        it["prior"] = json!({"current": f(0.61, 100), "previous": f(0.85, 100)});
        let r = d(it.clone());
        assert_eq!((r["decision"].as_str(), r["alert"].as_bool(), r["severity"].as_str()), (Some("degraded"), Some(true), Some("warning")));
        // the prior was fine: still not an alert
        it["prior"] = json!({"current": f(0.84, 100), "previous": f(0.85, 100)});
        assert_eq!(d(it)["alert"], false);
    }

    #[test]
    fn a_breach_is_held_until_clearly_above_the_floor() {
        // value 0.81 with floor 0.8 and a breach one step earlier: held (within 0.02 above the floor)
        let mut it = item("tool_success", f(0.81, 400), Value::Null, Value::Null, Some(0.8));
        it["prior"] = json!({"current": f(0.70, 400)});
        let r = d(it.clone());
        assert_eq!((r["decision"].as_str(), r["reason"].as_str(), r["alert"].as_bool()), (Some("breach"), Some("below_floor_recovering"), Some(true)));
        // clearly back
        it["facts"]["current"] = f(0.84, 400);
        assert_eq!(d(it.clone())["decision"], "ok");
        // no breach before: no holding
        it["prior"] = json!({"current": f(0.83, 400)});
        it["facts"]["current"] = f(0.81, 400);
        assert_eq!(d(it)["decision"], "ok");
    }

    #[test]
    fn invalid_thresholds_are_not_measured_never_a_guess() {
        for floor in [1.5, -0.1] {
            let r = d(item("tool_success", f(0.5, 100), Value::Null, Value::Null, Some(floor)));
            assert_eq!((r["decision"].as_str(), r["reason"].as_str()), (Some("not_measured"), Some("invalid_threshold")));
        }
        assert_eq!(d(item("nonsense", f(0.5, 100), Value::Null, Value::Null, None))["reason"], "unknown_metric");
        assert_eq!(validate("tool_success", &json!({"floor": 1.2})), Err("floor_out_of_range"));
        assert_eq!(validate("tool_success", &json!({"margin": 0.9})), Err("margin_out_of_range"));
        assert_eq!(validate("tool_success", &json!({"min_n": 2})), Err("min_n_out_of_range"));
        assert_eq!(validate("tool_success", &json!({"enabled": "yes"})), Err("invalid_enabled"));
        assert_eq!(validate("tool_success", &json!({"x": 1})), Err("invalid_threshold"));
        assert_eq!(validate("nope", &json!({})), Err("unknown_metric"));
        assert_eq!(validate("tool_success", &json!({"floor": 0.9, "margin": null})).unwrap(), json!({"floor": 0.9}));
    }

    #[test]
    fn an_agent_override_beats_the_workspace_default_field_by_field() {
        let input = json!({"defaults": {"tool_success": {"enabled": true, "floor": 0.9, "margin": 0.1}},
                           "agents": {"billing": {"tool_success": {"floor": 0.7}}}, "agent": "billing"});
        let r = resolve(&input).unwrap()["metrics"].clone();
        let row = r.as_array().unwrap().iter().find(|x| x["metric"] == "tool_success").unwrap();
        assert_eq!((row["floor"].as_f64(), row["enabled"].as_bool(), row["margin"].as_f64(), row["source"].as_str()),
                   (Some(0.7), Some(true), Some(0.1), Some("agent")));
        let ws = resolve(&json!({"defaults": input["defaults"], "agents": input["agents"], "agent": ""})).unwrap()["metrics"].clone();
        let row = ws.as_array().unwrap().iter().find(|x| x["metric"] == "tool_success").unwrap();
        assert_eq!((row["floor"].as_f64(), row["source"].as_str()), (Some(0.9), Some("workspace")));
        let other = resolve(&json!({"defaults": input["defaults"], "agents": input["agents"], "agent": "other"})).unwrap()["metrics"].clone();
        assert_eq!(other.as_array().unwrap().iter().find(|x| x["metric"] == "tool_success").unwrap()["floor"], 0.9);
        let unset = resolve(&json!({"defaults": {}, "agent": ""})).unwrap()["metrics"].clone();
        assert_eq!(unset[0]["enabled"], false);
        assert_eq!(unset[0]["source"], "default");
    }

    #[test]
    fn subject_ids_are_id_shaped_distinct_and_bounded() {
        assert_eq!(subject_id("ws_a", "", "tool_success"), "ws_a:all:tool_success");
        let a = subject_id("ws_a", "agent with spaces/and slashes and a very long name that goes on", "task_completion");
        let b = subject_id("ws_a", "agent with spaces/and slashes and a very long name that goes on!", "task_completion");
        assert!(a.len() <= 64 && a.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.-:".contains(&c)), "{a}");
        assert_ne!(a, b);
    }

    #[test]
    fn bad_input_is_refused_not_panicked_on() {
        assert_eq!(decide(&json!({})), Err("invalid_quality"));
        assert_eq!(decide(&json!({"items": [1, "x", null, {"metric": 3}]})).unwrap()["worst"], "not_measured");
        let many = vec![json!({}); MAX_ITEMS + 1];
        assert_eq!(decide(&json!({"items": many})), Err("too_many_items"));
        // NaN-like and out of range figures are ignored as unmeasured
        let r = d(item("tool_success", json!({"value": 3.0, "n": 100}), Value::Null, Value::Null, None));
        assert_eq!(r["decision"], "not_measured");
    }

    #[test]
    fn worst_decision_orders_breach_first() {
        let out = decide(&json!({"items": [
            item("tool_success", f(0.95, 100), Value::Null, Value::Null, Some(0.9)),
            item("task_completion", f(0.3, 100), Value::Null, Value::Null, Some(0.8)),
            item("step_efficiency", Value::Null, Value::Null, Value::Null, None)]})).unwrap();
        assert_eq!(out["worst"], "breach");
        assert_eq!(out["results"].as_array().unwrap().len(), 3);
    }
}
