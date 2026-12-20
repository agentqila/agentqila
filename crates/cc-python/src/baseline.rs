//! Python binding of the anomaly baseline (`cc_baseline`, plan 2026-11-05 Part 2): glue only. JSON text crosses the
//! boundary; the work is `cc_baseline::json`. An invalid input raises `ValueError(code)` with a fixed code
//! (`bad_series`, `bad_history`, `bad_params`), never the input. `baseline_contract()` is the handshake: a caller
//! that does not find its version treats the detector as unavailable.

// pyo3 0.22's #[pyfunction] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use cc_baseline::json as bj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn err(e: bj::Error) -> PyErr {
    PyValueError::new_err(e.code())
}

/// The contract versions this core answers (`[1, 2, 3]`; 2 adds the lifecycle functions, 3 expectations and owners).
#[pyfunction]
pub fn baseline_contract() -> Vec<u32> {
    vec![cc_baseline::CONTRACT, cc_baseline::CONTRACT_LIFECYCLE, cc_baseline::CONTRACT_EXPECTATIONS]
}

/// The series catalogue with its default parameters: JSON `[{id, title, unit, params}]`.
#[pyfunction]
pub fn baseline_catalogue() -> String {
    bj::catalogue_json()
}

/// What `series` would have raised over `history_json` (`[{t, value, count?}]`) with the catalogue defaults and the
/// `overrides_json` object merged on (`""` for none): JSON `[{series, scope, window_start, window_end, observed,
/// baseline, robust_z, index}]`.
#[pyfunction]
pub fn baseline_replay(py: Python<'_>, series: &str, scope: &str, history_json: &str, overrides_json: &str) -> PyResult<String> {
    py.detach(|| bj::replay_json(series, scope, history_json, overrides_json)).map_err(err)
}

/// The incident signature of an anomaly: `series|scope`.
#[pyfunction]
pub fn baseline_signature(series: &str, scope: &str) -> String {
    cc_baseline::signature(series, scope)
}

/// The signature of an event cluster (one kind for one agent).
#[pyfunction]
pub fn baseline_event_signature(kind: &str, agent: &str) -> String {
    cc_baseline::event_signature(kind, agent)
}

/// Anomalies (the `baseline_replay` shape) grouped into incident candidates by signature within `gap_secs` (6 h =
/// 21600): JSON `[{signature, first_seen, last_seen, anomalies}]`.
#[pyfunction]
pub fn baseline_group(py: Python<'_>, anomalies_json: &str, gap_secs: i64) -> PyResult<String> {
    py.detach(|| bj::group_json(anomalies_json, gap_secs)).map_err(err)
}

/// The response ladder by criticality (`cc_baseline::ladder`): `op` is `schema`, `resolve`, `validate` or `check_org`;
/// `args_json` is the op's object; the answer is JSON (refusals travel inside as `{ok: false, errors}`). A bad op or
/// bad arguments raise `ValueError("bad_op" | "bad_args")`.
#[pyfunction]
pub fn baseline_ladder(op: &str, args_json: &str) -> PyResult<String> {
    cc_baseline::ladder::ladder_json(op, args_json).map_err(PyValueError::new_err)
}

/// Incident lifecycle rules (contract 2): `op` is `transition`, `decide`, `auto_resolve`, `severity` or `explain`; `args_json`
/// is the op's object; the answer is JSON. A bad op or bad arguments raise `ValueError("bad_op" | "bad_args")`.
#[pyfunction]
pub fn baseline_lifecycle(py: Python<'_>, op: &str, args_json: &str) -> PyResult<String> {
    py.detach(|| cc_baseline::lifecycle::json::lifecycle_json(op, args_json)).map_err(|e| PyValueError::new_err(e.code()))
}

/// Expectation rules (contract 3): `op` is `normalise`, `evaluate`, `review` or `preview`; `args_json` is the op's object; the
/// answer is JSON. A bad op or bad arguments raise `ValueError("bad_op" | "bad_args")`; a refused request raises its
/// fixed code (`bad_days`, `bad_cap`, `bad_window`, `unknown_series`, `no_observed`, `reason_required`).
#[pyfunction]
pub fn baseline_expectations(py: Python<'_>, op: &str, args_json: &str) -> PyResult<String> {
    py.detach(|| cc_baseline::expectations::json::expectations_json(op, args_json)).map_err(|e| PyValueError::new_err(e.code()))
}

/// Judged buckets at the end of `history_json` inside the baseline since `since` (epoch seconds): the auto-resolve input.
#[pyfunction]
pub fn baseline_trailing(py: Python<'_>, series: &str, history_json: &str, overrides_json: &str, since: i64) -> PyResult<usize> {
    let s = py.detach(|| bj::trailing_json(series, history_json, overrides_json, since)).map_err(err)?;
    s.parse::<usize>().map_err(|_| PyValueError::new_err("bad_history"))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(baseline_contract, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_catalogue, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_replay, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_signature, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_event_signature, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_group, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_lifecycle, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_ladder, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_expectations, m)?)?;
    m.add_function(wrap_pyfunction!(baseline_trailing, m)?)?;
    Ok(())
}
