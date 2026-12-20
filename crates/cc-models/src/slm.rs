//! `slm_worth_it`: is a small model on the Compressor (or Router) role earning its place on this traffic?
//!
//! Facts per use, averaged over a shadow sample: tokens saved beyond what deterministic compression saves, latency added,
//! cost added (zero for local), and a quality delta from the existing evaluation signals (negative is worse). The role
//! stays on when it saves enough, within the latency budget, without hurting quality; otherwise the UI says "not worth
//! it on your traffic". On any failure the request falls back to deterministic compression (`roles::resolve_attempt`).

use crate::num;
use serde_json::{json, Value};

pub const MIN_SAMPLES: f64 = 50.0;
pub const MIN_SAVED_TOKENS: f64 = 50.0;
pub const MAX_LATENCY_MS: f64 = 800.0;
pub const MIN_QUALITY_DELTA: f64 = -0.02;

pub fn worth_it_op(v: &Value) -> Value {
    let samples = num(v, "samples").unwrap_or(0.0);
    let saved = num(v, "saved_tokens");
    let latency = num(v, "latency_ms");
    let cost = num(v, "cost_usd").unwrap_or(0.0);
    let quality = num(v, "quality_delta");
    let max_latency = num(v, "max_latency_ms").unwrap_or(MAX_LATENCY_MS);
    let min_q = num(v, "min_quality_delta").unwrap_or(MIN_QUALITY_DELTA);
    let min_samples = num(v, "min_samples").unwrap_or(MIN_SAMPLES);
    let price_in = num(v, "upstream_price_in_per_mtok");
    let out = |verdict: &str, code: &str, why: &str, net: Value| json!({"verdict": verdict, "code": code, "reason": why, "net_usd_per_use": net});
    let (Some(saved), Some(latency)) = (saved, latency) else {
        return out("insufficient_data", "missing_facts", "Tokens saved and latency are needed.", Value::Null);
    };
    if samples < min_samples {
        return out("insufficient_data", "too_few_samples", "Not enough sampled uses to judge yet.", Value::Null);
    }
    let Some(quality) = quality else {
        return out("insufficient_data", "no_quality_signal", "No quality comparison yet; the shadow run must score it.", Value::Null);
    };
    if quality < min_q {
        return out("not_worth_it", "quality_regression", "Answers got worse with the small model.", Value::Null);
    }
    if latency > max_latency {
        return out("not_worth_it", "too_slow", "It adds more delay than the time budget allows.", Value::Null);
    }
    if saved < MIN_SAVED_TOKENS {
        return out("not_worth_it", "saves_too_little", "It saves too few tokens beyond deterministic compression.", Value::Null);
    }
    match price_in {
        Some(p) => {
            let net = saved * p / 1e6 - cost;
            if net > 0.0 {
                out("keep", "net_positive", "It saves more than it costs.", json!(net))
            } else {
                out("not_worth_it", "net_negative", "It costs more than the tokens it saves.", json!(net))
            }
        }
        None if cost <= 0.0 => out("keep", "free_and_saves", "It costs nothing and saves tokens (the upstream price is unknown).", Value::Null),
        None => out("insufficient_data", "upstream_price_unknown", "It has a cost, and the upstream price is unknown, so the saving cannot be valued.", Value::Null),
    }
}
