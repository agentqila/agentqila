//! Execution decisions: may one more judge call be made (the spend gate), when does the breaker trip, what happens
//! after a failed attempt, what a call is estimated to cost.
//!
//! The spend gate is the only thing between the engine and a model call, and it fails closed: any missing or
//! non-finite fact is a denial, a kill switch is a denial, and a request that would take the rule or the workspace
//! past its daily cap (settled + reserved + this request) is a denial. Nothing here opens a socket.

use serde_json::{json, Value};

use super::defs::{BREAKER_MULTIPLE, DEFAULT_RULE_CAP_USD, DEFAULT_WORKSPACE_CAP_USD, PER_CALL_CEILING_USD};
use super::{num, s};

const EPS: f64 = 1e-9;

fn deny(code: &str, pause_rule: bool) -> Value {
    json!({"allow": false, "code": code, "pause_rule": pause_rule, "audit_cap_reached": matches!(code, "rule_cap" | "workspace_cap" | "judge_cap" | "org_cap")})
}

fn finite_nonneg(v: &Value, k: &str) -> Option<f64> {
    num(v, k).filter(|x| x.is_finite() && *x >= 0.0)
}

/// The spend gate. Check order: kill switch, rule enabled, rule paused, judge active, price known, facts valid,
/// per-call ceiling, rule daily cap, workspace daily cap. Allow only when every check passes.
pub fn decide_spend(f: &Value) -> Value {
    // Only an explicit `false` means the switch is off; a missing value is treated as on (fail closed).
    if f.get("kill_switch").and_then(Value::as_bool) != Some(false) {
        return deny("kill_switch", false);
    }
    // Every fact must be present and say "go": a missing key is a denial, like the kill switch.
    if f.get("rule_enabled").and_then(Value::as_bool) != Some(true) {
        return deny("rule_disabled", false);
    }
    if f.get("rule_paused").and_then(Value::as_bool) != Some(false) {
        return deny("rule_paused_cap", false);
    }
    if f.get("judge_active").and_then(Value::as_bool) != Some(true) {
        return deny("judge_archived", false);
    }
    if f.get("price_known").and_then(Value::as_bool) != Some(true) {
        return deny("no_price", false);
    }
    let (Some(req), Some(rs), Some(rr), Some(ws_s), Some(ws_r)) = (
        finite_nonneg(f, "request_usd"), finite_nonneg(f, "rule_spent_usd"), finite_nonneg(f, "rule_reserved_usd"),
        finite_nonneg(f, "ws_spent_usd"), finite_nonneg(f, "ws_reserved_usd"),
    ) else {
        return deny("bad_facts", false);
    };
    // A cap that is present but not a positive finite number is a denial; an absent cap takes the default (D18).
    let cap = |k: &str, default: f64| -> Option<f64> {
        match f.get(k) {
            None | Some(Value::Null) => Some(default),
            Some(x) => x.as_f64().filter(|c| c.is_finite() && *c > 0.0),
        }
    };
    let (Some(rule_cap), Some(ws_cap)) = (cap("rule_cap_usd", DEFAULT_RULE_CAP_USD), cap("ws_cap_usd", DEFAULT_WORKSPACE_CAP_USD)) else {
        return deny("bad_facts", false);
    };
    if req > PER_CALL_CEILING_USD + EPS {
        return deny("per_call_ceiling", false);
    }
    if rs + rr + req > rule_cap + EPS {
        return deny("rule_cap", true);
    }
    if ws_s + ws_r + req > ws_cap + EPS {
        return deny("workspace_cap", false);
    }
    // Optional per-judge and organization budgets and a rate limit (the judge definition and the organization policy). Absent
    // means no such limit; present but unusable (or its facts missing) is a denial, like every other bad fact.
    if present(f, "judge_cap_usd") {
        let (Some(cap), Some(sp), Some(rv)) = (positive(f, "judge_cap_usd"), finite_nonneg(f, "judge_spent_usd"), finite_nonneg(f, "judge_reserved_usd")) else {
            return deny("bad_facts", false);
        };
        if sp + rv + req > cap + EPS {
            return deny("judge_cap", false);
        }
    }
    if present(f, "org_cap_usd") {
        let (Some(cap), Some(sp), Some(rv)) = (positive(f, "org_cap_usd"), finite_nonneg(f, "org_spent_usd"), finite_nonneg(f, "org_reserved_usd")) else {
            return deny("bad_facts", false);
        };
        if sp + rv + req > cap + EPS {
            return deny("org_cap", false);
        }
    }
    if present(f, "rate_limit_per_min") {
        let (Some(limit), Some(n)) = (positive(f, "rate_limit_per_min"), finite_nonneg(f, "calls_last_minute")) else {
            return deny("bad_facts", false);
        };
        if n + 1.0 > limit + EPS {
            return deny("rate_limit", false);
        }
    }
    json!({"allow": true, "code": "ok", "pause_rule": false, "audit_cap_reached": false})
}

fn present(f: &Value, k: &str) -> bool {
    !matches!(f.get(k), None | Some(Value::Null))
}

fn positive(f: &Value, k: &str) -> Option<f64> {
    f.get(k).and_then(Value::as_f64).filter(|c| c.is_finite() && *c > 0.0)
}

pub fn decide_op(v: &Value) -> Result<Value, String> {
    Ok(decide_spend(v))
}

/// Breaker: a rule whose spend over the last hour exceeds 3x its hourly share of the daily cap is paused.
pub fn breaker_op(v: &Value) -> Result<Value, String> {
    let hour = num(v, "spend_last_hour_usd").ok_or("breaker needs 'spend_last_hour_usd'")?;
    let cap = num(v, "rule_cap_usd").unwrap_or(DEFAULT_RULE_CAP_USD);
    let limit = BREAKER_MULTIPLE * cap / 24.0;
    Ok(json!({"trip": !(hour.is_finite() && cap.is_finite()) || hour > limit + EPS, "limit_usd": limit}))
}

const TRANSIENT: [&str; 6] = ["network", "time_budget", "bad_json", "http_429", "http_529", "judge_unavailable"];

/// After a failed attempt: requeue with backoff for a transient code, `failed` for a permanent one, `dead` when the
/// attempts are used up.
pub fn retry_op(v: &Value) -> Result<Value, String> {
    let attempts = v.get("attempts").and_then(Value::as_u64).unwrap_or(1);
    let max = v.get("max_attempts").and_then(Value::as_u64).unwrap_or(3);
    let code = s(v, "error_code");
    let transient = TRANSIENT.contains(&code) || (code.starts_with("http_5") && code[5..].chars().all(|c| c.is_ascii_digit()));
    Ok(if !transient {
        json!({"state": "failed", "delay_s": 0})
    } else if attempts >= max {
        json!({"state": "dead", "delay_s": 0})
    } else {
        json!({"state": "queued", "delay_s": (5u64 << attempts.min(6)).min(300)})
    })
}

/// Estimated cost of one call: 1 token per 2.5 input characters plus the full `max_tokens` output, at per-million prices.
pub fn estimate_op(v: &Value) -> Result<Value, String> {
    let chars = num(v, "prompt_chars").ok_or("estimate needs 'prompt_chars'")?.max(0.0);
    let max_tokens = num(v, "max_tokens").unwrap_or(512.0).max(0.0);
    let (pi, po) = (num(v, "price_in_per_mtok"), num(v, "price_out_per_mtok"));
    let (Some(pi), Some(po)) = (pi.filter(|x| x.is_finite() && *x >= 0.0), po.filter(|x| x.is_finite() && *x >= 0.0)) else {
        return Ok(json!({"known": false, "usd": Value::Null}));
    };
    let usd = (chars / 2.5).ceil() * pi / 1e6 + max_tokens * po / 1e6;
    Ok(json!({"known": pi + po > 0.0, "usd": usd}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts() -> Value {
        json!({"kill_switch": false, "rule_enabled": true, "rule_paused": false, "judge_active": true, "price_known": true,
            "request_usd": 0.04, "rule_spent_usd": 0.0, "rule_reserved_usd": 0.0, "rule_cap_usd": 0.10,
            "ws_spent_usd": 0.0, "ws_reserved_usd": 0.0, "ws_cap_usd": 5.0})
    }
    fn code(f: &Value) -> String {
        decide_spend(f)["code"].as_str().unwrap().to_string()
    }

    #[test]
    fn allows_within_every_cap() {
        assert_eq!(decide_spend(&facts())["allow"], true);
    }

    #[test]
    fn kill_switch_missing_or_on_denies_everything() {
        let mut f = facts();
        f["kill_switch"] = json!(true);
        assert_eq!(code(&f), "kill_switch");
        f.as_object_mut().unwrap().remove("kill_switch");
        assert_eq!(code(&f), "kill_switch");
    }

    #[test]
    fn rule_cap_stops_at_the_cap_and_asks_for_a_pause_and_an_audit_record() {
        let mut f = facts();
        f["rule_spent_usd"] = json!(0.04);
        f["rule_reserved_usd"] = json!(0.0);
        assert_eq!(decide_spend(&f)["allow"], true); // 0.08 <= 0.10
        f["rule_spent_usd"] = json!(0.08);
        let d = decide_spend(&f); // 0.12 > 0.10
        assert_eq!((d["allow"].as_bool(), d["code"].as_str()), (Some(false), Some("rule_cap")));
        assert_eq!(d["pause_rule"], true);
        assert_eq!(d["audit_cap_reached"], true);
    }

    #[test]
    fn reserved_money_counts_so_concurrent_claims_cannot_pass_the_cap() {
        let mut f = facts();
        f["rule_reserved_usd"] = json!(0.08);
        assert_eq!(code(&f), "rule_cap");
    }

    #[test]
    fn workspace_cap_denies_without_pausing_the_rule() {
        let mut f = facts();
        f["rule_cap_usd"] = json!(2.0);
        f["ws_spent_usd"] = json!(4.98);
        let d = decide_spend(&f);
        assert_eq!(d["code"], "workspace_cap");
        assert_eq!(d["pause_rule"], false);
        assert_eq!(d["audit_cap_reached"], true);
    }

    #[test]
    fn judge_org_and_rate_limits_are_optional_and_deny_when_reached() {
        let mut f = facts();
        f["judge_cap_usd"] = json!(0.05);
        f["judge_spent_usd"] = json!(0.02);
        f["judge_reserved_usd"] = json!(0.0);
        assert_eq!(code(&f), "judge_cap"); // 0.02 + 0.04 > 0.05
        f["judge_spent_usd"] = json!(0.0);
        assert_eq!(decide_spend(&f)["allow"], true);
        f.as_object_mut().unwrap().remove("judge_reserved_usd");
        assert_eq!(code(&f), "bad_facts");
        let mut g = facts();
        g["org_cap_usd"] = json!(1.0);
        g["org_spent_usd"] = json!(0.97);
        g["org_reserved_usd"] = json!(0.0);
        assert_eq!(code(&g), "org_cap");
        let mut r = facts();
        r["rate_limit_per_min"] = json!(5);
        r["calls_last_minute"] = json!(4);
        assert_eq!(decide_spend(&r)["allow"], true);
        r["calls_last_minute"] = json!(5);
        assert_eq!(code(&r), "rate_limit");
    }

    #[test]
    fn bad_unknown_or_non_finite_facts_fail_closed() {
        for (k, v) in [("request_usd", json!(-1.0)), ("rule_spent_usd", json!("x")), ("ws_reserved_usd", Value::Null), ("rule_cap_usd", json!(0)), ("ws_cap_usd", json!(-3))] {
            let mut f = facts();
            f[k] = v;
            assert_eq!(code(&f), "bad_facts", "{k}");
        }
        let mut f = facts();
        f["price_known"] = json!(false);
        assert_eq!(code(&f), "no_price");
        f = facts();
        f["request_usd"] = json!(0.9);
        f["rule_cap_usd"] = json!(100.0);
        assert_eq!(code(&f), "per_call_ceiling");
        f = facts();
        f["judge_active"] = json!(false);
        assert_eq!(code(&f), "judge_archived");
        f = facts();
        f["rule_paused"] = json!(true);
        assert_eq!(code(&f), "rule_paused_cap");
    }

    #[test]
    fn a_missing_go_fact_is_a_denial() {
        for k in ["rule_enabled", "rule_paused", "judge_active", "price_known"] {
            let mut f = facts();
            f.as_object_mut().unwrap().remove(k);
            assert_eq!(decide_spend(&f)["allow"], false, "{k}");
        }
    }

    #[test]
    fn absent_caps_take_the_defaults() {
        let mut f = facts();
        f.as_object_mut().unwrap().remove("rule_cap_usd");
        f.as_object_mut().unwrap().remove("ws_cap_usd");
        f["rule_spent_usd"] = json!(1.98);
        assert_eq!(code(&f), "rule_cap"); // default $2
    }

    #[test]
    fn breaker_trips_above_three_times_the_hourly_share() {
        let r = breaker_op(&json!({"spend_last_hour_usd": 0.20, "rule_cap_usd": 2.0})).unwrap();
        assert_eq!(r["trip"], false); // limit 0.25
        assert_eq!(breaker_op(&json!({"spend_last_hour_usd": 0.30, "rule_cap_usd": 2.0})).unwrap()["trip"], true);
    }

    #[test]
    fn retry_classes() {
        let r = |c: &str, a: u64| retry_op(&json!({"attempts": a, "error_code": c})).unwrap()["state"].as_str().unwrap().to_string();
        assert_eq!(r("http_503", 1), "queued");
        assert_eq!(r("http_503", 3), "dead");
        assert_eq!(r("http_400", 1), "failed");
        assert_eq!(r("bad_request", 1), "failed");
    }

    #[test]
    fn estimate_needs_a_price() {
        assert_eq!(estimate_op(&json!({"prompt_chars": 1000})).unwrap()["known"], false);
        let e = estimate_op(&json!({"prompt_chars": 2500, "max_tokens": 100, "price_in_per_mtok": 1.0, "price_out_per_mtok": 5.0})).unwrap();
        assert!((e["usd"].as_f64().unwrap() - (1000.0 * 1.0 / 1e6 + 100.0 * 5.0 / 1e6)).abs() < 1e-12);
    }
}
