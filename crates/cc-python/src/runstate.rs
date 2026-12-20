//! Thin Python binding over `cc_runstate` (ops slice O2). JSON in, JSON out; all logic is Rust.

use cc_runstate::proxy_facts::{assess_rows, RunRows};
use cc_runstate::rules_stuck::Settings;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// `{now_ms, settings?: effective stuck Settings (null = defaults), runs: [RunRows]}`.
#[derive(serde::Deserialize)]
struct AssessIn {
    now_ms: i64,
    #[serde(default)]
    settings: Option<Settings>,
    runs: Vec<RunRows>,
}

/// Run states from proxy/run rows (`cc_runstate::proxy_facts::assess_rows`). In: JSON `{now_ms, settings?, runs}`;
/// out: JSON list of `{run_id, state, basis, confidence, cause, since_ms, ...}` in input order. Bad input is a
/// ValueError.
#[pyfunction]
pub fn runstate_assess(input_json: &str) -> PyResult<String> {
    let i: AssessIn = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("invalid runstate JSON: {e}")))?;
    let exp = i.settings.unwrap_or_default();
    serde_json::to_string(&assess_rows(&i.runs, i.now_ms, &exp)).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// `{now_ms, settings?, runs, view}` for `runstate_ops`.
#[derive(serde::Deserialize)]
struct OpsIn {
    now_ms: i64,
    #[serde(default)]
    settings: Option<Settings>,
    runs: Vec<RunRows>,
    #[serde(default)]
    view: String,
}

/// The Runs operations queue (`cc_runstate::ops::queue`). In: JSON `{now_ms, settings?, runs, view}`; out: JSON
/// `{view, counts: {needs-me, waiting, stalled, all}, rows: [{run_id, state, ..., age_s}]}`. Bad input: ValueError.
#[pyfunction]
pub fn runstate_ops(input_json: &str) -> PyResult<String> {
    let i: OpsIn = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("invalid runstate ops JSON: {e}")))?;
    let exp = i.settings.unwrap_or_default();
    let q = cc_runstate::ops::queue(assess_rows(&i.runs, i.now_ms, &exp), &i.view, i.now_ms);
    serde_json::to_string(&q).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// Interventions (`cc_runstate::controls`): `{"op": "controls", "ctx"}` -> `{controls}`; `{"op": "validate", "ctx",
/// "request"}` -> `{ok, code?}`; `{"op": "verify", "at_ms", "window_s", "now_ms", "last_progress_ms"?, "ended_ms"?}` ->
/// `{verdict}`. Bad input is a ValueError.
#[pyfunction]
pub fn runstate_controls(input_json: &str) -> PyResult<String> {
    use cc_runstate::controls as c;
    let v: serde_json::Value = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("invalid runstate controls JSON: {e}")))?;
    let bad = |e: serde_json::Error| PyValueError::new_err(format!("invalid runstate controls JSON: {e}"));
    let out = match v.get("op").and_then(|o| o.as_str()) {
        Some("controls") => {
            let ctx: c::ControlCtx = serde_json::from_value(v["ctx"].clone()).map_err(bad)?;
            serde_json::json!({"controls": c::controls(&ctx)})
        }
        Some("validate") => {
            let ctx: c::ControlCtx = serde_json::from_value(v["ctx"].clone()).map_err(bad)?;
            let r: c::Request = serde_json::from_value(v["request"].clone()).map_err(bad)?;
            match c::validate(&ctx, &r) {
                Ok(()) => serde_json::json!({"ok": true}),
                Err(code) => serde_json::json!({"ok": false, "code": code}),
            }
        }
        Some("verify") => {
            let n = |k: &str| v.get(k).and_then(|x| x.as_i64());
            let (Some(at), Some(w), Some(now)) = (n("at_ms"), n("window_s"), n("now_ms")) else {
                return Err(PyValueError::new_err("verify needs at_ms, window_s, now_ms"));
            };
            serde_json::json!({"verdict": c::verify(at, w, now, n("last_progress_ms"), n("ended_ms"))})
        }
        _ => return Err(PyValueError::new_err("unknown runstate controls op")),
    };
    serde_json::to_string(&out).map_err(|e| PyValueError::new_err(e.to_string()))
}
