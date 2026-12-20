//! Python binding for C3 catalog decisions (`cc-catalog`): glue only. JSON strings cross the boundary and every
//! decision is made in Rust. The GIL is released around each call (arguments are owned Rust strings by then).
//!
//! Fail closed: a panic inside a decision returns `{"ok": false, "error": "engine_error"}`, which every caller
//! treats as a denial; building a snapshot from bad rows raises `ValueError` with the error code.
//!
//! Contract 2 (R2): `catalog_contracts()` names the contract versions the core answers; the snapshot also takes the
//! workspaces and bindings; the workspace access token functions (`token_mint`, `token_parse`, `token_check`,
//! `token_hash`) and the `FailureLimiter` are direct calls (one each per request). None of them ever returns, logs or
//! formats a token: only the token id leaves a check.
//!
//! Contract 3 (R2 slice 2): the snapshot also takes the tool registry (`tools_json`), and `ToolGate` (one per
//! request) rewrites a request's tool fields, a reply's tool calls and a stream's tool-call events
//! (`cc_catalog::ToolGate`). A panic inside a gate answers `engine_error` and poisons that gate: every later call on
//! it answers `engine_error` too (a denial), never a pass.

// pyo3 0.22's #[pymethods] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// One stateless request (`cc_catalog::api::handle`): the whole hierarchy travels with it. Used for the `mode` op,
/// the conformance cases and cold paths.
#[pyfunction]
pub fn catalog_handle(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::api::handle(&request)))
}

/// The four-argument access decision (`cc_catalog::decide::handle`): `decide`, `explain`, `effective_permissions` and
/// `actions` as JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_decide(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::decide::handle(&request)))
}

/// The derived scope of the Context catalog pages (`cc_catalog::scope_view`): which catalogs `org`, `department:<id>` or `workspace:<id>`
/// shows, from the catalog ids, the workspace bindings and the workspace-to-department rows (JSON in, JSON out). ValueError on a bad scope.
#[pyfunction]
pub fn catalog_scope(scope: &str, catalogs_json: &str, binds_json: &str, ws_dept_json: &str) -> PyResult<String> {
    cc_catalog::scope_view::scope_catalogs_json(scope, catalogs_json, binds_json, ws_dept_json).map_err(PyValueError::new_err)
}

/// One principal's effective access per node (org, department, workspace, namespace) with the source of each role,
/// and the role-to-permission matrix (`cc_catalog::effective_access::handle`). JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_effective_access(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::effective_access::handle(&request)))
}

/// Registry authorisation (`cc_catalog::registry::handle`): who may submit, approve, revoke and manage rules, the
/// two-key cross-organisation answer, and the approver candidates. JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_registry(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::registry::handle(&request)))
}

/// Capability governance rollout modes (`cc_catalog::governance::handle`, plan G1): the mode, the caller's
/// environment and the governance decision. JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_governance(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::governance::handle(&request)))
}

/// "What my agents use" (`cc_catalog::usage_registry::handle`): observed and registered names to rows, health and findings,
/// or (op `effective_policy`) one asset's read-only effective policy. JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_usage_registry(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::usage_registry::handle(&request)))
}

/// The pilot value report (`cc_catalog::report::handle`): ops `pilot` (grouped rows to the report) and `render` (md, html, json).
/// JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_report(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::report::handle(&request)))
}

/// The Context catalog page's level picker, scope, roll-up and registry-write decisions (`cc_catalog::level_view::handle`).
/// JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_level_view(py: Python<'_>, request: String) -> String {
    py.detach(move || guarded(|| cc_catalog::level_view::handle(&request)))
}

/// The policy model (`cc_catalog::policy_model::handle`): lock validation and checks, exception validation and decisions,
/// the view of stored exceptions. JSON in and out. Glue only.
#[pyfunction]
pub fn catalog_policy_model(py: Python<'_>, request: String) -> String {
    py.detach(move || {
        guarded(|| match serde_json::from_str::<serde_json::Value>(&request) {
            Ok(v) => cc_catalog::policy_model::handle(&v).to_string(),
            Err(_) => r#"{"ok":false,"error":"invalid_request"}"#.to_string(),
        })
    })
}

/// A hierarchy validated once, for one install mode and hierarchy version.
#[pyclass(name = "CatalogSnapshot", frozen)]
pub struct PyCatalogSnapshot {
    inner: Arc<cc_catalog::Snapshot>,
}

impl PyCatalogSnapshot {
    /// The shared snapshot (for other bindings that decide against it).
    pub(crate) fn snapshot(&self) -> Arc<cc_catalog::Snapshot> {
        Arc::clone(&self.inner)
    }
}

#[pymethods]
impl PyCatalogSnapshot {
    /// `CatalogSnapshot(mode, nodes_json, version, workspaces_json=None, tools_json=None,
    /// projects_json=None, assets_json=None)`; `assets_json` is `{"assets": [{"id", "namespace"}]}` (contract 5; `invalid_assets` for bad rows); `projects_json` is `{"projects": [...]}` (contract 4); `workspaces_json` is
    /// `{"workspaces": [...], "bindings": [...]}` (contract 2), `tools_json` is `{"registry": [...], "unregistered":
    /// "allow" | "withhold"}` (contract 3). ValueError with the error code for bad rows (`invalid_registry` for a
    /// bad registry: fail closed).
    #[new]
    #[allow(clippy::too_many_arguments)] // the Python constructor takes one optional JSON part per contract
    #[pyo3(signature = (mode, nodes_json, version, workspaces_json=None, tools_json=None, projects_json=None, assets_json=None, governance_json=None))]
    fn new(
        py: Python<'_>,
        mode: String,
        nodes_json: String,
        version: u64,
        workspaces_json: Option<String>,
        tools_json: Option<String>,
        projects_json: Option<String>,
        assets_json: Option<String>,
        governance_json: Option<String>,
    ) -> PyResult<Self> {
        let built = py.detach(move || {
            catch_unwind(AssertUnwindSafe(|| {
                let parts = workspaces_json.as_deref().unwrap_or("{}");
                cc_catalog::Snapshot::from_parts_v5(
                    &mode,
                    &nodes_json,
                    parts,
                    version,
                    tools_json.as_deref(),
                    projects_json.as_deref(),
                    assets_json.as_deref(),
                )
                .and_then(|s| match governance_json.as_deref() {
                    // capability governance G1: `governance_json` is `cc_catalog::governance::GovTable` JSON
                    Some(g) => s.with_governance(g),
                    None => Ok(s),
                })
            }))
            .unwrap_or(Err("engine_error"))
        });
        built
            .map(|s| PyCatalogSnapshot { inner: Arc::new(s) })
            .map_err(PyValueError::new_err)
    }

    /// Capability governance (G1) for one use governed by `assets_json` (a JSON list of asset ids; `[]` =
    /// unregistered) by the chain `subs_json` (a JSON list of principal ids, origin first) with the origin's
    /// `credential` id: `{"on", "allowed", "reason", "would_deny"}`; `on` false (allowed, nothing recorded) when the
    /// snapshot carries no governance or is `legacy`. Bad JSON answers `invalid_request` refused.
    #[pyo3(signature = (assets_json, subs_json, credential=None))]
    fn governance_decide(&self, assets_json: &str, subs_json: &str, credential: Option<&str>) -> String {
        guarded(|| {
            let Some(g) = self.inner.governance() else {
                return r#"{"on":false,"allowed":true,"reason":null,"would_deny":null}"#.to_string();
            };
            let parsed: Option<(Vec<String>, Vec<String>)> = serde_json::from_str(assets_json)
                .ok()
                .zip(serde_json::from_str(subs_json).ok());
            let Some((assets, subs)) = parsed else {
                return r#"{"on":true,"allowed":false,"reason":"invalid_request","would_deny":null}"#.to_string();
            };
            let a: Vec<&str> = assets.iter().map(String::as_str).collect();
            let c: Vec<&str> = subs.iter().map(String::as_str).collect();
            let v = g.decide(&a, &c, credential);
            serde_json::json!({"on": true, "allowed": v.allowed, "reason": v.reason, "would_deny": v.would_deny})
                .to_string()
        })
    }

    /// The hierarchy version this snapshot was built from.
    #[getter]
    fn version(&self) -> u64 {
        self.inner.version()
    }

    /// `"local"` or `"shared"`.
    #[getter]
    fn mode(&self) -> &'static str {
        self.inner.mode().as_str()
    }

    /// One request (`{"v": 1, "op", "principal", "scope", "need"}`, `{"v": 2, "op", "principal" | "chain",
    /// "workspace", "scope", "need"}` or `{"v": 3, "op": "tool_filter", "chain", "workspace", "tools"}`) against this
    /// snapshot; a JSON response string.
    fn handle(&self, py: Python<'_>, request: String) -> String {
        let inner = &*self.inner;
        py.detach(move || guarded(|| inner.handle(&request)))
    }

    /// The asset ids of the registrations the registry left out because their name is invalid for their kind
    /// (`Registry::skipped`, sorted): they govern nothing.
    fn skipped(&self) -> Vec<String> {
        self.inner.tools().skipped().to_vec()
    }
}

/// The contract versions this core answers (`cc_catalog::api::SUPPORTED_CONTRACTS`), e.g. `[1, 2, 3, 4, 5, 6, 7, 8]`.
#[pyfunction]
pub fn catalog_contracts() -> Vec<u16> {
    cc_catalog::api::SUPPORTED_CONTRACTS.to_vec()
}

/// Mint a workspace access token: `{"token", "token_id", "prefix", "hash"}`. The host stores `prefix` and `hash` and
/// shows `token` once. ValueError (`rng_unavailable`, `engine_error`) when no token could be minted.
#[pyfunction]
pub fn token_mint(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let minted = py.detach(|| {
        catch_unwind(cc_catalog::token_mint).unwrap_or(Err("engine_error"))
    });
    let m = minted.map_err(PyValueError::new_err)?;
    let d = PyDict::new(py);
    d.set_item("token", m.token.as_str())?;
    d.set_item("token_id", m.token_id.as_str())?;
    d.set_item("prefix", m.prefix.as_str())?;
    d.set_item("hash", m.hash.as_str())?;
    Ok(d.into())
}

/// The token id of a well-formed token, else None (the input is never echoed).
#[pyfunction]
pub fn token_parse(py: Python<'_>, token: String) -> Option<String> {
    py.detach(move || {
        catch_unwind(AssertUnwindSafe(|| cc_catalog::token_parse(&token).ok())).unwrap_or(None)
    })
}

/// SHA-256 hex of the whole token (what the host stores). ValueError(`engine_error`) on a panic.
#[pyfunction]
pub fn token_hash(py: Python<'_>, token: String) -> PyResult<String> {
    py.detach(move || catch_unwind(AssertUnwindSafe(|| cc_catalog::token_hash(&token))))
        .map_err(|_| PyValueError::new_err("engine_error"))
}

fn check_token(token: &str, facts_json: Option<&str>, now: i64) -> String {
    let facts: Option<cc_catalog::TokenFacts> = match facts_json {
        None => None,
        Some(raw) if raw.len() > cc_catalog::api::MAX_REQUEST_BYTES => {
            return r#"{"ok":false,"error":"too_large"}"#.to_string()
        }
        Some(raw) => match serde_json::from_str::<Option<cc_catalog::TokenFacts>>(raw) {
            Ok(f) => f,
            Err(_) => return r#"{"ok":false,"error":"invalid_request"}"#.to_string(),
        },
    };
    let c = cc_catalog::token_check(token, facts.as_ref(), now);
    serde_json::json!({"ok": true, "allowed": c.allowed, "reason": c.reason, "token_id": c.token_id})
        .to_string()
}

/// Check a token against the facts the host read for its id (`facts_json` null or None when the id is unknown) at
/// `now` (unix seconds): `{"ok": true, "allowed", "reason", "token_id"}`, `{"ok": false, "error":
/// "invalid_request"}` for facts that do not parse, `engine_error` on a panic. Never echoes the token.
#[pyfunction]
#[pyo3(signature = (token, facts_json, now))]
pub fn token_check(py: Python<'_>, token: String, facts_json: Option<String>, now: i64) -> String {
    py.detach(move || guarded(|| check_token(&token, facts_json.as_deref(), now)))
}

/// The proxies whose forwarding headers are believed (`cc_catalog::TrustedProxies`, `CC_TRUSTED_PROXIES`, finding F-09).
#[pyclass(name = "TrustedProxies", frozen)]
pub struct PyTrustedProxies {
    inner: cc_catalog::TrustedProxies,
}

#[pymethods]
impl PyTrustedProxies {
    /// `TrustedProxies(cidrs)`: comma or space separated addresses and CIDRs; raises ValueError on a bad entry.
    #[new]
    fn new(cidrs: String) -> PyResult<Self> {
        cc_catalog::TrustedProxies::parse(&cidrs)
            .map(|inner| PyTrustedProxies { inner })
            .map_err(PyValueError::new_err)
    }

    /// The address to key limits on for a request from `peer` carrying these header values.
    #[pyo3(signature = (peer, xff=None, forwarded=None))]
    fn client_address(&self, peer: String, xff: Option<String>, forwarded: Option<String>) -> String {
        self.inner.client_address(&peer, xff.as_deref(), forwarded.as_deref())
    }

    fn __bool__(&self) -> bool {
        !self.inner.is_empty()
    }
}

/// Authentication failures per client address (`cc_catalog::FailureLimiter`), one per proxy replica, shared between
/// threads (a mutex inside). A poisoned or panicking limiter answers `blocked` (fail closed).
#[pyclass(name = "FailureLimiter", frozen)]
pub struct PyFailureLimiter {
    inner: Mutex<cc_catalog::FailureLimiter>,
}

impl PyFailureLimiter {
    fn lock(&self) -> Option<MutexGuard<'_, cc_catalog::FailureLimiter>> {
        self.inner.lock().ok()
    }
}

#[pymethods]
impl PyFailureLimiter {
    /// `FailureLimiter(per_minute=20, block_s=60, capacity=65536)`.
    #[new]
    #[allow(clippy::too_many_arguments)] // the Python constructor takes one optional JSON part per contract
    #[pyo3(signature = (per_minute=cc_catalog::token::DEFAULT_FAILURES_PER_MINUTE,
                        block_s=cc_catalog::token::DEFAULT_BLOCK_S,
                        capacity=cc_catalog::token::DEFAULT_CAPACITY))]
    fn new(per_minute: u32, block_s: i64, capacity: usize) -> Self {
        PyFailureLimiter {
            inner: Mutex::new(cc_catalog::FailureLimiter::new(per_minute, block_s, capacity)),
        }
    }

    /// Whether `addr` is refused at `now` (unix seconds).
    fn blocked(&self, py: Python<'_>, addr: String, now: i64) -> bool {
        py.detach(move || {
            catch_unwind(AssertUnwindSafe(|| {
                self.lock().is_none_or(|l| l.blocked(&addr, now))
            }))
            .unwrap_or(true)
        })
    }

    /// Record one authentication failure of `addr` at `now` (unix seconds).
    fn fail(&self, py: Python<'_>, addr: String, now: i64) {
        py.detach(move || {
            let _ = catch_unwind(AssertUnwindSafe(|| {
                if let Some(mut l) = self.lock() {
                    l.fail(&addr, now);
                }
            }));
        })
    }

    /// How many addresses are tracked.
    fn __len__(&self, py: Python<'_>) -> usize {
        py.detach(|| self.lock().map_or(0, |l| l.len()))
    }
}

/// Token for `ToolGate._arm_test_panic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-catalog: panic on the next gate call (tests only)";

type Gate = cc_catalog::ToolGate<Box<dyn cc_catalog::ToolDecider + Send>>;

/// The decider narrowed by an identified application's use list (`cc_catalog::use_list`); without one (a call with
/// no application identity) the decider is returned unchanged. ValueError `invalid_use_list` otherwise.
fn use_list_decider(
    decider: Box<dyn cc_catalog::ToolDecider + Send>,
    workspace: &str,
    use_list_json: Option<&str>,
    agent: Option<&str>,
) -> PyResult<Box<dyn cc_catalog::ToolDecider + Send>> {
    let Some(text) = use_list_json else {
        return Ok(decider);
    };
    let list: cc_catalog::use_list::UseList = serde_json::from_str(text)
        .ok()
        .filter(|l: &cc_catalog::use_list::UseList| l.validate().is_ok())
        .ok_or_else(|| PyValueError::new_err("invalid_use_list"))?;
    Ok(Box::new(cc_catalog::use_list::UseListDecider::new(decider, list, workspace, agent)))
}

/// The tool gate of one request (`cc_catalog::ToolGate`, contract 3): JSON text in and out, the GIL released, a
/// mutex inside. A panic answers `{"ok": false, "error": "engine_error"}` and leaves the gate poisoned, so every
/// later call answers the same (the host treats it as a denial).
#[pyclass(name = "ToolGate", frozen)]
pub struct PyToolGate {
    inner: Mutex<Gate>,
    test_panic: AtomicBool,
}

impl PyToolGate {
    fn wrap(decider: Box<dyn cc_catalog::ToolDecider + Send>, shape: &str) -> PyResult<Self> {
        let shape = cc_catalog::Shape::parse(shape).ok_or_else(|| PyValueError::new_err("invalid_shape"))?;
        Ok(PyToolGate {
            inner: Mutex::new(cc_catalog::ToolGate::new(decider, shape)),
            test_panic: AtomicBool::new(false),
        })
    }

    /// One gate call with the GIL released: a poisoned lock or a panic is `engine_error`; an armed test hook
    /// panics first, inside the lock.
    fn call(&self, py: Python<'_>, f: impl FnOnce(&mut Gate) -> String + Send) -> String {
        py.detach(|| {
            guarded(|| {
                let Ok(mut g) = self.inner.lock() else {
                    return ENGINE_ERROR.to_string();
                };
                if self.test_panic.swap(false, Ordering::SeqCst) {
                    panic!("cc-catalog: test panic inside the gate");
                }
                f(&mut g)
            })
        })
    }
}

#[pymethods]
impl PyToolGate {
    /// `ToolGate(snapshot, workspace, chain_json, shape)`: decides by the snapshot's `tool_filter` for `workspace`
    /// and the delegation chain `chain_json` (a JSON list of principals, origin first; `[]` for an unattributed
    /// request). `shape` is `anthropic_messages`, `openai_chat` or `openai_responses`. ValueError (`invalid_chain`,
    /// `invalid_shape`) otherwise.
    #[new]
    #[allow(clippy::too_many_arguments)] // the Python constructor takes one optional JSON part per contract
    #[pyo3(signature = (snapshot, workspace, chain_json, shape, credential=None, use_list_json=None, agent=None))]
    fn new(
        snapshot: &Bound<'_, PyCatalogSnapshot>,
        workspace: &str,
        chain_json: &str,
        shape: &str,
        credential: Option<&str>,
        use_list_json: Option<&str>,
        agent: Option<&str>,
    ) -> PyResult<Self> {
        let chain: Vec<cc_catalog::Principal2> = serde_json::from_str(chain_json)
            .ok()
            .filter(|c: &Vec<cc_catalog::Principal2>| {
                c.is_empty() || cc_catalog::validate_chain(c).is_ok()
            })
            .ok_or_else(|| PyValueError::new_err("invalid_chain"))?;
        let snap = Arc::clone(&snapshot.get().inner);
        let decider = cc_catalog::SnapshotDecider::new(snap, workspace, chain).with_credential(credential);
        Self::wrap(use_list_decider(Box::new(decider), workspace, use_list_json, agent)?, shape)
    }

    /// Tests and fixtures only: a gate over fixed verdicts, `{"verdicts": {key: {"allowed", "reason"?, "asset_id"?,
    /// "chain_failed"?, "unregistered"?}}, "default"?: {...}}` (`cc_catalog::MapDecider`). ValueError
    /// (`invalid_verdicts`, `invalid_shape`) otherwise.
    #[staticmethod]
    fn from_verdicts(shape: &str, verdicts_json: &str) -> PyResult<Self> {
        let decider = cc_catalog::MapDecider::from_json(verdicts_json).map_err(PyValueError::new_err)?;
        Self::wrap(Box::new(decider), shape)
    }

    /// Tests only: the next gate call panics inside the gate's lock. Needs the exact token.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// The request's tool fields (`{"tools", "tool_choice", "functions", "function_call"}`, JSON text) ->
    /// `{"ok", "changed", "set", "remove", "refuse", "report"}`.
    fn filter_request(&self, py: Python<'_>, fields_json: String) -> String {
        self.call(py, move |g| g.filter_request(&fields_json))
    }

    /// A non-streamed reply body (JSON text) -> `{"ok", "changed", "body": <json text> | null, "withheld"}`.
    fn reply(&self, py: Python<'_>, body_json: String) -> String {
        self.call(py, move |g| g.reply(&body_json))
    }

    /// One SSE event's data payload -> `{"ok", "action": "pass" | "replace" | "drop", "events", "withheld"}`.
    fn event(&self, py: Python<'_>, payload_json: String) -> String {
        self.call(py, move |g| g.event(&payload_json))
    }

    /// The end of the request or stream -> `{"withheld": [...], "replaced": n}`.
    fn finish(&self, py: Python<'_>) -> String {
        self.call(py, |g| g.finish())
    }
}

type McpG = cc_catalog::McpGate<Box<dyn cc_catalog::ToolDecider + Send>>;

/// A probe's canonical snapshot, parsed and digested once (`cc_catalog::McpSnapshot`): immutable, shared between
/// threads, so a host answers every client `tools/list` of one probe without parsing the probe again.
#[pyclass(name = "McpProbe", frozen)]
pub struct PyMcpProbe {
    inner: Arc<cc_catalog::McpSnapshot>,
}

#[pymethods]
impl PyMcpProbe {
    /// `McpProbe(snapshot_json)`: a snapshot object `{"instructions", "tools", "prompts"}` as the `mcp_snapshot` op
    /// returns it. ValueError with the code (`invalid_snapshot`, `snapshot_too_large`).
    #[new]
    fn new(py: Python<'_>, snapshot_json: String) -> PyResult<Self> {
        let built = py.detach(move || {
            catch_unwind(AssertUnwindSafe(|| cc_catalog::McpSnapshot::from_json(&snapshot_json)))
                .unwrap_or(Err("engine_error"))
        });
        built
            .map(|s| PyMcpProbe { inner: Arc::new(s) })
            .map_err(PyValueError::new_err)
    }

    /// The SHA-256 hex digest of the canonical snapshot.
    #[getter]
    fn digest(&self) -> String {
        self.inner.digest().to_owned()
    }
}

/// The MCP gate of one gateway HTTP request (`cc_catalog::McpGate`, contract 6): JSON text in and out, the GIL
/// released, a mutex inside; a panic answers `engine_error` and poisons the gate, like `ToolGate`.
#[pyclass(name = "McpGate", frozen)]
pub struct PyMcpGate {
    inner: Mutex<McpG>,
    test_panic: AtomicBool,
}

impl PyMcpGate {
    fn wrap(
        decider: Box<dyn cc_catalog::ToolDecider + Send>,
        server: &str,
        state_json: &str,
    ) -> PyResult<Self> {
        let g = cc_catalog::McpGate::new(decider, server, state_json).map_err(PyValueError::new_err)?;
        Ok(PyMcpGate {
            inner: Mutex::new(g),
            test_panic: AtomicBool::new(false),
        })
    }

    fn call(&self, py: Python<'_>, f: impl FnOnce(&mut McpG) -> String + Send) -> String {
        py.detach(|| {
            guarded(|| {
                let Ok(mut g) = self.inner.lock() else {
                    return ENGINE_ERROR.to_string();
                };
                if self.test_panic.swap(false, Ordering::SeqCst) {
                    panic!("cc-catalog: test panic inside the gate");
                }
                f(&mut g)
            })
        })
    }
}

#[pymethods]
impl PyMcpGate {
    /// `McpGate(snapshot, workspace, chain_json, server, state_json)`: decides `mcp__<server>__<tool>` by the
    /// snapshot's verdicts for `workspace` and the chain (see `ToolGate`), in the server state `state_json`.
    /// ValueError (`invalid_chain`, `invalid_server`, `invalid_state`) otherwise.
    #[new]
    #[allow(clippy::too_many_arguments)] // the Python constructor takes one optional JSON part per contract
    #[pyo3(signature = (snapshot, workspace, chain_json, server, state_json, credential=None, use_list_json=None, agent=None))]
    fn new(
        snapshot: &Bound<'_, PyCatalogSnapshot>,
        workspace: &str,
        chain_json: &str,
        server: &str,
        state_json: &str,
        credential: Option<&str>,
        use_list_json: Option<&str>,
        agent: Option<&str>,
    ) -> PyResult<Self> {
        let chain: Vec<cc_catalog::Principal2> = serde_json::from_str(chain_json)
            .ok()
            .filter(|c: &Vec<cc_catalog::Principal2>| {
                c.is_empty() || cc_catalog::validate_chain(c).is_ok()
            })
            .ok_or_else(|| PyValueError::new_err("invalid_chain"))?;
        let snap = Arc::clone(&snapshot.get().inner);
        let decider = cc_catalog::SnapshotDecider::new(snap, workspace, chain).with_credential(credential);
        Self::wrap(use_list_decider(Box::new(decider), workspace, use_list_json, agent)?, server, state_json)
    }

    /// Tests and fixtures only: a gate over fixed verdicts (`MapDecider`, with the optional `servers` map).
    #[staticmethod]
    fn from_verdicts(verdicts_json: &str, server: &str, state_json: &str) -> PyResult<Self> {
        let decider = cc_catalog::MapDecider::from_json(verdicts_json).map_err(PyValueError::new_err)?;
        Self::wrap(Box::new(decider), server, state_json)
    }

    /// Tests only: the next gate call panics inside the gate's lock. Needs the exact token.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// One client->server message (JSON text) -> `{"ok", "action", "message", "answer", "method", "id", "records",
    /// "allowed"}`.
    fn client(&self, py: Python<'_>, message: String) -> String {
        self.call(py, move |g| g.client(&message))
    }

    /// The client's `tools/list` / `prompts/list` answered from a probe snapshot (JSON text, parsed on every call).
    fn list(&self, py: Python<'_>, id_json: String, method: String, snapshot_json: String) -> String {
        self.call(py, move |g| g.list(&id_json, &method, &snapshot_json))
    }

    /// As `list`, from a probe parsed once (`McpProbe`): the digest check is the same.
    fn list_probe(
        &self,
        py: Python<'_>,
        id_json: String,
        method: String,
        probe: &Bound<'_, PyMcpProbe>,
    ) -> String {
        let probe = Arc::clone(&probe.get().inner);
        self.call(py, move |g| g.list_snapshot(&id_json, &method, &probe))
    }

    /// One server->client message (JSON text) -> `{"ok", "action", "message", "reprobe", "reason"}`.
    fn server(&self, py: Python<'_>, message: String) -> String {
        self.call(py, move |g| g.server(&message))
    }
}

/// Add the catalog functions and classes to `_core`.
/// The content hash and canonical variable list of a prompt text (`cc_catalog::prompts::content_hash`): what an
/// owner's CI reports for a reference-mode version, computed locally so the text never leaves the owner. `params`
/// is a JSON object (`variables`, `metadata_schema`) or None. ValueError with the core's error code. No logic here.
#[pyfunction]
#[pyo3(signature = (template, params=None))]
pub fn prompt_content_hash(template: &str, params: Option<&str>) -> PyResult<(String, Vec<String>)> {
    let p: serde_json::Value = match params {
        Some(t) => serde_json::from_str(t).map_err(|_| PyValueError::new_err("invalid_params"))?,
        None => serde_json::Value::Null,
    };
    cc_catalog::prompts::content_hash(template, &p).map_err(|e| PyValueError::new_err(e.code))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prompt_content_hash, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_handle, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_decide, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_effective_access, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_scope, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_registry, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_governance, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_usage_registry, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_report, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_level_view, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_policy_model, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_contracts, m)?)?;
    m.add_function(wrap_pyfunction!(token_mint, m)?)?;
    m.add_function(wrap_pyfunction!(token_parse, m)?)?;
    m.add_function(wrap_pyfunction!(token_hash, m)?)?;
    m.add_function(wrap_pyfunction!(token_check, m)?)?;
    m.add_class::<PyCatalogSnapshot>()?;
    m.add_class::<PyFailureLimiter>()?;
    m.add_class::<PyTrustedProxies>()?;
    m.add_class::<PyToolGate>()?;
    m.add_class::<PyMcpGate>()?;
    m.add_class::<PyMcpProbe>()?;
    Ok(())
}
