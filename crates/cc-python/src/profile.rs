//! Binding for `cc_identity::profile`: the Profile page's option lists, field validation and password rules. No logic here.
use cc_identity::profile as p;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

fn choices<'py>(py: Python<'py>, list: &[p::Choice]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for o in list {
        let m = PyDict::new(py);
        m.set_item("value", o.value)?;
        m.set_item("label", o.label)?;
        if !o.path.is_empty() {
            m.set_item("path", o.path)?;
        }
        out.append(m)?;
    }
    Ok(out)
}

/// The preference fields: `{name: {"options": [...], "default": value}}`, in display order.
#[pyfunction]
pub fn profile_options<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    for (name, options, default) in p::PREFERENCES {
        let m = PyDict::new(py);
        m.set_item("options", choices(py, options)?)?;
        m.set_item("default", *default)?;
        out.set_item(*name, m)?;
    }
    Ok(out)
}

/// `(ok, canonical value or reason)`; reason `not_editable` for an unknown field.
#[pyfunction]
pub fn profile_validate_field(name: &str, raw: &str) -> (bool, String) {
    match p::validate_field(name, raw) {
        Ok(v) => (true, v),
        Err(e) => (false, e),
    }
}

/// The new-password rules: `[{"id", "label"}]`.
#[pyfunction]
pub fn profile_password_rules<'py>(py: Python<'py>, min_len: usize) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for r in p::password_rules(min_len) {
        let m = PyDict::new(py);
        m.set_item("id", r.id)?;
        m.set_item("label", r.label)?;
        out.append(m)?;
    }
    Ok(out)
}

/// Ids of the password rules the new password breaks (empty: acceptable).
#[pyfunction]
pub fn profile_check_password(username: &str, current: &str, new: &str, min_len: usize) -> Vec<String> {
    p::check_password(username, current, new, min_len).into_iter().map(String::from).collect()
}

/// Register the profile functions.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(profile_options, m)?)?;
    m.add_function(wrap_pyfunction!(profile_validate_field, m)?)?;
    m.add_function(wrap_pyfunction!(profile_password_rules, m)?)?;
    m.add_function(wrap_pyfunction!(profile_check_password, m)?)?;
    Ok(())
}
