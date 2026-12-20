//! Python binding of the scale-out decisions (`cc_scale`, C3 R3 SO6-SO9, SO13, SO15): glue only. JSON text crosses
//! the boundary through `cc_scale::json` (the same calls the Node binding makes); every decision is made in Rust.
//! Book calls release the GIL (each book has one mutex inside). An invalid input raises `ValueError(code)` with a
//! fixed `cc_scale::Error` code, never the input; `cc_scale` does not panic.

// pyo3 0.22's #[pyfunction] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use cc_scale::{gauge, json as sj, window};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn err(e: cc_scale::Error) -> PyErr {
    PyValueError::new_err(e.code())
}

/// One replica's windowed counters (`cc_scale::window::Book`): fixed 60 s windows per `(scope, key)`, flushed and
/// read by the shared tick; the local share when the read is older than 5 s; local counting before any read.
#[pyclass(name = "ScaleWindowBook", module = "context_compiler._core", frozen)]
pub struct PyScaleWindowBook {
    inner: window::Book,
}

#[pymethods]
impl PyScaleWindowBook {
    /// An empty book, never read.
    #[new]
    fn new() -> Self {
        PyScaleWindowBook { inner: window::Book::new() }
    }

    /// Counts one request if it fits `limit` (negative: 0): None when admitted, else the seconds to the window end.
    fn hit(&self, py: Python<'_>, scope: String, key: String, limit: i64, now: f64) -> Option<u32> {
        py.detach(|| self.inner.hit(&scope, &key, sj::limit_of(limit), now).retry_after())
    }

    /// What a hit would compare, without counting: JSON `{count, limit, mode}`. ValueError on an invalid input.
    fn view(&self, py: Python<'_>, scope: String, key: String, limit: i64, now: f64) -> PyResult<String> {
        py.detach(|| self.inner.view(&scope, &key, sj::limit_of(limit), now))
            .map(|v| sj::view_text(&v))
            .map_err(err)
    }

    /// Counts one request of `member` of `group` (key `<group>|<member>`, at most 64 members per group, the least
    /// recently hit evicted with its window): None when admitted, else the seconds to the window end.
    fn hit_in(&self, py: Python<'_>, scope: String, group: String, member: String, limit: i64, now: f64) -> Option<u32> {
        py.detach(|| self.inner.hit_in(&scope, &group, &member, sj::limit_of(limit), now).retry_after())
    }

    /// The unflushed deltas for a flush, JSON `[{scope, key, window_start, delta}]`.
    fn take_deltas(&self, py: Python<'_>) -> String {
        py.detach(|| sj::window_take_deltas(&self.inner))
    }

    /// Puts deltas back after a failed flush. ValueError (nothing changes) on an invalid row.
    fn restore_deltas(&self, py: Python<'_>, deltas_json: String) -> PyResult<()> {
        py.detach(|| sj::window_restore_deltas(&self.inner, &deltas_json)).map_err(err)
    }

    /// Replaces the shared totals with the read `{live, totals: [{scope, key, window_start, total}]}` at `read_at`.
    /// ValueError (the previous read stays) on an invalid read.
    fn set_shared(&self, py: Python<'_>, shared_json: String, read_at: f64) -> PyResult<()> {
        py.detach(|| sj::window_set_shared(&self.inner, &shared_json, read_at)).map_err(err)
    }

    /// JSON `{mode, age_s, live, keys, unflushed}`.
    fn status(&self, py: Python<'_>, now: f64) -> String {
        py.detach(|| self.inner.status(now).to_string())
    }
}

/// One replica's gauges (`cc_scale::gauge::Book`): levels per `(scope, key)` summed with the other live replicas'
/// rows; the local share when the read is older than 5 s.
#[pyclass(name = "ScaleGaugeBook", module = "context_compiler._core", frozen)]
pub struct PyScaleGaugeBook {
    inner: gauge::Book,
}

#[pymethods]
impl PyScaleGaugeBook {
    /// An empty book, never read.
    #[new]
    fn new() -> Self {
        PyScaleGaugeBook { inner: gauge::Book::new() }
    }

    /// Raises this replica's level by one if it fits `limit` (None: always): None when admitted, else 1 (seconds).
    #[pyo3(signature = (scope, key, limit, now))]
    fn enter(&self, py: Python<'_>, scope: String, key: String, limit: Option<i64>, now: f64) -> Option<u32> {
        py.detach(|| self.inner.enter(&scope, &key, limit.map(sj::limit_of), now).retry_after())
    }

    /// Lowers this replica's level by one; False when it was already 0 or unknown.
    fn leave(&self, py: Python<'_>, scope: String, key: String) -> bool {
        py.detach(|| self.inner.leave(&scope, &key))
    }

    /// This replica's levels for the tick's upsert, JSON `[{scope, key, value}]` (zero: delete the row).
    fn current(&self, py: Python<'_>) -> String {
        py.detach(|| sj::gauge_current(&self.inner))
    }

    /// What an enter would compare, without entering: JSON `{count, limit, mode}`. ValueError on an invalid input.
    fn view(&self, py: Python<'_>, scope: String, key: String, limit: i64, now: f64) -> PyResult<String> {
        py.detach(|| self.inner.view(&scope, &key, sj::limit_of(limit), now))
            .map(|v| sj::view_text(&v))
            .map_err(err)
    }

    /// Replaces the other live replicas' totals with the read `{replica, live: [ids], rows: [{scope, key, replica,
    /// value}]}` at `read_at`. ValueError (the previous read stays) on an invalid read.
    fn set_shared(&self, py: Python<'_>, shared_json: String, read_at: f64) -> PyResult<()> {
        py.detach(|| sj::gauge_set_shared(&self.inner, &shared_json, read_at)).map_err(err)
    }

    /// JSON `{mode, age_s, live, keys, level}`.
    fn status(&self, py: Python<'_>, now: f64) -> String {
        py.detach(|| self.inner.status(now).to_string())
    }
}

/// The snapshot freshness gate: JSON inputs `{built, listener_healthy, invalidated, confirm_age_s, check,
/// fail_open?}` → JSON `{action, stale}`. ValueError on an invalid input (the host denies).
#[pyfunction]
pub fn scale_freshness(inputs_json: &str) -> PyResult<String> {
    sj::freshness(inputs_json).map_err(err)
}

/// The single-use outcome (`admit`, `replay`, `unavailable`) for a local hit and the shared insert's outcome
/// (`inserted`, `conflict`, `error`, `timeout`, `skipped`). ValueError on an unknown outcome name.
#[pyfunction]
pub fn scale_single_use_decide(local_hit: bool, shared: &str) -> PyResult<&'static str> {
    sj::single_use_decide(local_hit, shared).map_err(err)
}

/// The stored digest (32 hex) of a single-use value of `kind` (`nonce`, `hop`) under the 64-hex single-use key.
#[pyfunction]
pub fn scale_single_use_digest(key_hex: &str, kind: &str, value: &str) -> PyResult<String> {
    sj::single_use_digest(key_hex, kind, value).map_err(err)
}

/// The single-use key (64 hex) derived from the 64-hex checkpoint key.
#[pyfunction]
pub fn scale_single_use_derive_key(checkpoint_key_hex: &str) -> PyResult<String> {
    sj::single_use_derive_key(checkpoint_key_hex).map_err(err)
}

/// The single-use key's 8-hex fingerprint (replica state).
#[pyfunction]
pub fn scale_single_use_fingerprint(key_hex: &str) -> PyResult<String> {
    sj::single_use_fingerprint(key_hex).map_err(err)
}

/// The keyed conversation id (16 hex) a shared-mode trace row carries, by workspace (SO24), under a 64-hex key.
#[pyfunction]
pub fn scale_conversation_digest(key_hex: &str, workspace: &str, conversation: &str) -> PyResult<String> {
    sj::conversation_digest(key_hex, workspace, conversation).map_err(err)
}

/// `cc doctor`: one check's verdict `{id, status, code, items, detail}` as JSON text, from its facts JSON.
#[pyfunction]
pub fn doctor_evaluate(check: &str, facts_json: &str) -> String {
    cc_scale::doctor::evaluate_text(check, facts_json)
}

/// The data sources panel and header chip: states, warnings and the chip from the gathered facts (JSON in, JSON out).
#[pyfunction]
pub fn sources_verdict(facts_json: &str) -> String {
    cc_scale::sources::verdict_text(facts_json)
}

/// `cc doctor`: `{exit, pass, warn, fail, na}` for a JSON array of status words.
#[pyfunction]
pub fn doctor_summarize(statuses_json: &str) -> String {
    cc_scale::doctor::summarize_text(statuses_json)
}

/// `cc doctor`: the check ids in report order.
#[pyfunction]
pub fn doctor_checks() -> Vec<String> {
    cc_scale::doctor::CHECKS.iter().map(|s| (*s).to_string()).collect()
}

/// The quota facts JSON `{workspace_requests_per_min, workspace_active_streams}` (negative totals: 0).
#[pyfunction]
pub fn scale_quota_facts(window_total: i64, gauge_total: i64) -> String {
    sj::quota_facts(window_total, gauge_total)
}

/// The quota check: facts and limits `{rpm, streams}` JSON → `{"decision": "allow"}` or `{"decision": "over",
/// "quota", "retry_after"}`. ValueError on an invalid input.
#[pyfunction]
pub fn scale_quota_check(facts_json: &str, limits_json: &str, streaming: bool, now: f64) -> PyResult<String> {
    sj::quota_check(facts_json, limits_json, streaming, now).map_err(err)
}

/// The schema version decision at start-up: JSON `{db_version, code_version, auto_migrate, baseline_current?}` → JSON
/// `{action, from, to, pending}`; action `ok`, `baseline`, `migrate`, `refuse_newer`, `refuse_missing` or
/// `refuse_stale`. ValueError on an invalid input (the host refuses to start).
#[pyfunction]
pub fn scale_schema_plan(inputs_json: &str) -> PyResult<String> {
    sj::schema_plan(inputs_json).map_err(err)
}

/// A migrations registry is usable: its versions are exactly 2, 3, ..., n in order.
#[pyfunction]
pub fn scale_schema_registry_ok(versions: Vec<i64>) -> bool {
    cc_scale::schema::registry_ok(&versions)
}

/// Add the scale classes and functions to `_core`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyScaleWindowBook>()?;
    m.add_class::<PyScaleGaugeBook>()?;
    m.add_function(wrap_pyfunction!(scale_freshness, m)?)?;
    m.add_function(wrap_pyfunction!(scale_schema_plan, m)?)?;
    m.add_function(wrap_pyfunction!(scale_schema_registry_ok, m)?)?;
    m.add_function(wrap_pyfunction!(scale_single_use_decide, m)?)?;
    m.add_function(wrap_pyfunction!(scale_single_use_digest, m)?)?;
    m.add_function(wrap_pyfunction!(scale_single_use_derive_key, m)?)?;
    m.add_function(wrap_pyfunction!(scale_single_use_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(scale_conversation_digest, m)?)?;
    m.add_function(wrap_pyfunction!(scale_quota_facts, m)?)?;
    m.add_function(wrap_pyfunction!(scale_quota_check, m)?)?;
    m.add_function(wrap_pyfunction!(doctor_evaluate, m)?)?;
    m.add_function(wrap_pyfunction!(sources_verdict, m)?)?;
    m.add_function(wrap_pyfunction!(doctor_summarize, m)?)?;
    m.add_function(wrap_pyfunction!(doctor_checks, m)?)?;
    Ok(())
}
