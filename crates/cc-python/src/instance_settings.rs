//! Binding for `cc_safety::instance_settings`: the editable instance settings registry. No logic here.
use cc_safety::instance_settings as is;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

/// The editable settings: name, label, kind (flag|int|origins), options, min, max, default, applies (live|restart).
#[pyfunction]
pub fn instance_setting_defs<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for d in is::registry() {
        let m = PyDict::new(py);
        m.set_item("name", d.name)?;
        m.set_item("label", d.label)?;
        let (kind, options, min, max): (&str, Vec<&str>, Option<i64>, Option<i64>) = match d.kind {
            is::Kind::Flag => ("flag", vec!["on", "off"], None, None),
            is::Kind::Int { min, max } => ("int", vec![], Some(min), Some(max)),
            is::Kind::Origins { max } => ("origins", vec![], None, Some(max as i64)),
            is::Kind::Choice(opts) => ("choice", opts.to_vec(), None, None),
            is::Kind::Text { max } => ("text", vec![], None, Some(max as i64)),
            is::Kind::SecretUrl { max } => ("secret_url", vec![], None, Some(max as i64)),
        };
        m.set_item("kind", kind)?;
        m.set_item("secret", d.secret)?;
        m.set_item("env_role", match d.env { is::EnvRole::Lock => "lock", is::EnvRole::Default => "default", is::EnvRole::Ceiling => "ceiling" })?;
        m.set_item("options", options)?;
        m.set_item("min", min)?;
        m.set_item("max", max)?;
        m.set_item("default", d.default)?;
        m.set_item("applies", match d.applies { is::Applies::Live => "live", is::Applies::Restart => "restart" })?;
        out.append(m)?;
    }
    Ok(out)
}

/// `(ok, canonical value or reason)`; reason `not_editable` for an unknown or non-editable name.
#[pyfunction]
pub fn instance_setting_validate(name: &str, raw: &str) -> (bool, String) {
    match is::validate(name, raw) {
        Ok(v) => (true, v),
        Err(e) => (false, e),
    }
}

/// Like `instance_setting_validate`, also checking the installation's environment value for the setting's role;
/// reason `locked` when the environment variable locks the setting.
#[pyfunction]
#[pyo3(signature = (name, raw, env))]
pub fn instance_setting_validate_env(name: &str, raw: &str, env: Option<&str>) -> (bool, String) {
    match is::validate_with_env(name, raw, env) {
        Ok(v) => (true, v),
        Err(e) => (false, e),
    }
}

/// The value as the UI and the audit log may show it (a secret URL is cut to scheme and host).
#[pyfunction]
pub fn instance_setting_display(name: &str, value: &str) -> String {
    is::display(name, value)
}

/// `{value, source: "env var"|"ui"|"default", locked}` for one setting.
#[pyfunction]
#[pyo3(signature = (name, env, stored))]
pub fn instance_setting_resolve<'py>(py: Python<'py>, name: &str, env: Option<&str>, stored: Option<&str>)
    -> PyResult<Bound<'py, PyDict>> {
    let r = is::resolve(name, env, stored);
    let m = PyDict::new(py);
    m.set_item("value", r.value)?;
    m.set_item("source", r.source)?;
    m.set_item("locked", r.locked)?;
    Ok(m)
}

fn key_of(key: Option<&str>) -> PyResult<Option<[u8; 32]>> {
    match key {
        Some(k) if !k.is_empty() => Ok(Some(crate::parse_vault_key(Some(k))?)),
        _ => Ok(None),
    }
}

/// The value to store: a secret setting is encrypted with `enc_key` (hex); others unchanged. ValueError(reason) when
/// a secret has no usable key.
#[pyfunction]
#[pyo3(signature = (name, value, enc_key=None))]
pub fn instance_setting_seal(name: &str, value: &str, enc_key: Option<&str>) -> PyResult<String> {
    let k = key_of(enc_key).map_err(|_| pyo3::exceptions::PyValueError::new_err("encryption_key_missing"))?;
    is::seal(name, value, k.as_ref()).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// `(plaintext, legacy_plaintext)` for a stored value; ValueError(reason) when a ciphertext cannot be opened.
#[pyfunction]
#[pyo3(signature = (name, stored, enc_key=None))]
pub fn instance_setting_open(name: &str, stored: &str, enc_key: Option<&str>) -> PyResult<(String, bool)> {
    let k = key_of(enc_key).map_err(|_| pyo3::exceptions::PyValueError::new_err("encryption_key_missing"))?;
    is::open(name, stored, k.as_ref()).map(|o| (o.value, o.legacy_plaintext)).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The console switch for debug mode, planned: JSON `{"ok", "record"}` or `{"ok": false, "error", "message"}` (cc_safety::debug_switch).
#[pyfunction]
#[pyo3(signature = (request_json, env, current_json, now, actor))]
pub fn debug_switch_plan(request_json: &str, env: Option<&str>, current_json: Option<&str>, now: f64, actor: &str) -> String {
    cc_safety::debug_switch::plan(request_json, env, current_json, now, actor)
}

/// What the proxy does with the stored debug-switch record now: JSON `{"state", "locked", "settings"?, "until"?}`.
#[pyfunction]
#[pyo3(signature = (stored_json, env, now))]
pub fn debug_switch_resolve(stored_json: Option<&str>, env: Option<&str>, now: f64) -> String {
    cc_safety::debug_switch::resolve(stored_json, env, now)
}

/// The constants the console shows: `{"key", "confirm", "minutes", "default_minutes", "min_timeout_s", "max_timeout_s", "max_paused"}`.
#[pyfunction]
pub fn debug_switch_limits() -> String {
    use cc_safety::debug_switch as d;
    serde_json::json!({"key": d::KEY, "confirm": d::CONFIRM, "minutes": d::MINUTES, "default_minutes": d::DEFAULT_MINUTES,
        "min_timeout_s": d::MIN_TIMEOUT_S, "max_timeout_s": d::MAX_TIMEOUT_S, "max_paused": d::MAX_PAUSED}).to_string()
}

/// The settings story (cc_safety::settings_story): JSON `{"chapters": [{"id", "title", "intro", "collapsed", "items": [{"ref", "plain", "why", "essential", "option_labels"}]}]}`.
#[pyfunction]
pub fn settings_story_json() -> String {
    let chapters: Vec<serde_json::Value> = cc_safety::settings_story::chapters().iter().map(|c| serde_json::json!({
        "id": c.id, "title": c.title, "intro": c.intro, "collapsed": c.collapsed,
        "items": c.items.iter().map(|i| {
            let labels: serde_json::Map<String, serde_json::Value> = i.r#ref.strip_prefix("setting:")
                .map(|n| cc_safety::settings_story::option_labels(n).iter().map(|(v, l)| (v.to_string(), serde_json::Value::from(*l))).collect())
                .unwrap_or_default();
            serde_json::json!({"ref": i.r#ref, "plain": i.plain, "why": i.why, "essential": i.essential, "option_labels": labels})
        }).collect::<Vec<_>>(),
    })).collect();
    serde_json::json!({"chapters": chapters}).to_string()
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(settings_story_json, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_defs, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_validate, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_validate_env, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_display, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_seal, m)?)?;
    m.add_function(wrap_pyfunction!(instance_setting_open, m)?)?;
    m.add_function(wrap_pyfunction!(debug_switch_plan, m)?)?;
    m.add_function(wrap_pyfunction!(debug_switch_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(debug_switch_limits, m)?)?;
    Ok(())
}
