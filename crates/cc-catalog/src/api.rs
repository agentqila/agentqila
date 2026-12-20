//! One coarse JSON entry point for every binding: `handle(request) -> response`.
//!
//! Request, contract version 1 (R1, answered exactly as R1 did):
//! `{"v": 1, "op": "decide" | "visible" | "effective" | "tree" | "mode", "mode": "local" | "shared",
//!   "nodes": [Node], "principal": Principal, "scope": "<node id>", "need": "browse" | "read" | "content" | "manage"}`
//! (`mode` op: `{"v": 1, "op": "mode", "value": "<CC_INSTALL_MODE or null>", "loopback": bool}`).
//!
//! Request, contract version 2 (R2): version 1's fields and ops, plus
//! `{"v": 2, "op": ... | "ws_decide" | "ws_visible" | "workspaces" | "ws_admin" | "catalog_where", "workspaces": [Workspace],
//!   "bindings": [Binding], "principal": Principal2 | "chain": [Principal2], "workspace": "<ws id>"}`.
//! `principal` and `chain` are exclusive; a principal is a chain of one. R1's ops and `workspaces` / `ws_admin` take
//! one link; `ws_decide` and `ws_visible` (whose `scope` is optional: default every bound catalog) take a chain.
//! A v1 request carrying a v2 field is `invalid_request`.
//!
//! Request, contract version 3 (R2 slice 2): version 2's fields and ops, plus the fields `registry` ([ToolReg]),
//! `unregistered` (`"allow"` (default) | `"withhold"`) and `tools` ([key]) and the op `tool_filter`:
//! `{"v": 3, "op": "tool_filter", "mode", "nodes", "workspaces", "bindings", "registry", "unregistered",
//!   "chain" | "principal", "workspace", "tools"}` answers `{"ok": true, "allowed", "withheld", "unregistered"}`
//! ([`crate::tools::tool_filter`]); `"chain": []` is an unattributed request (nothing registered passes). A v2
//! request carrying a v3 field is `invalid_request`; op `tool_filter` at v2 is `unknown_op`. The op `server_filter`
//! takes `"servers": [server name]` in place of `tools` (MCP servers attached whole, without a tool list) and answers
//! the same shape keyed by server name ([`crate::tools::server_filter`]); without `servers` it is `missing_servers`.
//!
//! Request, contract version 5 (C3 R3, asset-scoped grants): version 4's fields and ops, plus the fields `assets`
//! ([AssetRef]: `{"id": "asset_…", "namespace": "ns_…"}`, validated as [`crate::assets::Assets::build`]:
//! `invalid_assets`) and `asset`, and the ops `asset_decide` (`workspace`, `asset`, `need`, chain; answers like
//! `ws_decide`, [`crate::assets::asset_decide`]) and `assets_visible` (`workspace`, `scope` = a namespace, `need`,
//! chain; answers `{"ok": true, "all", "assets"}`, [`crate::assets::assets_visible`]). At v5 `visible`, `ws_visible`
//! and `tree` also show, at `browse`, the namespace of an asset the principal holds a grant on
//! ([`crate::assets::visible_v5`], [`crate::assets::ws_visible_v5`], [`crate::assets::tree_v5`]), and `tool_filter` /
//! `server_filter` also pass a registration on a grant on its asset ([`crate::tools::tool_filter_v5`]). Every other
//! op answers as v4 does; no namespace, catalog or org decision ever counts an asset grant. A v4 request carrying
//! `assets` or `asset` is `invalid_request`; op `asset_decide` at v4 is `unknown_op`.
//!
//! Request, contract version 6 (C3 R3, MCP gateway): version 5's fields and ops, answered exactly as at v5, plus two
//! stateless ops ([`crate::mcp_gate`]): `{"v": 6, "op": "mcp_snapshot", "instructions": str | null, "tools": [def],
//! "prompts": [def]}` answers `{"ok": true, "digest", "snapshot", "tools": [name], "prompts": [name]}` (the canonical
//! snapshot and its SHA-256 digest; `invalid_snapshot`, `snapshot_too_large`), and `{"v": 6, "op": "mcp_diff",
//! "old": snapshot | null, "new": snapshot}` answers `{"ok": true, "tools": {"added", "removed", "changed"},
//! "prompts": {...}, "instructions_changed"}` (names only). A v6 request that repeats a key anywhere is
//! `invalid_request`; at v5 the two ops do not exist.
//!
//! Request, contract version 7 (C3 R4, A2A gateway): version 6's ops answered exactly as at v6 (the request is
//! answered as v6 answers it, the stateless MCP ops included), plus two ops over v5's fields
//! ([`crate::agent_gate`]): `{"v": 7, "op": "agent_decide", "workspace", "asset": "<agent asset id>", "agent_state": {"status": "pending" | "approved" | "quarantined" | "disabled", "max_depth": 1-7 (3)},
//! "chain" | "principal"}` answers `{"ok": true, "allowed", "reason", "chain_failed", "depth", "effective"}`
//! ([`crate::agent_gate::agent_decide`]: an invalid or empty chain is the decision `invalid_chain`, not an error; a
//! malformed `agent_state` is `invalid_agent_state`, a missing one `missing_agent_state`), and
//! `{"v": 7, "op": "namespace_read_for", "workspace", "scope": "<namespace>", "principal": <agent>}` answers like
//! `ws_decide` ([`crate::agent_gate::namespace_read_for`]; a chain of more than one link is `chain_not_supported`).
//! `{"v": 7, "op": "chain_decide", "workspace", "chain": [principal2, origin first, the audience last], "agents":
//! [null | {"status", "max_depth"}, one per link]}` decides every hop of a delegated chain again
//! ([`crate::agent_gate::chain_decide`], C3 R4 Task 7: a ticket's chain after the auth epoch moved) and answers
//! `agent_decide`'s fields plus `"hop"` (the link the decided hop calls; null when refused `invalid_chain`); a
//! malformed state is `invalid_agent_state`, missing `agents` is `missing_agents`, a `principal` in place of the chain
//! is `invalid_request`.
//! A v7 request that repeats a key anywhere is `invalid_request`; at v6 the three ops do not exist.
//! Contract 8 (prompt registry) answers the prompt registry ops ([`crate::prompts`]); every other op is answered as v7 answers it; at v7 and below the prompt ops are `unknown_op`: `prompt_version`, `prompt_label`,
//! `prompt_rollback` (decided at `manage` on the prompt asset) and `prompt_resolve`, `prompt_render` (`read`). The
//! request is the v5 world fields, `chain` or `principal`, `workspace`, `asset` (the prompt asset id) plus the op's own
//! fields (`state`, `template`, `params`, `base`, `label`, `version`, `to`, `selector`, `vars`, `at_ms`); a caller-supplied
//! `need` or `actor` is `invalid_request` (the actor is the principal). A denial is `{"ok": true, "allowed": false,
//! "reason"}`; an op failure `{"ok": false, "error", "detail"}` (`duplicate_version` also carries `duplicate_of`, the
//! number of the existing version). A prompt is not a tool: it lives in `assets`, not the registry.
//!
//! Credentials (v2, no hierarchy needed): `{"v": 2, "op": "token_parse", "token": "<token>"}` answers
//! `{"ok": true, "token_id"}` or `{"ok": false, "error": "invalid_credential"}`; `{"v": 2, "op": "token_check",
//! "token": "<token>", "facts": TokenFacts | null, "now": <unix seconds>}` answers `{"ok": true, "allowed", "reason",
//! "token_id"}` ([`crate::token::token_check`]). Neither ever echoes the token.
//!
//! Response: `{"ok": true, ...}` or `{"ok": false, "error": "<code>"}`. Never panics on any input; an error is a
//! denial for the caller. The serde message (which can quote the input) is never returned.
//!
//! [`Snapshot`] is the same decision over a hierarchy (and workspaces) validated once: hosts build one per hierarchy
//! version and send only `{"v", "op", "principal" | "chain", "workspace", "scope", "need"}` per request, so a warm
//! check does not re-read every node. Since contract 3 a snapshot also holds the tool registry and policy
//! ([`Snapshot::from_parts_with_tools`]) and answers `{"v": 3, "op": "tool_filter", "chain", "workspace", "tools"}`;
//! since contract 5 the assets ([`Snapshot::from_parts_v5`], `{"assets": [AssetRef]}`), used only by v5 requests.
use crate::access::{decide, effective, tree, visible_namespaces, Principal, Privilege};
use crate::agent_gate::{
    agent_decide, chain_decide, namespace_read_for, AgentDecision, AgentState,
};
use crate::assets::{
    asset_decide, assets_visible, tree_v5, visible_v5, ws_visible_v5, AssetRef, Assets,
};
use crate::hierarchy::{Hierarchy, Node};
use crate::mode::{resolve_mode, workspaces_enabled, InstallMode};
use crate::principal::{validate_chain, Principal2};
use crate::project::{prj_decide, prj_enter, projects_of, Project, Projects};
use crate::token::{token_check, token_parse, TokenFacts, INVALID_CREDENTIAL};
use crate::tools::{
    server_filter, server_filter_v5, tool_filter, tool_filter_v5, Registry, ToolReg, Unregistered,
};
use crate::workspace::{
    catalog_where, workspaces_of, ws_admin, ws_decide, ws_visible, Binding, Workspace, Workspaces,
};
use serde::Deserialize;
use serde_json::{json, Value};

/// The newest contract version this crate speaks.
pub const CONTRACT_VERSION: u16 = 8;
/// Every contract version this crate answers.
pub const SUPPORTED_CONTRACTS: [u16; 8] = [1, 2, 3, 4, 5, 6, 7, 8];
/// The largest request accepted, in bytes.
pub const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;
/// The largest snapshot `assets` part accepted, in bytes (room for [`crate::assets::MAX_ASSETS`] rows).
pub const MAX_ASSETS_BYTES: usize = 128 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RequestV1 {
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    principal: Option<Principal>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
    #[serde(default)]
    value: Option<String>,
    #[serde(default)]
    loopback: Option<bool>,
    /// `CC_LOCAL_WORKSPACES` (the `mode` op only).
    #[serde(default)]
    workspaces: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RequestV2 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    workspaces: Vec<Workspace>,
    #[serde(default)]
    bindings: Vec<Binding>,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
    #[serde(default)]
    value: Option<String>,
    #[serde(default)]
    loopback: Option<bool>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RequestV3 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    workspaces: Vec<Workspace>,
    #[serde(default)]
    bindings: Vec<Binding>,
    #[serde(default)]
    registry: Vec<ToolReg>,
    #[serde(default)]
    unregistered: Unregistered,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    tools: Option<Vec<String>>,
    #[serde(default)]
    servers: Option<Vec<String>>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
    #[serde(default)]
    value: Option<String>,
    #[serde(default)]
    loopback: Option<bool>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RequestV4 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    workspaces: Vec<Workspace>,
    #[serde(default)]
    bindings: Vec<Binding>,
    #[serde(default)]
    registry: Vec<ToolReg>,
    #[serde(default)]
    unregistered: Unregistered,
    #[serde(default)]
    projects: Option<Vec<Project>>,
    #[serde(default)]
    project: Option<String>,
    // `within` added before contract 4 shipped in a tag
    #[serde(default)]
    within: Option<String>,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    tools: Option<Vec<String>>,
    #[serde(default)]
    servers: Option<Vec<String>>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
    #[serde(default)]
    value: Option<String>,
    #[serde(default)]
    loopback: Option<bool>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RequestV5 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    workspaces: Vec<Workspace>,
    #[serde(default)]
    bindings: Vec<Binding>,
    #[serde(default)]
    registry: Vec<ToolReg>,
    #[serde(default)]
    unregistered: Unregistered,
    #[serde(default)]
    projects: Option<Vec<Project>>,
    // parsed by `assets_of`, so a malformed row is `invalid_assets` here as in a snapshot
    #[serde(default)]
    assets: Option<Value>,
    #[serde(default)]
    project: Option<String>,
    #[serde(default)]
    within: Option<String>,
    #[serde(default)]
    asset: Option<String>,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    tools: Option<Vec<String>>,
    #[serde(default)]
    servers: Option<Vec<String>>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
    #[serde(default)]
    value: Option<String>,
    #[serde(default)]
    loopback: Option<bool>,
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

/// The request's contract version, read before anything else: `Some(1)`, `Some(2)` or `Some(3)`, `None` for anything else
/// (then the request is answered as R1 answered it: `invalid_request` or `unsupported_version`).
fn version_of(request: &str) -> Option<u16> {
    let v: Value = serde_json::from_str(request).ok()?;
    let v = u16::try_from(v.get("v")?.as_u64()?).ok()?;
    SUPPORTED_CONTRACTS.contains(&v).then_some(v)
}

/// Handle one request. See the module docs for the shapes.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return err("too_large");
    }
    match version_of(request) {
        Some(2) => handle_v2(request),
        Some(3) => handle_v3(request),
        Some(4) => handle_v4(request),
        Some(5) => handle_v5(request),
        Some(6) => handle_v6(request, handle_v5),
        Some(7) => handle_v7(request, agent_v7, |r| handle_v6(r, handle_v5)),
        Some(8) => handle_v8(
            request,
            &stateless_asset_info,
            |r| handle_v7(r, agent_v7, |r| handle_v6(r, handle_v5)),
            |r| handle_v7(r, agent_v7, |r| handle_v6(r, handle_v5)),
        ),
        _ => handle_v1(request),
    }
}

/// Contract 7: the agent ops through `agent` (stateless or a snapshot's), else the request answered as v6 answers it (`v6`). A request that repeats a key is `invalid_request`.
fn handle_v7(
    request: &str,
    agent: impl FnOnce(Value) -> String,
    v6: impl FnOnce(&str) -> String,
) -> String {
    let Some(mut req) = crate::mcp_gate::parse_strict(request) else {
        return err("invalid_request");
    };
    match req.get("op").and_then(Value::as_str) {
        Some("agent_decide" | "namespace_read_for" | "chain_decide") => agent(req),
        _ => match req.as_object_mut() {
            Some(o) => {
                o.insert("v".to_owned(), json!(6));
                v6(&req.to_string())
            }
            None => err("invalid_request"),
        },
    }
}

/// The request fields that belong to a prompt op; every other field is the world and the asset decision's. The clock
/// and the actor are never request fields.
const PROMPT_FIELDS: [&str; 13] = [
    "state", "template", "params", "base", "label", "version", "to", "selector", "vars", "content_hash", "variables",
    "ref_label", "upto",
];

/// What the host knows about one asset id.
struct AssetInfo {
    namespace: Option<String>,
    registered_tool: bool,
}

/// A stateless request's own `assets` and `registry` rows.
fn stateless_asset_info(req: &Value, id: &str) -> AssetInfo {
    let namespace = req
        .get("assets")
        .and_then(Value::as_array)
        .and_then(|rows| rows.iter().find(|r| r.get("id").and_then(Value::as_str) == Some(id)))
        .and_then(|r| r.get("namespace").and_then(Value::as_str))
        .map(str::to_owned);
    let registered_tool = req
        .get("registry")
        .and_then(Value::as_array)
        .is_some_and(|rows| rows.iter().any(|r| r.get("asset_id").and_then(Value::as_str) == Some(id)));
    AssetInfo { namespace, registered_tool }
}

/// Contract 8: the prompt ops through `prompt_op`, every other request answered as `v7` answers it (the version
/// rewritten to 7). A request that repeats a key is `invalid_request`.
fn handle_v8(
    request: &str,
    info: &dyn Fn(&Value, &str) -> AssetInfo,
    v7_ops: impl FnOnce(&str) -> String,
    v7_auth: impl FnOnce(&str) -> String,
) -> String {
    let Some(mut req) = crate::mcp_gate::parse_strict(request) else {
        return err("invalid_request");
    };
    match req.get("op").and_then(Value::as_str) {
        Some(op) if crate::prompts::PROMPT_OPS.contains(&op) => prompt_op(req, info, v7_auth),
        _ => match req.as_object_mut() {
            Some(o) => {
                o.insert("v".to_owned(), json!(7));
                v7_ops(&req.to_string())
            }
            None => err("invalid_request"),
        },
    }
}

/// Contract 8 prompt ops (`prompt_version`, `prompt_label`, `prompt_rollback`, `prompt_resolve`, `prompt_render`).
/// The prompt is an asset (`asset`) in a namespace, so the one policy engine decides first: an `asset_decide` at
/// `manage` for changes and `read` for resolving and rendering, over the same world fields, answered by `v7`. A
/// denial is `{"ok": true, "allowed": false, "reason"}` and nothing is computed. After an allow: an asset that is a
/// registered tool or MCP server is `not_a_prompt`; the state must be bound to that asset (and namespace)
/// (`state_asset_mismatch`). The audit actor is the chain's first link (or the principal), the whole chain and the
/// workspace are recorded, and the time is the server's clock; none of them is a request field.
fn prompt_op(req: Value, info: &dyn Fn(&Value, &str) -> AssetInfo, v7: impl FnOnce(&str) -> String) -> String {
    let Value::Object(mut auth) = req else {
        return err("invalid_request");
    };
    let op = match auth.remove("op") {
        Some(Value::String(op)) => op,
        _ => return err("invalid_request"),
    };
    let mut prompt = serde_json::Map::new();
    for k in PROMPT_FIELDS {
        if let Some(v) = auth.remove(k) {
            prompt.insert(k.to_owned(), v);
        }
    }
    if auth.contains_key("need") || auth.contains_key("actor") || auth.contains_key("at_ms") {
        return err("invalid_request");
    }
    if auth.contains_key("principal") && auth.contains_key("chain") {
        return err("invalid_request");
    }
    let chain: Vec<String> = match (auth.get("principal"), auth.get("chain")) {
        (Some(p), None) => p.get("sub").and_then(Value::as_str).map(str::to_owned).into_iter().collect(),
        (None, Some(Value::Array(c))) => c
            .iter()
            .filter_map(|l| l.get("sub").and_then(Value::as_str).map(str::to_owned))
            .collect(),
        _ => Vec::new(),
    };
    let Some(sub) = chain.first().cloned() else {
        return err("missing_principal");
    };
    let write = op != "prompt_resolve" && op != "prompt_render";
    let whole = Value::Object(auth.clone());
    let asset = auth.get("asset").and_then(Value::as_str).map(str::to_owned);
    let workspace = auth.get("workspace").and_then(Value::as_str).map(str::to_owned);
    auth.insert("op".into(), json!("asset_decide"));
    auth.insert("need".into(), json!(if write { "manage" } else { "read" }));
    let answer: Value = match serde_json::from_str(&v7(&Value::Object(auth).to_string())) {
        Ok(a) => a,
        Err(_) => return err("engine_error"),
    };
    if answer["ok"] != json!(true) {
        return answer.to_string();
    }
    if answer["allowed"] != json!(true) {
        return json!({"ok": true, "allowed": false, "reason": answer["reason"]}).to_string();
    }
    let (Some(asset), Some(workspace)) = (asset, workspace) else {
        return err("engine_error");
    };
    let known = info(&whole, &asset);
    if known.registered_tool {
        return json!({"ok": false, "error": "not_a_prompt"}).to_string();
    }
    let ctx = crate::prompts::Ctx {
        asset: &asset,
        namespace: known.namespace.as_deref(),
        workspace: &workspace,
        actor: &sub,
        chain: &chain,
        now_ms: crate::prompts::now_ms(),
    };
    match crate::prompts::apply(&op, &Value::Object(prompt), &ctx) {
        Ok(Value::Object(mut m)) => {
            m.insert("ok".into(), json!(true));
            m.insert("allowed".into(), json!(true));
            m.insert("reason".into(), answer["reason"].clone());
            Value::Object(m).to_string()
        }
        Ok(_) => err("engine_error"),
        Err(e) => {
            let mut out = json!({"ok": false, "error": e.code, "detail": e.detail});
            if let Some(n) = e.duplicate_of {
                out["duplicate_of"] = json!(n);
            }
            out.to_string()
        }
    }
}

/// A stateless v7 agent request: v5's world fields plus the agent fields.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RequestV7Agent {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    workspaces: Vec<Workspace>,
    #[serde(default)]
    bindings: Vec<Binding>,
    #[serde(default)]
    registry: Vec<ToolReg>,
    #[serde(default)]
    unregistered: Unregistered,
    #[serde(default)]
    projects: Option<Vec<Project>>,
    #[serde(default)]
    assets: Option<Value>,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    asset: Option<String>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    agent_state: Option<Value>,
    #[serde(default)]
    agents: Option<Vec<Value>>,
}

/// A v7 agent request against a snapshot: the agent fields only.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotRequestV7Agent {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    asset: Option<String>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    agent_state: Option<Value>,
    #[serde(default)]
    agents: Option<Vec<Value>>,
}

/// The per-request fields of a v7 agent op.
struct AgentQuery {
    op: String,
    principal: Option<Principal2>,
    chain: Option<Vec<Principal2>>,
    workspace: Option<String>,
    asset: Option<String>,
    scope: Option<String>,
    agent_state: Option<Value>,
    agents: Option<Vec<Value>>,
}

/// A stateless v7 agent request: the world validated as v5 validates it, then [`agent_answer`].
fn agent_v7(req: Value) -> String {
    let req: RequestV7Agent = match serde_json::from_value(req) {
        Ok(r) => r,
        Err(_) => return err("invalid_request"),
    };
    let Some(mode) = req.mode else {
        return err("missing_mode");
    };
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    let w = match Workspaces::build(req.workspaces, req.bindings, &h) {
        Ok(w) => w,
        Err(code) => return err(code),
    };
    let r = match Registry::build(req.registry, req.unregistered, &h) {
        Ok(r) => r,
        Err(code) => return err(code),
    };
    if let Err(code) = Projects::build(req.projects.unwrap_or_default(), &w) {
        return err(code);
    }
    let a = match assets_of(req.assets, &h) {
        Ok(a) => a,
        Err(code) => return err(code),
    };
    if let Err(code) = agree(&r, &a) {
        return err(code);
    }
    let q = AgentQuery {
        op: req.op,
        principal: req.principal,
        chain: req.chain,
        workspace: req.workspace,
        asset: req.asset,
        scope: req.scope,
        agent_state: req.agent_state,
        agents: req.agents,
    };
    agent_answer(mode, &h, &w, &a, q)
}

/// `agent_decide` or `namespace_read_for` over a validated world.
fn agent_answer(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    q: AgentQuery,
) -> String {
    if q.op == "chain_decide" {
        return respond(chain_decide_answer(mode, h, w, a, q));
    }
    if q.agents.is_some() {
        return err("invalid_request");
    }
    let chain = match (q.principal, q.chain) {
        (Some(p), None) => vec![p],
        (None, Some(c)) => c,
        (Some(_), Some(_)) => return err("invalid_request"),
        (None, None) => return err("missing_principal"),
    };
    let Some(workspace) = q.workspace else {
        return err("missing_workspace");
    };
    let out: Result<Value, &str> = if q.op == "agent_decide" {
        agent_decide_answer(
            mode,
            h,
            w,
            a,
            &workspace,
            q.asset,
            q.agent_state,
            q.scope,
            &chain,
        )
    } else {
        namespace_read_answer(
            mode,
            h,
            w,
            &workspace,
            q.asset,
            q.agent_state,
            q.scope,
            &chain,
        )
    };
    respond(out)
}

#[allow(clippy::too_many_arguments)]
fn agent_decide_answer(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    workspace: &str,
    asset: Option<String>,
    state: Option<Value>,
    scope: Option<String>,
    chain: &[Principal2],
) -> Result<Value, &'static str> {
    if scope.is_some() {
        return Err("invalid_request");
    }
    let asset = asset.ok_or("missing_asset")?;
    let state = state.ok_or("missing_agent_state")?;
    let state: AgentState = serde_json::from_value(state).map_err(|_| "invalid_agent_state")?;
    state.validate()?;
    let d: AgentDecision = agent_decide(mode, h, w, a, workspace, &asset, &state, chain);
    Ok(json!(d))
}

/// `chain_decide`: the whole chain (never a principal), one gateway state (or null) per link, nothing else.
fn chain_decide_answer(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    q: AgentQuery,
) -> Result<Value, &'static str> {
    if q.principal.is_some() || q.asset.is_some() || q.agent_state.is_some() || q.scope.is_some() {
        return Err("invalid_request");
    }
    let chain = q.chain.ok_or("missing_principal")?;
    let workspace = q.workspace.ok_or("missing_workspace")?;
    let raw = q.agents.ok_or("missing_agents")?;
    let mut agents = Vec::with_capacity(raw.len());
    for v in raw {
        if v.is_null() {
            agents.push(None);
            continue;
        }
        let state: AgentState = serde_json::from_value(v).map_err(|_| "invalid_agent_state")?;
        state.validate()?;
        agents.push(Some(state));
    }
    Ok(json!(chain_decide(
        mode, h, w, a, &workspace, &chain, &agents
    )))
}

#[allow(clippy::too_many_arguments)]
fn namespace_read_answer(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    asset: Option<String>,
    state: Option<Value>,
    scope: Option<String>,
    chain: &[Principal2],
) -> Result<Value, &'static str> {
    if asset.is_some() || state.is_some() {
        return Err("invalid_request");
    }
    let scope = scope.ok_or("missing_scope")?;
    let [p] = chain else {
        return Err("chain_not_supported");
    };
    Ok(json!(namespace_read_for(mode, h, w, workspace, p, &scope)))
}

/// Contract 6: the MCP ops (stateless, the same with or without a snapshot), else the request answered as v5 answers
/// it (`v5`, stateless or a snapshot's). A request that repeats a key is `invalid_request`.
fn handle_v6(request: &str, v5: impl FnOnce(&str) -> String) -> String {
    let Some(mut req) = crate::mcp_gate::parse_strict(request) else {
        return err("invalid_request");
    };
    match req.get("op").and_then(Value::as_str) {
        Some("mcp_snapshot" | "mcp_diff") => crate::mcp_gate::handle_op(&req),
        _ => match req.as_object_mut() {
            Some(o) => {
                o.insert("v".to_owned(), json!(5));
                v5(&req.to_string())
            }
            None => err("invalid_request"),
        },
    }
}

/// R1's `handle`, unchanged: every request that is not a well-formed v2 request gets exactly R1's answer.
fn handle_v1(request: &str) -> String {
    let req: RequestV1 = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return err("invalid_request"),
    };
    if req.v != 1 {
        return err("unsupported_version");
    }
    if req.op == "mode" {
        return mode_op(req.value.as_deref(), req.loopback, req.workspaces.as_deref());
    }
    let Some(mode) = req.mode else {
        return err("missing_mode");
    };
    let Some(who) = req.principal else {
        return err("missing_principal");
    };
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    dispatch(mode, &h, &req.op, &who, req.scope.as_deref(), req.need)
}

fn mode_op(value: Option<&str>, loopback: Option<bool>, workspaces: Option<&str>) -> String {
    let Some(loopback) = loopback else {
        return err("missing_loopback");
    };
    match resolve_mode(value, loopback) {
        Ok(r) => {
            let mut out = json!({"ok": true, "mode": r.mode, "warning": r.warning});
            if let Some(raw) = workspaces {
                // only a request that names CC_LOCAL_WORKSPACES (even empty) gets the extra fact: the R1 answer to
                // a plain `mode` request stays byte for byte what it was
                out["workspaces_enabled"] = json!(workspaces_enabled(r.mode, Some(raw)));
            }
            out.to_string()
        }
        Err(e) => err(e.code()),
    }
}

fn handle_v2(request: &str) -> String {
    if let Some(answer) = token_op(request) {
        return answer;
    }
    let req: RequestV2 = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return err("invalid_request"),
    };
    if req.op == "mode" {
        return mode_op(req.value.as_deref(), req.loopback, None);
    }
    let Some(mode) = req.mode else {
        return err("missing_mode");
    };
    let chain = match links(req.principal, req.chain) {
        Ok(c) => c,
        Err(code) => return err(code),
    };
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    let w = match Workspaces::build(req.workspaces, req.bindings, &h) {
        Ok(w) => w,
        Err(code) => return err(code),
    };
    let q = V2Query {
        op: &req.op,
        chain: &chain,
        workspace: req.workspace.as_deref(),
        scope: req.scope.as_deref(),
        need: req.need,
    };
    dispatch_v2(mode, &h, &w, &q)
}

fn handle_v3(request: &str) -> String {
    if let Some(answer) = token_op(request) {
        return answer;
    }
    let req: RequestV3 = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return err("invalid_request"),
    };
    if req.op == "mode" {
        return mode_op(req.value.as_deref(), req.loopback, None);
    }
    let Some(mode) = req.mode else {
        return err("missing_mode");
    };
    let chain = match tool_links(&req.op, req.principal, req.chain) {
        Ok(c) => c,
        Err(code) => return err(code),
    };
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    let w = match Workspaces::build(req.workspaces, req.bindings, &h) {
        Ok(w) => w,
        Err(code) => return err(code),
    };
    let r = match Registry::build(req.registry, req.unregistered, &h) {
        Ok(r) => r,
        Err(code) => return err(code),
    };
    let q = V2Query {
        op: &req.op,
        chain: &chain,
        workspace: req.workspace.as_deref(),
        scope: req.scope.as_deref(),
        need: req.need,
    };
    dispatch_v3(
        mode,
        &h,
        &w,
        &r,
        &q,
        req.tools.as_deref(),
        req.servers.as_deref(),
    )
}

fn handle_v4(request: &str) -> String {
    if let Some(answer) = token_op(request) {
        return answer;
    }
    let req: RequestV4 = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return err("invalid_request"),
    };
    if req.op == "mode" {
        return mode_op(req.value.as_deref(), req.loopback, None);
    }
    let Some(mode) = req.mode else {
        return err("missing_mode");
    };
    let chain = match tool_links(&req.op, req.principal, req.chain) {
        Ok(c) => c,
        Err(code) => return err(code),
    };
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    let w = match Workspaces::build(req.workspaces, req.bindings, &h) {
        Ok(w) => w,
        Err(code) => return err(code),
    };
    let r = match Registry::build(req.registry, req.unregistered, &h) {
        Ok(r) => r,
        Err(code) => return err(code),
    };
    let projects = match Projects::build(req.projects.unwrap_or_default(), &w) {
        Ok(p) => p,
        Err(code) => return err(code),
    };
    let q = V2Query {
        op: &req.op,
        chain: &chain,
        workspace: req.workspace.as_deref(),
        scope: req.scope.as_deref(),
        need: req.need,
    };
    dispatch_v4(
        mode,
        &h,
        &w,
        &r,
        &projects,
        &q,
        req.project.as_deref(),
        req.within.as_deref(),
        req.tools.as_deref(),
        req.servers.as_deref(),
    )
}

fn handle_v5(request: &str) -> String {
    if let Some(answer) = token_op(request) {
        return answer;
    }
    let req: RequestV5 = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return err("invalid_request"),
    };
    if req.op == "mode" {
        return mode_op(req.value.as_deref(), req.loopback, None);
    }
    let Some(mode) = req.mode else {
        return err("missing_mode");
    };
    let chain = match tool_links(&req.op, req.principal, req.chain) {
        Ok(c) => c,
        Err(code) => return err(code),
    };
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    let w = match Workspaces::build(req.workspaces, req.bindings, &h) {
        Ok(w) => w,
        Err(code) => return err(code),
    };
    let r = match Registry::build(req.registry, req.unregistered, &h) {
        Ok(r) => r,
        Err(code) => return err(code),
    };
    let projects = match Projects::build(req.projects.unwrap_or_default(), &w) {
        Ok(p) => p,
        Err(code) => return err(code),
    };
    let assets = match assets_of(req.assets, &h) {
        Ok(a) => a,
        Err(code) => return err(code),
    };
    if let Err(code) = agree(&r, &assets) {
        return err(code);
    }
    let q = V2Query {
        op: &req.op,
        chain: &chain,
        workspace: req.workspace.as_deref(),
        scope: req.scope.as_deref(),
        need: req.need,
    };
    let world = World {
        mode,
        h: &h,
        w: &w,
        r: &r,
        p: &projects,
        a: &assets,
    };
    let extra = V5Fields {
        project: req.project.as_deref(),
        within: req.within.as_deref(),
        asset: req.asset.as_deref(),
        tools: req.tools.as_deref(),
        servers: req.servers.as_deref(),
    };
    dispatch_v5(&world, &q, &extra)
}

/// A v5 request's `assets` rows, validated as a snapshot's `assets` part is (`invalid_assets`).
fn assets_of(rows: Option<Value>, h: &Hierarchy) -> Result<Assets, &'static str> {
    let rows: Vec<AssetRef> = match rows {
        None => Vec::new(),
        Some(v) => serde_json::from_value(v).map_err(|_| "invalid_assets")?,
    };
    Assets::build(rows, h)
}

/// The registry and the assets part must agree on where an asset lives: a registry asset listed in the assets part
/// under another namespace refuses the snapshot (`invalid_assets`; fail closed).
fn agree(r: &Registry, a: &Assets) -> Result<(), &'static str> {
    let clash = r
        .homes()
        .any(|(id, home)| a.namespace_of(id).is_some_and(|ns| ns != home));
    if clash {
        Err("invalid_assets")
    } else {
        Ok(())
    }
}

/// Everything a v5 request is decided over.
struct World<'a> {
    mode: InstallMode,
    h: &'a Hierarchy,
    w: &'a Workspaces,
    r: &'a Registry,
    p: &'a Projects,
    a: &'a Assets,
}

/// The per-request fields of contracts 3 to 5 beyond [`V2Query`].
struct V5Fields<'a> {
    project: Option<&'a str>,
    within: Option<&'a str>,
    asset: Option<&'a str>,
    tools: Option<&'a [String]>,
    servers: Option<&'a [String]>,
}

/// Contract 5: `asset_decide`, `assets_visible`, and `visible` / `ws_visible` / `tree` / `tool_filter` /
/// `server_filter` with asset grants; every other op answered as v4 answers it.
fn dispatch_v5(x: &World, q: &V2Query, f: &V5Fields) -> String {
    let (mode, h, w, a) = (x.mode, x.h, x.w, x.a);
    let workspace = || q.workspace.ok_or("missing_workspace");
    let scope = || q.scope.ok_or("missing_scope");
    let need = || q.need.ok_or("missing_need");
    let one = || match q.chain {
        [p] => Ok(p),
        _ => Err("chain_not_supported"),
    };
    let out: Result<Value, &str> = match q.op {
        "asset_decide" => workspace().and_then(|ws| {
            let asset = f.asset.ok_or("missing_asset")?;
            let n = need()?;
            Ok(json!(asset_decide(mode, h, w, a, ws, asset, n, q.chain)))
        }),
        "assets_visible" => workspace().and_then(|ws| {
            let s = scope()?;
            let n = need()?;
            Ok(json!(assets_visible(mode, h, w, a, ws, s, n, q.chain)))
        }),
        "ws_visible" => workspace().and_then(|ws| {
            let n = need()?;
            Ok(json!(ws_visible_v5(mode, h, w, a, ws, q.scope, n, q.chain)))
        }),
        "visible" => one().and_then(|p| {
            let s = scope()?;
            let n = need()?;
            Ok(json!(visible_v5(mode, h, a, &p.as_v1(), s, n)))
        }),
        "tree" => one().map(|p| json!(tree_v5(mode, h, a, &p.as_v1()))),
        "tool_filter" | "server_filter" => {
            return dispatch_filters(
                mode,
                h,
                w,
                x.r,
                q,
                f.tools,
                f.servers,
                (tool_filter_v5, server_filter_v5),
            );
        }
        _ => {
            return dispatch_v4(
                mode, h, w, x.r, x.p, q, f.project, f.within, f.tools, f.servers,
            );
        }
    };
    respond(out)
}

/// The chain a v3 request acts for: as [`links`], except that `tool_filter` and `server_filter` also take `"chain": []` (an
/// unattributed request: nothing registered passes).
fn tool_links(
    op: &str,
    principal: Option<Principal2>,
    chain: Option<Vec<Principal2>>,
) -> Result<Vec<Principal2>, &'static str> {
    match (op, &principal, &chain) {
        ("tool_filter" | "server_filter", None, Some(c)) if c.is_empty() => Ok(Vec::new()),
        _ => links(principal, chain),
    }
}

/// Contract 3: `tool_filter` and `server_filter`, else every v2 op answered as v2 answers it.
fn dispatch_v3(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    q: &V2Query,
    tools: Option<&[String]>,
    servers: Option<&[String]>,
) -> String {
    match q.op {
        "tool_filter" | "server_filter" => dispatch_filters(
            mode,
            h,
            w,
            r,
            q,
            tools,
            servers,
            (tool_filter, server_filter),
        ),
        _ => dispatch_v2(mode, h, w, q),
    }
}

/// `tool_filter` or `server_filter` (`q.op`) through the given filters (contracts 3-4, or 5 with asset grants).
#[allow(clippy::too_many_arguments)]
fn dispatch_filters(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    q: &V2Query,
    tools: Option<&[String]>,
    servers: Option<&[String]>,
    (tool, server): (FilterFn, FilterFn),
) -> String {
    let (filter, keys, missing) = if q.op == "tool_filter" {
        (tool, tools, "missing_tools")
    } else {
        (server, servers, "missing_servers")
    };
    let Some(workspace) = q.workspace else {
        return err("missing_workspace");
    };
    let Some(keys) = keys else {
        return err(missing);
    };
    respond(Ok(json!(filter(mode, h, w, r, workspace, q.chain, keys))))
}

/// Contract 4: `prj_enter`, `prj_decide` and `projects_of`, else every v3 op answered as v3 answers it.
#[allow(clippy::too_many_arguments)]
fn dispatch_v4(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    p: &Projects,
    q: &V2Query,
    project: Option<&str>,
    within: Option<&str>,
    tools: Option<&[String]>,
    servers: Option<&[String]>,
) -> String {
    let chain = q.chain;
    match q.op {
        "prj_enter" => {
            let Some(project) = project else {
                return err("missing_project");
            };
            let d = prj_enter(mode, w, p, project, within, chain);
            respond(Ok(
                json!({"allowed": d.allowed, "reason": d.reason, "chain_failed": d.chain_failed}),
            ))
        }
        "prj_decide" => {
            let Some(project) = project else {
                return err("missing_project");
            };
            let Some(scope) = q.scope else {
                return err("missing_scope");
            };
            let Some(need) = q.need else {
                return err("missing_need");
            };
            respond(Ok(json!(prj_decide(
                mode, h, w, p, project, within, scope, need, chain
            ))))
        }
        "projects_of" => {
            let Some(who) = chain.last() else {
                return err("missing_principal");
            };
            respond(Ok(json!({"projects": projects_of(mode, w, p, who)})))
        }
        _ => dispatch_v3(mode, h, w, r, q, tools, servers),
    }
}

type FilterFn = fn(
    InstallMode,
    &Hierarchy,
    &Workspaces,
    &Registry,
    &str,
    &[Principal2],
    &[String],
) -> crate::tools::ToolFilter;

/// The chain a v2 request acts for: `principal` (a chain of one) or `chain`, never both; validated.
fn links(
    principal: Option<Principal2>,
    chain: Option<Vec<Principal2>>,
) -> Result<Vec<Principal2>, &'static str> {
    let chain = match (principal, chain) {
        (Some(p), None) => vec![p],
        (None, Some(c)) => c,
        (Some(_), Some(_)) => return Err("invalid_request"),
        (None, None) => return Err("missing_principal"),
    };
    validate_chain(&chain)?;
    Ok(chain)
}

fn respond(out: Result<Value, &str>) -> String {
    match out {
        Ok(Value::Object(mut m)) => {
            m.insert("ok".into(), Value::Bool(true));
            Value::Object(m).to_string()
        }
        Ok(v) => json!({"ok": true, "nodes": v}).to_string(),
        Err(code) => err(code),
    }
}

fn dispatch(
    mode: InstallMode,
    h: &Hierarchy,
    op: &str,
    who: &Principal,
    scope: Option<&str>,
    need: Option<Privilege>,
) -> String {
    let scope = || scope.ok_or("missing_scope");
    let need = || need.ok_or("missing_need");
    let out: Result<Value, &str> = match op {
        "decide" => scope().and_then(|s| need().map(|n| json!(decide(mode, h, who, s, n)))),
        "visible" => {
            scope().and_then(|s| need().map(|n| json!(visible_namespaces(mode, h, who, s, n))))
        }
        "effective" => scope().map(|s| json!(effective(mode, h, who, s))),
        "tree" => Ok(json!(tree(mode, h, who))),
        _ => Err("unknown_op"),
    };
    respond(out)
}

struct V2Query<'a> {
    op: &'a str,
    chain: &'a [Principal2],
    workspace: Option<&'a str>,
    scope: Option<&'a str>,
    need: Option<Privilege>,
}

const V1_OPS: [&str; 4] = ["decide", "visible", "effective", "tree"];

fn dispatch_v2(mode: InstallMode, h: &Hierarchy, w: &Workspaces, q: &V2Query) -> String {
    let one = || match q.chain {
        [p] => Ok(p),
        _ => Err("chain_not_supported"),
    };
    if V1_OPS.contains(&q.op) {
        return match one() {
            Ok(p) => dispatch(mode, h, q.op, &p.as_v1(), q.scope, q.need),
            Err(code) => err(code),
        };
    }
    let workspace = || q.workspace.ok_or("missing_workspace");
    let scope = || q.scope.ok_or("missing_scope");
    let need = || q.need.ok_or("missing_need");
    let out: Result<Value, &str> = match q.op {
        "ws_decide" => workspace().and_then(|ws| {
            let s = scope()?;
            let n = need()?;
            Ok(json!(ws_decide(mode, h, w, ws, s, n, q.chain)))
        }),
        "ws_visible" => workspace().and_then(|ws| {
            let n = need()?;
            Ok(json!(ws_visible(mode, h, w, ws, q.scope, n, q.chain)))
        }),
        "workspaces" => one().map(|p| json!({"workspaces": workspaces_of(mode, w, p)})),
        "ws_admin" => {
            workspace().and_then(|ws| one().map(|p| json!({"admin": ws_admin(mode, w, ws, p)})))
        }
        "catalog_where" => workspace().and_then(|ws| {
            let c = scope()?;
            one().map(|p| json!({"where": catalog_where(mode, w, c, ws, p)}))
        }),
        _ => Err("unknown_op"),
    };
    respond(out)
}

const TOKEN_OPS: [&str; 2] = ["token_parse", "token_check"];

#[derive(Deserialize)]
struct OpOf {
    #[serde(default)]
    op: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TokenRequest {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    token: Option<String>,
    #[serde(default)]
    facts: Option<TokenFacts>,
    #[serde(default)]
    now: Option<i64>,
}

/// The answer to a v2 `token_parse` / `token_check` request; `None` when the request is another op. The token is
/// never part of an answer, whatever the input.
fn token_op(request: &str) -> Option<String> {
    let op = serde_json::from_str::<OpOf>(request).ok()?.op?;
    if !TOKEN_OPS.contains(&op.as_str()) {
        return None;
    }
    let Ok(req) = serde_json::from_str::<TokenRequest>(request) else {
        return Some(err("invalid_request"));
    };
    let token = req.token.as_deref().unwrap_or("");
    Some(match req.op.as_str() {
        "token_parse" => match token_parse(token) {
            Ok(id) => json!({"ok": true, "token_id": id}).to_string(),
            Err(_) => err(INVALID_CREDENTIAL),
        },
        _ => match req.now {
            None => err("missing_now"),
            Some(now) => {
                let c = token_check(token, req.facts.as_ref(), now);
                json!({"ok": true, "allowed": c.allowed, "reason": c.reason, "token_id": c.token_id})
                    .to_string()
            }
        },
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotRequest {
    v: u16,
    op: String,
    principal: Principal,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotRequestV2 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotRequestV3 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    tools: Option<Vec<String>>,
    #[serde(default)]
    servers: Option<Vec<String>>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotRequestV4 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    project: Option<String>,
    // `within` added before contract 4 shipped in a tag
    #[serde(default)]
    within: Option<String>,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    tools: Option<Vec<String>>,
    #[serde(default)]
    servers: Option<Vec<String>>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotRequestV5 {
    #[allow(dead_code)]
    v: u16,
    op: String,
    #[serde(default)]
    project: Option<String>,
    #[serde(default)]
    within: Option<String>,
    #[serde(default)]
    asset: Option<String>,
    #[serde(default)]
    principal: Option<Principal2>,
    #[serde(default)]
    chain: Option<Vec<Principal2>>,
    #[serde(default)]
    workspace: Option<String>,
    #[serde(default)]
    tools: Option<Vec<String>>,
    #[serde(default)]
    servers: Option<Vec<String>>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    need: Option<Privilege>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AssetsInput {
    #[serde(default)]
    assets: Vec<AssetRef>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolsInput {
    #[serde(default)]
    registry: Vec<ToolReg>,
    #[serde(default)]
    unregistered: Unregistered,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WorkspacesInput {
    #[serde(default)]
    workspaces: Vec<Workspace>,
    #[serde(default)]
    bindings: Vec<Binding>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProjectsInput {
    #[serde(default)]
    projects: Vec<Project>,
}

/// A validated hierarchy, its workspaces and its tool registry in one mode, tagged with the host's hierarchy
/// version.
#[derive(Debug, Clone)]
pub struct Snapshot {
    mode: InstallMode,
    hierarchy: Hierarchy,
    workspaces: Workspaces,
    tools: Registry,
    projects: Projects,
    assets: Assets,
    version: u64,
    /// Capability governance facts (G1); `None` decides exactly as before G1.
    governance: Option<crate::governance::GovTable>,
}

fn parse_mode(mode: &str) -> Result<InstallMode, &'static str> {
    match mode {
        "local" => Ok(InstallMode::Local),
        "shared" => Ok(InstallMode::Shared),
        _ => Err("invalid_mode"),
    }
}

impl Snapshot {
    /// Validate `nodes_json` (a JSON array of nodes) for `mode` (`"local"` or `"shared"`), with no workspaces (every
    /// workspace op then answers `unknown_workspace` in shared mode). Errors are codes.
    pub fn from_json(mode: &str, nodes_json: &str, version: u64) -> Result<Self, &'static str> {
        Self::from_parts(mode, nodes_json, "{}", version)
    }

    /// [`Snapshot::from_json`] plus the workspaces: `workspaces_json` is
    /// `{"workspaces": [Workspace], "bindings": [Binding]}`. Errors are codes (`invalid_workspaces` for anything
    /// wrong in the workspaces).
    pub fn from_parts(
        mode: &str,
        nodes_json: &str,
        workspaces_json: &str,
        version: u64,
    ) -> Result<Self, &'static str> {
        Self::from_parts_with_tools(mode, nodes_json, workspaces_json, version, None)
    }

    /// [`Snapshot::from_parts`] plus the tool registry: `tools_json` is
    /// `{"registry": [ToolReg], "unregistered": "allow" | "withhold"}` (`None`: nothing registered, policy `allow`).
    /// Anything wrong in it refuses the snapshot with `invalid_registry` (fail closed).
    pub fn from_parts_with_tools(
        mode: &str,
        nodes_json: &str,
        workspaces_json: &str,
        version: u64,
        tools_json: Option<&str>,
    ) -> Result<Self, &'static str> {
        Self::from_parts_v4(mode, nodes_json, workspaces_json, version, tools_json, None)
    }

    /// [`Snapshot::from_parts_with_tools`] plus the projects: `projects_json` is `{"projects": [Project]}` (`None`:
    /// no projects). Anything wrong in it refuses the snapshot with `invalid_projects` (fail closed).
    pub fn from_parts_v4(
        mode: &str,
        nodes_json: &str,
        workspaces_json: &str,
        version: u64,
        tools_json: Option<&str>,
        projects_json: Option<&str>,
    ) -> Result<Self, &'static str> {
        Self::from_parts_v5(
            mode,
            nodes_json,
            workspaces_json,
            version,
            tools_json,
            projects_json,
            None,
        )
    }

    /// [`Snapshot::from_parts_v4`] plus the assets: `assets_json` is `{"assets": [{"id": "asset_…", "namespace":
    /// "ns_…"}]}` (`None`: no assets; contract 5 then knows no asset). Anything wrong in it (a malformed or repeated
    /// id, a namespace not in the hierarchy, more than [`crate::assets::MAX_ASSETS`] rows, an unknown field) refuses
    /// the snapshot with `invalid_assets` (fail closed); larger than [`MAX_ASSETS_BYTES`] is `too_large`. Only
    /// contract 5 requests use the assets: every v1-v4 answer is the same with or without them.
    pub fn from_parts_v5(
        mode: &str,
        nodes_json: &str,
        workspaces_json: &str,
        version: u64,
        tools_json: Option<&str>,
        projects_json: Option<&str>,
        assets_json: Option<&str>,
    ) -> Result<Self, &'static str> {
        let mode = parse_mode(mode)?;
        if assets_json.is_some_and(|t| t.len() > MAX_ASSETS_BYTES) {
            return Err("too_large");
        }
        if tools_json.is_some_and(|t| t.len() > MAX_REQUEST_BYTES)
            || projects_json.is_some_and(|t| t.len() > MAX_REQUEST_BYTES)
        {
            return Err("too_large");
        }
        if nodes_json.len() > MAX_REQUEST_BYTES || workspaces_json.len() > MAX_REQUEST_BYTES {
            return Err("too_large");
        }
        let nodes: Vec<Node> = serde_json::from_str(nodes_json).map_err(|_| "invalid_nodes")?;
        let hierarchy = Hierarchy::build(nodes).map_err(|e| e.code())?;
        let input: Value =
            serde_json::from_str(workspaces_json).map_err(|_| "invalid_workspaces")?;
        if !input.is_object() {
            return Err("invalid_workspaces");
        }
        let input: WorkspacesInput =
            serde_json::from_value(input).map_err(|_| "invalid_workspaces")?;
        let workspaces = Workspaces::build(input.workspaces, input.bindings, &hierarchy)?;
        let tools = match tools_json {
            None => Registry::default(),
            Some(t) => {
                let input: Value = serde_json::from_str(t).map_err(|_| "invalid_registry")?;
                if !input.is_object() {
                    return Err("invalid_registry");
                }
                let input: ToolsInput =
                    serde_json::from_value(input).map_err(|_| "invalid_registry")?;
                Registry::build(input.registry, input.unregistered, &hierarchy)?
            }
        };
        let projects = match projects_json {
            None => Projects::empty(),
            Some(t) => {
                let input: Value = serde_json::from_str(t).map_err(|_| "invalid_projects")?;
                if !input.is_object() {
                    return Err("invalid_projects");
                }
                let input: ProjectsInput =
                    serde_json::from_value(input).map_err(|_| "invalid_projects")?;
                Projects::build(input.projects, &workspaces)?
            }
        };
        let assets = match assets_json {
            None => Assets::default(),
            Some(t) => {
                let input: Value = serde_json::from_str(t).map_err(|_| "invalid_assets")?;
                if !input.is_object() {
                    return Err("invalid_assets");
                }
                let input: AssetsInput =
                    serde_json::from_value(input).map_err(|_| "invalid_assets")?;
                Assets::build(input.assets, &hierarchy)?
            }
        };
        agree(&tools, &assets)?;
        Ok(Snapshot {
            mode,
            hierarchy,
            workspaces,
            tools,
            projects,
            assets,
            version,
            governance: None,
        })
    }

    /// This snapshot with capability governance facts ([`crate::governance::GovTable::from_json`]); a `legacy`
    /// table is dropped, so a legacy snapshot is the pre-G1 snapshot. `invalid_governance` refuses the snapshot.
    pub fn with_governance(mut self, raw: &str) -> Result<Self, &'static str> {
        let t = crate::governance::GovTable::from_json(raw)?;
        self.governance = (t.mode() != crate::governance::GovMode::Legacy).then_some(t);
        Ok(self)
    }

    /// The governance facts, when governance is on (`observe` or `enforce`).
    pub fn governance(&self) -> Option<&crate::governance::GovTable> {
        self.governance.as_ref()
    }

    /// The install mode.
    pub fn mode(&self) -> InstallMode {
        self.mode
    }

    /// The host's hierarchy version this snapshot was built from.
    pub fn version(&self) -> u64 {
        self.version
    }

    /// The validated hierarchy.
    pub fn hierarchy(&self) -> &Hierarchy {
        &self.hierarchy
    }

    /// The validated workspaces and bindings.
    pub fn workspaces(&self) -> &Workspaces {
        &self.workspaces
    }

    /// The validated projects (empty unless built with [`Snapshot::from_parts_v4`]).
    pub fn projects(&self) -> &Projects {
        &self.projects
    }

    /// The tool registry and its policy.
    pub fn tools(&self) -> &Registry {
        &self.tools
    }

    /// The validated assets (empty unless built with [`Snapshot::from_parts_v5`]).
    pub fn assets(&self) -> &Assets {
        &self.assets
    }

    /// [`crate::tools::tool_filter_v5`] over this snapshot: contract 5 tool verdicts (asset grants count).
    pub fn tool_filter_v5(
        &self,
        workspace: &str,
        chain: &[Principal2],
        keys: &[String],
    ) -> crate::tools::ToolFilter {
        tool_filter_v5(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.tools,
            workspace,
            chain,
            keys,
        )
    }

    /// [`crate::tools::server_filter_v5`] over this snapshot.
    pub fn server_filter_v5(
        &self,
        workspace: &str,
        chain: &[Principal2],
        servers: &[String],
    ) -> crate::tools::ToolFilter {
        server_filter_v5(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.tools,
            workspace,
            chain,
            servers,
        )
    }

    /// [`crate::tools::tool_filter`] over this snapshot.
    pub fn tool_filter(
        &self,
        workspace: &str,
        chain: &[Principal2],
        keys: &[String],
    ) -> crate::tools::ToolFilter {
        tool_filter(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.tools,
            workspace,
            chain,
            keys,
        )
    }

    /// [`crate::tools::server_filter`] over this snapshot: the MCP servers attached whole (no tool list).
    pub fn server_filter(
        &self,
        workspace: &str,
        chain: &[Principal2],
        servers: &[String],
    ) -> crate::tools::ToolFilter {
        server_filter(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.tools,
            workspace,
            chain,
            servers,
        )
    }

    /// Handle `{"v": 1, "op", "principal", "scope", "need"}` or `{"v": 2, "op", "principal" | "chain",
    /// "workspace", "scope", "need"}` or `{"v": 3, ..., "tools"}` against this snapshot (same ops and responses as
    /// [`handle`], `mode` op excluded; the token ops answer as [`handle`] does, independent of the snapshot;
    /// `tool_filter` uses this snapshot's registry; v4 adds `project` / `within`, v5 `asset` and the snapshot's assets).
    pub fn handle(&self, request: &str) -> String {
        if request.len() > MAX_REQUEST_BYTES {
            return err("too_large");
        }
        match version_of(request) {
            Some(2) => return self.handle_v2(request),
            Some(3) => return self.handle_v3(request),
            Some(4) => return self.handle_v4(request),
            Some(5) => return self.handle_v5(request),
            Some(6) => return handle_v6(request, |r| self.handle_v5(r)),
            Some(7) => {
                return handle_v7(
                    request,
                    |r| self.agent_v7(r),
                    |r| handle_v6(r, |r| self.handle_v5(r)),
                )
            }
            Some(8) => {
                let info = |_: &Value, id: &str| AssetInfo {
                    namespace: self.assets.namespace_of(id).map(str::to_owned),
                    registered_tool: self.tools.homes().any(|(a, _)| a == id),
                };
                let v7 = |r: &str| {
                    handle_v7(
                        r,
                        |r| self.agent_v7(r),
                        |r| handle_v6(r, |r| self.handle_v5(r)),
                    )
                };
                return handle_v8(request, &info, v7, v7);
            }
            _ => {}
        }
        let req: SnapshotRequest = match serde_json::from_str(request) {
            Ok(r) => r,
            Err(_) => return err("invalid_request"),
        };
        if req.v != 1 {
            return err("unsupported_version");
        }
        dispatch(
            self.mode,
            &self.hierarchy,
            &req.op,
            &req.principal,
            req.scope.as_deref(),
            req.need,
        )
    }

    /// [`crate::agent_gate::agent_decide`] over this snapshot (contract 7).
    pub fn agent_decide(
        &self,
        workspace: &str,
        agent_asset: &str,
        state: &AgentState,
        chain: &[Principal2],
    ) -> AgentDecision {
        agent_decide(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.assets,
            workspace,
            agent_asset,
            state,
            chain,
        )
    }

    /// [`crate::agent_gate::namespace_read_for`] over this snapshot (contract 7).
    pub fn namespace_read_for(
        &self,
        workspace: &str,
        agent: &Principal2,
        namespace: &str,
    ) -> crate::workspace::WsDecision {
        namespace_read_for(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            workspace,
            agent,
            namespace,
        )
    }

    fn agent_v7(&self, req: Value) -> String {
        let req: SnapshotRequestV7Agent = match serde_json::from_value(req) {
            Ok(r) => r,
            Err(_) => return err("invalid_request"),
        };
        let q = AgentQuery {
            op: req.op,
            principal: req.principal,
            chain: req.chain,
            workspace: req.workspace,
            asset: req.asset,
            scope: req.scope,
            agent_state: req.agent_state,
            agents: req.agents,
        };
        agent_answer(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.assets,
            q,
        )
    }

    fn handle_v2(&self, request: &str) -> String {
        if let Some(answer) = token_op(request) {
            return answer;
        }
        let req: SnapshotRequestV2 = match serde_json::from_str(request) {
            Ok(r) => r,
            Err(_) => return err("invalid_request"),
        };
        let chain = match links(req.principal, req.chain) {
            Ok(c) => c,
            Err(code) => return err(code),
        };
        let q = V2Query {
            op: &req.op,
            chain: &chain,
            workspace: req.workspace.as_deref(),
            scope: req.scope.as_deref(),
            need: req.need,
        };
        dispatch_v2(self.mode, &self.hierarchy, &self.workspaces, &q)
    }

    fn handle_v3(&self, request: &str) -> String {
        if let Some(answer) = token_op(request) {
            return answer;
        }
        let req: SnapshotRequestV3 = match serde_json::from_str(request) {
            Ok(r) => r,
            Err(_) => return err("invalid_request"),
        };
        let chain = match tool_links(&req.op, req.principal, req.chain) {
            Ok(c) => c,
            Err(code) => return err(code),
        };
        let q = V2Query {
            op: &req.op,
            chain: &chain,
            workspace: req.workspace.as_deref(),
            scope: req.scope.as_deref(),
            need: req.need,
        };
        dispatch_v3(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.tools,
            &q,
            req.tools.as_deref(),
            req.servers.as_deref(),
        )
    }

    fn handle_v5(&self, request: &str) -> String {
        if let Some(answer) = token_op(request) {
            return answer;
        }
        let req: SnapshotRequestV5 = match serde_json::from_str(request) {
            Ok(r) => r,
            Err(_) => return err("invalid_request"),
        };
        let chain = match tool_links(&req.op, req.principal, req.chain) {
            Ok(c) => c,
            Err(code) => return err(code),
        };
        let q = V2Query {
            op: &req.op,
            chain: &chain,
            workspace: req.workspace.as_deref(),
            scope: req.scope.as_deref(),
            need: req.need,
        };
        let world = World {
            mode: self.mode,
            h: &self.hierarchy,
            w: &self.workspaces,
            r: &self.tools,
            p: &self.projects,
            a: &self.assets,
        };
        let extra = V5Fields {
            project: req.project.as_deref(),
            within: req.within.as_deref(),
            asset: req.asset.as_deref(),
            tools: req.tools.as_deref(),
            servers: req.servers.as_deref(),
        };
        dispatch_v5(&world, &q, &extra)
    }

    fn handle_v4(&self, request: &str) -> String {
        if let Some(answer) = token_op(request) {
            return answer;
        }
        let req: SnapshotRequestV4 = match serde_json::from_str(request) {
            Ok(r) => r,
            Err(_) => return err("invalid_request"),
        };
        let chain = match tool_links(&req.op, req.principal, req.chain) {
            Ok(c) => c,
            Err(code) => return err(code),
        };
        let q = V2Query {
            op: &req.op,
            chain: &chain,
            workspace: req.workspace.as_deref(),
            scope: req.scope.as_deref(),
            need: req.need,
        };
        dispatch_v4(
            self.mode,
            &self.hierarchy,
            &self.workspaces,
            &self.tools,
            &self.projects,
            &q,
            req.project.as_deref(),
            req.within.as_deref(),
            req.tools.as_deref(),
            req.servers.as_deref(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(v: Value) -> Value {
        serde_json::from_str(&handle(&v.to_string())).unwrap()
    }

    #[test]
    fn malformed_unknown_and_wrong_version_requests_are_errors_without_echoing_input() {
        let r: Value = serde_json::from_str(&handle(
            "{\"v\":1,\"op\":\"decide\",\"secret\":\"hunter2\"}",
        ))
        .unwrap();
        assert_eq!(r, json!({"ok": false, "error": "invalid_request"}));
        assert_eq!(
            call(json!({"v": 9, "op": "tree"}))["error"],
            "unsupported_version"
        );
        assert_eq!(
            call(
                json!({"v": 1, "op": "nope", "mode": "local", "principal": {"sub": "a", "role": "admin"}})
            )["error"],
            "unknown_op"
        );
        assert_eq!(
            handle("x".repeat(MAX_REQUEST_BYTES + 1).as_str()),
            err("too_large")
        );
    }

    #[test]
    fn decide_returns_the_decision_with_ok() {
        let r = call(json!({"v": 1, "op": "decide", "mode": "shared",
            "nodes": [{"id": "org_default", "name": "Org"}, {"id": "cat_a", "parent": "org_default", "name": "A"},
                      {"id": "ns_x", "parent": "cat_a", "name": "X"}],
            "principal": {"sub": "u", "role": "viewer", "grants": [{"scope": "cat_a", "privilege": "read"}]},
            "scope": "ns_x", "need": "read"}));
        assert_eq!(r["ok"], true);
        assert_eq!(r["allowed"], true);
        assert_eq!(r["reason"], "grant");
        assert_eq!(
            r["effective"]["source"],
            json!({"kind": "grant", "on": "cat_a", "granted": "read"})
        );
    }

    #[test]
    fn a_snapshot_decides_like_the_full_request_and_refuses_nodes_per_call() {
        let nodes = r#"[{"id":"org_default","name":"Org"},{"id":"cat_a","parent":"org_default","name":"A"},{"id":"ns_x","parent":"cat_a","name":"X"}]"#;
        let snap = Snapshot::from_json("shared", nodes, 7).unwrap();
        assert_eq!(snap.version(), 7);
        let req = json!({"v": 1, "op": "decide", "scope": "ns_x", "need": "read",
                         "principal": {"sub": "u", "role": "viewer", "grants": [{"scope": "cat_a", "privilege": "read"}]}});
        let got: Value = serde_json::from_str(&snap.handle(&req.to_string())).unwrap();
        assert_eq!(
            (got["ok"].clone(), got["allowed"].clone()),
            (json!(true), json!(true))
        );
        let with_nodes =
            json!({"v": 1, "op": "tree", "nodes": [], "principal": {"sub": "u", "role": "viewer"}});
        assert_eq!(snap.handle(&with_nodes.to_string()), err("invalid_request"));
        assert_eq!(
            Snapshot::from_json("multi", nodes, 1).unwrap_err(),
            "invalid_mode"
        );
        assert_eq!(
            Snapshot::from_json("shared", "[{\"id\":\"ns_x\",\"name\":\"X\"}]", 1).unwrap_err(),
            "bad_parent"
        );
    }

    #[test]
    fn mode_needs_the_loopback_fact() {
        assert_eq!(
            call(json!({"v": 1, "op": "mode", "value": null}))["error"],
            "missing_loopback"
        );
        assert_eq!(
            call(json!({"v": 1, "op": "mode", "value": "local", "loopback": false}))["error"],
            "local_mode_off_loopback"
        );
        assert_eq!(
            call(json!({"v": 1, "op": "mode", "value": null, "loopback": true}))["mode"],
            "local"
        );
    }

    #[test]
    fn mode_answers_whether_workspaces_are_on() {
        let plain = call(json!({"v": 1, "op": "mode", "value": null, "loopback": true}));
        assert!(plain.get("workspaces_enabled").is_none(), "a request that does not ask is answered as in R1");
        let on = call(json!({"v": 1, "op": "mode", "value": null, "loopback": true, "workspaces": ""}));
        assert_eq!(on["workspaces_enabled"], true);
        let off = call(json!({"v": 1, "op": "mode", "value": null, "loopback": true, "workspaces": "off"}));
        assert_eq!((off["mode"].as_str(), off["workspaces_enabled"].as_bool()), (Some("local"), Some(false)));
        let shared = call(json!({"v": 1, "op": "mode", "value": "shared", "loopback": true, "workspaces": "off"}));
        assert_eq!(shared["workspaces_enabled"], true);
    }

    const NODES: &str = r#"[{"id":"org_default","name":"Acme"},{"id":"cat_legacy","parent":"org_default","name":"Legacy"},{"id":"ns_unassigned","parent":"cat_legacy","name":"Unassigned"},{"id":"cat_finance","parent":"org_default","name":"Finance"},{"id":"ns_payroll","parent":"cat_finance","name":"Payroll"},{"id":"cat_support","parent":"org_default","name":"Support"},{"id":"ns_tier1","parent":"cat_support","name":"Tier 1"}]"#;
    const WORKSPACES: &str = r#"{"workspaces":[{"id":"ws_fin","name":"Finance"},{"id":"ws_sup","name":"Support"}],"bindings":[{"workspace":"ws_fin","catalog":"cat_finance"},{"workspace":"ws_fin","catalog":"cat_legacy","access":"read_only"},{"workspace":"ws_sup","catalog":"cat_support"}]}"#;

    fn analyst() -> Value {
        json!({"sub": "fin-analyst", "role": "operator",
               "grants": [{"scope": "cat_finance", "privilege": "content"},
                          {"scope": "cat_legacy", "privilege": "manage", "via": "grp_0123456789abcdef"}],
               "memberships": [{"workspace": "ws_fin", "via": "grp_0123456789abcdef"}]})
    }

    fn snap_call(s: &Snapshot, v: Value) -> Value {
        serde_json::from_str(&s.handle(&v.to_string())).unwrap()
    }

    /// The answers R1 gave (captured from the R1 build before contract 2): conformance 01-08 and edge requests,
    /// through `handle` and through a snapshot. Every one must come back byte for byte.
    #[test]
    fn a_v1_request_answers_exactly_as_r1() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/r1_answers.json")).unwrap();
        assert!(cases.len() >= 16);
        for c in &cases {
            let req = c["request"].as_str().unwrap();
            assert_eq!(handle(req), c["answer"].as_str().unwrap(), "{req}");
            if let Some(sn) = c["snapshot"].as_object() {
                let r: Value = serde_json::from_str(req).unwrap();
                let snap =
                    Snapshot::from_json(r["mode"].as_str().unwrap(), &r["nodes"].to_string(), 1)
                        .unwrap();
                let sreq = sn["request"].as_str().unwrap();
                assert_eq!(snap.handle(sreq), sn["answer"].as_str().unwrap(), "{sreq}");
            }
        }
    }

    #[test]
    fn a_v1_request_with_a_v2_field_is_invalid() {
        let base = json!({"v": 1, "op": "decide", "mode": "shared", "nodes": [],
                          "principal": {"sub": "u", "role": "viewer"}, "scope": "ns_x", "need": "read"});
        for (k, v) in [
            ("workspace", json!("ws_fin")),
            ("workspaces", json!([])),
            ("bindings", json!([])),
            ("chain", json!([])),
        ] {
            let mut r = base.clone();
            r[k] = v;
            assert_eq!(call(r)["error"], "invalid_request", "{k}");
        }
        for (k, v) in [
            ("kind", json!("user")),
            ("groups", json!([])),
            ("memberships", json!([])),
        ] {
            let mut r = base.clone();
            r["principal"][k] = v;
            assert_eq!(call(r)["error"], "invalid_request", "{k}");
        }
        let mut r = base.clone();
        r["principal"]["grants"] = json!([{"scope": "ns_x", "privilege": "read", "via": null}]);
        assert_eq!(call(r)["error"], "invalid_request");
        let snap = Snapshot::from_parts("shared", NODES, WORKSPACES, 1).unwrap();
        let r = json!({"v": 1, "op": "ws_decide", "workspace": "ws_fin",
                       "principal": {"sub": "u", "role": "viewer"}});
        assert_eq!(snap.handle(&r.to_string()), err("invalid_request"));
    }

    #[test]
    fn project_fields_are_invalid_below_contract_4_and_bad_projects_refuse_the_snapshot() {
        for v in [1, 2, 3] {
            for extra in [json!({"project": "prj_a"}), json!({"projects": []})] {
                let mut r = json!({"v": v, "op": "tree", "mode": "shared", "nodes": [],
                                   "principal": {"sub": "u", "role": "viewer"}});
                r.as_object_mut()
                    .unwrap()
                    .extend(extra.as_object().unwrap().clone());
                assert_eq!(call(r)["error"], "invalid_request", "v{v}");
            }
        }
        let bad = r#"{"projects":[{"id":"prj_a","workspace":"ws_nope","name":"A","kind":"team"}]}"#;
        for p in [bad, "[]", "{\"extra\":1}"] {
            assert_eq!(
                Snapshot::from_parts_v4("shared", NODES, WORKSPACES, 1, None, Some(p)).unwrap_err(),
                "invalid_projects"
            );
        }
        let s = Snapshot::from_parts_v4("shared", NODES, WORKSPACES, 1, None, None).unwrap();
        let r = json!({"v": 4, "op": "prj_enter", "principal": analyst()});
        assert_eq!(snap_call(&s, r)["error"], "missing_project");
    }

    #[test]
    fn v9_is_unsupported() {
        let r = json!({"v": 9, "op": "decide", "mode": "shared", "nodes": [],
                       "principal": {"sub": "u", "role": "viewer"}, "scope": "ns_x", "need": "read"});
        assert_eq!(call(r.clone())["error"], "unsupported_version");
        let snap = Snapshot::from_json("shared", NODES, 1).unwrap();
        let r = json!({"v": 9, "op": "tree", "principal": {"sub": "u", "role": "viewer"}});
        assert_eq!(snap.handle(&r.to_string()), err("unsupported_version"));
        assert_eq!(CONTRACT_VERSION, 8);
        assert_eq!(SUPPORTED_CONTRACTS, [1, 2, 3, 4, 5, 6, 7, 8]);
    }

    const ASSETS: &str = r#"{"assets":[{"id":"asset_01","namespace":"ns_payroll"},{"id":"asset_02","namespace":"ns_tier1"},{"id":"asset_03","namespace":"ns_unassigned"}]}"#;

    /// The R1 and R2 golden answers (`r1_answers.json`, `r2_answers.json`) come back byte for byte from a snapshot
    /// that also carries an `assets` part: only contract 5 reads it.
    #[test]
    fn golden_answers_are_unchanged_by_an_assets_part() {
        for file in [
            include_str!("../tests/r1_answers.json"),
            include_str!("../tests/r2_answers.json"),
        ] {
            let cases: Vec<Value> = serde_json::from_str(file).unwrap();
            for c in &cases {
                let Some(sn) = c["snapshot"].as_object() else {
                    continue;
                };
                let r: Value = serde_json::from_str(c["request"].as_str().unwrap()).unwrap();
                let nodes = r.get("nodes").cloned().unwrap_or(json!([])).to_string();
                let parts = json!({"workspaces": r.get("workspaces").cloned().unwrap_or(json!([])),
                                   "bindings": r.get("bindings").cloned().unwrap_or(json!([]))});
                let mode = r.get("mode").and_then(Value::as_str).unwrap_or("shared");
                // one asset in every namespace the request's hierarchy has
                let assets: Vec<Value> = r["nodes"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|n| n["id"].as_str())
                    .filter(|id| id.starts_with("ns_"))
                    .enumerate()
                    .map(|(i, ns)| json!({"id": format!("asset_g{i}"), "namespace": ns}))
                    .collect();
                let assets = json!({ "assets": assets }).to_string();
                let snap = Snapshot::from_parts_v5(
                    mode,
                    &nodes,
                    &parts.to_string(),
                    1,
                    None,
                    None,
                    Some(&assets),
                )
                .unwrap();
                let sreq = sn["request"].as_str().unwrap();
                assert_eq!(snap.handle(sreq), sn["answer"].as_str().unwrap(), "{sreq}");
            }
        }
    }

    /// Below contract 5 the request structs refuse the v5 fields (`assets`, `asset`), statelessly and against a
    /// snapshot that holds assets; the v5 ops are unknown below 5. A v5 snapshot request never carries `assets`
    /// (they belong to the snapshot).
    #[test]
    fn asset_fields_are_invalid_below_contract_5_and_in_snapshot_requests() {
        let nodes: Value = serde_json::from_str(NODES).unwrap();
        let parts: Value = serde_json::from_str(WORKSPACES).unwrap();
        let base = |v: u16| {
            if v == 1 {
                return json!({"v": 1, "op": "decide", "mode": "shared", "nodes": nodes,
                               "principal": {"sub": "u", "role": "viewer"}, "scope": "ns_payroll", "need": "read"});
            }
            json!({"v": v, "op": "ws_decide", "mode": "shared", "nodes": nodes,
                   "workspaces": parts["workspaces"], "bindings": parts["bindings"], "chain": [analyst()],
                   "workspace": "ws_fin", "scope": "ns_payroll", "need": "read"})
        };
        for v in [1, 2, 3, 4] {
            assert_eq!(call(base(v))["ok"], true, "v{v}");
            for (k, val) in [
                (
                    "assets",
                    json!([{"id": "asset_01", "namespace": "ns_payroll"}]),
                ),
                ("asset", json!("asset_01")),
            ] {
                let mut r = base(v);
                r[k] = val;
                assert_eq!(call(r)["error"], "invalid_request", "v{v} {k}");
            }
        }
        let mut r = base(4);
        r["op"] = json!("asset_decide");
        assert_eq!(call(r)["error"], "unknown_op");
        let mut r = base(4);
        r["op"] = json!("assets_visible");
        assert_eq!(call(r)["error"], "unknown_op");
        let snap = Snapshot::from_parts_v5(
            "shared",
            NODES,
            WORKSPACES,
            1,
            Some(TOOLS),
            None,
            Some(ASSETS),
        )
        .unwrap();
        assert_eq!(snap.assets().len(), 3);
        let one = json!({"op": "ws_decide", "principal": analyst(), "workspace": "ws_fin",
                         "scope": "ns_payroll", "need": "read"});
        for v in [2, 3, 4] {
            let mut r = one.clone();
            r["v"] = json!(v);
            assert_eq!(snap_call(&snap, r.clone())["allowed"], true, "v{v}");
            r["asset"] = json!("asset_01");
            assert_eq!(snap_call(&snap, r)["error"], "invalid_request", "v{v}");
        }
        let mut r = one.clone();
        r["v"] = json!(5);
        r["assets"] = json!([]);
        assert_eq!(snap_call(&snap, r)["error"], "invalid_request");
        let mut r = one.clone();
        r["v"] = json!(4);
        r["op"] = json!("asset_decide");
        r["asset"] = json!("asset_01");
        assert_eq!(snap_call(&snap, r)["error"], "invalid_request");
        let mut r = one;
        r["v"] = json!(5);
        r["op"] = json!("asset_decide");
        r["asset"] = json!("asset_01");
        assert_eq!(snap_call(&snap, r.clone())["allowed"], true);
        r.as_object_mut().unwrap().remove("asset");
        assert_eq!(snap_call(&snap, r.clone())["error"], "missing_asset");
        r.as_object_mut().unwrap().remove("workspace");
        assert_eq!(snap_call(&snap, r)["error"], "missing_workspace");
    }

    #[test]
    fn a_bad_assets_part_refuses_the_snapshot() {
        let ok =
            |a: &str| Snapshot::from_parts_v5("shared", NODES, WORKSPACES, 1, None, None, Some(a));
        assert!(ok(r#"{"assets":[]}"#).is_ok());
        assert!(ok("{}").is_ok());
        for bad in [
            "[]",
            "null",
            "not json",
            r#"{"assets":[{"id":"asset_01","namespace":"ns_gone"}]}"#,
            r#"{"assets":[{"id":"asset_01","namespace":"cat_finance"}]}"#,
            r#"{"assets":[{"id":"Asset_01","namespace":"ns_payroll"}]}"#,
            r#"{"assets":[{"id":"asset_01","namespace":"ns_payroll"},{"id":"asset_01","namespace":"ns_payroll"}]}"#,
            r#"{"assets":[{"id":"asset_01","namespace":"ns_payroll","x":1}]}"#,
            r#"{"assets":[{"id":"asset_01"}]}"#,
            r#"{"assets":[],"extra":1}"#,
        ] {
            assert_eq!(ok(bad).unwrap_err(), "invalid_assets", "{bad}");
        }
        let huge = "x".repeat(MAX_ASSETS_BYTES + 1);
        assert_eq!(ok(&huge).unwrap_err(), "too_large");
    }

    /// A5: at contract 5 the snapshot's tool verdicts count a grant on the tool's asset; contract 4 never does, and
    /// [`Snapshot::tool_filter`] (the gate's decider) stays contract 4.
    #[test]
    fn contract_5_tool_verdicts_count_asset_grants_and_contract_4_does_not() {
        let snap = Snapshot::from_parts_v5(
            "shared",
            NODES,
            WORKSPACES,
            1,
            Some(TOOLS),
            None,
            Some(ASSETS),
        )
        .unwrap();
        let who: Principal2 = serde_json::from_value(json!({"sub": "u", "role": "operator",
            "grants": [{"scope": "asset_01", "privilege": "read"}],
            "memberships": [{"workspace": "ws_fin"}]}))
        .unwrap();
        let keys = vec!["refund_payment".to_string()];
        let v4 = snap.tool_filter("ws_fin", std::slice::from_ref(&who), &keys);
        assert_eq!(v4.withheld.len(), 1);
        let v5 = snap.tool_filter_v5("ws_fin", std::slice::from_ref(&who), &keys);
        assert_eq!(v5.allowed, keys);
        let r = json!({"v": 5, "op": "tool_filter", "chain": [who], "workspace": "ws_fin", "tools": keys});
        assert_eq!(
            snap_call(&snap, r.clone())["allowed"],
            json!(["refund_payment"])
        );
        let mut r4 = r;
        r4["v"] = json!(4);
        assert_eq!(snap_call(&snap, r4)["allowed"], json!([]));
    }

    #[test]
    fn a_v2_request_answers_r1_ops_like_v1_and_refuses_bad_chains() {
        let v1 = json!({"v": 1, "op": "decide", "mode": "shared", "nodes": serde_json::from_str::<Value>(NODES).unwrap(),
                        "principal": {"sub": "fin-analyst", "role": "operator",
                                      "grants": [{"scope": "cat_finance", "privilege": "content"}]},
                        "scope": "ns_payroll", "need": "read"});
        let mut v2 = v1.clone();
        v2["v"] = json!(2);
        v2["principal"]["grants"][0]["via"] = json!("grp_0123456789abcdef");
        assert_eq!(handle(&v1.to_string()), handle(&v2.to_string()));
        let mut both = v2.clone();
        both["chain"] = json!([v2["principal"].clone()]);
        assert_eq!(call(both)["error"], "invalid_request");
        let mut two = v2.clone();
        two.as_object_mut().unwrap().remove("principal");
        two["chain"] = json!([v1["principal"].clone(), v1["principal"].clone()]);
        assert_eq!(call(two)["error"], "chain_not_supported");
        let mut group = v2.clone();
        group["principal"]["kind"] = json!("group");
        assert_eq!(call(group)["error"], "invalid_chain");
        let mut none = v2.clone();
        none.as_object_mut().unwrap().remove("principal");
        assert_eq!(call(none)["error"], "missing_principal");
        let mut bad_ws = v2.clone();
        bad_ws["bindings"] = json!([{"workspace": "ws_x", "catalog": "cat_finance"}]);
        assert_eq!(call(bad_ws)["error"], "invalid_workspaces");
        assert_eq!(
            call(json!({"v": 2, "op": "mode", "value": null, "loopback": true}))["mode"],
            "local"
        );
    }

    #[test]
    fn a_snapshot_with_workspaces_answers_ws_ops() {
        let snap = Snapshot::from_parts("shared", NODES, WORKSPACES, 3).unwrap();
        assert_eq!(snap.version(), 3);
        let d = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_decide", "principal": analyst(), "workspace": "ws_fin",
                   "scope": "ns_payroll", "need": "read"}),
        );
        assert_eq!(
            (
                d["ok"].clone(),
                d["allowed"].clone(),
                d["reason"].clone(),
                d["chain_failed"].clone()
            ),
            (json!(true), json!(true), json!("grant"), Value::Null)
        );
        let d = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_decide", "principal": analyst(), "workspace": "ws_fin",
                   "scope": "ns_unassigned", "need": "manage"}),
        );
        assert_eq!(
            (d["allowed"].clone(), d["reason"].clone()),
            (json!(false), json!("capped"))
        );
        let v = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_visible", "chain": [analyst()], "workspace": "ws_fin", "need": "read"}),
        );
        assert_eq!(
            v,
            json!({"ok": true, "all": false, "namespaces": ["ns_payroll", "ns_unassigned"]})
        );
        let l = snap_call(
            &snap,
            json!({"v": 2, "op": "workspaces", "principal": analyst()}),
        );
        assert_eq!(
            l,
            json!({"ok": true, "workspaces": [{"id": "ws_fin", "name": "Finance", "ws_role": "operator"}]})
        );
        let a = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_admin", "principal": analyst(), "workspace": "ws_fin"}),
        );
        assert_eq!(a, json!({"ok": true, "admin": false}));
        let wh = snap_call(
            &snap,
            json!({"v": 2, "op": "catalog_where", "principal": analyst(), "workspace": "ws_fin",
                   "scope": "cat_finance"}),
        );
        assert_eq!(wh["ok"], json!(true));
        assert!(wh["where"].is_array());
        let no_scope = snap_call(
            &snap,
            json!({"v": 2, "op": "catalog_where", "principal": analyst(), "workspace": "ws_fin"}),
        );
        assert_eq!(no_scope["error"], "missing_scope");
        let missing = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_decide", "principal": analyst(), "scope": "ns_payroll", "need": "read"}),
        );
        assert_eq!(missing["error"], "missing_workspace");
        let with_nodes = json!({"v": 2, "op": "tree", "nodes": [], "principal": analyst()});
        assert_eq!(snap.handle(&with_nodes.to_string()), err("invalid_request"));
        assert_eq!(
            Snapshot::from_parts(
                "shared",
                NODES,
                r#"{"workspaces":[{"id":"bad","name":"x"}]}"#,
                1
            )
            .unwrap_err(),
            "invalid_workspaces"
        );
        assert_eq!(
            Snapshot::from_parts("shared", NODES, "[]", 1).unwrap_err(),
            "invalid_workspaces"
        );
    }

    #[test]
    fn a_snapshot_without_workspaces_denies_ws_ops_with_unknown_workspace() {
        let snap = Snapshot::from_json("shared", NODES, 1).unwrap();
        let admin = json!({"sub": "root", "role": "admin"});
        let d = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_decide", "principal": admin, "workspace": "ws_default",
                   "scope": "ns_payroll", "need": "read"}),
        );
        assert_eq!(
            (
                d["allowed"].clone(),
                d["reason"].clone(),
                d["chain_failed"].clone()
            ),
            (json!(false), json!("unknown_workspace"), json!(0))
        );
        let v = snap_call(
            &snap,
            json!({"v": 2, "op": "ws_visible", "principal": admin, "workspace": "ws_default", "need": "read"}),
        );
        assert_eq!(v, json!({"ok": true, "all": false, "namespaces": []}));
        let l = snap_call(
            &snap,
            json!({"v": 2, "op": "workspaces", "principal": admin}),
        );
        assert_eq!(l, json!({"ok": true, "workspaces": []}));
    }

    /// Conformance 01-20 through `handle` and a snapshot, answered by the contract-2 build (captured before contract
    /// 3 into `tests/r2_answers.json`): every answer must come back byte for byte.
    #[test]
    fn v1_and_v2_answers_are_unchanged() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/r2_answers.json")).unwrap();
        assert!(cases.len() >= 20);
        for c in &cases {
            let req = c["request"].as_str().unwrap();
            assert_eq!(handle(req), c["answer"].as_str().unwrap(), "{req}");
            let r: Value = serde_json::from_str(req).unwrap();
            let parts = json!({"workspaces": r.get("workspaces").cloned().unwrap_or(json!([])),
                               "bindings": r.get("bindings").cloned().unwrap_or(json!([]))});
            let snap = Snapshot::from_parts(
                r.get("mode").and_then(Value::as_str).unwrap_or("shared"),
                &r.get("nodes").cloned().unwrap_or(json!([])).to_string(),
                &parts.to_string(),
                1,
            )
            .unwrap();
            let sn = &c["snapshot"];
            let sreq = sn["request"].as_str().unwrap();
            assert_eq!(snap.handle(sreq), sn["answer"].as_str().unwrap(), "{sreq}");
        }
    }

    const TOOLS: &str = r#"{"registry":[{"asset_id":"asset_01","kind":"tool","name":"refund_payment","namespace":"ns_payroll"},{"asset_id":"asset_02","kind":"mcp_server","name":"github","namespace":"ns_tier1"}],"unregistered":"allow"}"#;

    fn tool_request() -> Value {
        let tools: Value = serde_json::from_str(TOOLS).unwrap();
        json!({"v": 3, "op": "tool_filter", "mode": "shared",
               "nodes": serde_json::from_str::<Value>(NODES).unwrap(),
               "workspaces": [{"id": "ws_fin", "name": "Finance"}, {"id": "ws_sup", "name": "Support"}],
               "bindings": [{"workspace": "ws_fin", "catalog": "cat_finance"},
                            {"workspace": "ws_fin", "catalog": "cat_legacy", "access": "read_only"},
                            {"workspace": "ws_sup", "catalog": "cat_support"}],
               "registry": tools["registry"], "unregistered": "allow",
               "chain": [analyst()], "workspace": "ws_fin",
               "tools": ["refund_payment", "mcp__github__create_issue", "get_weather"]})
    }

    #[test]
    fn a_v2_request_with_a_v3_field_is_invalid() {
        let mut base = tool_request();
        base["v"] = json!(2);
        base["op"] = json!("ws_decide");
        base["scope"] = json!("ns_payroll");
        base["need"] = json!("read");
        let o = base.as_object_mut().unwrap();
        for k in ["registry", "unregistered", "tools"] {
            o.remove(k);
        }
        assert_eq!(call(base.clone())["allowed"], true);
        let t = tool_request();
        for k in ["registry", "unregistered", "tools"] {
            let mut r = base.clone();
            r[k] = t[k].clone();
            assert_eq!(call(r)["error"], "invalid_request", "{k}");
        }
        let snap =
            Snapshot::from_parts_with_tools("shared", NODES, WORKSPACES, 1, Some(TOOLS)).unwrap();
        let r = json!({"v": 2, "op": "ws_decide", "chain": [analyst()], "workspace": "ws_fin",
                       "scope": "ns_payroll", "need": "read", "tools": []});
        assert_eq!(snap.handle(&r.to_string()), err("invalid_request"));
        let mut v1 = json!({"v": 1, "op": "tree", "mode": "shared", "nodes": [],
                            "principal": {"sub": "u", "role": "viewer"}});
        v1["tools"] = json!([]);
        assert_eq!(call(v1)["error"], "invalid_request");
    }

    #[test]
    fn tool_filter_at_v2_is_unknown_op() {
        let mut r = tool_request();
        r["v"] = json!(2);
        let o = r.as_object_mut().unwrap();
        for k in ["registry", "unregistered", "tools"] {
            o.remove(k);
        }
        assert_eq!(call(r)["error"], "unknown_op");
        let snap =
            Snapshot::from_parts_with_tools("shared", NODES, WORKSPACES, 1, Some(TOOLS)).unwrap();
        let r = json!({"v": 2, "op": "tool_filter", "chain": [analyst()], "workspace": "ws_fin"});
        assert_eq!(snap.handle(&r.to_string()), err("unknown_op"));
    }

    #[test]
    fn snapshot_answers_tool_filter() {
        let want = json!({"ok": true, "allowed": ["refund_payment", "get_weather"],
            "withheld": [{"key": "mcp__github__create_issue", "reason": "not_bound",
                          "asset_id": "asset_02", "chain_failed": 0}],
            "unregistered": ["get_weather"]});
        let full = tool_request();
        assert_eq!(call(full.clone()), want);
        let snap =
            Snapshot::from_parts_with_tools("shared", NODES, WORKSPACES, 4, Some(TOOLS)).unwrap();
        assert_eq!(snap.tools().len(), 2);
        let per = json!({"v": 3, "op": "tool_filter", "chain": [analyst()], "workspace": "ws_fin",
                         "tools": full["tools"]});
        assert_eq!(snap_call(&snap, per.clone()), want);
        // v2 ops still answer at v3, through both entry points.
        let ws = json!({"v": 3, "op": "ws_decide", "principal": analyst(), "workspace": "ws_fin",
                        "scope": "ns_payroll", "need": "read"});
        assert_eq!(snap_call(&snap, ws.clone())["allowed"], true);
        let mut ws_full = full.clone();
        for (k, v) in [
            ("op", json!("ws_decide")),
            ("scope", json!("ns_payroll")),
            ("need", json!("read")),
        ] {
            ws_full[k] = v;
        }
        assert_eq!(call(ws_full)["allowed"], true);
        // An unattributed request: an empty chain passes nothing registered.
        let mut anon = per.clone();
        anon["chain"] = json!([]);
        let a = snap_call(&snap, anon);
        assert_eq!(a["allowed"], json!(["get_weather"]));
        assert_eq!(a["withheld"][0]["reason"], "no_principal");
        // Missing fields and bad snapshots are errors.
        let mut no_tools = per.clone();
        no_tools.as_object_mut().unwrap().remove("tools");
        assert_eq!(snap_call(&snap, no_tools)["error"], "missing_tools");
        let mut no_ws = per.clone();
        no_ws.as_object_mut().unwrap().remove("workspace");
        assert_eq!(snap_call(&snap, no_ws)["error"], "missing_workspace");
        let mut empty_ws_op = per.clone();
        empty_ws_op["op"] = json!("ws_visible");
        empty_ws_op["chain"] = json!([]);
        assert_eq!(snap_call(&snap, empty_ws_op)["error"], "invalid_chain");
        let mut reg_in_snap = per.clone();
        reg_in_snap["registry"] = json!([]);
        assert_eq!(
            snap.handle(&reg_in_snap.to_string()),
            err("invalid_request")
        );
        for bad in [
            "[]",
            "{\"registry\":[{\"asset_id\":\"asset_01\",\"kind\":\"tool\",\"name\":\"x\",\"namespace\":\"ns_gone\"}]}",
            "{\"registry\":[],\"unregistered\":\"maybe\"}",
            "{\"registry\":[],\"extra\":1}",
            "not json",
        ] {
            assert_eq!(
                Snapshot::from_parts_with_tools("shared", NODES, WORKSPACES, 1, Some(bad)).unwrap_err(),
                "invalid_registry",
                "{bad}"
            );
        }
        let mut bad_reg = full.clone();
        bad_reg["registry"][0]["namespace"] = json!("ns_gone");
        assert_eq!(call(bad_reg)["error"], "invalid_registry");
        // A snapshot without tools has nothing registered, policy allow.
        let plain = Snapshot::from_parts("shared", NODES, WORKSPACES, 1).unwrap();
        assert_eq!(
            snap_call(&plain, per)["unregistered"],
            json!(["refund_payment", "mcp__github__create_issue", "get_weather"])
        );
    }

    const T: &str = "ccwt_0123456789abcdef_Zm9yLXRlc3RzLW9ubHktbm90LWEtcmVhbC1zZWNyZXQ";
    const SECRET: &str = "Zm9yLXRlc3RzLW9ubHktbm90LWEtcmVhbC1zZWNyZXQ";

    fn facts() -> Value {
        json!({"hash": crate::token::token_hash(T), "workspace": "ws_fin", "expires_at": 2_000,
               "revoked": false, "principal_status": "active", "workspace_status": "active",
               "memberships": [{"workspace": "ws_fin", "ws_role": "operator", "via": null}]})
    }

    #[test]
    fn token_ops_answer_through_handle_and_a_snapshot_and_never_echo_the_token() {
        let snap = Snapshot::from_parts("shared", NODES, WORKSPACES, 1).unwrap();
        let both = |r: Value| {
            let a = handle(&r.to_string());
            assert_eq!(a, snap.handle(&r.to_string()), "{a}");
            assert!(!a.contains(SECRET) && !a.contains("ccwt_"), "{a}");
            serde_json::from_str::<Value>(&a).unwrap()
        };
        assert_eq!(
            both(json!({"v": 2, "op": "token_parse", "token": T})),
            json!({"ok": true, "token_id": "0123456789abcdef"})
        );
        let bad = format!("{}=", &T[..64]);
        assert_eq!(
            both(json!({"v": 2, "op": "token_parse", "token": bad})),
            json!({"ok": false, "error": "invalid_credential"})
        );
        assert_eq!(
            both(json!({"v": 2, "op": "token_parse"}))["error"],
            "invalid_credential"
        );
        assert_eq!(
            both(json!({"v": 2, "op": "token_check", "token": T, "facts": facts(), "now": 1_000})),
            json!({"ok": true, "allowed": true, "reason": "allowed", "token_id": "0123456789abcdef"})
        );
        let unknown =
            both(json!({"v": 2, "op": "token_check", "token": T, "facts": null, "now": 1_000}));
        assert_eq!(
            unknown,
            json!({"ok": true, "allowed": false, "reason": "invalid_credential", "token_id": "0123456789abcdef"})
        );
        let mut wrong = facts();
        wrong["hash"] = json!(crate::token::token_hash("ccwt_0123456789abcdef_other"));
        assert_eq!(
            both(json!({"v": 2, "op": "token_check", "token": T, "facts": wrong, "now": 1_000})),
            unknown
        );
        assert_eq!(
            both(
                json!({"v": 2, "op": "token_check", "token": bad, "facts": facts(), "now": 1_000})
            )["token_id"],
            Value::Null
        );
        assert_eq!(
            both(json!({"v": 2, "op": "token_check", "token": T, "facts": facts()}))["error"],
            "missing_now"
        );
        let mut extra = facts();
        extra["secret"] = json!(T);
        assert_eq!(
            both(json!({"v": 2, "op": "token_check", "token": T, "facts": extra, "now": 1}))
                ["error"],
            "invalid_request"
        );
        assert_eq!(
            both(json!({"v": 2, "op": "token_check", "token": 7, "now": 1}))["error"],
            "invalid_request"
        );
        assert_eq!(
            both(json!({"v": 2, "op": "token_parse", "token": T, "mode": "shared"}))["error"],
            "invalid_request"
        );
        let v1 = handle(&json!({"v": 1, "op": "token_parse", "token": T}).to_string());
        assert_eq!(v1, err("invalid_request"));
    }

    mod prompt_ops {
        use super::*;

        fn mgr() -> Value {
            json!({"sub": "fin-mgr", "role": "admin",
                   "grants": [{"scope": "cat_finance", "privilege": "manage"}],
                   "memberships": [{"workspace": "ws_fin"}]})
        }
        fn operator_with_manage() -> Value {
            json!({"sub": "op-mgr", "role": "operator",
                   "grants": [{"scope": "cat_finance", "privilege": "manage"}],
                   "memberships": [{"workspace": "ws_fin"}]})
        }
        fn req(op: &str, who: Value, extra: Value) -> Value {
            let parts: Value = serde_json::from_str(WORKSPACES).unwrap();
            let assets: Value = serde_json::from_str(ASSETS).unwrap();
            let mut r = json!({"v": 8, "op": op, "mode": "shared",
                "nodes": serde_json::from_str::<Value>(NODES).unwrap(),
                "workspaces": parts["workspaces"], "bindings": parts["bindings"],
                "assets": assets["assets"], "chain": [who],
                "workspace": "ws_fin", "asset": "asset_01"});
            for (k, v) in extra.as_object().unwrap() {
                r[k] = v.clone();
            }
            r
        }
        fn state() -> Value {
            json!({"kind": "prompt", "name": "greeter", "asset": {"id": "asset_01", "namespace": "ns_payroll"}})
        }
        fn seeded() -> Value {
            json!({"kind": "prompt", "name": "greeter", "asset": {"id": "asset_01", "namespace": "ns_payroll"},
                "versions": [{"number": 1, "id": crate::prompts::version_id("Hi", &json!({"variables": []})),
                              "template": "Hi", "params": {"variables": []}, "created_by": "x", "created_at_ms": 1}],
                "labels": {"prod": 1}})
        }
        fn write_ops(st: &Value) -> Vec<(&'static str, Value)> {
            vec![
                ("prompt_version", json!({"state": st, "template": "x", "base": 1})),
                ("prompt_label", json!({"state": st, "label": "stage", "base": 0, "version": 1})),
                ("prompt_rollback", json!({"state": st, "label": "prod", "base": 1, "to": 1})),
            ]
        }

        #[test]
        fn manager_creates_labels_and_rolls_back_with_the_principal_as_actor() {
            let r = call(req("prompt_version", mgr(), json!({"state": state(), "template": "Hi {{n}}", "base": 0})));
            assert_eq!(r["ok"], true, "{r}");
            assert_eq!(r["allowed"], true);
            assert_eq!(r["event"]["actor"], "fin-mgr");
            assert_eq!(r["event"]["asset"], "asset_01");
            assert_eq!(r["event"]["namespace"], "ns_payroll");
            assert_eq!(r["event"]["workspace"], "ws_fin");
            assert_eq!(r["event"]["chain"], json!(["fin-mgr"]));
            assert!(r["event"]["at_ms"].as_i64().unwrap() > 1_700_000_000_000, "server clock");
            let st = r["state"].clone();
            let r = call(req("prompt_version", mgr(), json!({"state": st, "template": "Yo {{n}}", "base": 1})));
            let st = r["state"].clone();
            let r = call(req("prompt_label", mgr(), json!({"state": st, "label": "prod", "base": 0, "version": 2})));
            let st = r["state"].clone();
            let r = call(req("prompt_rollback", mgr(), json!({"state": st, "label": "prod", "base": 2, "to": 1})));
            assert_eq!(r["state"]["labels"]["prod"], 1, "{r}");
            assert_eq!(r["event"]["action"], "prompt_rollback");
            let st = r["state"].clone();
            let r = call(req("prompt_render", mgr(), json!({"state": st, "selector": "greeter@prod", "vars": {"n": "A"}})));
            assert_eq!(r["text"], "Hi A", "{r}");
        }

        #[test]
        fn reader_may_resolve_but_not_change() {
            let st = seeded();
            let r = call(req("prompt_resolve", analyst(), json!({"state": st, "selector": "greeter@prod"})));
            assert_eq!(r["allowed"], true, "{r}");
            assert_eq!(r["version"]["number"], 1);
            for (op, extra) in write_ops(&st) {
                let r = call(req(op, analyst(), extra));
                assert_eq!(r["ok"], true, "{op} {r}");
                assert_eq!(r["allowed"], false, "{op}");
                assert!(r.get("state").is_none(), "{op}: nothing is computed on a denial");
            }
        }

        #[test]
        fn the_role_ceiling_caps_a_manage_grant() {
            let st = seeded();
            for (op, extra) in write_ops(&st) {
                let r = call(req(op, operator_with_manage(), extra));
                assert_eq!(r["allowed"], false, "{op} {r}");
                assert_eq!(r["reason"], "capped", "{op}");
            }
            // the same operator may read
            let r = call(req("prompt_resolve", operator_with_manage(), json!({"state": st, "selector": "greeter@prod"})));
            assert_eq!(r["allowed"], true);
        }

        #[test]
        fn outsiders_other_catalogs_non_members_and_chains_are_handled() {
            let st = seeded();
            let outsider = json!({"sub": "x", "role": "operator", "grants": [], "memberships": [{"workspace": "ws_fin"}]});
            let r = call(req("prompt_resolve", outsider, json!({"state": st, "selector": "greeter@latest"})));
            assert_eq!(r["allowed"], false, "{r}");
            // asset_02 lives in ns_tier1 (Support catalog), not bound to ws_fin: even an admin of ws_fin is denied
            let mut other = st.clone();
            other["asset"] = json!({"id": "asset_02", "namespace": "ns_tier1"});
            for who in [analyst(), mgr()] {
                let mut q = req("prompt_resolve", who.clone(), json!({"state": other, "selector": "greeter@latest"}));
                q["asset"] = json!("asset_02");
                assert_eq!(call(q)["allowed"], false, "read {who}");
                let mut q = req("prompt_version", who, json!({"state": other, "template": "x", "base": 1}));
                q["asset"] = json!("asset_02");
                assert_eq!(call(q)["allowed"], false);
            }
            // unknown asset id
            let mut q = req("prompt_resolve", analyst(), json!({"state": st, "selector": "greeter@latest"}));
            q["asset"] = json!("asset_99");
            assert_eq!(call(q)["allowed"], false);
            // a principal who is not a member of the workspace, and an unknown workspace
            let stranger = json!({"sub": "s", "role": "operator", "grants": [{"scope": "cat_finance", "privilege": "content"}], "memberships": []});
            let q = req("prompt_resolve", stranger, json!({"state": st, "selector": "greeter@latest"}));
            assert_eq!(call(q)["allowed"], false);
            let mut q = req("prompt_resolve", mgr(), json!({"state": st, "selector": "greeter@latest"}));
            q["workspace"] = json!("ws_nowhere");
            assert_eq!(call(q)["allowed"], false);
            // a chain: every link must allow; the weak link (analyst) denies a write, and both subs are recorded when allowed
            let mut q = req("prompt_version", mgr(), json!({"state": st, "template": "x", "base": 1}));
            q["chain"] = json!([mgr(), analyst()]);
            let r = call(q);
            assert_eq!(r["allowed"], false, "{r}");
        }

        #[test]
        fn a_chain_of_two_readers_is_recorded_in_full() {
            let mut q = req("prompt_version", mgr(), json!({"state": seeded(), "template": "x", "base": 1}));
            let second = json!({"sub": "bot", "role": "admin", "grants": [], "memberships": [{"workspace": "ws_fin"}]});
            q["chain"] = json!([mgr(), second]);
            let r = call(q);
            assert_eq!(r["allowed"], true, "{r}");
            assert_eq!(r["event"]["actor"], "fin-mgr");
            assert_eq!(r["event"]["chain"], json!(["fin-mgr", "bot"]));
        }

        #[test]
        fn state_must_belong_to_the_decided_asset_over_the_wire() {
            let mut st = state();
            st["asset"]["id"] = json!("asset_03");
            let r = call(req("prompt_version", mgr(), json!({"state": st, "template": "x", "base": 0})));
            assert_eq!((r["ok"].clone(), r["error"].clone()), (json!(false), json!("state_asset_mismatch")), "{r}");
            let mut st = state();
            st["asset"]["namespace"] = json!("ns_tier1");
            let r = call(req("prompt_resolve", mgr(), json!({"state": st, "selector": "greeter@latest"})));
            assert_eq!(r["error"], "state_asset_mismatch");
        }

        #[test]
        fn a_registered_tool_is_not_a_prompt() {
            let tools: Value = serde_json::from_str(TOOLS).unwrap();
            let q = req("prompt_version", mgr(), json!({"state": state(), "template": "x", "base": 0,
                "registry": tools["registry"], "unregistered": "allow"}));
            assert_eq!(call(q)["error"], "not_a_prompt");
            let snap = Snapshot::from_parts_v5("shared", NODES, WORKSPACES, 1, Some(TOOLS), None, Some(ASSETS)).unwrap();
            let mut q = req("prompt_version", mgr(), json!({"state": state(), "template": "x", "base": 0}));
            for k in ["mode", "nodes", "workspaces", "bindings", "assets"] {
                q.as_object_mut().unwrap().remove(k);
            }
            assert_eq!(snap_call(&snap, q)["error"], "not_a_prompt");
        }

        #[test]
        fn stale_base_and_required_base_over_the_wire() {
            let st = seeded();
            let r = call(req("prompt_version", mgr(), json!({"state": st, "template": "y", "base": 0})));
            assert_eq!(r["error"], "stale_base", "{r}");
            let r = call(req("prompt_label", mgr(), json!({"state": st, "label": "prod", "base": 0, "version": 1})));
            assert_eq!(r["error"], "stale_base");
            let r = call(req("prompt_rollback", mgr(), json!({"state": st, "label": "prod", "to": 1})));
            assert_eq!(r["error"], "base_required");
        }

        #[test]
        fn op_errors_are_named_and_request_shape_is_strict() {
            let st = state();
            let r = call(req("prompt_render", mgr(), json!({"state": st, "selector": "greeter@latest", "vars": {}})));
            assert_eq!(r["ok"], false);
            assert_eq!(r["error"], "unknown_version");
            for bad in [json!({"actor": "mallory"}), json!({"need": "read"}), json!({"at_ms": 5}), json!({"surprise": 1})] {
                let mut e = json!({"state": st, "template": "x", "base": 0});
                e.as_object_mut().unwrap().extend(bad.as_object().unwrap().clone());
                assert_eq!(call(req("prompt_version", mgr(), e))["error"], "invalid_request", "{bad}");
            }
            let mut q = req("prompt_version", mgr(), json!({"state": st, "template": "x", "base": 0}));
            q.as_object_mut().unwrap().remove("asset");
            assert_eq!(call(q)["error"], "missing_asset");
            // both principal and chain
            let mut q = req("prompt_version", mgr(), json!({"state": st, "template": "x", "base": 0}));
            q["principal"] = mgr();
            assert_eq!(call(q)["error"], "invalid_request");
            // a repeated key
            let text = serde_json::to_string(&req("prompt_version", mgr(), json!({"state": st, "template": "x", "base": 0}))).unwrap();
            let dup = text.replacen('{', "{\"base\":0,", 1);
            assert!(handle(&dup).contains("invalid_request"));
            // an oversized state
            let big = json!({"kind": "prompt", "name": "greeter", "asset": {"id": "asset_01", "namespace": "ns_payroll"},
                             "pad": "x".repeat(MAX_REQUEST_BYTES)});
            assert_eq!(call(req("prompt_resolve", mgr(), json!({"state": big, "selector": "greeter@latest"})))["error"], "too_large");
        }

        #[test]
        fn the_prompt_ops_do_not_exist_below_contract_8() {
            for v in [5, 6, 7] {
                let mut q = req("prompt_version", mgr(), json!({"state": state(), "template": "x", "base": 0}));
                q["v"] = json!(v);
                assert_ne!(call(q.clone())["ok"], true, "v{v} {q}");
            }
            // other ops answer the same at v8 as at v7
            let mut a = req("asset_decide", mgr(), json!({"need": "read"}));
            let b8 = call(a.clone());
            a["v"] = json!(7);
            assert_eq!(b8, call(a));
        }

        #[test]
        fn a_snapshot_answers_the_same_ops_and_denials() {
            let snap = Snapshot::from_parts_v5("shared", NODES, WORKSPACES, 1, None, None, Some(ASSETS)).unwrap();
            let strip = |mut q: Value| {
                for k in ["mode", "nodes", "workspaces", "bindings", "assets"] {
                    q.as_object_mut().unwrap().remove(k);
                }
                q
            };
            let r = snap_call(&snap, strip(req("prompt_version", mgr(), json!({"state": state(), "template": "Hi", "base": 0}))));
            assert_eq!(r["allowed"], true, "{r}");
            assert_eq!(r["state"]["versions"][0]["number"], 1);
            assert_eq!(r["event"]["namespace"], "ns_payroll");
            // reads
            let st = seeded();
            let r = snap_call(&snap, strip(req("prompt_resolve", analyst(), json!({"state": st, "selector": "greeter@prod"}))));
            assert_eq!((r["allowed"].clone(), r["version"]["number"].clone()), (json!(true), json!(1)), "{r}");
            let r = snap_call(&snap, strip(req("prompt_render", analyst(), json!({"state": st, "selector": "greeter@prod", "vars": {}}))));
            assert_eq!(r["text"], "Hi");
            // denial of a write for the reader
            let r = snap_call(&snap, strip(req("prompt_label", analyst(), json!({"state": st, "label": "x", "base": 0, "version": 1}))));
            assert_eq!(r["allowed"], false);
            // a state for another asset
            let mut other = st.clone();
            other["asset"]["id"] = json!("asset_03");
            let r = snap_call(&snap, strip(req("prompt_resolve", analyst(), json!({"state": other, "selector": "greeter@prod"}))));
            assert_eq!(r["error"], "state_asset_mismatch");
        }
    }
}
