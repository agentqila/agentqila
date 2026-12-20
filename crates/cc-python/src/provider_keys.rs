//! Binding for `cc_safety::provider_keys`: provider families, key rules, source precedence, sealing by label. No logic here.
use cc_safety::provider_keys as pk;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

/// The families: id, label, env_var, public_host, key_hint.
#[pyfunction]
pub fn provider_key_families<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for f in pk::families() {
        let m = PyDict::new(py);
        m.set_item("id", f.id)?;
        m.set_item("label", f.label)?;
        m.set_item("env_var", f.env_var)?;
        m.set_item("public_host", f.public_host)?;
        m.set_item("key_hint", f.key_hint)?;
        out.append(m)?;
    }
    Ok(out)
}

/// `(ok, key or reason)`.
#[pyfunction]
pub fn provider_key_normalize(family: &str, raw: &str) -> (bool, String) {
    match pk::normalize_key(family, raw) {
        Ok(v) => (true, v),
        Err(e) => (false, e),
    }
}

/// The last four characters of a key, for display.
#[pyfunction]
pub fn provider_key_hint(key: &str) -> String {
    pk::hint(key)
}

/// `"row" | "stored" | "env" | "none"`.
#[pyfunction]
pub fn provider_key_pick_source(row_credential: bool, stored: bool, env: bool) -> &'static str {
    match pk::pick_source(row_credential, stored, env) {
        pk::Source::Row => "row",
        pk::Source::Stored => "stored",
        pk::Source::Env => "env",
        pk::Source::None => "none",
    }
}

/// `"auto" | "on" | "off"`: the mode a setting names (unknown or empty is `auto`).
#[pyfunction]
pub fn provider_key_parse_mode(raw: &str) -> &'static str {
    pk::parse_mode(raw).as_str()
}

/// `"row" | "stored" | "env" | "none"` under a mode (`auto`, `on`, `off`; anything else is `auto`).
#[pyfunction]
pub fn provider_key_pick_source_mode(mode: &str, row_credential: bool, stored: bool, env: bool) -> &'static str {
    match pk::pick_source_mode(pk::parse_mode(mode), row_credential, stored, env) {
        pk::Source::Row => "row",
        pk::Source::Stored => "stored",
        pk::Source::Env => "env",
        pk::Source::None => "none",
    }
}

fn key_of(key: Option<&str>) -> PyResult<Option<[u8; 32]>> {
    match key {
        Some(k) if !k.is_empty() => Ok(Some(crate::parse_vault_key(Some(k))?)),
        _ => Ok(None),
    }
}

/// The value to store, encrypted with `enc_key` (hex) and bound to the family. ValueError(reason) without a usable key.
#[pyfunction]
#[pyo3(signature = (family, value, enc_key=None))]
pub fn provider_key_seal(family: &str, value: &str, enc_key: Option<&str>) -> PyResult<String> {
    let k = key_of(enc_key).map_err(|_| pyo3::exceptions::PyValueError::new_err("encryption_key_missing"))?;
    pk::seal_secret(family, value, k.as_ref()).map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The plaintext of a stored value sealed for this family; ValueError(reason) when it cannot be opened.
#[pyfunction]
#[pyo3(signature = (family, stored, enc_key=None))]
pub fn provider_key_open(family: &str, stored: &str, enc_key: Option<&str>) -> PyResult<String> {
    let k = key_of(enc_key).map_err(|_| pyo3::exceptions::PyValueError::new_err("encryption_key_missing"))?;
    pk::open_secret(family, stored, k.as_ref()).map_err(pyo3::exceptions::PyValueError::new_err)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(provider_key_families, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_normalize, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_hint, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_pick_source, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_parse_mode, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_pick_source_mode, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_seal, m)?)?;
    m.add_function(wrap_pyfunction!(provider_key_open, m)?)?;
    Ok(())
}
