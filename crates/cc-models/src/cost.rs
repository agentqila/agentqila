//! Cost estimates and the spend gate. Unknown price is UNKNOWN, never zero; money safety is decided before the call.

use crate::{conn, num, s};
use serde_json::{json, Value};

const EPS: f64 = 1e-9;

/// `cost_estimate`: per request and per day, from the connection's cost table and recent volume. No model call.
/// Input: `connection`, `model`, `requests_per_day`, `avg_in_tokens`, `avg_out_tokens`.
pub fn estimate_op(v: &Value) -> Value {
    let c = v.get("connection").unwrap_or(&Value::Null);
    let cn = conn::validate(c);
    let c = if cn["valid"] == true { &cn["normalized"] } else { c };
    let model = s(v, "model");
    let rpd = num(v, "requests_per_day").unwrap_or(0.0).max(0.0);
    let (tin, tout) = (num(v, "avg_in_tokens").unwrap_or(0.0).max(0.0), num(v, "avg_out_tokens").unwrap_or(0.0).max(0.0));
    match conn::price(c, model) {
        None => json!({"known": false, "usd_per_request": Value::Null, "usd_per_day": Value::Null, "reason": "price_unknown"}),
        Some((pi, po)) => {
            let per = tin * pi / 1e6 + tout * po / 1e6;
            json!({"known": true, "usd_per_request": per, "usd_per_day": per * rpd,
                   "reason": if s(c, "data_class") == "local" && pi + po == 0.0 { "local_free" } else { "priced" }})
        }
    }
}

/// `spend_decision`: may one more call be made? Facts: `kill_switch`, `exempt` (Upstream), `data_class`, `price_known`,
/// `request_usd`, `spent_today_usd`, `reserved_usd`, `cap_usd_day` (null = no cap). Default is deny when the cost cannot be known.
pub fn spend_op(v: &Value) -> Value {
    let deny = |code: &str| json!({"allow": false, "code": code});
    if v.get("kill_switch").and_then(Value::as_bool).unwrap_or(false) {
        return deny("kill_switch");
    }
    if v.get("exempt").and_then(Value::as_bool).unwrap_or(false) {
        return json!({"allow": true, "code": "exempt"});
    }
    let local = s(v, "data_class") == "local";
    let known = v.get("price_known").and_then(Value::as_bool).unwrap_or(false);
    let cap = num(v, "cap_usd_day");
    if !local && !known {
        return deny(if cap.is_some() { "price_unknown_cap" } else { "price_unknown" });
    }
    if let Some(cap) = cap {
        let req = num(v, "request_usd").unwrap_or(0.0).max(0.0);
        let spent = num(v, "spent_today_usd").unwrap_or(0.0).max(0.0) + num(v, "reserved_usd").unwrap_or(0.0).max(0.0);
        if spent + req > cap + EPS {
            return deny("spend_cap");
        }
    }
    json!({"allow": true, "code": "ok"})
}
