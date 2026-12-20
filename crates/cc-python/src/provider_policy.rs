//! Python binding for provider/client policy resolution (cc-policy).

use cc_policy::{resolve_request, RequestMeta};
use pyo3::prelude::*;

/// Resolve the provider/client policy for one request. Returns JSON:
/// {"provider", "client", "model", "rules": {rule: bool}, "pricing", "warnings": [..]}.
/// Never fails on bad input: unknown values give generic/unknown, bad overrides give warnings.
#[pyfunction]
#[pyo3(signature = (model, path, headers, system_prefix="", overrides="null"))]
pub fn policy_resolve(
    py: Python<'_>,
    model: &str,
    path: &str,
    headers: Vec<(String, String)>,
    system_prefix: &str,
    overrides: &str,
) -> PyResult<String> {
    let (model, path, sys, ov) = (model.to_string(), path.to_string(), system_prefix.to_string(), overrides.to_string());
    py.detach(move || {
        let pairs: Vec<(&str, &str)> = headers.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
        let meta = RequestMeta { path: &path, headers: &pairs, system_prefix: &sys };
        Ok(resolve_request(&model, &meta, &ov).to_string())
    })
}

/// Auto-cache breakpoint plan for one raw Messages request body (cc-policy::auto_cache). Returns JSON:
/// {"action": "applied"|"skipped", "reason", "min_tokens", "prefix_tokens", "client_markers",
///  "breakpoints": [{"kind": "tools"|"system"|"message", "index", "block", "prefix_tokens"}]}.
/// Also "est_read_tokens" / "est_write_tokens" (per turn once warm). `mode` is the policy's auto_cache mode
/// ("advisory" or "apply": apply skips one-shot calls). Never fails: bad JSON is a skipped plan. The caller adds
/// the markers (apply mode only).
#[pyfunction]
#[pyo3(signature = (body, model="", mode="advisory"))]
pub fn auto_cache_plan(py: Python<'_>, body: &str, model: &str, mode: &str) -> PyResult<String> {
    let (body, model, mode) = (body.to_string(), model.to_string(), mode.to_string());
    py.detach(move || Ok(cc_policy::auto_cache::plan_json(&body, &model, &mode)))
}
