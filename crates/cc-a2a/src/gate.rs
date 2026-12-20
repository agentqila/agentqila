//! The A2A gate (AG6, AG10, AG14, AG17-AG19, AG23-AG27, AG30): one [`A2aGate`] per gateway HTTP request decides the
//! caller's JSON-RPC request and filters what the upstream answers. JSON text in and out, no I/O, never panics on any
//! input, fails closed: an input it cannot read is refused with a fixed code, never forwarded.
//!
//! **State** (`A2aGate::new`, JSON): `{"agent": "a2a_<16 hex>", "workspace", "chain": [principal ids, origin first,
//! the caller last], "access": <cc-catalog contract 7 agent_decide answer>, "status": "pending" | "approved" |
//! "quarantined" | "disabled", "approved": {"digest", "extensions": [uri]} | null, "observed_digest"?, "limits"?:
//! {"max_messages" (50), "max_bytes" (32 MiB), "max_wall_s" (900)}, "settings": {"on_secrets": null | "pass" | "warn" |
//! "redact" | "block", "moderation": null | {"redact": [category], "block": [category]}, "allow_binary_parts",
//! "file_url_hosts": [host entry], "push_allowed_hosts"?: [host entry], "push_relay_url"?: base URL},
//! "push_enabled", "delegation"?, "tenant"?}`. The caller's binding is (workspace, origin, chain digest, agent).
//!
//! **Calls**, in order:
//! 1. [`A2aGate::prepare`]`(request, headers)` → `{"ok", "action": "lookup" | "answer", "method", "id", "need":
//!    {"tasks", "contexts", "refs"}, "new_task", "answer"?, "records"}`. Refusals (`answer`) are JSON-RPC errors in
//!    the AG30 shape. `new_task` is the gateway id minted for the task a `SendMessage` without `taskId` creates (the
//!    host issues the ticket for it).
//! 2. by method: [`A2aGate::decide`]`(lookups, counters)` for the forwarded methods → `{"ok", "action": "forward" |
//!    "answer" | "packages", "message", "headers", "task", "upstream_task", "created", "packages": [{"part",
//!    "json"}], "push", "records", "allowed", "cancel"}`; on `packages` the host imports each package and calls
//!    [`A2aGate::apply_packages`]`(results)` → as decide (`forward` or `answer`; nothing is forwarded before it).
//!    [`A2aGate::list_tasks`]`(rows)` for `ListTasks`, [`A2aGate::push_config`]`(lookups)` for the four push-config
//!    methods, [`A2aGate::extended_card`]`(snapshot, gateway_url)` for `GetExtendedAgentCard`.
//! 3. [`A2aGate::server`]`(response)` on the upstream's JSON answer → `{"ok", "message", "created": [{"gateway_id",
//!    "upstream_id", "kind"}], "states": [{"task", "state"}], "records"}`; for a stream, [`A2aGate::event`]`(data)`
//!    per SSE event → `{"ok", "action": "pass" | "drop", "data", "before", "created", "states", "records"}` and
//!    [`A2aGate::finish`] at its end → `{"ok", "events", "records"}`.
//!
//! The host stores every `created` mapping before it relays the answer (AG18); an upstream id the host already maps
//! for another binding must not be stored (the answer is then not relayed). Records are content-free: phase
//! `a2a_call` (a refused request, a content finding on it), `a2a_reply` (findings on the answer), key
//! `a2a__<agent>`, the reason, an outcome, counts; never a part, a URL, a token or a matched text.
//!
//! **Streams.** A streaming method answered with one JSON answer instead of SSE goes through [`A2aGate::server`],
//! which treats it as the whole answer: nothing is held back, so [`A2aGate::finish`] has nothing left to send. A
//! refused event (`data` is then a JSON-RPC error) leaves the gate as it was before the event (no id mapping, no held
//! text changed); the host relays that error and ends the stream (calling `finish` is then unnecessary).
//!
//! **Packages: the host's checklist (Task 6).** For each `{"part", "json"}` that `decide` reports, the host:
//! 1. imports `json` through the Rust governor (`HandoffGovernance`): MAC, expiry, policy, redaction, blocked set,
//!    and the package's recipients must include the target agent's principal id;
//! 2. checks replay in the shared single-use store (`cc_single_use` kind `handoff`, SO15; store down → refuse);
//! 3. checks that the target agent holds `read` on the package's source namespace (cc-catalog contract 7
//!    `namespace_read_for`); a refusal is passed on as the result's `reason`, which blocks;
//! 4. writes the (content-free) handoff decision record with the gateway task id;
//! 5. answers [`A2aGate::apply_packages`] with one result per reported part, bound by its `part` index, in any order;
//!    a missing, repeated or unknown index blocks the whole message.

use crate::card::{self, CardSnapshot, Republish, CC_EXTENSION};
use crate::content::{
    filter_reply_part, filter_request_part, guard_request_text, reply_side_fields,
    request_side_fields, skeleton, Findings, Moderation, Policy, Shape,
};
use crate::ids::{self, Binding, IdKind};
use crate::json::{self, digest_valid, sha256_hex};
use crate::methods::{
    self, message_for, rpc_error, INVALID_PARAMS, PUSH_NOT_SUPPORTED, REFUSED, TASK_NOT_FOUND,
    UNSUPPORTED_OPERATION,
};
use crate::parts::{self, PartKind};
use crate::push;
use crate::stream::Carries;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};

/// Most bytes of the gate's state.
pub const MAX_STATE_BYTES: usize = 1024 * 1024;
/// Most bytes of an upstream answer or SSE event (AG31).
pub const MAX_UPSTREAM_BYTES: usize = 16 * 1024 * 1024;
/// Most bytes of a host input (lookups, counters, package results, rows).
pub const MAX_HOST_INPUT_BYTES: usize = 16 * 1024 * 1024;
/// Most `referenceTaskIds` in one message.
pub const MAX_REFS: usize = 32;
/// Most task rows `list_tasks` reads.
pub const MAX_ROWS: usize = 10_000;
/// Most push configs of one task.
pub const MAX_CONFIGS: usize = 256;
/// Most bytes of an upstream id (task, context, message, artifact).
pub const MAX_UPSTREAM_ID_BYTES: usize = 1024;
/// The terminal task states (AG27).
pub const TERMINAL: [&str; 4] = [
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
];
/// The default task budget (AG19).
pub const DEFAULT_MAX_MESSAGES: u64 = 50;
pub const DEFAULT_MAX_BYTES: u64 = 32 * 1024 * 1024;
pub const DEFAULT_MAX_WALL_S: u64 = 900;
/// Push config id prefix and CC push token prefix.
pub const CONFIG_PREFIX: &str = "a2ap_";
pub const PUSH_TOKEN_PREFIX: &str = "ccpush_";
/// A delegation ticket: `cca2a_` + 43 base64url characters (AG8).
pub const TICKET_PREFIX: &str = "cca2a_";
/// The JSON-RPC id of every request the gateway sends upstream (one request per gate): the caller's id never
/// reaches the upstream, and the upstream's answer must carry this one; the caller's id is restored on the answer.
pub const UPSTREAM_RPC_ID: &str = "cc-a2a-1";
/// The token [`A2aGate::seeded`] needs: deterministic ids are for tests only.
#[doc(hidden)]
pub const TEST_IDS_TOKEN: &str = "cc-a2a: deterministic ids (tests only)";
const CALL: &str = "a2a_call";
const REPLY: &str = "a2a_reply";
const TICKET_CHARS: usize = 43;

pub fn is_terminal(state: &str) -> bool {
    TERMINAL.contains(&state)
}

// ---- state ------------------------------------------------------------------------------------------------------

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AccessIn {
    allowed: bool,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    chain_failed: Option<u64>,
    #[serde(default)]
    depth: u64,
    #[serde(default)]
    #[allow(dead_code)]
    effective: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ApprovedIn {
    digest: String,
    #[serde(default)]
    extensions: Vec<String>,
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct LimitsIn {
    max_messages: Option<u64>,
    max_bytes: Option<u64>,
    max_wall_s: Option<u64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ModerationIn {
    #[serde(default)]
    redact: Vec<String>,
    #[serde(default)]
    block: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SettingsIn {
    #[serde(default)]
    on_secrets: Option<String>,
    #[serde(default)]
    moderation: Option<ModerationIn>,
    #[serde(default)]
    allow_binary_parts: bool,
    #[serde(default)]
    file_url_hosts: Vec<String>,
    #[serde(default)]
    push_allowed_hosts: Vec<String>,
    #[serde(default)]
    push_relay_url: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StateIn {
    agent: String,
    workspace: String,
    chain: Vec<String>,
    access: AccessIn,
    status: String,
    approved: Option<ApprovedIn>,
    #[serde(default)]
    observed_digest: Option<String>,
    #[serde(default)]
    limits: Option<LimitsIn>,
    settings: SettingsIn,
    push_enabled: bool,
    #[serde(default)]
    delegation: bool,
    #[serde(default)]
    tenant: Option<String>,
}

fn agent_id_valid(a: &str) -> bool {
    a.strip_prefix("a2a_").is_some_and(|h| {
        h.len() == 16
            && h.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

fn short_str(s: &str, max: usize) -> bool {
    !s.is_empty() && s.len() <= max
}

/// The gate's parsed state.
struct State {
    agent: String,
    caller: Binding,
    access_allowed: bool,
    access_reason: String,
    chain_failed: Option<u64>,
    depth: u64,
    /// The refusal reason of the agent's status, if it is not approved (or its observation differs).
    status_refusal: Option<&'static str>,
    approved_digest: Option<String>,
    approved_extensions: Vec<String>,
    max_messages: u64,
    max_bytes: u64,
    max_wall_s: u64,
    policy: Policy,
    push_enabled: bool,
    push_allowed_hosts: Vec<String>,
    push_relay_url: Option<String>,
    delegation: bool,
    tenant: Option<String>,
}

fn parse_state(text: &str) -> Result<State, &'static str> {
    const BAD: &str = "invalid_state";
    if text.len() > MAX_STATE_BYTES {
        return Err(BAD);
    }
    let v = json::parse_strict(text).ok_or(BAD)?;
    let s: StateIn = serde_json::from_value(v).map_err(|_| BAD)?;
    if !agent_id_valid(&s.agent) || !short_str(&s.workspace, 256) {
        return Err(BAD);
    }
    let chain_digest = ids::chain_digest(&s.chain).map_err(|_| BAD)?;
    let status_refusal = match s.status.as_str() {
        "approved" => None,
        "pending" => Some("agent_pending"),
        "quarantined" => Some("agent_quarantined"),
        "disabled" => Some("agent_disabled"),
        _ => return Err(BAD),
    };
    let (approved_digest, approved_extensions) = match &s.approved {
        Some(a) => {
            if !digest_valid(&a.digest)
                || a.extensions.len() > 64
                || a.extensions.iter().any(|e| !short_str(e, 2048))
            {
                return Err(BAD);
            }
            (Some(a.digest.clone()), a.extensions.clone())
        }
        None => (None, Vec::new()),
    };
    let status_refusal = match (status_refusal, &approved_digest, &s.observed_digest) {
        (Some(r), _, _) => Some(r),
        (None, None, _) => return Err(BAD),
        (None, Some(a), Some(o)) if a != o => Some("agent_quarantined"),
        _ => None,
    };
    let l = s.limits.unwrap_or_default();
    let positive = |v: Option<u64>, d: u64| match v {
        None => Ok(d),
        Some(0) => Err(BAD),
        Some(n) => Ok(n),
    };
    if let Some(o) = &s.settings.on_secrets {
        if !crate::content::ON_SECRETS.contains(&o.as_str()) {
            return Err(BAD);
        }
    }
    let moderation = match &s.settings.moderation {
        None => Moderation::floor(),
        Some(m) => Moderation::from_names(&m.redact, &m.block).ok_or(BAD)?,
    };
    let lists_ok = |l: &[String]| l.len() <= 256 && l.iter().all(|h| short_str(h, 253));
    if !lists_ok(&s.settings.file_url_hosts) || !lists_ok(&s.settings.push_allowed_hosts) {
        return Err(BAD);
    }
    if let Some(u) = &s.settings.push_relay_url {
        if !card::gateway_url_valid(u) {
            return Err(BAD);
        }
    }
    if s.push_enabled && s.settings.push_relay_url.is_none() {
        return Err(BAD);
    }
    if s.tenant.as_deref().is_some_and(|t| !short_str(t, 256)) {
        return Err(BAD);
    }
    let origin = s.chain[0].clone();
    Ok(State {
        caller: Binding {
            workspace: s.workspace,
            origin,
            chain_digest,
            agent: s.agent.clone(),
        },
        agent: s.agent,
        access_allowed: s.access.allowed,
        access_reason: s
            .access
            .reason
            .filter(|r| short_str(r, 64))
            .unwrap_or_else(|| "no_grant".into()),
        chain_failed: s.access.chain_failed,
        depth: s.access.depth,
        status_refusal,
        approved_digest,
        approved_extensions,
        max_messages: positive(l.max_messages, DEFAULT_MAX_MESSAGES)?,
        max_bytes: positive(l.max_bytes, DEFAULT_MAX_BYTES)?,
        max_wall_s: positive(l.max_wall_s, DEFAULT_MAX_WALL_S)?,
        policy: Policy {
            on_secrets: s.settings.on_secrets,
            moderation,
            allow_binary_parts: s.settings.allow_binary_parts,
            file_url_hosts: s.settings.file_url_hosts,
        },
        push_enabled: s.push_enabled,
        push_allowed_hosts: s.settings.push_allowed_hosts,
        push_relay_url: s.settings.push_relay_url,
        delegation: s.delegation,
        tenant: s.tenant,
    })
}

// ---- ids --------------------------------------------------------------------------------------------------------

enum IdSource {
    Os,
    Seeded { seed: u64, n: u64 },
}

impl IdSource {
    fn bytes(&mut self, len: usize) -> Result<Vec<u8>, &'static str> {
        match self {
            IdSource::Os => {
                let mut b = vec![0u8; len];
                getrandom::getrandom(&mut b).map_err(|_| "rng_unavailable")?;
                Ok(b)
            }
            IdSource::Seeded { seed, n } => {
                *n += 1;
                let d = Sha256::digest(format!("cc-a2a test ids {seed} {n}").as_bytes());
                Ok(d[..len].to_vec())
            }
        }
    }
    fn mint(&mut self, prefix: &str, len: usize) -> Result<String, &'static str> {
        Ok(format!(
            "{prefix}{}",
            URL_SAFE_NO_PAD.encode(self.bytes(len)?)
        ))
    }
}

// ---- pending request --------------------------------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Stage {
    New,
    Prepared,
    Packages,
    Forwarded,
    Done,
}

/// What a forwarded request is waiting for.
struct Pending {
    id: Value,
    method: &'static str,
    params: Map<String, Value>,
    task: Option<String>,
    context: Option<String>,
    refs: Vec<String>,
    requested_extensions: Vec<String>,
    /// The send's parts as `prepare` classified them.
    infos: Vec<parts::PartInfo>,
}

/// A send waiting for its packages.
struct Held {
    message: Map<String, Value>,
    packages: Vec<usize>,
    findings: Findings,
    push: Option<Value>,
    ticket: Option<String>,
}

/// What `server` turns a push-config answer into.
enum PushAnswer {
    Created(Value),
    Deleted,
}

/// One mapping the host must store.
#[derive(Clone)]
struct Created {
    gateway_id: String,
    upstream_id: String,
    kind: &'static str,
}

/// The A2A gate of one gateway HTTP request.
pub struct A2aGate {
    st: State,
    key: String,
    ids: IdSource,
    stage: Stage,
    pending: Option<Pending>,
    held: Option<Held>,
    /// upstream → gateway, and gateway → upstream, for tasks and contexts the caller named.
    task_up: HashMap<String, String>,
    ctx_up: HashMap<String, String>,
    task_gw: HashMap<String, String>,
    ctx_gw: HashMap<String, String>,
    /// The gateway id minted for the task this request may create.
    new_task: Option<String>,
    new_task_used: bool,
    /// Whether this request may create a context (a send without `contextId`).
    new_ctx_allowed: bool,
    created: Vec<Created>,
    push_answer: Option<PushAnswer>,
    carries: Carries,
    /// `server` is deciding a streaming method's whole answer (a JSON answer, not SSE): nothing is held back.
    whole_answer: bool,
}

/// The id mappings and held text an upstream answer may change, restored when it is refused (AG18: a refused
/// answer leaves no trace).
struct Undo {
    task_up: HashMap<String, String>,
    ctx_up: HashMap<String, String>,
    task_gw: HashMap<String, String>,
    ctx_gw: HashMap<String, String>,
    new_task_used: bool,
    new_ctx_allowed: bool,
    created: usize,
    carries: Carries,
}

/// JSON text of `v` written into one buffer sized for it up front (large answers otherwise grow by reallocation).
fn text_of(v: &Value, hint: usize) -> String {
    let mut buf = Vec::with_capacity(hint.max(size_hint(v)));
    if serde_json::to_writer(&mut buf, v).is_err() {
        return "null".into();
    }
    String::from_utf8(buf).unwrap_or_else(|_| "null".into())
}

/// A cheap upper estimate of `v`'s JSON text length (strings may grow when escaped; the buffer then grows once).
fn size_hint(v: &Value) -> usize {
    match v {
        Value::String(s) => s.len() + s.len() / 16 + 2,
        Value::Array(a) => 2 + a.iter().map(|x| size_hint(x) + 1).sum::<usize>(),
        Value::Object(o) => {
            2 + o
                .iter()
                .map(|(k, x)| k.len() + 4 + size_hint(x))
                .sum::<usize>()
        }
        _ => 24,
    }
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn header<'a>(h: &'a Map<String, Value>, name: &str) -> Option<&'a str> {
    h.iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .and_then(|(_, v)| v.as_str())
}

fn rows_of<T: for<'de> Deserialize<'de>>(
    v: Option<&Value>,
) -> Result<HashMap<String, Option<T>>, &'static str> {
    match v {
        None | Some(Value::Null) => Ok(HashMap::new()),
        Some(Value::Object(m)) => m
            .iter()
            .map(|(k, x)| {
                let row = if x.is_null() {
                    None
                } else {
                    Some(serde_json::from_value(x.clone()).map_err(|_| "invalid_lookups")?)
                };
                Ok((k.clone(), row))
            })
            .collect(),
        _ => Err("invalid_lookups"),
    }
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct TaskRow {
    binding: Binding,
    upstream_id: String,
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    expired: bool,
    /// The task's context: its gateway id and upstream id (both, or neither).
    #[serde(default)]
    context_id: Option<String>,
    #[serde(default)]
    context_upstream_id: Option<String>,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct ContextRow {
    binding: Binding,
    upstream_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Counters {
    messages: u64,
    bytes: u64,
    age_s: f64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ListRow {
    binding: Binding,
    id: String,
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    context: Option<String>,
    #[serde(default)]
    #[allow(dead_code)]
    created_at: Option<String>,
    #[serde(default)]
    updated_at: Option<String>,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct ConfigRow {
    config_id: String,
    task: String,
    url: String,
    #[serde(default)]
    scheme: Option<String>,
}

/// An object of the upstream's with only the members the gate knows (the rest could carry unscanned content).
fn keep(v: Value, keys: &[&str]) -> Result<Map<String, Value>, &'static str> {
    match v {
        Value::Object(mut o) => {
            o.retain(|k, _| keys.contains(&k.as_str()));
            Ok(o)
        }
        _ => Err("upstream_invalid_response"),
    }
}

fn only(o: &Map<String, Value>, allowed: &[&str]) -> bool {
    o.keys().all(|k| allowed.contains(&k.as_str()))
}

fn opt_str<'a>(o: &'a Map<String, Value>, k: &str) -> Result<Option<&'a str>, ()> {
    match o.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s)),
        Some(_) => Err(()),
    }
}

fn ticket_valid(t: &str) -> bool {
    t.strip_prefix(TICKET_PREFIX).is_some_and(|r| {
        r.len() == TICKET_CHARS
            && r.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    })
}

/// A refusal answer of the gate (and its record).
struct Refusal {
    code: i64,
    reason: &'static str,
}

impl Refusal {
    fn policy(reason: &'static str) -> Self {
        Refusal {
            code: REFUSED,
            reason,
        }
    }
    fn params(reason: &'static str) -> Self {
        Refusal {
            code: INVALID_PARAMS,
            reason,
        }
    }
}

impl A2aGate {
    /// A gate over `state_json` (see the module documentation); `invalid_state` otherwise.
    pub fn new(state_json: &str) -> Result<Self, &'static str> {
        Self::build(state_json, IdSource::Os)
    }

    /// Tests and fixtures only: ids, push config ids and push tokens drawn from `seed` (deterministic, never
    /// secret).
    #[doc(hidden)]
    pub fn seeded(state_json: &str, seed: u64, token: &str) -> Result<Self, &'static str> {
        if token != TEST_IDS_TOKEN {
            return Err("not_a_test");
        }
        Self::build(state_json, IdSource::Seeded { seed, n: 0 })
    }

    fn build(state_json: &str, ids: IdSource) -> Result<Self, &'static str> {
        let st = parse_state(state_json)?;
        Ok(A2aGate {
            key: format!("a2a__{}", st.agent),
            st,
            ids,
            stage: Stage::New,
            pending: None,
            held: None,
            task_up: HashMap::new(),
            ctx_up: HashMap::new(),
            task_gw: HashMap::new(),
            ctx_gw: HashMap::new(),
            new_task: None,
            new_task_used: false,
            new_ctx_allowed: false,
            created: Vec::new(),
            push_answer: None,
            carries: Carries::default(),
            whole_answer: false,
        })
    }

    fn record(&self, reason: &str, method: Option<&str>, extra: &Findings) -> Vec<Value> {
        let chain_failed = if self.st.access_allowed {
            None
        } else {
            self.st.chain_failed
        };
        let mut out = vec![
            json!({"phase": CALL, "key": self.key, "reason": reason, "outcome": "refused",
                                  "chain_failed": chain_failed, "method": method}),
        ];
        out.extend(extra.records(&self.key, CALL, None));
        out
    }

    /// A refused request: the JSON-RPC error and its record; nothing is forwarded after it.
    fn refuse(
        &mut self,
        id: &Value,
        method: Option<&str>,
        r: Refusal,
        findings: &Findings,
    ) -> String {
        self.stage = Stage::Done;
        json!({"ok": true, "action": "answer", "method": method, "id": id,
               "answer": rpc_error(id, r.code, r.reason).to_string(),
               "records": self.record(r.reason, method, findings)})
        .to_string()
    }

    fn answer_result(
        &mut self,
        id: &Value,
        method: &str,
        result: Value,
        findings: &Findings,
    ) -> String {
        self.stage = Stage::Done;
        json!({"ok": true, "action": "answer", "method": method, "id": id,
               "answer": json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string(),
               "records": findings.records(&self.key, CALL, None)})
        .to_string()
    }

    // ---- prepare ------------------------------------------------------------------------------------------------

    /// Decides the caller's request before any lookup (see the module documentation). `headers_json` is an object
    /// of the request's header values by name (any case): `A2A-Version`, `A2A-Extensions`.
    pub fn prepare(&mut self, msg: &str, headers_json: &str) -> String {
        if self.stage != Stage::New {
            return err("out_of_order");
        }
        self.stage = Stage::Done;
        let headers = match json::parse_strict(headers_json) {
            Some(Value::Object(h)) if h.values().all(Value::is_string) => h,
            _ => return err("invalid_headers"),
        };
        let checked = match methods::check(msg, header(&headers, "A2A-Version")) {
            Ok(c) => c,
            Err(r) => {
                let (id, code, reason) = (r.id.clone(), r.code, r.reason);
                return self.refuse(&id, None, Refusal { code, reason }, &Findings::default());
            }
        };
        let (id, method) = (checked.id.clone(), checked.method);
        if !self.st.access_allowed {
            let reason = intern_reason(&self.st.access_reason);
            return self.refuse(
                &id,
                Some(method),
                Refusal::policy(reason),
                &Findings::default(),
            );
        }
        if let Some(r) = self.st.status_refusal {
            return self.refuse(&id, Some(method), Refusal::policy(r), &Findings::default());
        }
        let requested: Vec<String> = header(&headers, "A2A-Extensions")
            .map(|v| {
                v.split(',')
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .take(64)
                    .collect()
            })
            .unwrap_or_default();
        let mut p = Pending {
            id: id.clone(),
            method,
            params: checked.params,
            task: None,
            context: None,
            refs: Vec::new(),
            requested_extensions: requested,
            infos: Vec::new(),
        };
        let shaped = match method {
            "SendMessage" | "SendStreamingMessage" => self.prepare_send(&mut p),
            "GetTask" => self.prepare_task(&mut p, &["tenant", "id", "historyLength"]),
            "CancelTask" => self.prepare_task(&mut p, &["tenant", "id", "metadata"]),
            "SubscribeToTask" => self.prepare_task(&mut p, &["tenant", "id"]),
            "ListTasks" => prepare_list(&p.params),
            "GetExtendedAgentCard" => {
                if only(&p.params, &["tenant"]) {
                    Ok(())
                } else {
                    Err(Refusal::params("invalid_params"))
                }
            }
            _ => self.prepare_push(&mut p),
        };
        if let Err(r) = shaped {
            return self.refuse(&id, Some(method), r, &Findings::default());
        }
        self.stage = Stage::Prepared;
        let need = json!({"tasks": p.task.iter().collect::<Vec<_>>(), "contexts": p.context.iter().collect::<Vec<_>>(),
                          "refs": p.refs});
        let new_task = self.new_task.clone();
        self.pending = Some(p);
        json!({"ok": true, "action": "lookup", "method": method, "id": id, "need": need, "new_task": new_task,
               "records": []})
        .to_string()
    }

    fn prepare_send(&mut self, p: &mut Pending) -> Result<(), Refusal> {
        let bad = || Refusal::params("invalid_params");
        if !only(
            &p.params,
            &["tenant", "message", "configuration", "metadata"],
        ) {
            return Err(bad());
        }
        if p.params.get("metadata").is_some_and(|m| !m.is_object()) {
            return Err(bad());
        }
        let Some(Value::Object(m)) = p.params.get("message") else {
            return Err(bad());
        };
        if !only(
            m,
            &[
                "messageId",
                "contextId",
                "taskId",
                "role",
                "parts",
                "metadata",
                "extensions",
                "referenceTaskIds",
            ],
        ) {
            return Err(bad());
        }
        match m.get("messageId") {
            Some(Value::String(s)) if short_str(s, 256) => {}
            _ => return Err(bad()),
        }
        if m.get("role").and_then(Value::as_str) != Some("ROLE_USER") {
            return Err(bad());
        }
        if m.get("metadata").is_some_and(|x| !x.is_object()) {
            return Err(bad());
        }
        if let Some(e) = m.get("extensions") {
            if !e
                .as_array()
                .is_some_and(|a| a.len() <= 64 && a.iter().all(Value::is_string))
            {
                return Err(bad());
            }
        }
        let parts_v = m.get("parts").ok_or_else(bad)?;
        if parts_v.as_array().is_none_or(Vec::is_empty) {
            return Err(bad());
        }
        let infos = parts::classify_all(parts_v).map_err(|e| match e.reason {
            "part_too_large" => Refusal::policy("part_too_large"),
            "too_many_parts" => Refusal::params("too_many_parts"),
            _ => Refusal::params("invalid_part"),
        })?;
        let task = opt_str(m, "taskId").map_err(|_| bad())?.map(str::to_string);
        let context = opt_str(m, "contextId")
            .map_err(|_| bad())?
            .map(str::to_string);
        let refs: Vec<String> = match m.get("referenceTaskIds") {
            None | Some(Value::Null) => Vec::new(),
            Some(Value::Array(a)) if a.len() <= MAX_REFS => a
                .iter()
                .map(|x| x.as_str().map(str::to_string))
                .collect::<Option<_>>()
                .ok_or_else(bad)?,
            Some(_) => return Err(bad()),
        };
        if let Some(c) = p.params.get("configuration") {
            let Value::Object(c) = c else {
                return Err(bad());
            };
            if !only(
                c,
                &[
                    "acceptedOutputModes",
                    "taskPushNotificationConfig",
                    "historyLength",
                    "returnImmediately",
                ],
            ) {
                return Err(bad());
            }
            if !configuration_typed(c) {
                return Err(bad());
            }
            if let Some(pc) = c.get("taskPushNotificationConfig").filter(|v| !v.is_null()) {
                if !self.st.push_enabled {
                    return Err(Refusal {
                        code: PUSH_NOT_SUPPORTED,
                        reason: "push_not_supported",
                    });
                }
                if !pc.is_object() {
                    return Err(bad());
                }
            }
        }
        // Malformed ids get the answer of an unknown one now, without a lookup.
        if task
            .as_deref()
            .is_some_and(|t| !ids::id_valid(IdKind::Task, t))
        {
            return Err(Refusal {
                code: TASK_NOT_FOUND,
                reason: "task_not_found",
            });
        }
        if context
            .as_deref()
            .is_some_and(|c| !ids::id_valid(IdKind::Context, c))
        {
            return Err(Refusal::params("context_not_found"));
        }
        if refs.iter().any(|r| !ids::id_valid(IdKind::Task, r)) {
            return Err(Refusal {
                code: TASK_NOT_FOUND,
                reason: "task_not_found",
            });
        }
        if task.is_none() {
            self.new_task = Some(
                self.ids
                    .mint(ids::TASK_PREFIX, 16)
                    .map_err(Refusal::policy)?,
            );
        }
        // Only a new conversation may bring a new context; an existing task's context comes with its row.
        self.new_ctx_allowed = context.is_none() && task.is_none();
        p.task = task;
        p.context = context;
        p.refs = refs;
        p.infos = infos;
        Ok(())
    }

    fn prepare_task(&mut self, p: &mut Pending, allowed: &[&str]) -> Result<(), Refusal> {
        let bad = || Refusal::params("invalid_params");
        if !only(&p.params, allowed) || p.params.get("metadata").is_some_and(|m| !m.is_object()) {
            return Err(bad());
        }
        if let Some(h) = p.params.get("historyLength") {
            if !h.as_u64().is_some_and(|n| n <= 10_000) {
                return Err(bad());
            }
        }
        let id = opt_str(&p.params, "id")
            .map_err(|_| bad())?
            .ok_or_else(bad)?;
        if !ids::id_valid(IdKind::Task, id) {
            return Err(Refusal {
                code: TASK_NOT_FOUND,
                reason: "task_not_found",
            });
        }
        p.task = Some(id.to_string());
        Ok(())
    }

    fn prepare_push(&mut self, p: &mut Pending) -> Result<(), Refusal> {
        if !self.st.push_enabled {
            return Err(Refusal {
                code: PUSH_NOT_SUPPORTED,
                reason: "push_not_supported",
            });
        }
        let bad = || Refusal::params("invalid_params");
        let allowed: &[&str] = match p.method {
            "CreateTaskPushNotificationConfig" => {
                &["tenant", "id", "taskId", "url", "token", "authentication"]
            }
            "ListTaskPushNotificationConfigs" => &["tenant", "taskId", "pageSize", "pageToken"],
            _ => &["tenant", "taskId", "id"],
        };
        if !only(&p.params, allowed) {
            return Err(bad());
        }
        let task = opt_str(&p.params, "taskId")
            .map_err(|_| bad())?
            .ok_or_else(bad)?;
        if !ids::id_valid(IdKind::Task, task) {
            return Err(Refusal {
                code: TASK_NOT_FOUND,
                reason: "task_not_found",
            });
        }
        match p.method {
            "CreateTaskPushNotificationConfig" => {
                opt_str(&p.params, "url")
                    .map_err(|_| bad())?
                    .ok_or_else(bad)?;
                opt_str(&p.params, "token").map_err(|_| bad())?;
                opt_str(&p.params, "id").map_err(|_| bad())?;
                if let Some(a) = p.params.get("authentication").filter(|a| !a.is_null()) {
                    let Value::Object(a) = a else {
                        return Err(bad());
                    };
                    if !only(a, &["scheme", "credentials"])
                        || !a
                            .get("scheme")
                            .and_then(Value::as_str)
                            .is_some_and(|s| short_str(s, 64))
                        || opt_str(a, "credentials").is_err()
                    {
                        return Err(bad());
                    }
                }
            }
            "GetTaskPushNotificationConfig" | "DeleteTaskPushNotificationConfig" => {
                opt_str(&p.params, "id")
                    .map_err(|_| bad())?
                    .ok_or_else(bad)?;
            }
            _ => {}
        }
        p.task = Some(task.to_string());
        Ok(())
    }

    // ---- decide -------------------------------------------------------------------------------------------------

    fn task_row(
        &self,
        rows: &HashMap<String, Option<TaskRow>>,
        id: &str,
    ) -> Result<TaskRow, Refusal> {
        let row = rows.get(id).and_then(Option::as_ref);
        ids::check(IdKind::Task, id, row.map(|r| &r.binding), &self.st.caller).map_err(|nf| {
            Refusal {
                code: nf.code,
                reason: nf.reason,
            }
        })?;
        let row = row.cloned().ok_or(Refusal {
            code: TASK_NOT_FOUND,
            reason: "task_not_found",
        })?;
        if !short_str(&row.upstream_id, MAX_UPSTREAM_ID_BYTES) {
            return Err(Refusal::policy("invalid_lookups"));
        }
        Ok(row)
    }

    fn undo_point(&self) -> Undo {
        Undo {
            task_up: self.task_up.clone(),
            ctx_up: self.ctx_up.clone(),
            task_gw: self.task_gw.clone(),
            ctx_gw: self.ctx_gw.clone(),
            new_task_used: self.new_task_used,
            new_ctx_allowed: self.new_ctx_allowed,
            created: self.created.len(),
            carries: self.carries.clone(),
        }
    }

    fn undo(&mut self, u: Undo) {
        self.task_up = u.task_up;
        self.ctx_up = u.ctx_up;
        self.task_gw = u.task_gw;
        self.ctx_gw = u.ctx_gw;
        self.new_task_used = u.new_task_used;
        self.new_ctx_allowed = u.new_ctx_allowed;
        self.created.truncate(u.created);
        self.carries = u.carries;
    }

    fn upstream_rpc_id(&self) -> Value {
        Value::String(UPSTREAM_RPC_ID.into())
    }

    fn map_task(&mut self, gw: &str, up: &str) {
        self.task_up.insert(up.to_string(), gw.to_string());
        self.task_gw.insert(gw.to_string(), up.to_string());
    }

    fn map_ctx(&mut self, gw: &str, up: &str) {
        self.ctx_up.insert(up.to_string(), gw.to_string());
        self.ctx_gw.insert(gw.to_string(), up.to_string());
    }

    /// Decides a forwarded request with the host's lookups (`{"tasks": {id: row | null}, "contexts": {id: row |
    /// null}, "ticket": str | null}`; a task row is `{"binding", "upstream_id", "state"?, "expired"?, "context"?}`, a
    /// context row `{"binding", "upstream_id"}`) and the task's counters after this message (`{"messages", "bytes",
    /// "age_s"}`, or null for a new task).
    pub fn decide(&mut self, lookups_json: &str, counters_json: &str) -> String {
        if self.stage != Stage::Prepared
            || !self
                .pending
                .as_ref()
                .is_some_and(|p| methods::FORWARDED.contains(&p.method))
        {
            return err("out_of_order");
        }
        let Some(mut p) = self.pending.take() else {
            return err("out_of_order");
        };
        let (id, method) = (p.id.clone(), p.method);
        let out = self.decide_inner(&mut p, lookups_json, counters_json);
        self.pending = Some(p);
        match out {
            Ok(s) => s,
            Err((r, f)) => self.refuse(&id, Some(method), r, &f),
        }
    }

    fn decide_inner(
        &mut self,
        p: &mut Pending,
        lookups_json: &str,
        counters_json: &str,
    ) -> Result<String, (Refusal, Findings)> {
        let none = Findings::default;
        let fail = |r: &'static str| (Refusal::policy(r), Findings::default());
        if lookups_json.len() > MAX_HOST_INPUT_BYTES || counters_json.len() > MAX_HOST_INPUT_BYTES {
            return Err(fail("invalid_lookups"));
        }
        let lk = match json::parse_strict(lookups_json) {
            Some(Value::Object(o)) if only(&o, &["tasks", "contexts", "ticket"]) => o,
            _ => return Err(fail("invalid_lookups")),
        };
        let tasks: HashMap<String, Option<TaskRow>> = rows_of(lk.get("tasks")).map_err(fail)?;
        let contexts: HashMap<String, Option<ContextRow>> =
            rows_of(lk.get("contexts")).map_err(fail)?;
        let ticket = match lk.get("ticket") {
            None | Some(Value::Null) => None,
            Some(Value::String(t)) if ticket_valid(t) => Some(t.clone()),
            Some(_) => return Err(fail("invalid_ticket")),
        };
        let mut upstream_task = None;
        if let Some(t) = &p.task {
            let row = self.task_row(&tasks, t).map_err(|r| (r, none()))?;
            let closed = row.expired || row.state.as_deref().is_some_and(is_terminal);
            match p.method {
                "SendMessage" | "SendStreamingMessage" => {
                    if closed {
                        return Err(fail("task_closed"));
                    }
                    let counters: Option<Counters> = match json::parse_strict(counters_json) {
                        Some(Value::Null) | None => None,
                        Some(v) => {
                            Some(serde_json::from_value(v).map_err(|_| fail("invalid_counters"))?)
                        }
                    };
                    let Some(c) = counters else {
                        return Err(fail("task_counters_unavailable"));
                    };
                    if c.messages > self.st.max_messages
                        || c.bytes > self.st.max_bytes
                        || !c.age_s.is_finite()
                        || c.age_s > self.st.max_wall_s as f64
                    {
                        self.stage = Stage::Done;
                        let rec = self.record("task_budget_exhausted", Some(p.method), &none());
                        return Ok(json!({"ok": true, "action": "answer", "method": p.method, "id": p.id,
                            "answer": rpc_error(&p.id, REFUSED, "task_budget_exhausted").to_string(),
                            "records": rec, "cancel": {"task": t, "upstream_id": row.upstream_id}})
                        .to_string());
                    }
                }
                "SubscribeToTask" if closed => {
                    return Err((
                        Refusal {
                            code: UNSUPPORTED_OPERATION,
                            reason: "task_terminal",
                        },
                        none(),
                    ));
                }
                _ => {}
            }
            self.map_task(t, &row.upstream_id);
            if let (Some(cx), Some(cu)) = (
                row.context_id.as_deref(),
                row.context_upstream_id.as_deref(),
            ) {
                if !ids::id_valid(IdKind::Context, cx) || !short_str(cu, MAX_UPSTREAM_ID_BYTES) {
                    return Err(fail("invalid_lookups"));
                }
                self.map_ctx(cx, cu);
            }
            upstream_task = Some(row.upstream_id);
        }
        if let Some(c) = &p.context {
            let row = contexts.get(c).and_then(Option::as_ref);
            ids::check(IdKind::Context, c, row.map(|r| &r.binding), &self.st.caller).map_err(
                |nf| {
                    (
                        Refusal {
                            code: nf.code,
                            reason: nf.reason,
                        },
                        none(),
                    )
                },
            )?;
            let up = row.map(|r| r.upstream_id.clone()).unwrap_or_default();
            if !short_str(&up, MAX_UPSTREAM_ID_BYTES) {
                return Err(fail("invalid_lookups"));
            }
            self.map_ctx(c, &up);
        }
        let mut refs_up = Vec::new();
        for r in &p.refs {
            let row = self.task_row(&tasks, r).map_err(|x| (x, none()))?;
            self.map_task(r, &row.upstream_id);
            refs_up.push(row.upstream_id);
        }
        if !matches!(p.method, "SendMessage" | "SendStreamingMessage") {
            let mut params = Map::new();
            params.insert("id".into(), json!(upstream_task));
            for k in ["historyLength", "metadata"] {
                if let Some(v) = p.params.get(k) {
                    params.insert(k.into(), v.clone());
                }
            }
            let mut f = none();
            if p.method == "CancelTask" {
                let mut v = Value::Object(params.clone());
                parts::strip_cc_metadata(&mut v);
                request_side_fields(&v, Shape::Plain, &self.st.policy, &mut f)
                    .map_err(|r| (Refusal::policy(r), f.clone()))?;
                if let Value::Object(o) = v {
                    params = o;
                }
            }
            return Ok(self.forward(p, params, p.task.clone(), upstream_task, None, None, f));
        }
        // ---- a send: content, packages, push --------------------------------------------------------------------
        let mut params = std::mem::take(&mut p.params);
        params.remove("tenant");
        let mut pv = Value::Object(params);
        parts::strip_cc_metadata(&mut pv);
        let Value::Object(mut params) = pv else {
            return Err(fail("invalid_params"));
        };
        let mut findings = Findings::default();
        let policy = self.st.policy.clone();
        let Some(Value::Object(mut msg)) = params.remove("message") else {
            return Err(fail("invalid_params"));
        };
        let parts_in = match msg.remove("parts") {
            Some(Value::Array(a)) if a.len() == p.infos.len() => a,
            _ => return Err(fail("invalid_params")),
        };
        let mut parts_out = Vec::with_capacity(parts_in.len());
        let mut packages = Vec::new();
        for (i, (part, info)) in parts_in.into_iter().zip(&p.infos).enumerate() {
            if info.kind == PartKind::Package {
                packages.push(i);
                parts_out.push(part);
                continue;
            }
            let out = filter_request_part(part, info, &policy, &mut findings)
                .map_err(|r| (Refusal::policy(r), findings.clone()))?;
            parts_out.push(out);
        }
        // everything outside part contents (metadata, ids, extensions) is scanned whole
        msg.insert("parts".into(), Value::Array(parts_out));
        let msg_v = Value::Object(msg);
        let mut sk: Map<String, Value> = params
            .iter()
            .filter(|(k, _)| *k != "configuration")
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        sk.insert("message".into(), skeleton(&msg_v, Shape::Message));
        request_side_fields(&Value::Object(sk), Shape::Plain, &policy, &mut findings)
            .map_err(|r| (Refusal::policy(r), findings.clone()))?;
        let mut msg = match msg_v {
            Value::Object(m) => m,
            _ => Map::new(),
        };
        // ids to upstream
        if let Some(t) = &p.task {
            msg.insert("taskId".into(), json!(self.task_gw.get(t)));
        }
        if let Some(c) = &p.context {
            msg.insert("contextId".into(), json!(self.ctx_gw.get(c)));
        }
        if !p.refs.is_empty() {
            msg.insert("referenceTaskIds".into(), json!(refs_up));
        }
        // push config (AG24)
        let mut push = None;
        if let Some(Value::Object(conf)) = params.get_mut("configuration") {
            if let Some(pc) = conf
                .get("taskPushNotificationConfig")
                .filter(|v| !v.is_null())
                .cloned()
            {
                let Value::Object(pc) = pc else {
                    return Err(fail("invalid_params"));
                };
                let task_gw = p
                    .task
                    .clone()
                    .or_else(|| self.new_task.clone())
                    .unwrap_or_default();
                let (store, upstream, caller) = self
                    .push_create(&pc, &task_gw, None)
                    .map_err(|r| (r, findings.clone()))?;
                conf.insert("taskPushNotificationConfig".into(), upstream.clone());
                push = Some(
                    json!({"store": store, "upstream_config": upstream, "caller_config": caller}),
                );
            }
        }
        if !packages.is_empty() {
            let list = msg.get("parts").and_then(Value::as_array);
            let pkgs: Vec<Value> = packages
                .iter()
                .map(|i| {
                    let data = list.and_then(|l| l.get(*i)).and_then(|x| x.get("data"));
                    json!({"part": i, "json": data.map(Value::to_string).unwrap_or_else(|| "null".into())})
                })
                .collect();
            params.insert("message".into(), Value::Object(msg));
            self.stage = Stage::Packages;
            self.held = Some(Held {
                message: params,
                packages,
                findings,
                push,
                ticket,
            });
            return Ok(json!({"ok": true, "action": "packages", "method": p.method, "id": p.id, "message": null,
                             "packages": pkgs, "created": [], "records": [], "allowed": []})
            .to_string());
        }
        params.insert("message".into(), Value::Object(msg));
        Ok(self.finish_send(p, params, ticket, push, findings))
    }

    fn finish_send(
        &mut self,
        p: &Pending,
        mut params: Map<String, Value>,
        ticket: Option<String>,
        push: Option<Value>,
        findings: Findings,
    ) -> String {
        let task_gw = p.task.clone().or_else(|| self.new_task.clone());
        if let Some(t) = &ticket {
            if let Some(Value::Object(m)) = params.get_mut("message") {
                let md = m.entry("metadata").or_insert_with(|| json!({}));
                if let Value::Object(md) = md {
                    md.insert(
                        CC_EXTENSION.into(),
                        json!({"ticket": t, "task": task_gw, "depth": self.st.depth}),
                    );
                }
            }
        }
        let upstream_task = p.task.as_ref().and_then(|t| self.task_gw.get(t).cloned());
        self.forward(
            p,
            params,
            task_gw,
            upstream_task,
            ticket.as_deref(),
            push,
            findings,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn forward(
        &mut self,
        p: &Pending,
        mut params: Map<String, Value>,
        task: Option<String>,
        upstream_task: Option<String>,
        ticket: Option<&str>,
        push: Option<Value>,
        findings: Findings,
    ) -> String {
        if let Some(t) = &self.st.tenant {
            params.insert("tenant".into(), json!(t));
        }
        let message = json!({"jsonrpc": "2.0", "id": self.upstream_rpc_id(), "method": p.method, "params": params});
        let mut exts: Vec<String> = p
            .requested_extensions
            .iter()
            .filter(|e| !card::is_cc_namespace(e) && self.st.approved_extensions.contains(e))
            .cloned()
            .collect();
        if ticket.is_some() {
            exts.push(CC_EXTENSION.into());
        }
        exts.dedup();
        let mut headers = json!({"A2A-Version": methods::VERSION});
        if !exts.is_empty() {
            headers["A2A-Extensions"] = json!(exts.join(", "));
        }
        self.stage = Stage::Forwarded;
        let message = text_of(&message, 0);
        text_of(
            &json!({"ok": true, "action": "forward", "method": p.method, "id": p.id, "message": message,
               "headers": headers, "task": task, "upstream_task": upstream_task, "created": [],
               "packages": [], "push": push, "records": findings.records(&self.key, CALL, None),
               "allowed": [self.key]}),
            0,
        )
    }

    /// The host's import results for the packages `decide` reported: `[{"part", "verdict": "allow" | "redact" |
    /// "block", "items": [{"content", …}], "reason"?}]`. Every package needs exactly one allowing result, else the
    /// message is refused `handoff_blocked`; released items replace the package part as text parts (through the
    /// secret guard again).
    pub fn apply_packages(&mut self, results_json: &str) -> String {
        if self.stage != Stage::Packages {
            return err("out_of_order");
        }
        let (Some(held), Some(p)) = (self.held.take(), self.pending.take()) else {
            return err("out_of_order");
        };
        let (id, method) = (p.id.clone(), p.method);
        let out = self.apply_inner(&p, held, results_json);
        self.pending = Some(p);
        match out {
            Ok(s) => s,
            Err((r, f)) => self.refuse(&id, Some(method), r, &f),
        }
    }

    fn apply_inner(
        &mut self,
        p: &Pending,
        held: Held,
        results_json: &str,
    ) -> Result<String, (Refusal, Findings)> {
        let Held {
            mut message,
            packages,
            mut findings,
            push,
            ticket,
        } = held;
        let blocked = |f: &Findings| (Refusal::policy("handoff_blocked"), f.clone());
        if results_json.len() > MAX_HOST_INPUT_BYTES {
            return Err(blocked(&findings));
        }
        let Some(Value::Array(results)) = json::parse_strict(results_json) else {
            return Err(blocked(&findings));
        };
        let mut released: BTreeMap<usize, Vec<String>> = BTreeMap::new();
        for r in &results {
            let Value::Object(r) = r else {
                return Err(blocked(&findings));
            };
            let part = r.get("part").and_then(Value::as_u64).map(|n| n as usize);
            let verdict = r.get("verdict").and_then(Value::as_str);
            let Some(part) = part.filter(|i| packages.contains(i)) else {
                return Err(blocked(&findings));
            };
            if released.contains_key(&part) || !matches!(verdict, Some("allow" | "redact")) {
                return Err(blocked(&findings));
            }
            if r.get("reason").is_some_and(|x| !x.is_null()) {
                return Err(blocked(&findings));
            }
            let Some(Value::Array(items)) = r.get("items") else {
                return Err(blocked(&findings));
            };
            let texts: Option<Vec<String>> = items
                .iter()
                .map(|it| {
                    it.get("content")
                        .and_then(Value::as_str)
                        .map(str::to_string)
                })
                .collect();
            let Some(texts) = texts.filter(|t| t.len() <= parts::MAX_PARTS) else {
                return Err(blocked(&findings));
            };
            released.insert(part, texts);
        }
        if released.len() != packages.len() {
            return Err(blocked(&findings));
        }
        let policy = self.st.policy.clone();
        let Some(Value::Object(msg)) = message.get_mut("message") else {
            return Err(blocked(&findings));
        };
        let old = msg
            .remove("parts")
            .and_then(|v| v.as_array().cloned())
            .unwrap_or_default();
        let mut new_parts = Vec::new();
        for (i, part) in old.into_iter().enumerate() {
            match released.get(&i) {
                None => new_parts.push(part),
                Some(texts) => {
                    for t in texts {
                        let t = guard_request_text(t, &policy, &mut findings)
                            .map_err(|r| (Refusal::policy(r), findings.clone()))?
                            .unwrap_or_else(|| t.clone());
                        if !t.is_empty() {
                            new_parts.push(json!({"text": t, "mediaType": "text/plain"}));
                        }
                    }
                }
            }
        }
        if new_parts.is_empty() {
            return Err((Refusal::policy("handoff_empty"), findings));
        }
        if new_parts.len() > parts::MAX_PARTS {
            return Err((Refusal::policy("too_many_parts"), findings));
        }
        msg.insert("parts".into(), Value::Array(new_parts));
        Ok(self.finish_send(p, message, ticket, push, findings))
    }

    // ---- gateway-answered methods ---------------------------------------------------------------------------------

    /// `ListTasks` from the caller's task rows (`[{"binding", "id", "state"?, "context"?, "created_at"?,
    /// "updated_at"?}]`; rows of another binding are ignored): ids, last observed state and its time, newest first;
    /// no history and no artifacts.
    pub fn list_tasks(&mut self, rows_json: &str) -> String {
        if self.stage != Stage::Prepared
            || !self
                .pending
                .as_ref()
                .is_some_and(|p| p.method == "ListTasks")
        {
            return err("out_of_order");
        }
        let Some(p) = self.pending.take() else {
            return err("out_of_order");
        };
        let rows: Vec<ListRow> = match (rows_json.len() <= MAX_HOST_INPUT_BYTES)
            .then(|| json::parse_strict(rows_json))
            .flatten()
            .and_then(|v| serde_json::from_value::<Vec<ListRow>>(v).ok())
        {
            Some(r) if r.len() <= MAX_ROWS => r,
            _ => {
                return self.refuse(
                    &p.id,
                    Some(p.method),
                    Refusal::policy("invalid_rows"),
                    &Findings::default(),
                )
            }
        };
        let ctx = p.params.get("contextId").and_then(Value::as_str);
        let status = p.params.get("status").and_then(Value::as_str);
        let after = p.params.get("statusTimestampAfter").and_then(Value::as_str);
        let mut mine: Vec<&ListRow> = rows
            .iter()
            .filter(|r| r.binding == self.st.caller && ids::id_valid(IdKind::Task, &r.id))
            .filter(|r| ctx.is_none_or(|c| r.context.as_deref() == Some(c)))
            .filter(|r| status.is_none_or(|s| r.state.as_deref() == Some(s)))
            .filter(|r| after.is_none_or(|a| r.updated_at.as_deref().is_some_and(|u| u > a)))
            .collect();
        mine.sort_by(|a, b| {
            b.updated_at
                .cmp(&a.updated_at)
                .then_with(|| a.id.cmp(&b.id))
        });
        let size = p
            .params
            .get("pageSize")
            .and_then(Value::as_u64)
            .unwrap_or(50) as usize;
        let offset: usize = p
            .params
            .get("pageToken")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .and_then(|s| s.parse().ok())
            .unwrap_or(0);
        let total = mine.len();
        let page: Vec<Value> = mine
            .iter()
            .skip(offset)
            .take(size)
            .map(|r| {
                let mut t = json!({"id": r.id, "status": {"state": r.state.as_deref().unwrap_or("TASK_STATE_UNSPECIFIED")}});
                if let Some(u) = &r.updated_at {
                    t["status"]["timestamp"] = json!(u);
                }
                if let Some(c) = r.context.as_deref().filter(|c| ids::id_valid(IdKind::Context, c)) {
                    t["contextId"] = json!(c);
                }
                t
            })
            .collect();
        let next = if offset + size < total {
            (offset + size).to_string()
        } else {
            String::new()
        };
        let result =
            json!({"tasks": page, "nextPageToken": next, "pageSize": size, "totalSize": total});
        let (id, m) = (p.id.clone(), p.method);
        self.answer_result(&id, m, result, &Findings::default())
    }

    /// `GetExtendedAgentCard` from the approved snapshot (canonical JSON text), republished at `gateway_url`:
    /// `-32004 extended_card_not_supported` when the card declares none.
    pub fn extended_card(&mut self, snapshot_json: &str, gateway_url: &str) -> String {
        if self.stage != Stage::Prepared
            || !self
                .pending
                .as_ref()
                .is_some_and(|p| p.method == "GetExtendedAgentCard")
        {
            return err("out_of_order");
        }
        let Some(p) = self.pending.take() else {
            return err("out_of_order");
        };
        let none = Findings::default();
        let snap = match CardSnapshot::from_canonical_text(snapshot_json) {
            Ok(s) => s,
            Err(_) => {
                return self.refuse(
                    &p.id,
                    Some(p.method),
                    Refusal::policy("agent_unavailable"),
                    &none,
                )
            }
        };
        if Some(snap.digest()) != self.st.approved_digest.as_deref() {
            return self.refuse(
                &p.id,
                Some(p.method),
                Refusal::policy("agent_quarantined"),
                &none,
            );
        }
        if !snap.has_extended() {
            let r = Refusal {
                code: UNSUPPORTED_OPERATION,
                reason: "extended_card_not_supported",
            };
            return self.refuse(&p.id, Some(p.method), r, &none);
        }
        let opts = Republish {
            gateway_url,
            push_enabled: self.st.push_enabled,
            delegation: self.st.delegation,
            extended: true,
        };
        match card::republish(&snap, &opts) {
            Ok((card, _)) => {
                let (id, m) = (p.id.clone(), p.method);
                self.answer_result(&id, m, card, &none)
            }
            Err(_) => self.refuse(
                &p.id,
                Some(p.method),
                Refusal::policy("invalid_gateway_url"),
                &none,
            ),
        }
    }

    fn push_create(
        &mut self,
        pc: &Map<String, Value>,
        task_gw: &str,
        upstream_task: Option<&str>,
    ) -> Result<(Value, Value, Value), Refusal> {
        let bad = || Refusal::params("invalid_params");
        if !only(
            pc,
            &["tenant", "id", "taskId", "url", "token", "authentication"],
        ) {
            return Err(bad());
        }
        let url = opt_str(pc, "url").map_err(|_| bad())?.ok_or_else(bad)?;
        let token = opt_str(pc, "token").map_err(|_| bad())?;
        if token.is_some_and(|t| t.len() > 4096) {
            return Err(bad());
        }
        let checked = push::check_url(url, &self.st.push_allowed_hosts).map_err(Refusal::policy)?;
        let auth = match pc.get("authentication") {
            None | Some(Value::Null) => None,
            Some(Value::Object(a)) => {
                let scheme = a
                    .get("scheme")
                    .and_then(Value::as_str)
                    .filter(|s| short_str(s, 64))
                    .ok_or_else(bad)?;
                let cred = a.get("credentials").and_then(Value::as_str);
                if cred.is_some_and(|c| c.len() > 8192) || !only(a, &["scheme", "credentials"]) {
                    return Err(bad());
                }
                Some((scheme.to_string(), cred.map(str::to_string)))
            }
            Some(_) => return Err(bad()),
        };
        let config_id = self.ids.mint(CONFIG_PREFIX, 16).map_err(Refusal::policy)?;
        let cc_token = self
            .ids
            .mint(PUSH_TOKEN_PREFIX, 32)
            .map_err(Refusal::policy)?;
        let relay = self.st.push_relay_url.clone().unwrap_or_default();
        let relay_url = format!("{}/a2a-push/{config_id}", relay.trim_end_matches('/'));
        let store = json!({"config_id": config_id, "task": task_gw, "url": checked.url, "token": token,
            "authentication": auth.as_ref().map(|(s, c)| json!({"scheme": s, "credentials": c})),
            "cc_token_hash": sha256_hex(cc_token.as_bytes())});
        let mut upstream = json!({"id": config_id, "url": relay_url, "token": cc_token});
        if let Some(t) = upstream_task {
            upstream["taskId"] = json!(t);
        }
        let mut caller = json!({"id": config_id, "taskId": task_gw, "url": checked.url});
        if let Some((s, _)) = &auth {
            caller["authentication"] = json!({"scheme": s});
        }
        Ok((store, upstream, caller))
    }

    /// The four push-config methods (AG24) with the host's lookups `{"tasks": {id: row | null}, "configs":
    /// [{"config_id", "task", "url", "scheme"?}]}` (the task's stored configs). Create and Delete are forwarded
    /// upstream with CC's relay URL and token (`store` is what the host saves, the caller's credential included for
    /// it to encrypt; `upstream_config` what the upstream receives); Get and List are answered from the rows. The
    /// caller's token and credential are never echoed.
    pub fn push_config(&mut self, lookups_json: &str) -> String {
        let is_push = |m: &str| {
            m.ends_with("PushNotificationConfig") || m == "ListTaskPushNotificationConfigs"
        };
        if self.stage != Stage::Prepared
            || !self.pending.as_ref().is_some_and(|p| is_push(p.method))
        {
            return err("out_of_order");
        }
        let Some(p) = self.pending.take() else {
            return err("out_of_order");
        };
        let (id, method) = (p.id.clone(), p.method);
        let out = self.push_inner(&p, lookups_json);
        self.pending = Some(p);
        match out {
            Ok(s) => s,
            Err(r) => self.refuse(&id, Some(method), r, &Findings::default()),
        }
    }

    fn push_inner(&mut self, p: &Pending, lookups_json: &str) -> Result<String, Refusal> {
        let lk = match (lookups_json.len() <= MAX_HOST_INPUT_BYTES)
            .then(|| json::parse_strict(lookups_json))
            .flatten()
        {
            Some(Value::Object(o)) if only(&o, &["tasks", "configs"]) => o,
            _ => return Err(Refusal::policy("invalid_lookups")),
        };
        let tasks: HashMap<String, Option<TaskRow>> =
            rows_of(lk.get("tasks")).map_err(|_| Refusal::policy("invalid_lookups"))?;
        let configs: Vec<ConfigRow> = match lk.get("configs") {
            None | Some(Value::Null) => Vec::new(),
            Some(v) => serde_json::from_value::<Vec<ConfigRow>>(v.clone())
                .ok()
                .filter(|c| c.len() <= MAX_CONFIGS)
                .ok_or(Refusal::policy("invalid_lookups"))?,
        };
        let task = p.task.clone().unwrap_or_default();
        let row = self.task_row(&tasks, &task)?;
        self.map_task(&task, &row.upstream_id);
        let mine: Vec<&ConfigRow> = configs.iter().filter(|c| c.task == task).collect();
        let shown = |c: &ConfigRow| {
            let mut v = json!({"id": c.config_id, "taskId": c.task, "url": c.url});
            if let Some(s) = &c.scheme {
                v["authentication"] = json!({"scheme": s});
            }
            v
        };
        let cid = p.params.get("id").and_then(Value::as_str);
        let found = mine
            .iter()
            .find(|c| Some(c.config_id.as_str()) == cid)
            .copied();
        let tenant = |mut params: Value, st: &State| {
            if let Some(t) = &st.tenant {
                params["tenant"] = json!(t);
            }
            params
        };
        match p.method {
            "CreateTaskPushNotificationConfig" => {
                let (store, upstream, caller) =
                    self.push_create(&p.params, &task, Some(&row.upstream_id))?;
                let params = tenant(upstream.clone(), &self.st);
                let message = json!({"jsonrpc": "2.0", "id": self.upstream_rpc_id(), "method": p.method, "params": params});
                self.push_answer = Some(PushAnswer::Created(caller));
                self.stage = Stage::Forwarded;
                Ok(json!({"ok": true, "action": "forward", "method": p.method, "id": p.id,
                          "message": message.to_string(), "headers": {"A2A-Version": methods::VERSION},
                          "store": store, "upstream_config": upstream, "records": [], "allowed": [self.key]})
                .to_string())
            }
            "DeleteTaskPushNotificationConfig" => {
                let c = found.ok_or(Refusal::params("push_config_not_found"))?;
                let params = tenant(
                    json!({"taskId": row.upstream_id, "id": c.config_id}),
                    &self.st,
                );
                let message = json!({"jsonrpc": "2.0", "id": self.upstream_rpc_id(), "method": p.method, "params": params});
                self.push_answer = Some(PushAnswer::Deleted);
                self.stage = Stage::Forwarded;
                Ok(json!({"ok": true, "action": "forward", "method": p.method, "id": p.id,
                          "message": message.to_string(), "headers": {"A2A-Version": methods::VERSION},
                          "store": {"delete": c.config_id}, "upstream_config": null, "records": [],
                          "allowed": [self.key]})
                .to_string())
            }
            "GetTaskPushNotificationConfig" => {
                let c = found.ok_or(Refusal::params("push_config_not_found"))?;
                let r = shown(c);
                Ok(self.answer_with_store(&p.id, p.method, r))
            }
            _ => {
                let mut list: Vec<Value> = mine.iter().map(|c| shown(c)).collect();
                list.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
                Ok(self.answer_with_store(
                    &p.id,
                    p.method,
                    json!({"configs": list, "nextPageToken": ""}),
                ))
            }
        }
    }

    fn answer_with_store(&mut self, id: &Value, method: &str, result: Value) -> String {
        self.stage = Stage::Done;
        json!({"ok": true, "action": "answer", "method": method, "id": id,
               "answer": json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string(),
               "store": null, "upstream_config": null, "records": []})
        .to_string()
    }

    // ---- server side --------------------------------------------------------------------------------------------

    /// The gateway id of an upstream task id: known, or the one this request may create; `Err` otherwise.
    fn gw_task(&mut self, up: &str) -> Result<String, &'static str> {
        if let Some(g) = self.task_up.get(up) {
            return Ok(g.clone());
        }
        if !short_str(up, MAX_UPSTREAM_ID_BYTES) {
            return Err("upstream_invalid_response");
        }
        match (&self.new_task, self.new_task_used) {
            (Some(g), false) => {
                let g = g.clone();
                self.new_task_used = true;
                self.map_task(&g, up);
                self.created.push(Created {
                    gateway_id: g.clone(),
                    upstream_id: up.to_string(),
                    kind: "task",
                });
                Ok(g)
            }
            _ => Err("upstream_unknown_task"),
        }
    }

    fn gw_ctx(&mut self, up: &str) -> Result<String, &'static str> {
        if let Some(g) = self.ctx_up.get(up) {
            return Ok(g.clone());
        }
        if !short_str(up, MAX_UPSTREAM_ID_BYTES) {
            return Err("upstream_invalid_response");
        }
        if !self.new_ctx_allowed {
            return Err("upstream_unknown_context");
        }
        self.new_ctx_allowed = false;
        let g = self.ids.mint(ids::CONTEXT_PREFIX, 16)?;
        self.map_ctx(&g, up);
        self.created.push(Created {
            gateway_id: g.clone(),
            upstream_id: up.to_string(),
            kind: "context",
        });
        Ok(g)
    }

    fn map_ids(&mut self, o: &mut Map<String, Value>, task_key: &str) -> Result<(), &'static str> {
        if let Some(v) = o.get(task_key).filter(|v| !v.is_null()) {
            let up = v.as_str().ok_or("upstream_invalid_response")?.to_string();
            let g = self.gw_task(&up)?;
            o.insert(task_key.into(), json!(g));
        }
        if let Some(v) = o.get("contextId").filter(|v| !v.is_null()) {
            let up = v.as_str().ok_or("upstream_invalid_response")?.to_string();
            let g = self.gw_ctx(&up)?;
            o.insert("contextId".into(), json!(g));
        }
        if let Some(v) = o.get("referenceTaskIds") {
            let mapped: Vec<Value> = v
                .as_array()
                .map(|a| {
                    a.iter()
                        .filter_map(|x| x.as_str())
                        .filter_map(|x| self.task_up.get(x).cloned())
                        .map(Value::String)
                        .collect()
                })
                .unwrap_or_default();
            o.insert("referenceTaskIds".into(), Value::Array(mapped));
        }
        Ok(())
    }

    fn filter_parts(
        &self,
        o: &mut Map<String, Value>,
        f: &mut Findings,
    ) -> Result<(), &'static str> {
        let parts_in = match o.remove("parts") {
            Some(Value::Array(a)) => a,
            None | Some(Value::Null) => Vec::new(),
            Some(_) => return Err("upstream_invalid_response"),
        };
        if parts_in.len() > parts::MAX_PARTS {
            return Err("upstream_invalid_response");
        }
        let policy = &self.st.policy;
        let out: Vec<Value> = parts_in
            .into_iter()
            .map(|p| filter_reply_part(p, policy, f))
            .collect();
        o.insert("parts".into(), Value::Array(out));
        Ok(())
    }

    fn filter_message(&mut self, v: Value, f: &mut Findings) -> Result<Value, &'static str> {
        let mut o = keep(
            v,
            &[
                "messageId",
                "contextId",
                "taskId",
                "role",
                "parts",
                "metadata",
                "extensions",
                "referenceTaskIds",
            ],
        )?;
        if o.get("messageId")
            .and_then(Value::as_str)
            .is_some_and(|m| m.len() > MAX_UPSTREAM_ID_BYTES)
        {
            return Err("upstream_invalid_response");
        }
        self.map_ids(&mut o, "taskId")?;
        self.filter_parts(&mut o, f)?;
        Ok(Value::Object(o))
    }

    fn filter_artifact(&mut self, v: Value, f: &mut Findings) -> Result<Value, &'static str> {
        let mut o = keep(
            v,
            &[
                "artifactId",
                "name",
                "description",
                "parts",
                "metadata",
                "extensions",
            ],
        )?;
        if !o
            .get("artifactId")
            .and_then(Value::as_str)
            .is_some_and(|a| a.len() <= MAX_UPSTREAM_ID_BYTES)
        {
            return Err("upstream_invalid_response");
        }
        self.filter_parts(&mut o, f)?;
        Ok(Value::Object(o))
    }

    fn filter_status(
        &mut self,
        v: Value,
        task: Option<&str>,
        f: &mut Findings,
        states: &mut Vec<Value>,
    ) -> Result<Value, &'static str> {
        let Value::Object(mut src) = v else {
            return Err("upstream_invalid_response");
        };
        let state = src
            .get("state")
            .and_then(Value::as_str)
            .filter(|s| short_str(s, 64))
            .ok_or("upstream_invalid_response")?
            .to_string();
        let mut o = Map::new();
        if let Some(t) = src
            .get("timestamp")
            .and_then(Value::as_str)
            .filter(|t| t.len() <= 64)
        {
            o.insert("timestamp".into(), json!(t));
        }
        if let Some(m) = src.remove("message").filter(|m| !m.is_null()) {
            o.insert("message".into(), self.filter_message(m, f)?);
        }
        if let Some(t) = task {
            states.push(json!({"task": t, "state": state}));
        }
        o.insert("state".into(), Value::String(state));
        Ok(Value::Object(o))
    }

    fn filter_task(
        &mut self,
        v: Value,
        f: &mut Findings,
        states: &mut Vec<Value>,
    ) -> Result<Value, &'static str> {
        let mut o = keep(
            v,
            &[
                "id",
                "contextId",
                "status",
                "artifacts",
                "history",
                "metadata",
            ],
        )?;
        if !o.get("id").is_some_and(Value::is_string) {
            return Err("upstream_invalid_response");
        }
        self.map_ids(&mut o, "id")?;
        let task = o.get("id").and_then(Value::as_str).map(str::to_string);
        let status = o.remove("status").ok_or("upstream_invalid_response")?;
        let status = self.filter_status(status, task.as_deref(), f, states)?;
        o.insert("status".into(), status);
        for (k, max) in [("artifacts", 1024usize), ("history", 4096)] {
            match o.remove(k) {
                None | Some(Value::Null) => {}
                Some(Value::Array(a)) if a.len() <= max => {
                    let mut out = Vec::with_capacity(a.len());
                    for x in a {
                        out.push(if k == "artifacts" {
                            self.filter_artifact(x, f)?
                        } else {
                            self.filter_message(x, f)?
                        });
                    }
                    o.insert(k.into(), Value::Array(out));
                }
                Some(_) => return Err("upstream_invalid_response"),
            }
        }
        Ok(Value::Object(o))
    }

    /// The filtered `result` for the pending method, or a refusal reason.
    fn filter_result(
        &mut self,
        method: &str,
        result: Value,
        f: &mut Findings,
        states: &mut Vec<Value>,
    ) -> Result<Value, &'static str> {
        let mut out = match method {
            "SendMessage" => {
                let Value::Object(mut r) = result else {
                    return Err("upstream_invalid_response");
                };
                match (r.remove("task"), r.remove("message"), r.is_empty()) {
                    (Some(t), None, true) => json!({"task": self.filter_task(t, f, states)?}),
                    (None, Some(m), true) => json!({"message": self.filter_message(m, f)?}),
                    _ => return Err("upstream_invalid_response"),
                }
            }
            "GetTask" | "CancelTask" => self.filter_task(result, f, states)?,
            "SendStreamingMessage" | "SubscribeToTask" => {
                self.filter_stream_response(result, f, states)?.0
            }
            "CreateTaskPushNotificationConfig" => match &self.push_answer {
                Some(PushAnswer::Created(c)) => c.clone(),
                _ => return Err("upstream_invalid_response"),
            },
            "DeleteTaskPushNotificationConfig" => json!({}),
            _ => return Err("upstream_invalid_response"),
        };
        parts::strip_cc_metadata(&mut out);
        let shape = match method {
            "GetTask" | "CancelTask" => Shape::Task,
            "SendMessage" | "SendStreamingMessage" | "SubscribeToTask" => Shape::Result,
            _ => Shape::Plain,
        };
        reply_side_fields(&mut out, shape, &self.st.policy, f)?;
        Ok(out)
    }

    /// A StreamResponse filtered: (value, whether nothing is left to send).
    fn filter_stream_response(
        &mut self,
        result: Value,
        f: &mut Findings,
        states: &mut Vec<Value>,
    ) -> Result<(Value, bool), &'static str> {
        let Value::Object(r) = result else {
            return Err("upstream_invalid_response");
        };
        if r.len() != 1 {
            return Err("upstream_invalid_response");
        }
        let Some((k, v)) = r.into_iter().next() else {
            return Err("upstream_invalid_response");
        };
        match k.as_str() {
            "task" => Ok((json!({"task": self.filter_task(v, f, states)?}), false)),
            "message" => Ok((json!({"message": self.filter_message(v, f)?}), false)),
            "statusUpdate" => {
                let mut o = keep(v, &["taskId", "contextId", "status", "metadata", "final"])?;
                if !o.get("taskId").is_some_and(Value::is_string) {
                    return Err("upstream_invalid_response");
                }
                self.map_ids(&mut o, "taskId")?;
                let task = o.get("taskId").and_then(Value::as_str).map(str::to_string);
                let status = o.remove("status").ok_or("upstream_invalid_response")?;
                let st = self.filter_status(status, task.as_deref(), f, states)?;
                o.insert("status".into(), st);
                Ok((json!({"statusUpdate": o}), false))
            }
            "artifactUpdate" => {
                let mut o = keep(
                    v,
                    &[
                        "taskId",
                        "contextId",
                        "artifact",
                        "append",
                        "lastChunk",
                        "metadata",
                    ],
                )?;
                if !o.get("taskId").is_some_and(Value::is_string) {
                    return Err("upstream_invalid_response");
                }
                self.map_ids(&mut o, "taskId")?;
                let append = o.get("append").and_then(Value::as_bool).unwrap_or(false);
                let last = self.whole_answer
                    || o.get("lastChunk").and_then(Value::as_bool).unwrap_or(false);
                let mut a = keep(
                    o.remove("artifact").ok_or("upstream_invalid_response")?,
                    &[
                        "artifactId",
                        "name",
                        "description",
                        "parts",
                        "metadata",
                        "extensions",
                    ],
                )?;
                let aid = a
                    .get("artifactId")
                    .and_then(Value::as_str)
                    .filter(|x| x.len() <= MAX_UPSTREAM_ID_BYTES)
                    .ok_or("upstream_invalid_response")?
                    .to_string();
                let parts_in = match a.remove("parts") {
                    Some(Value::Array(p)) if p.len() <= parts::MAX_PARTS => p,
                    _ => return Err("upstream_invalid_response"),
                };
                let task = o.get("taskId").and_then(Value::as_str).map(str::to_string);
                let ctx = o
                    .get("contextId")
                    .and_then(Value::as_str)
                    .map(str::to_string);
                let out = self.carries.chunk(
                    task.as_deref(),
                    ctx.as_deref(),
                    &aid,
                    &parts_in,
                    append,
                    last,
                    &self.st.policy,
                    f,
                )?;
                let empty = out.is_empty();
                a.insert("parts".into(), Value::Array(out));
                o.insert("artifact".into(), Value::Object(a));
                Ok((json!({"artifactUpdate": o}), empty))
            }
            _ => Err("upstream_invalid_response"),
        }
    }

    fn created_json(&self) -> Vec<Value> {
        self.created
            .iter()
            .map(|c| json!({"gateway_id": c.gateway_id, "upstream_id": c.upstream_id, "kind": c.kind}))
            .collect()
    }

    /// An upstream JSON-RPC error with a fixed message and no data (the upstream's text never reaches the caller).
    fn upstream_error(&self, id: &Value, e: &Value) -> Value {
        let code = e.get("code").and_then(Value::as_i64).unwrap_or(-32603);
        let code = if (-32099..=-32000).contains(&code)
            || matches!(code, -32700 | -32600 | -32601 | -32602 | -32603)
        {
            code
        } else {
            -32603
        };
        json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message_for(code)}})
    }

    /// Parses an upstream JSON-RPC envelope: (result or error).
    fn envelope(&self, text: &str) -> Result<Result<Value, Value>, &'static str> {
        if text.len() > MAX_UPSTREAM_BYTES {
            return Err("upstream_too_large");
        }
        let Some(Value::Object(mut o)) = json::parse_strict(text) else {
            return Err("upstream_invalid_response");
        };
        if o.get("jsonrpc").and_then(Value::as_str) != Some("2.0") {
            return Err("upstream_invalid_response");
        }
        if o.get("id")
            .is_some_and(|i| !i.is_null() && *i != self.upstream_rpc_id())
        {
            return Err("upstream_invalid_response");
        }
        match (o.remove("result"), o.remove("error")) {
            (Some(r), None) => Ok(Ok(r)),
            (None, Some(e)) if e.is_object() => Ok(Err(e)),
            _ => Err("upstream_invalid_response"),
        }
    }

    fn reply_refusal(
        &self,
        id: &Value,
        reason: &'static str,
        f: &Findings,
    ) -> (String, Vec<Value>) {
        let mut recs = vec![
            json!({"phase": REPLY, "key": self.key, "reason": reason, "outcome": "withheld",
                                   "chain_failed": null, "method": self.pending.as_ref().map(|p| p.method)}),
        ];
        recs.extend(f.records(&self.key, REPLY, None));
        (rpc_error(id, REFUSED, reason).to_string(), recs)
    }

    /// One upstream JSON answer for the forwarded request (see the module documentation).
    pub fn server(&mut self, msg: &str) -> String {
        if self.stage != Stage::Forwarded {
            return err("out_of_order");
        }
        let (id, method) = match &self.pending {
            Some(p) => (p.id.clone(), p.method),
            None => return err("out_of_order"),
        };
        // one JSON answer ends the request, a streaming method's included (nothing is held back from it)
        self.stage = Stage::Done;
        let mut f = Findings::default();
        let mut states = Vec::new();
        let undo = self.undo_point();
        self.whole_answer = true;
        let outcome = self.envelope(msg).and_then(|env| match env {
            Err(e) => Ok(self.upstream_error(&id, &e)),
            Ok(r) => self
                .filter_result(method, r, &mut f, &mut states)
                .map(|res| json!({"jsonrpc": "2.0", "id": id, "result": res})),
        });
        self.whole_answer = false;
        match outcome {
            Ok(v) => text_of(
                &json!({"ok": true, "message": text_of(&v, 0), "created": self.created_json(),
                            "states": states, "records": f.records(&self.key, REPLY, None)}),
                0,
            ),
            Err(reason) => {
                self.undo(undo);
                let (answer, recs) = self.reply_refusal(&id, reason, &f);
                json!({"ok": true, "message": answer, "created": self.created_json(), "states": [],
                       "records": recs})
                .to_string()
            }
        }
    }

    fn envelope_event(&self, id: &Value, result: Value) -> String {
        text_of(&json!({"jsonrpc": "2.0", "id": id, "result": result}), 0)
    }

    /// One SSE event's data of the forwarded stream (see the module documentation). `before` holds synthetic last
    /// chunks of held artifact text to send before `data` (a terminal status of their task).
    pub fn event(&mut self, data: &str) -> String {
        if self.stage != Stage::Forwarded
            || !self
                .pending
                .as_ref()
                .is_some_and(|p| matches!(p.method, "SendStreamingMessage" | "SubscribeToTask"))
        {
            return err("out_of_order");
        }
        let id = self
            .pending
            .as_ref()
            .map(|p| p.id.clone())
            .unwrap_or(Value::Null);
        let mut f = Findings::default();
        let mut states = Vec::new();
        let created_before = self.created.len();
        let undo = self.undo_point();
        let env = match self.envelope(data) {
            Ok(e) => e,
            Err(reason) => return self.event_refusal(&id, reason, &f, undo),
        };
        let r = match env {
            Err(e) => {
                let v = self.upstream_error(&id, &e);
                return json!({"ok": true, "action": "pass", "data": text_of(&v, 0), "before": [],
                              "created": [], "states": [], "records": []})
                .to_string();
            }
            Ok(r) => r,
        };
        let filtered = self
            .filter_stream_response(r, &mut f, &mut states)
            .and_then(|(mut v, empty)| {
                parts::strip_cc_metadata(&mut v);
                reply_side_fields(&mut v, Shape::Result, &self.st.policy, &mut f)?;
                Ok((v, empty))
            });
        match filtered {
            Ok((v, empty)) => {
                let policy = self.st.policy.clone();
                let terminal: Vec<String> = states
                    .iter()
                    .filter(|s| s["state"].as_str().is_some_and(is_terminal))
                    .filter_map(|s| s["task"].as_str().map(str::to_string))
                    .collect();
                let mut before = Vec::new();
                for t in &terminal {
                    for e in self.carries.flush(Some(t), &policy, &mut f) {
                        before.push(self.envelope_event(&id, e));
                    }
                }
                let created: Vec<Value> = self.created[created_before..]
                    .iter()
                    .map(|c| json!({"gateway_id": c.gateway_id, "upstream_id": c.upstream_id, "kind": c.kind}))
                    .collect();
                let data = if empty {
                    Value::Null
                } else {
                    Value::String(self.envelope_event(&id, v))
                };
                let answer = json!({"ok": true, "action": if empty { "drop" } else { "pass" }, "data": data,
                       "before": before, "created": created, "states": states,
                       "records": f.records(&self.key, REPLY, None)});
                text_of(&answer, 0)
            }
            Err(reason) => self.event_refusal(&id, reason, &f, undo),
        }
    }

    fn event_refusal(
        &mut self,
        id: &Value,
        reason: &'static str,
        f: &Findings,
        undo: Undo,
    ) -> String {
        self.undo(undo);
        let (answer, recs) = self.reply_refusal(id, reason, f);
        json!({"ok": true, "action": "pass", "data": answer, "before": [], "created": [], "states": [],
               "records": recs})
        .to_string()
    }

    /// The end of the stream: held artifact text as synthetic last chunks (`events`, SSE data texts).
    pub fn finish(&mut self) -> String {
        if !matches!(self.stage, Stage::Forwarded | Stage::Done) {
            return err("out_of_order");
        }
        self.stage = Stage::Done;
        let id = self
            .pending
            .as_ref()
            .map(|p| p.id.clone())
            .unwrap_or(Value::Null);
        let mut f = Findings::default();
        let policy = self.st.policy.clone();
        let events: Vec<String> = self
            .carries
            .flush(None, &policy, &mut f)
            .into_iter()
            .map(|e| self.envelope_event(&id, e))
            .collect();
        json!({"ok": true, "events": events, "records": f.records(&self.key, REPLY, None)})
            .to_string()
    }
}

/// The reason codes a refusal may carry from the access decision (anything else is `no_grant`): a fixed string,
/// never caller input.
fn intern_reason(r: &str) -> &'static str {
    const KNOWN: [&str; 10] = [
        "no_grant",
        "not_bound",
        "unknown_scope",
        "agent_pending",
        "agent_quarantined",
        "agent_disabled",
        "depth_exceeded",
        "delegation_cycle",
        "invalid_chain",
        "invalid_agent_state",
    ];
    KNOWN
        .iter()
        .find(|k| **k == r)
        .copied()
        .unwrap_or("no_grant")
}

/// A media type of `acceptedOutputModes`: `type/subtype` (parameters allowed), printable ASCII, at most 127 bytes.
fn media_type_ok(m: &str) -> bool {
    m.len() <= 127 && m.contains('/') && m.bytes().all(|b| (0x21..0x7f).contains(&b) || b == b' ')
}

/// `SendMessageConfiguration` members of the right types: `acceptedOutputModes` an array of at most 32 media types,
/// `historyLength` a non-negative integer, `returnImmediately` a boolean, `taskPushNotificationConfig` an object or
/// null (decided apart). Anything else is refused, since the gate never forwards what it did not read.
fn configuration_typed(c: &Map<String, Value>) -> bool {
    c.iter().all(|(k, v)| match k.as_str() {
        "acceptedOutputModes" => v.as_array().is_some_and(|a| {
            a.len() <= 32 && a.iter().all(|m| m.as_str().is_some_and(media_type_ok))
        }),
        "historyLength" => v.as_u64().is_some_and(|n| n <= 10_000),
        "returnImmediately" => v.is_boolean(),
        "taskPushNotificationConfig" => v.is_object() || v.is_null(),
        _ => false,
    })
}

fn prepare_list(p: &Map<String, Value>) -> Result<(), Refusal> {
    let bad = || Refusal::params("invalid_params");
    if !only(
        p,
        &[
            "tenant",
            "contextId",
            "status",
            "pageSize",
            "pageToken",
            "historyLength",
            "statusTimestampAfter",
            "includeArtifacts",
        ],
    ) {
        return Err(bad());
    }
    if let Some(s) = p.get("pageSize") {
        if !s.as_u64().is_some_and(|n| (1..=100).contains(&n)) {
            return Err(bad());
        }
    }
    for k in [
        "contextId",
        "status",
        "pageToken",
        "statusTimestampAfter",
        "tenant",
    ] {
        if p.get(k)
            .is_some_and(|v| !v.as_str().is_some_and(|s| s.len() <= 256))
        {
            return Err(bad());
        }
    }
    if let Some(t) = p.get("pageToken").and_then(Value::as_str) {
        if !t.is_empty() && t.parse::<usize>().is_err() {
            return Err(bad());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    pub(crate) fn state() -> Value {
        json!({"agent": "a2a_0123456789abcdef", "workspace": "ws_1", "chain": ["p_alice"],
               "access": {"allowed": true, "reason": "grant", "chain_failed": null, "depth": 1, "effective": null},
               "status": "approved", "approved": {"digest": "a".repeat(64), "extensions": []},
               "settings": {"on_secrets": null, "moderation": null, "allow_binary_parts": false, "file_url_hosts": []},
               "push_enabled": false})
    }

    #[test]
    fn a_send_without_task_mints_one_and_forwards() {
        let mut g = A2aGate::seeded(&state().to_string(), 1, TEST_IDS_TOKEN).unwrap();
        let req = json!({"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                         "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hi"}]}}});
        let a: Value =
            serde_json::from_str(&g.prepare(&req.to_string(), r#"{"A2A-Version":"1.0"}"#)).unwrap();
        assert_eq!(a["action"], "lookup");
        let task = a["new_task"].as_str().unwrap().to_string();
        let d: Value = serde_json::from_str(&g.decide("{}", "null")).unwrap();
        assert_eq!(d["action"], "forward", "{d}");
        let up = json!({"jsonrpc": "2.0", "id": UPSTREAM_RPC_ID, "result": {"task": {"id": "up-1", "contextId": "upc",
                        "status": {"state": "TASK_STATE_COMPLETED"}}}});
        let s: Value = serde_json::from_str(&g.server(&up.to_string())).unwrap();
        let m: Value = serde_json::from_str(s["message"].as_str().unwrap()).unwrap();
        assert_eq!(m["result"]["task"]["id"], json!(task));
        assert_eq!(s["created"][0]["upstream_id"], "up-1");
        assert_eq!(s["states"][0]["state"], "TASK_STATE_COMPLETED");
    }

    #[test]
    fn hostile_inputs_never_panic() {
        let mut g = A2aGate::seeded(&state().to_string(), 1, TEST_IDS_TOKEN).unwrap();
        for s in ["", "{", "[]", "null", "{\"jsonrpc\":\"2.0\"}"] {
            let _ = g.server(s);
            let _ = g.event(s);
            let _ = g.decide(s, s);
        }
        assert!(A2aGate::new("{}").is_err());
    }
}
