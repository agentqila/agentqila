//! Where text sits in LLM requests and replies, written once (C3 R3 wider context types, plan
//! `docs/superpowers/plans/2026-10-23-c3-r3-context-types.md`, CT3, CT6, CT7, CT9, CT15, CT17, CT18).
//!
//! Every control (scan, moderate, vault, guard, compress, restore) walks the same description of a body:
//! - [`slots`] (after [`try_slots`], which refuses a Responses body with an item of an unknown type): every request text slot of a family, as [`Slot`]s (path, role, source, typed, tool input, mode);
//! - per-purpose views: [`compress_slots`], [`scan_only_slots`], [`guard_pieces`], [`moderation_pieces`],
//!   [`vault_slots`] (for Anthropic these are the proxy's walkers in [`anthropic`], moved unchanged from
//!   `cc-embed`; for OpenAI chat they are derived from [`slots`]);
//! - [`reply::reply_slots`] for whole replies, [`tools::tool_events`] for the runaway guard,
//!   [`conversation_key_input`], [`add_moderation_notice`] and [`starts_turn`];
//! - [`text_of`] and [`set_slots`] read and write a slot, including a string value inside an OpenAI tool call's
//!   `arguments` (re-serialised as the proxy's Python would, only when a value changed);
//! - [`json`]: the same operations as JSON text, for the Python and Node bindings and the conformance cases.
//!
//! Nothing panics on any input: a body of the wrong shape has no slots, and work is linear in its size.
#![deny(missing_docs)]
#![forbid(unsafe_code)]

pub mod anthropic;
mod args;
pub mod cohere_chat;
pub mod bedrock_converse;
pub mod dupkeys;
pub mod gemini;
pub mod json;
pub mod openai_chat;
pub mod path;
pub mod reply;
pub mod reply_ops;
pub mod responses;
pub mod tools;
pub mod unknown_items;

pub use args::MAX_ARGS_DEPTH;
pub use path::PathPart;
pub use reply::reply_slots;
pub use responses::Refusal;
pub use tools::{tool_events, ToolEvent};

use path::{at, at_mut, path_to_json};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;

/// The test-only honesty switch (C3 R3 Task 16, M10): true when this build has the `ct-off` feature and `CC_CT_OFF=1`
/// is set. It restores the pre-slice slot lists (see [`slots`]) and the pre-slice OpenAI stream (cc-embed). Without
/// the feature it is a constant `false`, so a shipped build cannot turn it on.
#[cfg(feature = "ct-off")]
pub fn ct_off() -> bool {
    std::env::var("CC_CT_OFF").is_ok_and(|v| v == "1")
}

/// The test-only honesty switch: always `false` in a build without the `ct-off` feature.
#[cfg(not(feature = "ct-off"))]
#[inline(always)]
pub const fn ct_off() -> bool {
    false
}

/// The test-only honesty switch of the Responses track (C3 R4 Task 14, RM10): true when this build has the `ra-off`
/// feature and `CC_RA_OFF=1` is set. It restores the pre-track behaviour: Responses bodies have no slots (nothing is
/// scanned, moderated or compressed), the Responses stream is not held back (cc-embed) and a Responses usage is read
/// with the Anthropic mapping (cc-rules). Without the feature it is a constant `false`, so a shipped build cannot
/// turn it on.
#[cfg(feature = "ra-off")]
pub fn ra_off() -> bool {
    std::env::var("CC_RA_OFF").is_ok_and(|v| v == "1")
}

/// The test-only honesty switch of the Responses track: always `false` in a build without the `ra-off` feature.
#[cfg(not(feature = "ra-off"))]
#[inline(always)]
pub const fn ra_off() -> bool {
    false
}

/// A request / reply family.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Family {
    /// Anthropic Messages (`/v1/messages`).
    Anthropic,
    /// OpenAI Chat Completions (`/v1/chat/completions`).
    OpenaiChat,
    /// OpenAI Responses (`/v1/responses`, C3 R4, see [`responses`]).
    OpenaiResponses,
    /// Cohere v2 chat (`/v2/chat`, P3, see [`cohere_chat`]).
    CohereChat,
    /// AWS Bedrock Converse and ConverseStream (`/model/{id}/converse`, see [`bedrock_converse`]).
    BedrockConverse,
    /// Gemini `generateContent` / `streamGenerateContent` (Gemini API and Vertex AI, P1, see [`gemini`]).
    Gemini,
}

impl Family {
    /// The family's name, the inverse of [`Family::parse`] (and the name in `cc_policy::providers::FAMILIES`).
    pub fn as_str(self) -> &'static str {
        match self {
            Family::Anthropic => "anthropic",
            Family::OpenaiChat => "openai_chat",
            Family::OpenaiResponses => "openai_responses",
            Family::CohereChat => "cohere_chat",
            Family::BedrockConverse => "bedrock_converse",
            Family::Gemini => "gemini",
        }
    }

    /// The family named `anthropic`, `openai_chat`, `openai_responses`, `cohere_chat`, `bedrock_converse` or `gemini`.
    pub fn parse(name: &str) -> Option<Family> {
        match name {
            "anthropic" => Some(Family::Anthropic),
            "openai_chat" => Some(Family::OpenaiChat),
            "openai_responses" => Some(Family::OpenaiResponses),
            "cohere_chat" => Some(Family::CohereChat),
            "bedrock_converse" => Some(Family::BedrockConverse),
            "gemini" => Some(Family::Gemini),
            _ => None,
        }
    }
}

/// Who wrote a slot's text, as the secret guard classifies it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Source {
    /// A system (or developer) prompt.
    System,
    /// The user or the model (user text, assistant text, tool call inputs).
    LlmCall,
    /// A tool's output.
    Tool,
    /// A sub-agent's output (the result of a `Task` / `Agent` call).
    Agent,
    /// Text retrieved for the model by a provider-side file or vector search (Responses `file_search_call` results).
    Rag,
    /// Text from an MCP server (Responses `mcp_call` output and error, `mcp_list_tools` descriptions).
    Mcp,
}

impl Source {
    /// The source's name (`system`, `llm_call`, `tool`, `agent`, `rag`, `mcp`).
    pub fn as_str(self) -> &'static str {
        match self {
            Source::System => "system",
            Source::LlmCall => "llm_call",
            Source::Tool => "tool",
            Source::Agent => "agent",
            Source::Rag => "rag",
            Source::Mcp => "mcp",
        }
    }
}

/// What a control may do to a slot.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// Compressed, and scanned.
    Compress,
    /// Scanned (secret guard, PII redaction) but never compressed (CT7).
    ScanOnly,
    /// Reply only: the text is restored (vault tokens and masks back to the client's own text) but not scanned.
    RestoreOnly,
    /// Reply only: scanned, never restored (the provider already executed or fetched it).
    ScanNoRestore,
}

/// One text slot of a body.
#[derive(Clone, Debug, PartialEq)]
pub struct Slot {
    /// Path from the body root to the string (for an arguments value: to the `arguments` string).
    pub path: Vec<PathPart>,
    /// For a value inside a tool call's `arguments` string: its path inside the parsed arguments (empty for a
    /// string root). `None` for an ordinary string, and for arguments that do not parse (one opaque slot).
    pub inner: Option<Vec<PathPart>>,
    /// The role of the message the slot is in (`system` for Anthropic's top-level prompt; `""` when missing).
    pub role: String,
    /// The guard's source.
    pub source: Source,
    /// The user typed it.
    pub typed: bool,
    /// It is a value of a tool call's input (Anthropic `tool_use.input`, OpenAI `arguments`).
    pub tool_input: bool,
    /// Compress or scan only.
    pub mode: Mode,
}

impl Slot {
    /// The slot as JSON: `{path, inner, role, source, typed, tool_input, mode}` (`inner` is `null` when absent).
    pub fn to_json(&self) -> Value {
        json!({
            "path": path_to_json(&self.path),
            "inner": self.inner.as_deref().map_or(Value::Null, path_to_json),
            "role": self.role,
            "source": self.source.as_str(),
            "typed": self.typed,
            "tool_input": self.tool_input,
            "mode": self.mode,
        })
    }
}

/// Every request text slot. Anthropic: the compression loop's places (mode `compress`, in its order) then the
/// scan-only places (CT7). OpenAI chat: message by message (CT6, see [`openai_chat`]).
pub fn slots(family: Family, body: &Value) -> Vec<Slot> {
    match family {
        Family::Anthropic => anthropic::slots(body),
        Family::OpenaiChat => openai_chat::slots(body),
        Family::OpenaiResponses if ra_off() => Vec::new(),
        Family::OpenaiResponses => responses::slots(body),
        Family::CohereChat => cohere_chat::slots(body),
        Family::BedrockConverse => bedrock_converse::slots(body),
        Family::Gemini => gemini::slots(body),
    }
}

/// [`slots`] after the family's refusal rules: for Responses an input item or content part of an unknown type, a
/// non-object body or an `input` that is neither a string nor a list is a [`Refusal`] (RA7); the other families
/// never refuse. Every host calls this first and uses the infallible [`slots`] (and its views) only after it
/// accepted the body.
pub fn try_slots(family: Family, body: &Value) -> Result<Vec<Slot>, Refusal> {
    match family {
        Family::OpenaiResponses if ra_off() => Ok(Vec::new()),
        Family::OpenaiResponses => responses::try_slots(body),
        other => Ok(slots(other, body)),
    }
}

/// The slots compression visits, in order (mode `compress`). For Anthropic these are exactly the places the
/// proxy's compression loop visits ([`anthropic::guard_pieces`]).
pub fn compress_slots(family: Family, body: &Value) -> Vec<Slot> {
    slots(family, body).into_iter().filter(|s| s.mode == Mode::Compress).collect()
}

/// The slots that are scanned but never compressed (CT7).
pub fn scan_only_slots(family: Family, body: &Value) -> Vec<Slot> {
    slots(family, body).into_iter().filter(|s| s.mode == Mode::ScanOnly).collect()
}

/// What the request secret guard reads: every slot ([`compress_slots`] then, for Anthropic, [`scan_only_slots`]).
pub fn guard_pieces(family: Family, body: &Value) -> Vec<Slot> {
    slots(family, body)
}

/// What request moderation reads. Anthropic: [`anthropic::moderation_pieces`] (user text and tool results, and
/// assistant tool_use input values). OpenAI chat: [`openai_chat::moderation_slots`] (CT15).
pub fn moderation_pieces(family: Family, body: &Value) -> Vec<Slot> {
    match family {
        Family::Anthropic => anthropic::moderation_slots(body),
        Family::OpenaiChat => openai_chat::moderation_slots(body),
        Family::OpenaiResponses if ra_off() => Vec::new(),
        Family::OpenaiResponses => responses::moderation_slots(body),
        Family::CohereChat => cohere_chat::moderation_slots(body),
        Family::BedrockConverse => bedrock_converse::moderation_slots(body),
        Family::Gemini => gemini::moderation_slots(body),
    }
}

/// What the request PII vault tokenizes. Anthropic: [`anthropic::vault_slots`] (the proxy's order, unchanged).
/// OpenAI chat: every slot (CT16).
pub fn vault_slots(family: Family, body: &Value) -> Vec<Slot> {
    match family {
        Family::Anthropic => anthropic::vault_slot_list(body),
        Family::OpenaiChat => openai_chat::slots(body),
        Family::OpenaiResponses if ra_off() => Vec::new(),
        Family::OpenaiResponses => responses::slots(body),
        Family::CohereChat => cohere_chat::slots(body),
        Family::BedrockConverse => bedrock_converse::slots(body),
        Family::Gemini => gemini::slots(body),
    }
}

/// Appends the moderation notice as a text block / part of the last user message.
pub fn add_moderation_notice(family: Family, body: &mut Value, text: &str) {
    match family {
        Family::Anthropic => anthropic::add_moderation_notice(body, text),
        Family::OpenaiChat => openai_chat::add_moderation_notice(body, text),
        Family::OpenaiResponses => responses::add_moderation_notice(body, text),
        Family::CohereChat => cohere_chat::add_moderation_notice(body, text),
        Family::BedrockConverse => bedrock_converse::add_moderation_notice(body, text),
        Family::Gemini => gemini::add_moderation_notice(body, text),
    }
}

/// Whether the request starts a turn. Anthropic: the last message is the user's and not only tool results.
/// OpenAI chat: the last message is a `user` message.
pub fn starts_turn(family: Family, body: &Value) -> bool {
    match family {
        Family::Anthropic => anthropic::starts_turn(body),
        Family::OpenaiChat => openai_chat::starts_turn(body),
        Family::OpenaiResponses => responses::starts_turn(body),
        Family::CohereChat => cohere_chat::starts_turn(body),
        Family::BedrockConverse => bedrock_converse::starts_turn(body),
        Family::Gemini => gemini::starts_turn(body),
    }
}

/// The value the conversation key hashes (CT17). Anthropic: the first message's content. OpenAI chat: the
/// content of the first message that is not `system` or `developer`. `""` when there is none.
pub fn conversation_key_input(family: Family, body: &Value) -> Value {
    match family {
        Family::Anthropic => anthropic::conversation_key_input(body),
        Family::OpenaiChat => openai_chat::conversation_key_input(body),
        Family::OpenaiResponses => responses::conversation_key_input(body),
        Family::CohereChat => cohere_chat::conversation_key_input(body),
        Family::BedrockConverse => bedrock_converse::conversation_key_input(body),
        Family::Gemini => gemini::conversation_key_input(body),
    }
}

/// The text at a slot (`None` when the body no longer has a string there).
pub fn text_of(body: &Value, path: &[PathPart], inner: Option<&[PathPart]>) -> Option<String> {
    match inner {
        None => at(body, path)?.as_str().map(str::to_string),
        Some(inner) => openai_chat::argument_text(body, path, inner),
    }
}

/// The text of each slot, in order (`None` where the body no longer has a string there). Each `arguments` string
/// is parsed once however many of its values are slots, so this is linear in the body's size; use it rather than
/// [`text_of`] in a loop.
pub fn slot_texts(body: &Value, slots: &[Slot]) -> Vec<Option<String>> {
    // each arguments string a slot reads, parsed once (None: it does not parse)
    let mut keys: HashMap<String, usize> = HashMap::new();
    let mut parsed: Vec<Option<args::J>> = Vec::new();
    let group: Vec<Option<usize>> = slots
        .iter()
        .map(|s| {
            s.inner.as_ref()?;
            Some(*keys.entry(args::path_key(&s.path)).or_insert_with(|| {
                parsed.push(at(body, &s.path).and_then(Value::as_str).and_then(args::parse));
                parsed.len() - 1
            }))
        })
        .collect();
    let values: Vec<Option<HashMap<String, &str>>> = parsed.iter().map(|v| v.as_ref().map(args::strings_by_path)).collect();
    slots
        .iter()
        .zip(group)
        .map(|(s, g)| match (g, &s.inner) {
            (Some(g), Some(inner)) => values[g].as_ref()?.get(&args::path_key(inner)).map(|t| (*t).to_string()),
            _ => at(body, &s.path)?.as_str().map(str::to_string),
        })
        .collect()
}

/// One write: the new text for the slot at `path` (and `inner`, inside an arguments string).
#[derive(Clone, Debug, PartialEq)]
pub struct Edit {
    /// Path from the body root to the string.
    pub path: Vec<PathPart>,
    /// Path inside the parsed arguments string at `path`, if the slot is an arguments value.
    pub inner: Option<Vec<PathPart>>,
    /// The new text.
    pub text: String,
}

/// The edits inside one `arguments` string: its path, then each value's inner path and new text.
type ArgsGroup<'a> = (&'a [PathPart], Vec<(&'a [PathPart], &'a str)>);

/// Writes the edits; returns how many slots changed. A slot whose current text equals the new text is left alone,
/// and a missing slot (or one that is no longer a string) is skipped. Edits inside one `arguments` string are
/// applied together: it is parsed once and re-serialised once, as Python's
/// `json.dumps(v, separators=(",", ":"), ensure_ascii=False)` with key order kept, only when a value changed.
pub fn set_slots(body: &mut Value, edits: &[Edit]) -> usize {
    let mut changed = 0;
    // group the arguments edits by the string they live in, in first-seen order
    let mut groups: Vec<ArgsGroup<'_>> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    for e in edits {
        match &e.inner {
            None => {
                if let Some(Value::String(s)) = at_mut(body, &e.path) {
                    if *s != e.text {
                        *s = e.text.clone();
                        changed += 1;
                    }
                }
            }
            Some(inner) => {
                let key = args::path_key(&e.path);
                let n = *index.entry(key).or_insert_with(|| {
                    groups.push((&e.path, Vec::new()));
                    groups.len() - 1
                });
                groups[n].1.push((inner, &e.text));
            }
        }
    }
    for (path, items) in groups {
        let Some(Value::String(s)) = at_mut(body, path) else { continue };
        let Some(mut v) = args::parse(s) else { continue };
        // one walk for all of this string's edits (a later edit of the same value wins)
        let edits: HashMap<String, &str> = items.into_iter().map(|(inner, text)| (args::path_key(inner), text)).collect();
        let n = args::set_strings(&mut v, &edits);
        if n > 0 {
            *s = args::dump(&v);
            changed += n;
        }
    }
    changed
}

/// `body` with the string at each edit's `path` replaced, written as the proxy re-serialises a request it changed:
/// Python's `json.loads` then `json.dumps(v, separators=(",", ":"), ensure_ascii=False)`, so key order, integer
/// digits and float `repr` are the proxy's (C3 R3 CT20 / CT21: embedded hosts forward the proxy's bytes). Edits with
/// an `inner` path (an arguments value) are written inside their string as [`set_slots`] writes them. `None` when
/// Python would not read `body` the same way (a lone surrogate, nesting deeper than [`MAX_ARGS_DEPTH`]); a missing
/// slot, or one that is no longer a string, is skipped.
pub fn rewrite_body(body: &str, edits: &[Edit]) -> Option<String> {
    let mut root = args::parse(body)?;
    // the edits inside one arguments string, by that string's path, in first-seen order
    let mut groups: Vec<(&[PathPart], Vec<Edit>)> = Vec::new();
    for e in edits {
        match &e.inner {
            None => {
                if let Some(args::J::Str(s)) = args::get_mut(&mut root, &e.path) {
                    s.clone_from(&e.text);
                }
            }
            Some(inner) => {
                let edit = Edit { path: vec![PathPart::Key("a")], inner: Some(inner.clone()), text: e.text.clone() };
                match groups.iter_mut().find(|(p, _)| *p == e.path.as_slice()) {
                    Some((_, list)) => list.push(edit),
                    None => groups.push((&e.path, vec![edit])),
                }
            }
        }
    }
    for (path, list) in groups {
        let Some(args::J::Str(s)) = args::get_mut(&mut root, path) else { continue };
        let mut wrapper = json!({ "a": s.as_str() });
        if set_slots(&mut wrapper, &list) > 0 {
            if let Some(Value::String(new)) = wrapper.get("a") {
                s.clone_from(new);
            }
        }
    }
    Some(args::dump(&root))
}

#[cfg(test)]
mod rewrite_tests {
    use super::*;

    fn content(i: usize) -> Vec<PathPart> {
        vec![PathPart::Key("messages"), PathPart::Index(i), PathPart::Key("content")]
    }

    #[test]
    fn a_rewrite_keeps_key_order_numbers_and_unicode_as_python_writes_them() {
        let body = r#"{"z": 1, "messages": [{"role": "user", "content": "héllo"}], "a": 1.50, "n": 12345678901234567890, "e": 1e400}"#;
        let edits = [Edit { path: content(0), inner: None, text: "hi\n".into() }];
        assert_eq!(
            rewrite_body(body, &edits).unwrap(),
            r#"{"z":1,"messages":[{"role":"user","content":"hi\n"}],"a":1.5,"n":12345678901234567890,"e":Infinity}"#
        );
        // nothing to write: Python's re-serialisation of the same value
        assert_eq!(rewrite_body(r#"{"b": "é", "a": [1, 2]}"#, &[]).unwrap(), r#"{"b":"é","a":[1,2]}"#);
    }

    #[test]
    fn a_missing_slot_is_skipped_and_an_unreadable_body_is_none() {
        let edits = [Edit { path: vec![PathPart::Key("nope"), PathPart::Index(3)], inner: None, text: "x".into() }];
        assert_eq!(rewrite_body(r#"{"a":"b"}"#, &edits).unwrap(), r#"{"a":"b"}"#);
        assert_eq!(rewrite_body(r#"{"a":"\ud800"}"#, &[]), None);
        assert_eq!(rewrite_body("not json", &[]), None);
    }

    #[test]
    fn an_arguments_value_is_written_inside_its_string() {
        let body = r#"{"messages":[{"role":"assistant","tool_calls":[{"function":{"name":"f","arguments":"{\"q\": \"x\", \"n\": 2}"}}]}]}"#;
        let mut path = content(0);
        path.pop();
        path.extend([PathPart::Key("tool_calls"), PathPart::Index(0), PathPart::Key("function"), PathPart::Key("arguments")]);
        let edits = [Edit { path, inner: Some(vec![PathPart::Key("q")]), text: "y".into() }];
        assert_eq!(
            rewrite_body(body, &edits).unwrap(),
            r#"{"messages":[{"role":"assistant","tool_calls":[{"function":{"name":"f","arguments":"{\"q\":\"y\",\"n\":2}"}}]}]}"#
        );
    }
}
