//! Node.js binding of C3 catalog decisions (`cc-catalog`, contracts 1-3): glue only. JSON text crosses the boundary
//! and every decision is made in Rust; `sdk/nodejs/catalog.js` turns the text into objects.
//!
//! Fail closed: every call runs under catch_unwind. A panic inside a decision or a gate answers
//! `{"ok": false, "error": "engine_error"}` (a denial) and poisons that gate, so every later call on it answers the same;
//! a panicking limiter answers `blocked`. Building a snapshot from bad rows rejects with the error code as the message.
//! No call ever returns, logs or formats a token: only the token id leaves a check.
use napi::bindgen_prelude::AsyncTask;
use napi::{Env, Error, Result, Status, Task};
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn guarded(f: impl FnOnce() -> String) -> String {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

fn code_error(code: &str) -> Error {
    Error::new(Status::InvalidArg, code.to_string())
}

/// The contract versions this core answers (`cc_catalog::api::SUPPORTED_CONTRACTS`), e.g. `[1, 2, 3, 4, 5, 6, 7, 8]`.
#[napi]
pub fn catalog_contracts() -> Vec<u32> {
    cc_catalog::api::SUPPORTED_CONTRACTS.iter().map(|&v| u32::from(v)).collect()
}

/// One stateless request (`cc_catalog::api::handle`): the whole hierarchy travels with it. A JSON response string.
#[napi]
pub fn catalog_handle(request: String) -> String {
    guarded(|| cc_catalog::api::handle(&request))
}

/// The four-argument access decision (`cc_catalog::decide::handle`): `decide`, `explain`, `effective_permissions` and
/// `actions` as JSON in and out. Glue only.
#[napi]
pub fn catalog_decide(request: String) -> String {
    guarded(|| cc_catalog::decide::handle(&request))
}

/// A hierarchy (with its workspaces and tool registry) validated once, for one install mode and version.
#[napi]
pub struct CatalogSnapshot {
    inner: Arc<cc_catalog::Snapshot>,
}

/// Builds a snapshot off the JS thread (`CatalogSnapshot.build`).
pub struct BuildSnapshot {
    mode: String,
    nodes_json: String,
    version: u64,
    workspaces_json: Option<String>,
    tools_json: Option<String>,
    projects_json: Option<String>,
    assets_json: Option<String>,
}

impl Task for BuildSnapshot {
    type Output = cc_catalog::Snapshot;
    type JsValue = CatalogSnapshot;

    fn compute(&mut self) -> Result<Self::Output> {
        catch_unwind(AssertUnwindSafe(|| {
            cc_catalog::Snapshot::from_parts_v5(
                &self.mode,
                &self.nodes_json,
                self.workspaces_json.as_deref().unwrap_or("{}"),
                self.version,
                self.tools_json.as_deref(),
                self.projects_json.as_deref(),
                self.assets_json.as_deref(),
            )
        }))
        .unwrap_or(Err("engine_error"))
        .map_err(code_error)
    }

    fn resolve(&mut self, _env: Env, output: Self::Output) -> Result<Self::JsValue> {
        Ok(CatalogSnapshot { inner: Arc::new(output) })
    }
}

impl CatalogSnapshot {
    /// The shared snapshot (for other bindings that decide against it).
    pub(crate) fn snapshot(&self) -> Arc<cc_catalog::Snapshot> {
        Arc::clone(&self.inner)
    }
}

#[napi]
impl CatalogSnapshot {
    /// `CatalogSnapshot.build(mode, nodesJson, version, workspacesJson?, toolsJson?, projectsJson?, assetsJson?)`: a Promise of the snapshot,
    /// built on the libuv pool. `workspacesJson` is `{"workspaces": [...], "bindings": [...]}` (contract 2),
    /// `toolsJson` `{"registry": [...], "unregistered": "allow" | "withhold"}` (contract 3), `projectsJson` `{"projects": [...]}` (contract 4; `invalid_projects` for bad rows), `assetsJson` `{"assets": [{"id", "namespace"}]}` (contract 5; `invalid_assets`). Rejects with the error code
    /// as the message for bad rows (`invalid_registry` for a bad registry: fail closed) or a negative version.
    #[napi(ts_return_type = "Promise<CatalogSnapshot>")]
    pub fn build(
        mode: String,
        nodes_json: String,
        version: i64,
        workspaces_json: Option<String>,
        tools_json: Option<String>,
        projects_json: Option<String>,
        assets_json: Option<String>,
    ) -> Result<AsyncTask<BuildSnapshot>> {
        let version = u64::try_from(version).map_err(|_| code_error("invalid_request"))?;
        Ok(AsyncTask::new(BuildSnapshot { mode, nodes_json, version, workspaces_json, tools_json, projects_json, assets_json }))
    }

    /// One request (contract 1, 2 or 3) against this snapshot; a JSON response string.
    #[napi]
    pub fn handle(&self, request: String) -> String {
        guarded(|| self.inner.handle(&request))
    }

    /// Capability governance (G1) for one use governed by `assetsJson` (a JSON list of asset ids; `[]` = unregistered)
    /// by the chain `subsJson` (a JSON list of principal ids, origin first) with the origin's `credential` id:
    /// `{"on", "allowed", "reason", "would_deny"}`; `on` false (allowed, nothing recorded) when the snapshot carries no
    /// governance or is `legacy`. Bad JSON answers `invalid_request` refused. The same answer as the Python binding.
    #[napi]
    pub fn governance_decide(&self, assets_json: String, subs_json: String, credential: Option<String>) -> String {
        guarded(|| {
            let Some(g) = self.inner.governance() else {
                return r#"{"on":false,"allowed":true,"reason":null,"would_deny":null}"#.to_string();
            };
            let parsed: Option<(Vec<String>, Vec<String>)> = serde_json::from_str(&assets_json)
                .ok()
                .zip(serde_json::from_str(&subs_json).ok());
            let Some((assets, subs)) = parsed else {
                return r#"{"on":true,"allowed":false,"reason":"invalid_request","would_deny":null}"#.to_string();
            };
            let a: Vec<&str> = assets.iter().map(String::as_str).collect();
            let c: Vec<&str> = subs.iter().map(String::as_str).collect();
            let v = g.decide(&a, &c, credential.as_deref());
            serde_json::json!({"on": true, "allowed": v.allowed, "reason": v.reason, "would_deny": v.would_deny})
                .to_string()
        })
    }

    /// The hierarchy version this snapshot was built from.
    #[napi]
    pub fn version(&self) -> i64 {
        i64::try_from(self.inner.version()).unwrap_or(i64::MAX)
    }

    /// `"local"` or `"shared"`.
    #[napi]
    pub fn mode(&self) -> String {
        self.inner.mode().as_str().to_string()
    }

    /// The asset ids of the registrations the registry left out because their name is invalid for their kind
    /// (`Registry::skipped`, sorted): they govern nothing.
    #[napi]
    pub fn skipped(&self) -> Vec<String> {
        self.inner.tools().skipped().to_vec()
    }
}

/// Mint a workspace access token: `{"token", "token_id", "prefix", "hash"}` as JSON. The host stores `prefix` and
/// `hash` and shows `token` once. Throws (`rng_unavailable`, `engine_error`) when no token could be minted.
#[napi]
pub fn token_mint() -> Result<String> {
    let m = catch_unwind(cc_catalog::token_mint).unwrap_or(Err("engine_error")).map_err(code_error)?;
    Ok(serde_json::json!({"token": m.token, "token_id": m.token_id, "prefix": m.prefix, "hash": m.hash}).to_string())
}

/// The token id of a well-formed token, else null (the input is never echoed).
#[napi]
pub fn token_parse(token: String) -> Option<String> {
    catch_unwind(AssertUnwindSafe(|| cc_catalog::token_parse(&token).ok())).unwrap_or(None)
}

/// SHA-256 hex of the whole token (what the host stores). Throws `engine_error` on a panic.
#[napi]
pub fn token_hash(token: String) -> Result<String> {
    catch_unwind(AssertUnwindSafe(|| cc_catalog::token_hash(&token))).map_err(|_| code_error("engine_error"))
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
    serde_json::json!({"ok": true, "allowed": c.allowed, "reason": c.reason, "token_id": c.token_id}).to_string()
}

/// Check a token against the facts the host read for its id (`factsJson` null when the id is unknown) at `now` (unix
/// seconds): `{"ok": true, "allowed", "reason", "token_id"}`, `{"ok": false, "error": "invalid_request"}` for facts
/// that do not parse, `engine_error` on a panic. Never echoes the token.
#[napi]
pub fn token_check(token: String, facts_json: Option<String>, now: i64) -> String {
    guarded(|| check_token(&token, facts_json.as_deref(), now))
}

/// Authentication failures per client address (`cc_catalog::FailureLimiter`), one per proxy replica. A poisoned or
/// panicking limiter answers `blocked` (fail closed).
#[napi]
pub struct FailureLimiter {
    inner: Mutex<cc_catalog::FailureLimiter>,
}

#[napi]
impl FailureLimiter {
    /// `new FailureLimiter(perMinute = 20, blockS = 60, capacity = 65536)`.
    #[napi(constructor)]
    pub fn new(per_minute: Option<u32>, block_s: Option<i64>, capacity: Option<u32>) -> Self {
        use cc_catalog::token::{DEFAULT_BLOCK_S, DEFAULT_CAPACITY, DEFAULT_FAILURES_PER_MINUTE};
        let capacity = capacity.map_or(DEFAULT_CAPACITY, |c| c as usize);
        FailureLimiter {
            inner: Mutex::new(cc_catalog::FailureLimiter::new(
                per_minute.unwrap_or(DEFAULT_FAILURES_PER_MINUTE),
                block_s.unwrap_or(DEFAULT_BLOCK_S),
                capacity,
            )),
        }
    }

    /// Whether `addr` is refused at `now` (unix seconds).
    #[napi]
    pub fn blocked(&self, addr: String, now: i64) -> bool {
        catch_unwind(AssertUnwindSafe(|| self.inner.lock().map_or(true, |l| l.blocked(&addr, now)))).unwrap_or(true)
    }

    /// Record one authentication failure of `addr` at `now` (unix seconds).
    #[napi]
    pub fn fail(&self, addr: String, now: i64) {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            if let Ok(mut l) = self.inner.lock() {
                l.fail(&addr, now);
            }
        }));
    }

    /// How many addresses are tracked.
    #[napi]
    pub fn size(&self) -> u32 {
        self.inner.lock().map_or(0, |l| u32::try_from(l.len()).unwrap_or(u32::MAX))
    }
}

/// Token for `ToolGate.armTestPanic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-catalog: panic on the next gate call (tests only)";

type Gate = cc_catalog::ToolGate<Box<dyn cc_catalog::ToolDecider + Send>>;

/// The tool gate of one request (`cc_catalog::ToolGate`, contract 3): JSON text in and out, a mutex inside. A panic
/// answers `{"ok": false, "error": "engine_error"}` and leaves the gate poisoned (every later call answers the same).
#[napi(js_name = "ToolGate")]
pub struct NodeToolGate {
    inner: Mutex<Gate>,
    test_panic: AtomicBool,
}

impl NodeToolGate {
    fn wrap(decider: Box<dyn cc_catalog::ToolDecider + Send>, shape: &str) -> Result<Self> {
        let shape = cc_catalog::Shape::parse(shape).ok_or_else(|| code_error("invalid_shape"))?;
        Ok(NodeToolGate {
            inner: Mutex::new(cc_catalog::ToolGate::new(decider, shape)),
            test_panic: AtomicBool::new(false),
        })
    }

    /// One gate call: a poisoned lock or a panic is `engine_error`; an armed test hook panics first, inside the lock.
    fn call(&self, f: impl FnOnce(&mut Gate) -> String) -> String {
        guarded(|| {
            let Ok(mut g) = self.inner.lock() else {
                return ENGINE_ERROR.to_string();
            };
            if self.test_panic.swap(false, Ordering::SeqCst) {
                panic!("cc-catalog: test panic inside the gate");
            }
            f(&mut g)
        })
    }
}

#[napi]
impl NodeToolGate {
    /// `new ToolGate(snapshot, workspace, chainJson, shape)`: decides by the snapshot's `tool_filter` for `workspace`
    /// and the delegation chain `chainJson` (a JSON list of principals, origin first; `[]` unattributed). `shape` is
    /// `anthropic_messages`, `openai_chat` or `openai_responses`. Throws `invalid_chain` or `invalid_shape`.
    #[napi(constructor)]
    pub fn new(snapshot: &CatalogSnapshot, workspace: String, chain_json: String, shape: String) -> Result<Self> {
        let chain: Vec<cc_catalog::Principal2> = serde_json::from_str(&chain_json)
            .ok()
            .filter(|c: &Vec<cc_catalog::Principal2>| c.is_empty() || cc_catalog::validate_chain(c).is_ok())
            .ok_or_else(|| code_error("invalid_chain"))?;
        let decider = cc_catalog::SnapshotDecider::new(Arc::clone(&snapshot.inner), &workspace, chain);
        Self::wrap(Box::new(decider), &shape)
    }

    /// Tests and fixtures only: a gate over fixed verdicts, `{"verdicts": {key: {"allowed", ...}}, "default"?: {...}}`
    /// (`cc_catalog::MapDecider`). Throws `invalid_verdicts` or `invalid_shape`.
    #[napi(factory)]
    pub fn from_verdicts(shape: String, verdicts_json: String) -> Result<Self> {
        let decider = cc_catalog::MapDecider::from_json(&verdicts_json).map_err(code_error)?;
        Self::wrap(Box::new(decider), &shape)
    }

    /// Tests only: the next gate call panics inside the gate's lock. Needs the exact token.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(code_error("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// The request's tool fields (JSON text) -> `{"ok", "changed", "set", "remove", "refuse", "report"}`.
    #[napi]
    pub fn filter_request(&self, fields_json: String) -> String {
        self.call(|g| g.filter_request(&fields_json))
    }

    /// A non-streamed reply body (JSON text) -> `{"ok", "changed", "body": <json text> | null, "withheld"}`.
    #[napi]
    pub fn reply(&self, body_json: String) -> String {
        self.call(|g| g.reply(&body_json))
    }

    /// One SSE event's data payload -> `{"ok", "action": "pass" | "replace" | "drop", "events", "withheld"}`.
    #[napi]
    pub fn event(&self, payload_json: String) -> String {
        self.call(|g| g.event(&payload_json))
    }

    /// The end of the request or stream -> `{"withheld": [...], "replaced": n}`.
    #[napi]
    pub fn finish(&self) -> String {
        self.call(|g| g.finish())
    }
}

type McpG = cc_catalog::McpGate<Box<dyn cc_catalog::ToolDecider + Send>>;

/// A probe's canonical snapshot, parsed and digested once (`cc_catalog::McpSnapshot`): immutable, so a host answers
/// every client `tools/list` of one probe without parsing the probe again.
#[napi(js_name = "McpProbe")]
pub struct NodeMcpProbe {
    inner: Arc<cc_catalog::McpSnapshot>,
}

#[napi]
impl NodeMcpProbe {
    /// `new McpProbe(snapshotJson)`: a snapshot object `{"instructions", "tools", "prompts"}` as the `mcp_snapshot` op
    /// returns it. Throws `invalid_snapshot` or `snapshot_too_large`.
    #[napi(constructor)]
    pub fn new(snapshot_json: String) -> Result<Self> {
        let built = catch_unwind(AssertUnwindSafe(|| cc_catalog::McpSnapshot::from_json(&snapshot_json)))
            .unwrap_or(Err("engine_error"));
        built.map(|s| NodeMcpProbe { inner: Arc::new(s) }).map_err(code_error)
    }

    /// The SHA-256 hex digest of the canonical snapshot.
    #[napi(getter)]
    pub fn digest(&self) -> String {
        self.inner.digest().to_owned()
    }
}

/// The MCP gate of one gateway HTTP request (`cc_catalog::McpGate`, contract 6): JSON text in and out, a mutex inside;
/// a panic answers `engine_error` and poisons the gate, like `ToolGate`.
#[napi(js_name = "McpGate")]
pub struct NodeMcpGate {
    inner: Mutex<McpG>,
    test_panic: AtomicBool,
}

impl NodeMcpGate {
    fn wrap(decider: Box<dyn cc_catalog::ToolDecider + Send>, server: &str, state_json: &str) -> Result<Self> {
        let g = cc_catalog::McpGate::new(decider, server, state_json).map_err(code_error)?;
        Ok(NodeMcpGate {
            inner: Mutex::new(g),
            test_panic: AtomicBool::new(false),
        })
    }

    fn call(&self, f: impl FnOnce(&mut McpG) -> String) -> String {
        guarded(|| {
            let Ok(mut g) = self.inner.lock() else {
                return ENGINE_ERROR.to_string();
            };
            if self.test_panic.swap(false, Ordering::SeqCst) {
                panic!("cc-catalog: test panic inside the gate");
            }
            f(&mut g)
        })
    }
}

#[napi]
impl NodeMcpGate {
    /// `new McpGate(snapshot, workspace, chainJson, server, stateJson)`. Throws `invalid_chain`, `invalid_server` or
    /// `invalid_state`.
    #[napi(constructor)]
    pub fn new(
        snapshot: &CatalogSnapshot,
        workspace: String,
        chain_json: String,
        server: String,
        state_json: String,
    ) -> Result<Self> {
        let chain: Vec<cc_catalog::Principal2> = serde_json::from_str(&chain_json)
            .ok()
            .filter(|c: &Vec<cc_catalog::Principal2>| c.is_empty() || cc_catalog::validate_chain(c).is_ok())
            .ok_or_else(|| code_error("invalid_chain"))?;
        let decider = cc_catalog::SnapshotDecider::new(Arc::clone(&snapshot.inner), &workspace, chain);
        Self::wrap(Box::new(decider), &server, &state_json)
    }

    /// Tests and fixtures only: a gate over fixed verdicts (`MapDecider`, with the optional `servers` map).
    #[napi(factory)]
    pub fn from_verdicts(verdicts_json: String, server: String, state_json: String) -> Result<Self> {
        let decider = cc_catalog::MapDecider::from_json(&verdicts_json).map_err(code_error)?;
        Self::wrap(Box::new(decider), &server, &state_json)
    }

    /// Tests only: the next gate call panics inside the gate's lock. Needs the exact token.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(code_error("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// One client->server message (JSON text) -> `{"ok", "action", "message", "answer", "method", "id", "records",
    /// "allowed"}`.
    #[napi]
    pub fn client(&self, message: String) -> String {
        self.call(|g| g.client(&message))
    }

    /// The client's `tools/list` / `prompts/list` answered from a probe snapshot (JSON text, parsed on every call).
    #[napi]
    pub fn list(&self, id_json: String, method: String, snapshot_json: String) -> String {
        self.call(|g| g.list(&id_json, &method, &snapshot_json))
    }

    /// As `list`, from a probe parsed once (`McpProbe`): the digest check is the same.
    #[napi]
    pub fn list_probe(&self, id_json: String, method: String, probe: &NodeMcpProbe) -> String {
        self.call(|g| g.list_snapshot(&id_json, &method, &probe.inner))
    }

    /// One server->client message (JSON text) -> `{"ok", "action", "message", "reprobe", "reason"}`.
    #[napi]
    pub fn server(&self, message: String) -> String {
        self.call(|g| g.server(&message))
    }
}
