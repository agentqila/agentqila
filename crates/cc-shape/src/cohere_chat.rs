//! Cohere v2 chat requests (`POST /v2/chat`, P3): every text slot, the per-purpose views derived from it, the
//! moderation notice, the turn test, tool events and the conversation key input. Read against the public API
//! reference and the `cohere` / `cohere-ai` SDK types (2026-11-02).
//!
//! The shape is close to OpenAI chat: `messages` with a `role` (`system`, `user`, `assistant`, `tool`), `tools`
//! (`{type: "function", function: {name, description, parameters}}`), an assistant's `tool_calls` (`function.arguments`
//! is a JSON string) and a `tool` message answering by `tool_call_id`. The differences this module reads:
//!
//! - `content` is a string or a list of blocks: `text` (`text`), `thinking` (`thinking`, assistant), `image_url`
//!   (never touched) and, in a `tool` message, `document` (`document.data`, a string-to-any map: its string values);
//! - an assistant message may carry `tool_plan` (the model's plan before it calls tools) and `citations` (`text` and
//!   the `sources` it cites: a `document` or a `tool_output`, whose string values are scanned);
//! - top-level `documents` (RAG): each item a string, or an object whose `data` map's string values are the text.
//!
//! Sources: `system` gives `system`; `user` gives `llm_call` (typed); `assistant` gives `llm_call`; `tool` gives `tool`,
//! or `agent` when it answers a `Task` / `Agent` call (by `tool_call_id`); documents and citation sources are `rag`.
//! Content text and string documents are `compress`, except documents (`scan_only`: retrieved evidence is never
//! rewritten); `thinking`, `tool_plan`, citations, document data and tool arguments are `scan_only`.
use crate::anthropic::SUBAGENT_TOOLS;
use crate::path::{at, string_slots, PathPart};
use crate::{Mode, Slot, Source, ToolEvent};
use serde_json::{json, Value};
use std::collections::HashMap;

fn messages(data: &Value) -> &[Value] {
    data.get("messages").and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

fn role_of(m: &Value) -> &str {
    m.get("role").and_then(Value::as_str).unwrap_or("")
}

fn nonempty(v: Option<&Value>) -> bool {
    v.and_then(Value::as_str).is_some_and(|s| !s.is_empty())
}

fn agent_ids(messages: &[Value]) -> HashMap<&str, bool> {
    let mut agents: HashMap<&str, bool> = HashMap::new();
    for m in messages.iter().filter(|m| role_of(m) == "assistant") {
        for c in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten() {
            if let Some(id) = c.get("id").and_then(Value::as_str).filter(|i| !i.is_empty()) {
                let name = c.get("function").and_then(|f| f.get("name")).and_then(Value::as_str);
                agents.entry(id).or_insert(name.is_some_and(|n| SUBAGENT_TOOLS.contains(&n)));
            }
        }
    }
    agents
}

fn source_of(m: &Value, agents: &HashMap<&str, bool>) -> Source {
    match role_of(m) {
        "system" | "developer" => Source::System,
        "user" | "assistant" => Source::LlmCall,
        "tool" => {
            let id = m.get("tool_call_id").and_then(Value::as_str).unwrap_or("");
            if agents.get(id).copied().unwrap_or(false) {
                Source::Agent
            } else {
                Source::Tool
            }
        }
        _ => Source::Tool,
    }
}

fn plain(path: Vec<PathPart>, role: &str, source: Source, typed: bool, mode: Mode) -> Slot {
    Slot { path, inner: None, role: role.to_string(), source, typed, tool_input: false, mode }
}

fn push(base: &[PathPart], more: &[PathPart]) -> Vec<PathPart> {
    let mut p = base.to_vec();
    p.extend(more.iter().cloned());
    p
}

/// Every string value of a JSON value at `base` as scan-only slots of `source`.
fn string_values(root: &Value, base: Vec<PathPart>, role: &str, source: Source, out: &mut Vec<Slot>) {
    let Some(v) = at(root, &base) else { return };
    match v {
        Value::String(s) if !s.is_empty() => out.push(plain(base, role, source, false, Mode::ScanOnly)),
        Value::Object(_) | Value::Array(_) => {
            let mut found = Vec::new();
            string_slots(v, &base, &mut found);
            for p in found {
                if nonempty(at(root, &p)) {
                    out.push(plain(p, role, source, false, Mode::ScanOnly));
                }
            }
        }
        _ => {}
    }
}

/// The text slots of one message (or reply message) `m` at `base`: content blocks, `tool_plan`, tool call
/// arguments and cited sources. `root` is the whole body (paths are read from it).
pub(crate) fn message_slots(root: &Value, m: &Value, base: &[PathPart], source: Source, typed: bool, out: &mut Vec<Slot>) {
    let role = role_of(m);
    let content = push(base, &[PathPart::Key("content")]);
    match m.get("content") {
        Some(Value::String(s)) if !s.is_empty() => out.push(plain(content, role, source, typed, Mode::Compress)),
        Some(Value::Array(parts)) => {
            for (j, part) in parts.iter().enumerate() {
                let at_j = push(&content, &[PathPart::Index(j)]);
                match part.get("type").and_then(Value::as_str) {
                    Some("text") if nonempty(part.get("text")) => {
                        out.push(plain(push(&at_j, &[PathPart::Key("text")]), role, source, typed, Mode::Compress));
                    }
                    Some("thinking") if nonempty(part.get("thinking")) => {
                        out.push(plain(push(&at_j, &[PathPart::Key("thinking")]), role, Source::LlmCall, false, Mode::ScanOnly));
                    }
                    Some("document") => {
                        string_values(root, push(&at_j, &[PathPart::Key("document"), PathPart::Key("data")]), role, Source::Rag, out);
                    }
                    _ => {}
                }
            }
        }
        _ => {}
    }
    if nonempty(m.get("tool_plan")) {
        out.push(plain(push(base, &[PathPart::Key("tool_plan")]), role, Source::LlmCall, false, Mode::ScanOnly));
    }
    for (j, c) in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten().enumerate() {
        if let Some(a) = c.get("function").and_then(|f| f.get("arguments")).and_then(Value::as_str) {
            let q = push(base, &[PathPart::Key("tool_calls"), PathPart::Index(j), PathPart::Key("function"), PathPart::Key("arguments")]);
            crate::openai_chat::argument_slots(a, &q, role, out);
        }
    }
    for (k, c) in m.get("citations").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let ck = push(base, &[PathPart::Key("citations"), PathPart::Index(k)]);
        if nonempty(c.get("text")) {
            out.push(plain(push(&ck, &[PathPart::Key("text")]), role, Source::LlmCall, false, Mode::ScanOnly));
        }
        for (s, src) in c.get("sources").and_then(Value::as_array).into_iter().flatten().enumerate() {
            let sk = push(&ck, &[PathPart::Key("sources"), PathPart::Index(s)]);
            for field in ["document", "tool_output"] {
                if src.get(field).is_some() {
                    string_values(root, push(&sk, &[PathPart::Key(field)]), role, Source::Rag, out);
                }
            }
        }
    }
}

/// Every request text slot, in message order, then the documents and tool definitions (see the module docs).
pub fn slots(data: &Value) -> Vec<Slot> {
    let messages = messages(data);
    let agents = agent_ids(messages);
    let mut out = Vec::new();
    for (i, m) in messages.iter().enumerate() {
        let base = [PathPart::Key("messages"), PathPart::Index(i)];
        message_slots(data, m, &base, source_of(m, &agents), role_of(m) == "user", &mut out);
    }
    // RAG documents: a string, or an object with a `data` map
    for (i, d) in data.get("documents").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let at_i = [PathPart::Key("documents"), PathPart::Index(i)];
        match d {
            Value::String(s) if !s.is_empty() => out.push(plain(at_i.to_vec(), "", Source::Rag, false, Mode::ScanOnly)),
            Value::Object(o) if o.contains_key("data") => {
                string_values(data, push(&at_i, &[PathPart::Key("data")]), "", Source::Rag, &mut out);
            }
            _ => {}
        }
    }
    if let Some(defs) = data.get("tools").filter(|t| t.is_array()) {
        let mut found = Vec::new();
        crate::anthropic::description_values(defs, &mut vec![PathPart::Key("tools")], 0, &mut found);
        out.extend(found.into_iter().map(|p| plain(p, "", Source::System, false, Mode::ScanOnly)));
    }
    out
}

/// What request moderation reads: user content (typed), `tool` messages (tool output) and the argument values of
/// assistant tool calls (tool input), as on OpenAI chat.
pub fn moderation_slots(data: &Value) -> Vec<Slot> {
    slots(data)
        .into_iter()
        .filter(|s| match s.role.as_str() {
            "user" | "tool" => !s.tool_input,
            "assistant" => s.tool_input,
            _ => false,
        })
        .collect()
}

/// The moderation notice as a text block of the last user message (a string content becomes
/// `[{type: "text", text: s}, notice]`). Nothing happens without a user message.
pub fn add_moderation_notice(data: &mut Value, text: &str) {
    let Some(messages) = data.get_mut("messages").and_then(Value::as_array_mut) else { return };
    let Some(msg) = messages.iter_mut().rev().find(|m| role_of(m) == "user") else { return };
    if let Some(Value::String(s)) = msg.get("content") {
        let s = s.clone();
        msg["content"] = json!([{"type": "text", "text": s}]);
    }
    if let Some(parts) = msg.get_mut("content").and_then(Value::as_array_mut) {
        parts.push(json!({"type": "text", "text": text}));
    }
}

/// Whether the request starts a turn: its last message is a `user` message.
pub fn starts_turn(data: &Value) -> bool {
    messages(data).last().is_some_and(|m| role_of(m) == "user")
}

/// The input the conversation key hashes: the content of the first message that is not `system` (`""` when none).
pub fn conversation_key_input(data: &Value) -> Value {
    messages(data)
        .iter()
        .find(|m| !matches!(m.get("role").and_then(Value::as_str), Some("system" | "developer")))
        .and_then(Value::as_object)
        .map(|o| o.get("content").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()))
}

/// Tool starts and results in message order: each assistant `tool_calls` entry is a start (arguments parsed, or the
/// raw string when they do not parse); each `tool` message is a result (Cohere has no error flag).
pub(crate) fn tool_events(data: &Value) -> Vec<ToolEvent> {
    let mut out = Vec::new();
    let s = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or("").to_string();
    for (i, m) in messages(data).iter().enumerate() {
        match role_of(m) {
            "assistant" => {
                for c in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten() {
                    let f = c.get("function");
                    let input = match f.and_then(|f| f.get("arguments")) {
                        Some(Value::String(t)) => serde_json::from_str(t).unwrap_or_else(|_| Value::String(t.clone())),
                        Some(other) => other.clone(),
                        None => Value::Null,
                    };
                    out.push(ToolEvent::Start { message: i, id: s(c.get("id")), name: s(f.and_then(|f| f.get("name"))), input });
                }
            }
            "tool" => out.push(ToolEvent::Result { message: i, id: s(m.get("tool_call_id")), is_error: false }),
            _ => {}
        }
    }
    out
}

/// The text slots of a whole reply: the `message` of a `/v2/chat` reply (content blocks, `tool_plan`, tool call
/// arguments, citations). Every one is role `assistant`, `llm_call`, not typed and `scan_only`.
pub fn reply_slots(reply: &Value) -> Vec<Slot> {
    let Some(m) = reply.get("message").filter(|m| m.is_object()) else { return Vec::new() };
    let mut found = Vec::new();
    message_slots(reply, m, &[PathPart::Key("message")], Source::LlmCall, false, &mut found);
    found
        .into_iter()
        .map(|s| Slot { role: "assistant".into(), mode: if s.mode == Mode::Compress { Mode::ScanOnly } else { s.mode }, ..s })
        .collect()
}
