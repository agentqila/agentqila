//! Python binding for governed telemetry (cc-telemetry): glue only. Attribute sets and records cross as dicts;
//! request bodies are read in place through the rules binding's `PyNode` (no JSON copy on the request thread).
//! The raw HMAC is never exposed: pseudonyms come only from a guard (`TelemetryGuard.pseudonym`, `filter`).
//!
//! Fail open: every entry point runs under `catch_unwind`. pyo3 would turn a Rust panic into `PanicException`, a
//! `BaseException` that passes `except Exception` and kills the worker thread calling the export. Here a panic
//! gives a safe default instead: empty records carrying a counted `cc.otel.dropped{cc.reason="panic"}`, an empty
//! dict (counted), `False`, `None` or `"other"`. Constructors and catalog renderers, which have no safe default,
//! raise `RuntimeError` (an `Exception`). The classifier, tracker and allow-rule policy (Task 6) are bound the same
//! way: a panic gives an empty classification, `"other"`, `""`, `None`, `(None, None)` or `False`, each counted in
//! `telemetry_binding_panics`.

// pyo3 0.22's #[pyfunction]/#[pymethods] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use crate::rules::{to_py, PyNode};
use crate::runs::to_value;
use cc_telemetry::catalog::{Catalog, Facts};
use cc_telemetry::classify::{classify, client_version, command_class, default_patterns, Classification};
use cc_telemetry::guard::{bounded_tool, conforms, model_name, ExportGuard, Scope};
use cc_telemetry::rules::{self, Epoch, Floor, Profile};
use cc_telemetry::records::{build_firings_for, build_request_for, panicked, RecordScope, Records, RequestFacts};
use cc_telemetry::tracker::DecisionTracker;
use cc_telemetry::{datasheet, safety};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use crate::ToPyAny;
use pyo3::types::{PyBytes, PyDict, PyList};
use serde_json::{Map, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

/// Token for `TelemetryGuard._arm_test_panic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-telemetry: panic on the next guard call (tests only)";

/// Token for `_telemetry_arm_classify_panic` (tests only).
const CLASSIFY_PANIC_TOKEN: &str = "cc-telemetry: panic on the next classify call (tests only)";

/// Armed by `_telemetry_arm_classify_panic`: the next `telemetry_classify` panics inside its shield.
static CLASSIFY_TEST_PANIC: AtomicBool = AtomicBool::new(false);

/// Panics caught in the classifier / tracker / policy entry points (no guard to count them against).
static BINDING_PANICS: AtomicU64 = AtomicU64::new(0);

/// `f()`, or `fallback()` when it panics.
fn shield<T>(f: impl FnOnce() -> T, fallback: impl FnOnce() -> T) -> T {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| fallback())
}

/// `f()`, or `fallback()` when it panics, counted in [`BINDING_PANICS`].
fn shield_counted<T>(f: impl FnOnce() -> T, fallback: impl FnOnce() -> T) -> T {
    shield(f, || {
        BINDING_PANICS.fetch_add(1, Ordering::Relaxed);
        fallback()
    })
}

/// `f()`, or a RuntimeError when it panics (calls with no safe default).
fn shield_err<T>(f: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| Err(PyRuntimeError::new_err("cc-telemetry panic")))
}

fn facts(json: &str) -> PyResult<Facts> {
    // The serde message can quote the input; only the position is reported (Node reports nothing more).
    serde_json::from_str(json).map_err(|e| PyValueError::new_err(format!("invalid telemetry facts (line {}, column {})", e.line(), e.column())))
}

fn map_of(o: &Bound<'_, PyAny>) -> Map<String, Value> {
    match to_value(o, 0) {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

fn json_py<T: serde::Serialize>(py: Python<'_>, v: &T) -> PyResult<Py<PyAny>> {
    let v = serde_json::to_value(v).map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(to_py(py, &v))
}

/// `ExportGuard` over the catalog built from `facts_json` (`{"components": [...], "actions": [...]}`).
#[pyclass(name = "TelemetryGuard", module = "context_compiler._core", frozen)]
pub struct PyTelemetryGuard {
    inner: ExportGuard,
    test_panic: AtomicBool,
}

impl PyTelemetryGuard {
    /// An armed test hook panics here, inside the guard's lock (callers run it inside their shield).
    fn maybe_test_panic(&self) {
        if self.test_panic.swap(false, Ordering::SeqCst) {
            self.inner.debug_panic_in_lock();
        }
    }

    /// Records built by `f`, or (on a panic) empty records with the panic counted against `signal`.
    fn records(&self, py: Python<'_>, signal: &str, f: impl FnOnce() -> Records) -> PyResult<Py<PyAny>> {
        let r = shield(
            || {
                self.maybe_test_panic();
                f()
            },
            || shield(|| panicked(&self.inner, signal), Records::default),
        );
        json_py(py, &r)
    }
}

#[pymethods]
impl PyTelemetryGuard {
    #[new]
    #[pyo3(signature = (facts_json, level="info", key=None))]
    fn new(facts_json: &str, level: &str, key: Option<&Bound<'_, PyBytes>>) -> PyResult<Self> {
        shield_err(|| {
            let cat = Catalog::new(&facts(facts_json)?);
            Ok(PyTelemetryGuard {
                inner: ExportGuard::new(cat, level, key.map(|k| k.as_bytes().to_vec())),
                test_panic: AtomicBool::new(false),
            })
        })
    }
    /// Tests only: the next `filter` / `build_request` / `build_firings` call panics inside the guard's lock.
    /// Needs the exact token, so nothing arms it by accident.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }
    #[getter]
    fn level(&self) -> &'static str {
        self.inner.level()
    }
    #[getter]
    fn pseudonyms_enabled(&self) -> bool {
        self.inner.pseudonyms_enabled()
    }
    #[getter]
    fn dropped_total(&self) -> u64 {
        self.inner.dropped_total()
    }
    fn allows_level(&self, level: &str) -> bool {
        shield(|| self.inner.allows_level(level), || false)
    }
    /// The attributes of `attrs` (a dict) that may leave on `signal`, as a new dict (empty on a panic, counted).
    fn filter(&self, py: Python<'_>, signal: &str, attrs: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
        let out = shield(
            || {
                self.maybe_test_panic();
                self.inner.filter(signal, &map_of(attrs))
            },
            || {
                shield(|| self.inner.count_panic(signal), || ());
                Map::new()
            },
        );
        json_py(py, &out)
    }
    /// [`filter`](Self::filter) under the profile of `workspace`, narrowed for `client` and `user` (tighten only).
    /// A workspace without a profile gets exactly `filter`. Same panic shield as `filter`.
    #[pyo3(signature = (signal, attrs, workspace, client=None, user=None, at_ms=0))]
    fn filter_for(&self, py: Python<'_>, signal: &str, attrs: &Bound<'_, PyAny>, workspace: &str, client: Option<&str>,
                  user: Option<&str>, at_ms: u64) -> PyResult<Py<PyAny>> {
        let out = shield(
            || {
                self.maybe_test_panic();
                self.inner.filter_for(signal, &map_of(attrs), &Scope { workspace, client, user, at_ms })
            },
            || {
                shield(|| self.inner.count_panic(signal), || ());
                Map::new()
            },
        );
        json_py(py, &out)
    }
    /// Installs `profile_json` for `workspace` under the installation floor `floor_json`
    /// (`{"level", "works_council", "disabled"}`). Returns the JSON list of `{field, code}` errors; `"[]"` when
    /// installed. An invalid profile leaves the previous one in place. A panic is reported as an error.
    fn set_profile(&self, workspace: &str, profile_json: &str, floor_json: &str) -> String {
        shield(
            || match (parse_profile(profile_json), serde_json::from_str::<Floor>(floor_json)) {
                (Ok(p), Ok(f)) => match self.inner.set_profile_with_floor(workspace, p, &f) {
                    Ok(()) => "[]".to_string(),
                    Err(e) => errors_json(&e),
                },
                (Err(e), _) => e,
                (_, Err(_)) => err_json("invalid_floor"),
            },
            || err_json("panic"),
        )
    }
    /// Removes the profile installed for `workspace` (it then gets the installation floor only).
    fn clear_profile(&self, workspace: &str) {
        shield(|| self.inner.clear_profile(workspace), || ());
    }
    /// The 16-hex pseudonym a pseudonymized field of `value` is exported as; None without a 32-byte key. The raw
    /// HMAC is not exposed: every pseudonym comes from a guard, which enforces the key length.
    fn pseudonym(&self, value: &str) -> Option<String> {
        shield(|| self.inner.pseudonym(value), || None)
    }
    /// `[(signal, field, reason, count)]` dropped since the last call.
    fn take_dropped(&self) -> Vec<(String, String, String, u64)> {
        shield(|| self.inner.take_dropped(), Vec::new)
    }
    /// True when `value` is something the guard could have exported for the field.
    fn conforms(&self, signal: &str, name: &str, value: &Bound<'_, PyAny>) -> bool {
        shield(
            || self.inner.catalog.field(signal, name).is_some_and(|f| conforms(&self.inner.catalog, f, &to_value(value, 0))),
            || false,
        )
    }
    /// Records (`{"spans", "metrics", "logs"}`) of one finished request; `facts` is a RequestFacts dict. A panic
    /// while reading the facts gives the same empty records with a counted `panic` drop as one while building
    /// (never a request record built from default facts).
    #[pyo3(signature = (facts, workspace=None, user=None, at_ms=0))]
    fn build_request(&self, py: Python<'_>, facts: &Bound<'_, PyAny>, workspace: Option<&str>, user: Option<&str>,
                     at_ms: u64) -> PyResult<Py<PyAny>> {
        let read = catch_unwind(AssertUnwindSafe(|| {
            self.maybe_test_panic(); // the hook fires on the facts read, the first step of a request's records
            serde_json::from_value::<RequestFacts>(to_value(facts, 0))
        }));
        let f = match read {
            // The serde message can quote a field's value: never echoed (as Node).
            Ok(r) => r.map_err(|_| PyValueError::new_err("invalid request facts"))?,
            Err(_) => return json_py(py, &shield(|| panicked(&self.inner, "span"), Records::default)),
        };
        let scope = workspace.map(|workspace| RecordScope { workspace, user, at_ms });
        self.records(py, "span", || build_request_for(&self.inner, &f, scope.as_ref()))
    }
    /// Records of a batch of guard firings (engine Outcome / Decision `firings`, as dicts).
    #[pyo3(signature = (firings, at, ids=None, workspace=None, client=None, user=None, at_ms=0))]
    fn build_firings(&self, py: Python<'_>, firings: &Bound<'_, PyAny>, at: f64, ids: Option<&Bound<'_, PyAny>>,
                     workspace: Option<&str>, client: Option<&str>, user: Option<&str>, at_ms: u64) -> PyResult<Py<PyAny>> {
        let scope = workspace.map(|workspace| RecordScope { workspace, user, at_ms });
        self.records(py, "log_attr", || {
            let fs = match to_value(firings, 0) {
                Value::Array(a) => a,
                _ => Vec::new(),
            };
            let ids = ids.map(|i| to_value(i, 0)).unwrap_or(Value::Null);
            build_firings_for(&self.inner, &fs, at, &ids, scope.as_ref(), client)
        })
    }
}

/// The catalog as JSON text.
#[pyfunction]
pub fn telemetry_catalog_json(facts_json: &str) -> PyResult<String> {
    shield_err(|| Ok(Catalog::new(&facts(facts_json)?).to_json().to_string()))
}

/// A model name as exported (`other` on a panic).
#[pyfunction]
pub fn telemetry_model_name(name: &str) -> String {
    shield(|| model_name(name), || "other".to_string())
}

/// A tool name as exported (`other` on a panic).
#[pyfunction]
pub fn telemetry_bounded_tool(name: &str) -> String {
    shield(|| bounded_tool(name), || "other".to_string())
}

/// The data sheet (`md` or `json`).
#[pyfunction]
#[pyo3(signature = (facts_json, fmt="md"))]
pub fn telemetry_datasheet(facts_json: &str, fmt: &str) -> PyResult<String> {
    shield_err(|| {
        let cat = Catalog::new(&facts(facts_json)?);
        Ok(if fmt == "json" { datasheet::render_json(&cat) } else { datasheet::render_md(&cat) })
    })
}

/// A Bash command's class (`other` on a panic).
#[pyfunction]
pub fn telemetry_command_class(command: &str) -> String {
    shield_counted(|| command_class(command), || "other".to_string())
}

/// The client version from a User-Agent (`""` on a panic).
#[pyfunction]
pub fn telemetry_client_version(user_agent: &str) -> String {
    shield_counted(|| client_version(user_agent), String::new)
}

/// The `permissions.allow` entry for (tool, class), or None (never suggested; also on a panic). The policy is
/// allowlist-only and lives in Rust (`cc_telemetry::safety::allow_entry`); hosts never extend it.
#[pyfunction]
pub fn telemetry_allow_entry(tool: &str, cls: &str) -> Option<String> {
    shield_counted(|| safety::allow_entry(tool, cls), || None)
}

/// The policy lists, for display only (`allow_entry` is the only gate): the never-suggest documentation lists
/// `{"classes", "tools", "no_prompt", "mcp_read_verbs"}` plus the allowlists `"suggestible_classes"`,
/// `"suggestible_tools"` and `"mcp_deny_words"`.
#[pyfunction]
pub fn telemetry_safety_lists(py: Python<'_>) -> PyResult<Py<PyAny>> {
    shield_err(|| {
        let d = PyDict::new(py);
        d.set_item("classes", PyList::new(py, safety::NEVER_SUGGEST_CLASSES)?)?;
        d.set_item("tools", PyList::new(py, safety::NEVER_SUGGEST_TOOLS)?)?;
        d.set_item("no_prompt", PyList::new(py, safety::NO_PROMPT_TOOLS)?)?;
        d.set_item("mcp_read_verbs", PyList::new(py, safety::MCP_READ_VERBS)?)?;
        d.set_item("suggestible_classes", PyList::new(py, safety::SUGGESTIBLE_CLASSES)?)?;
        d.set_item("suggestible_tools", PyList::new(py, safety::SUGGESTIBLE_TOOLS)?)?;
        d.set_item("mcp_deny_words", PyList::new(py, safety::MCP_DENY_WORDS)?)?;
        Ok(d.to_pyany(py))
    })
}

/// Classifies the tool results of `body`'s newest user turn, reading the dicts in place. Returns
/// `{"decisions": [...], "unclassified_errors", "interrupted", "unclassified": [(tool, text)]}`; the empty
/// classification on a panic (counted in `telemetry_binding_panics`).
#[pyfunction]
#[pyo3(signature = (body, client="claude_code", version="", keep_unclassified=false))]
pub fn telemetry_classify(py: Python<'_>, body: &Bound<'_, PyAny>, client: &str, version: &str,
                          keep_unclassified: bool) -> PyResult<Py<PyAny>> {
    let c = shield_counted(
        || {
            if CLASSIFY_TEST_PANIC.swap(false, Ordering::SeqCst) {
                panic!("cc-telemetry: test panic in classify");
            }
            classify(&PyNode(body.clone()), client, version, default_patterns(), keep_unclassified)
        },
        Classification::default,
    );
    json_py(py, &c)
}

/// Tests only: the next `telemetry_classify` call panics inside its shield. Needs the exact token.
#[pyfunction]
pub fn _telemetry_arm_classify_panic(token: &str) -> PyResult<()> {
    if token != CLASSIFY_PANIC_TOKEN {
        return Err(PyValueError::new_err("not a test"));
    }
    CLASSIFY_TEST_PANIC.store(true, Ordering::SeqCst);
    Ok(())
}

/// Panics caught so far in the classifier, tracker and policy entry points.
#[pyfunction]
pub fn telemetry_binding_panics() -> u64 {
    BINDING_PANICS.load(Ordering::Relaxed)
}

/// Per-conversation gap and dedupe state (bounded LRU, thread-safe). A panic gives `(None, None)` / `False`.
#[pyclass(name = "DecisionTracker", module = "context_compiler._core", frozen)]
pub struct PyDecisionTracker {
    inner: DecisionTracker,
}

#[pymethods]
impl PyDecisionTracker {
    #[new]
    #[pyo3(signature = (max_conversations=4096, max_ids=256))]
    fn new(max_conversations: usize, max_ids: usize) -> PyResult<Self> {
        shield_err(|| Ok(PyDecisionTracker { inner: DecisionTracker::new(max_conversations, max_ids) }))
    }
    /// A tool-using response of `conv` ended at `at` (epoch s); `request_id` proposed the calls answered next.
    fn response_done(&self, conv: &str, request_id: &str, at: f64) {
        shield_counted(|| self.inner.response_done(conv, request_id, at), || ())
    }
    /// (gap ms, previous request id) from the conversation's previous tool-using response end to `arrival`.
    fn lookup(&self, conv: &str, arrival: f64) -> (Option<i64>, Option<String>) {
        shield_counted(|| self.inner.lookup(conv, arrival), || (None, None))
    }
    /// True when `tool_use_id` was already classified in `conv`; otherwise remembers it and returns False.
    fn seen(&self, conv: &str, tool_use_id: &str) -> bool {
        shield_counted(|| self.inner.seen(conv, tool_use_id), || false)
    }
}

/// Fixed key of previews: illustrative pseudonyms, never the installation's.
const PREVIEW_KEY: [u8; 32] = [0x50; 32];

fn err_json(code: &str) -> String {
    serde_json::json!([{ "field": Value::Null, "code": code }]).to_string()
}

fn errors_json(e: &[rules::RuleError]) -> String {
    Value::Array(e.iter().map(|e| serde_json::json!({ "field": e.field, "code": e.code })).collect()).to_string()
}

/// The profile of `json`; the error is a ready `{field, code}` list. Never echoes the input (it could hold a key).
fn parse_profile(json: &str) -> Result<Profile, String> {
    serde_json::from_str(json).map_err(|_| err_json("invalid_profile"))
}

/// The UI option lists (allowed actions per field, presets, epochs, ...) as JSON text.
#[pyfunction]
pub fn telemetry_rules_options(facts_json: &str) -> PyResult<String> {
    shield_err(|| Ok(rules::options(&Catalog::new(&facts(facts_json)?)).to_string()))
}

/// The built-in preset `name` (`standard`, `pseudonymised`, `strict`) as profile JSON text, or None when unknown.
#[pyfunction]
pub fn telemetry_rules_preset(name: &str, facts_json: &str) -> PyResult<Option<String>> {
    shield_err(|| {
        let cat = Catalog::new(&facts(facts_json)?);
        Ok(rules::preset(name, &cat).and_then(|p| serde_json::to_string(&p).ok()))
    })
}

/// The `{field, code}` errors of a profile as JSON text (`"[]"` when valid). Never echoes the profile.
#[pyfunction]
pub fn telemetry_rules_validate(profile_json: &str, facts_json: &str) -> PyResult<String> {
    shield_err(|| {
        let cat = Catalog::new(&facts(facts_json)?);
        Ok(match parse_profile(profile_json) {
            Err(e) => e,
            Ok(p) => match rules::validate(&p, &cat) {
                Ok(()) => "[]".to_string(),
                Err(e) => errors_json(&e),
            },
        })
    })
}

/// What would leave for a synthetic record, by the same guard: `sample_json` is `{"signal", "attrs", "workspace"?,
/// "client"?, "user"?, "at_ms"?, "level"?, "works_council"?, "disabled"?}`. Returns JSON text
/// `{"exported": {...}, "dropped": [[signal, field, reason, count], ...]}`, or `{"errors": [...]}` for an invalid
/// profile. Pseudonyms use a fixed preview key, never the installation's.
#[pyfunction]
pub fn telemetry_rules_preview(profile_json: &str, sample_json: &str, facts_json: &str) -> PyResult<String> {
    shield_err(|| {
        let sample: Value = serde_json::from_str(sample_json).map_err(|_| PyValueError::new_err("invalid preview sample"))?;
        let get = |k: &str| sample.get(k).and_then(|v| v.as_str());
        let level = get("level").unwrap_or("info");
        let ws = get("workspace").unwrap_or("preview");
        let g = ExportGuard::new(Catalog::new(&facts(facts_json)?), level, Some(PREVIEW_KEY.to_vec()));
        let floor = Floor {
            level: g.level().to_string(),
            works_council: sample.get("works_council").and_then(|v| v.as_bool()).unwrap_or(false),
            disabled: sample.get("disabled").and_then(|v| v.as_bool()).unwrap_or(false),
        };
        let p = match parse_profile(profile_json) {
            Ok(p) => p,
            Err(e) => return Ok(format!("{{\"errors\":{e}}}")),
        };
        if let Err(e) = g.set_profile_with_floor(ws, p, &floor) {
            return Ok(format!("{{\"errors\":{}}}", errors_json(&e)));
        }
        let attrs = match sample.get("attrs") {
            Some(Value::Object(m)) => m.clone(),
            _ => Map::new(),
        };
        let scope = Scope {
            workspace: ws,
            client: get("client"),
            user: get("user"),
            at_ms: sample.get("at_ms").and_then(|v| v.as_u64()).unwrap_or(0),
        };
        let out = g.filter_for(get("signal").unwrap_or("span"), &attrs, &scope);
        let dropped: Vec<Value> = g.take_dropped().into_iter().map(|(a, b, c, n)| serde_json::json!([a, b, c, n])).collect();
        Ok(serde_json::json!({ "exported": out, "dropped": dropped }).to_string())
    })
}

/// The 16-hex pseudonym of `value` for `workspace` at `at_ms` under `epoch` (`none|daily|weekly|monthly|quarterly`)
/// and the installation key `install_key` (32 bytes). ValueError on a bad epoch or key length.
#[pyfunction]
pub fn telemetry_pseudonymize(workspace: &str, epoch: &str, at_ms: u64, value: &str, install_key: &Bound<'_, PyBytes>) -> PyResult<String> {
    shield_err(|| {
        let e: Epoch = serde_json::from_value(Value::String(epoch.to_string())).map_err(|_| PyValueError::new_err("invalid epoch"))?;
        let key: [u8; 32] = install_key.as_bytes().try_into().map_err(|_| PyValueError::new_err("install key must be 32 bytes"))?;
        Ok(cc_telemetry::keys::pseudonymize(&key, workspace, e, at_ms, value))
    })
}

/// `value` sealed to the recipient (`key_id`, X25519 `public_key` base64url): an `enc1:` token. ValueError with a
/// fixed message on any failure (never echoes the value).
#[pyfunction]
pub fn telemetry_seal(value: &str, key_id: &str, public_key: &str) -> PyResult<String> {
    catch_unwind(AssertUnwindSafe(|| {
        let r = rules::Recipient { key_id: key_id.to_string(), public_key: public_key.to_string() };
        cc_telemetry::seal::seal(value, &r).map_err(|_| PyValueError::new_err("cannot seal"))
    }))
    .unwrap_or_else(|_| Err(PyValueError::new_err("cannot seal")))
}

/// The plaintext of an `enc1:` token under the recipient secret (base64url, 32 bytes). ValueError with one fixed
/// message on any failure (bad token, bad key, wrong key, tampered); never echoes the token or the key. For the
/// offline custodian CLI and tests: the server never holds a secret.
#[pyfunction]
pub fn telemetry_seal_open(token: &str, private_key_b64: &str) -> PyResult<String> {
    catch_unwind(AssertUnwindSafe(|| {
        let sk = cc_telemetry::seal::secret_from_text(private_key_b64).map_err(|_| PyValueError::new_err("cannot open sealed token"))?;
        cc_telemetry::seal::open(token, &sk).map_err(|_| PyValueError::new_err("cannot open sealed token"))
    }))
    .unwrap_or_else(|_| Err(PyValueError::new_err("cannot open sealed token")))
}

/// A fresh recipient key pair `(private_key_b64, public_key_b64)` (custodian tooling and tests).
#[pyfunction]
pub fn telemetry_seal_keypair() -> PyResult<(String, String)> {
    use base64::Engine;
    let (sk, pk) = cc_telemetry::seal::generate_secret().map_err(|_| PyValueError::new_err("random source failed"))?;
    Ok((base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(sk), pk))
}

/// Registers the telemetry classes and functions on `_core`.
/// The canonical, content-free decision JSON of a request's steps (`cc_telemetry::decision`). ValueError on bad input.
#[pyfunction]
pub fn telemetry_decision_summary(steps_json: &str) -> PyResult<String> {
    shield_err(|| Ok(cc_telemetry::decision::decision_summary(steps_json)))?.map_err(PyValueError::new_err)
}

/// The decision-summary input of one request (`cc_telemetry::decision::decision_steps`): JSON text of the identity
/// (object or null) and of the trace steps (`[[component, action, decision, tb, ta, ms, detail?], ...]`) -> JSON
/// text of `[{component, action, detail?}]`. ValueError on bad input.
#[pyfunction]
pub fn telemetry_decision_steps(identity_json: &str, steps_json: &str) -> PyResult<String> {
    shield_err(|| Ok(cc_telemetry::decision::decision_steps(identity_json, steps_json)))?.map_err(PyValueError::new_err)
}

/// Validates a client-reported tool event body (JSON text: one record or an array of at most 50) against the
/// content-free record schema (`cc_telemetry::client_event`). Returns JSON text `{"records": [...], "errors": [...]}`
/// (normalised records: tool bounded, session id digested). ValueError for a body that is not JSON or not an object
/// or a batch within the limit.
#[pyfunction]
pub fn telemetry_client_event_validate(body_json: &str) -> PyResult<String> {
    shield_err(|| {
        let v: Value = serde_json::from_str(body_json).map_err(|_| PyValueError::new_err("body is not JSON"))?;
        cc_telemetry::client_event::validate_body(&v).map(|o| o.to_string()).map_err(PyValueError::new_err)
    })
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(telemetry_decision_summary, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_seal, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_seal_open, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_seal_keypair, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_decision_steps, m)?)?;
    m.add_class::<PyTelemetryGuard>()?;
    m.add_class::<PyDecisionTracker>()?;
    m.add_function(wrap_pyfunction!(telemetry_command_class, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_client_event_validate, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_client_version, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_allow_entry, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_safety_lists, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_classify, m)?)?;
    m.add_function(wrap_pyfunction!(_telemetry_arm_classify_panic, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_binding_panics, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_catalog_json, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_model_name, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_bounded_tool, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_datasheet, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_rules_options, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_rules_validate, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_rules_preset, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_rules_preview, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry_pseudonymize, m)?)?;
    Ok(())
}
