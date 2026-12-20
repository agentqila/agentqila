//! OpenAI Chat Completions requests (`/v1/chat/completions`, CT6): every text slot, the per-purpose views derived
//! from it, the moderation notice, the turn test, tool events and the conversation key input.
//!
//! Slots, per message `i`, in order: `content` as a string, or the `text` of each `{type: "text"}` part of a list
//! (`image_url`, `input_audio` and `file` parts are never touched); `refusal`; the string values of each
//! `tool_calls[j].function.arguments` (a JSON string, parsed; one opaque slot when it does not parse) and of a
//! legacy `function_call.arguments`. `name` fields are not slots. Empty strings are skipped.
//!
//! Sources: `system` and `developer` give `system`; `user` gives `llm_call` (typed); `assistant` gives `llm_call`;
//! `tool` and `function` give `tool`, or `agent` when the message answers a `Task` / `Agent` call (by
//! `tool_call_id`, or by `name` for a legacy `function` message); any other role gives `tool`. Arguments are
//! `llm_call` tool inputs. Content, text parts and refusals are `compress`; arguments are `scan_only` (CT7).
use crate::anthropic::SUBAGENT_TOOLS;
use crate::args;
use crate::path::{at, PathPart};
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

/// The first `tool_calls` entry with an id classifies it (true: a `Task` / `Agent` call), as on Anthropic.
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
        "function" => {
            let name = m.get("name").and_then(Value::as_str).unwrap_or("");
            if SUBAGENT_TOOLS.contains(&name) {
                Source::Agent
            } else {
                Source::Tool
            }
        }
        _ => Source::Tool,
    }
}

/// The slots of one `arguments` string at `path`: its non-empty string values, or the whole string when it does
/// not parse.
pub(crate) fn argument_slots(text: &str, path: &[PathPart], role: &str, out: &mut Vec<Slot>) {
    let slot = |inner: Option<Vec<PathPart>>| Slot {
        path: path.to_vec(),
        inner,
        role: role.to_string(),
        source: Source::LlmCall,
        typed: false,
        tool_input: true,
        mode: Mode::ScanOnly,
    };
    match args::parse(text) {
        Some(v) => {
            let mut inner = Vec::new();
            args::string_paths(&v, &mut Vec::new(), &mut inner);
            out.extend(inner.into_iter().map(|p| slot(Some(p))));
        }
        None if !text.is_empty() => out.push(slot(None)),
        None => {}
    }
}

/// The text slots of one message (or reply message) `m` at `base`: content, text parts, refusal, tool call
/// arguments. `source` and `typed` apply to the content, parts and refusal.
pub(crate) fn message_slots(m: &Value, base: &[PathPart], source: Source, typed: bool, out: &mut Vec<Slot>) {
    let role = role_of(m);
    let text = |path: Vec<PathPart>| Slot {
        path,
        inner: None,
        role: role.to_string(),
        source,
        typed,
        tool_input: false,
        mode: Mode::Compress,
    };
    let mut p = base.to_vec();
    p.push(PathPart::Key("content"));
    match m.get("content") {
        Some(Value::String(s)) if !s.is_empty() => out.push(text(p.clone())),
        Some(Value::Array(parts)) => {
            for (j, part) in parts.iter().enumerate() {
                let kind = part.get("type").and_then(Value::as_str);
                if kind == Some("text") && nonempty(part.get("text")) {
                    let mut q = p.clone();
                    q.extend([PathPart::Index(j), PathPart::Key("text")]);
                    out.push(text(q));
                } else if kind == Some("refusal") && nonempty(part.get("refusal")) {
                    // an assistant refusal part: scanned, never compressed
                    let mut q = p.clone();
                    q.extend([PathPart::Index(j), PathPart::Key("refusal")]);
                    out.push(Slot { mode: Mode::ScanOnly, ..text(q) });
                }
            }
        }
        _ => {}
    }
    if nonempty(m.get("refusal")) {
        let mut q = base.to_vec();
        q.push(PathPart::Key("refusal"));
        out.push(text(q));
    }
    for (j, c) in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten().enumerate() {
        if let Some(a) = c.get("function").and_then(|f| f.get("arguments")).and_then(Value::as_str) {
            let mut q = base.to_vec();
            q.extend([PathPart::Key("tool_calls"), PathPart::Index(j), PathPart::Key("function"), PathPart::Key("arguments")]);
            argument_slots(a, &q, role, out);
        }
        // a custom tool's call: its input is free text (not JSON), one opaque slot
        if nonempty(c.get("custom").and_then(|f| f.get("input"))) {
            let mut q = base.to_vec();
            q.extend([PathPart::Key("tool_calls"), PathPart::Index(j), PathPart::Key("custom"), PathPart::Key("input")]);
            out.push(Slot {
                path: q,
                inner: None,
                role: role.to_string(),
                source: Source::LlmCall,
                typed: false,
                tool_input: true,
                mode: Mode::ScanOnly,
            });
        }
    }
    if let Some(a) = m.get("function_call").and_then(|f| f.get("arguments")).and_then(Value::as_str) {
        let mut q = base.to_vec();
        q.extend([PathPart::Key("function_call"), PathPart::Key("arguments")]);
        argument_slots(a, &q, role, out);
    }
}

/// Every request text slot, in message order (see the module docs).
pub fn slots(data: &Value) -> Vec<Slot> {
    if crate::ct_off() {
        return pre_slice_slots(data);
    }
    let messages = messages(data);
    let agents = agent_ids(messages);
    let mut out = Vec::new();
    for (i, m) in messages.iter().enumerate() {
        let base = [PathPart::Key("messages"), PathPart::Index(i)];
        message_slots(m, &base, source_of(m, &agents), role_of(m) == "user", &mut out);
    }
    let extra = |path: Vec<PathPart>, source: Source| Slot {
        path,
        inner: None,
        role: String::new(),
        source,
        typed: false,
        tool_input: false,
        mode: Mode::ScanOnly,
    };
    // Predicted Outputs: `prediction.content`, a string or text parts (scanned, never compressed)
    match data.get("prediction").and_then(|p| p.get("content")) {
        Some(Value::String(s)) if !s.is_empty() => {
            out.push(extra(vec![PathPart::Key("prediction"), PathPart::Key("content")], Source::LlmCall));
        }
        Some(Value::Array(parts)) => {
            for (j, part) in parts.iter().enumerate() {
                if nonempty(part.get("text")) {
                    let path = vec![PathPart::Key("prediction"), PathPart::Key("content"), PathPart::Index(j), PathPart::Key("text")];
                    out.push(extra(path, Source::LlmCall));
                }
            }
        }
        _ => {}
    }
    // tool definitions (`tools`, legacy `functions`): their descriptions, the tool's and its schema's
    for key in ["tools", "functions"] {
        if let Some(defs) = data.get(key).filter(|t| t.is_array()) {
            let mut found = Vec::new();
            let root = if key == "tools" { PathPart::Key("tools") } else { PathPart::Key("functions") };
            crate::anthropic::description_values(defs, &mut vec![root], 0, &mut found);
            out.extend(found.into_iter().map(|p| extra(p, Source::System)));
        }
    }
    out
}

/// M10 (`CC_CT_OFF=1`, `ct-off` builds only): the pre-slice OpenAI list. Before this slice OpenAI chat was not
/// compressed and only the last user message was scanned: that message, scan only, and nothing else (no history,
/// tool messages, tool call arguments, refusals, predictions or tool definitions).
fn pre_slice_slots(data: &Value) -> Vec<Slot> {
    let messages = messages(data);
    let Some(last) = messages.last().filter(|m| role_of(m) == "user") else { return vec![] };
    let base = [PathPart::Key("messages"), PathPart::Index(messages.len() - 1)];
    let mut out = Vec::new();
    message_slots(last, &base, Source::LlmCall, true, &mut out);
    out.retain(|s| !s.tool_input && s.mode == Mode::Compress);
    out.iter_mut().for_each(|s| s.mode = Mode::ScanOnly);
    out
}

/// What request moderation reads (CT15): user content and text parts (typed), `tool` / `function` messages (tool
/// output) and the argument values of assistant tool calls (tool input). `system`, `developer` and other assistant
/// text are skipped, as Anthropic's `system` is.
pub fn moderation_slots(data: &Value) -> Vec<Slot> {
    slots(data)
        .into_iter()
        .filter(|s| match s.role.as_str() {
            "user" | "tool" | "function" => !s.tool_input,
            "assistant" => s.tool_input,
            _ => false,
        })
        .collect()
}

/// `_add_moderation_notice` for OpenAI (CT15): the notice as a text part of the last user message (a string
/// content becomes `[{type: "text", text: s}, notice]`). Nothing happens without a user message.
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

/// The input the conversation key hashes (CT17): the content of the first message whose role is not `system` or
/// `developer` (`""` when there is none or it has no content).
pub fn conversation_key_input(data: &Value) -> Value {
    messages(data)
        .iter()
        .find(|m| !matches!(m.get("role").and_then(Value::as_str), Some("system" | "developer")))
        .and_then(Value::as_object)
        .map(|o| o.get("content").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()))
}

/// Tool starts and results in message order (CT18): each assistant `tool_calls` entry is a start (its arguments
/// parsed, or the raw string when they do not parse); each `tool` message is a result (never an error: OpenAI has
/// no flag).
pub(crate) fn tool_events(data: &Value) -> Vec<ToolEvent> {
    let mut out = Vec::new();
    let s = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or("").to_string();
    for (i, m) in messages(data).iter().enumerate() {
        match role_of(m) {
            "assistant" => {
                for c in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten() {
                    let f = c.get("function");
                    let raw = f.and_then(|f| f.get("arguments"));
                    let input = match raw {
                        Some(Value::String(t)) => serde_json::from_str(t).unwrap_or_else(|_| Value::String(t.clone())),
                        Some(other) => other.clone(),
                        None => Value::Null,
                    };
                    out.push(ToolEvent::Start {
                        message: i,
                        id: s(c.get("id")),
                        name: s(f.and_then(|f| f.get("name"))),
                        input,
                    });
                }
            }
            "tool" => out.push(ToolEvent::Result { message: i, id: s(m.get("tool_call_id")), is_error: false }),
            _ => {}
        }
    }
    out
}

/// The text at a slot whose path ends in an `arguments` string, read through `inner`.
pub(crate) fn argument_text(data: &Value, path: &[PathPart], inner: &[PathPart]) -> Option<String> {
    let text = at(data, path)?.as_str()?;
    match args::get(&args::parse(text)?, inner)? {
        args::J::Str(s) => Some(s.clone()),
        _ => None,
    }
}
