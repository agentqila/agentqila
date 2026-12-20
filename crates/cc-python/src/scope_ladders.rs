//! Binding for `cc_policy::scope_ladders`: scope ladder resolution, alert channel routing and department budget
//! figures. No logic here.
use pyo3::prelude::*;

/// One scope-ladder operation by name (`cc_policy::scope_ladders::op_json`).
#[pyfunction]
pub fn scope_ladder_json(input_json: &str) -> String {
    cc_policy::scope_ladders::op_json(input_json)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(scope_ladder_json, m)?)?;
    Ok(())
}
