//! Python binding for quality monitoring (cc-rules quality_signals). Python passes request dicts, counts and time;
//! every decision (arm, rework, statistics, trip) is Rust's.

#![allow(clippy::useless_conversion)]

use crate::rules::to_py;
use crate::runs::to_value;
use cc_rules::quality_signals::{arm_of, effective_mode, evaluate, Accumulator, Arm, Counts, EvalConfig, Ledger, Switch};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use serde_json::{json, Value};
use std::sync::Mutex;

fn counts_of(v: &Value) -> Counts {
    let u = |k: &str| v.get(k).and_then(|x| x.as_u64()).unwrap_or(0);
    Counts {
        requests: u("requests"),
        retries: u("retries"),
        calls: u("calls"),
        rework: u("rework"),
        refetch: u("refetch"),
        results: u("results"),
        errors: u("errors"),
        cuts: u("cuts"),
        cost_units: u("cost_units"),
    }
}

fn arm_word(s: &str) -> Arm {
    match s {
        "CANARY" => Arm::Canary,
        "SHADOW" => Arm::Shadow,
        _ => Arm::Main,
    }
}

struct Inner {
    ledger: Ledger,
    acc: Accumulator,
    switch: Switch,
}

/// The ledger, accumulator and trip switch of one feature.
#[pyclass(name = "QualityMonitor", module = "context_compiler._core", frozen)]
pub struct PyQualityMonitor {
    inner: Mutex<Inner>,
}

#[pymethods]
impl PyQualityMonitor {
    #[new]
    #[pyo3(signature = (max_convs=2000, max_entries=2000, window_turns=8, strikes=2))]
    fn new(max_convs: usize, max_entries: usize, window_turns: i64, strikes: u32) -> Self {
        PyQualityMonitor {
            inner: Mutex::new(Inner { ledger: Ledger::new(max_convs, max_entries, window_turns), acc: Accumulator::default(), switch: Switch::new(strikes) }),
        }
    }

    /// Reads one request (never changed), adds it to the aggregates under `arm` (MAIN / CANARY / SHADOW) and returns
    /// the observation `{retry, calls, rework, refetch, results, errors, cuts}`.
    #[pyo3(signature = (data, conv, workspace, run_id, arm, cut_ids, now, cost_units=0))]
    #[allow(clippy::too_many_arguments)]
    fn observe(&self, py: Python<'_>, data: &Bound<'_, PyAny>, conv: &str, workspace: &str, run_id: &str, arm: &str, cut_ids: Vec<String>, now: f64, cost_units: u64) -> PyResult<Py<PyAny>> {
        let body = to_value(data, 0);
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let obs = g.ledger.observe(&body, conv, &cut_ids);
        g.acc.add(now, workspace, run_id, arm_word(arm), &obs, cost_units);
        Ok(to_py(py, &serde_json::to_value(obs).map_err(|e| PyValueError::new_err(e.to_string()))?))
    }

    /// Adds the price-weighted cost units of a finished request to its window row.
    fn add_cost(&self, now: f64, workspace: &str, run_id: &str, arm: &str, units: u64) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).acc.add_cost(now, workspace, run_id, arm_word(arm), units);
    }

    /// Takes the aggregate rows for the host to store additively.
    fn drain(&self, py: Python<'_>) -> Py<PyAny> {
        let rows = self.inner.lock().unwrap_or_else(|e| e.into_inner()).acc.drain();
        let v: Vec<Value> = rows
            .into_iter()
            .map(|((w, scope, ws, run, arm), c)| {
                let mut r = serde_json::to_value(c).unwrap_or_default();
                r["window_start"] = json!(w);
                r["scope"] = json!(scope);
                r["workspace_id"] = json!(ws);
                r["run_id"] = json!(run);
                r["arm"] = json!(arm.as_str());
                r
            })
            .collect();
        to_py(py, &Value::Array(v))
    }

    /// Compares `main` with `base` (count dicts). With `feed` the switch sees the result; the returned dict has
    /// `trip`: the reason when this call tripped it, else None.
    #[pyo3(signature = (main, base, max_delta_pts=5.0, min_calls=200, now=0.0, feed=true))]
    fn evaluate(&self, py: Python<'_>, main: &Bound<'_, PyDict>, base: &Bound<'_, PyDict>, max_delta_pts: f64, min_calls: u64, now: f64, feed: bool) -> PyResult<Py<PyAny>> {
        let cfg = EvalConfig { max_delta_pts, min_calls, ..EvalConfig::default() };
        let ev = evaluate(&counts_of(&to_value(main.as_any(), 0)), &counts_of(&to_value(base.as_any(), 0)), &cfg);
        let trip = if feed { self.inner.lock().unwrap_or_else(|e| e.into_inner()).switch.feed(&ev, now) } else { None };
        let mut v = serde_json::to_value(&ev).map_err(|e| PyValueError::new_err(e.to_string()))?;
        v["trip"] = json!(trip);
        Ok(to_py(py, &v))
    }

    /// The switch as a dict.
    fn state(&self, py: Python<'_>) -> Py<PyAny> {
        to_py(py, &serde_json::to_value(&self.inner.lock().unwrap_or_else(|e| e.into_inner()).switch).unwrap_or_default())
    }

    /// Restores persisted switch state.
    #[pyo3(signature = (tripped, reason, tripped_at, reset_at))]
    fn load_state(&self, tripped: bool, reason: &str, tripped_at: f64, reset_at: f64) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).switch.load(tripped, reason, tripped_at, reset_at);
    }

    /// Trips at once (an external gate failed); True when this call changed the state.
    fn trip_now(&self, reason: &str, now: f64) -> bool {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).switch.trip_now(reason, now)
    }

    /// An admin re-enabled the feature.
    fn reset(&self, now: f64) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).switch.reset(now);
    }

    /// Conversations remembered (diagnostics).
    fn tracked(&self) -> usize {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).ledger.conversations()
    }
}

/// The arm word (MAIN / CANARY / SHADOW) of a conversation, or None when `mode` is off.
#[pyfunction]
#[pyo3(signature = (mode, workspace, conv, pct))]
pub fn quality_arm(mode: &str, workspace: &str, conv: &str, pct: f64) -> Option<&'static str> {
    arm_of(mode, workspace, conv, pct).map(|a| a.as_str())
}

/// The mode a feature runs in after the switch and the arm: off when tripped, unknown, or a canary conversation.
#[pyfunction]
#[pyo3(signature = (mode, tripped, state_known, arm=None))]
pub fn quality_effective_mode(mode: &str, tripped: bool, state_known: bool, arm: Option<&str>) -> String {
    effective_mode(mode, tripped, state_known, arm.map(arm_word)).to_string()
}
