//! Sampled shadow runs: re-send a sampled request uncompressed to measure the real saving instead of estimating it.
//!
//! A shadow run spends money on a second provider call, so the gate is strict and fails closed. [`decide`] is the only
//! thing between the proxy and that call. Check order: the flag (`CC_SHADOW_RUNS`), the owner's consent, the kill
//! switch, the sample (a deterministic draw from the request id, so a retry of one request never draws twice), a known
//! price, valid facts, the per-call ceiling, then the workspace's daily cap in cents: settled + reserved + this call's
//! upper bound must fit. Every missing or malformed fact is a denial. Nothing here opens a socket.

use serde_json::{json, Value};

const EPS: f64 = 1e-9;
/// The most one shadow call may be estimated at, in US dollars.
pub const PER_CALL_CEILING_USD: f64 = 0.50;

fn deny(code: &str) -> Value {
    json!({"allow": false, "code": code, "audit_cap_reached": code == "workspace_cap"})
}

fn nonneg(v: &Value, k: &str) -> Option<f64> {
    v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite() && *x >= 0.0)
}

/// FNV-1a 64 over a fixed salt and the request id, then mixed: the draw. Stable across processes and versions.
fn draw(request_id: &str) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in b"cc-shadow-v1:".iter().chain(request_id.as_bytes()) {
        h ^= u64::from(*b);
        h = h.wrapping_mul(0x0000_0100_0000_01b3);
    }
    h ^= h >> 33;
    h = h.wrapping_mul(0xff51_afd7_ed55_8ccd);
    h ^ (h >> 33)
}

/// Whether the request id falls in a sample of `sample_pct` percent (0..=100, fractions allowed).
pub fn sampled(request_id: &str, sample_pct: f64) -> bool {
    if !(sample_pct.is_finite() && sample_pct > 0.0) {
        return false;
    }
    if sample_pct >= 100.0 {
        return true;
    }
    ((draw(request_id) % 1_000_000) as f64) < sample_pct * 10_000.0
}

/// The spend gate. Facts: `flag`, `consent`, `kill_switch` (booleans; only the exact value that means go is go),
/// `sample_pct`, `request_id`, `price_known`, `request_usd` (this call's upper bound), `spent_usd`, `reserved_usd`
/// (the workspace's settled and held spend today), `cap_cents` (the workspace's daily cap). Answers
/// `{allow, code, audit_cap_reached}`; `code` is `ok` or the first denial.
pub fn decide(f: &Value) -> Value {
    if f.get("flag").and_then(Value::as_bool) != Some(true) {
        return deny("flag_off");
    }
    if f.get("consent").and_then(Value::as_bool) != Some(true) {
        return deny("no_consent");
    }
    if f.get("kill_switch").and_then(Value::as_bool) != Some(false) {
        return deny("kill_switch");
    }
    let (Some(rid), Some(pct)) = (
        f.get("request_id").and_then(Value::as_str).filter(|s| !s.is_empty()),
        f.get("sample_pct").and_then(Value::as_f64),
    ) else {
        return deny("bad_facts");
    };
    if !sampled(rid, pct) {
        return deny("not_sampled");
    }
    if f.get("price_known").and_then(Value::as_bool) != Some(true) {
        return deny("no_price");
    }
    let (Some(req), Some(spent), Some(reserved), Some(cap_cents)) =
        (nonneg(f, "request_usd"), nonneg(f, "spent_usd"), nonneg(f, "reserved_usd"), nonneg(f, "cap_cents"))
    else {
        return deny("bad_facts");
    };
    if cap_cents <= 0.0 {
        return deny("no_budget");
    }
    if req > PER_CALL_CEILING_USD + EPS {
        return deny("per_call_ceiling");
    }
    if spent + reserved + req > cap_cents / 100.0 + EPS {
        return deny("workspace_cap");
    }
    json!({"allow": true, "code": "ok", "audit_cap_reached": false})
}

/// Upper bound of one shadow call: `input_tokens` at the input price plus the full `max_output_tokens` at the output
/// price (per million tokens). Unknown prices are `known: false`.
pub fn estimate_op(v: &Value) -> Result<Value, String> {
    let inp = nonneg(v, "input_tokens").ok_or("'input_tokens' is required")?;
    let max_out = nonneg(v, "max_output_tokens").unwrap_or(1024.0);
    let (Some(pi), Some(po)) = (nonneg(v, "price_in_per_mtok"), nonneg(v, "price_out_per_mtok")) else {
        return Ok(json!({"known": false, "usd": Value::Null}));
    };
    Ok(json!({"known": pi + po > 0.0, "usd": inp * pi / 1e6 + max_out * po / 1e6}))
}

/// Measured versus estimated saving of one sampled request. `actual_input_tokens` is what the provider billed for the
/// real (compressed) call, `shadow_input_tokens` what it billed for the uncompressed re-send, `estimated_saved_tokens`
/// what the compressor claimed. Answers the measured saving, the error of the estimate and a verdict:
/// `agrees` (within 10 percent of the measured saving, or 20 tokens), `overstated`, `understated`, `not_measurable`
/// (the shadow call reported nothing, or the uncompressed request was no larger).
pub fn measure_op(v: &Value) -> Result<Value, String> {
    let actual = nonneg(v, "actual_input_tokens").ok_or("'actual_input_tokens' is required")?;
    let shadow = nonneg(v, "shadow_input_tokens").ok_or("'shadow_input_tokens' is required")?;
    let est = nonneg(v, "estimated_saved_tokens").ok_or("'estimated_saved_tokens' is required")?;
    let price = nonneg(v, "price_in_per_mtok");
    if shadow <= 0.0 || shadow < actual {
        return Ok(json!({"measured_saved_tokens": 0, "estimated_saved_tokens": est, "verdict": "not_measurable"}));
    }
    let measured = shadow - actual;
    let err = est - measured;
    let pct = if measured > EPS { err / measured * 100.0 } else { 0.0 };
    let verdict = if err.abs() <= 20.0 || pct.abs() <= 10.0 {
        "agrees"
    } else if err > 0.0 {
        "overstated"
    } else {
        "understated"
    };
    Ok(json!({
        "measured_saved_tokens": measured.round() as i64, "estimated_saved_tokens": est.round() as i64,
        "error_tokens": err.round() as i64, "error_pct": (pct * 10.0).round() / 10.0, "verdict": verdict,
        "measured_saved_usd": price.map(|p| measured * p / 1e6),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts() -> Value {
        json!({"flag": true, "consent": true, "kill_switch": false, "sample_pct": 100, "request_id": "r1", "price_known": true,
               "request_usd": 0.05, "spent_usd": 0.0, "reserved_usd": 0.0, "cap_cents": 100})
    }
    fn code(f: &Value) -> String {
        decide(f)["code"].as_str().unwrap().to_string()
    }
    fn with(k: &str, v: Value) -> Value {
        let mut f = facts();
        f[k] = v;
        f
    }

    #[test]
    fn off_by_default_and_needs_consent_and_kill_switch_off() {
        assert_eq!(decide(&facts())["allow"], true);
        assert_eq!(code(&with("flag", json!(false))), "flag_off");
        assert_eq!(code(&json!({})), "flag_off");
        assert_eq!(code(&with("consent", json!(false))), "no_consent");
        assert_eq!(code(&with("kill_switch", json!(true))), "kill_switch");
        let mut f = facts();
        f.as_object_mut().unwrap().remove("kill_switch"); // missing is on: fail closed
        assert_eq!(code(&f), "kill_switch");
    }

    #[test]
    fn the_cap_is_enforced_before_the_call() {
        assert_eq!(code(&with("spent_usd", json!(0.96))), "workspace_cap"); // 0.96 + 0.05 > 1.00
        assert_eq!(decide(&with("spent_usd", json!(0.94)))["allow"], true); // 0.94 + 0.05 <= 1.00
        let mut f = with("spent_usd", json!(0.5));
        f["reserved_usd"] = json!(0.46);
        assert_eq!(decide(&f)["audit_cap_reached"], true);
        assert_eq!(code(&with("cap_cents", json!(0))), "no_budget");
        assert_eq!(code(&with("request_usd", json!(0.9))), "per_call_ceiling");
        assert_eq!(code(&with("request_usd", json!("nan"))), "bad_facts");
        assert_eq!(code(&with("price_known", json!(false))), "no_price");
        assert_eq!(code(&with("cap_cents", json!(-5))), "bad_facts");
    }

    #[test]
    fn sampling_is_deterministic_and_close_to_the_rate() {
        assert!(!sampled("x", 0.0));
        assert!(sampled("x", 100.0));
        assert_eq!(sampled("req-1", 30.0), sampled("req-1", 30.0));
        let hits = (0..20_000).filter(|i| sampled(&format!("req-{i}"), 10.0)).count();
        assert!((1_700..=2_300).contains(&hits), "{hits}");
        assert_eq!(code(&with("sample_pct", json!(0))), "not_sampled");
        let fr = (0..50_000).filter(|i| sampled(&format!("q{i}"), 0.5)).count();
        assert!((150..=350).contains(&fr), "{fr}");
    }

    #[test]
    fn estimate_and_measure() {
        let e = estimate_op(&json!({"input_tokens": 10000, "max_output_tokens": 1000, "price_in_per_mtok": 3.0, "price_out_per_mtok": 15.0})).unwrap();
        assert!((e["usd"].as_f64().unwrap() - 0.045).abs() < 1e-9);
        assert_eq!(estimate_op(&json!({"input_tokens": 1})).unwrap()["known"], false);
        let m = measure_op(&json!({"actual_input_tokens": 600, "shadow_input_tokens": 1000, "estimated_saved_tokens": 410, "price_in_per_mtok": 3.0})).unwrap();
        assert_eq!(m["measured_saved_tokens"], 400);
        assert_eq!(m["verdict"], "agrees");
        let m = measure_op(&json!({"actual_input_tokens": 600, "shadow_input_tokens": 1000, "estimated_saved_tokens": 800})).unwrap();
        assert_eq!(m["verdict"], "overstated");
        let m = measure_op(&json!({"actual_input_tokens": 600, "shadow_input_tokens": 1000, "estimated_saved_tokens": 100})).unwrap();
        assert_eq!(m["verdict"], "understated");
        let m = measure_op(&json!({"actual_input_tokens": 600, "shadow_input_tokens": 0, "estimated_saved_tokens": 100})).unwrap();
        assert_eq!(m["verdict"], "not_measurable");
    }
}
