//! Trustworthy token data (plan `docs/superpowers/plans/2026-11-22-trust-data.md`).
//!
//! - [`reconcile`]: parse a provider usage export (Anthropic, OpenAI, AWS Bedrock / Cost Explorer; files only, table-driven)
//!   and compare it per day and per model with the totals the proxy recorded from the provider's own usage figures.
//!   The status of every row (`ok`, `review`, `mismatch`) is decided here from configurable thresholds.
//! - [`labels`]: the trust label of a number, by run source and metric: `proxy_observed`, `client_reported`,
//!   `client_reported_unsigned`, `estimated`, `shadow_measured`.
//! - [`shadow`]: the gate in front of a sampled shadow run (re-sending a request uncompressed to measure the real
//!   saving): flag, owner consent, kill switch, sampling, a hard spend cap decided BEFORE any call, and the measured
//!   versus estimated comparison.
//!
//! One coarse JSON entry point, [`call`], serves the Python binding. No I/O and no clock; every decision fails closed.
#![deny(missing_docs)]

pub mod labels;
pub mod reconcile;
pub mod shadow;

use serde_json::Value;

/// Answer one op: `schema`, `parse`, `compare`, `label`, `label_catalog`, `shadow_decide`, `shadow_estimate`,
/// `shadow_measure`. The error is a short fixed message that never echoes input.
pub fn call(op: &str, input: &str) -> Result<String, String> {
    if input.len() > 64 << 20 {
        return Err("input larger than 64 MiB".into());
    }
    if op == "parse" {
        // `parse` takes the file text itself, wrapped as {"provider", "text"}
        let v: Value = serde_json::from_str(input).map_err(|_| "invalid JSON".to_string())?;
        return reconcile::parse_op(&v).map(|o| o.to_string());
    }
    let v: Value = serde_json::from_str(input).map_err(|_| "invalid JSON".to_string())?;
    let out = match op {
        "schema" => reconcile::schema(),
        "compare" => reconcile::compare_op(&v)?,
        "label" => labels::label_op(&v)?,
        "label_catalog" => labels::catalog(),
        "shadow_decide" => shadow::decide(&v),
        "shadow_estimate" => shadow::estimate_op(&v)?,
        "shadow_measure" => shadow::measure_op(&v)?,
        _ => return Err("unknown trust op".into()),
    };
    Ok(out.to_string())
}
