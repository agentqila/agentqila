//! Binding for `cc_safety::onboarding`: client detection, quickstart presets, the governed proof line and the one-time
//! sign-in link decision. No logic here.
use cc_safety::onboarding as ob;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

/// Per client: `{client, label, paths}`, the paths whose existence shows the client is present (`cmd:<name>` = on PATH).
#[pyfunction]
pub fn onboarding_client_paths<'py>(py: Python<'py>, home: &str, os: &str) -> PyResult<Bound<'py, PyList>> {
    let os = ob::Os::parse(os).map_err(PyValueError::new_err)?;
    let out = PyList::empty(py);
    for c in ob::Client::ALL {
        let m = PyDict::new(py);
        m.set_item("client", c.id())?;
        m.set_item("label", c.label())?;
        m.set_item("paths", ob::client_paths(c, home, os))?;
        out.append(m)?;
    }
    Ok(out)
}

/// Per client: `{client, label, found, will_wire, reason}`. ValueError for an unknown OS.
#[pyfunction]
pub fn onboarding_detect<'py>(py: Python<'py>, home: &str, os: &str, env_keys: Vec<String>, existing_paths: Vec<String>) -> PyResult<Bound<'py, PyList>> {
    let rows = ob::detect_clients(home, os, &env_keys, &existing_paths).map_err(PyValueError::new_err)?;
    let out = PyList::empty(py);
    for r in rows {
        let m = PyDict::new(py);
        m.set_item("client", r.client.id())?;
        m.set_item("label", r.client.label())?;
        m.set_item("found", r.found)?;
        m.set_item("will_wire", r.will_wire)?;
        m.set_item("reason", r.reason)?;
        out.append(m)?;
    }
    Ok(out)
}

fn ob_pairs(v: Vec<(&'static str, String)>) -> Vec<(String, String)> {
    v.into_iter().map(|(k, val)| (k.to_string(), val)).collect()
}

fn preset_dict<'py>(py: Python<'py>, p: ob::Preset) -> PyResult<Bound<'py, PyDict>> {
    let m = PyDict::new(py);
    m.set_item("id", p.id)?;
    m.set_item("governance", p.governance)?;
    m.set_item("level", p.level)?;
    m.set_item("mode", p.mode)?;
    m.set_item("content_capture", p.content_capture)?;
    m.set_item("aliases", p.aliases.to_vec())?;
    m.set_item("summary", p.summary)?;
    m.set_item("audit_protect", p.audit_protect)?;
    m.set_item("egress", p.egress)?;
    m.set_item("shared", p.shared)?;
    m.set_item("settings", ob_pairs(cc_safety::instance_settings::preset_settings(&p)))?;
    m.set_item("env", ob_pairs(cc_safety::instance_settings::preset_env(&p)))?;
    Ok(m)
}

/// The quickstart presets (`id`, `governance`, `level`, `mode`, `content_capture`).
#[pyfunction]
pub fn onboarding_presets<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for p in ob::presets() {
        out.append(preset_dict(py, *p)?)?;
    }
    Ok(out)
}

/// Every name `--preset` accepts (ids, then aliases).
#[pyfunction]
pub fn onboarding_preset_choices() -> Vec<&'static str> {
    ob::preset_choices()
}

/// What applying a preset would change: `[{name, from, to}]`. `current` maps setting name to its effective value.
#[pyfunction]
pub fn onboarding_preset_diff<'py>(py: Python<'py>, id: &str, current: Vec<(String, String)>) -> PyResult<Bound<'py, PyList>> {
    let p = ob::preset(id).map_err(PyValueError::new_err)?;
    let out = PyList::empty(py);
    for c in cc_safety::instance_settings::preset_diff(&p, &current) {
        let m = PyDict::new(py);
        m.set_item("name", c.name)?;
        m.set_item("from", c.from)?;
        m.set_item("to", c.to)?;
        out.append(m)?;
    }
    Ok(out)
}

/// The reason a preset cannot run on this machine (shared preset on loopback or the embedded database), or None.
#[pyfunction]
pub fn onboarding_preset_guard(id: &str, loopback_only: bool, embedded_db: bool) -> PyResult<Option<String>> {
    let p = ob::preset(id).map_err(PyValueError::new_err)?;
    Ok(cc_safety::instance_settings::preset_guard(&p, loopback_only, embedded_db))
}

/// The id of the preset used when none is named.
#[pyfunction]
pub fn onboarding_default_preset() -> &'static str {
    ob::DEFAULT_PRESET
}

/// One preset; ValueError (with the choices) for an unknown id.
#[pyfunction]
pub fn onboarding_preset<'py>(py: Python<'py>, id: &str) -> PyResult<Bound<'py, PyDict>> {
    preset_dict(py, ob::preset(id).map_err(PyValueError::new_err)?)
}

/// The setup doctor's seven checks over the gathered facts (JSON text): `[{id, status, why, fix, auto_fixable}]`. ValueError for facts of
/// the wrong shape.
#[pyfunction]
pub fn doctor_setup_checks(facts_json: &str) -> PyResult<String> {
    cc_safety::doctor::evaluate_json(facts_json).map_err(PyValueError::new_err)
}

/// The action `aq doctor --fix --yes` takes for a check id (`free_port`, `restart_proxy`, `rewire`, `signin_link`), or None when manual.
#[pyfunction]
pub fn doctor_setup_action(id: &str) -> Option<&'static str> {
    cc_safety::doctor::action_for(id)
}

/// The setup check ids, in report order.
#[pyfunction]
pub fn doctor_setup_ids() -> Vec<&'static str> {
    cc_safety::doctor::IDS.to_vec()
}

/// The exact proof line.
#[pyfunction]
pub fn onboarding_governed_line(ok: bool, mode: &str, run_url: &str, failure_stage: &str) -> String {
    ob::governed_line(ok, mode, run_url, failure_stage)
}

/// `{stage, check, fix}` for a failure stage, or None.
#[pyfunction]
pub fn onboarding_failure<'py>(py: Python<'py>, stage: &str) -> PyResult<Option<Bound<'py, PyDict>>> {
    match ob::failure(stage) {
        None => Ok(None),
        Some(f) => {
            let m = PyDict::new(py);
            m.set_item("stage", f.stage)?;
            m.set_item("check", f.check)?;
            m.set_item("fix", f.fix)?;
            Ok(Some(m))
        }
    }
}

/// The lifetime of a sign-in link, in seconds.
#[pyfunction]
pub fn onboarding_signin_ttl() -> u64 {
    ob::SIGNIN_TTL_SECS
}

/// `"allow" | "expired" | "used" | "not_loopback"`.
#[pyfunction]
pub fn onboarding_signin_decision(issued_at: u64, now: u64, used: bool, from_loopback: bool) -> &'static str {
    ob::signin_decision(issued_at, now, used, from_loopback).as_str()
}

/// Is the peer address loopback?
#[pyfunction]
pub fn onboarding_is_loopback(addr: &str) -> bool {
    ob::is_loopback_peer(addr)
}

/// The deployment modes, in order (`proxy`, `embedded`, `hybrid`).
#[pyfunction]
pub fn onboarding_modes() -> Vec<&'static str> {
    ob::MODES.to_vec()
}

/// A mode id, normalised; ValueError (with the choices) for an unknown one.
#[pyfunction]
pub fn onboarding_parse_mode(raw: &str) -> PyResult<&'static str> {
    ob::parse_mode(raw).map_err(PyValueError::new_err)
}

/// The mode quickstart proposes when none is named.
#[pyfunction]
pub fn onboarding_propose_mode(preset_mode: &str, claude_code: bool, codex: bool, python_project: bool) -> &'static str {
    ob::propose_mode(preset_mode, claude_code, codex, python_project)
}

/// Does this mode start a proxy process?
#[pyfunction]
pub fn onboarding_mode_starts_proxy(mode: &str) -> bool {
    ob::mode_starts_proxy(mode)
}

/// Does this mode govern inside the application (credentials in `.env`, one import line)?
#[pyfunction]
pub fn onboarding_mode_is_embedded(mode: &str) -> bool {
    ob::mode_is_embedded(mode)
}

/// The one line an embedded or hybrid application adds.
#[pyfunction]
pub fn onboarding_embedded_import_line() -> &'static str {
    ob::EMBEDDED_IMPORT_LINE
}

/// The refusal (with its fix line) when an SDK's `*_BASE_URL` already points at the proxy, else None.
#[pyfunction]
pub fn onboarding_hybrid_guard(pairs: Vec<(String, String)>, proxy_url: &str) -> Option<String> {
    ob::hybrid_guard(&pairs, proxy_url)
}

/// The proof line of one path (`proxy` or `embedded`).
#[pyfunction]
pub fn onboarding_governed_line_for(runtime: &str, ok: bool, mode: &str, run_url: &str, failure_stage: &str) -> String {
    ob::governed_line_for(runtime, ok, mode, run_url, failure_stage)
}

/// What the provider said to the proof request: (field, optional fix line).
#[pyfunction]
pub fn onboarding_provider_field(key_sent: bool, status: u32) -> (String, Option<String>) {
    ob::provider_field(key_sent, status)
}

/// The line that closes a hybrid proof.
#[pyfunction]
pub fn onboarding_hybrid_line(application_id: &str) -> String {
    ob::hybrid_line(application_id)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(onboarding_client_paths, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_detect, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_presets, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_default_preset, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_preset, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_preset_choices, m)?)?;
    m.add_function(wrap_pyfunction!(doctor_setup_checks, m)?)?;
    m.add_function(wrap_pyfunction!(doctor_setup_action, m)?)?;
    m.add_function(wrap_pyfunction!(doctor_setup_ids, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_preset_diff, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_preset_guard, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_governed_line, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_failure, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_signin_ttl, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_signin_decision, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_is_loopback, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_modes, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_parse_mode, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_propose_mode, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_mode_starts_proxy, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_mode_is_embedded, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_embedded_import_line, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_hybrid_guard, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_governed_line_for, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_provider_field, m)?)?;
    m.add_function(wrap_pyfunction!(onboarding_hybrid_line, m)?)?;
    Ok(())
}
