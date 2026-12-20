//! Thin Python binding over `cc_analytics::eta` (run ETA). JSON in, JSON out; all logic is Rust.

use cc_analytics::eta::{self, EtaConfig, EtaModel, HistRun, LiveRun};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn decode<T: serde::de::DeserializeOwned>(json: &str, what: &str) -> PyResult<T> {
    serde_json::from_str(json).map_err(|e| PyValueError::new_err(format!("invalid {what} JSON: {e}")))
}

fn encode<T: serde::Serialize>(value: &T) -> PyResult<String> {
    serde_json::to_string(value).map_err(|e| PyValueError::new_err(e.to_string()))
}

fn config(json: &str) -> PyResult<EtaConfig> {
    if json.trim().is_empty() {
        return Ok(EtaConfig::default());
    }
    decode(json, "eta config")
}

/// The ETA binding contract version; Python checks it at import and fails closed to "unavailable".
#[pyfunction]
pub fn eta_contract() -> u32 {
    eta::ETA_CONTRACT
}

/// Active time of one run: gaps up to `max_gap_s` between request times plus the last latency.
#[pyfunction]
#[pyo3(signature = (ts, last_latency_s=0.0, max_gap_s=300.0))]
pub fn eta_active_time(ts: Vec<f64>, last_latency_s: f64, max_gap_s: f64) -> f64 {
    eta::active_time(&ts, last_latency_s, max_gap_s)
}

/// The time-split calibration of a history (JSON array of runs) as JSON: coverage per group and overall.
#[pyfunction]
#[pyo3(signature = (history_json, config_json=""))]
pub fn eta_calibrate(history_json: &str, config_json: &str) -> PyResult<String> {
    let hist: Vec<HistRun> = decode(history_json, "history")?;
    encode(&eta::calibrate(&hist, &config(config_json)?))
}

/// A fitted ETA model: built once from the history, then asked for estimates.
#[pyclass(name = "EtaModel", module = "context_compiler._core", frozen)]
pub struct PyEtaModel {
    model: EtaModel,
}

#[pymethods]
impl PyEtaModel {
    #[new]
    #[pyo3(signature = (history_json, now, config_json=""))]
    fn new(history_json: &str, now: f64, config_json: &str) -> PyResult<Self> {
        let hist: Vec<HistRun> = decode(history_json, "history")?;
        Ok(PyEtaModel { model: EtaModel::build(&hist, &config(config_json)?, now) })
    }

    /// Runs in the fitted history.
    #[getter]
    fn runs(&self) -> usize {
        self.model.runs
    }

    /// The calibration computed at build time, as JSON.
    fn calibration_json(&self) -> PyResult<String> {
        encode(self.model.calibration())
    }

    /// Estimates (JSON array, same order) for a JSON array of live runs at `now`.
    fn estimate_batch(&self, live_json: &str, now: f64) -> PyResult<String> {
        let live: Vec<LiveRun> = decode(live_json, "live runs")?;
        encode(&self.model.estimate_batch(&live, now))
    }
}
