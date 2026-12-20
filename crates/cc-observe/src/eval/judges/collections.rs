//! Metric collections: a named set of members, each a pinned judge or a free built-in metric, with a pass bar and a weight.

use serde_json::{json, Value};

use super::{num, s};

pub const MAX_MEMBERS: usize = 20;
/// Mechanical metrics from the metric library: no model call, no cost.
pub const FREE_METRICS: [&str; 3] = ["json_correctness", "step_efficiency", "trajectory_match"];

/// Problems with a member list (stable codes).
pub fn validate_members(members: &[Value]) -> Vec<Value> {
    let mut errs = Vec::new();
    let mut e = |i: usize, c: &str, m: String| errs.push(json!({"member": i, "code": c, "message": m}));
    if members.is_empty() {
        e(0, "empty", "A collection needs at least one member.".into());
    }
    if members.len() > MAX_MEMBERS {
        e(0, "too_many", format!("At most {MAX_MEMBERS} members."));
    }
    let mut seen: Vec<String> = Vec::new();
    for (i, m) in members.iter().enumerate() {
        let (kind, id) = (s(m, "kind"), s(m, "id"));
        match kind {
            "judge" => {
                if id.is_empty() || m.get("version").and_then(Value::as_i64).unwrap_or(0) < 1 {
                    e(i, "bad_judge", "A judge member needs an id and a pinned version.".into());
                }
            }
            "metric" => {
                if !FREE_METRICS.contains(&id) {
                    e(i, "bad_metric", format!("'{id}' is not a free metric."));
                }
            }
            _ => e(i, "bad_kind", "A member is a judge or a metric.".into()),
        }
        let key = format!("{kind}:{id}");
        if seen.contains(&key) {
            e(i, "duplicate", "A member appears once.".into());
        }
        seen.push(key);
        match num(m, "pass_bar") {
            Some(b) if b.is_finite() && (0.0..=1.0).contains(&b) => {}
            _ => e(i, "bad_bar", "The pass bar is a number from 0 to 1.".into()),
        }
        match num(m, "weight") {
            Some(w) if w.is_finite() && w > 0.0 => {}
            _ => e(i, "bad_weight", "The weight is a number above 0.".into()),
        }
    }
    errs
}

pub fn validate_op(v: &Value) -> Result<Value, String> {
    let m = v.get("members").and_then(Value::as_array).ok_or("validate_members needs 'members'")?;
    let errs = validate_members(m);
    Ok(json!({"valid": errs.is_empty(), "errors": errs}))
}

/// Split members into the judges a rule or run must queue (each with its slug, supplied by the caller in `slugs`:
/// judge_id -> slug) and the free metrics that run without a call.
pub fn expand_op(v: &Value) -> Result<Value, String> {
    let m = v.get("members").and_then(Value::as_array).ok_or("expand needs 'members'")?;
    let slugs = v.get("slugs").cloned().unwrap_or(Value::Null);
    let (mut judges, mut free) = (Vec::new(), Vec::new());
    for x in m {
        if s(x, "kind") == "judge" {
            judges.push(json!({"judge_id": s(x, "id"), "version": x["version"], "slug": slugs.get(s(x, "id")).and_then(Value::as_str).unwrap_or(s(x, "id")),
                "pass_bar": x["pass_bar"], "weight": x["weight"]}));
        } else {
            free.push(json!({"metric": s(x, "id"), "pass_bar": x["pass_bar"], "weight": x["weight"]}));
        }
    }
    Ok(json!({"judges": judges, "free_metrics": free}))
}

/// Verdict from per-member mean scores (`scores`: slug or metric name -> 0..1 or null). A member with no score is
/// `unscored`, never a pass; the collection passes only when every member passes (and none is unscored).
pub fn verdict_op(v: &Value) -> Result<Value, String> {
    let m = v.get("members").and_then(Value::as_array).ok_or("verdict needs 'members'")?;
    let scores = v.get("scores").cloned().unwrap_or(Value::Null);
    let (mut rows, mut all, mut wsum, mut wtot) = (Vec::new(), true, 0.0, 0.0);
    for x in m {
        let name = x.get("slug").and_then(Value::as_str).unwrap_or(s(x, "id"));
        let bar = num(x, "pass_bar").unwrap_or(0.5);
        let w = num(x, "weight").unwrap_or(1.0);
        match scores.get(name).and_then(Value::as_f64) {
            Some(sc) => {
                let pass = sc >= bar;
                all &= pass;
                wsum += sc * w;
                wtot += w;
                rows.push(json!({"name": name, "score": sc, "pass_bar": bar, "pass": pass}));
            }
            None => {
                all = false;
                rows.push(json!({"name": name, "score": null, "pass_bar": bar, "pass": null}));
            }
        }
    }
    Ok(json!({"pass": all && !rows.is_empty(), "members": rows, "weighted_mean": if wtot > 0.0 { json!(wsum / wtot) } else { Value::Null }}))
}

/// The input of the existing `gate` op: every member's pass bar as a per-metric floor.
pub fn gate_inputs_op(v: &Value) -> Result<Value, String> {
    let m = v.get("members").and_then(Value::as_array).ok_or("gate_inputs needs 'members'")?;
    let mut floors = serde_json::Map::new();
    for x in m {
        let name = x.get("slug").and_then(Value::as_str).unwrap_or(s(x, "id"));
        floors.insert(name.to_string(), x["pass_bar"].clone());
    }
    Ok(json!({"per_metric_fail_under": floors}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mem(kind: &str, id: &str, bar: f64) -> Value {
        json!({"kind": kind, "id": id, "version": 1, "pass_bar": bar, "weight": 1.0})
    }

    #[test]
    fn members_are_validated() {
        assert!(validate_members(&[mem("judge", "j1", 0.7), mem("metric", "json_correctness", 1.0)]).is_empty());
        let codes: Vec<String> = validate_members(&[mem("metric", "g_eval", 0.5), mem("judge", "j1", 2.0), mem("judge", "j1", 0.5)])
            .iter().map(|e| e["code"].as_str().unwrap().to_string()).collect();
        for c in ["bad_metric", "bad_bar", "duplicate"] {
            assert!(codes.contains(&c.to_string()), "{c}");
        }
        assert!(!validate_members(&[]).is_empty());
    }

    #[test]
    fn expand_splits_judges_from_free_metrics() {
        let r = expand_op(&json!({"members": [mem("judge", "j1", 0.7), mem("metric", "step_efficiency", 0.5)], "slugs": {"j1": "helpful"}})).unwrap();
        assert_eq!(r["judges"][0]["slug"], "helpful");
        assert_eq!(r["free_metrics"][0]["metric"], "step_efficiency");
    }

    #[test]
    fn verdict_needs_every_member_to_pass_and_unscored_is_not_a_pass() {
        let mut a = mem("judge", "j1", 0.7);
        a["slug"] = json!("helpful");
        let b = mem("metric", "step_efficiency", 0.5);
        let ok = verdict_op(&json!({"members": [a.clone(), b.clone()], "scores": {"helpful": 0.8, "step_efficiency": 0.6}})).unwrap();
        assert_eq!(ok["pass"], true);
        let low = verdict_op(&json!({"members": [a.clone(), b.clone()], "scores": {"helpful": 0.6, "step_efficiency": 0.6}})).unwrap();
        assert_eq!(low["pass"], false);
        let none = verdict_op(&json!({"members": [a, b], "scores": {"helpful": 0.9}})).unwrap();
        assert_eq!(none["pass"], false);
        assert!(none["members"][1]["pass"].is_null());
    }

    #[test]
    fn gate_inputs_map_bars_to_floors() {
        let r = gate_inputs_op(&json!({"members": [mem("metric", "json_correctness", 1.0)]})).unwrap();
        assert_eq!(r["per_metric_fail_under"]["json_correctness"], 1.0);
    }
}
