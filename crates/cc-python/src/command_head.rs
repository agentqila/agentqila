//! Binding for `cc_safety::command_head`: the allow-listed command heads of a shell tool call. No logic here.
use cc_safety::command_head as ch;
use pyo3::prelude::*;

/// The allow-listed command heads (at most three, in order; executable plus subcommand, never an argument) of a
/// tool call. Empty for a non-shell tool, a shell wrapper, unreadable input or when nothing is allow-listed.
#[pyfunction]
pub fn tool_command_heads(tool_name: &str, input_json: &str) -> Vec<String> {
    ch::command_heads(tool_name, input_json)
}

/// The full command of a shell tool call with credential values replaced one-way (`cc_safety::command_head::
/// command_text`), or None for a non-shell tool or unreadable input. For the opt-in full-command capture only.
#[pyfunction]
pub fn tool_command_text(tool_name: &str, input_json: &str) -> Option<String> {
    ch::command_text(tool_name, input_json)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(tool_command_heads, m)?)?;
    m.add_function(wrap_pyfunction!(tool_command_text, m)?)?;
    Ok(())
}
