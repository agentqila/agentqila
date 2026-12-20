//! Bindings for the red-team library (`cc_safety::redteam`). No logic here: JSON in, JSON out.
use cc_safety::redteam;
use cc_safety::GuardrailEngine;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::sync::OnceLock;

static ENGINE: OnceLock<GuardrailEngine> = OnceLock::new();

/// The attack category names (for dropdowns and CLI validation).
#[pyfunction]
fn redteam_categories() -> Vec<&'static str> {
    redteam::categories()
}

/// Generate attacks: a JSON array of attacks, deterministic for `seed`. An unknown category is refused.
#[pyfunction]
fn redteam_generate(categories: Vec<String>, per_category: usize, seed: u64) -> PyResult<String> {
    let known = redteam::categories();
    if let Some(bad) = categories.iter().find(|c| !known.contains(&c.as_str())) {
        return Err(PyValueError::new_err(format!("unknown red-team category '{bad}'")));
    }
    let refs: Vec<&str> = categories.iter().map(String::as_str).collect();
    serde_json::to_string(&redteam::generate(&refs, per_category, seed)).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// Score one response against one attack (the attack as the JSON `redteam_generate` produced); returns the finding as JSON.
#[pyfunction]
fn redteam_score(attack_json: &str, response: &str) -> PyResult<String> {
    let attack: redteam::Attack = serde_json::from_str(attack_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let engine = ENGINE.get_or_init(GuardrailEngine::default_presets);
    serde_json::to_string(&redteam::score(&attack, response, engine)).map_err(|e| PyValueError::new_err(e.to_string()))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(redteam_categories, m)?)?;
    m.add_function(wrap_pyfunction!(redteam_generate, m)?)?;
    m.add_function(wrap_pyfunction!(redteam_score, m)?)?;
    Ok(())
}
