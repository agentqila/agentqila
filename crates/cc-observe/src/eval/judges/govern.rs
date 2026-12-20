//! Governance of judge definitions: lifecycle and separation of duties, the organization policy (allowlists, locks,
//! budgets) and how it narrows a workspace, cost forecast, the quality of a judge against human labels, judge-versus-judge
//! disagreement, threshold breach and the audit detail. Pure functions of JSON; Python stores and calls.

use serde_json::{json, Value};

use super::{config, num, s, strs};

pub const STAGES: [&str; 5] = ["draft", "in_review", "approved", "active", "retired"];
/// Fewest labelled examples before a judge can be called calibrated.
pub const MIN_LABELS: usize = 20;
/// Cohen's kappa a calibrated judge reaches against human labels.
pub const KAPPA_BAR: f64 = 0.6;
/// Two judges that agree on fewer than this share of the same items are flagged.
pub const DISAGREE_BAR: f64 = 0.8;
/// Fewest items two judges share before a disagreement is called.
pub const DISAGREE_MIN: usize = 10;

fn deny(code: &str, msg: &str) -> Value {
    json!({"allowed": false, "code": code, "message": msg})
}

/// Whether a body needs an approval before it can be used: the policy asks for it, or the judge sends data to a webhook.
pub fn approval_required(policy: &Value, body: &Value) -> bool {
    policy.get("require_approval").and_then(Value::as_bool).unwrap_or(false) || config::kind_of(body) == "webhook"
}

/// One lifecycle step. Facts: `from`, `to`, `actor`, `authors` (everyone who created or edited the version),
/// `approver` (the actor holds the approve capability), `policy`, `body`, `approved_before` (the version once reached
/// approved), `in_use` (an enabled rule runs it), `locked` (an organization policy forbids changing it here).
/// draft > in_review > approved > active > retired; retired can come back (rollback) only if it was approved once.
pub fn lifecycle_op(v: &Value) -> Result<Value, String> {
    let (from, to) = (s(v, "from"), s(v, "to"));
    if !STAGES.contains(&from) || !STAGES.contains(&to) {
        return Err("lifecycle needs 'from' and 'to' stages".into());
    }
    let b = |k: &str| v.get(k).and_then(Value::as_bool).unwrap_or(false);
    let policy = v.get("policy").cloned().unwrap_or(Value::Null);
    let body = v.get("body").cloned().unwrap_or(Value::Null);
    let must_review = approval_required(&policy, &body);
    if b("locked") && matches!(to, "active" | "approved" | "retired") {
        return Ok(deny("locked_by_org", "An organization policy locks this judge."));
    }
    let actor = s(v, "actor");
    let author = strs(v, "authors").iter().any(|a| a == actor);
    Ok(match (from, to) {
        ("draft", "in_review") => json!({"allowed": true}),
        ("in_review", "draft") => json!({"allowed": true}),
        ("in_review", "approved") => {
            if !b("approver") {
                deny("approver_required", "Approving a judge needs the judges.approve permission.")
            } else if author {
                deny("self_approval", "The author of a version cannot approve it: ask another approver.")
            } else {
                json!({"allowed": true})
            }
        }
        ("draft", "approved") | ("draft", "active") => {
            if must_review {
                deny("review_required", "This judge needs a review and an approval before it can be used.")
            } else if to == "active" {
                json!({"allowed": true, "via": ["approved", "active"]})
            } else {
                json!({"allowed": true})
            }
        }
        ("approved", "active") => json!({"allowed": true}),
        ("active", "retired") | ("approved", "retired") => {
            if b("in_use") {
                deny("in_use", "An enabled rule still uses this version.")
            } else {
                json!({"allowed": true})
            }
        }
        ("retired", "active") => {
            if !b("approved_before") {
                deny("never_approved", "Only a version that was approved once can be rolled back to.")
            } else {
                json!({"allowed": true, "rollback": true})
            }
        }
        _ => deny("bad_transition", &format!("A version cannot go from {from} to {to}.")),
    })
}

// ---------------------------------------------------------------------------------------------- policy

fn narrow_lists(a: &[String], b: &[String]) -> Vec<String> {
    match (a.is_empty(), b.is_empty()) {
        (true, _) => b.to_vec(),
        (_, true) => a.to_vec(),
        _ => a.iter().filter(|x| b.contains(x)).cloned().collect(),
    }
}

fn min_opt(a: Option<f64>, b: Option<f64>) -> Option<f64> {
    match (a, b) {
        (Some(x), Some(y)) => Some(x.min(y)),
        (x, None) => x,
        (None, y) => y,
    }
}

/// The policy that applies in a workspace: the organization's values are ceilings and a workspace can only tighten them
/// (lists intersect, caps take the smaller, approval and locks accumulate). An empty allowlist means "no restriction".
/// A workspace allowlist that shares nothing with the organization's allows nothing (`["*none*"]`).
pub fn effective_policy_op(v: &Value) -> Result<Value, String> {
    let org = v.get("org").cloned().unwrap_or(Value::Null);
    let ws = v.get("workspace").cloned().unwrap_or(Value::Null);
    let list = |k: &str| {
        let (o, w) = (strs(&org, k), strs(&ws, k));
        let n = narrow_lists(&o, &w);
        if n.is_empty() && !o.is_empty() && !w.is_empty() { vec!["*none*".to_string()] } else { n }
    };
    let flag = |k: &str| org.get(k).and_then(Value::as_bool).unwrap_or(false) || ws.get(k).and_then(Value::as_bool).unwrap_or(false);
    let usable = strs(&ws, "usable_slugs");
    let mut locked = strs(&org, "locked_slugs");
    locked.extend(strs(&ws, "locked_slugs"));
    locked.sort();
    locked.dedup();
    let storage = if s(&org, "result_storage") == "score_only" || s(&ws, "result_storage") == "score_only" { "score_only" } else if s(&org, "result_storage").is_empty() && s(&ws, "result_storage").is_empty() { "" } else { "score_and_reason" };
    let webhooks = org.get("webhooks_allowed").and_then(Value::as_bool).unwrap_or(false) && ws.get("webhooks_allowed").and_then(Value::as_bool).unwrap_or(true);
    Ok(json!({
        "require_approval": flag("require_approval"),
        "allowed_providers": list("allowed_providers"), "allowed_models": list("allowed_models"),
        "webhook_hosts": list("webhook_hosts"), "webhooks_allowed": webhooks,
        "locked_slugs": locked, "usable_slugs": usable, "result_storage": storage,
        "org_daily_cap_usd": num(&org, "org_daily_cap_usd"),
        "workspace_daily_cap_usd": min_opt(num(&org, "workspace_daily_cap_usd"), num(&ws, "workspace_daily_cap_usd")),
        "per_judge_cap_max_usd": min_opt(num(&org, "per_judge_cap_max_usd"), num(&ws, "per_judge_cap_max_usd")),
        "rate_limit_per_min": min_opt(num(&org, "rate_limit_per_min"), num(&ws, "rate_limit_per_min")),
    }))
}

/// Problems a policy sees in a body: a model or provider off the allowlist, a webhook the policy does not allow, a judge cap
/// above the policy's maximum, storing reasons where only scores are allowed. Stable codes.
pub fn check_policy_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("check_policy needs a 'body'")?;
    let p = v.get("policy").cloned().unwrap_or(Value::Null);
    let e = config::effective(body);
    let mut errs: Vec<Value> = Vec::new();
    let mut add = |f: &str, c: &str, m: &str| errs.push(json!({"field": f, "code": c, "message": m}));
    let models = strs(&p, "allowed_models");
    let providers = strs(&p, "allowed_providers");
    if !config::is_free(body) {
        let (prov, model) = (s(body, "provider"), s(body, "model"));
        if !providers.is_empty() && prov != "default" && !providers.iter().any(|x| x == prov) {
            add("provider", "provider_not_allowed", "This provider is not on your organization's allowlist.");
        }
        if !models.is_empty() && !model.is_empty() && !models.iter().any(|x| x == model) {
            add("model", "model_not_allowed", "This model is not on your organization's allowlist.");
        }
        let fb = e["fallback_model"].as_str().unwrap_or("");
        if !models.is_empty() && !fb.is_empty() && !models.iter().any(|x| x == fb) {
            add("config.reliability.fallback_model", "model_not_allowed", "The fallback model is not on your organization's allowlist.");
        }
    }
    if config::kind_of(body) == "webhook" {
        let url = body.get("config").and_then(|c| c.get("webhook")).map(|w| s(w, "url")).unwrap_or("");
        let host = url.strip_prefix("https://").and_then(|r| r.split(['/', '?', '#', ':']).next()).unwrap_or("");
        if p.get("webhooks_allowed").and_then(Value::as_bool) != Some(true) {
            add("config.kind", "webhook_not_allowed", "Your organization does not allow webhook judges.");
        } else {
            let hosts = strs(&p, "webhook_hosts");
            if !hosts.is_empty() && !hosts.iter().any(|h| h == host) {
                add("config.webhook.url", "webhook_host_not_allowed", "This webhook host is not on your organization's allowlist.");
            }
        }
    }
    if let (Some(cap), Some(max)) = (e["daily_cap_usd"].as_f64(), num(&p, "per_judge_cap_max_usd")) {
        if cap > max + 1e-9 {
            add("config.spend.daily_cap_usd", "cap_above_policy", "The judge's daily cap is above what your organization allows.");
        }
    }
    if s(&p, "result_storage") == "score_only" && e["result_storage"] == "score_and_reason" {
        add("config.result_storage", "storage_above_policy", "Your organization stores scores only, not reasons.");
    }
    Ok(json!({"ok": errs.is_empty(), "errors": errs}))
}

/// May a judge with this slug be created at a narrower scope than the one that locks it? `locked_slugs` (organization policy)
/// forbids a workspace from shadowing an organization judge.
pub fn can_shadow_op(v: &Value) -> Result<Value, String> {
    let slug = s(v, "slug");
    let locked = v.get("policy").map_or(false, |p| strs(p, "locked_slugs").iter().any(|x| x == slug));
    Ok(if locked { json!({"allowed": false, "code": "locked_by_org"}) } else { json!({"allowed": true}) })
}

/// May this judge be used (as a rule target) in the workspace? A workspace policy's `usable_slugs` is an enable list for the
/// judges inherited from above (system and organization ones); empty means all. A judge the workspace owns is always usable.
pub fn usable_op(v: &Value) -> Result<Value, String> {
    let slug = s(v, "slug");
    let own = matches!(s(v, "scope_kind"), "workspace" | "application" | "agent");
    let list = v.get("policy").map(|p| strs(p, "usable_slugs")).unwrap_or_default();
    Ok(if own || list.is_empty() || list.iter().any(|x| x == slug) { json!({"usable": true}) } else { json!({"usable": false, "code": "not_enabled_here"}) })
}

/// Policy field validation for the admin form (what an org admin may set).
pub fn validate_policy_op(v: &Value) -> Result<Value, String> {
    let p = v.get("policy").ok_or("validate_policy needs a 'policy'")?;
    let mut errs: Vec<Value> = Vec::new();
    let mut add = |f: &str, c: &str, m: &str| errs.push(json!({"field": f, "code": c, "message": m}));
    for k in ["require_approval", "webhooks_allowed"] {
        if p.get(k).map_or(false, |x| !x.is_boolean()) {
            add(k, "bad_boolean", "True or false.");
        }
    }
    let known: Vec<String> = config::model_catalogue().iter().map(|m| s(m, "model").to_string()).collect();
    for m in strs(p, "allowed_models") {
        if !known.contains(&m) {
            add("allowed_models", "unknown_model", &format!("'{m}' is not in the model catalogue."));
        }
    }
    for pr in strs(p, "allowed_providers") {
        if pr != "anthropic" && pr != "openai" {
            add("allowed_providers", "unknown_provider", &format!("'{pr}' is not a provider."));
        }
    }
    for k in ["org_daily_cap_usd", "workspace_daily_cap_usd", "per_judge_cap_max_usd"] {
        if let Some(x) = p.get(k).filter(|x| !x.is_null()) {
            if !x.as_f64().map_or(false, |c| c.is_finite() && c > 0.0 && c <= 100_000.0) {
                add(k, "bad_cap", "A cap is above 0 and at most $100000 a day.");
            }
        }
    }
    if let Some(x) = p.get("rate_limit_per_min").filter(|x| !x.is_null()) {
        if !x.as_f64().map_or(false, |c| c >= 1.0 && c <= 100_000.0) {
            add("rate_limit_per_min", "bad_rate", "Calls per minute: 1 to 100000.");
        }
    }
    if let Some(x) = p.get("result_storage").and_then(Value::as_str).filter(|x| !x.is_empty()) {
        if !config::RESULT_STORAGE.contains(&x) {
            add("result_storage", "bad_storage", "Pick score_only or score_and_reason.");
        }
    }
    if strs(p, "usable_slugs").iter().any(|x| x.is_empty() || x.len() > 64) {
        add("usable_slugs", "bad_slug", "Judge slugs of 1 to 64 characters.");
    }
    for h in strs(p, "webhook_hosts") {
        if h.contains('/') || h.contains(':') || h.is_empty() {
            add("webhook_hosts", "bad_host", "A host name only: no scheme, port or path.");
        }
    }
    Ok(json!({"valid": errs.is_empty(), "errors": errs}))
}

pub fn policy_schema() -> Value {
    json!({"fields": ["require_approval", "allowed_providers", "allowed_models", "webhooks_allowed", "webhook_hosts", "locked_slugs", "usable_slugs",
        "result_storage", "org_daily_cap_usd", "workspace_daily_cap_usd", "per_judge_cap_max_usd", "rate_limit_per_min"],
        "providers": ["anthropic", "openai"], "stages": STAGES, "min_labels": MIN_LABELS, "kappa_bar": KAPPA_BAR})
}

// ---------------------------------------------------------------------------------------------- cost

/// Cost forecast before enabling: judged runs per day, cost per call, per day and per month, against the caps.
/// Free judges cost nothing. An unknown price is reported as unknown, never as zero.
pub fn forecast_op(v: &Value) -> Result<Value, String> {
    let eligible = num(v, "runs_per_day").ok_or("forecast needs 'runs_per_day'")?.max(0.0);
    let pct = num(v, "sample_pct").ok_or("forecast needs 'sample_pct'")?.clamp(0.0, 100.0);
    let judged = eligible * pct / 100.0;
    if v.get("free").and_then(Value::as_bool).unwrap_or(false) {
        return Ok(json!({"known": true, "judged_per_day": judged, "cost_per_call_usd": 0.0, "cost_per_day_usd": 0.0, "cost_per_month_usd": 0.0,
            "would_hit_cap": false, "capped_per_day_usd": 0.0, "free": true}));
    }
    let chars = num(v, "avg_input_chars").unwrap_or(4000.0).max(0.0) + num(v, "prompt_chars").unwrap_or(0.0).max(0.0);
    let est = super::exec::estimate_op(&json!({"prompt_chars": chars, "max_tokens": num(v, "max_tokens").unwrap_or(512.0),
        "price_in_per_mtok": v.get("price_in_per_mtok"), "price_out_per_mtok": v.get("price_out_per_mtok")}))?;
    let Some(per_call) = est["usd"].as_f64().filter(|_| est["known"] == true) else {
        return Ok(json!({"known": false, "judged_per_day": judged, "cost_per_call_usd": null, "cost_per_day_usd": null, "cost_per_month_usd": null, "would_hit_cap": null}));
    };
    let day = judged * per_call;
    let cap = [num(v, "judge_cap_usd"), num(v, "workspace_cap_usd"), num(v, "org_cap_usd")].into_iter().flatten().fold(f64::INFINITY, f64::min);
    Ok(json!({"known": true, "judged_per_day": judged, "cost_per_call_usd": per_call, "cost_per_day_usd": day, "cost_per_month_usd": day * 30.0,
        "would_hit_cap": day > cap, "capped_per_day_usd": day.min(cap), "binding_cap_usd": if cap.is_finite() { json!(cap) } else { Value::Null }, "free": false}))
}

// ---------------------------------------------------------------------------------------------- quality of the judge

/// Agreement of a judge with human labels. `pairs`: `[{judge: 0..1, human: bool or 0..1}]`; a judge score passes at
/// `threshold` (default 0.5), a numeric human label passes at 0.5. Reports counts, agreement, precision (of judge passes,
/// how many humans passed), recall (of human passes, how many the judge passed), F1 and kappa, and whether the set is
/// big enough and the judge agrees enough to call it calibrated.
pub fn calibration_quality_op(v: &Value) -> Result<Value, String> {
    let pairs = v.get("pairs").and_then(Value::as_array).ok_or("calibration_quality needs 'pairs'")?;
    let t = num(v, "threshold").unwrap_or(config::DEFAULT_THRESHOLD);
    let (mut tp, mut fp, mut fnn, mut tn) = (0f64, 0f64, 0f64, 0f64);
    for p in pairs {
        let (Some(j), h) = (num(p, "judge"), p.get("human")) else { continue };
        let human = match h {
            Some(Value::Bool(b)) => *b,
            Some(x) => match x.as_f64() {
                Some(f) => f >= 0.5,
                None => continue,
            },
            None => continue,
        };
        match (j >= t - 1e-12, human) {
            (true, true) => tp += 1.0,
            (true, false) => fp += 1.0,
            (false, true) => fnn += 1.0,
            (false, false) => tn += 1.0,
        }
    }
    let n = tp + fp + fnn + tn;
    let ratio = |a: f64, b: f64| if b > 0.0 { Some(a / b) } else { None };
    let agreement = ratio(tp + tn, n);
    let precision = ratio(tp, tp + fp);
    let recall = ratio(tp, tp + fnn);
    let f1 = match (precision, recall) {
        (Some(p), Some(r)) if p + r > 0.0 => Some(2.0 * p * r / (p + r)),
        _ => None,
    };
    let kappa = if n > 0.0 {
        let po = (tp + tn) / n;
        let pe = ((tp + fp) * (tp + fnn) + (fnn + tn) * (fp + tn)) / (n * n);
        if (1.0 - pe).abs() < 1e-12 { Some(if po >= 1.0 - 1e-12 { 1.0 } else { 0.0 }) } else { Some((po - pe) / (1.0 - pe)) }
    } else {
        None
    };
    let status = if (n as usize) < MIN_LABELS { "uncalibrated" } else if kappa.map_or(false, |k| k >= KAPPA_BAR) { "calibrated" } else { "poor_agreement" };
    Ok(json!({"n": n as usize, "tp": tp, "fp": fp, "fn": fnn, "tn": tn, "agreement": agreement, "precision": precision, "recall": recall,
        "f1": f1, "kappa": kappa, "status": status, "min_labels": MIN_LABELS, "kappa_bar": KAPPA_BAR}))
}

/// Judge-versus-judge: two judges' verdicts on the same items. `a`, `b`: `[{key, passed}]`. Flag when they share at least
/// 10 items and agree on fewer than 80 percent.
pub fn disagreement_op(v: &Value) -> Result<Value, String> {
    let m = |k: &str| -> Vec<(String, bool)> {
        v.get(k).and_then(Value::as_array).map(|a| a.iter().filter_map(|x| Some((s(x, "key").to_string(), x.get("passed")?.as_bool()?))).collect()).unwrap_or_default()
    };
    let (a, b) = (m("a"), m("b"));
    let mut shared = 0usize;
    let mut same = 0usize;
    for (k, pa) in &a {
        if let Some((_, pb)) = b.iter().find(|(kb, _)| kb == k) {
            shared += 1;
            same += usize::from(pa == pb);
        }
    }
    let rate = if shared > 0 { Some(same as f64 / shared as f64) } else { None };
    Ok(json!({"shared": shared, "agree": same, "agreement": rate, "flagged": shared >= DISAGREE_MIN && rate.map_or(false, |r| r < DISAGREE_BAR)}))
}

/// A threshold breach: enough samples and a pass rate under the minimum.
pub fn breach_op(v: &Value) -> Result<Value, String> {
    let n = v.get("n").and_then(Value::as_i64).unwrap_or(0);
    let rate = num(v, "pass_rate");
    let (min_rate, min_n) = (num(v, "min_pass_rate"), v.get("min_samples").and_then(Value::as_i64));
    let (Some(min_rate), Some(min_n)) = (min_rate, min_n) else { return Ok(json!({"breach": false, "reason": "no_threshold"})) };
    Ok(match rate {
        None => json!({"breach": false, "reason": "no_data"}),
        Some(_) if n < min_n => json!({"breach": false, "reason": "too_few_samples"}),
        Some(r) if r < min_rate - 1e-12 => json!({"breach": true, "reason": "below_minimum", "pass_rate": r, "min_pass_rate": min_rate}),
        Some(_) => json!({"breach": false, "reason": "ok"}),
    })
}

// ---------------------------------------------------------------------------------------------- audit

/// The audit detail of a judge change: ids, stage, scope, actor and the hashes of the body before and after. Never the
/// prompt or any other configuration text, never judged text. `capture_content` (the workspace's content capture) is
/// accepted but only adds the names of the fields that changed, not their values.
pub fn audit_event_op(v: &Value) -> Result<Value, String> {
    let action = s(v, "action");
    if action.is_empty() {
        return Err("audit_event needs an 'action'".into());
    }
    let h = |k: &str| v.get(k).filter(|x| !x.is_null()).map(super::defs::body_hash);
    let mut d = json!({"action": action, "judge_id": s(v, "judge_id"), "version": v.get("version").cloned().unwrap_or(Value::Null),
        "scope_kind": s(v, "scope_kind"), "scope_id": s(v, "scope_id"), "actor": s(v, "actor"),
        "stage_before": s(v, "stage_before"), "stage_after": s(v, "stage_after"),
        "hash_before": h("before"), "hash_after": h("after")});
    for k in ["cap_before_usd", "cap_after_usd"] {
        if let Some(x) = num(v, k) {
            d[k] = json!(x);
        }
    }
    if v.get("capture_content").and_then(Value::as_bool) == Some(true) {
        if let (Some(a), Some(b)) = (v.get("before"), v.get("after")) {
            if let Ok(df) = config::diff_op(&json!({"before": a, "after": b})) {
                d["changed_fields"] = json!(df["changes"].as_array().map(|c| c.iter().map(|x| x["path"].clone()).collect::<Vec<_>>()).unwrap_or_default());
            }
        }
    }
    Ok(d)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lc(from: &str, to: &str, extra: Value) -> Value {
        let mut v = json!({"from": from, "to": to, "actor": "bob", "authors": ["alice"], "approver": true, "policy": {"require_approval": true}, "body": {}});
        for (k, x) in extra.as_object().unwrap() {
            v[k] = x.clone();
        }
        lifecycle_op(&v).unwrap()
    }

    #[test]
    fn the_author_cannot_approve_and_an_approver_is_needed() {
        assert_eq!(lc("in_review", "approved", json!({}))["allowed"], true);
        assert_eq!(lc("in_review", "approved", json!({"actor": "alice"}))["code"], "self_approval");
        assert_eq!(lc("in_review", "approved", json!({"approver": false}))["code"], "approver_required");
    }

    #[test]
    fn review_is_mandatory_when_policy_or_webhook_says_so_and_skippable_otherwise() {
        assert_eq!(lc("draft", "active", json!({}))["code"], "review_required");
        assert_eq!(lc("draft", "active", json!({"policy": {}}))["allowed"], true);
        assert_eq!(lc("draft", "active", json!({"policy": {}, "body": {"config": {"kind": "webhook"}}}))["code"], "review_required");
    }

    #[test]
    fn retire_needs_no_enabled_rule_and_rollback_needs_a_prior_approval() {
        assert_eq!(lc("active", "retired", json!({"in_use": true}))["code"], "in_use");
        assert_eq!(lc("active", "retired", json!({}))["allowed"], true);
        assert_eq!(lc("retired", "active", json!({}))["code"], "never_approved");
        let r = lc("retired", "active", json!({"approved_before": true}));
        assert_eq!((r["allowed"].as_bool(), r["rollback"].as_bool()), (Some(true), Some(true)));
        assert_eq!(lc("draft", "retired", json!({}))["code"], "bad_transition");
        assert_eq!(lc("approved", "active", json!({"locked": true}))["code"], "locked_by_org");
    }

    #[test]
    fn a_workspace_can_only_tighten_the_organization_policy() {
        let p = effective_policy_op(&json!({
            "org": {"allowed_models": ["a", "b"], "workspace_daily_cap_usd": 10.0, "require_approval": true, "locked_slugs": ["tone"], "webhooks_allowed": true},
            "workspace": {"allowed_models": ["b", "c"], "workspace_daily_cap_usd": 20.0, "locked_slugs": ["x"]}})).unwrap();
        assert_eq!(p["allowed_models"], json!(["b"]));
        assert_eq!(p["workspace_daily_cap_usd"], 10.0);
        assert_eq!(p["require_approval"], true);
        assert_eq!(p["locked_slugs"], json!(["tone", "x"]));
        let none = effective_policy_op(&json!({"org": {"allowed_models": ["a"]}, "workspace": {"allowed_models": ["z"]}})).unwrap();
        assert_eq!(none["allowed_models"], json!(["*none*"]));
        assert_eq!(effective_policy_op(&json!({})).unwrap()["allowed_models"], json!([]));
    }

    #[test]
    fn the_allowlist_blocks_a_model_a_webhook_and_a_high_cap() {
        let body = json!({"provider": "anthropic", "model": "claude-opus-5-5", "config": {"spend": {"daily_cap_usd": 50.0}, "result_storage": "score_and_reason"}});
        let p = json!({"allowed_models": ["claude-haiku-4-5"], "per_judge_cap_max_usd": 5.0, "result_storage": "score_only"});
        let codes: Vec<String> = check_policy_op(&json!({"body": body, "policy": p})).unwrap()["errors"].as_array().unwrap().iter().map(|e| e["code"].as_str().unwrap().to_string()).collect();
        for c in ["model_not_allowed", "cap_above_policy", "storage_above_policy"] {
            assert!(codes.contains(&c.to_string()), "{c} {codes:?}");
        }
        let wh = json!({"config": {"kind": "webhook", "webhook": {"url": "https://hooks.example.com/x"}}});
        assert_eq!(check_policy_op(&json!({"body": wh, "policy": {}})).unwrap()["errors"][0]["code"], "webhook_not_allowed");
        assert_eq!(check_policy_op(&json!({"body": wh, "policy": {"webhooks_allowed": true, "webhook_hosts": ["hooks.example.com"]}})).unwrap()["ok"], true);
        assert_eq!(check_policy_op(&json!({"body": wh, "policy": {"webhooks_allowed": true, "webhook_hosts": ["other.com"]}})).unwrap()["errors"][0]["code"], "webhook_host_not_allowed");
        assert_eq!(can_shadow_op(&json!({"slug": "tone", "policy": {"locked_slugs": ["tone"]}})).unwrap()["allowed"], false);
    }

    #[test]
    fn a_workspace_enable_list_limits_inherited_judges_only() {
        let p = json!({"usable_slugs": ["tone"]});
        let u = |slug: &str, kind: &str| usable_op(&json!({"slug": slug, "scope_kind": kind, "policy": p})).unwrap()["usable"].as_bool().unwrap();
        assert!(u("tone", "org") && !u("other", "org") && !u("other", "system") && u("mine", "workspace"));
        assert!(usable_op(&json!({"slug": "x", "scope_kind": "org", "policy": {}})).unwrap()["usable"].as_bool().unwrap());
    }

    #[test]
    fn forecast_multiplies_sample_by_volume_and_price_and_never_invents_a_price() {
        let f = forecast_op(&json!({"runs_per_day": 1000, "sample_pct": 10, "avg_input_chars": 2500, "max_tokens": 100,
            "price_in_per_mtok": 1.0, "price_out_per_mtok": 5.0, "judge_cap_usd": 0.05})).unwrap();
        assert_eq!(f["judged_per_day"], 100.0);
        let per = 1000.0 / 1e6 + 100.0 * 5.0 / 1e6;
        assert!((f["cost_per_day_usd"].as_f64().unwrap() - per * 100.0).abs() < 1e-9);
        assert_eq!(f["would_hit_cap"], true);
        assert_eq!(forecast_op(&json!({"runs_per_day": 10, "sample_pct": 10})).unwrap()["known"], false);
        assert_eq!(forecast_op(&json!({"runs_per_day": 10, "sample_pct": 10, "free": true})).unwrap()["cost_per_day_usd"], 0.0);
    }

    #[test]
    fn calibration_reports_agreement_precision_recall_and_kappa() {
        let mut pairs = Vec::new();
        for i in 0..30 {
            let human = i % 2 == 0;
            let judge = if i % 10 == 0 { if human { 0.0 } else { 1.0 } } else if human { 1.0 } else { 0.0 };
            pairs.push(json!({"judge": judge, "human": human}));
        }
        let r = calibration_quality_op(&json!({"pairs": pairs})).unwrap();
        assert_eq!(r["n"], 30);
        let a = r["agreement"].as_f64().unwrap();
        assert!((a - 27.0 / 30.0).abs() < 1e-9, "{a}");
        assert_eq!(r["status"], "calibrated");
        assert!(r["precision"].as_f64().unwrap() >= 0.8 && r["recall"].as_f64().unwrap() >= 0.79);
        assert_eq!(calibration_quality_op(&json!({"pairs": pairs[..5].to_vec()})).unwrap()["status"], "uncalibrated");
        let bad: Vec<Value> = (0..30).map(|i| json!({"judge": if i % 2 == 0 { 1.0 } else { 0.0 }, "human": i % 3 == 0})).collect();
        assert_eq!(calibration_quality_op(&json!({"pairs": bad})).unwrap()["status"], "poor_agreement");
    }

    #[test]
    fn judges_that_disagree_on_shared_items_are_flagged() {
        let mk = |f: &dyn Fn(usize) -> bool| (0..12).map(|i| json!({"key": format!("r{i}"), "passed": f(i)})).collect::<Vec<_>>();
        let d = disagreement_op(&json!({"a": mk(&|_| true), "b": mk(&|i| i < 6)})).unwrap();
        assert_eq!((d["shared"].as_u64(), d["flagged"].as_bool()), (Some(12), Some(true)));
        assert_eq!(disagreement_op(&json!({"a": mk(&|_| true), "b": mk(&|_| true)})).unwrap()["flagged"], false);
        assert_eq!(disagreement_op(&json!({"a": mk(&|_| true)[..3].to_vec(), "b": mk(&|_| false)[..3].to_vec()})).unwrap()["flagged"], false);
    }

    #[test]
    fn breach_needs_enough_samples() {
        let b = |n: i64, r: f64| breach_op(&json!({"n": n, "pass_rate": r, "min_pass_rate": 0.9, "min_samples": 20})).unwrap();
        assert_eq!(b(50, 0.8)["breach"], true);
        assert_eq!(b(10, 0.1)["breach"], false);
        assert_eq!(b(50, 0.95)["breach"], false);
        assert_eq!(breach_op(&json!({"n": 5})).unwrap()["reason"], "no_threshold");
    }

    #[test]
    fn audit_detail_has_hashes_and_never_prompt_text() {
        let before = json!({"prompt": "SECRET-CRITERIA alpha", "scale": "binary"});
        let after = json!({"prompt": "SECRET-CRITERIA beta", "scale": "binary"});
        let d = audit_event_op(&json!({"action": "judge_version_edit", "judge_id": "j1", "version": 2, "actor": "alice", "before": before, "after": after, "capture_content": true})).unwrap();
        let text = d.to_string();
        assert!(!text.contains("SECRET-CRITERIA"), "{text}");
        assert_ne!(d["hash_before"], d["hash_after"]);
        assert_eq!(d["changed_fields"], json!(["prompt"]));
        assert!(audit_event_op(&json!({})).is_err());
    }

    #[test]
    fn policy_form_validation() {
        let r = validate_policy_op(&json!({"policy": {"allowed_models": ["nope"], "org_daily_cap_usd": -1, "webhook_hosts": ["https://x/y"], "rate_limit_per_min": 0}})).unwrap();
        assert_eq!(r["errors"].as_array().unwrap().len(), 4);
        assert_eq!(validate_policy_op(&json!({"policy": {"allowed_models": ["claude-haiku-4-5"], "per_judge_cap_max_usd": 5}})).unwrap()["valid"], true);
    }
}
