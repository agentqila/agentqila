//! Python binding for the stale-result truncation step (cc-rules::stale). The decision is Rust's; Python passes the
//! request dict, the cache signal and the mode words, and applies the returned ops to its dict in place.

#![allow(clippy::useless_conversion)]

use crate::rules::to_py;
use crate::runs::to_value;
use cc_rules::stale::{Config, Mode, Month, OnRisk, Signal, State};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::sync::Mutex;

/// The step with its per-conversation cut ledger.
#[pyclass(name = "StaleTruncator", module = "context_compiler._core", frozen)]
pub struct PyStaleTruncator {
    state: Mutex<State>,
}

fn cfg_of(v: &serde_json::Value) -> Config {
    let d = Config::default();
    let u = |k: &str, dv: usize| v.get(k).and_then(|x| x.as_u64()).map_or(dv, |x| x as usize);
    let i = |k: &str, dv: i64| v.get(k).and_then(|x| x.as_i64()).unwrap_or(dv);
    Config {
        threshold_bytes: u("threshold_bytes", d.threshold_bytes),
        keep_bytes: u("keep_bytes", d.keep_bytes),
        recent_turns: u("recent_turns", d.recent_turns),
        min_saved_tokens: i("min_saved_tokens", d.min_saved_tokens),
        horizon_turns: i("horizon_turns", d.horizon_turns),
        max_extra_usd: v.get("max_extra_usd").and_then(|x| x.as_f64()).unwrap_or(d.max_extra_usd),
    }
}

#[pymethods]
impl PyStaleTruncator {
    #[new]
    #[pyo3(signature = (max_convs=2000, max_ids=20000))]
    fn new(max_convs: usize, max_ids: usize) -> Self {
        PyStaleTruncator { state: Mutex::new(State::new(max_convs, max_ids)) }
    }

    /// Runs the step on a request dict (read, never changed). `signal`: the dict from `CacheGuard.stale_signal`
    /// (None = the host could not judge the cache). `mode`: off / shadow / on; `on_risk`: warn / block; `config`: a
    /// dict of the tunables (threshold_bytes, keep_bytes, recent_turns, min_saved_tokens, horizon_turns). Returns the
    /// report as a dict; `ops` are the edits to apply (kind tool_result: set the block's `content` to `text`; kind
    /// tool_use_input: set each of `fields` in the block's `input`).
    #[pyo3(signature = (data, signal, conv, mode, on_risk="warn", config=None, workspace="", now=0.0, month_cap_usd=0.0))]
    #[allow(clippy::too_many_arguments)]
    fn process(
        &self,
        py: Python<'_>,
        data: &Bound<'_, PyAny>,
        signal: Option<&Bound<'_, PyAny>>,
        conv: &str,
        mode: &str,
        on_risk: &str,
        config: Option<&Bound<'_, PyDict>>,
        workspace: &str,
        now: f64,
        month_cap_usd: f64,
    ) -> PyResult<Py<PyAny>> {
        let mode = Mode::parse(mode);
        let risk = OnRisk::parse(on_risk);
        let sig = match signal {
            Some(s) if !s.is_none() => Signal::from_value(&to_value(s, 0)).ok_or_else(|| PyValueError::new_err("bad signal"))?,
            _ => Signal::unknown("no_signal"),
        };
        let cfg = match config {
            Some(c) => cfg_of(&to_value(c.as_any(), 0)),
            None => Config::default(),
        };
        let skip = |reason: &str| {
            let mut r = serde_json::json!({"mode": mode.as_str(), "action": "skipped", "reason": reason, "risk": null, "block": null,
                "cache": format!("{}:{}", sig.state, sig.cause), "gate": null, "cuts": [], "candidates": 0, "bytes_before": 0,
                "bytes_after": 0, "ops": [], "est_extra_usd": 0.0, "est_saving_usd": 0.0, "net_usd": 0.0, "horizon_turns": 0,
                "month_used_usd": null, "alert": null});
            r["converted"] = false.into();
            to_py(py, &r)
        };
        if mode == Mode::Off {
            return Ok(skip("off"));
        }
        {
            // Warm with nothing to replay: nothing to do, so the body is not even converted.
            let st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            let key = format!("{}:{conv}", mode.as_str());
            if sig.state == "warm" && mode == Mode::On && st.ledger.is_empty_for(&key) {
                return Ok(skip("warm"));
            }
        }
        let body = to_value(data, 0);
        let report = {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            st.process(&body, &cfg, &sig, mode, risk, conv, workspace, now, month_cap_usd)
        };
        Ok(to_py(py, &serde_json::to_value(report).map_err(|e| PyValueError::new_err(e.to_string()))?))
    }

    /// A workspace month as the host stored it (after a restart): month `YYYY-MM`, estimated extra cost so far, and
    /// whether the 80% and cap alerts were raised.
    #[pyo3(signature = (workspace, month, used_usd, warned, capped))]
    fn load_month(&self, workspace: &str, month: &str, used_usd: f64, warned: bool, capped: bool) {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        st.load_month(workspace, Month { month: month.into(), used_usd, warned, capped });
    }

    /// The workspace month as of `now`: `{month, used_usd, warned, capped}`.
    #[pyo3(signature = (workspace, now))]
    fn month(&self, py: Python<'_>, workspace: &str, now: f64) -> Py<PyAny> {
        let st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        to_py(py, &serde_json::to_value(st.month(workspace, now)).unwrap_or_default())
    }

    /// Conversations with cut ids (diagnostics).
    fn tracked(&self) -> usize {
        let st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        st.ledger.conversations()
    }
}
