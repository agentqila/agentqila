//! JSON text in and out for the bindings (Python `_core.shape_*`, Node `shape*`) and the conformance cases: one
//! place that parses and prints, so both hosts answer the same. Errors are [`Error`] codes that never echo the
//! input. A body that parses but is not an object has no slots.
//!
//! A slot is printed as `{path, inner, role, source, typed, tool_input, mode, text}`: [`crate::Slot::to_json`]
//! plus the slot's current text.
use crate::path::{path_from_json, PathPart};
use crate::{Edit, Family, Slot};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fmt;

/// A refusal of the JSON layer, as a stable code.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    /// The family is not `anthropic`, `openai_chat` or `openai_responses`.
    BadFamily,
    /// The body (or reply) is not JSON.
    BadBody,
    /// The edits are not `[{path, inner?, text}]` with valid paths.
    BadEdits,
    /// The Responses policy is not `{server_history?, store?}` with known values.
    BadPolicy,
}

impl Error {
    /// `bad_family`, `bad_body` or `bad_edits`.
    pub fn code(self) -> &'static str {
        match self {
            Error::BadFamily => "bad_family",
            Error::BadBody => "bad_body",
            Error::BadEdits => "bad_edits",
            Error::BadPolicy => "bad_policy",
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl std::error::Error for Error {}

fn family(name: &str) -> Result<Family, Error> {
    Family::parse(name).ok_or(Error::BadFamily)
}

fn body(text: &str) -> Result<Value, Error> {
    serde_json::from_str(text).map_err(|_| Error::BadBody)
}

/// A path, serialised as `path_to_json` prints it, without building a `Value`.
struct PathOut<'a>(&'a [PathPart]);

impl Serialize for PathOut<'_> {
    fn serialize<S: serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq;
        let mut seq = s.serialize_seq(Some(self.0.len()))?;
        for p in self.0 {
            match p {
                PathPart::Index(i) => seq.serialize_element(i)?,
                other => seq.serialize_element(other.key().unwrap_or(""))?,
            }
        }
        seq.end()
    }
}

/// A listed slot: [`crate::Slot::to_json`] plus its text, keys in the order a `Value` prints them (sorted).
#[derive(Serialize)]
struct SlotOut<'a> {
    inner: Option<PathOut<'a>>,
    mode: crate::Mode,
    path: PathOut<'a>,
    role: &'a str,
    source: &'static str,
    text: Option<String>,
    tool_input: bool,
    typed: bool,
}

fn list(body: &Value, slots: &[Slot]) -> String {
    let out: Vec<SlotOut<'_>> = slots
        .iter()
        .zip(crate::slot_texts(body, slots))
        .map(|(s, text)| SlotOut {
            inner: s.inner.as_deref().map(PathOut),
            mode: s.mode,
            path: PathOut(&s.path),
            role: &s.role,
            source: s.source.as_str(),
            text,
            tool_input: s.tool_input,
            typed: s.typed,
        })
        .collect();
    serde_json::to_string(&out).unwrap_or_else(|_| "[]".to_string())
}

fn view(fam: &str, text: &str, f: fn(Family, &Value) -> Vec<Slot>) -> Result<String, Error> {
    let fam = family(fam)?;
    let b = body(text)?;
    Ok(list(&b, &f(fam, &b)))
}

/// [`crate::slots`] as a JSON list of slots.
pub fn slots(family: &str, body: &str) -> Result<String, Error> {
    view(family, body, crate::slots)
}

/// [`crate::compress_slots`] as a JSON list of slots.
pub fn compress_slots(family: &str, body: &str) -> Result<String, Error> {
    view(family, body, crate::compress_slots)
}

/// [`crate::scan_only_slots`] as a JSON list of slots.
pub fn scan_only_slots(family: &str, body: &str) -> Result<String, Error> {
    view(family, body, crate::scan_only_slots)
}

/// [`crate::guard_pieces`] as a JSON list of slots.
pub fn guard_pieces(family: &str, body: &str) -> Result<String, Error> {
    view(family, body, crate::guard_pieces)
}

/// [`crate::moderation_pieces`] as a JSON list of slots.
pub fn moderation_pieces(family: &str, body: &str) -> Result<String, Error> {
    view(family, body, crate::moderation_pieces)
}

/// [`crate::vault_slots`] as a JSON list of slots.
pub fn vault_slots(family: &str, body: &str) -> Result<String, Error> {
    view(family, body, crate::vault_slots)
}

/// [`crate::reply_slots`] as a JSON list of slots.
pub fn reply_slots(family: &str, reply: &str) -> Result<String, Error> {
    view(family, reply, crate::reply_slots)
}

/// [`crate::tool_events`] as a JSON list of `{kind: "start", message, id, name, input}` and
/// `{kind: "result", message, id, is_error}`.
pub fn tool_events(family: &str, body: &str) -> Result<String, Error> {
    let fam = self::family(family)?;
    let b = self::body(body)?;
    Ok(serde_json::to_value(crate::tool_events(fam, &b)).unwrap_or_else(|_| json!([])).to_string())
}

/// The tool starts and results of a whole Responses reply (RA38), as [`tool_events`]: client-executed calls are
/// starts, a provider-executed built-in call is one start and one result; `message` is the output index.
pub fn responses_reply_tool_events(reply: &str) -> Result<String, Error> {
    let r = self::body(reply)?;
    Ok(serde_json::to_value(crate::responses::reply_tool_events(&r)).unwrap_or_else(|_| json!([])).to_string())
}

/// The built-in tool facts of a Responses body or reply (RA29, RA31, RA35) as JSON: `{builtin_calls: {tool: n},
/// mcp_authorization_present, mcp_server_ungoverned}`. `gateways`: a JSON array of the MCP gateway base URLs (empty:
/// none); one that is not an array of strings is `Error::BadBody`.
pub fn responses_builtin_facts(body: &str, gateways: &str) -> Result<String, Error> {
    let b = self::body(body)?;
    let g: Vec<String> = match gateways.trim() {
        "" | "null" => Vec::new(),
        t => serde_json::from_str(t).map_err(|_| Error::BadBody)?,
    };
    let f = crate::responses::builtin_facts(&b, &g);
    Ok(json!({"builtin_calls": f.calls, "mcp_authorization_present": f.mcp_authorization_present, "mcp_server_ungoverned": f.mcp_server_ungoverned}).to_string())
}

/// [`crate::responses::metadata_keys`] as a JSON array of strings.
pub fn responses_metadata_keys(body: &str) -> Result<String, Error> {
    let b: Value = serde_json::from_str(body).map_err(|_| Error::BadBody)?;
    Ok(json!(crate::responses::metadata_keys(&b)).to_string())
}

/// A Conversations write's walker view (Task 13, [`crate::responses::conversation_write_view`]) as JSON:
/// `{"view": object | null, "refuse": null | {"code", "kind"}}`. `kind` is `collection`, `object`, `items` or `item`;
/// another is `Error::BadBody`.
pub fn responses_conversation_view(kind: &str, body: &str) -> Result<String, Error> {
    use crate::responses::ConversationPath as C;
    let k = match kind {
        "collection" => C::Collection,
        "object" => C::Object,
        "items" => C::Items,
        "item" => C::Item,
        _ => return Err(Error::BadBody),
    };
    let b: Value = serde_json::from_str(body).map_err(|_| Error::BadBody)?;
    Ok(match crate::responses::conversation_write_view(k, &b) {
        Ok(v) => json!({"view": v, "refuse": null}),
        Err(r) => {
            let kind = match &r {
                crate::responses::Refusal::UnknownItem { kind } => Some(kind.clone()),
                crate::responses::Refusal::InvalidBody => None,
            };
            json!({"view": null, "refuse": {"code": r.code(), "kind": kind}})
        }
    }
    .to_string())
}

/// [`crate::conversation_key_input`] as JSON.
pub fn conversation_key_input(family: &str, body: &str) -> Result<String, Error> {
    let fam = self::family(family)?;
    Ok(crate::conversation_key_input(fam, &self::body(body)?).to_string())
}

/// [`crate::starts_turn`].
pub fn starts_turn(family: &str, body: &str) -> Result<bool, Error> {
    let fam = self::family(family)?;
    Ok(crate::starts_turn(fam, &self::body(body)?))
}

/// [`crate::add_moderation_notice`]: the body with the notice added, as JSON.
pub fn add_moderation_notice(family: &str, body: &str, text: &str) -> Result<String, Error> {
    let fam = self::family(family)?;
    let mut b = self::body(body)?;
    crate::add_moderation_notice(fam, &mut b, text);
    Ok(b.to_string())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EditIn {
    path: Value,
    #[serde(default)]
    inner: Option<Value>,
    text: String,
}

fn parse_path(v: &Value) -> Result<Vec<PathPart>, Error> {
    path_from_json(v).ok_or(Error::BadEdits)
}

/// [`crate::set_slots`] from `[{path, inner?, text}]`, as `{body, changed}`.
pub fn set_slots(body: &str, edits: &str) -> Result<String, Error> {
    let mut b = self::body(body)?;
    let raw: Vec<EditIn> = serde_json::from_str(edits).map_err(|_| Error::BadEdits)?;
    let edits = raw
        .into_iter()
        .map(|e| {
            Ok(Edit {
                path: parse_path(&e.path)?,
                inner: match e.inner {
                    None | Some(Value::Null) => None,
                    Some(v) => Some(parse_path(&v)?),
                },
                text: e.text,
            })
        })
        .collect::<Result<Vec<_>, Error>>()?;
    let changed = crate::set_slots(&mut b, &edits);
    Ok(json!({"body": b, "changed": changed}).to_string())
}

/// [`crate::responses::route`] as the route's name (`create`, `count`, `retrieve`, `input_items`, `cancel`, `delete`,
/// `conversation_items`, `unsupported`, `other`).
pub fn route(method: &str, path: &str) -> String {
    crate::responses::route(method, path).as_str().to_string()
}

/// [`crate::try_slots`] as JSON: `{"ok": true, "slots": [...], "unknown_fields": [...]}` (unknown top-level fields
/// are listed for the Responses family only), or `{"ok": false, "refused": {"code", "kind"?}}` when the family's
/// refusal rules reject the body (`responses_item_unsupported` with the sanitised type name, or `invalid_body`).
pub fn try_slots(family: &str, body: &str) -> Result<String, Error> {
    let fam = self::family(family)?;
    let b = self::body(body)?;
    Ok(match crate::try_slots(fam, &b) {
        Ok(slots) => {
            let unknown = if fam == Family::OpenaiResponses { crate::responses::unknown_fields(&b) } else { Vec::new() };
            let list: Value = serde_json::from_str(&list(&b, &slots)).unwrap_or_else(|_| json!([]));
            json!({"ok": true, "slots": list, "unknown_fields": unknown})
        }
        Err(r) => {
            let refused = match &r {
                crate::Refusal::UnknownItem { kind } => json!({"code": r.code(), "kind": kind}),
                crate::Refusal::InvalidBody => json!({"code": r.code()}),
            };
            json!({"ok": false, "refused": refused})
        }
    }
    .to_string())
}

/// The Responses request facts and the workspace policy's verdict (RA10-RA17) as JSON: `{facts: {server_history,
/// previous_response_id, conversation, item_references, stored_prompt, response_stored, background,
/// unknown_fields}, refuse: code | null, force_store_off}`. `policy` is `{server_history?, store?}` (empty or `null`:
/// both allow); one that does not parse is an error, so a host fails closed. `count`: the `/input_tokens` route.
pub fn responses_policy(body: &str, policy: &str, count: bool) -> Result<String, Error> {
    let b = self::body(body)?;
    let p = match policy.trim() {
        "" | "null" => crate::responses::Policy::default(),
        t => {
            let v: Value = serde_json::from_str(t).map_err(|_| Error::BadPolicy)?;
            crate::responses::Policy::from_value(&v).ok_or(Error::BadPolicy)?
        }
    };
    let v = crate::responses::check(&b, &p, count);
    let f = &v.facts;
    Ok(json!({
        "facts": {"server_history": f.server_history(), "previous_response_id": f.previous_response, "conversation": f.conversation,
                  "item_references": f.item_references, "stored_prompt": f.stored_prompt, "response_stored": f.response_stored,
                  "background": f.background, "unknown_fields": f.unknown_fields},
        "refuse": v.refuse,
        "force_store_off": v.force_store_off,
    })
    .to_string())
}

/// What a Responses create's run identity reads (RA36), as JSON `{conversation, previous_response_id, key_input,
/// messages}`: the ids (`null` when absent), the value the first-user-text key hashes and the input as chat-shaped
/// messages for the run tracker.
pub fn responses_run_view(body: &str) -> Result<String, Error> {
    let b = self::body(body)?;
    let r = crate::responses::run_inputs(&b);
    Ok(json!({"conversation": r.conversation, "previous_response_id": r.previous, "key_input": r.key_input,
              "messages": crate::responses::run_messages(&b)})
    .to_string())
}

/// [`crate::reply_ops::unknown_item_replacements`] as JSON `[{"index", "item", "key"}]` (`key`: `output`, or `data` for an input item list).
pub fn reply_unknown_items(reply: &str) -> Result<String, Error> {
    let r = self::body(reply)?;
    let key = crate::responses::items_key(&r);
    let list: Vec<Value> = crate::reply_ops::unknown_item_replacements(&r)
        .into_iter()
        .map(|(i, item)| json!({"index": i, "item": item, "key": key}))
        .collect();
    Ok(Value::Array(list).to_string())
}

/// [`crate::reply_ops::rebase_annotations`] (`mode` `rebase`) or [`crate::reply_ops::drop_changed_annotations`]
/// (`mode` `drop`) as JSON `[{"path", "annotations"}]`: the parts whose annotations changed when `after` replaced
/// `before`.
pub fn rebase_annotations(before: &str, after: &str, mode: &str) -> Result<String, Error> {
    let b = self::body(before)?;
    let mut a = self::body(after)?;
    let changed = match mode {
        "rebase" => crate::reply_ops::rebase_annotations(&b, &mut a),
        "drop" => crate::reply_ops::drop_changed_annotations(&b, &mut a),
        _ => return Err(Error::BadBody),
    };
    let list: Vec<Value> = changed
        .iter()
        .map(|p| json!({"path": crate::path::path_to_json(p), "annotations": crate::path::at(&a, p).and_then(|x| x.get("annotations")).cloned().unwrap_or(Value::Null)}))
        .collect();
    Ok(Value::Array(list).to_string())
}
