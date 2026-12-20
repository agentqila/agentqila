//! Bindings for the request vault (tokenize on the way out, restore on the way back) and content moderation.
//! No logic here: everything is `cc_safety::restore` and `cc_safety::moderation`.
use cc_safety::moderation::{Category, Moderator, ReplyModerator, Tally};
use cc_safety::restore::{Restorer, StreamRestorer, DEFAULT_VAULT_TYPES};
use cc_safety::RequestVault;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use std::sync::OnceLock;

static LEXICON: OnceLock<Moderator> = OnceLock::new();

pub(crate) fn moderator() -> &'static Moderator {
    LEXICON.get().unwrap_or_else(|| Moderator::builtin())
}

fn parse_categories(names: Vec<String>) -> PyResult<Vec<Category>> {
    names
        .iter()
        .map(|n| Category::parse(n).ok_or_else(|| PyValueError::new_err(format!("unknown moderation category '{n}'"))))
        .collect()
}

/// The vault of one request (`cc_safety::restore::RequestVault`).
#[pyclass(name = "RequestVault", module = "context_compiler._core")]
pub struct PyRequestVault {
    inner: RequestVault,
    /// (minted when built, json, restorer): rebuilt only when new tokens were minted.
    cache: Vec<(usize, bool, Restorer)>,
}

impl PyRequestVault {
    pub(crate) fn restorer(&mut self, json: bool) -> PyResult<&Restorer> {
        let n = self.inner.minted();
        self.cache.retain(|(m, j, _)| *m == n || *j != json);
        if !self.cache.iter().any(|(_, j, _)| *j == json) {
            let r = self.inner.restorer(json).map_err(PyRuntimeError::new_err)?;
            self.cache.push((n, json, r));
        }
        Ok(&self.cache.iter().find(|(_, j, _)| *j == json).expect("just built").2)
    }
}

#[pymethods]
impl PyRequestVault {
    /// `key`: 64 hex characters. `types`: PII types to tokenize (default `DEFAULT_VAULT_TYPES`).
    #[new]
    #[pyo3(signature = (key, types=None))]
    fn new(key: &str, types: Option<Vec<String>>) -> PyResult<Self> {
        let k = crate::parse_vault_key(Some(key))?;
        let types: Vec<String> = types.unwrap_or_else(|| DEFAULT_VAULT_TYPES.iter().map(|t| t.to_string()).collect());
        let refs: Vec<&str> = types.iter().map(String::as_str).collect();
        Ok(PyRequestVault { inner: RequestVault::new(k, &refs), cache: Vec::new() })
    }

    /// `text` with its PII replaced by format-preserving tokens.
    fn tokenize(&mut self, text: &str) -> String {
        self.inner.tokenize(&crate::SCANNER, text)
    }

    /// Distinct tokens minted so far.
    pub(crate) fn minted(&self) -> usize {
        self.inner.minted()
    }

    /// `(text, restored, unresolved)` for plain text.
    fn restore(&mut self, text: &str) -> PyResult<(String, usize, usize)> {
        let (out, st) = self.restorer(false)?.restore(text);
        Ok((out, st.restored, st.unresolved))
    }

    /// `(json_text, restored, unresolved)` for raw JSON text (values inserted JSON-escaped).
    fn restore_json(&mut self, json_text: &str) -> PyResult<(String, usize, usize)> {
        let (out, st) = self.restorer(true)?.restore(json_text);
        Ok((out, st.restored, st.unresolved))
    }

    /// A streaming restorer for one content block (`json`: a tool_use input's partial JSON).
    #[pyo3(signature = (json=false))]
    fn stream(&mut self, json: bool) -> PyResult<PyStreamRestorer> {
        // Same cached regex as restore(): cloning a Restorer shares the compiled regex.
        let r = self.restorer(json)?.clone();
        Ok(PyStreamRestorer { inner: r.stream() })
    }
}

/// `cc_safety::restore::StreamRestorer`.
#[pyclass(name = "StreamRestorer", module = "context_compiler._core")]
pub struct PyStreamRestorer {
    inner: StreamRestorer,
}

#[pymethods]
impl PyStreamRestorer {
    /// Adds a chunk; returns the text ready to send.
    fn push(&mut self, chunk: &str) -> String {
        self.inner.push(chunk)
    }
    /// Everything still held, restored.
    fn finish(&mut self) -> String {
        self.inner.finish()
    }
    /// The raw text still held back, unrestored (for the caller's pass-through fallback).
    fn held(&self) -> String {
        self.inner.held().to_string()
    }
    /// `(restored, unresolved)` so far.
    fn stats(&self) -> (usize, usize) {
        let s = self.inner.stats();
        (s.restored, s.unresolved)
    }
}

/// Hit counts of one request (`cc_safety::moderation::Tally`).
#[pyclass(name = "ModerationTally", module = "context_compiler._core")]
#[derive(Default)]
pub struct PyModerationTally {
    inner: Tally,
}

#[pymethods]
impl PyModerationTally {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    /// Scans `text`; `new`: the conversation had not sent it before; `typed`: the user typed it (false for tool
    /// content, whose blocking matches are redacted instead).
    #[pyo3(signature = (text, new, typed=true))]
    fn add(&mut self, text: &str, new: bool, typed: bool) {
        self.inner.add_from(moderator(), text, new, typed);
    }
    /// `{"<category>": {"new", "all", "typed", "typed_new", "severity"}}`.
    fn report_json(&self) -> String {
        self.inner.report_json()
    }
    /// True when nothing was found.
    fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }
}

/// `cc_safety::moderation::ReplyModerator` for one streamed text block.
#[pyclass(name = "ReplyModerator", module = "context_compiler._core")]
pub struct PyReplyModerator {
    pub(crate) inner: ReplyModerator,
}

#[pymethods]
impl PyReplyModerator {
    #[new]
    fn new(redact: Vec<String>, block: Vec<String>) -> PyResult<Self> {
        Ok(PyReplyModerator { inner: ReplyModerator::new(parse_categories(redact)?, parse_categories(block)?) })
    }
    /// `(release, carry, blocked_category)`; see `ReplyModerator::check`. `behind`: the unredacted text released
    /// just before `release` (at least `MAX_HIT_BYTES` of it, when there is that much).
    #[pyo3(signature = (release, lookahead, behind=""))]
    fn check(&mut self, release: &str, lookahead: &str, behind: &str) -> (String, String, Option<String>) {
        let c = self.inner.check(moderator(), release, lookahead, behind);
        (c.release, c.carry, c.blocked.map(|b| b.as_str().to_string()))
    }
    /// The block's counts as a report (all hits are new in a reply).
    fn report_json(&self) -> String {
        self.inner.tally().report_json()
    }
}

/// `(text, restored, unresolved)`: `text` with the tokens of `pairs` (`[(token, value)]`) restored.
#[pyfunction]
pub fn restore_text(text: &str, pairs: Vec<(String, String)>) -> PyResult<(String, usize, usize)> {
    let map = pairs.into_iter().collect();
    let (out, st) = Restorer::new(&map, false).map_err(PyRuntimeError::new_err)?.restore(text);
    Ok((out, st.restored, st.unresolved))
}

/// `(text, replaced)`: the hits of `categories` in `text` replaced by `[moderated: <category>]`.
#[pyfunction]
pub fn moderation_redact(text: &str, categories: Vec<String>) -> PyResult<(String, usize)> {
    Ok(moderator().redact(text, &parse_categories(categories)?))
}

/// The narrow fail-closed path: `(category, message)` when a `ModerationTally` report shows a floor match
/// (`sexual_minors`), whether or not the rule engine could decide; None otherwise. Needs no engine.
#[pyfunction]
pub fn moderation_floor_block(report_json: &str) -> Option<(String, String)> {
    cc_rules::moderation::floor_fallback(report_json)
}

/// `(entries, bytes)` of the moderation verdict cache (resent history is not scanned twice).
#[pyfunction]
pub fn moderation_cache_stats() -> (usize, usize) {
    moderator().cache_stats()
}

/// `[(category, severity)]` in report order.
#[pyfunction]
pub fn moderation_categories() -> Vec<(String, String)> {
    Category::ALL.iter().map(|c| (c.as_str().to_string(), c.severity().as_str().to_string())).collect()
}

/// Adds a lexicon file's entries to the built-in lexicon, once per process (before the first scan).
#[pyfunction]
pub fn moderation_load_lexicon(text: &str) -> PyResult<()> {
    let m = Moderator::with_lexicon(text).map_err(PyValueError::new_err)?;
    LEXICON.set(m).map_err(|_| PyRuntimeError::new_err("a moderation lexicon is already loaded"))
}

/// Registers the classes and functions.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyRequestVault>()?;
    m.add_class::<PyStreamRestorer>()?;
    m.add_class::<PyModerationTally>()?;
    m.add_class::<PyReplyModerator>()?;
    m.add_function(wrap_pyfunction!(restore_text, m)?)?;
    m.add_function(wrap_pyfunction!(moderation_redact, m)?)?;
    m.add_function(wrap_pyfunction!(moderation_categories, m)?)?;
    m.add_function(wrap_pyfunction!(moderation_floor_block, m)?)?;
    m.add_function(wrap_pyfunction!(moderation_cache_stats, m)?)?;
    m.add_function(wrap_pyfunction!(moderation_load_lexicon, m)?)?;
    Ok(())
}
