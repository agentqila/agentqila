//! Rules: which finished runs a rule picks (scope, filters, stable sampling) and which judge executions to queue.

use serde_json::{json, Value};

use super::defs::{self, SAMPLING_CEILING_FREE_BELOW_USD, SAMPLING_CEILING_PCT};
use super::{num, s, strs};

/// Narrowness of a scope kind: a narrower definition of a slug wins.
pub fn scope_rank(kind: &str) -> u8 {
    match kind {
        "system" => 0,
        "org" => 1,
        "department" => 2,
        "workspace" => 3,
        "application" => 4,
        "agent" => 5,
        _ => 0,
    }
}

/// Whether a run (its org, department, workspace, application, agent) is inside a scope.
pub fn in_scope(kind: &str, scope_id: &str, run: &Value) -> bool {
    match kind {
        "system" => true,
        "org" => !scope_id.is_empty() && s(run, "org_id") == scope_id,
        "department" => !scope_id.is_empty() && s(run, "department_id") == scope_id,
        "workspace" => !scope_id.is_empty() && s(run, "workspace_id") == scope_id,
        "application" => !scope_id.is_empty() && s(run, "application_id") == scope_id,
        "agent" => !scope_id.is_empty() && s(run, "agent") == scope_id,
        _ => false,
    }
}

fn filter_ok(filters: &Value, field: &str, run_value: &str) -> bool {
    let want = strs(filters, field);
    want.is_empty() || want.iter().any(|w| w == run_value)
}

/// Whether the run passes a rule's filters (an empty list means no filter on that field).
pub fn filters_match(filters: &Value, run: &Value) -> bool {
    let tags = strs(run, "tags");
    let want_tags = strs(filters, "tags");
    filter_ok(filters, "workspaces", s(run, "workspace_id"))
        && filter_ok(filters, "applications", s(run, "application_id"))
        && filter_ok(filters, "agents", s(run, "agent"))
        && filter_ok(filters, "models", s(run, "model"))
        && (want_tags.is_empty() || want_tags.iter().any(|t| tags.contains(t)))
}

/// Stable sampling: a run is always in or out for one rule. Basis points of blake3(run_id, rule_id).
pub fn sampled_in(run_id: &str, rule_id: &str, pct: f64) -> bool {
    if !pct.is_finite() || pct <= 0.0 {
        return false;
    }
    let bps = (pct.min(100.0) * 100.0).round() as u64;
    let h = blake3::hash(format!("{run_id}\u{1f}{rule_id}").as_bytes());
    let b = h.as_bytes();
    let n = u64::from_le_bytes([b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]]);
    n % 10_000 < bps
}

/// The executions to queue for one run. Paused and disabled rules queue nothing; the same judge slug is judged once
/// (highest priority, then narrowest scope, then rule id), the others are recorded as `duplicate`.
pub fn resolve(run: &Value, rules: &[Value], kill_switch: bool) -> Value {
    let run_id = s(run, "run_id");
    let (mut not_sampled, mut matched) = (0u32, 0u32);
    let mut skipped: Vec<Value> = Vec::new();
    let mut cands: Vec<(i64, u8, String, Value)> = Vec::new(); // (priority, rank, rule_id, execution)
    for r in rules {
        let rule_id = s(r, "rule_id");
        if !r.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
            continue;
        }
        if !in_scope(s(r, "scope_kind"), s(r, "scope_id"), run) || !filters_match(r.get("filters").unwrap_or(&Value::Null), run) {
            continue;
        }
        matched += 1;
        if !sampled_in(run_id, rule_id, num(r, "sample_pct").unwrap_or(0.0)) {
            not_sampled += 1;
            continue;
        }
        let judges = r.get("judges").and_then(Value::as_array).cloned().unwrap_or_default();
        if kill_switch {
            skipped.push(json!({"rule_id": rule_id, "slug": "", "code": "kill_switch"}));
            continue;
        }
        if s(r, "paused_reason") == "cap" {
            skipped.push(json!({"rule_id": rule_id, "slug": "", "code": "rule_paused_cap"}));
            continue;
        }
        if !s(r, "paused_reason").is_empty() {
            continue;
        }
        let prio = r.get("priority").and_then(Value::as_i64).unwrap_or(0);
        let rank = scope_rank(s(r, "scope_kind"));
        for j in judges {
            cands.push((prio, rank, rule_id.to_string(),
                json!({"rule_id": rule_id, "judge_id": s(&j, "judge_id"), "version": j.get("version").cloned().unwrap_or(Value::Null), "slug": s(&j, "slug")})));
        }
    }
    // best first: higher priority, narrower scope, then rule id for a stable tie-break
    cands.sort_by(|a, b| b.0.cmp(&a.0).then(b.1.cmp(&a.1)).then(a.2.cmp(&b.2)));
    let mut seen: Vec<String> = Vec::new();
    let mut queue: Vec<Value> = Vec::new();
    for (_, _, _, ex) in cands {
        let slug = ex["slug"].as_str().unwrap_or("").to_string();
        if seen.contains(&slug) {
            skipped.push(json!({"rule_id": ex["rule_id"], "slug": slug, "code": "duplicate", "judge_id": ex["judge_id"], "version": ex["version"]}));
        } else {
            seen.push(slug);
            queue.push(ex);
        }
    }
    json!({"queue": queue, "skipped": skipped, "not_sampled": not_sampled, "matched": matched})
}

pub fn resolve_op(v: &Value) -> Result<Value, String> {
    let run = v.get("run").ok_or("resolve needs a 'run'")?;
    let rules = v.get("rules").and_then(Value::as_array).ok_or("resolve needs a 'rules' array")?;
    Ok(resolve(run, rules, v.get("kill_switch").and_then(Value::as_bool).unwrap_or(false)))
}

/// Problems with a rule definition (stable codes). `preview_cost_per_day` (optional) enables the sampling ceiling.
pub fn validate_rule(r: &Value, preview_cost_per_day: Option<f64>) -> Vec<Value> {
    let mut errs = Vec::new();
    let mut e = |f: &str, c: &str, m: String| errs.push(json!({"field": f, "code": c, "message": m}));
    if s(r, "name").trim().is_empty() {
        e("name", "required", "A rule needs a name.".into());
    }
    let sk = s(r, "scope_kind");
    if !defs::SCOPE_KINDS.contains(&sk) || sk == "system" {
        e("scope_kind", "bad_scope", "Pick org, department, workspace, application or agent.".into());
    }
    if !defs::TRIGGERS.contains(&s(r, "trigger")) {
        e("trigger", "bad_trigger", "Pick a trigger from the list.".into());
    }
    let pct = num(r, "sample_pct");
    match pct {
        Some(p) if p.is_finite() && (0.0..=100.0).contains(&p) => {
            if p > SAMPLING_CEILING_PCT && preview_cost_per_day.map_or(true, |c| c >= SAMPLING_CEILING_FREE_BELOW_USD) {
                e("sample_pct", "sampling_ceiling", format!("Sampling above {SAMPLING_CEILING_PCT}% needs a preview under ${SAMPLING_CEILING_FREE_BELOW_USD}/day."));
            }
        }
        _ => e("sample_pct", "bad_percent", "Sampling is a number from 0 to 100.".into()),
    }
    match num(r, "daily_cap_usd") {
        Some(c) if c.is_finite() && c > 0.0 && c <= 1000.0 => {}
        _ => e("daily_cap_usd", "bad_cap", "A rule needs a daily cap above 0 and at most $1000.".into()),
    }
    if !["judge", "collection"].contains(&s(r, "target_kind")) || s(r, "target_id").is_empty() || r.get("target_version").and_then(Value::as_i64).unwrap_or(0) < 1 {
        e("target", "bad_target", "Pick a judge or collection and a pinned version.".into());
    }
    if let Some(Value::Object(f)) = r.get("filters") {
        for k in f.keys() {
            if !defs::FILTER_FIELDS.contains(&k.as_str()) {
                e("filters", "bad_filter", format!("'{k}' is not a filter field."));
            }
        }
    }
    errs
}

pub fn validate_op(v: &Value) -> Result<Value, String> {
    let rule = v.get("rule").ok_or("validate_rule needs a 'rule'")?;
    let errs = validate_rule(rule, num(v, "preview_cost_per_day"));
    Ok(json!({"valid": errs.is_empty(), "errors": errs}))
}

/// Preview from counts and an estimated cost per call: no model call, no rows.
pub fn preview_op(v: &Value) -> Result<Value, String> {
    let eligible = num(v, "eligible_per_day").ok_or("preview needs 'eligible_per_day'")?.max(0.0);
    let pct = num(v, "sample_pct").ok_or("preview needs 'sample_pct'")?.clamp(0.0, 100.0);
    let per_call = num(v, "est_cost_per_call_usd").ok_or("preview needs 'est_cost_per_call_usd'")?.max(0.0);
    let cap = num(v, "daily_cap_usd").unwrap_or(defs::DEFAULT_RULE_CAP_USD);
    let judged = eligible * pct / 100.0;
    let cost = judged * per_call;
    Ok(json!({"judged_per_day": judged, "cost_per_day_usd": cost, "would_hit_cap": cost > cap,
        "capped_cost_per_day_usd": cost.min(cap), "sampling_ceiling_ok": pct <= SAMPLING_CEILING_PCT || cost < SAMPLING_CEILING_FREE_BELOW_USD}))
}

/// Whether an object defined at a scope is visible to a viewer context (org, workspace, departments, application, agent).
pub fn scope_visible_op(v: &Value) -> Result<Value, String> {
    let o = v.get("object").ok_or("needs 'object'")?;
    let w = v.get("viewer").ok_or("needs 'viewer'")?;
    let (kind, id) = (s(o, "scope_kind"), s(o, "scope_id"));
    let depts = strs(w, "department_ids");
    // A listing has no single application or agent in hand: an application- or agent-scoped object is then visible to
    // anyone in the workspace it belongs to (a run-level check names the application or agent and is exact).
    let in_ws = !s(o, "workspace_id").is_empty() && s(o, "workspace_id") == s(w, "workspace_id");
    let vis = match kind {
        "system" => true,
        "org" => id == s(w, "org_id"),
        "department" => depts.iter().any(|d| d == id),
        "workspace" => id == s(w, "workspace_id"),
        "application" => if s(w, "application_id").is_empty() { in_ws } else { id == s(w, "application_id") },
        "agent" => if s(w, "agent").is_empty() { in_ws } else { id == s(w, "agent") },
        _ => false,
    };
    Ok(json!({"visible": vis, "rank": scope_rank(kind)}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(id: &str) -> Value {
        json!({"run_id": id, "org_id": "o1", "department_id": "d1", "workspace_id": "w1", "application_id": "a1", "agent": "bot", "model": "m1", "tags": ["x"]})
    }
    fn rule(id: &str, pct: f64) -> Value {
        json!({"rule_id": id, "enabled": true, "scope_kind": "workspace", "scope_id": "w1", "sample_pct": pct, "filters": {},
               "priority": 0, "judges": [{"judge_id": "j1", "slug": "helpful", "version": 1}]})
    }

    #[test]
    fn sampling_share_is_within_two_points_and_stable() {
        // Hash sampling is binomial: the standard error is 1.6 points at 1,000 runs and 50%, 0.35 at 20,000. The
        // +-2 point promise therefore holds for any rule over a day with enough runs; a small replay is checked at
        // a low rate, a large one at every rate.
        let share = |n: usize, pct: f64| (0..n).filter(|i| sampled_in(&format!("run-{i}"), "r1", pct)).count() as f64 * 100.0 / n as f64;
        assert!((share(1000, 5.0) - 5.0).abs() <= 2.0, "5% over 1,000");
        for pct in [5.0, 25.0, 50.0] {
            assert!((share(20_000, pct) - pct).abs() <= 1.0, "{pct}% over 20,000");
        }
        assert_eq!(sampled_in("run-7", "r1", 30.0), sampled_in("run-7", "r1", 30.0));
        assert!(!sampled_in("run-7", "r1", 0.0));
        assert!((0..200).all(|i| sampled_in(&format!("r{i}"), "r", 100.0)));
    }

    #[test]
    fn scope_and_filters_decide_eligibility() {
        let mut r = rule("r1", 100.0);
        assert_eq!(resolve(&run("a"), &[r.clone()], false)["queue"].as_array().unwrap().len(), 1);
        r["scope_id"] = json!("w2");
        assert_eq!(resolve(&run("a"), &[r.clone()], false)["queue"].as_array().unwrap().len(), 0);
        let mut r2 = rule("r2", 100.0);
        r2["filters"] = json!({"agents": ["other"]});
        assert_eq!(resolve(&run("a"), &[r2.clone()], false)["matched"], 0);
        r2["filters"] = json!({"agents": ["bot"], "tags": ["x", "y"], "models": []});
        assert_eq!(resolve(&run("a"), &[r2], false)["matched"], 1);
    }

    #[test]
    fn disabled_paused_and_killed_rules_queue_nothing() {
        let mut off = rule("r1", 100.0);
        off["enabled"] = json!(false);
        assert!(resolve(&run("a"), &[off], false)["queue"].as_array().unwrap().is_empty());
        let mut paused = rule("r1", 100.0);
        paused["paused_reason"] = json!("cap");
        let out = resolve(&run("a"), &[paused], false);
        assert!(out["queue"].as_array().unwrap().is_empty());
        assert_eq!(out["skipped"][0]["code"], "rule_paused_cap");
        let out = resolve(&run("a"), &[rule("r1", 100.0)], true);
        assert!(out["queue"].as_array().unwrap().is_empty());
        assert_eq!(out["skipped"][0]["code"], "kill_switch");
    }

    #[test]
    fn same_slug_is_judged_once_by_priority_then_narrowest_scope() {
        let wide = json!({"rule_id": "r_org", "enabled": true, "scope_kind": "org", "scope_id": "o1", "sample_pct": 100.0, "filters": {},
            "priority": 1, "judges": [{"judge_id": "jA", "slug": "helpful", "version": 2}]});
        let narrow = json!({"rule_id": "r_ag", "enabled": true, "scope_kind": "agent", "scope_id": "bot", "sample_pct": 100.0, "filters": {},
            "priority": 1, "judges": [{"judge_id": "jB", "slug": "helpful", "version": 3}]});
        let out = resolve(&run("a"), &[wide.clone(), narrow.clone()], false);
        assert_eq!(out["queue"].as_array().unwrap().len(), 1);
        assert_eq!(out["queue"][0]["rule_id"], "r_ag");
        assert_eq!(out["skipped"][0]["code"], "duplicate");
        let mut hi = wide;
        hi["priority"] = json!(9);
        assert_eq!(resolve(&run("a"), &[hi, narrow], false)["queue"][0]["rule_id"], "r_org");
    }

    #[test]
    fn rule_validation_requires_a_cap_a_pinned_target_and_respects_the_sampling_ceiling() {
        let ok = json!({"name": "n", "scope_kind": "workspace", "trigger": "run_completed", "sample_pct": 10, "daily_cap_usd": 2.0,
            "target_kind": "judge", "target_id": "j1", "target_version": 1, "filters": {"agents": ["a"]}});
        assert!(validate_rule(&ok, None).is_empty());
        let mut bad = ok.clone();
        bad["daily_cap_usd"] = json!(0);
        bad["target_version"] = json!(0);
        bad["scope_kind"] = json!("system");
        bad["filters"] = json!({"zzz": []});
        let codes: Vec<String> = validate_rule(&bad, None).iter().map(|e| e["code"].as_str().unwrap().to_string()).collect();
        for c in ["bad_cap", "bad_target", "bad_scope", "bad_filter"] {
            assert!(codes.contains(&c.to_string()), "{c}");
        }
        let mut hi = ok.clone();
        hi["sample_pct"] = json!(60);
        assert!(validate_rule(&hi, None).iter().any(|e| e["code"] == "sampling_ceiling"));
        assert!(validate_rule(&hi, Some(0.5)).is_empty());
    }

    #[test]
    fn preview_has_no_side_effects_and_flags_cap() {
        let p = preview_op(&json!({"eligible_per_day": 140, "sample_pct": 5, "est_cost_per_call_usd": 0.09, "daily_cap_usd": 2.0})).unwrap();
        assert!((p["judged_per_day"].as_f64().unwrap() - 7.0).abs() < 1e-9);
        assert_eq!(p["would_hit_cap"], false);
        let p = preview_op(&json!({"eligible_per_day": 10000, "sample_pct": 50, "est_cost_per_call_usd": 0.05, "daily_cap_usd": 2.0})).unwrap();
        assert_eq!(p["would_hit_cap"], true);
        assert_eq!(p["capped_cost_per_day_usd"], 2.0);
    }

    #[test]
    fn scope_visibility_follows_the_ladder() {
        let w = json!({"org_id": "o1", "workspace_id": "w1", "department_ids": ["d1"], "application_id": "a1", "agent": "bot"});
        let vis = |k: &str, id: &str| scope_visible_op(&json!({"object": {"scope_kind": k, "scope_id": id}, "viewer": w})).unwrap()["visible"] == true;
        assert!(vis("system", "") && vis("org", "o1") && vis("department", "d1") && vis("workspace", "w1"));
        assert!(!vis("org", "o2") && !vis("department", "d2") && !vis("workspace", "w2") && !vis("bogus", "x"));
    }
}
