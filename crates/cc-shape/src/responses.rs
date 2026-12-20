//! OpenAI Responses (`/v1/responses`, C3 R4, RA1-RA9, RA36-RA38): the route table, every request text slot, the
//! never-text list, unknown-type detection, reply slots, tool events, the conversation key input, the moderation
//! notice and the turn test.
//!
//! Request slots, in document order (RA4): `instructions`; `input` (one slot at `["input"]` when a string, else item
//! by item in the order of the spec's table 3.1); `prompt.variables`; `metadata`. Modes: message content, tool
//! outputs and `instructions` are `compress`; everything else (tool inputs, provider records, reasoning, stored
//! values) is `scan_only` and never compressed (RA5). Empty strings are skipped. Object keys are walked in the map's
//! (sorted) order, so iteration is deterministic.
//!
//! Fail closed (RA7): an input item or content part of a type this module does not know, or a non-object item, is a
//! [`Refusal`] from [`try_slots`] (the host answers 400 `responses_item_unsupported`); it is never skipped silently.
//! The infallible [`slots`] skips such places and is meant to run only after [`try_slots`] accepted the body.
use crate::anthropic::SUBAGENT_TOOLS;
use crate::openai_chat::argument_slots;
use crate::path::{at, string_slots, PathPart};
use crate::{Mode, Slot, Source, ToolEvent};
use serde_json::{json, Map, Value};
use std::collections::HashMap;

// ── the route table (RA1) ────────────────────────────────────────────────────────────────────────────────────────

/// What a method and path mean for the Responses API (RA1).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Route {
    /// `POST /v1/responses`: counted, charged, request-scanned.
    Create,
    /// `POST /v1/responses/input_tokens`: scanned as the request it counts, never counted or charged.
    Count,
    /// `POST /v1/responses/compact`: scan the history and reply; charge provider usage.
    Compact,
    /// `GET /v1/responses/{id}`: reply guard only.
    Retrieve,
    /// `GET /v1/responses/{id}/input_items`: reply guard only.
    InputItems,
    /// `POST /v1/responses/{id}/cancel`: reply guard only.
    Cancel,
    /// `DELETE /v1/responses/{id}`: forwarded, attribution only.
    Delete,
    /// The Conversations API item paths (`/v1/conversations`, `/v1/conversations/{id}/items[/{item}]`, RA36).
    ConversationItems,
    /// Any other `/v1/responses*` path or method: refused, 400 `responses_path_unsupported`.
    Unsupported,
    /// Not a Responses path: not governed here.
    Other,
}

impl Route {
    /// `create`, `count`, `compact`, `retrieve`, `input_items`, `cancel`, `delete`, `conversation_items`, `unsupported` or `other`.
    pub fn as_str(self) -> &'static str {
        match self {
            Route::Create => "create",
            Route::Count => "count",
            Route::Compact => "compact",
            Route::Retrieve => "retrieve",
            Route::InputItems => "input_items",
            Route::Cancel => "cancel",
            Route::Delete => "delete",
            Route::ConversationItems => "conversation_items",
            Route::Unsupported => "unsupported",
            Route::Other => "other",
        }
    }
}

fn hex(b: u8) -> Option<u8> {
    char::from(b).to_digit(16).and_then(|d| u8::try_from(d).ok())
}

/// Python's `urllib.parse.unquote` (UTF-8, malformed sequences replaced).
fn unquote(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        let pair = if b[i] == b'%' && i + 2 < b.len() { hex(b[i + 1]).zip(hex(b[i + 2])) } else { None };
        match pair {
            Some((hi, lo)) => {
                out.push(hi * 16 + lo);
                i += 3;
            }
            None => {
                out.push(b[i]);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `_normal_path`: query and fragment dropped, percent-escapes decoded (repeatedly), backslashes as slashes, empty
/// and `.` segments dropped, `..` resolved, lower case, no trailing slash. Returns the segments.
fn normal_segments(path: &str) -> Vec<String> {
    let mut p = path.split('?').next().unwrap_or("").split('#').next().unwrap_or("").to_string();
    for _ in 0..4 {
        let q = unquote(&p);
        if q == p {
            break;
        }
        p = q;
    }
    let mut out: Vec<String> = Vec::new();
    for seg in p.replace('\\', "/").split('/') {
        let seg = seg.split(';').next().unwrap_or("").trim();
        match seg {
            "" | "." => {}
            ".." => {
                out.pop();
            }
            s => out.push(s.to_lowercase()),
        }
    }
    out
}

/// The route of a request (RA1). The path is normalised as the proxy's `_normal_path` does (case, encoding, dot
/// segments, trailing slash); anything before the first `v1` segment is a prefix and ignored.
pub fn route(method: &str, path: &str) -> Route {
    let segs = normal_segments(path);
    let Some(v1) = segs.iter().position(|s| s == "v1") else { return Route::Other };
    let rest: Vec<&str> = segs[v1 + 1..].iter().map(String::as_str).collect();
    let method = method.trim().to_ascii_uppercase();
    let is = |m: &str| method == m;
    match rest.as_slice() {
        ["responses"] if is("POST") => Route::Create,
        ["responses", "input_tokens"] if is("POST") => Route::Count,
        ["responses", "compact"] if is("POST") => Route::Compact,
        ["responses", "input_tokens" | "compact", ..] => Route::Unsupported,
        ["responses", _] if is("GET") => Route::Retrieve,
        ["responses", _] if is("DELETE") => Route::Delete,
        ["responses", _, "input_items"] if is("GET") => Route::InputItems,
        ["responses", _, "cancel"] if is("POST") => Route::Cancel,
        ["responses", ..] => Route::Unsupported,
        ["conversations"] if is("POST") => Route::ConversationItems,
        ["conversations", _, "items"] | ["conversations", _, "items", _] => Route::ConversationItems,
        _ => Route::Other,
    }
}

/// The stored-response route a path can be, when the method is not known (the embedded runtime sees the path only):
/// `GET`, then `POST`, then `DELETE` are tried; the first that is `retrieve`, `input_items`, `cancel` or `delete`
/// wins. `None`: not a stored-response path.
pub fn stored_route(path: &str) -> Option<Route> {
    ["GET", "POST", "DELETE"]
        .iter()
        .map(|m| route(m, path))
        .find(|r| matches!(r, Route::Retrieve | Route::InputItems | Route::Cancel | Route::Delete))
}

/// Whether the path is anywhere under `/v1/conversations` (the Conversations API; governed by Task 12, refused until
/// then in both placements whatever the method).
pub fn is_conversations_path(path: &str) -> bool {
    let segs = normal_segments(path);
    segs.iter().position(|s| s == "v1").is_some_and(|v1| segs.get(v1 + 1).is_some_and(|s| s == "conversations"))
}

/// A Conversations API path the proxy and the embedded runtime govern (Task 12, RA36).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ConversationPath {
    /// `/v1/conversations`: create (`POST`, optional `items`).
    Collection,
    /// `/v1/conversations/{id}`: retrieve, update (`metadata`), delete.
    Object,
    /// `/v1/conversations/{id}/items`: add items (`POST`) or list them (`GET`).
    Items,
    /// `/v1/conversations/{id}/items/{item}`: retrieve or delete one item.
    Item,
}

/// The governed Conversations path a request path is, else `None` (an unknown subpath under `/v1/conversations` is
/// refused 400 `responses_path_unsupported`, see [`is_conversations_path`]).
pub fn conversation_path(path: &str) -> Option<ConversationPath> {
    let segs = normal_segments(path);
    let v1 = segs.iter().position(|s| s == "v1")?;
    let rest: Vec<&str> = segs[v1 + 1..].iter().map(String::as_str).collect();
    match rest.as_slice() {
        ["conversations"] => Some(ConversationPath::Collection),
        ["conversations", _] => Some(ConversationPath::Object),
        ["conversations", _, "items"] => Some(ConversationPath::Items),
        ["conversations", _, "items", _] => Some(ConversationPath::Item),
        _ => None,
    }
}

/// The body the request walkers read for a Conversations write: its `items` as the `input` of a Responses request
/// (same slots, same guard, vault and moderation), nothing else. `None` when there is no `items`; an `items` that is
/// not a list is `Err` (invalid body). Write the walked `input` back with [`conversation_items_back`].
pub fn conversation_view(body: &Value) -> Result<Option<Value>, Refusal> {
    match body.get("items") {
        None | Some(Value::Null) => Ok(None),
        Some(items @ Value::Array(_)) => Ok(Some(json!({ "input": items.clone() }))),
        Some(_) => Err(Refusal::InvalidBody),
    }
}

/// The keys of a Responses body's (or a Conversations view's) top-level `metadata` object, in order (Task 13
/// follow-up: a key is text the provider stores, so the host's secret guard reads each one; a key cannot be masked in
/// place, so one the guard would change refuses the request, `METADATA_KEY_REFUSED`).
pub fn metadata_keys(body: &Value) -> Vec<String> {
    body.get("metadata").and_then(Value::as_object).map_or_else(Vec::new, |m| m.keys().filter(|k| !k.is_empty()).cloned().collect())
}

/// The 400 code for a `metadata` key the secret guard would change (a secret in block mode, PII under redaction).
pub const METADATA_KEY_REFUSED: &str = "responses_metadata_key_refused";

/// The fields each Conversations write takes (the OpenAI Conversations API): create `items` and `metadata`, add
/// items `items`, update `metadata`; a single item takes no body.
pub fn conversation_fields(kind: ConversationPath) -> &'static [&'static str] {
    match kind {
        ConversationPath::Collection => &["items", "metadata"],
        ConversationPath::Items => &["items"],
        ConversationPath::Object => &["metadata"],
        ConversationPath::Item => &[],
    }
}

/// The view the request walkers read for a Conversations write of `kind` (Task 13, fail closed): every string
/// position of the body is a slot or refused. A top-level field the write does not take is refused 400
/// `responses_item_unsupported` (its sanitised name as the type); `items` must be a list (walked as the `input` of a
/// Responses request, every row in mode S), `metadata` an object of strings (its values scan-only slots, as on a
/// Responses create; a key is refused unless it is a plain identifier, so no text hides in a key), else
/// `invalid_body`. `None` when the body has neither. Write the walked view back with [`conversation_items_back`].
pub fn conversation_write_view(kind: ConversationPath, body: &Value) -> Result<Option<Value>, Refusal> {
    let Some(o) = body.as_object() else { return Err(Refusal::InvalidBody) };
    let allowed = conversation_fields(kind);
    if let Some(k) = o.keys().find(|k| !allowed.contains(&k.as_str())) {
        return Err(Refusal::UnknownItem { kind: sanitise(k) });
    }
    let mut view = Map::new();
    match o.get("items") {
        None | Some(Value::Null) => {}
        Some(items @ Value::Array(_)) => {
            view.insert("input".into(), items.clone());
        }
        Some(_) => return Err(Refusal::InvalidBody),
    }
    match o.get("metadata") {
        None | Some(Value::Null) => {}
        Some(Value::Object(m)) => {
            let key_ok = |k: &str| !k.is_empty() && k.len() <= 64 && k.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'));
            if !m.iter().all(|(k, v)| key_ok(k) && v.is_string()) {
                return Err(Refusal::InvalidBody);
            }
            view.insert("metadata".into(), Value::Object(m.clone()));
        }
        Some(_) => return Err(Refusal::InvalidBody),
    }
    if view.is_empty() {
        return Ok(None);
    }
    view.entry("input").or_insert_with(|| json!([]));
    Ok(Some(Value::Object(view)))
}

/// Puts the (possibly rewritten) `input` of a [`conversation_view`] / [`conversation_write_view`] back as the body's
/// `items`, and its `metadata` back as the body's `metadata` (each only where the body had it).
pub fn conversation_items_back(body: &mut Value, view: &Value) {
    let Some(o) = body.as_object_mut() else { return };
    if o.get("items").is_some_and(Value::is_array) {
        if let Some(input) = view.get("input") {
            o.insert("items".into(), input.clone());
        }
    }
    if o.get("metadata").is_some_and(Value::is_object) {
        if let Some(m) = view.get("metadata") {
            o.insert("metadata".into(), m.clone());
        }
    }
}

// ── refusals, unknown fields, the never-text list ────────────────────────────────────────────────────────────────

/// Why a Responses request is refused before forwarding (RA7).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Refusal {
    /// An input item or content part of a type not in the slot table (`kind` is sanitised: `[a-z0-9_.]{1,64}`,
    /// else `other`): 400 `responses_item_unsupported`.
    UnknownItem {
        /// The unknown type's name.
        kind: String,
    },
    /// The body is not an object, or `input` is neither a string nor a list: 400 `invalid_body`.
    InvalidBody,
}

impl Refusal {
    /// The error code the host answers: `responses_item_unsupported` or `invalid_body`.
    pub fn code(&self) -> &'static str {
        match self {
            Refusal::UnknownItem { .. } => "responses_item_unsupported",
            Refusal::InvalidBody => "invalid_body",
        }
    }
}

/// A type name as it may be shown: `[a-z0-9_.]{1,64}`, else `other`.
fn sanitise(name: &str) -> String {
    let ok = !name.is_empty() && name.len() <= 64 && name.bytes().all(|b| matches!(b, b'a'..=b'z' | b'0'..=b'9' | b'_' | b'.'));
    if ok {
        name.to_string()
    } else {
        "other".to_string()
    }
}

/// The top-level fields of a Responses request this module knows: the four it reads (`instructions`, `input`,
/// `prompt`, `metadata`) and the configuration fields of the slot table.
pub const KNOWN_FIELDS: &[&str] = &[
    "background",
    "context_management",
    "conversation",
    "include",
    "input",
    "instructions",
    "max_output_tokens",
    "max_tool_calls",
    "metadata",
    "model",
    "parallel_tool_calls",
    "previous_response_id",
    "prompt",
    "prompt_cache_key",
    "prompt_cache_retention",
    "reasoning",
    "safety_identifier",
    "service_tier",
    "store",
    "stream",
    "stream_options",
    "temperature",
    "text",
    "tool_choice",
    "tools",
    "top_logprobs",
    "top_p",
    "truncation",
    "user",
];

/// The names of the top-level fields not in [`KNOWN_FIELDS`], sanitised, sorted, without repeats, at most 16 (RA7:
/// forwarded unchanged, recorded as the fact `responses_unknown_fields`).
pub fn unknown_fields(body: &Value) -> Vec<String> {
    let mut names: Vec<String> = body
        .as_object()
        .into_iter()
        .flat_map(|o| o.keys())
        .filter(|k| !KNOWN_FIELDS.contains(&k.as_str()))
        .map(|k| sanitise(k))
        .collect();
    names.sort();
    names.dedup();
    names.truncate(16);
    names
}

// ── request facts and the workspace policy (RA10, RA12, RA14, RA15, RA17) ────────────────────────────────────────

/// What a Responses create or count request says about state the provider holds, content-free (RA10, RA14): booleans
/// and counts only, never an id, a prompt or a name.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RequestFacts {
    /// `previous_response_id` is present (any value but null).
    pub previous_response: bool,
    /// `conversation` is present (any value but null).
    pub conversation: bool,
    /// `input` items of type `item_reference`.
    pub item_references: u64,
    /// `prompt` names a stored template (`prompt.id` is present).
    pub stored_prompt: bool,
    /// The provider will store the response: `store` is anything but `false` (absent means stored).
    pub response_stored: bool,
    /// `background` is anything but `false` or null.
    pub background: bool,
    /// Top-level fields this module does not know ([`unknown_fields`]).
    pub unknown_fields: u64,
}

impl RequestFacts {
    /// The request relies on items the provider holds (RA10): a chained response, a conversation, an item reference
    /// or a stored prompt. The fact `request.server_history` and the step detail `history: "server_held"`.
    pub fn server_history(&self) -> bool {
        self.previous_response || self.conversation || self.item_references > 0 || self.stored_prompt
    }
}

/// The facts of a request body (a body that is not an object has none: all false / zero, stored).
pub fn request_facts(body: &Value) -> RequestFacts {
    let present = |k: &str| body.get(k).is_some_and(|v| !v.is_null());
    RequestFacts {
        previous_response: present("previous_response_id"),
        conversation: present("conversation"),
        item_references: items_of(body).iter().filter(|it| it.get("type").and_then(Value::as_str) == Some("item_reference")).count() as u64,
        stored_prompt: body.get("prompt").and_then(|p| p.get("id")).is_some_and(|v| !v.is_null()),
        response_stored: body.get("store") != Some(&Value::Bool(false)),
        background: present("background") && body.get("background") != Some(&Value::Bool(false)),
        unknown_fields: unknown_fields(body).len() as u64,
    }
}

/// The workspace's `responses` policy (RA12, RA15): both switches default to allow.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Policy {
    /// `server_history: refuse`.
    pub refuse_server_history: bool,
    /// `store: no_store`.
    pub no_store: bool,
}

impl Policy {
    /// Reads `{"server_history"?: "allow" | "refuse", "store"?: "allow" | "no_store"}` (a `v` key is ignored). Any
    /// other key or value is `None`: a host fails closed on it.
    pub fn from_value(v: &Value) -> Option<Policy> {
        let o = v.as_object()?;
        let mut p = Policy::default();
        for (k, x) in o {
            match (k.as_str(), x.as_str()) {
                ("v", _) => {}
                ("server_history", Some("allow")) | ("store", Some("allow")) => {}
                ("server_history", Some("refuse")) => p.refuse_server_history = true,
                ("store", Some("no_store")) => p.no_store = true,
                _ => return None,
            }
        }
        Some(p)
    }
}

/// What the policy decides for one request (see [`check`]).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Verdict {
    /// The request's facts (of the body as received).
    pub facts: RequestFacts,
    /// The error code of a refusal (always HTTP 400), else `None`.
    pub refuse: Option<&'static str>,
    /// `no_store` and the body has no `store`: the host adds `"store": false` (recorded `forced_off`).
    pub force_store_off: bool,
}

/// The 400 code for `background: true` (RA17).
pub const BACKGROUND_REFUSED: &str = "responses_background_unsupported";
/// The 400 code for server-held history under `server_history: refuse` (RA12).
pub const HISTORY_REFUSED: &str = "responses_server_history_refused";
/// The 400 code for `store: true` under `store: no_store` (RA15).
pub const STORE_REFUSED: &str = "responses_store_refused";

/// Decides a create (`count` false) or count (`/input_tokens`, `count` true) request against the policy, in this
/// order: `background` (every policy, create only: RA17), server-held history (RA12), then `store` (RA15, create
/// only: a count has no `store`). Under `no_store` anything but an absent, null or `false` `store` is refused.
pub fn check(body: &Value, policy: &Policy, count: bool) -> Verdict {
    let facts = request_facts(body);
    let store = body.get("store");
    let store_absent = store.is_none_or(Value::is_null);
    let refuse = if !count && facts.background {
        Some(BACKGROUND_REFUSED)
    } else if policy.refuse_server_history && facts.server_history() {
        Some(HISTORY_REFUSED)
    } else if !count && policy.no_store && !store_absent && store != Some(&Value::Bool(false)) {
        Some(STORE_REFUSED)
    } else {
        None
    };
    Verdict { facts, refuse, force_store_off: refuse.is_none() && !count && policy.no_store && store_absent }
}

/// The edit `force_store_off` asks for: sets `"store": false` on the body.
pub fn force_store_off(body: &mut Value) {
    if let Some(o) = body.as_object_mut() {
        o.insert("store".into(), Value::Bool(false));
    }
}

/// Places in a Responses request that are never text (spec table 3.1, mode N): never read as a slot. The RM3
/// property test checks that every string position of a generated body is a slot or matches one of these. A `[]` is
/// any array index, `*` any object key, every other step an object key; a listed place covers everything below it.
pub const NEVER_TEXT: &[&str] = &[
    "input[].type",
    "input[].role",
    "input[].id",
    "input[].status",
    "input[].call_id",
    "input[].name",
    "input[].container_id",
    "input[].server_label",
    "input[].approval_request_id",
    "input[].encrypted_content",
    "input[].created_by",
    "input[].content[].type",
    "input[].content[].image_url",
    "input[].content[].file_id",
    "input[].content[].file_data",
    "input[].content[].file_url",
    "input[].content[].filename",
    "input[].content[].detail",
    "input[].content[].input_audio",
    "input[].content[].annotations",
    "input[].content[].logprobs",
    "input[].summary[].type",
    "input[].output[].type",
    "input[].output[].image_url",
    "input[].output[].file_id",
    "input[].output[].file_data",
    "input[].output[].file_url",
    "input[].output[].filename",
    "input[].output[].detail",
    "input[].output[].outcome",
    "input[].output.type",
    "input[].output.image_url",
    "input[].output.file_id",
    "input[].action.type",
    "input[].action.sources",
    "input[].action.url",
    "input[].action.x",
    "input[].action.y",
    "input[].action.keys",
    "input[].action.button",
    "input[].action.path",
    "input[].action.timeout_ms",
    "input[].action.working_directory",
    "input[].action.user",
    "input[].results[].file_id",
    "input[].results[].filename",
    "input[].results[].score",
    "input[].results[].attributes",
    "input[].outputs[].type",
    "input[].outputs[].url",
    "input[].pending_safety_checks[].id",
    "input[].pending_safety_checks[].code",
    "input[].acknowledged_safety_checks[].id",
    "input[].acknowledged_safety_checks[].code",
    "input[].tools[].name",
    "input[].tools[].input_schema",
    "input[].tools[].annotations",
    "input[].operation.type",
    "input[].operation.path",
    "input[].result",
    "input[].approve",
    "input[].item_reference.id",
    "input[].reasoning",
    "prompt.id",
    "prompt.version",
    "prompt.variables.*.type",
    "prompt.variables.*.image_url",
    "prompt.variables.*.file_id",
    "prompt.variables.*.file_data",
    "prompt.variables.*.file_url",
    "prompt.variables.*.filename",
    "prompt.variables.*.detail",
];

/// Whether a top-level field is configuration (never text): known, and not one of the four the walker reads.
pub fn is_configuration_field(name: &str) -> bool {
    KNOWN_FIELDS.contains(&name) && !matches!(name, "instructions" | "input" | "prompt" | "metadata")
}

// ── request slots ────────────────────────────────────────────────────────────────────────────────────────────────

/// A slot and whether request moderation reads it (the "Moderation piece" column).
struct Entry {
    slot: Slot,
    moderated: bool,
}

struct Walk {
    out: Vec<Entry>,
    refusal: Option<Refusal>,
    /// Unknown item types met, with whether they were forwarded (the request host records them once, `try_slots`).
    unknown: Vec<(String, bool)>,
}

impl Walk {
    fn new() -> Walk {
        Walk { out: Vec::new(), refusal: None, unknown: Vec::new() }
    }
}

fn nonempty(v: Option<&Value>) -> bool {
    v.and_then(Value::as_str).is_some_and(|s| !s.is_empty())
}

fn join(base: &[PathPart], more: &[PathPart]) -> Vec<PathPart> {
    let mut p = base.to_vec();
    p.extend_from_slice(more);
    p
}

fn key(k: &'static str) -> PathPart {
    PathPart::Key(k)
}

/// Who and how a group of slots is read: used to keep the walker's calls short.
#[derive(Clone, Copy)]
struct Kind<'a> {
    role: &'a str,
    source: Source,
    typed: bool,
    tool_input: bool,
    mode: Mode,
    moderated: bool,
}

impl Walk {
    fn refuse(&mut self, kind: &str) {
        if self.refusal.is_none() {
            self.refusal = Some(Refusal::UnknownItem { kind: sanitise(kind) });
        }
    }

    fn push(&mut self, path: Vec<PathPart>, k: Kind<'_>) {
        let slot = Slot { path, inner: None, role: k.role.to_string(), source: k.source, typed: k.typed, tool_input: k.tool_input, mode: k.mode };
        self.out.push(Entry { slot, moderated: k.moderated });
    }

    /// The string `field` of `v` (skipped when missing or empty), at `base` + `field`.
    fn text_at(&mut self, v: &Value, field: &'static str, base: &[PathPart], k: Kind<'_>) {
        if nonempty(v.get(field)) {
            self.push(join(base, &[key(field)]), k);
        }
    }

    /// The non-empty strings of the list `field` of `v`.
    fn strings_in_list(&mut self, v: &Value, field: &'static str, base: &[PathPart], k: Kind<'_>) {
        for (j, q) in v.get(field).and_then(Value::as_array).into_iter().flatten().enumerate() {
            if q.as_str().is_some_and(|t| !t.is_empty()) {
                self.push(join(base, &[key(field), PathPart::Index(j)]), k);
            }
        }
    }

    /// The string values of a JSON arguments string at `path` (opaque when it does not parse).
    fn arguments(&mut self, text: &str, path: Vec<PathPart>, role: &str, moderated: bool) {
        let mut tmp = Vec::new();
        argument_slots(text, &path, role, &mut tmp);
        self.out.extend(tmp.into_iter().map(|slot| Entry { slot, moderated }));
    }

    fn arguments_of(&mut self, item: &Value, base: &[PathPart], role: &str, moderated: bool) {
        if let Some(a) = item.get("arguments").and_then(Value::as_str) {
            self.arguments(a, join(base, &[key("arguments")]), role, moderated);
        }
    }

    /// Every string anywhere below `v` (a field whose shape the API has changed before: a string or an object).
    fn all_strings(&mut self, root: &Value, v: &Value, base: Vec<PathPart>, k: Kind<'_>) {
        match v {
            Value::String(s) if !s.is_empty() => self.push(base, k),
            Value::Object(_) | Value::Array(_) => {
                let mut paths = Vec::new();
                string_slots(v, &base, &mut paths);
                for p in paths {
                    if at(root, &p).and_then(Value::as_str).is_some_and(|s| !s.is_empty()) {
                        self.push(p, k);
                    }
                }
            }
            _ => {}
        }
    }

    /// Text parts of a content list: `input_text` / `output_text` (`text`), `refusal` (`refusal`, when allowed);
    /// images, audio and files are never text; any other type is refused.
    fn parts(&mut self, parts: &[Value], base: &[PathPart], k: Kind<'_>, allow_refusal: bool) {
        for (j, part) in parts.iter().enumerate() {
            let at_part = join(base, &[PathPart::Index(j)]);
            match part.get("type").and_then(Value::as_str) {
                Some("input_text" | "output_text") => self.text_at(part, "text", &at_part, k),
                Some("refusal") if allow_refusal => self.text_at(part, "refusal", &at_part, k),
                Some("input_image" | "input_audio" | "input_file") => {}
                Some(other) => self.refuse(other),
                None => self.refuse("other"),
            }
        }
    }

    /// A field that is a string or a list of parts (`content`, `output`).
    fn text_or_parts(&mut self, item: &Value, field: &'static str, base: &[PathPart], k: Kind<'_>, allow_refusal: bool) {
        let path = join(base, &[key(field)]);
        match item.get(field) {
            Some(Value::String(s)) if !s.is_empty() => self.push(path, k),
            Some(Value::Array(parts)) => self.parts(parts, &path, k, allow_refusal),
            None | Some(Value::Null | Value::String(_)) => {}
            Some(_) => self.refuse("other"),
        }
    }

    fn safety_messages(&mut self, item: &Value, field: &'static str, base: &[PathPart], k: Kind<'_>) {
        for (j, c) in item.get(field).and_then(Value::as_array).into_iter().flatten().enumerate() {
            self.text_at(c, "message", &join(base, &[key(field), PathPart::Index(j)]), k);
        }
    }

    fn item(&mut self, root: &Value, item: &Value, b: &[PathPart], agents: &HashMap<&str, bool>, all_scan: bool) {
        if !item.is_object() {
            self.refuse("other");
            return;
        }
        let kind = match item.get("type") {
            None => "message",
            Some(Value::String(s)) => s.as_str(),
            Some(_) => {
                self.refuse("other");
                return;
            }
        };
        let compress = if all_scan { Mode::ScanOnly } else { Mode::Compress };
        // the guard's source for a tool output: an agent when the call it answers is a `Task` / `Agent` call
        let out_source = {
            let id = item.get("call_id").and_then(Value::as_str).unwrap_or("");
            if agents.get(id).copied().unwrap_or(false) {
                Source::Agent
            } else {
                Source::Tool
            }
        };
        // a model-written tool input (scanned, moderated as tool input)
        let input = Kind { role: "assistant", source: Source::LlmCall, typed: false, tool_input: true, mode: Mode::ScanOnly, moderated: true };
        // a model-written record (scanned, not moderated)
        let record = Kind { tool_input: false, moderated: false, ..input };
        // a client-executed tool's output (compressed, moderated as tool output)
        let output = Kind { role: "tool", source: Source::Tool, typed: false, tool_input: false, mode: compress, moderated: true };
        // text fetched or executed elsewhere (scanned, moderated as tool output)
        let fetched = Kind { mode: Mode::ScanOnly, ..output };
        match kind {
            "message" => {
                let role = item.get("role").and_then(Value::as_str).unwrap_or("");
                let source = match role {
                    "system" | "developer" => Source::System,
                    "user" | "assistant" => Source::LlmCall,
                    _ => Source::Tool,
                };
                let k = Kind { role, source, typed: role == "user", tool_input: false, mode: compress, moderated: role == "user" };
                self.text_or_parts(item, "content", b, k, true);
            }
            "additional_tools" => {
                // Tool definitions are instructions, never conversation prose to compress. Scan every
                // string in the definitions, including schema descriptions and examples, preserving order.
                if item.get("role").and_then(Value::as_str) != Some("developer")
                    || !item.get("tools").is_some_and(|v| v.as_array().is_some_and(|a| a.iter().all(Value::is_object)))
                {
                    self.refuse("additional_tools");
                } else if let Some(tools) = item.get("tools") {
                    let k = Kind { role: "developer", source: Source::System, mode: Mode::ScanOnly, ..record };
                    self.all_strings(root, tools, join(b, &[key("tools")]), k);
                }
            }
            t if COMPACTION_ITEMS.contains(&t) => {
                // Provider-authored opaque state, like reasoning.encrypted_content. Never inspect or rewrite.
                if !is_compaction_item(item) {
                    self.refuse("compaction");
                }
            }
            "compaction_trigger" => {
                // This is a control marker, not a text container. Refuse fields outside
                // the published schema rather than silently forwarding hidden content.
                if item.as_object().is_some_and(|o| o.keys().any(|k| !matches!(k.as_str(), "type" | "id")))
                    || item.get("id").is_some_and(|v| !v.is_null() && !v.is_string())
                {
                    self.refuse("compaction_trigger");
                }
            }
            "configuration_update" => {
                // Codex 0.167+: a control item that changes request settings mid-conversation (observed shape:
                // `{"type": "configuration_update", "reasoning": {"effort": "high"}}`). Not conversation text: no
                // slot, forwarded unchanged. Only the published shape is accepted; any other field, or a value that
                // is not a short setting token, is refused so no text can ride along unscanned.
                if !is_configuration_update(item) {
                    self.refuse("configuration_update");
                }
            }
            "function_call" => self.arguments_of(item, b, "assistant", true),
            "function_call_output" | "custom_tool_call_output" => {
                self.text_or_parts(item, "output", b, Kind { source: out_source, ..output }, false);
            }
            "custom_tool_call" => self.text_at(item, "input", b, input),
            "reasoning" => {
                for field in ["summary", "content"] {
                    for (j, p) in item.get(field).and_then(Value::as_array).into_iter().flatten().enumerate() {
                        self.text_at(p, "text", &join(b, &[key(field), PathPart::Index(j)]), record);
                    }
                }
            }
            "web_search_call" => {
                if let Some(a) = item.get("action") {
                    let ab = join(b, &[key("action")]);
                    let k = Kind { moderated: false, ..input };
                    self.text_at(a, "query", &ab, k);
                    self.text_at(a, "pattern", &ab, k); // find_in_page: the model's own search string
                    self.strings_in_list(a, "queries", &ab, k);
                }
            }
            "file_search_call" => {
                self.strings_in_list(item, "queries", b, Kind { moderated: false, ..input });
                for (j, r) in item.get("results").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    let k = Kind { source: Source::Rag, ..fetched };
                    self.text_at(r, "text", &join(b, &[key("results"), PathPart::Index(j)]), k);
                }
            }
            "code_interpreter_call" => {
                self.text_at(item, "code", b, input);
                for (j, o) in item.get("outputs").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    if o.get("type").and_then(Value::as_str) == Some("logs") {
                        self.text_at(o, "logs", &join(b, &[key("outputs"), PathPart::Index(j)]), fetched);
                    }
                }
            }
            "computer_call" => {
                if let Some(a) = item.get("action") {
                    self.text_at(a, "text", &join(b, &[key("action")]), input);
                }
                self.safety_messages(item, "pending_safety_checks", b, input);
            }
            "computer_call_output" => {
                // the screenshot is an image; only the acknowledged safety checks carry text
                self.safety_messages(item, "acknowledged_safety_checks", b, record);
            }
            "local_shell_call" | "shell_call" => {
                if let Some(a) = item.get("action") {
                    let ab = join(b, &[key("action")]);
                    let list = if kind == "shell_call" { "commands" } else { "command" };
                    self.strings_in_list(a, list, &ab, input);
                    if let Some(env) = a.get("env").filter(|e| e.is_object()) {
                        self.all_strings(root, env, join(&ab, &[key("env")]), input);
                    }
                }
            }
            "apply_patch_call" => {
                if let Some(op) = item.get("operation") {
                    self.text_at(op, "diff", &join(b, &[key("operation")]), input);
                }
            }
            "local_shell_call_output" | "apply_patch_call_output" => self.text_or_parts(item, "output", b, output, false),
            "shell_call_output" => {
                for (j, o) in item.get("output").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    let ob = join(b, &[key("output"), PathPart::Index(j)]);
                    for field in ["stdout", "stderr"] {
                        self.text_at(o, field, &ob, output);
                    }
                }
                if let Some(Value::String(_)) = item.get("output") {
                    self.text_at(item, "output", b, output);
                }
            }
            "mcp_list_tools" => {
                for (j, t) in item.get("tools").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    let k = Kind { source: Source::Mcp, ..fetched };
                    self.text_at(t, "description", &join(b, &[key("tools"), PathPart::Index(j)]), k);
                }
                // the server's own error text (an injection source like its descriptions)
                self.text_at(item, "error", b, Kind { source: Source::Mcp, ..fetched });
            }
            "mcp_call" => {
                self.arguments_of(item, b, "assistant", true);
                for field in ["output", "error"] {
                    if let Some(v) = item.get(field) {
                        self.all_strings(root, v, join(b, &[key(field)]), Kind { source: Source::Mcp, ..fetched });
                    }
                }
            }
            "mcp_approval_request" => self.arguments_of(item, b, "assistant", true),
            "mcp_approval_response" => {
                let k = Kind { role: "user", typed: true, tool_input: false, ..input };
                self.text_at(item, "reason", b, k);
            }
            "image_generation_call" => self.text_at(item, "revised_prompt", b, record),
            "item_reference" => {}
            other => self.unknown_item(root, item, b, other),
        }
    }

    /// An item of a type this module does not know: refused, unless the policy in force is `scan_and_forward` and
    /// the item is not tool-like or oversized (`unknown_items::blocker`); then every string in it is a scan-only
    /// slot read as tool-result text (scanned, moderated, never compressed) and the item is otherwise forwarded as is.
    fn unknown_item(&mut self, root: &Value, item: &Value, b: &[PathPart], kind: &str) {
        if crate::unknown_items::forwardable(item) {
            let k = Kind { role: "tool", source: Source::Tool, typed: false, tool_input: false, mode: Mode::ScanOnly, moderated: true };
            self.all_strings(root, item, b.to_vec(), k);
            self.unknown.push((kind.to_string(), true));
        } else {
            self.refuse(kind);
            self.unknown.push((kind.to_string(), false));
        }
    }

    fn items(&mut self, root: &Value, items: &[Value], base: &[PathPart], all_scan: bool) {
        // the first call with an id classifies it (a `Task` / `Agent` call), as on chat
        let mut agents: HashMap<&str, bool> = HashMap::new();
        for it in items {
            if matches!(it.get("type").and_then(Value::as_str), Some("function_call" | "custom_tool_call")) {
                if let Some(id) = it.get("call_id").and_then(Value::as_str).filter(|i| !i.is_empty()) {
                    let name = it.get("name").and_then(Value::as_str);
                    agents.entry(id).or_insert(name.is_some_and(|n| SUBAGENT_TOOLS.contains(&n)));
                }
            }
        }
        for (i, it) in items.iter().enumerate() {
            // a compaction trigger is last, apart from trailing configuration updates (control items, no content)
            if it.get("type").and_then(Value::as_str) == Some("compaction_trigger") && !items[i + 1..].iter().all(is_control_item) {
                self.refuse("compaction_trigger");
            }
            self.item(root, it, &join(base, &[PathPart::Index(i)]), &agents, all_scan);
        }
    }
}

/// The setting tokens a `configuration_update` item may carry: `reasoning.{effort, summary, generate_summary}`, each a
/// short `[a-z0-9_-]` token or null. Anything else (another key, a nested value, free text) is not this shape.
fn is_configuration_update(item: &Value) -> bool {
    let token = |v: &Value| match v {
        Value::Null => true,
        Value::String(s) => !s.is_empty() && s.len() <= 32 && s.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'-')),
        _ => false,
    };
    let Some(o) = item.as_object() else { return false };
    let settings_ok = |r: &Value| {
        r.as_object().is_some_and(|r| r.iter().all(|(k, v)| matches!(k.as_str(), "effort" | "summary" | "generate_summary") && token(v)))
    };
    o.iter().all(|(k, v)| match k.as_str() {
        "type" => v.as_str() == Some("configuration_update"),
        "reasoning" => settings_ok(v),
        _ => false,
    }) && o.contains_key("reasoning")
}

/// The provider-authored compaction item types: `compaction`, its `compaction_summary` alias and Codex 0.167's
/// `context_compaction` (all read by Codex's remote compaction v2 as "the compaction output item").
pub const COMPACTION_ITEMS: &[&str] = &["compaction", "compaction_summary", "context_compaction"];

/// A compaction item: one of `COMPACTION_ITEMS` carrying a string `encrypted_content` (opaque, never read). One
/// without it is not this shape (refused in a request, withheld in a reply).
pub fn is_compaction_item(item: &Value) -> bool {
    item.get("type").and_then(Value::as_str).is_some_and(|t| COMPACTION_ITEMS.contains(&t))
        && item.get("encrypted_content").is_some_and(Value::is_string)
}

/// The opening copy of a compaction item in a stream (`response.output_item.added`): one of `COMPACTION_ITEMS` whose
/// `encrypted_content` is a string, null or not there yet (the provider sends it in `output_item.done`). Opaque, no
/// slot; the item's later copies must still be `is_compaction_item`.
pub fn is_compaction_skeleton(item: &Value) -> bool {
    item.get("type").and_then(Value::as_str).is_some_and(|t| COMPACTION_ITEMS.contains(&t))
        && item.get("encrypted_content").is_none_or(|v| v.is_null() || v.is_string())
}

/// A control item that carries no conversation (a well-formed `configuration_update`): skipped where the walkers ask
/// "what is the last real item" (the turn test, the compaction-trigger position).
fn is_control_item(item: &Value) -> bool {
    item.get("type").and_then(Value::as_str) == Some("configuration_update")
}

fn walk(body: &Value) -> Walk {
    let mut w = Walk::new();
    let Some(obj) = body.as_object() else {
        w.refusal = Some(Refusal::InvalidBody);
        return w;
    };
    let typed = Kind { role: "user", source: Source::LlmCall, typed: true, tool_input: false, mode: Mode::ScanOnly, moderated: true };
    if nonempty(obj.get("instructions")) {
        let k = Kind { role: "system", source: Source::System, typed: false, tool_input: false, mode: Mode::Compress, moderated: false };
        w.push(vec![key("instructions")], k);
    }
    match obj.get("input") {
        Some(Value::String(s)) if !s.is_empty() => w.push(vec![key("input")], Kind { mode: Mode::Compress, ..typed }),
        Some(Value::Array(items)) => w.items(body, items, &[key("input")], false),
        None | Some(Value::Null | Value::String(_)) => {}
        Some(_) => w.refusal = Some(Refusal::InvalidBody),
    }
    if let Some(vars) = obj.get("prompt").and_then(|p| p.get("variables")).and_then(Value::as_object) {
        for (k, v) in vars {
            let base = vec![key("prompt"), key("variables"), PathPart::Owned(k.clone())];
            match v {
                Value::String(s) if !s.is_empty() => w.push(base, typed),
                Value::Object(_) if v.get("type").and_then(Value::as_str) == Some("input_text") => w.text_at(v, "text", &base, typed),
                _ => {}
            }
        }
    }
    if let Some(meta) = obj.get("metadata").and_then(Value::as_object) {
        for (k, v) in meta {
            if v.as_str().is_some_and(|s| !s.is_empty()) {
                let kind = Kind { role: "", source: Source::LlmCall, typed: false, tool_input: false, mode: Mode::ScanOnly, moderated: false };
                w.push(vec![key("metadata"), PathPart::Owned(k.clone())], kind);
            }
        }
    }
    w
}

/// Every request text slot, in the order of the module docs. Unknown item and part types are skipped here; call
/// [`try_slots`] first.
pub fn slots(body: &Value) -> Vec<Slot> {
    walk(body).out.into_iter().map(|e| e.slot).collect()
}

/// The slots, or the [`Refusal`] the request earns (RA7).
pub fn try_slots(body: &Value) -> Result<Vec<Slot>, Refusal> {
    let w = walk(body);
    // the visibility table (content-free): once per request, here; a refused request forwards nothing
    for (kind, fwd) in &w.unknown {
        let action = if *fwd && w.refusal.is_none() { "forwarded" } else { "refused" };
        crate::unknown_items::record(kind, "request", action);
    }
    match w.refusal {
        Some(r) => Err(r),
        None => Ok(w.out.into_iter().map(|e| e.slot).collect()),
    }
}

/// What request moderation reads (the "Moderation piece" column of the slot table): typed user text, tool outputs
/// and tool inputs. `instructions`, `system` / `developer` text, assistant text, reasoning and metadata are skipped.
pub fn moderation_slots(body: &Value) -> Vec<Slot> {
    walk(body).out.into_iter().filter(|e| e.moderated).map(|e| e.slot).collect()
}

/// The slots of a list of input items under another body key (`items` of `POST /v1/conversations[/{id}/items]`,
/// `data` of a `GET …/items` or `…/input_items` list), every one in mode `scan_only` (RA36). The refusal is the same
/// as [`try_slots`]'s.
pub fn item_list_slots(body: &Value, field: &'static str) -> Result<Vec<Slot>, Refusal> {
    let mut w = Walk::new();
    match body.get(field) {
        Some(Value::Array(items)) => w.items(body, items, &[key(field)], true),
        None | Some(Value::Null) => {}
        Some(_) => w.refusal = Some(Refusal::InvalidBody),
    }
    match w.refusal {
        Some(r) => Err(r),
        None => Ok(w.out.into_iter().map(|e| e.slot).collect()),
    }
}

// ── the moderation notice, turns, the conversation key ───────────────────────────────────────────────────────────

fn items_of(body: &Value) -> &[Value] {
    body.get("input").and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

/// A message item: an object whose `type` is `message` or missing.
fn is_message(it: &Value) -> bool {
    it.is_object() && it.get("type").is_none_or(|t| t.as_str() == Some("message"))
}

fn role_of(it: &Value) -> &str {
    it.get("role").and_then(Value::as_str).unwrap_or("")
}

/// `_add_moderation_notice` for Responses (RA8): the notice as an `input_text` part of the last user message item. A
/// string `input` becomes `[{role: user, content: [{input_text, s}, notice]}]`; a message with string content gets
/// `[input_text s, notice]`. Nothing happens without a user message.
pub fn add_moderation_notice(body: &mut Value, text: &str) {
    let notice = json!({"type": "input_text", "text": text});
    if let Some(Value::String(s)) = body.get("input") {
        let s = s.clone();
        body["input"] = json!([{"role": "user", "content": [{"type": "input_text", "text": s}, notice]}]);
        return;
    }
    let Some(items) = body.get_mut("input").and_then(Value::as_array_mut) else { return };
    let Some(msg) = items.iter_mut().rev().find(|m| is_message(m) && role_of(m) == "user") else { return };
    if let Some(Value::String(s)) = msg.get("content") {
        let s = s.clone();
        msg["content"] = json!([{"type": "input_text", "text": s}]);
    }
    if let Some(parts) = msg.get_mut("content").and_then(Value::as_array_mut) {
        parts.push(notice);
    }
}

/// Whether the request starts a turn (RA37): `input` is a string, or its last item is a user message. An input of
/// only tool outputs continues the turn of its run. Trailing control items (`configuration_update`, which Codex
/// appends after the user message) are skipped.
pub fn starts_turn(body: &Value) -> bool {
    match body.get("input") {
        Some(Value::String(_)) => true,
        Some(Value::Array(items)) => items.iter().rev().find(|m| !is_control_item(m)).is_some_and(|m| is_message(m) && role_of(m) == "user"),
        _ => false,
    }
}

/// The input the conversation key hashes (RA36): a string `input` itself, else the `content` of the first message
/// item whose role is not `system` or `developer` (`""` when there is none or it has no content).
pub fn conversation_key_input(body: &Value) -> Value {
    if let Some(Value::String(s)) = body.get("input") {
        return Value::String(s.clone());
    }
    items_of(body)
        .iter()
        .find(|m| is_message(m) && !matches!(role_of(m), "system" | "developer"))
        .map(|m| m.get("content").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()))
}

/// What a run's identity reads from a Responses create body (RA36): the `conversation` id (a string, or the `id` of an
/// object), the `previous_response_id`, and the input the first-user-text key hashes. Ids only; never content beyond
/// the key input the caller hashes at once.
#[derive(Debug, Clone, PartialEq)]
pub struct RunInputs {
    /// `conversation` (string or `{id}`), when non-empty.
    pub conversation: Option<String>,
    /// `previous_response_id`, when a non-empty string.
    pub previous: Option<String>,
    /// [`conversation_key_input`].
    pub key_input: Value,
}

/// See [`RunInputs`].
pub fn run_inputs(body: &Value) -> RunInputs {
    let non_empty = |v: Option<&Value>| v.and_then(Value::as_str).filter(|s| !s.is_empty()).map(str::to_string);
    let conversation = match body.get("conversation") {
        Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
        Some(Value::Object(o)) => non_empty(o.get("id")),
        _ => None,
    };
    RunInputs { conversation, previous: non_empty(body.get("previous_response_id")), key_input: conversation_key_input(body) }
}

/// The request's `input` as chat-shaped messages, for the run tracker (RA37): a string input is one user message; a
/// message item keeps its role and its text parts (`input_text` / `output_text` become `text`); a client tool call is
/// an assistant `tool_use`; a tool output (`*_output`, `mcp_approval_response`) is a user `tool_result`. Everything
/// else (reasoning, item references, provider-executed history) is skipped, so a tool-output-only input is not a
/// human prompt and continues the run's turn.
pub fn run_messages(body: &Value) -> Vec<Value> {
    if let Some(Value::String(s)) = body.get("input") {
        return vec![json!({"role": "user", "content": s})];
    }
    let mut out = Vec::new();
    for it in items_of(body) {
        let kind = it.get("type").and_then(Value::as_str).unwrap_or("");
        if is_message(it) {
            let role = match role_of(it) {
                r @ ("user" | "assistant") => r,
                _ => "system",
            };
            let content = match it.get("content") {
                Some(Value::String(s)) => json!(s),
                Some(Value::Array(parts)) => Value::Array(
                    parts
                        .iter()
                        .filter_map(|p| {
                            let t = p.get("text").and_then(Value::as_str)?;
                            matches!(p.get("type").and_then(Value::as_str), Some("input_text" | "output_text"))
                                .then(|| json!({"type": "text", "text": t}))
                        })
                        .collect(),
                ),
                _ => json!(""),
            };
            out.push(json!({"role": role, "content": content}));
        } else if CLIENT_CALLS.contains(&kind) {
            if let ToolEvent::Start { id, name, input, .. } = call_start(0, it, kind) {
                out.push(json!({"role": "assistant", "content": [{"type": "tool_use", "id": id, "name": name, "input": input}]}));
            }
        } else if CLIENT_OUTPUTS.contains(&kind) || kind == "mcp_approval_response" {
            let id = str_of(it.get("call_id"));
            let id = if id.is_empty() { str_of(it.get("id")) } else { id };
            out.push(json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": id}]}));
        }
    }
    out
}

// ── tool events (RA38) ───────────────────────────────────────────────────────────────────────────────────────────

const CLIENT_CALLS: &[&str] = &["function_call", "custom_tool_call", "computer_call", "local_shell_call", "shell_call", "apply_patch_call"];
const CLIENT_OUTPUTS: &[&str] = &[
    "function_call_output",
    "custom_tool_call_output",
    "computer_call_output",
    "local_shell_call_output",
    "shell_call_output",
    "apply_patch_call_output",
];
const PROVIDER_CALLS: &[&str] = &["web_search_call", "file_search_call", "code_interpreter_call", "mcp_call", "image_generation_call"];

fn str_of(v: Option<&Value>) -> String {
    v.and_then(Value::as_str).unwrap_or("").to_string()
}

fn call_start(i: usize, it: &Value, kind: &str) -> ToolEvent {
    let first = |a: &str, b: &str| {
        let s = str_of(it.get(a));
        if s.is_empty() {
            str_of(it.get(b))
        } else {
            s
        }
    };
    let name = {
        let n = str_of(it.get("name"));
        if n.is_empty() {
            kind.to_string()
        } else {
            n
        }
    };
    let input = match (it.get("arguments"), it.get("input")) {
        (Some(Value::String(t)), _) => serde_json::from_str(t).unwrap_or_else(|_| Value::String(t.clone())),
        (Some(other), _) => other.clone(),
        (None, Some(i)) => i.clone(),
        (None, None) => it.get("action").or_else(|| it.get("operation")).cloned().unwrap_or(Value::Null),
    };
    ToolEvent::Start { message: i, id: first("call_id", "id"), name, input }
}

/// Tool starts and results of the request's `input`, in item order: `function_call`, `custom_tool_call` and the
/// client-executed built-in calls are starts (name: the item's `name`, else its type); their `*_output` items are
/// results (never errors). Provider-executed calls in a request are history and are not counted.
pub(crate) fn tool_events(body: &Value) -> Vec<ToolEvent> {
    let mut out = Vec::new();
    for (i, it) in items_of(body).iter().enumerate() {
        let kind = it.get("type").and_then(Value::as_str).unwrap_or("");
        if CLIENT_CALLS.contains(&kind) {
            out.push(call_start(i, it, kind));
        } else if CLIENT_OUTPUTS.contains(&kind) {
            let id = str_of(it.get("call_id"));
            // a local shell output names its call by `id`
            let id = if id.is_empty() { str_of(it.get("id")) } else { id };
            out.push(ToolEvent::Result { message: i, id, is_error: false });
        }
    }
    out
}

/// Tool events of a reply's `output` (RA38): client-executed calls are starts; a provider-executed built-in call is
/// one start and one result. `message` is the output index.
pub fn reply_tool_events(reply: &Value) -> Vec<ToolEvent> {
    let mut out = Vec::new();
    for (i, it) in reply.get("output").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let kind = it.get("type").and_then(Value::as_str).unwrap_or("");
        if CLIENT_CALLS.contains(&kind) {
            out.push(call_start(i, it, kind));
        } else if PROVIDER_CALLS.contains(&kind) {
            let start = call_start(i, it, kind);
            let id = if let ToolEvent::Start { id, .. } = &start { id.clone() } else { String::new() };
            out.push(start);
            out.push(ToolEvent::Result { message: i, id, is_error: false });
        }
    }
    out
}

// ── reply slots (spec 3.2) ───────────────────────────────────────────────────────────────────────────────────────

const REPLY_ITEMS: &[&str] = &[
    "message",
    "function_call",
    "custom_tool_call",
    "reasoning",
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "computer_call",
    "local_shell_call",
    "shell_call",
    "apply_patch_call",
    "mcp_call",
    "mcp_list_tools",
    "mcp_approval_request",
    "image_generation_call",
];

/// A reply that is a list of input items (`GET /v1/responses/{id}/input_items`): `object: "list"` with a `data`
/// array and no `output`.
pub fn is_item_list(reply: &Value) -> bool {
    reply.get("object").and_then(Value::as_str) == Some("list") && reply.get("data").is_some_and(Value::is_array) && reply.get("output").is_none()
}

/// The key that holds a reply's items: `data` for an input item list, else `output`.
pub fn items_key(reply: &Value) -> &'static str {
    if is_item_list(reply) {
        "data"
    } else {
        "output"
    }
}

/// Output items (and message parts) of a type the reply walker does not know, as `(output index, type)`: the host
/// replaces each such item with a notice (RA20).
pub fn unknown_output_items(reply: &Value) -> Vec<(usize, String)> {
    let mut out = Vec::new();
    if is_item_list(reply) {
        // `GET …/input_items` (RA16): each listed input item the request walker does not know
        for (i, it) in reply.get("data").and_then(Value::as_array).into_iter().flatten().enumerate() {
            if let Err(Refusal::UnknownItem { kind }) = item_list_slots(&json!({"data": [it]}), "data") {
                out.push((i, kind));
            } else if !it.is_object() {
                out.push((i, "other".to_string()));
            }
        }
        return out;
    }
    for (i, it) in reply.get("output").and_then(Value::as_array).into_iter().flatten().enumerate() {
        match it.get("type").and_then(Value::as_str) {
            Some("message") => {
                let bad = it
                    .get("content")
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                    .find(|p| !matches!(p.get("type").and_then(Value::as_str), Some("output_text" | "refusal"))
                        && !(reply.get("object").and_then(Value::as_str) == Some("response.compaction")
                            && p.get("type").and_then(Value::as_str) == Some("input_text")));
                if let Some(p) = bad {
                    out.push((i, sanitise(p.get("type").and_then(Value::as_str).unwrap_or(""))));
                }
            }
            Some(t) if REPLY_ITEMS.contains(&t) => {}
            // remote compaction v2 (Codex 0.167): opaque provider state, passed through unchanged; no slot
            Some(t) if COMPACTION_ITEMS.contains(&t) && is_compaction_item(it) => {}
            // `scan_and_forward` (plan 2026-11-12): delivered; `reply_slots` scans every string in it
            Some(t) if crate::unknown_items::forwardable(it) => crate::unknown_items::record(t, "reply", "forwarded"),
            other => {
                crate::unknown_items::record(other.unwrap_or("other"), "reply", "withheld");
                out.push((i, sanitise(other.unwrap_or(""))));
            }
        }
    }
    out
}

/// The text slots of a whole Response object (spec 3.2), in output order. Every slot is `scan_only` (restored; never
/// compressed), except the echoed `instructions` (`restore_only`, last) and the places the provider already executed
/// or fetched (searches, interpreter code and logs, MCP records, tool descriptions), which are `scan_no_restore`.
/// Sources: `rag` (file search results), `tool` (interpreter logs), `mcp` (MCP outputs, errors, descriptions), else
/// `llm_call`; `tool_input` marks what the model asked a tool to do.
pub fn reply_slots(reply: &Value) -> Vec<Slot> {
    if is_item_list(reply) {
        // `GET …/input_items` (RA16): the §3.1 rows in mode S; an item of an unknown type is skipped here (the host
        // replaces it with a notice first, `unknown_output_items`)
        let mut w = Walk::new();
        if let Some(items) = reply.get("data").and_then(Value::as_array) {
            w.items(reply, items, &[key("data")], true);
        }
        return w.out.into_iter().map(|e| e.slot).collect();
    }
    let mut w = Walk::new();
    let input = Kind { role: "assistant", source: Source::LlmCall, typed: false, tool_input: true, mode: Mode::ScanOnly, moderated: false };
    let text = Kind { tool_input: false, ..input };
    let done = Kind { mode: Mode::ScanNoRestore, ..input };
    let fetched = Kind { role: "tool", source: Source::Tool, tool_input: false, mode: Mode::ScanNoRestore, ..input };
    for (i, it) in reply.get("output").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let b = [key("output"), PathPart::Index(i)];
        let kind = it.get("type").and_then(Value::as_str).unwrap_or("");
        match kind {
            "message" => {
                for (j, p) in it.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    let pb = join(&b, &[key("content"), PathPart::Index(j)]);
                    match p.get("type").and_then(Value::as_str) {
                        Some("output_text" | "input_text") => w.text_at(p, "text", &pb, text),
                        Some("refusal") => w.text_at(p, "refusal", &pb, text),
                        _ => {}
                    }
                }
            }
            "function_call" | "mcp_approval_request" => w.arguments_of(it, &b, "assistant", false),
            "custom_tool_call" => w.text_at(it, "input", &b, input),
            "reasoning" => {
                for field in ["summary", "content"] {
                    for (j, p) in it.get(field).and_then(Value::as_array).into_iter().flatten().enumerate() {
                        w.text_at(p, "text", &join(&b, &[key(field), PathPart::Index(j)]), text);
                    }
                }
            }
            "web_search_call" => {
                if let Some(a) = it.get("action") {
                    let ab = join(&b, &[key("action")]);
                    w.text_at(a, "query", &ab, done);
                    w.text_at(a, "pattern", &ab, done);
                    w.strings_in_list(a, "queries", &ab, done);
                }
            }
            "file_search_call" => {
                w.strings_in_list(it, "queries", &b, done);
                for (j, r) in it.get("results").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    w.text_at(r, "text", &join(&b, &[key("results"), PathPart::Index(j)]), Kind { source: Source::Rag, ..fetched });
                }
            }
            "code_interpreter_call" => {
                w.text_at(it, "code", &b, done);
                for (j, o) in it.get("outputs").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    if o.get("type").and_then(Value::as_str) == Some("logs") {
                        w.text_at(o, "logs", &join(&b, &[key("outputs"), PathPart::Index(j)]), fetched);
                    }
                }
            }
            "computer_call" => {
                if let Some(a) = it.get("action") {
                    w.text_at(a, "text", &join(&b, &[key("action")]), input);
                }
                w.safety_messages(it, "pending_safety_checks", &b, input);
            }
            "local_shell_call" | "shell_call" => {
                if let Some(a) = it.get("action") {
                    let list = if kind == "shell_call" { "commands" } else { "command" };
                    w.strings_in_list(a, list, &join(&b, &[key("action")]), input);
                }
            }
            "apply_patch_call" => {
                if let Some(op) = it.get("operation") {
                    w.text_at(op, "diff", &join(&b, &[key("operation")]), input);
                }
            }
            "mcp_call" => {
                w.arguments_of(it, &b, "assistant", false);
                for field in ["output", "error"] {
                    if let Some(v) = it.get(field) {
                        w.all_strings(reply, v, join(&b, &[key(field)]), Kind { source: Source::Mcp, ..fetched });
                    }
                }
            }
            "mcp_list_tools" => {
                for (j, t) in it.get("tools").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    w.text_at(t, "description", &join(&b, &[key("tools"), PathPart::Index(j)]), Kind { source: Source::Mcp, ..fetched });
                }
                w.text_at(it, "error", &b, Kind { source: Source::Mcp, ..fetched });
            }
            "image_generation_call" => w.text_at(it, "revised_prompt", &b, text),
            // an unknown item delivered under `scan_and_forward` (`unknown_output_items` let it through): every
            // string in it is scanned as tool-result text; a withheld one was replaced by its notice first
            t if !REPLY_ITEMS.contains(&t) && !COMPACTION_ITEMS.contains(&t) && crate::unknown_items::forwardable(it) => {
                w.all_strings(reply, it, b.to_vec(), Kind { role: "tool", source: Source::Tool, tool_input: false, mode: Mode::ScanOnly, ..input });
            }
            _ => {}
        }
    }
    if nonempty(reply.get("instructions")) {
        let k = Kind { role: "system", source: Source::System, typed: false, tool_input: false, mode: Mode::RestoreOnly, moderated: false };
        w.push(vec![key("instructions")], k);
    }
    w.out.into_iter().map(|e| e.slot).collect()
}

// ── built-in tools: counted facts (RA29, RA31, RA35) ─────────────────────────────────────────────────────────────

/// The built-in tools whose calls are counted, named as the item type without `_call` (the rule facts
/// `request.builtin_calls_<tool>`).
pub const BUILTIN_TOOLS: &[&str] = &[
    "web_search",
    "file_search",
    "code_interpreter",
    "computer",
    "mcp",
    "image_generation",
    "local_shell",
    "shell",
    "apply_patch",
];

/// Content-free facts about the built-in tools of a Responses body (RA29, RA31, RA35): booleans and counts only,
/// never a server URL, a header, a label or an authorization value.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct BuiltinFacts {
    /// Calls per built-in tool (only tools called at least once), from the `*_call` items of `input` (a request) or
    /// `output` (a reply).
    pub calls: std::collections::BTreeMap<&'static str, u64>,
    /// An `mcp` tool carries `authorization` or non-empty `headers`. The values are never read.
    pub mcp_authorization_present: bool,
    /// `mcp` tools whose `server_url` is not a route of a CC MCP gateway (an OpenAI connector, which has no
    /// `server_url`, counts: it is not one either).
    pub mcp_server_ungoverned: u64,
}

/// A `server_url` that is a route of a CC MCP gateway: it starts with one of `gateways` (a base URL such as
/// `http://127.0.0.1:8760/mcp/`) and continues with `<workspace>/<server>` and nothing else (the proxy's route shape).
pub fn mcp_url_governed(url: &str, gateways: &[String]) -> bool {
    let name = |s: &str, max: usize, extra: &str| {
        !s.is_empty() && s.len() <= max && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || extra.as_bytes().contains(&b))
    };
    gateways.iter().filter(|g| !g.is_empty()).any(|g| {
        let Some(rest) = url.strip_prefix(g.as_str()) else { return false };
        let rest = rest.strip_suffix('/').unwrap_or(rest);
        let mut parts = rest.split('/');
        matches!((parts.next(), parts.next(), parts.next()), (Some(w), Some(s), None) if name(w, 48, "") && name(s, 128, ".:-"))
    })
}

/// The built-in tool facts of a Responses `body` (request or reply). `gateways`: the base URLs of the CC MCP
/// gateway routes (empty: no tool server is governed).
pub fn builtin_facts(body: &Value, gateways: &[String]) -> BuiltinFacts {
    let mut f = BuiltinFacts::default();
    let items = body.get("input").and_then(Value::as_array).into_iter().chain(body.get("output").and_then(Value::as_array));
    for it in items.flatten() {
        let Some(kind) = it.get("type").and_then(Value::as_str).and_then(|t| t.strip_suffix("_call")) else { continue };
        if let Some(tool) = BUILTIN_TOOLS.iter().find(|t| **t == kind) {
            *f.calls.entry(tool).or_default() += 1;
        }
    }
    for t in body.get("tools").and_then(Value::as_array).into_iter().flatten() {
        if t.get("type").and_then(Value::as_str) != Some("mcp") {
            continue;
        }
        let present = |k: &str| match t.get(k) {
            None | Some(Value::Null) => false,
            Some(Value::String(s)) => !s.is_empty(),
            Some(Value::Object(o)) => !o.is_empty(),
            Some(_) => true,
        };
        f.mcp_authorization_present |= present("authorization") || present("headers");
        let governed = t.get("server_url").and_then(Value::as_str).is_some_and(|u| mcp_url_governed(u, gateways));
        f.mcp_server_ungoverned += u64::from(!governed);
    }
    f
}
