//! The MCP gateway's decisions (contract 6): every message between an agent and a remote MCP server (Streamable
//! HTTP, JSON-RPC 2.0), the canonical tool/prompt snapshot and its digest, and the names-only diff between two
//! snapshots. Pure JSON text in and out, no I/O, never panics on any input, fails closed.
//!
//! One [`McpGate`] per gateway HTTP request (like [`crate::tool_gate::ToolGate`]), over a [`ToolDecider`] (the
//! catalog snapshot's contract 5 verdicts through [`crate::tool_gate::SnapshotDecider`], or a
//! [`crate::tool_gate::MapDecider`] in fixtures), the server's name and its state
//! `{"status": "approved" | "pending" | "quarantined", "approved": {"digest", "tools": [name], "prompts": [name],
//! "instructions"?: str | null} | null, "observed_digest": str | null}` (`approved.instructions` are the approved
//! snapshot's, which replace the upstream's in `initialize`). A state marked approved whose `observed_digest` differs
//! from the approved digest is quarantined.
//!
//! - [`McpGate::client`] decides one client→server message and answers `{"ok", "action", "message", "answer",
//!   "method", "id", "records", "allowed"}`. `action` is `forward` (send `message`, JSON text: the client's own bytes
//!   unless rewritten), `answer` (send `answer`, JSON text, to the client; nothing reaches the upstream), `list` (the
//!   host answers with [`McpGate::list`] from its probe) or `drop` (a notification or response the gateway does not
//!   pass; nothing is sent). `method` is the request's method when it is on the allow-list, else null; `allowed` holds
//!   the key of a permitted `tools/call` (counted, not recorded); `records` holds each refusal as
//!   `{"key", "reason", "asset_id", "chain_failed", "phase": "mcp_list" | "mcp_call", "outcome": "withheld" |
//!   "refused"}`.
//! - [`McpGate::list`] answers `tools/list` / `prompts/list` from the probe's snapshot: `{"ok", "answer", "records",
//!   "quarantine": null | {"digest"}}`. A probe whose digest differs from the approved one is answered
//!   `server_quarantined` and names the observed digest, which the host records as a quarantine.
//! - [`McpGate::server`] decides one server→client message: `{"ok", "action": "pass" | "drop", "message", "reprobe",
//!   "reason"}`.
//! - [`McpSnapshot`] and [`mcp_diff`] back the `handle` ops `mcp_snapshot` and `mcp_diff` (see [`crate::api`]).
//!
//! Rules (spec decisions M8-M15): a tool `t` is decided as key `mcp__<server>__<t>`; a name that does not make a valid
//! key is `invalid_tool`; a `tools/call` also needs `t` in the approved snapshot (`not_in_snapshot`). Resources,
//! prompts and completion follow the server-level verdict ([`ToolDecider::decide_server`]): denied lists answer empty,
//! denied reads answer an error. Methods outside the allow-list are `method_not_permitted`; batches, duplicate keys
//! (anywhere in a message) and malformed messages are `invalid_request`; text that is not JSON is `parse_error`.
//! The client's `initialize` loses the `sampling`, `elicitation` and `roots` capabilities; every server→client
//! request is dropped. Refusals are JSON-RPC errors `{"code", "message": <reason code>}` that never echo the
//! message's arguments.
use crate::tool_gate::{shown, ToolDecider, ToolVerdict};
use crate::tools::{server_name_valid, tool_key_valid};
use serde::de::{self, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::fmt;

/// The largest client→server message decided, in bytes; larger is `invalid_request`.
pub const MAX_CLIENT_MESSAGE: usize = 4 * 1024 * 1024;
/// The largest server→client message (or probe snapshot) decided, in bytes; larger is dropped.
pub const MAX_SERVER_MESSAGE: usize = 16 * 1024 * 1024;
/// The most tools a snapshot may hold.
pub const MAX_SNAPSHOT_TOOLS: usize = 4096;
/// The most prompts a snapshot may hold.
pub const MAX_SNAPSHOT_PROMPTS: usize = 1024;
/// The largest canonical snapshot, in bytes.
pub const MAX_SNAPSHOT_BYTES: usize = 1024 * 1024;
/// The longest string JSON-RPC id accepted, in bytes.
pub const MAX_ID_BYTES: usize = 256;
/// The MCP protocol versions an upstream may negotiate.
pub const PROTOCOL_VERSIONS: [&str; 3] = ["2025-03-26", "2025-06-18", "2025-11-25"];
/// The client→server request methods the gateway decides; every other method is `method_not_permitted`.
pub const CLIENT_REQUESTS: [&str; 13] = [
    "initialize",
    "ping",
    "tools/list",
    "tools/call",
    "prompts/list",
    "prompts/get",
    "resources/list",
    "resources/templates/list",
    "resources/read",
    "resources/subscribe",
    "resources/unsubscribe",
    "completion/complete",
    "logging/setLevel",
];
/// The client→server notifications forwarded; every other notification is dropped.
pub const CLIENT_NOTIFICATIONS: [&str; 3] = [
    "notifications/initialized",
    "notifications/cancelled",
    "notifications/progress",
];
/// The JSON-RPC error code of every policy refusal (grant, snapshot, server state, protocol).
pub const REFUSED: i64 = -32003;

const PARSE_ERROR: i64 = -32700;
const INVALID_REQUEST: i64 = -32600;
const METHOD_NOT_FOUND: i64 = -32601;
const INVALID_PARAMS: i64 = -32602;
const STRIPPED_CAPABILITIES: [&str; 3] = ["sampling", "elicitation", "roots"];
const MAX_PENDING: usize = 1024;
const MAX_STATE_BYTES: usize = 4 * 1024 * 1024;
const INVALID_SNAPSHOT: &str = "invalid_snapshot";
const TOO_LARGE: &str = "snapshot_too_large";
const INVALID_STATE: &str = "invalid_state";
const LIST: &str = "mcp_list";
const CALL: &str = "mcp_call";

// ---- strict JSON ----------------------------------------------------------------------------------------------

/// A JSON value whose objects never repeat a key (after unescaping): `{"name": "a", "name": "b"}` is refused.
struct Strict(Value);

impl<'de> Deserialize<'de> for Strict {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        d.deserialize_any(StrictVisitor).map(Strict)
    }
}

struct StrictVisitor;

impl<'de> Visitor<'de> for StrictVisitor {
    type Value = Value;

    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a JSON value")
    }
    fn visit_bool<E>(self, v: bool) -> Result<Value, E> {
        Ok(Value::Bool(v))
    }
    fn visit_i64<E>(self, v: i64) -> Result<Value, E> {
        Ok(Value::from(v))
    }
    fn visit_u64<E>(self, v: u64) -> Result<Value, E> {
        Ok(Value::from(v))
    }
    fn visit_f64<E: de::Error>(self, v: f64) -> Result<Value, E> {
        serde_json::Number::from_f64(v)
            .map(Value::Number)
            .ok_or_else(|| E::custom("not a finite number"))
    }
    fn visit_str<E>(self, v: &str) -> Result<Value, E> {
        Ok(Value::String(v.to_owned()))
    }
    fn visit_string<E>(self, v: String) -> Result<Value, E> {
        Ok(Value::String(v))
    }
    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_none<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut s: A) -> Result<Value, A::Error> {
        let mut out = Vec::new();
        while let Some(Strict(x)) = s.next_element()? {
            out.push(x);
        }
        Ok(Value::Array(out))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut m: A) -> Result<Value, A::Error> {
        let mut out = Map::new();
        while let Some(k) = m.next_key::<String>()? {
            if out.contains_key(&k) {
                return Err(de::Error::custom("duplicate key"));
            }
            let Strict(v) = m.next_value()?;
            out.insert(k, v);
        }
        Ok(Value::Object(out))
    }
}

/// `text` as JSON, `None` when it is not JSON or an object repeats a key.
pub(crate) fn parse_strict(text: &str) -> Option<Value> {
    serde_json::from_str::<Strict>(text).ok().map(|s| s.0)
}

/// Canonical JSON: object keys sorted by byte, no whitespace, strings and numbers written as serde_json writes them.
fn canon(v: &Value, out: &mut Vec<u8>) {
    match v {
        Value::Object(o) => {
            let mut members: Vec<(&String, &Value)> = o.iter().collect();
            members.sort_unstable_by(|a, b| a.0.cmp(b.0));
            out.push(b'{');
            for (i, (k, x)) in members.into_iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                write_json(k, out);
                out.push(b':');
                canon(x, out);
            }
            out.push(b'}');
        }
        Value::Array(a) => {
            out.push(b'[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                canon(x, out);
            }
            out.push(b']');
        }
        other => write_json(other, out),
    }
}

/// A string, number, boolean or null as serde_json writes it (writing to a `Vec` cannot fail).
fn write_json<T: serde::Serialize + ?Sized>(v: &T, out: &mut Vec<u8>) {
    let _ = serde_json::to_writer(&mut *out, v);
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn digest_valid(d: &str) -> bool {
    d.len() == 64 && d.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

// ---- snapshot ---------------------------------------------------------------------------------------------------

/// An MCP server's model-facing definitions, canonicalised (spec M8): the server instructions, the tools and the
/// prompts, each sorted by name with its keys sorted and its top-level `_meta` removed. The digest is the SHA-256 hex
/// of the canonical JSON `{"instructions", "prompts", "tools"}`. Resources are not part of it.
#[derive(Clone, Debug)]
pub struct McpSnapshot {
    digest: String,
    instructions: Option<String>,
    tools: Vec<(String, Value)>,
    prompts: Vec<(String, Value)>,
}

/// One definition list, sorted by name, `_meta` removed; duplicate or missing names are `invalid_snapshot`.
fn defs(v: Option<Value>, cap: usize) -> Result<Vec<(String, Value)>, &'static str> {
    let arr = match v {
        None | Some(Value::Null) => return Ok(Vec::new()),
        Some(Value::Array(a)) => a,
        Some(_) => return Err(INVALID_SNAPSHOT),
    };
    if arr.len() > cap {
        return Err(TOO_LARGE);
    }
    let mut out = Vec::with_capacity(arr.len());
    for d in arr {
        let Value::Object(mut o) = d else {
            return Err(INVALID_SNAPSHOT);
        };
        let name = o
            .get("name")
            .and_then(Value::as_str)
            .filter(|n| !n.is_empty())
            .ok_or(INVALID_SNAPSHOT)?
            .to_owned();
        o.remove("_meta");
        out.push((name, Value::Object(o)));
    }
    out.sort_by(|a, b| a.0.cmp(&b.0));
    if out.windows(2).any(|w| w[0].0 == w[1].0) {
        return Err(INVALID_SNAPSHOT);
    }
    Ok(out)
}

impl McpSnapshot {
    /// From the probe's parts: `instructions` (a string, or null / absent), `tools` and `prompts` (arrays of objects
    /// with a non-empty string `name`; null / absent is empty). Errors: `invalid_snapshot` (a shape, a missing or
    /// duplicate name), `snapshot_too_large` (over 4,096 tools, 1,024 prompts or 1 MiB canonical).
    pub fn build(
        instructions: Option<&Value>,
        tools: Option<&Value>,
        prompts: Option<&Value>,
    ) -> Result<Self, &'static str> {
        Self::build_owned(instructions.cloned(), tools.cloned(), prompts.cloned())
    }

    fn build_owned(
        instructions: Option<Value>,
        tools: Option<Value>,
        prompts: Option<Value>,
    ) -> Result<Self, &'static str> {
        let instructions = match instructions {
            None | Some(Value::Null) => None,
            Some(Value::String(s)) => Some(s),
            Some(_) => return Err(INVALID_SNAPSHOT),
        };
        let mut s = McpSnapshot {
            digest: String::new(),
            instructions,
            tools: defs(tools, MAX_SNAPSHOT_TOOLS)?,
            prompts: defs(prompts, MAX_SNAPSHOT_PROMPTS)?,
        };
        let text = s.canonical_bytes();
        if text.len() > MAX_SNAPSHOT_BYTES {
            return Err(TOO_LARGE);
        }
        s.digest = hex(&Sha256::digest(&text));
        Ok(s)
    }

    /// From a snapshot object `{"instructions", "tools", "prompts"}` (no other key), as [`McpSnapshot::build`].
    pub fn from_value(v: &Value) -> Result<Self, &'static str> {
        Self::from_owned(v.clone())
    }

    fn from_owned(v: Value) -> Result<Self, &'static str> {
        let Value::Object(mut o) = v else {
            return Err(INVALID_SNAPSHOT);
        };
        if o.keys()
            .any(|k| !matches!(k.as_str(), "instructions" | "tools" | "prompts"))
        {
            return Err(INVALID_SNAPSHOT);
        }
        Self::build_owned(
            o.remove("instructions"),
            o.remove("tools"),
            o.remove("prompts"),
        )
    }

    /// From a snapshot object's JSON text; text that is not JSON or repeats a key is `invalid_snapshot`.
    pub fn from_json(text: &str) -> Result<Self, &'static str> {
        if text.len() > MAX_SERVER_MESSAGE {
            return Err(TOO_LARGE);
        }
        Self::from_owned(parse_strict(text).ok_or(INVALID_SNAPSHOT)?)
    }

    /// The SHA-256 hex digest of the canonical JSON.
    pub fn digest(&self) -> &str {
        &self.digest
    }

    /// The server instructions, if any.
    pub fn instructions(&self) -> Option<&str> {
        self.instructions.as_deref()
    }

    /// The tool names, sorted.
    pub fn tool_names(&self) -> Vec<&str> {
        self.tools.iter().map(|(n, _)| n.as_str()).collect()
    }

    /// The prompt names, sorted.
    pub fn prompt_names(&self) -> Vec<&str> {
        self.prompts.iter().map(|(n, _)| n.as_str()).collect()
    }

    /// The canonical snapshot object `{"instructions", "prompts", "tools"}`.
    pub fn to_value(&self) -> Value {
        let list = |d: &[(String, Value)]| Value::Array(d.iter().map(|(_, v)| v.clone()).collect());
        json!({"instructions": self.instructions, "prompts": list(&self.prompts), "tools": list(&self.tools)})
    }

    /// The canonical JSON text the digest covers.
    pub fn canonical(&self) -> String {
        String::from_utf8(self.canonical_bytes()).unwrap_or_default()
    }

    /// `{"instructions":…,"prompts":[…],"tools":[…]}` (the keys in byte order), written straight from the parts.
    fn canonical_bytes(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(4096);
        out.extend_from_slice(b"{\"instructions\":");
        write_json(&self.instructions, &mut out);
        for (key, list) in [
            (&b",\"prompts\":["[..], &self.prompts),
            (&b"],\"tools\":["[..], &self.tools),
        ] {
            out.extend_from_slice(key);
            for (i, (_, d)) in list.iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                canon(d, &mut out);
            }
        }
        out.extend_from_slice(b"]}");
        out
    }
}

fn diff_defs(old: &[(String, Value)], new: &[(String, Value)]) -> Value {
    let o: HashMap<&str, &Value> = old.iter().map(|(n, v)| (n.as_str(), v)).collect();
    let n: HashMap<&str, &Value> = new.iter().map(|(n, v)| (n.as_str(), v)).collect();
    let added: Vec<&str> = new
        .iter()
        .map(|(x, _)| x.as_str())
        .filter(|x| !o.contains_key(x))
        .collect();
    let removed: Vec<&str> = old
        .iter()
        .map(|(x, _)| x.as_str())
        .filter(|x| !n.contains_key(x))
        .collect();
    let changed: Vec<&str> = new
        .iter()
        .filter(|(x, v)| o.get(x.as_str()).is_some_and(|ov| *ov != v))
        .map(|(x, _)| x.as_str())
        .collect();
    json!({"added": added, "removed": removed, "changed": changed})
}

/// What changed from `old` (none: the first observation) to `new`, by name only: `{"tools": {"added", "removed",
/// "changed"}, "prompts": {...}, "instructions_changed"}`. Never a definition.
pub fn mcp_diff(old: Option<&McpSnapshot>, new: &McpSnapshot) -> Value {
    let ot = old.map_or(&[][..], |o| &o.tools[..]);
    let op = old.map_or(&[][..], |o| &o.prompts[..]);
    let instructions_changed = match old {
        Some(o) => o.instructions != new.instructions,
        None => new.instructions.is_some(),
    };
    json!({"tools": diff_defs(ot, &new.tools), "prompts": diff_defs(op, &new.prompts),
           "instructions_changed": instructions_changed})
}

fn op_err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

/// The contract 6 ops of `handle`, for a request already parsed strictly: `mcp_snapshot` (`instructions`, `tools`,
/// `prompts`) answers `{"ok", "digest", "snapshot", "tools", "prompts"}`; `mcp_diff` (`old`: snapshot | null, `new`:
/// snapshot) answers `{"ok", "tools", "prompts", "instructions_changed"}`. Any other field is `invalid_request`.
pub(crate) fn handle_op(req: &Value) -> String {
    let Some(o) = req.as_object() else {
        return op_err("invalid_request");
    };
    let only = |allowed: &[&str]| o.keys().all(|k| allowed.contains(&k.as_str()));
    match o.get("op").and_then(Value::as_str) {
        Some("mcp_snapshot") => {
            if !only(&["v", "op", "instructions", "tools", "prompts"]) {
                return op_err("invalid_request");
            }
            match McpSnapshot::build(o.get("instructions"), o.get("tools"), o.get("prompts")) {
                Ok(s) => json!({"ok": true, "digest": s.digest, "snapshot": s.to_value(),
                                "tools": s.tool_names(), "prompts": s.prompt_names()})
                .to_string(),
                Err(code) => op_err(code),
            }
        }
        Some("mcp_diff") => {
            if !only(&["v", "op", "old", "new"]) {
                return op_err("invalid_request");
            }
            let Some(new) = o.get("new") else {
                return op_err("invalid_request");
            };
            let old = match o.get("old") {
                None | Some(Value::Null) => None,
                Some(v) => match McpSnapshot::from_value(v) {
                    Ok(s) => Some(s),
                    Err(code) => return op_err(code),
                },
            };
            let new = match McpSnapshot::from_value(new) {
                Ok(s) => s,
                Err(code) => return op_err(code),
            };
            let mut d = mcp_diff(old.as_ref(), &new);
            if let Some(m) = d.as_object_mut() {
                m.insert("ok".to_owned(), Value::Bool(true));
            }
            d.to_string()
        }
        _ => op_err("unknown_op"),
    }
}

// ---- the gate ---------------------------------------------------------------------------------------------------

/// A server's approval state, as the gate acts on it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ServerStatus {
    /// The current snapshot is approved: lists and calls are decided by the verdicts.
    Approved,
    /// Never approved: every list and call is refused `server_pending`.
    Pending,
    /// A changed snapshot awaits approval: every list and call is refused `server_quarantined`.
    Quarantined,
}

impl ServerStatus {
    fn refusal(self) -> Option<&'static str> {
        match self {
            ServerStatus::Approved => None,
            ServerStatus::Pending => Some("server_pending"),
            ServerStatus::Quarantined => Some("server_quarantined"),
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StateIn<'a> {
    #[serde(borrow)]
    status: Cow<'a, str>,
    #[serde(default, borrow)]
    approved: Option<ApprovedIn<'a>>,
    #[serde(default, borrow)]
    observed_digest: Option<Cow<'a, str>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ApprovedIn<'a> {
    #[serde(borrow)]
    digest: Cow<'a, str>,
    #[serde(default, borrow)]
    tools: Vec<Name<'a>>,
    #[serde(default, borrow)]
    prompts: Vec<Name<'a>>,
    #[serde(default)]
    instructions: Option<String>,
}

/// One name of the state, borrowed from its text unless it holds an escape.
#[derive(Deserialize)]
struct Name<'a>(#[serde(borrow)] Cow<'a, str>);

/// Names in one buffer (a gate is built per request: one allocation, not one per name). A gate decides one message,
/// so a linear scan costs less than hashing every name up front; [`McpGate::list`] builds a set once.
#[derive(Default)]
struct Names {
    buf: String,
    ends: Vec<usize>,
}

impl Names {
    fn of(names: &[Name<'_>]) -> Names {
        let mut n = Names {
            buf: String::with_capacity(names.iter().map(|x| x.0.len()).sum()),
            ends: Vec::with_capacity(names.len()),
        };
        for x in names {
            n.buf.push_str(&x.0);
            n.ends.push(n.buf.len());
        }
        n
    }

    fn iter(&self) -> impl Iterator<Item = &str> {
        let mut start = 0;
        self.ends.iter().map(move |&end| {
            let s = self.buf.get(start..end).unwrap_or("");
            start = end;
            s
        })
    }

    fn holds(&self, name: &str) -> bool {
        self.iter().any(|n| n == name)
    }

    fn set(&self) -> HashSet<&str> {
        self.iter().collect()
    }
}

/// The approved snapshot's digest, names and instructions.
struct Approved {
    digest: String,
    tools: Names,
    prompts: Names,
    instructions: Option<String>,
}

/// The MCP tool key of `tool` on `server`: `mcp__<server>__<tool>`.
pub fn mcp_key(server: &str, tool: &str) -> String {
    format!("mcp__{server}__{tool}")
}

fn rpc_error(id: &Value, code: i64, reason: &str) -> String {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": reason}}).to_string()
}

fn rpc_result(id: &Value, result: Value) -> String {
    json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string()
}

/// `{"jsonrpc":"2.0","id":…,"result":{"<field>":[…]}}`, the definitions written canonically (no copies).
fn list_result(id: &Value, field: &str, defs: &[&Value]) -> String {
    let mut out = Vec::with_capacity(256);
    out.extend_from_slice(b"{\"jsonrpc\":\"2.0\",\"id\":");
    write_json(id, &mut out);
    out.extend_from_slice(b",\"result\":{");
    write_json(field, &mut out);
    out.extend_from_slice(b":[");
    for (i, d) in defs.iter().enumerate() {
        if i > 0 {
            out.push(b',');
        }
        canon(d, &mut out);
    }
    out.extend_from_slice(b"]}}");
    String::from_utf8(out).unwrap_or_default()
}

fn record(key: &str, reason: &str, v: Option<&ToolVerdict>, phase: &str) -> Value {
    json!({"key": shown(key), "reason": reason,
           "asset_id": v.and_then(|v| v.asset_id.as_deref()),
           "chain_failed": v.and_then(|v| v.chain_failed),
           "phase": phase, "outcome": if phase == LIST { "withheld" } else { "refused" }})
}

fn verdict_record(key: &str, v: &ToolVerdict, phase: &str) -> Value {
    record(key, v.reason, Some(v), phase)
}

fn valid_id(i: &Value) -> Option<&Value> {
    match i {
        Value::String(s) if s.len() <= MAX_ID_BYTES => Some(i),
        Value::Number(_) => Some(i),
        _ => None,
    }
}

enum Msg<'a> {
    Request { id: &'a Value, method: &'a str },
    Notification { method: &'a str },
    Response { id: &'a Value },
}

/// One JSON-RPC 2.0 message: a request (method and a string or number id), a notification (method, no id) or a
/// response (id and exactly one of result / error, no method). Anything else is `None`.
fn classify(v: &Value) -> Option<Msg<'_>> {
    let o = v.as_object()?;
    if o.get("jsonrpc")?.as_str()? != "2.0" {
        return None;
    }
    let method = match o.get("method") {
        None => None,
        Some(m) => Some(m.as_str()?),
    };
    let id = match o.get("id") {
        None => None,
        Some(i) => Some(valid_id(i)?),
    };
    let (result, error) = (o.contains_key("result"), o.contains_key("error"));
    match (method, id) {
        (Some(method), Some(id)) if !result && !error => Some(Msg::Request { id, method }),
        (Some(method), None) if !result && !error => Some(Msg::Notification { method }),
        (None, Some(id)) if result != error => Some(Msg::Response { id }),
        _ => None,
    }
}

/// The client's `initialize` without the `sampling`, `elicitation` and `roots` capabilities (its own bytes when it
/// has none of them).
fn strip_capabilities(raw: &str, v: &Value) -> String {
    let has = v
        .get("params")
        .and_then(|p| p.get("capabilities"))
        .and_then(Value::as_object)
        .is_some_and(|c| STRIPPED_CAPABILITIES.iter().any(|k| c.contains_key(*k)));
    if !has {
        return raw.to_owned();
    }
    let mut v = v.clone();
    if let Some(c) = v
        .get_mut("params")
        .and_then(|p| p.get_mut("capabilities"))
        .and_then(Value::as_object_mut)
    {
        for k in STRIPPED_CAPABILITIES {
            c.remove(k);
        }
    }
    v.to_string()
}

fn client_answer(
    action: &str,
    message: Option<String>,
    answer: Option<String>,
    method: Option<&str>,
    id: Option<&Value>,
    records: Vec<Value>,
    allowed: Vec<String>,
) -> String {
    json!({"ok": true, "action": action, "message": message, "answer": answer, "method": method, "id": id,
           "records": records, "allowed": allowed})
    .to_string()
}

fn server_pass(message: String, reprobe: bool) -> String {
    json!({"ok": true, "action": "pass", "message": message, "reprobe": reprobe, "reason": null})
        .to_string()
}

fn server_drop(reason: &str) -> String {
    json!({"ok": true, "action": "drop", "message": null, "reprobe": false, "reason": reason})
        .to_string()
}

fn cached(
    decider: &dyn ToolDecider,
    cache: &mut HashMap<String, ToolVerdict>,
    key: &str,
) -> ToolVerdict {
    if !tool_key_valid(key) {
        return ToolVerdict::withhold("invalid_tool");
    }
    if let Some(v) = cache.get(key) {
        return v.clone();
    }
    let v = decider.decide(key);
    cache.insert(key.to_owned(), v.clone());
    v
}

/// The decisions for one gateway HTTP request to one MCP server. See the module docs.
pub struct McpGate<D: ToolDecider> {
    decider: D,
    server: String,
    status: ServerStatus,
    approved: Option<Approved>,
    verdicts: HashMap<String, ToolVerdict>,
    server_verdict: Option<ToolVerdict>,
    pending: HashMap<String, &'static str>,
}

impl<D: ToolDecider> McpGate<D> {
    /// A gate for `server` (a valid server name, else `invalid_server`) in `state_json` (see the module docs; any
    /// other shape, an unknown status or field, a digest that is not 64 lowercase hex characters, more than 4,096
    /// tools or 1,024 prompts, or `approved` status without an approved snapshot is `invalid_state`).
    pub fn new(decider: D, server: &str, state_json: &str) -> Result<Self, &'static str> {
        if !server_name_valid(server) {
            return Err("invalid_server");
        }
        if state_json.len() > MAX_STATE_BYTES {
            return Err(INVALID_STATE);
        }
        let st: StateIn = serde_json::from_str(state_json).map_err(|_| INVALID_STATE)?;
        if st
            .observed_digest
            .as_deref()
            .is_some_and(|d| !digest_valid(d))
        {
            return Err(INVALID_STATE);
        }
        let approved = match st.approved {
            None => None,
            Some(a) => {
                if !digest_valid(&a.digest)
                    || a.tools.len() > MAX_SNAPSHOT_TOOLS
                    || a.prompts.len() > MAX_SNAPSHOT_PROMPTS
                {
                    return Err(INVALID_STATE);
                }
                Some(Approved {
                    digest: a.digest.into_owned(),
                    tools: Names::of(&a.tools),
                    prompts: Names::of(&a.prompts),
                    instructions: a.instructions,
                })
            }
        };
        let status = match &*st.status {
            "approved" => {
                let a = approved.as_ref().ok_or(INVALID_STATE)?;
                match st.observed_digest.as_deref() {
                    Some(d) if d != a.digest => ServerStatus::Quarantined,
                    _ => ServerStatus::Approved,
                }
            }
            "pending" => ServerStatus::Pending,
            "quarantined" => ServerStatus::Quarantined,
            _ => return Err(INVALID_STATE),
        };
        Ok(McpGate {
            decider,
            server: server.to_owned(),
            status,
            approved,
            verdicts: HashMap::new(),
            server_verdict: None,
            pending: HashMap::new(),
        })
    }

    /// The status the gate acts on (a quarantine seen by [`McpGate::list`] holds for the rest of the request).
    pub fn status(&self) -> ServerStatus {
        self.status
    }

    fn server_key(&self) -> String {
        format!("mcp__{}__", self.server)
    }

    fn verdict(&mut self, key: &str) -> ToolVerdict {
        cached(&self.decider, &mut self.verdicts, key)
    }

    fn server_verdict(&mut self) -> ToolVerdict {
        if let Some(v) = &self.server_verdict {
            return v.clone();
        }
        let v = self.decider.decide_server(&self.server);
        self.server_verdict = Some(v.clone());
        v
    }

    fn refuse(&self, id: &Value, method: Option<&str>, code: i64, rec: Value) -> String {
        let reason = rec["reason"].as_str().unwrap_or("denied").to_owned();
        client_answer(
            "answer",
            None,
            Some(rpc_error(id, code, &reason)),
            method,
            Some(id),
            vec![rec],
            Vec::new(),
        )
    }

    fn malformed(&self, id: &Value, code: i64) -> String {
        let reason = if code == PARSE_ERROR {
            "parse_error"
        } else {
            "invalid_request"
        };
        self.refuse(
            id,
            None,
            code,
            record(&self.server_key(), reason, None, CALL),
        )
    }

    fn forward(
        &mut self,
        id: Option<&Value>,
        method: &'static str,
        message: String,
        allowed: Vec<String>,
    ) -> String {
        if let Some(id) = id {
            let k = id.to_string();
            if self.pending.len() >= MAX_PENDING && !self.pending.contains_key(&k) {
                return self.malformed(id, INVALID_REQUEST);
            }
            self.pending.insert(k, method);
        }
        client_answer(
            "forward",
            Some(message),
            None,
            Some(method),
            id,
            Vec::new(),
            allowed,
        )
    }

    /// Decide one client→server message (JSON text). See the module docs.
    pub fn client(&mut self, msg: &str) -> String {
        let v = if msg.len() > MAX_CLIENT_MESSAGE {
            None
        } else {
            parse_strict(msg)
        };
        let Some(v) = v else {
            let code = if msg.len() <= MAX_CLIENT_MESSAGE
                && serde_json::from_str::<IgnoredAny>(msg).is_err()
            {
                PARSE_ERROR
            } else {
                INVALID_REQUEST
            };
            // A message that repeats a key is still answered under its id when that id is readable.
            let id = (code == INVALID_REQUEST && msg.len() <= MAX_CLIENT_MESSAGE)
                .then(|| serde_json::from_str::<Value>(msg).ok())
                .flatten()
                .and_then(|v| v.get("id").and_then(valid_id).cloned())
                .unwrap_or(Value::Null);
            return self.malformed(&id, code);
        };
        let Some(kind) = classify(&v) else {
            let id = v
                .as_object()
                .and_then(|o| o.get("id"))
                .and_then(valid_id)
                .cloned()
                .unwrap_or(Value::Null);
            return self.malformed(&id, INVALID_REQUEST);
        };
        match kind {
            Msg::Response { .. } => {
                client_answer("drop", None, None, None, None, Vec::new(), Vec::new())
            }
            Msg::Notification { method } => {
                match CLIENT_NOTIFICATIONS.iter().find(|m| **m == method) {
                    Some(m) => self.forward(None, m, msg.to_owned(), Vec::new()),
                    None => client_answer("drop", None, None, None, None, Vec::new(), Vec::new()),
                }
            }
            Msg::Request { id, method } => {
                let id = id.clone();
                self.request(msg, &v, &id, method)
            }
        }
    }

    fn request(&mut self, raw: &str, v: &Value, id: &Value, method: &str) -> String {
        let Some(method) = CLIENT_REQUESTS.iter().find(|m| **m == method).copied() else {
            let rec = record(&self.server_key(), "method_not_permitted", None, CALL);
            return self.refuse(id, None, METHOD_NOT_FOUND, rec);
        };
        let srv = self.server_key();
        let phase = if method.ends_with("/list") {
            LIST
        } else {
            CALL
        };
        let name = || {
            v.get("params")
                .and_then(Value::as_object)
                .and_then(|p| p.get("name"))
                .and_then(Value::as_str)
                .map(str::to_owned)
        };
        match method {
            "initialize" => {
                let m = strip_capabilities(raw, v);
                return self.forward(Some(id), method, m, Vec::new());
            }
            "ping" | "logging/setLevel" => {
                return self.forward(Some(id), method, raw.to_owned(), Vec::new())
            }
            "tools/call" => {
                let Some(name) = name() else {
                    let rec = record(&srv, "invalid_params", None, CALL);
                    return self.refuse(id, Some(method), INVALID_PARAMS, rec);
                };
                return self.tools_call(raw, id, &name);
            }
            _ => {}
        }
        let prompt = if method == "prompts/get" {
            match name() {
                Some(n) => Some(n),
                None => {
                    let rec = record(&srv, "invalid_params", None, CALL);
                    return self.refuse(id, Some(method), INVALID_PARAMS, rec);
                }
            }
        } else {
            None
        };
        if let Some(r) = self.status.refusal() {
            return self.refuse(id, Some(method), REFUSED, record(&srv, r, None, phase));
        }
        if method == "tools/list" {
            return client_answer(
                "list",
                None,
                None,
                Some(method),
                Some(id),
                Vec::new(),
                Vec::new(),
            );
        }
        let sv = self.server_verdict();
        if !sv.allowed {
            let rec = verdict_record(&srv, &sv, phase);
            let empty = match method {
                "prompts/list" => Some("prompts"),
                "resources/list" => Some("resources"),
                "resources/templates/list" => Some("resourceTemplates"),
                _ => None,
            };
            return match empty {
                Some(field) => client_answer(
                    "answer",
                    None,
                    Some(rpc_result(
                        id,
                        Value::Object(Map::from_iter([(field.to_owned(), json!([]))])),
                    )),
                    Some(method),
                    Some(id),
                    vec![rec],
                    Vec::new(),
                ),
                None => self.refuse(id, Some(method), REFUSED, rec),
            };
        }
        if method == "prompts/list" {
            return client_answer(
                "list",
                None,
                None,
                Some(method),
                Some(id),
                Vec::new(),
                Vec::new(),
            );
        }
        if let Some(p) = prompt {
            let approved = self.approved.as_ref().is_some_and(|a| a.prompts.holds(&p));
            if !approved {
                let rec = record(&srv, "not_in_snapshot", None, CALL);
                return self.refuse(id, Some(method), REFUSED, rec);
            }
        }
        self.forward(Some(id), method, raw.to_owned(), Vec::new())
    }

    fn tools_call(&mut self, raw: &str, id: &Value, name: &str) -> String {
        const METHOD: &str = "tools/call";
        let key = mcp_key(&self.server, name);
        if let Some(r) = self.status.refusal() {
            return self.refuse(id, Some(METHOD), REFUSED, record(&key, r, None, CALL));
        }
        let v = self.verdict(&key);
        if !v.allowed {
            let rec = verdict_record(&key, &v, CALL);
            return self.refuse(id, Some(METHOD), REFUSED, rec);
        }
        let approved = self.approved.as_ref().is_some_and(|a| a.tools.holds(name));
        if !approved {
            let rec = record(&key, "not_in_snapshot", None, CALL);
            return self.refuse(id, Some(METHOD), REFUSED, rec);
        }
        let observed = v.would_deny.map(|w| {
            json!({"key": shown(&key), "reason": w, "asset_id": v.asset_id.as_deref(), "chain_failed": null,
                   "phase": CALL, "outcome": "would_deny"})
        });
        let out = self.forward(Some(id), METHOD, raw.to_owned(), vec![key]);
        match observed {
            // capability governance `observe` (G1): forwarded, with a would-deny record
            Some(rec) => match serde_json::from_str::<Value>(&out) {
                Ok(mut o) if o["action"] == "forward" => {
                    if let Some(r) = o["records"].as_array_mut() {
                        r.push(rec);
                    }
                    o.to_string()
                }
                _ => out,
            },
            None => out,
        }
    }

    /// Answer the client's `tools/list` or `prompts/list` (`method`) with JSON-RPC id `id_json` (JSON text: a string
    /// or a number) from the probe's snapshot (`snapshot_json`, a snapshot object as `mcp_snapshot` returns it).
    /// One page, no `nextCursor`; tools in name order, only those the verdicts allow and the approved snapshot holds;
    /// prompts only under an allowing server verdict. A snapshot that cannot be read is `upstream_unavailable`; one
    /// whose digest differs from the approved one is `server_quarantined` with `quarantine: {"digest"}`. Another
    /// method or id is `{"ok": false, "error": "invalid_method" | "invalid_id"}`.
    pub fn list(&mut self, id_json: &str, method: &str, snapshot_json: &str) -> String {
        if !matches!(method, "tools/list" | "prompts/list") {
            return op_err("invalid_method");
        }
        let id = match parse_strict(id_json) {
            Some(i) if valid_id(&i).is_some() => i,
            _ => return op_err("invalid_id"),
        };
        let out = |answer: String, records: Vec<Value>, quarantine: Option<&str>| {
            json!({"ok": true, "answer": answer, "records": records,
                   "quarantine": quarantine.map(|d| json!({"digest": d}))})
            .to_string()
        };
        let srv = self.server_key();
        let refused = |r: &str| {
            out(
                rpc_error(&id, REFUSED, r),
                vec![record(&srv, r, None, LIST)],
                None,
            )
        };
        if let Some(r) = self.status.refusal() {
            return refused(r);
        }
        let Ok(snap) = McpSnapshot::from_json(snapshot_json) else {
            return refused("upstream_unavailable");
        };
        self.list_parsed(&id, method, &snap)
    }

    /// As [`McpGate::list`], from a snapshot already parsed (and its digest computed) once: a host parses a probe
    /// once and answers every client `tools/list` of that probe from it. The digest check is the same.
    pub fn list_snapshot(&mut self, id_json: &str, method: &str, snap: &McpSnapshot) -> String {
        if !matches!(method, "tools/list" | "prompts/list") {
            return op_err("invalid_method");
        }
        match parse_strict(id_json) {
            Some(i) if valid_id(&i).is_some() => self.list_parsed(&i, method, snap),
            _ => op_err("invalid_id"),
        }
    }

    fn list_parsed(&mut self, id: &Value, method: &str, snap: &McpSnapshot) -> String {
        let id = id.clone();
        let out = |answer: String, records: Vec<Value>, quarantine: Option<&str>| {
            json!({"ok": true, "answer": answer, "records": records,
                   "quarantine": quarantine.map(|d| json!({"digest": d}))})
            .to_string()
        };
        let srv = self.server_key();
        let refused = |r: &str| {
            out(
                rpc_error(&id, REFUSED, r),
                vec![record(&srv, r, None, LIST)],
                None,
            )
        };
        if let Some(r) = self.status.refusal() {
            return refused(r);
        }
        let Some(approved_digest) = self.approved.as_ref().map(|a| a.digest.clone()) else {
            return refused("server_pending");
        };
        if snap.digest != approved_digest {
            self.status = ServerStatus::Quarantined;
            return out(
                rpc_error(&id, REFUSED, "server_quarantined"),
                vec![record(&srv, "server_quarantined", None, LIST)],
                Some(&snap.digest),
            );
        }
        let mut records = Vec::new();
        let mut shown_defs = Vec::new();
        if method == "tools/list" {
            let approved = self
                .approved
                .as_ref()
                .map(|a| a.tools.set())
                .unwrap_or_default();
            for (name, def) in &snap.tools {
                let key = mcp_key(&self.server, name);
                let v = cached(&self.decider, &mut self.verdicts, &key);
                if !v.allowed {
                    records.push(verdict_record(&key, &v, LIST));
                } else if !approved.contains(name.as_str()) {
                    records.push(record(&key, "not_in_snapshot", None, LIST));
                } else {
                    shown_defs.push(def);
                }
            }
            return out(list_result(&id, "tools", &shown_defs), records, None);
        }
        let sv = self.server_verdict();
        if !sv.allowed {
            records.push(verdict_record(&srv, &sv, LIST));
        } else {
            let approved = self
                .approved
                .as_ref()
                .map(|a| a.prompts.set())
                .unwrap_or_default();
            for (name, def) in &snap.prompts {
                if approved.contains(name.as_str()) {
                    shown_defs.push(def);
                }
            }
        }
        out(list_result(&id, "prompts", &shown_defs), records, None)
    }

    /// Decide one server→client message (JSON text). See the module docs. Drop reasons: `too_large`,
    /// `invalid_message`, `server_request`, `notification_not_permitted`, `withheld` (a resource notification under a
    /// denying server verdict or an unapproved server), `unknown_response` (a response to no request this gate
    /// forwarded, or a second one).
    pub fn server(&mut self, msg: &str) -> String {
        if msg.len() > MAX_SERVER_MESSAGE {
            return server_drop("too_large");
        }
        let Some(v) = parse_strict(msg) else {
            return server_drop("invalid_message");
        };
        let Some(kind) = classify(&v) else {
            return server_drop("invalid_message");
        };
        match kind {
            Msg::Request { .. } => server_drop("server_request"),
            Msg::Notification { method } => match method {
                "notifications/tools/list_changed" | "notifications/prompts/list_changed" => {
                    server_pass(msg.to_owned(), true)
                }
                "notifications/progress" | "notifications/message" | "notifications/cancelled" => {
                    server_pass(msg.to_owned(), false)
                }
                "notifications/resources/updated" | "notifications/resources/list_changed" => {
                    if self.status == ServerStatus::Approved && self.server_verdict().allowed {
                        server_pass(msg.to_owned(), false)
                    } else {
                        server_drop("withheld")
                    }
                }
                _ => server_drop("notification_not_permitted"),
            },
            Msg::Response { id } => match self.pending.remove(&id.to_string()) {
                None => server_drop("unknown_response"),
                Some("initialize") => self.initialize_response(msg, &v, id),
                Some(_) => server_pass(msg.to_owned(), false),
            },
        }
    }

    /// The upstream's `initialize` result: a protocol version CC does not speak becomes an `unsupported_protocol`
    /// error; the instructions become the approved snapshot's (none unless approved). An error response passes.
    fn initialize_response(&self, raw: &str, v: &Value, id: &Value) -> String {
        let Some(result) = v.get("result").and_then(Value::as_object) else {
            return server_pass(raw.to_owned(), false);
        };
        let version = result.get("protocolVersion").and_then(Value::as_str);
        if !version.is_some_and(|p| PROTOCOL_VERSIONS.contains(&p)) {
            return server_pass(rpc_error(id, REFUSED, "unsupported_protocol"), false);
        }
        let want = match self.status {
            ServerStatus::Approved => self
                .approved
                .as_ref()
                .and_then(|a| a.instructions.clone())
                .map(Value::String),
            _ => None,
        };
        if result.get("instructions") == want.as_ref() {
            return server_pass(raw.to_owned(), false);
        }
        let mut out = v.clone();
        if let Some(r) = out.get_mut("result").and_then(Value::as_object_mut) {
            match want {
                Some(w) => {
                    r.insert("instructions".to_owned(), w);
                }
                None => {
                    r.remove("instructions");
                }
            }
        }
        server_pass(out.to_string(), false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tool_gate::MapDecider;

    fn snap_of(tools: Value) -> Result<McpSnapshot, &'static str> {
        McpSnapshot::build(None, Some(&tools), None)
    }

    fn state(s: &McpSnapshot) -> String {
        json!({"status": "approved", "observed_digest": s.digest(),
               "approved": {"digest": s.digest(), "tools": s.tool_names(), "prompts": s.prompt_names()}})
        .to_string()
    }

    fn gate(state: &str) -> McpGate<MapDecider> {
        McpGate::new(MapDecider::from_json("{}").unwrap(), "srv", state).unwrap()
    }

    fn new_err(state: &str) -> Option<&'static str> {
        McpGate::new(MapDecider::from_json("{}").unwrap(), "srv", state).err()
    }

    fn parsed(s: &str) -> Value {
        serde_json::from_str(s).unwrap()
    }

    #[test]
    fn the_digest_is_the_sha256_of_the_canonical_text() {
        let s = McpSnapshot::build(
            Some(&json!("Hi \u{2028} \"there\"\n")),
            Some(
                &json!([{"name": "b", "z": 1, "a": [3, {"y": null, "x": true}]},
                         {"name": "a", "_meta": {"k": 1}}]),
            ),
            Some(&json!([{"name": "p"}])),
        )
        .unwrap();
        let text = s.canonical();
        assert_eq!(
            text,
            "{\"instructions\":\"Hi \u{2028} \\\"there\\\"\\n\",\"prompts\":[{\"name\":\"p\"}],\
             \"tools\":[{\"name\":\"a\"},{\"a\":[3,{\"x\":true,\"y\":null}],\"name\":\"b\",\"z\":1}]}"
        );
        assert_eq!(s.digest(), hex(&Sha256::digest(text.as_bytes())));
        assert!(digest_valid(s.digest()));
    }

    #[test]
    fn snapshot_caps() {
        let tools =
            |n: usize| Value::Array((0..n).map(|i| json!({"name": format!("t{i}")})).collect());
        assert!(snap_of(tools(MAX_SNAPSHOT_TOOLS)).is_ok());
        assert_eq!(
            snap_of(tools(MAX_SNAPSHOT_TOOLS + 1)).unwrap_err(),
            TOO_LARGE
        );
        let big = json!([{"name": "t", "description": "x".repeat(MAX_SNAPSHOT_BYTES)}]);
        assert_eq!(snap_of(big).unwrap_err(), TOO_LARGE);
        let fits = json!([{"name": "t", "description": "x".repeat(MAX_SNAPSHOT_BYTES - 200)}]);
        assert!(snap_of(fits).is_ok());
        for bad in [json!({}), json!([1]), json!([{"name": 1}]), json!("x")] {
            assert_eq!(snap_of(bad).unwrap_err(), INVALID_SNAPSHOT);
        }
    }

    #[test]
    fn message_caps() {
        let s = snap_of(json!([{"name": "t"}])).unwrap();
        let mut g = gate(&state(&s));
        let pad = "x".repeat(MAX_CLIENT_MESSAGE);
        let huge = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "t", "arguments": {"pad": pad}}})
        .to_string();
        let a = parsed(&g.client(&huge));
        assert_eq!(a["action"], "answer");
        let ans = parsed(a["answer"].as_str().unwrap());
        assert_eq!(ans["error"]["message"], "invalid_request");
        let big = format!(
            "{{\"jsonrpc\":\"2.0\",\"method\":\"notifications/message\",\"params\":{{\"data\":\"{}\"}}}}",
            "y".repeat(MAX_SERVER_MESSAGE)
        );
        assert_eq!(parsed(&g.server(&big))["reason"], "too_large");
    }

    #[test]
    fn states_are_validated() {
        let d = "a".repeat(64);
        let st = |v: Value| new_err(&v.to_string());
        assert_eq!(
            st(json!({"status": "pending", "approved": null, "observed_digest": null})),
            None
        );
        assert_eq!(st(json!({"status": "pending"})), None);
        assert_eq!(
            st(json!({"status": "approved", "approved": {"digest": d, "tools": []}})),
            None
        );
        let too_many = vec!["t"; MAX_SNAPSHOT_TOOLS + 1];
        for bad in [
            json!({"status": "approved"}),
            json!({"status": "live", "approved": null}),
            json!({"status": "pending", "observed_digest": "A".repeat(64)}),
            json!({"status": "approved", "approved": {"digest": "abc", "tools": []}}),
            json!({"status": "approved", "approved": {"digest": d, "tools": [], "extra": 1}}),
            json!({"status": "approved", "approved": {"digest": d, "tools": too_many}}),
            json!([]),
        ] {
            assert_eq!(st(bad.clone()), Some(INVALID_STATE), "{bad}");
        }
        let dup = format!(
            "{{\"status\":\"pending\",\"status\":\"approved\",\"approved\":{{\"digest\":\"{d}\"}}}}"
        );
        assert_eq!(new_err(&dup), Some(INVALID_STATE));
        let r = McpGate::new(
            MapDecider::from_json("{}").unwrap(),
            "bad name",
            "{\"status\":\"pending\"}",
        );
        assert_eq!(r.err(), Some("invalid_server"));
    }

    /// Nothing panics, and every answer is JSON, on hostile text: truncations of real messages, deep nesting, odd
    /// ids, wrong types in every position.
    #[test]
    fn never_panics() {
        let s = snap_of(json!([{"name": "t"}])).unwrap();
        let mut inputs: Vec<String> = vec![
            String::new(),
            "null".into(),
            "[".repeat(100_000),
            "{\"a\":".repeat(50_000),
            "\u{0}".into(),
            "\"\\ud800\"".into(),
            "1e999".into(),
        ];
        let base = [
            r#"{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"t","arguments":{"a":[1,2]}}}"#,
            r#"{"jsonrpc":"2.0","id":"x","method":"initialize","params":{"capabilities":{"sampling":{}}}}"#,
            r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","instructions":5}}"#,
            r#"{"jsonrpc":"2.0","method":"notifications/resources/updated"}"#,
        ];
        for b in base {
            for i in 0..=b.len() {
                if b.is_char_boundary(i) {
                    inputs.push(b[..i].to_owned());
                }
            }
        }
        let odd = [
            json!(null),
            json!(1.5),
            json!(-1),
            json!([]),
            json!({}),
            json!(true),
            json!("s"),
        ];
        for v in odd {
            for f in ["id", "method", "params", "jsonrpc", "result"] {
                let mut m = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "t"}});
                m[f] = v.clone();
                inputs.push(m.to_string());
            }
            let mut p = json!({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"capabilities": {}}});
            p["params"]["capabilities"] = v.clone();
            inputs.push(p.to_string());
        }
        for st in [state(&s), "{\"status\":\"pending\"}".to_owned()] {
            let mut g = gate(&st);
            for x in &inputs {
                let _: Value = parsed(&g.client(x));
                let _: Value = parsed(&g.server(x));
                let _: Value = parsed(&g.list(x, "tools/list", x));
                let _: Value = parsed(&g.list("1", "prompts/list", x));
                let req = format!("{{\"v\":6,\"op\":\"mcp_snapshot\",\"tools\":{x}}}");
                let _: Value = parsed(&crate::api::handle(&req));
            }
        }
    }

    #[test]
    fn list_refuses_a_bad_method_or_id() {
        let s = snap_of(json!([{"name": "t"}])).unwrap();
        let mut g = gate(&state(&s));
        let snap = s.to_value().to_string();
        assert_eq!(
            parsed(&g.list("1", "tools/call", &snap))["error"],
            "invalid_method"
        );
        assert_eq!(
            parsed(&g.list("null", "tools/list", &snap))["error"],
            "invalid_id"
        );
        assert_eq!(
            parsed(&g.list("{}", "tools/list", &snap))["error"],
            "invalid_id"
        );
        let a = parsed(&g.list("\"q\"", "tools/list", &snap));
        let ans = parsed(a["answer"].as_str().unwrap());
        assert_eq!(ans["id"], "q");
        assert_eq!(ans["result"]["tools"], json!([{"name": "t"}]));
    }
}
