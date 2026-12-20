//! Python binding of the client profile table (`cc_policy::clients`): glue only. Validation, the merge, resolution,
//! narrowing and the audit are Rust; these functions carry JSON text.
use cc_policy::clients::{self, Audit, Ceiling, Issue, Reach, RequestInfo, Table};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::Value;

fn refuse_file(code: &'static str) -> Audit {
    let t = clients::active();
    Audit { ok: false, profiles: t.len(), added: vec![], overridden: vec![], default_overridden: false, issues: vec![Issue { code, client: None, field: None }], digest: t.digest() }
}

fn read_file(path: &str) -> Result<String, Audit> {
    let meta = std::fs::metadata(path).map_err(|_| refuse_file("file_unreadable"))?;
    if meta.len() as usize > clients::MAX_FILE_BYTES {
        return Err(refuse_file("file_too_large"));
    }
    std::fs::read_to_string(path).map_err(|_| refuse_file("file_unreadable"))
}

fn reach(v: &Value) -> Result<Reach, String> {
    match v.as_str() {
        Some("none") => Ok(Reach::None),
        Some("listed") => Ok(Reach::Listed),
        Some("all") => Ok(Reach::All),
        _ => Err("bad_ceiling".to_string()),
    }
}

fn ceiling(text: &str) -> Result<Ceiling, String> {
    let v: Value = serde_json::from_str(text).map_err(|_| "bad_ceiling".to_string())?;
    let flag = |k: &str| v.get(k).and_then(Value::as_bool).ok_or_else(|| "bad_ceiling".to_string());
    Ok(Ceiling {
        allow_content_storage: flag("allow_content_storage")?,
        allow_prompt_scoring: flag("allow_prompt_scoring")?,
        allow_mcp: flag("allow_mcp")?,
        max_reach: reach(&v["max_reach"])?,
        max_depth: v.get("max_depth").and_then(Value::as_u64).filter(|d| *d <= 255).ok_or_else(|| "bad_ceiling".to_string())? as u8,
    })
}

/// Validates an operator file against the built-in table without changing the table in force. Audit JSON.
#[pyfunction]
pub fn clients_check(py: Python<'_>, text: &str) -> String {
    py.detach(|| match Table::builtin().with_operator(text) {
        Ok((_, a)) | Err(a) => a.to_json(),
    })
}

/// Offers an operator file (JSON or YAML text); an accepted one becomes the table in force. Audit JSON.
#[pyfunction]
pub fn clients_load(py: Python<'_>, text: &str) -> String {
    py.detach(|| clients::load(text).to_json())
}

/// [`clients_load`] from a file path.
#[pyfunction]
pub fn clients_load_file(py: Python<'_>, path: &str) -> String {
    py.detach(|| match read_file(path) {
        Ok(t) => clients::load(&t).to_json(),
        Err(a) => a.to_json(),
    })
}

/// The table in force as JSON, with its `digest`.
#[pyfunction]
pub fn clients_effective() -> String {
    clients::active().to_json().to_string()
}

/// The closed value lists of the enumerated profile fields (`clients::field_options`), JSON text.
#[pyfunction]
pub fn clients_options() -> String {
    clients::field_options().to_string()
}

/// The digest of the built-in table.
#[pyfunction]
pub fn clients_builtin_digest() -> String {
    Table::builtin().digest()
}

/// Resolves a request to a profile, narrowed to `ceiling_json` when given. Resolved JSON.
/// Raises `ValueError(bad_ceiling)`.
#[pyfunction]
#[pyo3(signature = (route, user_agent, explicit_client=None, ceiling_json=None))]
pub fn clients_resolve(py: Python<'_>, route: &str, user_agent: &str, explicit_client: Option<&str>, ceiling_json: Option<&str>) -> PyResult<String> {
    let c = match ceiling_json {
        Some(t) => Some(ceiling(t).map_err(PyValueError::new_err)?),
        None => None,
    };
    py.detach(|| {
        let mut r = clients::active().resolve(&RequestInfo { route, user_agent, explicit_client });
        if let Some(c) = &c {
            r.profile = clients::narrow(&r.profile, c);
        }
        // the profile's protection level (after any ceiling narrowing), so the proxy reads it without interpreting fields
        let mut v = serde_json::to_value(&r).map_err(|_| "serialize_failed".to_string())?;
        v["protection_levels"] = serde_json::to_value(r.profile.protection_levels()).map_err(|_| "serialize_failed".to_string())?;
        // decision W20: the unknown-items policy in force (profile, else built-in default; the kill switch wins)
        v["unknown_items"] = serde_json::json!(r.profile.unknown_items_effective());
        serde_json::to_string(&v).map_err(|_| "serialize_failed".to_string())
    })
    .map_err(PyValueError::new_err)
}

/// Back to the built-in table (tests).
#[pyfunction]
pub fn clients_reset() {
    clients::reset();
}

/// Adds the functions to the module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(clients_check, m)?)?;
    m.add_function(wrap_pyfunction!(clients_load, m)?)?;
    m.add_function(wrap_pyfunction!(clients_load_file, m)?)?;
    m.add_function(wrap_pyfunction!(clients_effective, m)?)?;
    m.add_function(wrap_pyfunction!(clients_builtin_digest, m)?)?;
    m.add_function(wrap_pyfunction!(clients_options, m)?)?;
    m.add_function(wrap_pyfunction!(clients_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(clients_reset, m)?)?;
    m.add_function(wrap_pyfunction!(clients_capability, m)?)?;
    Ok(())
}

#[pyfunction]
pub fn clients_capability(payload: &str) -> PyResult<String> {
    if payload.len()>65536 { return Err(PyValueError::new_err("capability_payload_limit")); }
    let value=serde_json::from_str(payload).map_err(|_|PyValueError::new_err("invalid_capability_context"))?;
    Ok(clients::active().capability(&value).to_string())
}
