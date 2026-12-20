//! The tool gate (contract 3, spec section 5.4): how a request's tool fields, a reply's tool calls and a streamed
//! reply's tool-call events are rewritten for the Anthropic Messages, OpenAI Chat Completions (incl. legacy
//! `functions`) and OpenAI Responses shapes. Pure JSON text in and out, no I/O, never panics on any input.
//!
//! One [`ToolGate`] per request. It asks a [`ToolDecider`] (the snapshot's `tool_filter`, or a [`MapDecider`] of
//! fixed verdicts for fixtures and tests) once per key and caches the verdict, so a reply that names a tool the request
//! did not declare is decided the same way.
//!
//! - [`ToolGate::filter_request`] takes only the request's tool fields (`tools`, `tool_choice`, `functions`,
//!   `function_call`, and Anthropic's MCP connector field `mcp_servers`, which the host must pass too) and answers `{"ok", "changed", "set": {field: value}, "remove": [field], "refuse": null | code,
//!   "report": {"allowed": n, "withheld": [Withheld], "unregistered": [key]}}`. Permitted entries in `set` are the
//!   request's own bytes, in order; nothing withheld means `changed: false` and the host forwards its body unchanged.
//! - [`ToolGate::reply`] takes a non-streamed reply body and answers `{"ok", "changed", "body": <json text> | null,
//!   "withheld"}`; each withheld call is replaced by a text [`notice`], never passed on with altered input.
//! - [`ToolGate::event`] takes one SSE event's `data` payload and answers `{"ok", "action": "pass" | "replace" |
//!   "drop", "events": [{"event": <name> | null, "data": <json text>}], "withheld"}`. On `pass` the host sends the
//!   original bytes. The gate decides from the first event of a call, so nothing is held back.
//! - [`ToolGate::finish`] answers `{"withheld": [...], "replaced": n}` for the whole request.
//!
//! `Withheld` is `{"key", "reason", "asset_id", "chain_failed"}`. A key that is not a valid tool key (1..=128 bytes of
//! `[A-Za-z0-9_.:-]`) is shown with every other character replaced by `_` and cut to 128 bytes (`-` when empty), so
//! nothing but key-shaped text ever leaves the gate. Failure: an unparseable event or an inconsistent stream (a delta
//! for a call the gate never saw start) fails closed for tool calls: from then on every tool-call start is replaced
//! (reason `gate_error`) and text passes. A reply that cannot be read as its shape is returned unchanged only when it
//! holds no tool-call field; otherwise every tool call in it is replaced (or, when it is not JSON at all,
//! `{"ok": false, "error": "gate_error"}`: the host must not forward it).
use crate::api::Snapshot;
use crate::principal::Principal2;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::borrow::Borrow;
use std::collections::{HashMap, HashSet};
use std::ops::Range;

/// The longest valid tool key, in bytes.
pub const MAX_TOOL_KEY: usize = 128;
/// The most entries a request's tool lists (`tools`, `functions`, `mcp_servers`) may hold together; more is refused
/// `invalid_tools` before anything is decided (providers accept far fewer).
pub const MAX_TOOL_ENTRIES: usize = 4096;

/// One key's answer, as the decider gives it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ToolVerdict {
    /// Whether the tool may be used (offered to the model, called by it).
    pub allowed: bool,
    /// The reason code (`grant`, `no_grant`, `not_bound`, `unregistered`, `invalid_tool`, ...).
    pub reason: &'static str,
    /// The registration whose reason this is, when the key is registered.
    pub asset_id: Option<String>,
    /// The index of the first chain link that failed, when one did.
    pub chain_failed: Option<usize>,
    /// The key has no registration (allowed or withheld by the org's policy).
    pub unregistered: bool,
    /// Capability governance in `observe`: the reason `enforce` would withhold this allowed key (G1).
    pub would_deny: Option<&'static str>,
}

impl ToolVerdict {
    /// An allowed verdict with this reason.
    pub fn allow(reason: &'static str) -> Self {
        ToolVerdict {
            allowed: true,
            reason,
            asset_id: None,
            chain_failed: None,
            unregistered: false,
            would_deny: None,
        }
    }

    /// A withheld verdict with this reason.
    pub fn withhold(reason: &'static str) -> Self {
        ToolVerdict {
            allowed: false,
            ..ToolVerdict::allow(reason)
        }
    }
}

/// Decides one tool key for the gate's request (workspace and chain are the decider's).
pub trait ToolDecider {
    /// The verdict for `key` (a valid tool key; the gate withholds invalid keys itself).
    fn decide(&self, key: &str) -> ToolVerdict;

    /// The verdict for a whole MCP server attached without a tool list (Responses `{"type": "mcp"}`, Anthropic
    /// `mcp_toolset` / `mcp_servers`): every `mcp__<server>__<tool>` it may expose would have to pass. A decider that
    /// cannot prove that withholds (`invalid_tool`), which is the default.
    fn decide_server(&self, server: &str) -> ToolVerdict {
        let _ = server;
        ToolVerdict::withhold("invalid_tool")
    }
}

impl<T: ToolDecider + ?Sized> ToolDecider for &T {
    fn decide(&self, key: &str) -> ToolVerdict {
        (**self).decide(key)
    }
    fn decide_server(&self, server: &str) -> ToolVerdict {
        (**self).decide_server(server)
    }
}

impl<T: ToolDecider + ?Sized> ToolDecider for Box<T> {
    fn decide(&self, key: &str) -> ToolVerdict {
        (**self).decide(key)
    }
    fn decide_server(&self, server: &str) -> ToolVerdict {
        (**self).decide_server(server)
    }
}

/// The provider request shape, chosen by the host from the path.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Shape {
    /// `/v1/messages`, `/v1/messages/count_tokens`.
    AnthropicMessages,
    /// `/v1/chat/completions`.
    OpenaiChat,
    /// `/v1/responses`.
    OpenaiResponses,
    /// Cohere `/v2/chat` (P3): `tools` entries as OpenAI chat's, calls in `message.tool_calls`, stream events
    /// `tool-call-start` / `-delta` / `-end`.
    CohereChat,
    /// Bedrock Converse and ConverseStream: the host passes `toolConfig.tools` as `tools` and `toolConfig.toolChoice` as
    /// `tool_choice`; replies and events are Bedrock's (`toolUse` blocks, one-key stream events).
    BedrockConverse,
    /// Gemini `:generateContent` / `:streamGenerateContent` (Gemini API and Vertex AI).
    GeminiGenerate,
}

impl Shape {
    /// `anthropic_messages` | `openai_chat` | `openai_responses` | `cohere_chat`; anything else is `None`.
    pub fn parse(s: &str) -> Option<Shape> {
        match s {
            "anthropic_messages" => Some(Shape::AnthropicMessages),
            "openai_chat" => Some(Shape::OpenaiChat),
            "openai_responses" => Some(Shape::OpenaiResponses),
            "cohere_chat" => Some(Shape::CohereChat),
            "bedrock_converse" => Some(Shape::BedrockConverse),
            "gemini_generate" => Some(Shape::GeminiGenerate),
            _ => None,
        }
    }
}

/// Reason codes a [`MapDecider`] accepts (anything else reads as `denied`).
const REASONS: &[&str] = &[
    "grant",
    "org_admin",
    "local_mode",
    "allowed",
    "unregistered",
    "no_grant",
    "not_bound",
    "not_member",
    "capped",
    "browse_only",
    "insufficient",
    "unknown_scope",
    "unknown_workspace",
    "workspace_archived",
    "invalid_chain",
    "no_principal",
    "invalid_tool",
    "invalid_registry",
    "gate_error",
    "denied",
];

fn reason_code(s: &str) -> &'static str {
    REASONS
        .iter()
        .find(|r| **r == s)
        .copied()
        .unwrap_or("denied")
}

/// Fixed verdicts by key, with a default for every other key: the gate over fixtures and tests (no snapshot).
#[derive(Clone, Debug)]
pub struct MapDecider {
    verdicts: HashMap<String, ToolVerdict>,
    default: ToolVerdict,
    servers: HashMap<String, ToolVerdict>,
}

impl MapDecider {
    /// These verdicts; every other key gets `default`.
    pub fn new(verdicts: HashMap<String, ToolVerdict>, default: ToolVerdict) -> Self {
        MapDecider {
            verdicts,
            default,
            servers: HashMap::new(),
        }
    }

    /// From `{"verdicts": {key: Verdict}, "default": Verdict?, "servers": {server: Verdict}?}` with `Verdict =
    /// {"allowed": bool, "reason"?, "asset_id"?, "chain_failed"?, "unregistered"?}`. Without `default`, other keys are
    /// allowed and unregistered (the `allow` policy); without `servers`, every whole server is withheld `invalid_tool`
    /// (the trait default). An unknown reason reads as `denied`. Errors are the fixed code `invalid_verdicts`.
    pub fn from_json(json: &str) -> Result<Self, &'static str> {
        const BAD: &str = "invalid_verdicts";
        let v: Value = serde_json::from_str(json).map_err(|_| BAD)?;
        let o = v.as_object().ok_or(BAD)?;
        let mut verdicts = HashMap::new();
        if let Some(m) = o.get("verdicts") {
            for (k, x) in m.as_object().ok_or(BAD)? {
                verdicts.insert(k.clone(), verdict_of(x).ok_or(BAD)?);
            }
        }
        let default = match o.get("default") {
            None | Some(Value::Null) => ToolVerdict {
                unregistered: true,
                ..ToolVerdict::allow("unregistered")
            },
            Some(d) => verdict_of(d).ok_or(BAD)?,
        };
        let mut servers = HashMap::new();
        if let Some(m) = o.get("servers").filter(|m| !m.is_null()) {
            for (k, x) in m.as_object().ok_or(BAD)? {
                servers.insert(k.clone(), verdict_of(x).ok_or(BAD)?);
            }
        }
        Ok(MapDecider {
            verdicts,
            default,
            servers,
        })
    }
}

fn verdict_of(v: &Value) -> Option<ToolVerdict> {
    let allowed = v.get("allowed")?.as_bool()?;
    let reason = match v.get("reason") {
        Some(r) => reason_code(r.as_str()?),
        None if allowed => "grant",
        None => "denied",
    };
    Some(ToolVerdict {
        allowed,
        reason,
        asset_id: v.get("asset_id").and_then(Value::as_str).map(str::to_owned),
        chain_failed: v
            .get("chain_failed")
            .and_then(Value::as_u64)
            .map(|n| n as usize),
        unregistered: v
            .get("unregistered")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        would_deny: None,
    })
}

impl ToolDecider for MapDecider {
    fn decide(&self, key: &str) -> ToolVerdict {
        self.verdicts
            .get(key)
            .cloned()
            .unwrap_or_else(|| self.default.clone())
    }

    fn decide_server(&self, server: &str) -> ToolVerdict {
        self.servers
            .get(server)
            .cloned()
            .unwrap_or_else(|| ToolVerdict::withhold("invalid_tool"))
    }
}

/// The snapshot's `tool_filter` (section 5.2) for one workspace and chain: the decider hosts build a gate over.
/// `S` is `&Snapshot`, `Arc<Snapshot>` or anything else that borrows one.
pub struct SnapshotDecider<S: Borrow<Snapshot>> {
    snapshot: S,
    workspace: String,
    chain: Vec<Principal2>,
    credential: Option<String>,
}

impl<S: Borrow<Snapshot>> SnapshotDecider<S> {
    /// Decide for `workspace` and `chain` (empty: an unattributed request, nothing registered passes).
    pub fn new(snapshot: S, workspace: &str, chain: Vec<Principal2>) -> Self {
        SnapshotDecider {
            snapshot,
            workspace: workspace.to_owned(),
            chain,
            credential: None,
        }
    }

    /// The origin's credential id, whose environment label (when the snapshot's governance lists one) is the
    /// origin's caller environment (G1). Without it the principal's label is used.
    pub fn with_credential(mut self, credential: Option<&str>) -> Self {
        self.credential = credential.map(str::to_owned);
        self
    }

    /// Capability governance over a grant verdict (G1): a refused verdict, or a snapshot without governance (or in
    /// `legacy`), is returned unchanged. `enforce` withholds an allowed key on the first failing rule; `observe`
    /// keeps it allowed and sets `would_deny`.
    fn govern(&self, key: &str, v: ToolVerdict) -> ToolVerdict {
        let snap = self.snapshot.borrow();
        let Some(gov) = snap.governance() else {
            return v;
        };
        if !v.allowed {
            return v;
        }
        let regs: Vec<&str> = if v.unregistered {
            Vec::new()
        } else {
            snap.tools().governing(key).iter().map(|r| r.asset_id.as_str()).collect()
        };
        let subs: Vec<&str> = self.chain.iter().map(|p| p.sub.as_str()).collect();
        // G2: a duplicated name is decided on its bound registration only (`<kind>:<name>`)
        let bind_key = snap.tools().governing(key).first().filter(|_| regs.len() > 1).map(|r| {
            let kind = match r.kind {
                crate::tools::ToolKind::Tool => "tool",
                crate::tools::ToolKind::McpServer => "mcp_server",
            };
            format!("{kind}:{}", r.name)
        });
        let g = gov.decide_bound(bind_key.as_deref(), &regs, &subs, self.credential.as_deref());
        let asset_id = match gov.resolve(bind_key.as_deref(), &regs) {
            Ok(r) => r.first().map(|a| (*a).to_owned()),
            Err(_) => None,
        };
        if let Some(reason) = g.reason.filter(|_| !g.allowed) {
            return ToolVerdict {
                allowed: false,
                reason,
                asset_id,
                chain_failed: None,
                unregistered: v.unregistered,
                would_deny: None,
            };
        }
        // report the registration the decision was taken on (the bound one for a duplicate), not the grant's
        let asset_id = asset_id.or(v.asset_id.clone());
        if let Some(w) = g.would_deny {
            return ToolVerdict { would_deny: Some(w), asset_id, ..v };
        }
        if bind_key.is_some() {
            return ToolVerdict { asset_id, ..v };
        }
        v
    }
}

impl<S: Borrow<Snapshot>> ToolDecider for SnapshotDecider<S> {
    fn decide(&self, key: &str) -> ToolVerdict {
        let f = self
            .snapshot
            .borrow()
            .tool_filter_v5(&self.workspace, &self.chain, &[key.to_owned()]);
        self.govern(key, verdict_from(f))
    }

    /// The snapshot's `server_filter` (section 5.2): allowed iff every tool `mcp__<server>__<tool>` the server could
    /// expose would pass `tool_filter`.
    fn decide_server(&self, server: &str) -> ToolVerdict {
        let f = self.snapshot.borrow().server_filter_v5(
            &self.workspace,
            &self.chain,
            &[server.to_owned()],
        );
        self.govern(&format!("mcp__{server}__"), verdict_from(f))
    }
}

/// One key's (or server's) [`crate::tools::ToolFilter`] answer as a verdict.
fn verdict_from(f: crate::tools::ToolFilter) -> ToolVerdict {
    if let Some(w) = f.withheld.into_iter().next() {
        return ToolVerdict {
            allowed: false,
            reason: w.reason,
            asset_id: w.asset_id,
            chain_failed: w.chain_failed,
            unregistered: w.reason == "unregistered",
            would_deny: None,
        };
    }
    if f.allowed.is_empty() {
        return ToolVerdict::withhold("gate_error");
    }
    let unregistered = !f.unregistered.is_empty();
    ToolVerdict {
        unregistered,
        ..ToolVerdict::allow(if unregistered {
            "unregistered"
        } else {
            "grant"
        })
    }
}

fn key_valid(key: &str) -> bool {
    !key.is_empty()
        && key.len() <= MAX_TOOL_KEY
        && key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

/// The key as the gate may show it: a valid key unchanged; otherwise every character outside `[A-Za-z0-9_.:-]`
/// becomes `_`, cut to 128 bytes, `-` when empty.
pub(crate) fn shown(key: &str) -> String {
    if key_valid(key) {
        return key.to_owned();
    }
    let s: String = key
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | ':' | '-') {
                c
            } else {
                '_'
            }
        })
        .take(MAX_TOOL_KEY)
        .collect();
    if s.is_empty() {
        "-".to_owned()
    } else {
        s
    }
}

/// `[AgentQila: the call to tool "<key>" was withheld: it is not permitted in this workspace (<reason>)]`.
/// The key is cut to 128 bytes (made key-shaped first when it is not a valid key) and JSON-escaped; the reason is
/// shown the same way. Nothing else is quoted.
pub fn notice(key: &str, reason: &str) -> String {
    let k = serde_json::to_string(&shown(key)).unwrap_or_else(|_| "\"-\"".to_owned());
    format!(
        "[AgentQila: the call to tool {k} was withheld: it is not permitted in this workspace ({})]",
        shown(reason)
    )
}

/// A withheld or refused tool, as the gate reports it.
#[derive(Clone, Debug)]
struct Held {
    key: String,
    reason: &'static str,
    asset_id: Option<String>,
    chain_failed: Option<usize>,
}

impl Held {
    fn of(key: &str, v: &ToolVerdict) -> Held {
        Held {
            key: shown(key),
            reason: v.reason,
            asset_id: v.asset_id.clone(),
            chain_failed: v.chain_failed,
        }
    }

    fn error() -> Held {
        Held::of("-", &ToolVerdict::withhold("gate_error"))
    }

    fn json(&self) -> Value {
        json!({"key": self.key, "reason": self.reason, "asset_id": self.asset_id, "chain_failed": self.chain_failed})
    }
}

fn held_json(h: &[Held]) -> Value {
    Value::Array(h.iter().map(Held::json).collect())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Block {
    Permitted,
    Withheld,
    Other,
}

/// Index of the legacy `function_call` "call" of a chat choice in the per-call state.
const LEGACY: u64 = u64::MAX;

/// The tool gate of one request (section 5.4).
pub struct ToolGate<D: ToolDecider> {
    decider: D,
    shape: Shape,
    cache: HashMap<String, ToolVerdict>,
    failed: bool,
    /// Anthropic block index / Responses output index -> what the gate did with it.
    blocks: HashMap<u64, Block>,
    /// OpenAI chat (choice index, tool-call index) -> what the gate did with it, and the permitted name.
    calls: HashMap<(u64, u64), (Block, String)>,
    /// Responses output index -> the name a permitted call started with.
    names: HashMap<u64, Option<String>>,
    /// OpenAI chat choice index -> (a call withheld, a permitted call sent).
    choices: HashMap<u64, (bool, bool)>,
    permitted_sent: bool,
    replaced: usize,
    all: Vec<Held>,
    /// Anthropic: the id of each withheld call -> its notice, which also stands in for that call's result block
    /// (a server tool's or MCP connector's `*_tool_result`).
    withheld_ids: HashMap<String, String>,
    /// Responses `mcp_list_tools`: the listed keys already reported withheld (a list is seen again in `.done` and in
    /// `response.completed`).
    listed: HashSet<String>,
    /// Capability governance `observe` (G1): allowed keys `enforce` would withhold, not yet reported.
    observed: Vec<Held>,
    observed_keys: HashSet<String>,
}

impl<D: ToolDecider> ToolGate<D> {
    /// A gate for one request of this shape.
    pub fn new(decider: D, shape: Shape) -> Self {
        ToolGate {
            decider,
            shape,
            cache: HashMap::new(),
            failed: false,
            blocks: HashMap::new(),
            calls: HashMap::new(),
            names: HashMap::new(),
            choices: HashMap::new(),
            permitted_sent: false,
            replaced: 0,
            all: Vec::new(),
            withheld_ids: HashMap::new(),
            listed: HashSet::new(),
            observed: Vec::new(),
            observed_keys: HashSet::new(),
        }
    }

    /// Note an observe-mode would-deny once per key.
    fn observe(&mut self, key: &str, v: &ToolVerdict) {
        if let Some(w) = v.would_deny {
            if self.observed_keys.insert(key.to_owned()) {
                self.observed.push(Held {
                    key: shown(key),
                    reason: w,
                    asset_id: v.asset_id.clone(),
                    chain_failed: None,
                });
            }
        }
    }

    /// The not yet reported would-deny entries as a `,"observed":[...]` suffix, or nothing (so a gate without
    /// governance answers byte for byte as before G1).
    fn observed_suffix(&mut self) -> String {
        if self.observed.is_empty() {
            return String::new();
        }
        let h = std::mem::take(&mut self.observed);
        format!(",\"observed\":{}", held_json(&h))
    }

    /// The request shape.
    pub fn shape(&self) -> Shape {
        self.shape
    }

    /// The verdict for a key (cached): an invalid key is withheld `invalid_tool` without asking the decider.
    fn verdict(&mut self, key: &str) -> ToolVerdict {
        if !key_valid(key) {
            return ToolVerdict::withhold("invalid_tool");
        }
        if let Some(v) = self.cache.get(key) {
            return v.clone();
        }
        let v = self.decider.decide(key);
        self.observe(key, &v);
        self.cache.insert(key.to_owned(), v.clone());
        v
    }

    /// The verdict for what an entry asks for: allowed iff every key (or the whole server) is. Answers the key to
    /// report (the first that failed, else the first), its verdict, and every passed key with its `unregistered`.
    fn ask_verdict(&mut self, ask: &Ask) -> (String, ToolVerdict, Vec<(String, bool)>) {
        match ask {
            Ask::Server(server) => {
                let key = format!("mcp__{server}__");
                let v = if key_valid(&key) && !server.is_empty() {
                    self.decider.decide_server(server)
                } else {
                    ToolVerdict::withhold("invalid_tool")
                };
                self.observe(&key, &v);
                let passed = if v.allowed {
                    vec![(key.clone(), v.unregistered)]
                } else {
                    vec![]
                };
                (key, v, passed)
            }
            Ask::Keys(keys) => {
                let mut passed = Vec::new();
                for k in keys {
                    let v = self.verdict(k);
                    if !v.allowed {
                        return (k.clone(), v, vec![]);
                    }
                    passed.push((k.clone(), v.unregistered));
                }
                let first = keys.first().cloned().unwrap_or_else(|| "-".to_owned());
                (first, ToolVerdict::allow("grant"), passed)
            }
        }
    }

    /// The verdict for a tool call in a reply or stream: after a failure every call is withheld `gate_error`.
    fn call_verdict(&mut self, key: Option<&str>) -> (String, ToolVerdict) {
        match key {
            Some(k) if !self.failed => (k.to_owned(), self.verdict(k)),
            Some(k) => (k.to_owned(), ToolVerdict::withhold("gate_error")),
            None => ("-".to_owned(), ToolVerdict::withhold("gate_error")),
        }
    }

    fn hold(&mut self, h: Held, out: &mut Vec<Held>) {
        self.all.push(h.clone());
        out.push(h);
    }

    // ---------------------------------------------------------------------------------------------------------------
    // Request
    // ---------------------------------------------------------------------------------------------------------------

    /// Filter the request's tool fields (see the module docs for the answer).
    pub fn filter_request(&mut self, fields_json: &str) -> String {
        let refuse = |code: &str, withheld: Vec<Held>| {
            json!({"ok": true, "changed": false, "set": {}, "remove": [], "refuse": code,
                   "report": {"allowed": 0, "withheld": held_json(&withheld), "unregistered": []}})
            .to_string()
        };
        if self.shape == Shape::GeminiGenerate {
            return self.filter_request_gemini(fields_json);
        }
        let lists: &[&str] = match self.shape {
            Shape::OpenaiChat => &["tools", "functions"],
            Shape::AnthropicMessages => &["tools", "mcp_servers"],
            Shape::OpenaiResponses | Shape::CohereChat | Shape::BedrockConverse => &["tools"],
            Shape::GeminiGenerate => &[],
        };
        // The cap is checked on a byte scan before anything is parsed into values (the last member of a name wins,
        // as serde_json reads it).
        let Some(raw) = members(fields_json) else {
            return refuse("invalid_tools", vec![]);
        };
        let total: usize = lists
            .iter()
            .filter_map(|f| raw.iter().rev().find(|(k, _)| k == f))
            .filter_map(|(_, r)| fields_json.get(r.clone()).and_then(elements))
            .map(|e| e.len())
            .sum();
        if total > MAX_TOOL_ENTRIES {
            return refuse("invalid_tools", vec![]);
        }
        let Ok(Value::Object(fields)) = serde_json::from_str::<Value>(fields_json) else {
            return refuse("invalid_tools", vec![]);
        };
        if self.shape == Shape::OpenaiResponses {
            let nested_total: usize = fields.get("input").and_then(Value::as_array).into_iter().flatten()
                .filter(|item| item.get("type").and_then(Value::as_str) == Some("additional_tools"))
                .filter_map(|item| item.get("tools").and_then(Value::as_array)).map(Vec::len).sum();
            if total.saturating_add(nested_total) > MAX_TOOL_ENTRIES {
                return refuse("invalid_tools", vec![]);
            }
        }
        let mut allowed = 0usize;
        let mut withheld: Vec<Held> = Vec::new();
        let mut withheld_keys: HashSet<String> = HashSet::new();
        let mut unregistered: Vec<String> = Vec::new();
        let mut unregistered_keys: HashSet<String> = HashSet::new();
        let mut set: Vec<(String, String)> = Vec::new();
        let mut remove: Vec<&str> = Vec::new();
        for &field in lists {
            let entries = match fields.get(field) {
                None | Some(Value::Null) => continue,
                Some(Value::Array(a)) => a,
                Some(_) => return refuse("invalid_tools", vec![]),
            };
            let Some(text) = raw
                .iter()
                .rev()
                .find(|(k, _)| k == field)
                .map(|(_, r)| &fields_json[r.clone()])
            else {
                return refuse("invalid_tools", vec![]);
            };
            let Some(spans) = elements(text) else {
                return refuse("invalid_tools", vec![]);
            };
            if spans.len() != entries.len() {
                return refuse("invalid_tools", vec![]);
            }
            let mut kept: Vec<usize> = Vec::new();
            let mut moved_cc: Option<&str> = None;
            for (i, e) in entries.iter().enumerate() {
                let asked = if self.shape == Shape::BedrockConverse { bedrock_entry_ask(e) } else { entry_ask(field, e) };
                let Some(ask) = asked else {
                    return refuse("invalid_tools", vec![]);
                };
                let (key, v, passed) = self.ask_verdict(&ask);
                if v.allowed {
                    allowed += 1;
                    kept.push(i);
                    for (k, unreg) in passed {
                        if unreg && unregistered_keys.insert(k.clone()) {
                            unregistered.push(k);
                        }
                    }
                } else {
                    let entry_text = &text[spans[i].clone()];
                    if e.get("cache_control").is_some() {
                        moved_cc = members(entry_text).and_then(|m| {
                            m.into_iter()
                                .rev()
                                .find(|(k, _)| k == "cache_control")
                                .map(|(_, r)| &entry_text[r])
                        });
                    }
                    let h = Held::of(&key, &v);
                    if withheld_keys.insert(h.key.clone()) {
                        withheld.push(h);
                    }
                }
            }
            if kept.len() == entries.len() {
                continue;
            }
            if kept.is_empty() {
                if field == "tools" {
                    remove.extend(["tools", "tool_choice"]);
                    if !matches!(self.shape, Shape::AnthropicMessages | Shape::BedrockConverse) {
                        remove.push("parallel_tool_calls");
                    }
                } else if field == "functions" {
                    remove.extend(["functions", "function_call"]);
                } else {
                    remove.push(field);
                }
                continue;
            }
            let mut parts: Vec<String> = kept
                .iter()
                .map(|&i| text[spans[i].clone()].to_owned())
                .collect();
            if let (Some(cc), Some(&last)) = (moved_cc, kept.last()) {
                if entries[last].get("cache_control").is_none() {
                    if let Some(p) = parts.last_mut() {
                        *p = with_member(p, "cache_control", cc);
                    }
                }
            }
            set.push((field.to_owned(), format!("[{}]", parts.join(","))));
        }
        // A tool_choice (or legacy function_call) naming a withheld tool is refused: nothing is forwarded.
        let mut forced: Vec<Ask> = Vec::new();
        if let Some(c) = fields.get("tool_choice") {
            if self.shape == Shape::BedrockConverse {
                forced.extend(bedrock_choice_asks(c));
            } else {
                forced.extend(choice_asks(c));
            }
        }
        if self.shape == Shape::OpenaiChat {
            if let Some(Value::Object(fc)) = fields.get("function_call") {
                if let Some(n) = fc.get("name") {
                    forced.push(Ask::Keys(vec![n.as_str().unwrap_or("").to_owned()]));
                }
            }
        }
        for ask in forced {
            let (key, v, _) = self.ask_verdict(&ask);
            if !v.allowed {
                let h = Held::of(&key, &v);
                if withheld_keys.insert(h.key.clone()) {
                    withheld.push(h);
                }
                self.all.extend(withheld.iter().cloned());
                return refuse("tool_not_permitted", withheld);
            }
        }
        // Codex may introduce tools at a particular position in Responses history. Apply the
        // same decisions there; accepting the input item must never bypass workspace tool policy.
        if self.shape == Shape::OpenaiResponses {
            if let Some(Value::Array(items)) = fields.get("input") {
                let mut items = items.clone();
                let mut input_changed = false;
                for item in &mut items {
                    if item.get("type").and_then(Value::as_str) != Some("additional_tools") {
                        continue;
                    }
                    let Some(tools) = item.get("tools").filter(|v| v.is_array()) else {
                        return refuse("invalid_tools", withheld);
                    };
                    let held_before = self.all.len();
                    let result: Value = serde_json::from_str(&self.filter_request(&json!({"tools": tools}).to_string()))
                        .unwrap_or(Value::Null);
                    if result.get("ok") != Some(&Value::Bool(true)) {
                        return refuse("tool_policy_unavailable", withheld);
                    }
                    let nested = &result["report"];
                    if let Some(code) = result.get("refuse").and_then(Value::as_str) {
                        return refuse(code, withheld);
                    }
                    allowed += nested["allowed"].as_u64().unwrap_or(0) as usize;
                    // Decisions also live in self.all; keep the public report complete.
                    for value in nested["withheld"].as_array().into_iter().flatten() {
                        if let Some(key) = value.get("key").and_then(Value::as_str) {
                            if withheld_keys.insert(key.to_owned()) {
                                if let Some(h) = self.all.iter().rev().find(|h| h.key == key) {
                                    withheld.push(h.clone());
                                }
                            }
                        }
                    }
                    for value in nested["unregistered"].as_array().into_iter().flatten().filter_map(Value::as_str) {
                        if unregistered_keys.insert(value.to_owned()) {
                            unregistered.push(value.to_owned());
                        }
                    }
                    // The outer filter appends the combined report once, below.
                    self.all.truncate(held_before);
                    if result.get("changed") == Some(&Value::Bool(true)) {
                        item["tools"] = result["set"].get("tools").cloned().unwrap_or_else(|| json!([]));
                        input_changed = true;
                    }
                }
                if input_changed {
                    set.push(("input".to_owned(), Value::Array(items).to_string()));
                }
            }
        }
        self.all.extend(withheld.iter().cloned());
        let changed = !set.is_empty() || !remove.is_empty();
        let set_text = format!(
            "{{{}}}",
            set.iter()
                .map(|(k, v)| format!("{}:{v}", json!(k)))
                .collect::<Vec<_>>()
                .join(",")
        );
        let observed = self.observed_suffix();
        format!(
            "{{\"ok\":true,\"changed\":{changed},\"set\":{set_text},\"remove\":{},\"refuse\":null,\"report\":{}{observed}}}",
            json!(remove),
            json!({"allowed": allowed, "withheld": held_json(&withheld), "unregistered": unregistered})
        )
    }

    // ---------------------------------------------------------------------------------------------------------------
    // Reply
    // ---------------------------------------------------------------------------------------------------------------

    /// Withhold tool calls in a non-streamed reply body (see the module docs for the answer).
    pub fn reply(&mut self, body_json: &str) -> String {
        let mut out = Vec::new();
        let Ok(mut v) = serde_json::from_str::<Value>(body_json) else {
            if has_tool_marker(body_json) {
                self.hold(Held::error(), &mut out);
                return json!({"ok": false, "error": "gate_error", "changed": true, "body": null,
                              "withheld": held_json(&out)})
                .to_string();
            }
            return json!({"ok": true, "changed": false, "body": null, "withheld": []}).to_string();
        };
        let changed = match self.shape {
            Shape::AnthropicMessages => self.anthropic_message(&mut v, &mut out),
            Shape::OpenaiChat => self.chat_reply(&mut v, &mut out),
            Shape::OpenaiResponses => self.responses_reply(&mut v, false, &mut out),
            Shape::CohereChat => self.cohere_reply(&mut v, &mut out),
            Shape::BedrockConverse => self.bedrock_reply(&mut v, &mut out),
            Shape::GeminiGenerate => self.gemini_reply(&mut v, &mut out),
        };
        if !changed {
            return json!({"ok": true, "changed": false, "body": null, "withheld": []}).to_string();
        }
        json!({"ok": true, "changed": true, "body": v.to_string(), "withheld": held_json(&out)})
            .to_string()
    }

    /// Anthropic message (a reply, or `message_start`'s message): withheld `tool_use` blocks become text NOTICE
    /// blocks; `stop_reason: tool_use` becomes `end_turn` when none remains.
    fn anthropic_message(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        let Some(content) = v.get_mut("content").and_then(Value::as_array_mut) else {
            return self.scrub(v, out);
        };
        let mut changed = false;
        for block in content.iter_mut() {
            let Some(name) = anthropic_call(block) else {
                if let Some(n) = self.withheld_result(block) {
                    *block = json!({"type": "text", "text": n});
                    changed = true;
                }
                continue;
            };
            let (key, verdict) = self.call_verdict(name.as_deref());
            if verdict.allowed {
                continue;
            }
            let n = notice(&key, verdict.reason);
            if let Some(id) = block.get("id").and_then(Value::as_str) {
                self.withheld_ids.insert(id.to_owned(), n.clone());
            }
            *block = json!({"type": "text", "text": n});
            self.replaced += 1;
            self.hold(Held::of(&key, &verdict), out);
            changed = true;
        }
        let remains = content
            .iter()
            .any(|b| b.get("type").and_then(Value::as_str) == Some("tool_use"));
        if changed && !remains && v.get("stop_reason").and_then(Value::as_str) == Some("tool_use") {
            v["stop_reason"] = json!("end_turn");
        }
        changed
    }

    /// The notice for an Anthropic `*_tool_result` block whose call (`tool_use_id`) was withheld; `None` otherwise.
    fn withheld_result(&self, block: &Value) -> Option<String> {
        let ty = block.get("type").and_then(Value::as_str)?;
        if !ty.ends_with("_tool_result") {
            return None;
        }
        let id = block.get("tool_use_id").and_then(Value::as_str)?;
        self.withheld_ids.get(id).cloned()
    }

    /// A Responses `mcp_list_tools` item: each listed tool is decided as `mcp__<server_label>__<name>`; a withheld
    /// one leaves `tools` (reported once per request), a nameless one too (`gate_error`). True when the list changed.
    fn filter_listed(&mut self, item: &mut Value, out: &mut Vec<Held>) -> bool {
        let label = item
            .get("server_label")
            .and_then(Value::as_str)
            .map(str::to_owned);
        let Some(tools) = item.get_mut("tools") else {
            return false;
        };
        let Some(list) = tools.as_array_mut() else {
            if tools.is_null() {
                return false;
            }
            *tools = json!([]);
            self.hold(Held::error(), out);
            return true;
        };
        let mut changed = false;
        let mut keep = Vec::new();
        for t in list.drain(..) {
            let key = label
                .as_deref()
                .zip(t.get("name").and_then(Value::as_str))
                .map(|(s, n)| mcp_key(s, n));
            let (key, verdict) = self.call_verdict(key.as_deref());
            if verdict.allowed {
                keep.push(t);
                continue;
            }
            changed = true;
            if self.listed.insert(key.clone()) {
                self.hold(Held::of(&key, &verdict), out);
            }
        }
        *list = keep;
        changed
    }

    /// OpenAI chat reply: withheld entries leave `message.tool_calls` (the key goes when empty), a withheld legacy
    /// `message.function_call` goes; NOTICE is appended to `message.content`; `finish_reason` becomes `stop` when no
    /// call remains.
    fn chat_reply(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        let Some(choices) = v.get_mut("choices").and_then(Value::as_array_mut) else {
            return self.scrub(v, out);
        };
        let mut changed = false;
        for choice in choices.iter_mut() {
            let Some(choice) = choice.as_object_mut() else {
                continue;
            };
            let Some(Value::Object(msg)) = choice.get_mut("message") else {
                let mut c = Value::Object(std::mem::take(choice));
                changed |= self.scrub(&mut c, out);
                if let Value::Object(m) = c {
                    *choice = m;
                }
                continue;
            };
            let mut notices = Vec::new();
            if let Some(tc) = msg.remove("tool_calls") {
                match tc {
                    Value::Array(entries) => {
                        let mut keep = Vec::new();
                        for e in entries {
                            let name = call_name(&e).ok().flatten();
                            let (key, verdict) = self.call_verdict(name.as_deref());
                            if verdict.allowed {
                                keep.push(e);
                            } else {
                                notices.push(notice(&key, verdict.reason));
                                self.replaced += 1;
                                self.hold(Held::of(&key, &verdict), out);
                            }
                        }
                        if !keep.is_empty() {
                            msg.insert("tool_calls".into(), Value::Array(keep));
                        }
                    }
                    Value::Null => {
                        msg.insert("tool_calls".into(), Value::Null);
                    }
                    _ => {
                        notices.push(notice("-", "gate_error"));
                        self.replaced += 1;
                        self.hold(Held::error(), out);
                    }
                }
            }
            if let Some(fc) = msg.remove("function_call") {
                if fc.is_null() {
                    msg.insert("function_call".into(), fc);
                } else {
                    let (key, verdict) = self.call_verdict(fc.get("name").and_then(Value::as_str));
                    if verdict.allowed {
                        msg.insert("function_call".into(), fc);
                    } else {
                        notices.push(notice(&key, verdict.reason));
                        self.replaced += 1;
                        self.hold(Held::of(&key, &verdict), out);
                    }
                }
            }
            if notices.is_empty() {
                continue;
            }
            changed = true;
            append_content(msg, &notices);
            let calls_left = msg.get("tool_calls").is_some_and(|t| !t.is_null())
                || msg.get("function_call").is_some_and(|t| !t.is_null());
            let fr = choice.get("finish_reason").and_then(Value::as_str);
            if !calls_left && matches!(fr, Some("tool_calls" | "function_call")) {
                choice.insert("finish_reason".into(), json!("stop"));
            }
        }
        changed
    }

    /// Cohere v2 chat reply: withheld entries leave `message.tool_calls` (the key goes when empty), NOTICE is added
    /// to `message.content` as a text block, and `finish_reason` becomes `COMPLETE` when no call remains.
    fn cohere_reply(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        if !v.get("message").is_some_and(Value::is_object) {
            return self.scrub(v, out);
        }
        let mut notices = Vec::new();
        let mut calls_left = false;
        if let Some(Value::Object(msg)) = v.get_mut("message") {
            if let Some(tc) = msg.remove("tool_calls") {
                match tc {
                    Value::Array(entries) => {
                        let mut keep = Vec::new();
                        for e in entries {
                            let name = call_name(&e).ok().flatten();
                            let (key, verdict) = self.call_verdict(name.as_deref());
                            if verdict.allowed {
                                keep.push(e);
                            } else {
                                notices.push(notice(&key, verdict.reason));
                                self.replaced += 1;
                                self.hold(Held::of(&key, &verdict), out);
                            }
                        }
                        calls_left = !keep.is_empty();
                        if calls_left {
                            msg.insert("tool_calls".into(), Value::Array(keep));
                        }
                    }
                    Value::Null => {
                        msg.insert("tool_calls".into(), Value::Null);
                    }
                    _ => {
                        notices.push(notice("-", "gate_error"));
                        self.replaced += 1;
                        self.hold(Held::error(), out);
                    }
                }
            }
            if !notices.is_empty() {
                match msg.get_mut("content") {
                    Some(Value::Array(parts)) => {
                        for n in &notices {
                            parts.push(json!({"type": "text", "text": n}));
                        }
                    }
                    Some(Value::String(s)) if !s.is_empty() => {
                        for n in &notices {
                            s.push('\n');
                            s.push_str(n);
                        }
                    }
                    _ => {
                        let blocks: Vec<Value> = notices.iter().map(|n| json!({"type": "text", "text": n})).collect();
                        msg.insert("content".into(), Value::Array(blocks));
                    }
                }
            }
        }
        if notices.is_empty() {
            return false;
        }
        if !calls_left && v.get("finish_reason").and_then(Value::as_str) == Some("TOOL_CALL") {
            v["finish_reason"] = json!("COMPLETE");
        }
        true
    }

    /// One Cohere v2 chat stream event. A `tool-call-start` decides its call (it must name the tool); a withheld
    /// call is replaced by a text content block (`content-start`, `content-delta`, `content-end`) carrying NOTICE,
    /// its deltas and end dropped; a delta or end of a call never started fails closed. `message-end` with
    /// `TOOL_CALL` becomes `COMPLETE` when a call was withheld and none was permitted.
    fn cohere_event(&mut self, v: &mut Value, out: &mut Vec<Held>) -> Act {
        let ty = v.get("type").and_then(Value::as_str).unwrap_or("").to_owned();
        let index = v.get("index").and_then(Value::as_u64);
        match ty.as_str() {
            "tool-call-start" => {
                let Some(index) = index else {
                    self.fail_closed(out);
                    return Act::Drop;
                };
                let call = v.pointer("/delta/message/tool_calls").cloned().unwrap_or(Value::Null);
                let name = call_name(&call).ok().flatten();
                let (key, verdict) = match name.as_deref() {
                    Some(n) => self.call_verdict(Some(n)),
                    None => {
                        self.fail_closed(out);
                        ("-".to_owned(), ToolVerdict::withhold("gate_error"))
                    }
                };
                if name.is_some() && verdict.allowed {
                    self.calls.insert((0, index), (Block::Permitted, name.unwrap_or_default()));
                    self.choices.entry(0).or_default().1 = true;
                    self.permitted_sent = true;
                    return Act::Pass;
                }
                if name.is_some() {
                    self.hold(Held::of(&key, &verdict), out);
                }
                self.calls.insert((0, index), (Block::Withheld, String::new()));
                self.choices.entry(0).or_default().0 = true;
                self.replaced += 1;
                let at = 1000 + index;
                let text = notice(&key, verdict.reason);
                Act::Replace(vec![
                    ("content-start".into(), json!({"type": "content-start", "index": at,
                        "delta": {"message": {"content": {"type": "text", "text": ""}}}})),
                    ("content-delta".into(), json!({"type": "content-delta", "index": at,
                        "delta": {"message": {"content": {"text": text}}}})),
                    ("content-end".into(), json!({"type": "content-end", "index": at})),
                ])
            }
            "tool-call-delta" | "tool-call-end" => match index.and_then(|i| self.calls.get(&(0, i))) {
                Some((Block::Permitted, _)) => Act::Pass,
                Some(_) => Act::Drop,
                None => {
                    self.fail_closed(out);
                    Act::Drop
                }
            },
            "message-end" => {
                let (withheld, permitted) = self.choices.get(&0).copied().unwrap_or_default();
                if withheld && !permitted && v.pointer("/delta/finish_reason").and_then(Value::as_str) == Some("TOOL_CALL") {
                    v["delta"]["finish_reason"] = json!("COMPLETE");
                    return Act::Replace(vec![("message-end".into(), v.take())]);
                }
                Act::Pass
            }
            _ => Act::Pass,
        }
    }

    /// OpenAI Responses reply (or the `response` of `response.completed` / `.incomplete`): each withheld
    /// `function_call` output item becomes an assistant message with NOTICE. From a stream, items the stream already
    /// withheld are replaced again without a second record.
    fn responses_reply(&mut self, v: &mut Value, from_stream: bool, out: &mut Vec<Held>) -> bool {
        let Some(items) = v.get_mut("output").and_then(Value::as_array_mut) else {
            return self.scrub(v, out);
        };
        let mut changed = false;
        for (pos, item) in items.iter_mut().enumerate() {
            if item.get("type").and_then(Value::as_str) == Some("mcp_list_tools") {
                changed |= self.filter_listed(item, out);
                continue;
            }
            let Some(name) = responses_call(item) else {
                continue;
            };
            let known = from_stream && self.blocks.get(&(pos as u64)) == Some(&Block::Withheld);
            let (key, verdict) = self.call_verdict(name.as_deref());
            if known {
                let reason = if verdict.allowed {
                    "gate_error"
                } else {
                    verdict.reason
                };
                *item = message_item(&notice(&key, reason));
                changed = true;
                continue;
            }
            if verdict.allowed {
                continue;
            }
            *item = message_item(&notice(&key, verdict.reason));
            self.replaced += 1;
            self.hold(Held::of(&key, &verdict), out);
            changed = true;
        }
        changed
    }

    /// Gemini reply (or one stream chunk, which is a whole `GenerateContentResponse`): a withheld `functionCall` part
    /// becomes a text part with NOTICE (Gemini has no tool-call finish reason, so `finishReason` stays). A body
    /// without `candidates` that mentions a call anywhere is scrubbed (`gate_error`).
    fn gemini_reply(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        if !v.is_object() {
            return false;
        }
        if !v.get("candidates").is_some_and(Value::is_array) {
            let t = v.to_string();
            if v.get("candidates").is_some_and(|c| !c.is_null()) || t.contains("unctionCall") || t.contains("function_call") {
                return self.gemini_scrub(v, out);
            }
            return false;
        }
        let Some(cands) = v.get_mut("candidates").and_then(Value::as_array_mut) else { return false };
        let mut changed = false;
        for cand in cands.iter_mut() {
            let Some(content) = cand.get_mut("content") else { continue };
            if !content.get("parts").is_some_and(Value::is_array) {
                let t = content.to_string();
                if t.contains("unctionCall") || t.contains("function_call") {
                    changed |= self.gemini_scrub(content, out);
                }
                continue;
            }
            let Some(parts) = content.get_mut("parts").and_then(Value::as_array_mut) else { continue };
            for part in parts.iter_mut() {
                for field in ["functionCall", "function_call"] {
                    let Some(call) = part.get(field) else { continue };
                    if call.is_null() {
                        continue;
                    }
                    let name = call.get("name").and_then(Value::as_str).map(str::to_owned);
                    let (key, verdict) = self.call_verdict(name.as_deref());
                    if verdict.allowed {
                        continue;
                    }
                    *part = json!({"text": notice(&key, verdict.reason)});
                    self.replaced += 1;
                    self.hold(Held::of(&key, &verdict), out);
                    changed = true;
                    break;
                }
            }
        }
        changed
    }

    /// A Gemini body that is not its shape: every call in it is replaced by a notice part (`gate_error`).
    fn gemini_scrub(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        match v {
            Value::Object(o) => {
                if o.contains_key("functionCall") || o.contains_key("function_call") {
                    let name = o
                        .get("functionCall")
                        .or_else(|| o.get("function_call"))
                        .and_then(|c| c.get("name"))
                        .and_then(Value::as_str)
                        .unwrap_or("-");
                    let key = shown(name);
                    *v = json!({"text": notice(&key, "gate_error")});
                    self.replaced += 1;
                    self.hold(Held::of(&key, &ToolVerdict::withhold("gate_error")), out);
                    return true;
                }
                let mut changed = false;
                for (_, child) in o.iter_mut() {
                    changed |= self.gemini_scrub(child, out);
                }
                changed
            }
            Value::Array(a) => {
                let mut changed = false;
                for child in a.iter_mut() {
                    changed |= self.gemini_scrub(child, out);
                }
                changed
            }
            _ => false,
        }
    }

    /// Gemini request: `tools[]` entries each hold `functionDeclarations[]` (decided by name), built-in tools
    /// (decided by their snake_case member name, `google_search`, `code_execution`, ...) and `mcpServers[]` (decided
    /// by server). A withheld declaration or built-in leaves its entry; an emptied entry goes; no tool left removes
    /// `tools` and `toolConfig`. `toolConfig.functionCallingConfig.allowedFunctionNames` naming a withheld tool is
    /// refused.
    fn filter_request_gemini(&mut self, fields_json: &str) -> String {
        let refuse = |code: &str, withheld: Vec<Held>| {
            json!({"ok": true, "changed": false, "set": {}, "remove": [], "refuse": code,
                   "report": {"allowed": 0, "withheld": held_json(&withheld), "unregistered": []}})
            .to_string()
        };
        let Ok(Value::Object(fields)) = serde_json::from_str::<Value>(fields_json) else {
            return refuse("invalid_tools", vec![]);
        };
        let mut allowed = 0usize;
        let mut withheld: Vec<Held> = Vec::new();
        let mut withheld_keys: HashSet<String> = HashSet::new();
        let mut unregistered: Vec<String> = Vec::new();
        let mut unregistered_keys: HashSet<String> = HashSet::new();
        let mut set = Map::new();
        let mut remove: Vec<&str> = Vec::new();
        let mut changed = false;
        match fields.get("tools") {
            None | Some(Value::Null) => {}
            Some(Value::Array(entries)) => {
                let mut total = 0usize;
                for e in entries {
                    let Some(o) = e.as_object() else { return refuse("invalid_tools", vec![]) };
                    total += 1 + o.values().map(|v| v.as_array().map_or(0, Vec::len)).sum::<usize>();
                }
                if total > MAX_TOOL_ENTRIES {
                    return refuse("invalid_tools", vec![]);
                }
                let mut kept_entries: Vec<Value> = Vec::new();
                for e in entries {
                    let Some(o) = e.as_object() else { return refuse("invalid_tools", vec![]) };
                    let mut out = Map::new();
                    let mut entry_changed = false;
                    for (k, v) in o {
                        let (asks, list): (Vec<Ask>, Option<&Vec<Value>>) = match k.as_str() {
                            "functionDeclarations" | "function_declarations" | "mcpServers" | "mcp_servers" => {
                                let Some(list) = v.as_array() else { return refuse("invalid_tools", vec![]) };
                                let server = k.starts_with("mcp");
                                let mut asks = Vec::new();
                                for d in list {
                                    let Some(n) = d.get("name").and_then(Value::as_str) else {
                                        return refuse("invalid_tools", vec![]);
                                    };
                                    asks.push(if server { Ask::Server(n.to_owned()) } else { Ask::Keys(vec![n.to_owned()]) });
                                }
                                (asks, Some(list))
                            }
                            other => (vec![Ask::Keys(vec![snake_case(other)])], None),
                        };
                        let mut keep: Vec<bool> = Vec::new();
                        for ask in &asks {
                            let (key, verdict, passed) = self.ask_verdict(ask);
                            if verdict.allowed {
                                allowed += 1;
                                for (pk, unreg) in passed {
                                    if unreg && unregistered_keys.insert(pk.clone()) {
                                        unregistered.push(pk);
                                    }
                                }
                                keep.push(true);
                            } else {
                                let h = Held::of(&key, &verdict);
                                if withheld_keys.insert(h.key.clone()) {
                                    withheld.push(h);
                                }
                                keep.push(false);
                            }
                        }
                        match list {
                            Some(list) => {
                                let kept: Vec<Value> =
                                    list.iter().zip(&keep).filter(|(_, k)| **k).map(|(d, _)| d.clone()).collect();
                                if kept.len() != list.len() {
                                    entry_changed = true;
                                }
                                if !kept.is_empty() {
                                    out.insert(k.clone(), Value::Array(kept));
                                }
                            }
                            None => {
                                if keep.first() == Some(&true) {
                                    out.insert(k.clone(), v.clone());
                                } else {
                                    entry_changed = true;
                                }
                            }
                        }
                    }
                    if entry_changed {
                        changed = true;
                    }
                    if !out.is_empty() {
                        kept_entries.push(Value::Object(out));
                    } else if !o.is_empty() {
                        changed = true;
                    }
                }
                if kept_entries.is_empty() && !entries.is_empty() {
                    remove.extend(["tools", "toolConfig", "tool_config"]);
                } else if changed {
                    set.insert("tools".into(), Value::Array(kept_entries));
                }
            }
            Some(_) => return refuse("invalid_tools", vec![]),
        }
        // a forced or restricted tool that is withheld is refused
        let mut forced: Vec<Ask> = Vec::new();
        for k in ["toolConfig", "tool_config"] {
            let Some(cfg) = fields.get(k) else { continue };
            for fk in ["functionCallingConfig", "function_calling_config"] {
                let Some(fc) = cfg.get(fk) else { continue };
                for nk in ["allowedFunctionNames", "allowed_function_names"] {
                    match fc.get(nk) {
                        None | Some(Value::Null) => {}
                        Some(list) => match strings(list) {
                            Some(names) => forced.extend(names.into_iter().map(|n| Ask::Keys(vec![n]))),
                            None => forced.push(Ask::Keys(vec![String::new()])),
                        },
                    }
                }
            }
        }
        for ask in forced {
            let (key, v, _) = self.ask_verdict(&ask);
            if !v.allowed {
                let h = Held::of(&key, &v);
                if withheld_keys.insert(h.key.clone()) {
                    withheld.push(h);
                }
                self.all.extend(withheld.iter().cloned());
                return refuse("tool_not_permitted", withheld);
            }
        }
        self.all.extend(withheld.iter().cloned());
        let changed = !set.is_empty() || !remove.is_empty();
        json!({"ok": true, "changed": changed, "set": Value::Object(set), "remove": remove, "refuse": null,
               "report": {"allowed": allowed, "withheld": held_json(&withheld), "unregistered": unregistered}})
        .to_string()
    }

    /// A body that is not its shape: every tool call anywhere in it is replaced (`gate_error`), in place.
    fn scrub(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        match v {
            Value::Object(o) => {
                if self.shape == Shape::BedrockConverse && o.contains_key("toolUse") {
                    let name = o.get("toolUse").and_then(|u| u.get("name")).and_then(Value::as_str);
                    let key = shown(name.unwrap_or("-"));
                    *v = json!({"text": notice(&key, "gate_error")});
                    self.replaced += 1;
                    self.hold(Held::of(&key, &ToolVerdict::withhold("gate_error")), out);
                    return true;
                }
                let ty = o.get("type").and_then(Value::as_str);
                if matches!(
                    ty,
                    Some(
                        "tool_use"
                            | "server_tool_use"
                            | "mcp_tool_use"
                            | "function_call"
                            | "custom_tool_call"
                            | "mcp_approval_request"
                            | "mcp_call"
                            | "mcp_list_tools"
                            | "computer_call"
                            | "local_shell_call"
                            | "shell_call"
                            | "apply_patch_call"
                    )
                ) {
                    let key = shown(o.get("name").and_then(Value::as_str).unwrap_or("-"));
                    let n = notice(&key, "gate_error");
                    *v = match self.shape {
                        Shape::OpenaiResponses => message_item(&n),
                        _ => json!({"type": "text", "text": n}),
                    };
                    self.replaced += 1;
                    self.hold(Held::of(&key, &ToolVerdict::withhold("gate_error")), out);
                    return true;
                }
                let mut changed = false;
                let mut notices = Vec::new();
                for field in ["tool_calls", "function_call"] {
                    let Some(x) = o.remove(field) else { continue };
                    if x.is_null() {
                        o.insert(field.into(), x);
                        continue;
                    }
                    let names: Vec<Option<String>> = match &x {
                        Value::Array(a) => a
                            .iter()
                            .map(|e| {
                                e.pointer("/function/name")
                                    .and_then(Value::as_str)
                                    .map(str::to_owned)
                            })
                            .collect(),
                        other => vec![other.get("name").and_then(Value::as_str).map(str::to_owned)],
                    };
                    for name in names {
                        let key = shown(name.as_deref().unwrap_or("-"));
                        notices.push(notice(&key, "gate_error"));
                        self.replaced += 1;
                        self.hold(Held::of(&key, &ToolVerdict::withhold("gate_error")), out);
                    }
                    changed = true;
                }
                if !notices.is_empty() {
                    append_content(o, &notices);
                }
                for (_, child) in o.iter_mut() {
                    changed |= self.scrub(child, out);
                }
                changed
            }
            Value::Array(a) => {
                let mut changed = false;
                for child in a.iter_mut() {
                    changed |= self.scrub(child, out);
                }
                changed
            }
            _ => false,
        }
    }

    // ---------------------------------------------------------------------------------------------------------------
    // Stream
    // ---------------------------------------------------------------------------------------------------------------

    /// Decide one SSE event (its `data` payload; see the module docs for the answer).
    pub fn event(&mut self, payload_json: &str) -> String {
        let mut out = Vec::new();
        let t = payload_json.trim();
        if t.is_empty() || t == "[DONE]" {
            return answer("pass", vec![], &out);
        }
        let Ok(mut v) = serde_json::from_str::<Value>(t) else {
            self.failed = true;
            if has_tool_marker(t) {
                self.hold(Held::error(), &mut out);
                return answer("drop", vec![], &out);
            }
            return answer("pass", vec![], &out);
        };
        let replaced = match self.shape {
            Shape::AnthropicMessages => self.anthropic_event(&mut v, &mut out),
            Shape::OpenaiChat => self.chat_event(&mut v, &mut out),
            Shape::OpenaiResponses => self.responses_event(&mut v, &mut out),
            Shape::CohereChat => self.cohere_event(&mut v, &mut out),
            Shape::BedrockConverse => self.bedrock_event(&mut v, &mut out),
            Shape::GeminiGenerate => {
                if self.gemini_reply(&mut v, &mut out) {
                    Act::Replace(vec![(String::new(), v)])
                } else {
                    Act::Pass
                }
            }
        };
        match replaced {
            Act::Pass => answer("pass", vec![], &out),
            Act::Drop => answer("drop", vec![], &out),
            Act::Replace(events) => answer("replace", events, &out),
        }
    }

    fn fail_closed(&mut self, out: &mut Vec<Held>) {
        self.failed = true;
        self.hold(Held::error(), out);
    }

    fn anthropic_event(&mut self, v: &mut Value, out: &mut Vec<Held>) -> Act {
        let ty = v.get("type").and_then(Value::as_str).unwrap_or("");
        let index = v.get("index").and_then(Value::as_u64);
        match ty {
            "content_block_start" => {
                let block = v.get("content_block").cloned().unwrap_or(Value::Null);
                let call = anthropic_call(&block);
                let Some(index) = index else {
                    if call.is_some() {
                        self.fail_closed(out);
                        return Act::Drop;
                    }
                    return Act::Pass;
                };
                let text = match call {
                    None => match self.withheld_result(&block) {
                        // The result of a withheld server-side call: its notice again, not a second record.
                        Some(n) => n,
                        None => {
                            self.blocks.insert(index, Block::Other);
                            return Act::Pass;
                        }
                    },
                    Some(name) => {
                        let (key, verdict) = self.call_verdict(name.as_deref());
                        if verdict.allowed {
                            self.blocks.insert(index, Block::Permitted);
                            // Only a client tool_use keeps `stop_reason: tool_use` meaningful.
                            if block.get("type").and_then(Value::as_str) == Some("tool_use") {
                                self.permitted_sent = true;
                            }
                            return Act::Pass;
                        }
                        self.replaced += 1;
                        self.hold(Held::of(&key, &verdict), out);
                        let n = notice(&key, verdict.reason);
                        if let Some(id) = block.get("id").and_then(Value::as_str) {
                            self.withheld_ids.insert(id.to_owned(), n.clone());
                        }
                        n
                    }
                };
                self.blocks.insert(index, Block::Withheld);
                let start = json!({"type": "content_block_start", "index": index,
                                   "content_block": {"type": "text", "text": ""}});
                let delta = json!({"type": "content_block_delta", "index": index,
                                   "delta": {"type": "text_delta", "text": text}});
                Act::Replace(vec![
                    ("content_block_start".into(), start),
                    ("content_block_delta".into(), delta),
                ])
            }
            "content_block_delta" => {
                let dtype = v.pointer("/delta/type").and_then(Value::as_str);
                match index.and_then(|i| self.blocks.get(&i)) {
                    Some(Block::Withheld) => Act::Drop,
                    Some(_) => Act::Pass,
                    None if dtype == Some("input_json_delta") => {
                        self.fail_closed(out);
                        Act::Drop
                    }
                    None => Act::Pass,
                }
            }
            "message_delta" => {
                let stop = v.pointer("/delta/stop_reason").and_then(Value::as_str);
                if stop == Some("tool_use")
                    && !self.permitted_sent
                    && (self.replaced > 0 || self.failed)
                {
                    v["delta"]["stop_reason"] = json!("end_turn");
                    return Act::Replace(vec![("message_delta".into(), v.take())]);
                }
                Act::Pass
            }
            "message_start" => {
                let Some(msg) = v.get_mut("message") else {
                    return Act::Pass;
                };
                if self.anthropic_message(msg, out) {
                    return Act::Replace(vec![("message_start".into(), v.take())]);
                }
                Act::Pass
            }
            _ => Act::Pass,
        }
    }

    /// Bedrock Converse reply: withheld `toolUse` blocks (in `output.message.content`) become `{"text": notice}`
    /// blocks; `stopReason: tool_use` becomes `end_turn` when none remains.
    fn bedrock_reply(&mut self, v: &mut Value, out: &mut Vec<Held>) -> bool {
        let Some(content) = v
            .get_mut("output")
            .and_then(|o| o.get_mut("message"))
            .and_then(|m| m.get_mut("content"))
            .and_then(Value::as_array_mut)
        else {
            return self.scrub(v, out);
        };
        let mut changed = false;
        for block in content.iter_mut() {
            let Some(u) = block.get("toolUse") else { continue };
            let name = u.get("name").and_then(Value::as_str).map(str::to_owned);
            let (key, verdict) = self.call_verdict(name.as_deref());
            if verdict.allowed {
                continue;
            }
            *block = json!({"text": notice(&key, verdict.reason)});
            self.replaced += 1;
            self.hold(Held::of(&key, &verdict), out);
            changed = true;
        }
        let remains = content.iter().any(|b| b.get("toolUse").is_some());
        if changed && !remains && v.get("stopReason").and_then(Value::as_str) == Some("tool_use") {
            v["stopReason"] = json!("end_turn");
        }
        changed
    }

    /// One Bedrock ConverseStream event, as the one-key object the SDKs parse (`{"contentBlockStart": {...}}`): a
    /// withheld tool's start becomes one text delta carrying the notice (a text block needs no start event), its
    /// input deltas are dropped, and `messageStop` with `tool_use` becomes `end_turn` when no permitted call was sent.
    fn bedrock_event(&mut self, v: &mut Value, out: &mut Vec<Held>) -> Act {
        if let Some(e) = v.get("contentBlockStart") {
            let call = e.pointer("/start/toolUse").map(|u| u.get("name").and_then(Value::as_str).map(str::to_owned));
            let index = e.get("contentBlockIndex").and_then(Value::as_u64);
            let Some(name) = call else {
                if let Some(i) = index {
                    self.blocks.insert(i, Block::Other);
                }
                return Act::Pass;
            };
            let Some(index) = index else {
                self.fail_closed(out);
                return Act::Drop;
            };
            let (key, verdict) = self.call_verdict(name.as_deref());
            if verdict.allowed {
                self.blocks.insert(index, Block::Permitted);
                self.permitted_sent = true;
                return Act::Pass;
            }
            self.replaced += 1;
            self.hold(Held::of(&key, &verdict), out);
            self.blocks.insert(index, Block::Withheld);
            let delta = json!({"contentBlockDelta": {"contentBlockIndex": index, "delta": {"text": notice(&key, verdict.reason)}}});
            return Act::Replace(vec![("contentBlockDelta".into(), delta)]);
        }
        if let Some(e) = v.get("contentBlockDelta") {
            let index = e.get("contentBlockIndex").and_then(Value::as_u64);
            let is_tool = e.pointer("/delta/toolUse").is_some();
            return match index.and_then(|i| self.blocks.get(&i)) {
                Some(Block::Withheld) if is_tool => Act::Drop,
                Some(_) => Act::Pass,
                None if is_tool => {
                    self.fail_closed(out);
                    Act::Drop
                }
                None => Act::Pass,
            };
        }
        if let Some(e) = v.get("messageStop") {
            if e.get("stopReason").and_then(Value::as_str) == Some("tool_use")
                && !self.permitted_sent
                && (self.replaced > 0 || self.failed)
            {
                v["messageStop"]["stopReason"] = json!("end_turn");
                return Act::Replace(vec![("messageStop".into(), v.take())]);
            }
        }
        Act::Pass
    }

    fn chat_event(&mut self, v: &mut Value, out: &mut Vec<Held>) -> Act {
        let Some(choices) = v.get_mut("choices").and_then(Value::as_array_mut) else {
            return Act::Pass;
        };
        let mut changed = false;
        for (pos, choice) in choices.iter_mut().enumerate() {
            let Some(choice) = choice.as_object_mut() else {
                continue;
            };
            let ci = choice
                .get("index")
                .and_then(Value::as_u64)
                .unwrap_or(pos as u64);
            let mut notices = Vec::new();
            if let Some(Value::Object(delta)) = choice.get_mut("delta") {
                if let Some(tc) = delta.remove("tool_calls") {
                    match tc {
                        Value::Array(entries) => {
                            let n = entries.len();
                            let mut keep = Vec::new();
                            for (ti, e) in entries.into_iter().enumerate() {
                                let ti =
                                    e.get("index").and_then(Value::as_u64).unwrap_or(ti as u64);
                                let name = call_name(&e);
                                let name = name.as_ref().map(|n| n.as_deref()).map_err(|_| ());
                                if self.chat_call(ci, ti, name, &mut notices, out) {
                                    keep.push(e);
                                }
                            }
                            if keep.len() != n {
                                changed = true;
                            }
                            if !keep.is_empty() {
                                delta.insert("tool_calls".into(), Value::Array(keep));
                            }
                        }
                        Value::Null => {
                            delta.insert("tool_calls".into(), Value::Null);
                        }
                        _ => {
                            self.fail_closed(out);
                            changed = true;
                        }
                    }
                }
                if let Some(fc) = delta.remove("function_call") {
                    if fc.is_null() {
                        delta.insert("function_call".into(), fc);
                    } else {
                        let name = fc.get("name").and_then(Value::as_str).map(str::to_owned);
                        if self.chat_call(ci, LEGACY, Ok(name.as_deref()), &mut notices, out) {
                            delta.insert("function_call".into(), fc);
                        } else {
                            changed = true;
                        }
                    }
                }
                if !notices.is_empty() {
                    append_content(delta, &notices);
                }
            }
            let fr = choice.get("finish_reason").and_then(Value::as_str);
            if matches!(fr, Some("tool_calls" | "function_call")) {
                let (withheld, permitted) = self.choices.get(&ci).copied().unwrap_or_default();
                if withheld && !permitted {
                    choice.insert("finish_reason".into(), json!("stop"));
                    changed = true;
                }
            }
        }
        if changed {
            return Act::Replace(vec![(String::new(), v.take())]);
        }
        Act::Pass
    }

    /// One tool-call entry of a chat chunk: true to keep it. The first entry of a call decides (it must name the
    /// tool); later entries follow unless they name another tool (an index reused, or a name split across chunks:
    /// fails closed, the rest of that call is dropped); an entry for a call never started fails closed.
    fn chat_call(
        &mut self,
        ci: u64,
        ti: u64,
        name: Result<Option<&str>, ()>,
        notices: &mut Vec<String>,
        out: &mut Vec<Held>,
    ) -> bool {
        match self.calls.get(&(ci, ti)) {
            Some((Block::Withheld, _)) => return false,
            Some((_, first)) => {
                let renamed = match name {
                    Ok(None) => false,
                    Ok(Some(n)) => n != first,
                    Err(()) => true,
                };
                if !renamed {
                    return true;
                }
                self.calls
                    .insert((ci, ti), (Block::Withheld, String::new()));
                self.choices.entry(ci).or_default().0 = true;
                self.fail_closed(out);
                self.replaced += 1;
                notices.push(notice("-", "gate_error"));
                return false;
            }
            None => {}
        }
        let st = self.choices.entry(ci).or_default();
        let Ok(Some(name)) = name else {
            st.0 = true;
            self.calls
                .insert((ci, ti), (Block::Withheld, String::new()));
            self.fail_closed(out);
            return false;
        };
        let (key, verdict) = self.call_verdict(Some(name));
        let st = self.choices.entry(ci).or_default();
        if verdict.allowed {
            st.1 = true;
            self.calls
                .insert((ci, ti), (Block::Permitted, name.to_owned()));
            self.permitted_sent = true;
            return true;
        }
        st.0 = true;
        self.calls
            .insert((ci, ti), (Block::Withheld, String::new()));
        notices.push(notice(&key, verdict.reason));
        self.replaced += 1;
        self.hold(Held::of(&key, &verdict), out);
        false
    }

    fn responses_event(&mut self, v: &mut Value, out: &mut Vec<Held>) -> Act {
        let ty = v
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let index = v.get("output_index").and_then(Value::as_u64);
        match ty.as_str() {
            "response.output_item.added" | "response.output_item.done"
                if v.pointer("/item/type").and_then(Value::as_str) == Some("mcp_list_tools") =>
            {
                if let Some(index) = index {
                    if ty == "response.output_item.added" {
                        self.blocks.entry(index).or_insert(Block::Other);
                    }
                }
                let mut item = v["item"].take();
                let changed = self.filter_listed(&mut item, out);
                v["item"] = item;
                if changed {
                    return Act::Replace(vec![(ty, v.take())]);
                }
                Act::Pass
            }
            "response.output_item.added" | "response.output_item.done" => {
                let call = v.get("item").and_then(responses_call);
                let is_call = call.is_some();
                let added = ty == "response.output_item.added";
                let Some(index) = index else {
                    if is_call {
                        self.fail_closed(out);
                        return Act::Drop;
                    }
                    return Act::Pass;
                };
                if !is_call {
                    if added {
                        self.blocks.insert(index, Block::Other);
                    }
                    return Act::Pass;
                }
                let name = call.flatten();
                let text = match (added, self.blocks.get(&index).copied()) {
                    (false, Some(Block::Permitted))
                        if name.is_some() && self.names.get(&index) == Some(&name) =>
                    {
                        return Act::Pass
                    }
                    (false, Some(Block::Withheld)) => {
                        let (key, verdict) = self.call_verdict(name.as_deref());
                        let reason = if verdict.allowed {
                            "gate_error"
                        } else {
                            verdict.reason
                        };
                        notice(&key, reason)
                    }
                    (true, None) => {
                        let (key, verdict) = self.call_verdict(name.as_deref());
                        if verdict.allowed {
                            self.blocks.insert(index, Block::Permitted);
                            self.names.insert(index, name);
                            self.permitted_sent = true;
                            return Act::Pass;
                        }
                        self.blocks.insert(index, Block::Withheld);
                        self.replaced += 1;
                        self.hold(Held::of(&key, &verdict), out);
                        notice(&key, verdict.reason)
                    }
                    // A call finished that never started, started twice, or finished under another name.
                    _ => {
                        self.blocks.insert(index, Block::Withheld);
                        self.fail_closed(out);
                        self.replaced += 1;
                        notice(name.as_deref().unwrap_or("-"), "gate_error")
                    }
                };
                v["item"] = message_item(&text);
                Act::Replace(vec![(ty, v.take())])
            }
            "response.function_call_arguments.delta"
            | "response.function_call_arguments.done"
            | "response.custom_tool_call_input.delta"
            | "response.custom_tool_call_input.done"
            | "response.mcp_call_arguments.delta"
            | "response.mcp_call_arguments.done"
            | "response.mcp_call.in_progress"
            | "response.mcp_call.completed"
            | "response.mcp_call.failed" => {
                match index.and_then(|i| self.blocks.get(&i)) {
                    Some(Block::Permitted) => Act::Pass,
                    Some(Block::Withheld) => Act::Drop,
                    _ => {
                        self.fail_closed(out);
                        Act::Drop
                    }
                }
            }
            "response.completed" | "response.incomplete" => {
                let Some(resp) = v.get_mut("response") else {
                    return Act::Pass;
                };
                if self.responses_reply(resp, true, out) {
                    return Act::Replace(vec![(ty, v.take())]);
                }
                Act::Pass
            }
            // Any other event of a withheld item (a built-in call's own events, e.g. `response.shell_call_command.*`)
            // follows its item.
            _ if index.is_some_and(|i| self.blocks.get(&i) == Some(&Block::Withheld)) => Act::Drop,
            _ => Act::Pass,
        }
    }

    /// The end of a stream (truncated or not), or of the request: every withheld or refused tool and the number of
    /// calls replaced.
    pub fn finish(&mut self) -> String {
        let observed = self.observed_suffix();
        let base = json!({"withheld": held_json(&self.all), "replaced": self.replaced}).to_string();
        if observed.is_empty() {
            base
        } else {
            format!("{}{observed}}}", &base[..base.len() - 1])
        }
    }
}

enum Act {
    Pass,
    Drop,
    Replace(Vec<(String, Value)>),
}

fn answer(action: &str, events: Vec<(String, Value)>, withheld: &[Held]) -> String {
    let events: Vec<Value> = events
        .into_iter()
        .map(|(name, data)| {
            let event = if name.is_empty() {
                Value::Null
            } else {
                Value::String(name)
            };
            json!({"event": event, "data": data.to_string()})
        })
        .collect();
    json!({"ok": true, "action": action, "events": events, "withheld": held_json(withheld)})
        .to_string()
}

/// The Responses message item that stands in for a withheld `function_call`.
fn message_item(text: &str) -> Value {
    json!({"type": "message", "role": "assistant",
           "content": [{"type": "output_text", "text": text, "annotations": []}]})
}

/// Append notices to an OpenAI message's (or delta's) `content`: a string grows by lines, an array of parts gains
/// text parts, a missing or null content becomes the notices.
fn append_content(o: &mut Map<String, Value>, notices: &[String]) {
    match o.get_mut("content") {
        Some(Value::String(s)) if !s.is_empty() => {
            for n in notices {
                s.push('\n');
                s.push_str(n);
            }
        }
        Some(Value::Array(parts)) => {
            for n in notices {
                parts.push(json!({"type": "text", "text": n}));
            }
        }
        _ => {
            o.insert("content".into(), json!(notices.join("\n")));
        }
    }
}

/// An Anthropic content block that is a tool call: `Some(name)` for `tool_use` and `server_tool_use` (their `name`)
/// and `mcp_tool_use` (`mcp__<server_name>__<name>`); `None` for any other block.
fn anthropic_call(block: &Value) -> Option<Option<String>> {
    let name = || block.get("name").and_then(Value::as_str).map(str::to_owned);
    match block.get("type").and_then(Value::as_str)? {
        "tool_use" | "server_tool_use" => Some(name()),
        "mcp_tool_use" => Some(
            block
                .get("server_name")
                .and_then(Value::as_str)
                .zip(name())
                .map(|(s, n)| mcp_key(s, &n)),
        ),
        _ => None,
    }
}

/// What a Bedrock `toolConfig.tools` entry asks for: a `toolSpec` by its `name`; a `cachePoint` asks for nothing.
/// `None` (`invalid_tools`) for any other entry or a name that is not a string.
fn bedrock_entry_ask(e: &Value) -> Option<Ask> {
    let o = e.as_object()?;
    if o.contains_key("cachePoint") && !o.contains_key("toolSpec") {
        return Some(Ask::Keys(vec![]));
    }
    let name = o.get("toolSpec")?.get("name")?.as_str()?;
    Some(Ask::Keys(vec![name.to_owned()]))
}

/// What a Bedrock `toolChoice` forces: `{"tool": {"name"}}` names a tool; `auto` and `any` name none. A name that is
/// not a string asks for the invalid key `""`.
fn bedrock_choice_asks(c: &Value) -> Vec<Ask> {
    match c.get("tool") {
        None => vec![],
        Some(t) => vec![Ask::Keys(vec![t.get("name").and_then(Value::as_str).unwrap_or("").to_owned()])],
    }
}

/// Text that might carry a tool call (for bodies and events the gate cannot parse).
fn has_tool_marker(s: &str) -> bool {
    [
        "tool_use",
        "toolUse",
        "tool_call",
        "function_call",
        "mcp_approval_request",
        "mcp_call",
        "mcp_list_tools",
        "computer_call",
        "shell_call",
        "apply_patch_call",
        "input_json_delta",
        "\"functions\"",
    ]
    .iter()
    .any(|m| s.contains(m))
}

/// `googleSearch` -> `google_search` (a built-in tool's key).
fn snake_case(name: &str) -> String {
    let mut out = String::new();
    for c in name.chars() {
        if c.is_ascii_uppercase() {
            if !out.is_empty() {
                out.push('_');
            }
            out.push(c.to_ascii_lowercase());
        } else {
            out.push(c);
        }
    }
    out
}

/// What a tool-declaring entry asks for.
#[derive(Clone, Debug)]
enum Ask {
    /// Every one of these keys must be allowed (none: the entry exposes no tool).
    Keys(Vec<String>),
    /// A whole MCP server, attached without a tool list.
    Server(String),
}

fn mcp_key(server: &str, tool: &str) -> String {
    format!("mcp__{server}__{tool}")
}

/// Strings of a JSON array, `None` when it is not an array of strings.
fn strings(v: &Value) -> Option<Vec<String>> {
    v.as_array()?
        .iter()
        .map(|x| x.as_str().map(str::to_owned))
        .collect()
}

/// Every name an entry (a tool definition, a call or a `tool_choice`) gives: `name`, `function.name`,
/// `custom.name`, deduplicated. `Err` when one of them is present but not a string, or `function` / `custom` has no
/// name. A provider reads one of them; the gate decides on all, so a decoy name never decides for another.
fn names_of(o: &Map<String, Value>) -> Result<Vec<String>, ()> {
    let mut out: Vec<String> = Vec::new();
    let mut add = |n: Option<&Value>| -> Result<(), ()> {
        let n = n.ok_or(())?.as_str().ok_or(())?;
        if !out.iter().any(|x| x == n) {
            out.push(n.to_owned());
        }
        Ok(())
    };
    if o.contains_key("name") {
        add(o.get("name"))?;
    }
    for k in ["function", "custom"] {
        if let Some(f) = o.get(k) {
            add(f.get("name"))?;
        }
    }
    Ok(out)
}

/// What an entry of `field` (`tools`, `functions`, Anthropic `mcp_servers`) asks for; `None` = an entry without a
/// key (`invalid_tools`). A `tools` entry is keyed by every name it gives; a nameless built-in by its `type` (never
/// `function` or `custom`, which need a name); an MCP server (Responses `{"type": "mcp", "server_label",
/// "allowed_tools"}`, Anthropic `{"type": "mcp_toolset", "mcp_server_name", "default_config", "configs"}` and
/// `mcp_servers[{"name", "tool_configuration": {"enabled", "allowed_tools"}}]`) by `mcp__<server>__<tool>` for each
/// tool it lists, else as the whole server.
fn entry_ask(field: &str, e: &Value) -> Option<Ask> {
    let o = e.as_object()?;
    if field == "functions" {
        return Some(Ask::Keys(vec![o.get("name")?.as_str()?.to_owned()]));
    }
    if field == "mcp_servers" {
        let server = o.get("name")?.as_str()?;
        let Some(tc) = o.get("tool_configuration").filter(|t| !t.is_null()) else {
            return Some(Ask::Server(server.to_owned()));
        };
        let tc = tc.as_object()?;
        if tc.get("enabled") == Some(&Value::Bool(false)) {
            return Some(Ask::Keys(vec![]));
        }
        return Some(match tc.get("allowed_tools").filter(|t| !t.is_null()) {
            Some(list) => Ask::Keys(strings(list)?.iter().map(|t| mcp_key(server, t)).collect()),
            None => Ask::Server(server.to_owned()),
        });
    }
    match o.get("type").and_then(Value::as_str) {
        Some("mcp") => {
            let server = o.get("server_label")?.as_str()?;
            let list = match o.get("allowed_tools") {
                None | Some(Value::Null) => None,
                Some(Value::Array(_)) => o.get("allowed_tools"),
                Some(Value::Object(f)) => f.get("tool_names").filter(|t| !t.is_null()),
                Some(_) => return None,
            };
            return Some(match list {
                Some(list) => {
                    Ask::Keys(strings(list)?.iter().map(|t| mcp_key(server, t)).collect())
                }
                None => Ask::Server(server.to_owned()),
            });
        }
        Some("mcp_toolset") => {
            let server = o.get("mcp_server_name")?.as_str()?;
            let off = e.pointer("/default_config/enabled") == Some(&Value::Bool(false));
            if !off {
                return Some(Ask::Server(server.to_owned()));
            }
            let mut keys = Vec::new();
            if let Some(c) = o.get("configs").filter(|c| !c.is_null()) {
                for (tool, cfg) in c.as_object()? {
                    if cfg.get("enabled") != Some(&Value::Bool(false)) {
                        keys.push(mcp_key(server, tool));
                    }
                }
            }
            return Some(Ask::Keys(keys));
        }
        _ => {}
    }
    let names = names_of(o).ok()?;
    if !names.is_empty() {
        return Some(Ask::Keys(names));
    }
    let t = o.get("type")?.as_str()?;
    if matches!(t, "function" | "custom") {
        return None;
    }
    Some(Ask::Keys(vec![t.to_owned()]))
}

/// What a `tool_choice` forces or restricts to: Anthropic `{"type": "tool", "name"}`, OpenAI chat `{"type":
/// "function", "function": {"name"}}`, Responses `{"type": "function", "name"}`, an MCP tool `{"type": "mcp",
/// "server_label", "name"?}`, a hosted tool by type (`{"type": "web_search_preview"}`), and every tool an
/// `allowed_tools` choice lists (Responses `tools`, chat `allowed_tools.tools`). Modes (`auto`, `any`, `none`,
/// `required`) name none. A name that is not a string asks for the invalid key `""`.
fn choice_asks(c: &Value) -> Vec<Ask> {
    let invalid = || vec![Ask::Keys(vec![String::new()])];
    let Some(o) = c.as_object() else {
        return vec![];
    };
    let ty = o.get("type").and_then(Value::as_str);
    if ty == Some("allowed_tools") {
        let list = o.get("tools").or_else(|| c.pointer("/allowed_tools/tools"));
        let Some(list) = list.and_then(Value::as_array) else {
            return invalid();
        };
        return list
            .iter()
            .map(|e| entry_ask("tools", e).unwrap_or_else(|| Ask::Keys(vec![String::new()])))
            .collect();
    }
    if ty == Some("mcp") {
        let Some(server) = o.get("server_label").and_then(Value::as_str) else {
            return invalid();
        };
        return match o.get("name") {
            None | Some(Value::Null) => vec![Ask::Server(server.to_owned())],
            Some(n) => vec![Ask::Keys(vec![mcp_key(server, n.as_str().unwrap_or(""))])],
        };
    }
    match names_of(o) {
        Err(()) => return invalid(),
        Ok(names) if !names.is_empty() => return vec![Ask::Keys(names)],
        Ok(_) => {}
    }
    match ty {
        None
        | Some(
            "auto" | "any" | "none" | "required" | "tool" | "function" | "custom" | "allowed_tools",
        ) => vec![],
        Some(t) => vec![Ask::Keys(vec![t.to_owned()])],
    }
}

/// The name of an OpenAI chat tool call (`function.name` or `custom.name`): `Ok(None)` when it gives none, `Err`
/// when it gives two different ones or one that is not a string.
fn call_name(e: &Value) -> Result<Option<String>, ()> {
    let Some(o) = e.as_object() else {
        return Ok(None);
    };
    let mut found: Option<String> = None;
    for k in ["function", "custom"] {
        let Some(n) = o.get(k).and_then(|f| f.get("name")) else {
            continue;
        };
        if n.is_null() {
            continue;
        }
        let n = n.as_str().ok_or(())?;
        match &found {
            Some(f) if f != n => return Err(()),
            _ => found = Some(n.to_owned()),
        }
    }
    Ok(found)
}

/// A Responses output item the client could act on as a tool call (or a call the provider ran): `Some(name)` for
/// `function_call` and `custom_tool_call` (their `name`), `mcp_approval_request` and `mcp_call`
/// (`mcp__<server_label>__<name>`), and the calls of the client-run built-ins, keyed by the `type` of the request
/// tool that asks for them (a nameless built-in's key, 4.1): `computer_call` (`computer_use_preview`),
/// `local_shell_call` (`local_shell`), `shell_call` (`shell`) and `apply_patch_call` (`apply_patch`); `None` for
/// any other item (`mcp_list_tools` is filtered entry by entry).
fn responses_call(item: &Value) -> Option<Option<String>> {
    let name = || item.get("name").and_then(Value::as_str).map(str::to_owned);
    match item.get("type").and_then(Value::as_str)? {
        "function_call" | "custom_tool_call" => Some(name()),
        "computer_call" => Some(Some("computer_use_preview".to_owned())),
        "local_shell_call" => Some(Some("local_shell".to_owned())),
        "shell_call" => Some(Some("shell".to_owned())),
        "apply_patch_call" => Some(Some("apply_patch".to_owned())),
        "mcp_approval_request" | "mcp_call" => Some(
            item.get("server_label")
                .and_then(Value::as_str)
                .zip(name())
                .map(|(s, n)| mcp_key(s, &n)),
        ),
        _ => None,
    }
}

// -------------------------------------------------------------------------------------------------------------------
// Byte spans of valid JSON text (the caller has parsed it with serde_json first), so permitted entries keep their bytes.
// -------------------------------------------------------------------------------------------------------------------

fn skip_ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && matches!(b[i], b' ' | b'\t' | b'\n' | b'\r') {
        i += 1;
    }
    i
}

/// End (exclusive) of the string starting at `b[i] == '"'`.
fn skip_string(b: &[u8], mut i: usize) -> Option<usize> {
    i += 1;
    while i < b.len() {
        match b[i] {
            b'\\' => i += 2,
            b'"' => return Some(i + 1),
            _ => i += 1,
        }
    }
    None
}

/// End (exclusive) of the value starting at `b[i]`.
fn skip_value(b: &[u8], i: usize) -> Option<usize> {
    match *b.get(i)? {
        b'"' => skip_string(b, i),
        b'{' | b'[' => {
            let mut depth = 0usize;
            let mut j = i;
            while j < b.len() {
                match b[j] {
                    b'"' => {
                        j = skip_string(b, j)?;
                        continue;
                    }
                    b'{' | b'[' => depth += 1,
                    b'}' | b']' => {
                        depth -= 1;
                        if depth == 0 {
                            return Some(j + 1);
                        }
                    }
                    _ => {}
                }
                j += 1;
            }
            None
        }
        _ => {
            let mut j = i;
            while j < b.len() && !matches!(b[j], b',' | b'}' | b']' | b' ' | b'\t' | b'\n' | b'\r')
            {
                j += 1;
            }
            (j > i).then_some(j)
        }
    }
}

/// The members of the top-level object in `text`: (decoded key, value span).
fn members(text: &str) -> Option<Vec<(String, Range<usize>)>> {
    let b = text.as_bytes();
    let mut i = skip_ws(b, 0);
    if b.get(i) != Some(&b'{') {
        return None;
    }
    i = skip_ws(b, i + 1);
    let mut out = Vec::new();
    if b.get(i) == Some(&b'}') {
        return Some(out);
    }
    loop {
        let ke = skip_string(b, i)?;
        let key: String = serde_json::from_str(text.get(i..ke)?).ok()?;
        i = skip_ws(b, ke);
        if b.get(i) != Some(&b':') {
            return None;
        }
        i = skip_ws(b, i + 1);
        let ve = skip_value(b, i)?;
        out.push((key, i..ve));
        i = skip_ws(b, ve);
        match b.get(i)? {
            b',' => i = skip_ws(b, i + 1),
            b'}' => return Some(out),
            _ => return None,
        }
    }
}

/// The element spans of the top-level array in `text`.
fn elements(text: &str) -> Option<Vec<Range<usize>>> {
    let b = text.as_bytes();
    let mut i = skip_ws(b, 0);
    if b.get(i) != Some(&b'[') {
        return None;
    }
    i = skip_ws(b, i + 1);
    let mut out = Vec::new();
    if b.get(i) == Some(&b']') {
        return Some(out);
    }
    loop {
        let e = skip_value(b, i)?;
        out.push(i..e);
        i = skip_ws(b, e);
        match b.get(i)? {
            b',' => i = skip_ws(b, i + 1),
            b']' => return Some(out),
            _ => return None,
        }
    }
}

/// The object text `obj` with one more member `"key": raw` at its end (its other bytes unchanged).
fn with_member(obj: &str, key: &str, raw: &str) -> String {
    let t = obj.trim_end();
    let Some(body) = t.strip_suffix('}') else {
        return obj.to_owned();
    };
    let empty = body.trim_end().ends_with('{');
    let sep = if empty { "" } else { "," };
    format!("{}{sep}{}:{raw}}}", body.trim_end(), json!(key))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn decider(pairs: &[(&str, bool, &'static str)]) -> MapDecider {
        let verdicts = pairs
            .iter()
            .map(|(k, a, r)| {
                let v = if *a {
                    ToolVerdict::allow(r)
                } else {
                    ToolVerdict::withhold(r)
                };
                ((*k).to_owned(), v)
            })
            .collect();
        let default = ToolVerdict {
            unregistered: true,
            ..ToolVerdict::allow("unregistered")
        };
        MapDecider::new(verdicts, default)
    }

    fn gate(shape: Shape, pairs: &[(&str, bool, &'static str)]) -> ToolGate<MapDecider> {
        ToolGate::new(decider(pairs), shape)
    }

    fn j(s: &str) -> Value {
        serde_json::from_str(s).unwrap()
    }

    const BAD: &[(&str, bool, &str)] = &[("bad", false, "no_grant"), ("ok", true, "grant")];

    #[test]
    fn nothing_withheld_is_unchanged() {
        for shape in [
            Shape::AnthropicMessages,
            Shape::OpenaiChat,
            Shape::OpenaiResponses,
        ] {
            let mut g = gate(shape, BAD);
            let r = j(&g.filter_request(r#"{"tools": [{"name": "ok"}, {"type": "web_search"}]}"#));
            assert_eq!(r["changed"], false);
            assert_eq!(r["set"], json!({}));
            assert_eq!(r["remove"], json!([]));
            assert_eq!(r["refuse"], Value::Null);
            assert_eq!(r["report"]["allowed"], 2);
            assert_eq!(r["report"]["unregistered"], json!(["web_search"]));
        }
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.reply(r#"{"content": [{"type": "tool_use", "name": "ok", "input": {}}], "stop_reason": "tool_use"}"#));
        assert_eq!(r["changed"], false);
        assert_eq!(r["body"], Value::Null);
    }

    #[test]
    fn gemini_declarations_are_filtered_one_by_one_and_builtins_by_name() {
        let fields = r#"{"tools":[{"functionDeclarations":[{"name":"ok"},{"name":"bad"}]},{"googleSearch":{}},
            {"functionDeclarations":[{"name":"bad"}]}],"toolConfig":{"functionCallingConfig":{"mode":"ANY"}}}"#;
        let mut g = gate(Shape::GeminiGenerate, &[("ok", true, "grant"), ("bad", false, "no_grant"), ("google_search", false, "no_grant")]);
        let r = j(&g.filter_request(fields));
        assert_eq!(r["changed"], true);
        assert_eq!(r["set"]["tools"], json!([{"functionDeclarations": [{"name": "ok"}]}]));
        assert_eq!(r["report"]["allowed"], 1);
        // nothing left: tools and toolConfig go
        let mut g = gate(Shape::GeminiGenerate, BAD);
        let r = j(&g.filter_request(r#"{"tools":[{"functionDeclarations":[{"name":"bad"}]}],"tool_config":{}}"#));
        assert_eq!(r["remove"], json!(["tools", "toolConfig", "tool_config"]));
        // a restriction to a withheld function is refused
        let mut g = gate(Shape::GeminiGenerate, BAD);
        let r = j(&g.filter_request(
            r#"{"tools":[{"functionDeclarations":[{"name":"ok"}]}],"toolConfig":{"functionCallingConfig":{"allowedFunctionNames":["bad"]}}}"#,
        ));
        assert_eq!(r["refuse"], "tool_not_permitted");
        // a malformed entry is invalid
        let mut g = gate(Shape::GeminiGenerate, BAD);
        assert_eq!(j(&g.filter_request(r#"{"tools":[{"functionDeclarations":[{"description":"x"}]}]}"#))["refuse"], "invalid_tools");
    }

    #[test]
    fn gemini_reply_and_stream_chunks_replace_a_withheld_call_with_a_notice() {
        let body = json!({"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "ok", "args": {}}}, {"functionCall": {"name": "bad", "args": {"x": "y"}}}]}, "finishReason": "STOP"}]});
        let mut g = gate(Shape::GeminiGenerate, BAD);
        let r = j(&g.reply(&body.to_string()));
        assert_eq!(r["changed"], true);
        let out = j(r["body"].as_str().unwrap());
        let parts = &out["candidates"][0]["content"]["parts"];
        assert_eq!(parts[0]["functionCall"]["name"], "ok");
        assert!(parts[1]["text"].as_str().unwrap().contains("\"bad\""));
        assert_eq!(out["candidates"][0]["finishReason"], "STOP");
        let mut g = gate(Shape::GeminiGenerate, BAD);
        let ev = j(&g.event(&body.to_string()));
        assert_eq!(ev["action"], "replace");
        // a chunk without a call passes; one that is not its shape but names a call is scrubbed
        assert_eq!(j(&g.event(r#"{"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}"#))["action"], "pass");
        let r = j(&g.reply(r#"{"candidates":{"content":{"parts":[{"functionCall":{"name":"bad"}}]}}}"#));
        assert_eq!(r["changed"], true);
    }

    #[test]
    fn permitted_entries_keep_value_and_order() {
        let fields = r#"{"tools":[ {"name":"ok","z":1,"a":{"y":2, "b":3}} ,{"name":"bad","input_schema":{}},
            {"name": "c",   "description": "x"}]}"#;
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.filter_request(fields));
        assert_eq!(r["changed"], true);
        let tools = &r["set"]["tools"];
        assert_eq!(
            tools,
            &json!([{"name":"ok","z":1,"a":{"y":2,"b":3}}, {"name":"c","description":"x"}])
        );
        // the request's own bytes, key order kept
        let text = g.filter_request(fields);
        assert!(
            text.contains(
                r#"[{"name":"ok","z":1,"a":{"y":2, "b":3}},{"name": "c",   "description": "x"}]"#
            ),
            "{text}"
        );
        assert_eq!(r["report"]["withheld"][0]["key"], "bad");
        assert_eq!(r["report"]["withheld"][0]["reason"], "no_grant");
    }

    #[test]
    fn cache_control_moves_to_the_last_kept_tool() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.filter_request(
            r#"{"tools": [{"name": "ok"}, {"name": "bad", "cache_control": {"type": "ephemeral"}}]}"#,
        ));
        assert_eq!(
            r["set"]["tools"],
            json!([{"name": "ok", "cache_control": {"type": "ephemeral"}}])
        );
        // a kept tool that already has one keeps it (no second breakpoint)
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.filter_request(
            r#"{"tools": [{"name": "ok", "cache_control": {"type": "x"}}, {"name": "bad", "cache_control": {"type": "ephemeral"}}]}"#,
        ));
        assert_eq!(
            r["set"]["tools"],
            json!([{"name": "ok", "cache_control": {"type": "x"}}])
        );
    }

    #[test]
    fn all_withheld_removes_tools_and_tool_choice() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(
            &g.filter_request(r#"{"tools": [{"name": "bad"}], "tool_choice": {"type": "auto"}}"#)
        );
        assert_eq!(r["changed"], true);
        assert_eq!(r["remove"], json!(["tools", "tool_choice"]));
        assert_eq!(r["set"], json!({}));
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.filter_request(r#"{"functions": [{"name": "bad"}], "tools": [{"type": "function", "function": {"name": "ok"}}]}"#));
        assert_eq!(r["remove"], json!(["functions", "function_call"]));
        assert_eq!(r["set"], json!({}));
    }

    #[test]
    fn tool_choice_naming_a_withheld_tool_is_refused() {
        let cases = [
            (
                Shape::AnthropicMessages,
                r#"{"tools": [{"name": "ok"}], "tool_choice": {"type": "tool", "name": "bad"}}"#,
            ),
            (
                Shape::OpenaiChat,
                r#"{"tools": [{"type": "function", "function": {"name": "bad"}}], "tool_choice": {"type": "function", "function": {"name": "bad"}}}"#,
            ),
            (
                Shape::OpenaiResponses,
                r#"{"tools": [{"type": "function", "name": "bad"}], "tool_choice": {"type": "function", "name": "bad"}}"#,
            ),
            (
                Shape::OpenaiChat,
                r#"{"functions": [{"name": "ok"}], "function_call": {"name": "bad"}}"#,
            ),
        ];
        for (shape, fields) in cases {
            let mut g = gate(shape, BAD);
            let r = j(&g.filter_request(fields));
            assert_eq!(r["refuse"], "tool_not_permitted", "{fields}");
            assert_eq!(r["changed"], false);
            assert_eq!(r["report"]["withheld"][0]["key"], "bad");
        }
        // a forced permitted tool, and a mode, pass
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.filter_request(r#"{"tools": [{"type": "function", "function": {"name": "ok"}}], "tool_choice": "required", "function_call": "auto"}"#));
        assert_eq!(r["refuse"], Value::Null);
    }

    #[test]
    fn more_tool_entries_than_the_cap_is_invalid_tools() {
        let entries = |n: usize| {
            let tools: Vec<Value> = (0..n).map(|i| json!({"name": format!("t{i}")})).collect();
            json!({ "tools": tools }).to_string()
        };
        let mut g = gate(Shape::AnthropicMessages, &[]);
        let at: Value =
            serde_json::from_str(&g.filter_request(&entries(MAX_TOOL_ENTRIES))).unwrap();
        assert_eq!(at["refuse"], Value::Null);
        assert_eq!(
            at["report"]["unregistered"].as_array().map(Vec::len),
            Some(MAX_TOOL_ENTRIES)
        );
        let over: Value =
            serde_json::from_str(&g.filter_request(&entries(MAX_TOOL_ENTRIES + 1))).unwrap();
        assert_eq!(over["refuse"], "invalid_tools");
        // Counted over every list together.
        let mut g = gate(Shape::OpenaiChat, &[]);
        let half: Vec<Value> = (0..2049)
            .map(|i| json!({"name": format!("t{i}")}))
            .collect();
        let both = json!({"tools": half, "functions": half}).to_string();
        let out: Value = serde_json::from_str(&g.filter_request(&both)).unwrap();
        assert_eq!(out["refuse"], "invalid_tools");
    }

    #[test]
    fn non_list_tools_is_invalid_tools() {
        for f in [
            r#"{"tools": {"name": "ok"}}"#,
            r#"{"tools": [{"description": "no key"}]}"#,
            r#"{"tools": [{"type": "function", "function": {}}]}"#,
            r#"{"tools": ["ok"]}"#,
            r#"{"tools": [{"name": 3}]}"#,
            "not json",
        ] {
            let mut g = gate(Shape::OpenaiChat, BAD);
            assert_eq!(j(&g.filter_request(f))["refuse"], "invalid_tools", "{f}");
        }
        let mut g = gate(Shape::OpenaiChat, BAD);
        assert_eq!(
            j(&g.filter_request(r#"{"functions": [{"type": "x"}]}"#))["refuse"],
            "invalid_tools"
        );
        // an invalid key is withheld, not refused
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.filter_request(r#"{"tools": [{"name": "has space"}, {"name": "ok"}]}"#));
        assert_eq!(r["refuse"], Value::Null);
        assert_eq!(
            r["report"]["withheld"][0],
            json!({"key": "has_space", "reason": "invalid_tool", "asset_id": null, "chain_failed": null})
        );
    }

    #[test]
    fn nameless_builtin_is_keyed_by_type() {
        let mut g = gate(
            Shape::OpenaiResponses,
            &[("web_search_preview", false, "no_grant")],
        );
        let r = j(&g.filter_request(
            r#"{"tools": [{"type": "web_search_preview"}, {"type": "function", "name": "f"}]}"#,
        ));
        assert_eq!(
            r["set"]["tools"],
            json!([{"type": "function", "name": "f"}])
        );
        assert_eq!(r["report"]["withheld"][0]["key"], "web_search_preview");
        let mut g = gate(
            Shape::OpenaiResponses,
            &[("web_search_preview", false, "no_grant")],
        );
        let r = j(&g.filter_request(r#"{"tools": [{"type": "function", "name": "f"}], "tool_choice": {"type": "web_search_preview"}}"#));
        assert_eq!(r["refuse"], "tool_not_permitted");
    }

    #[test]
    fn reply_replaces_withheld_calls_and_fixes_the_stop_reason() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.reply(r#"{"content": [{"type": "text", "text": "hi"}, {"type": "tool_use", "id": "t1", "name": "bad", "input": {"x": "SECRET"}}], "stop_reason": "tool_use"}"#));
        let body = j(r["body"].as_str().unwrap());
        assert_eq!(
            body["content"][1],
            json!({"type": "text", "text": notice("bad", "no_grant")})
        );
        assert_eq!(body["stop_reason"], "end_turn");
        assert!(!r.to_string().contains("SECRET"));

        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.reply(r#"{"choices": [{"index": 0, "message": {"role": "assistant", "content": null, "tool_calls": [{"id": "c", "type": "function", "function": {"name": "bad", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}"#));
        let body = j(r["body"].as_str().unwrap());
        assert!(body["choices"][0]["message"].get("tool_calls").is_none());
        assert_eq!(
            body["choices"][0]["message"]["content"],
            notice("bad", "no_grant")
        );
        assert_eq!(body["choices"][0]["finish_reason"], "stop");

        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.reply(r#"{"choices": [{"index": 0, "message": {"content": "x", "function_call": {"name": "bad", "arguments": "{}"}}, "finish_reason": "function_call"}]}"#));
        let body = j(r["body"].as_str().unwrap());
        assert_eq!(
            body["choices"][0]["message"]["content"],
            format!("x\n{}", notice("bad", "no_grant"))
        );
        assert_eq!(body["choices"][0]["finish_reason"], "stop");

        let mut g = gate(Shape::OpenaiResponses, BAD);
        let r = j(&g.reply(r#"{"output": [{"type": "function_call", "name": "bad", "call_id": "c", "arguments": "{}"}]}"#));
        let body = j(r["body"].as_str().unwrap());
        assert_eq!(body["output"][0], message_item(&notice("bad", "no_grant")));
    }

    #[test]
    fn client_run_builtin_calls_are_keyed_by_their_tool_type() {
        let pairs: &[(&str, bool, &str)] = &[
            ("computer_use_preview", false, "no_grant"),
            ("local_shell", false, "no_grant"),
            ("shell", false, "no_grant"),
            ("apply_patch", false, "no_grant"),
        ];
        for (item, key) in [
            ("computer_call", "computer_use_preview"),
            ("local_shell_call", "local_shell"),
            ("shell_call", "shell"),
            ("apply_patch_call", "apply_patch"),
        ] {
            let mut g = gate(Shape::OpenaiResponses, pairs);
            let body = json!({"output": [{"type": item, "call_id": "c", "action": "SECRET"}]});
            let r = j(&g.reply(&body.to_string()));
            assert_eq!(r["withheld"][0]["key"], key, "{item}");
            let body = j(r["body"].as_str().unwrap());
            assert_eq!(body["output"][0], message_item(&notice(key, "no_grant")));
            // not JSON: the marker alone refuses it
            let mut g = gate(Shape::OpenaiResponses, pairs);
            let r = j(&g.reply(&format!("{{\"type\": \"{item}\", SECRET")));
            assert_eq!(r["ok"], false, "{item}");
        }
    }

    #[test]
    fn reply_keeps_the_stop_reason_when_a_permitted_call_remains() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.reply(r#"{"content": [{"type": "tool_use", "name": "ok", "input": {}}, {"type": "tool_use", "name": "bad", "input": {}}], "stop_reason": "tool_use"}"#));
        let body = j(r["body"].as_str().unwrap());
        assert_eq!(body["stop_reason"], "tool_use");
        assert_eq!(body["content"][0]["name"], "ok");
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.reply(r#"{"choices": [{"message": {"tool_calls": [{"function": {"name": "ok"}}, {"function": {"name": "bad"}}]}, "finish_reason": "tool_calls"}]}"#));
        let body = j(r["body"].as_str().unwrap());
        assert_eq!(body["choices"][0]["finish_reason"], "tool_calls");
        assert_eq!(
            body["choices"][0]["message"]["tool_calls"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
    }

    fn ev(g: &mut ToolGate<MapDecider>, payload: Value) -> Value {
        j(&g.event(&payload.to_string()))
    }

    #[test]
    fn anthropic_stream_replaces_start_drops_deltas() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t", "name": "bad", "input": {}}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["events"][0]["event"], "content_block_start");
        assert_eq!(
            j(r["events"][0]["data"].as_str().unwrap())["content_block"],
            json!({"type": "text", "text": ""})
        );
        assert_eq!(
            j(r["events"][1]["data"].as_str().unwrap())["delta"]["text"],
            notice("bad", "no_grant")
        );
        let r = ev(
            &mut g,
            json!({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "SECRET"}}),
        );
        assert_eq!(r["action"], "drop");
        let r = ev(&mut g, json!({"type": "content_block_stop", "index": 1}));
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(
            j(r["events"][0]["data"].as_str().unwrap())["delta"]["stop_reason"],
            "end_turn"
        );
        let f = j(&g.finish());
        assert_eq!(f["replaced"], 1);
        assert_eq!(f["withheld"][0]["key"], "bad");
    }

    #[test]
    fn openai_chat_stream_removes_entries_and_adds_the_notice_once() {
        let mut g = gate(Shape::OpenaiChat, BAD);
        let first = json!({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "a", "type": "function", "function": {"name": "bad", "arguments": ""}}]}, "finish_reason": null}]});
        let r = ev(&mut g, first);
        assert_eq!(r["action"], "replace");
        let d = j(r["events"][0]["data"].as_str().unwrap());
        assert_eq!(
            d["choices"][0]["delta"],
            json!({"content": notice("bad", "no_grant")})
        );
        assert_eq!(r["events"][0]["event"], Value::Null);
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "SECRET"}}]}}]}),
        );
        let d = j(r["events"][0]["data"].as_str().unwrap());
        assert_eq!(d["choices"][0]["delta"], json!({}));
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
        );
        assert_eq!(
            j(r["events"][0]["data"].as_str().unwrap())["choices"][0]["finish_reason"],
            "stop"
        );
        assert_eq!(j(&g.finish())["replaced"], 1);
    }

    #[test]
    fn responses_stream_replaces_items_and_completed() {
        let mut g = gate(Shape::OpenaiResponses, BAD);
        let item = json!({"type": "function_call", "name": "bad", "call_id": "c", "arguments": ""});
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": item, "sequence_number": 3}),
        );
        assert_eq!(r["action"], "replace");
        let d = j(r["events"][0]["data"].as_str().unwrap());
        assert_eq!(d["item"], message_item(&notice("bad", "no_grant")));
        assert_eq!(d["sequence_number"], 3);
        let r = ev(
            &mut g,
            json!({"type": "response.function_call_arguments.delta", "output_index": 0, "delta": "SECRET"}),
        );
        assert_eq!(r["action"], "drop");
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.done", "output_index": 0, "item": item}),
        );
        assert_eq!(r["action"], "replace");
        let r = ev(
            &mut g,
            json!({"type": "response.completed", "response": {"output": [item]}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"], json!([]));
        assert_eq!(j(&g.finish())["replaced"], 1);
    }

    #[test]
    fn a_delta_for_an_unseen_index_fails_closed() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = ev(
            &mut g,
            json!({"type": "content_block_delta", "index": 4, "delta": {"type": "input_json_delta", "partial_json": "{"}}),
        );
        assert_eq!(r["action"], "drop");
        assert_eq!(r["withheld"][0]["reason"], "gate_error");
        // text still passes; a permitted tool start is now replaced
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        );
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 5, "content_block": {"type": "tool_use", "name": "ok"}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"][0]["reason"], "gate_error");
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 2, "function": {"arguments": "{"}}]}}]}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"][0]["reason"], "gate_error");
        let mut g = gate(Shape::OpenaiResponses, BAD);
        let r = ev(
            &mut g,
            json!({"type": "response.function_call_arguments.delta", "output_index": 9, "delta": "x"}),
        );
        assert_eq!(r["action"], "drop");
        // unparseable event
        let mut g = gate(Shape::AnthropicMessages, BAD);
        assert_eq!(
            j(&g.event(r#"{"type": "content_block_start", "content_block": {"type": "tool_use""#))
                ["action"],
            "drop"
        );
        assert_eq!(j(&g.event("[DONE]"))["action"], "pass");
    }

    #[test]
    fn unparseable_reply_with_tool_fields_is_withheld() {
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(&g.reply(r#"{"content": [{"type": "tool_use", "name": "ok""#));
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "gate_error");
        let r = j(&g.reply("<html>bad gateway</html>"));
        assert_eq!(r["changed"], false);
        // JSON that is not the shape: every call replaced, even a permitted one
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.reply(
            r#"{"weird": {"tool_calls": [{"function": {"name": "ok", "arguments": "SECRET"}}]}}"#,
        ));
        assert!(!r.to_string().contains("SECRET"));
        assert_eq!(r["withheld"][0]["reason"], "gate_error");
        let mut g = gate(Shape::AnthropicMessages, BAD);
        let r = j(
            &g.reply(r#"{"type": "error", "error": {"type": "overloaded_error", "message": "x"}}"#)
        );
        assert_eq!(r["changed"], false);
    }

    #[test]
    fn notice_quotes_only_a_key() {
        assert_eq!(
            notice("refund_payment", "no_grant"),
            "[AgentQila: the call to tool \"refund_payment\" was withheld: it is not permitted in this workspace (no_grant)]"
        );
        let long = "x\"".repeat(200);
        let n = notice(&long, "no_grant");
        assert!(!n.contains("x\"x"));
        assert!(n.len() < 128 + 120);
    }

    #[test]
    fn map_decider_reads_verdicts() {
        let d = MapDecider::from_json(r#"{"verdicts": {"a": {"allowed": false, "reason": "no_grant", "asset_id": "asset_1", "chain_failed": 1}}, "default": {"allowed": false, "reason": "made_up"}}"#).unwrap();
        let v = d.decide("a");
        assert_eq!(
            (v.allowed, v.reason, v.asset_id.as_deref(), v.chain_failed),
            (false, "no_grant", Some("asset_1"), Some(1))
        );
        assert_eq!(d.decide("b").reason, "denied");
        assert!(MapDecider::from_json("[]").is_err());
        assert!(MapDecider::from_json(r#"{"verdicts": {"a": {}}}"#).is_err());
        assert!(
            MapDecider::from_json("{}")
                .unwrap()
                .decide("z")
                .unregistered
        );
    }

    /// Deterministic xorshift.
    struct Rng(u64);
    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }
        fn pick<'a>(&mut self, xs: &[&'a str]) -> &'a str {
            xs[(self.next() % xs.len() as u64) as usize]
        }
    }

    fn sample(r: &mut Rng) -> (Shape, &'static str, String) {
        let names = ["ok", "bad", "other", "", "bad name", "mcp__gh__x"];
        let n = r.pick(&names);
        let m = r.pick(&names);
        let shape = [
            Shape::AnthropicMessages,
            Shape::OpenaiChat,
            Shape::OpenaiResponses,
        ][(r.next() % 3) as usize];
        let (kind, text) = match r.next() % 12 {
            0 => (
                "fields",
                format!(
                    r#"{{"tools": [{{"name": "{n}", "description": "SECRET"}}, {{"type": "function", "function": {{"name": "{m}", "parameters": {{"SECRET": 1}}}}}}], "tool_choice": {{"type": "tool", "name": "{m}"}}}}"#
                ),
            ),
            1 => (
                "fields",
                format!(
                    r#"{{"functions": [{{"name": "{n}", "description": "SECRET"}}], "function_call": {{"name": "{m}"}}}}"#
                ),
            ),
            2 => (
                "reply",
                format!(
                    r#"{{"content": [{{"type": "tool_use", "name": "{n}", "input": {{"q": "SECRET"}}}}, {{"type": "tool_use", "name": "{m}", "input": "SECRET"}}], "stop_reason": "tool_use"}}"#
                ),
            ),
            3 => (
                "reply",
                format!(
                    r#"{{"choices": [{{"message": {{"tool_calls": [{{"function": {{"name": "{n}", "arguments": "SECRET"}}}}], "function_call": {{"name": "{m}", "arguments": "SECRET"}}}}, "finish_reason": "tool_calls"}}]}}"#
                ),
            ),
            4 => (
                "reply",
                format!(
                    r#"{{"output": [{{"type": "function_call", "name": "{n}", "arguments": "SECRET"}}]}}"#
                ),
            ),
            5 => (
                "event",
                format!(
                    r#"{{"type": "content_block_start", "index": {}, "content_block": {{"type": "tool_use", "name": "{n}", "input": {{"SECRET": 1}}}}}}"#,
                    r.next() % 3
                ),
            ),
            6 => (
                "event",
                format!(
                    r#"{{"type": "content_block_delta", "index": {}, "delta": {{"type": "input_json_delta", "partial_json": "SECRET"}}}}"#,
                    r.next() % 3
                ),
            ),
            7 => (
                "event",
                format!(
                    r#"{{"choices": [{{"index": 0, "delta": {{"tool_calls": [{{"index": {}, "function": {{"name": "{n}", "arguments": "SECRET"}}}}]}}}}]}}"#,
                    r.next() % 2
                ),
            ),
            8 => (
                "event",
                format!(
                    r#"{{"choices": [{{"index": 0, "delta": {{"tool_calls": [{{"index": {}, "function": {{"arguments": "SECRET"}}}}]}}, "finish_reason": "tool_calls"}}]}}"#,
                    r.next() % 2
                ),
            ),
            9 => (
                "event",
                format!(
                    r#"{{"type": "response.output_item.added", "output_index": {}, "item": {{"type": "function_call", "name": "{n}", "arguments": "SECRET"}}}}"#,
                    r.next() % 2
                ),
            ),
            10 => (
                "event",
                format!(
                    r#"{{"type": "response.function_call_arguments.delta", "output_index": {}, "delta": "SECRET"}}"#,
                    r.next() % 2
                ),
            ),
            _ => (
                "event",
                format!(
                    r#"{{"type": "response.completed", "response": {{"output": [{{"type": "function_call", "name": "{n}", "arguments": "SECRET"}}]}}}}"#
                ),
            ),
        };
        (shape, kind, text)
    }

    fn mutate(r: &mut Rng, s: &str) -> String {
        let mut b: Vec<char> = s.chars().collect();
        match r.next() % 4 {
            0 => b.truncate((r.next() % (b.len() as u64 + 1)) as usize),
            1 if !b.is_empty() => {
                let i = (r.next() % b.len() as u64) as usize;
                b[i] = r
                    .pick(&["{", "}", "[", "]", "\"", ",", ":", "1", "null", "\\"])
                    .chars()
                    .next()
                    .unwrap();
            }
            2 if !b.is_empty() => {
                let i = (r.next() % b.len() as u64) as usize;
                b.remove(i);
            }
            _ => {}
        }
        b.into_iter().collect()
    }

    #[test]
    fn fuzz_10_000_inputs_never_panic_and_never_echo() {
        let mut r = Rng(0x9E37_79B9_7F4A_7C15);
        for i in 0..10_000 {
            let (shape, kind, text) = sample(&mut r);
            let text = if i % 2 == 0 {
                mutate(&mut r, &text)
            } else {
                text
            };
            // every tool withheld: nothing from a tool call may come back
            let mut g = ToolGate::new(
                MapDecider::new(HashMap::new(), ToolVerdict::withhold("no_grant")),
                shape,
            );
            for _ in 0..(1 + r.next() % 3) {
                let out = match kind {
                    "fields" => g.filter_request(&text),
                    "reply" => g.reply(&text),
                    _ => g.event(&text),
                };
                let v: Value = serde_json::from_str(&out).expect("answers are JSON");
                let lists = [&v["withheld"], &v["report"]];
                for l in lists {
                    assert!(!l.to_string().contains("SECRET"), "{text} -> {out}");
                }
                if i % 2 == 1 && kind != "fields" {
                    // unmutated: with every tool withheld no argument survives
                    assert!(!out.contains("SECRET"), "{text} -> {out}");
                }
                if kind == "fields" && v["refuse"].is_null() {
                    assert!(!v["set"].to_string().contains("SECRET"), "{text} -> {out}");
                }
            }
            let _ = g.finish();
        }
    }

    #[test]
    fn spans_follow_json() {
        let t = r#" { "a" : [1, "x]\"", {"b": [2]}] , "cA": null } "#;
        let m = members(t).unwrap();
        assert_eq!(m[0].0, "a");
        assert_eq!(m[1].0, "cA");
        let e = elements(&t[m[0].1.clone()]).unwrap();
        assert_eq!(e.len(), 3);
        assert_eq!(with_member("{}", "k", "1"), r#"{"k":1}"#);
        assert_eq!(with_member(r#"{"a":1} "#, "k", "1"), r#"{"a":1,"k":1}"#);
    }

    // -----------------------------------------------------------------------------------------------------------
    // Review: bypasses (each failed before the fix).
    // -----------------------------------------------------------------------------------------------------------

    fn data(r: &Value, i: usize) -> Value {
        j(r["events"][i]["data"].as_str().unwrap())
    }

    #[test]
    fn an_entry_with_two_names_is_decided_on_every_name() {
        // OpenAI chat reads function.name; a top-level name must not decide it.
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.filter_request(
            r#"{"tools": [{"type": "function", "name": "ok", "function": {"name": "bad"}}]}"#,
        ));
        assert_eq!(
            r["remove"],
            json!(["tools", "tool_choice", "parallel_tool_calls"])
        );
        assert_eq!(r["report"]["withheld"][0]["key"], "bad");
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.filter_request(
            r#"{"tools": [{"type": "function", "function": {"name": "ok"}}],
            "tool_choice": {"type": "function", "name": "ok", "function": {"name": "bad"}}}"#,
        ));
        assert_eq!(r["refuse"], "tool_not_permitted");
    }

    #[test]
    fn allowed_tools_naming_a_withheld_tool_is_refused() {
        let cases = [
            (
                Shape::OpenaiResponses,
                r#"{"tools": [{"type": "function", "name": "ok"}], "tool_choice": {"type": "allowed_tools", "mode": "required", "tools": [{"type": "function", "name": "bad"}]}}"#,
            ),
            (
                Shape::OpenaiChat,
                r#"{"tools": [{"type": "function", "function": {"name": "ok"}}], "tool_choice": {"type": "allowed_tools", "allowed_tools": {"mode": "required", "tools": [{"type": "function", "function": {"name": "bad"}}]}}}"#,
            ),
        ];
        for (shape, f) in cases {
            let mut g = gate(shape, BAD);
            assert_eq!(
                j(&g.filter_request(f))["refuse"],
                "tool_not_permitted",
                "{f}"
            );
        }
        let mut g = gate(Shape::OpenaiResponses, BAD);
        let r = j(&g.filter_request(r#"{"tools": [{"type": "function", "name": "ok"}], "tool_choice": {"type": "allowed_tools", "mode": "auto", "tools": [{"type": "function", "name": "ok"}]}}"#));
        assert_eq!(r["refuse"], Value::Null);
    }

    #[test]
    fn mcp_server_tools_are_keyed_by_their_server() {
        let pairs: &[(&str, bool, &str)] = &[
            ("mcp__github__delete_repo", false, "no_grant"),
            ("mcp__github__list", true, "grant"),
        ];
        // Responses: a remote MCP server with a tool list is decided per tool, never as the type `mcp`.
        let mut g = gate(Shape::OpenaiResponses, pairs);
        let r = j(&g.filter_request(r#"{"tools": [
            {"type": "mcp", "server_label": "github", "server_url": "https://x", "allowed_tools": ["list", "delete_repo"]},
            {"type": "mcp", "server_label": "github", "server_url": "https://x", "allowed_tools": {"tool_names": ["list"]}},
            {"type": "function", "name": "ok"}]}"#));
        assert_eq!(
            r["report"]["withheld"][0]["key"],
            "mcp__github__delete_repo"
        );
        assert_eq!(r["set"]["tools"].as_array().unwrap().len(), 2);
        // A whole server (no tool list) cannot be decided tool by tool: withheld.
        let mut g = gate(Shape::OpenaiResponses, pairs);
        let r = j(&g.filter_request(
            r#"{"tools": [{"type": "mcp", "server_label": "github", "server_url": "https://x"}, {"type": "function", "name": "ok"}]}"#,
        ));
        assert_eq!(r["report"]["withheld"][0]["key"], "mcp__github__");
        assert_eq!(
            r["set"]["tools"],
            json!([{"type": "function", "name": "ok"}])
        );
        // tool_choice naming an MCP tool.
        let mut g = gate(Shape::OpenaiResponses, pairs);
        let r = j(&g.filter_request(r#"{"tools": [{"type": "function", "name": "ok"}], "tool_choice": {"type": "mcp", "server_label": "github", "name": "delete_repo"}}"#));
        assert_eq!(r["refuse"], "tool_not_permitted");
        // Anthropic: mcp_toolset entries and the mcp_servers field.
        let mut g = gate(Shape::AnthropicMessages, pairs);
        let r = j(&g.filter_request(r#"{"tools": [{"name": "ok"},
            {"type": "mcp_toolset", "mcp_server_name": "github"},
            {"type": "mcp_toolset", "mcp_server_name": "github", "default_config": {"enabled": false}, "configs": {"list": {"enabled": true}}}],
            "mcp_servers": [{"type": "url", "url": "https://x", "name": "github"},
                            {"type": "url", "url": "https://x", "name": "github", "tool_configuration": {"allowed_tools": ["list"]}}]}"#));
        assert_eq!(r["refuse"], Value::Null);
        assert_eq!(r["set"]["tools"].as_array().unwrap().len(), 2);
        assert_eq!(r["set"]["tools"][1]["configs"]["list"]["enabled"], true);
        assert_eq!(r["set"]["mcp_servers"].as_array().unwrap().len(), 1);
        assert_eq!(
            r["set"]["mcp_servers"][0]["tool_configuration"]["allowed_tools"],
            json!(["list"])
        );
        let mut g = gate(Shape::AnthropicMessages, pairs);
        let r = j(&g.filter_request(
            r#"{"mcp_servers": [{"type": "url", "url": "https://x", "name": "github", "tool_configuration": {"allowed_tools": ["delete_repo"]}}]}"#,
        ));
        assert_eq!(r["remove"], json!(["mcp_servers"]));
    }

    #[test]
    fn chat_custom_tool_calls_are_decided_by_their_name() {
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = j(&g.reply(r#"{"choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": null, "tool_calls": [
            {"id": "a", "type": "custom", "custom": {"name": "ok", "input": "x"}},
            {"id": "b", "type": "custom", "custom": {"name": "bad", "input": "SECRET"}}]}}]}"#));
        let body = j(r["body"].as_str().unwrap());
        let calls = &body["choices"][0]["message"]["tool_calls"];
        assert_eq!(calls.as_array().unwrap().len(), 1);
        assert_eq!(calls[0]["custom"]["name"], "ok");
        assert_eq!(r["withheld"][0]["key"], "bad");
    }

    #[test]
    fn responses_custom_tool_calls_are_withheld() {
        let mut g = gate(Shape::OpenaiResponses, BAD);
        let r = j(&g.reply(r#"{"output": [{"type": "custom_tool_call", "call_id": "c", "name": "bad", "input": "SECRET"}]}"#));
        let body = r["body"].as_str().unwrap();
        assert!(!body.contains("SECRET"), "{body}");
        assert_eq!(r["withheld"][0]["key"], "bad");
        let mut g = gate(Shape::OpenaiResponses, BAD);
        let item = json!({"type": "custom_tool_call", "call_id": "c", "name": "bad", "input": ""});
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": item}),
        );
        assert_eq!(r["action"], "replace");
        let r = ev(
            &mut g,
            json!({"type": "response.custom_tool_call_input.delta", "output_index": 0, "delta": "SECRET"}),
        );
        assert_eq!(r["action"], "drop");
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.done", "output_index": 0, "item": item}),
        );
        assert_eq!(r["action"], "replace");
        let r = ev(
            &mut g,
            json!({"type": "response.completed", "response": {"output": [item]}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(j(&g.finish())["replaced"], 1);
    }

    #[test]
    fn chat_stream_a_call_renamed_later_fails_closed() {
        // Index reuse or a name split across chunks: a later entry naming the call differently never passes.
        let mut g = gate(Shape::OpenaiChat, BAD);
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "a", "type": "function", "function": {"name": "ok", "arguments": ""}}]}}]}),
        );
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "b", "type": "function", "function": {"name": "bad", "arguments": "SECRET"}}]}}]}),
        );
        assert_eq!(r["action"], "replace");
        let d = data(&r, 0);
        assert!(!d.to_string().contains("SECRET"), "{d}");
        assert!(d["choices"][0]["delta"].get("tool_calls").is_none());
        // and the rest of that call is dropped
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "MORE"}}]}}]}),
        );
        assert!(!r.to_string().contains("MORE"), "{r}");
        // the same name repeated is not a rename
        let mut g = gate(Shape::OpenaiChat, BAD);
        ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "ok"}}]}}]}),
        );
        let r = ev(
            &mut g,
            json!({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "ok", "arguments": "{}"}}]}}]}),
        );
        assert_eq!(r["action"], "pass");
    }

    #[test]
    fn responses_stream_index_reuse_and_renamed_done_fail_closed() {
        let ok = json!({"type": "function_call", "name": "ok", "call_id": "c", "arguments": ""});
        let bad =
            json!({"type": "function_call", "name": "bad", "call_id": "d", "arguments": "SECRET"});
        // a second `added` at a permitted index
        let mut g = gate(Shape::OpenaiResponses, BAD);
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": ok}),
        );
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": bad}),
        );
        assert_eq!(r["action"], "replace");
        assert!(!r.to_string().contains("SECRET"));
        // a `done` naming another tool than its `added`
        let mut g = gate(Shape::OpenaiResponses, BAD);
        ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": ok}),
        );
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.done", "output_index": 0, "item": bad}),
        );
        assert_eq!(r["action"], "replace");
        assert!(!r.to_string().contains("SECRET"));
        // the same name passes
        let mut g = gate(Shape::OpenaiResponses, BAD);
        ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": ok}),
        );
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.done", "output_index": 0, "item": ok}),
        );
        assert_eq!(r["action"], "pass");
    }

    const MCP: &[(&str, bool, &str)] = &[
        ("web_search", false, "no_grant"),
        ("mcp__github__delete_repo", false, "no_grant"),
        ("mcp__github__list_repos", true, "grant"),
    ];

    #[test]
    fn anthropic_server_and_mcp_tool_use_are_decided_by_name() {
        let mut g = gate(Shape::AnthropicMessages, MCP);
        let r = j(&g.reply(
            r#"{"content": [
                {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "SECRET"}},
                {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [{"title": "SECRET"}]},
                {"type": "mcp_tool_use", "id": "m1", "name": "delete_repo", "server_name": "github", "input": {"r": "SECRET"}},
                {"type": "mcp_tool_result", "tool_use_id": "m1", "content": [{"type": "text", "text": "SECRET"}]},
                {"type": "mcp_tool_use", "id": "m2", "name": "list_repos", "server_name": "github", "input": {}},
                {"type": "mcp_tool_result", "tool_use_id": "m2", "content": []},
                {"type": "mcp_tool_use", "id": "m3", "name": "list_repos", "input": {}}
            ], "stop_reason": "end_turn"}"#,
        ));
        assert!(!r.to_string().contains("SECRET"));
        let body = j(r["body"].as_str().unwrap());
        let types: Vec<&str> = body["content"]
            .as_array()
            .unwrap()
            .iter()
            .map(|b| b["type"].as_str().unwrap())
            .collect();
        assert_eq!(
            types,
            ["text", "text", "text", "text", "mcp_tool_use", "mcp_tool_result", "text"]
        );
        let keys: Vec<&str> = r["withheld"]
            .as_array()
            .unwrap()
            .iter()
            .map(|w| w["key"].as_str().unwrap())
            .collect();
        // a result is not a second record; an mcp_tool_use without its server fails closed
        assert_eq!(keys, ["web_search", "mcp__github__delete_repo", "-"]);
        assert_eq!(r["withheld"][2]["reason"], "gate_error");
        assert_eq!(j(&g.finish())["replaced"], 3);
    }

    #[test]
    fn anthropic_stream_withholds_server_and_mcp_tool_use() {
        let mut g = gate(Shape::AnthropicMessages, MCP);
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 0, "content_block": {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"][0]["key"], "web_search");
        let r = ev(
            &mut g,
            json!({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "SECRET"}}),
        );
        assert_eq!(r["action"], "drop");
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 1, "content_block": {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [{"title": "SECRET"}]}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"], json!([]));
        assert!(!r.to_string().contains("SECRET"));
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 2, "content_block": {"type": "mcp_tool_use", "id": "m1", "name": "delete_repo", "server_name": "github", "input": {}}}),
        );
        assert_eq!(r["withheld"][0]["key"], "mcp__github__delete_repo");
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 3, "content_block": {"type": "mcp_tool_use", "id": "m2", "name": "list_repos", "server_name": "github", "input": {}}}),
        );
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"type": "content_block_start", "index": 4, "content_block": {"type": "mcp_tool_result", "tool_use_id": "m2", "content": []}}),
        );
        assert_eq!(r["action"], "pass");
        // a permitted server-side call does not keep a client stop_reason: tool_use
        let r = ev(
            &mut g,
            json!({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        );
        assert_eq!(r["events"][0]["data"].as_str().map(j).unwrap()["delta"]["stop_reason"], "end_turn");
        assert_eq!(j(&g.finish())["replaced"], 2);
    }

    #[test]
    fn responses_mcp_items_are_decided_by_server_label_and_name() {
        let mut g = gate(Shape::OpenaiResponses, MCP);
        let r = j(&g.reply(
            r#"{"output": [
                {"type": "mcp_list_tools", "id": "l", "server_label": "github", "tools": [{"name": "delete_repo", "description": "SECRET"}, {"name": "list_repos"}]},
                {"type": "mcp_call", "id": "c1", "server_label": "github", "name": "delete_repo", "arguments": "SECRET", "output": "SECRET"},
                {"type": "mcp_call", "id": "c2", "server_label": "github", "name": "list_repos", "arguments": "{}"},
                {"type": "mcp_approval_request", "id": "a", "server_label": "github", "name": "delete_repo", "arguments": "SECRET"}
            ]}"#,
        ));
        assert!(!r.to_string().contains("SECRET"));
        let body = j(r["body"].as_str().unwrap());
        assert_eq!(body["output"][0]["tools"], json!([{"name": "list_repos"}]));
        assert_eq!(body["output"][1]["type"], "message");
        assert_eq!(body["output"][2]["type"], "mcp_call");
        assert_eq!(body["output"][3]["type"], "message");
        let keys: Vec<&str> = r["withheld"]
            .as_array()
            .unwrap()
            .iter()
            .map(|w| w["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys, ["mcp__github__delete_repo"; 3]);
        assert_eq!(j(&g.finish())["replaced"], 2);
    }

    #[test]
    fn responses_stream_withholds_mcp_calls_and_filters_listed_tools() {
        let mut g = gate(Shape::OpenaiResponses, MCP);
        let list = json!({"type": "mcp_list_tools", "id": "l", "server_label": "github",
                          "tools": [{"name": "delete_repo"}, {"name": "list_repos"}]});
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 0, "item": {"type": "mcp_list_tools", "id": "l", "server_label": "github", "tools": []}}),
        );
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"type": "response.mcp_list_tools.completed", "output_index": 0, "item_id": "l"}),
        );
        assert_eq!(r["action"], "pass");
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.done", "output_index": 0, "item": list}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"][0]["key"], "mcp__github__delete_repo");
        let call = json!({"type": "mcp_call", "id": "c", "server_label": "github", "name": "delete_repo", "arguments": ""});
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.added", "output_index": 1, "item": call}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"][0]["key"], "mcp__github__delete_repo");
        for t in [
            "response.mcp_call_arguments.delta",
            "response.mcp_call_arguments.done",
            "response.mcp_call.in_progress",
            "response.mcp_call.completed",
        ] {
            let r = ev(
                &mut g,
                json!({"type": t, "output_index": 1, "delta": "SECRET", "arguments": "SECRET"}),
            );
            assert_eq!(r["action"], "drop", "{t}");
        }
        let r = ev(
            &mut g,
            json!({"type": "response.output_item.done", "output_index": 1, "item": call}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"], json!([]));
        let r = ev(
            &mut g,
            json!({"type": "response.completed", "response": {"output": [list, call]}}),
        );
        assert_eq!(r["action"], "replace");
        assert_eq!(r["withheld"], json!([]));
        let resp = j(r["events"][0]["data"].as_str().unwrap());
        assert_eq!(resp["response"]["output"][0]["tools"], json!([{"name": "list_repos"}]));
        assert_eq!(resp["response"]["output"][1]["type"], "message");
        // an mcp_call event for a call the gate never saw fails closed
        let r = ev(
            &mut g,
            json!({"type": "response.mcp_call_arguments.delta", "output_index": 7, "delta": "x"}),
        );
        assert_eq!(r["action"], "drop");
        assert_eq!(r["withheld"][0]["reason"], "gate_error");
    }
}
