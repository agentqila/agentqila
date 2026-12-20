//! Anthropic Messages requests: the walkers the proxy's Python carries (moved unchanged from
//! `cc-embed::runtime::shape`, where the goldens prove the two agree), plus the scan-only slots (CT7) and the
//! classification of a path into a [`Slot`].
use crate::path::{at, string_slots, PathPart};
use crate::{Mode, Slot, Source};
use serde_json::{json, Value};
use std::collections::HashMap;

/// One piece of request text moderation reads (`_moderation_pieces`): where it is, whether it is a resent tool_use
/// input (`t` keys, never warned about again) and whether the user typed it.
pub struct Piece {
    /// Path from the body root: object keys and array indexes.
    pub path: Vec<PathPart>,
    /// The `t` key family (an assistant tool_use input value).
    pub tool_input: bool,
    /// The user typed it (false for tool results and tool_use inputs).
    pub typed: bool,
}

pub(crate) fn is_type(b: &Value, t: &str) -> bool {
    b.get("type").and_then(Value::as_str) == Some(t)
}

/// `cc_runs._SUBAGENT_TOOLS`: a tool_result of these tools is a sub-agent's (source `agent`).
pub const SUBAGENT_TOOLS: [&str; 2] = ["Task", "Agent"];

fn messages(data: &Value) -> &[Value] {
    data.get("messages").and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

/// RunTracker.begin: the first tool_use with an id in an assistant message classifies it (true: a Task / Agent call).
fn agent_ids(messages: &[Value]) -> HashMap<&str, bool> {
    let mut agents: HashMap<&str, bool> = HashMap::new();
    for m in messages.iter().filter(|m| m.get("role").and_then(Value::as_str) == Some("assistant")) {
        for b in m.get("content").and_then(Value::as_array).into_iter().flatten().filter(|b| is_type(b, "tool_use")) {
            if let Some(id) = b.get("id").and_then(Value::as_str).filter(|i| !i.is_empty()) {
                let sub = b.get("name").and_then(Value::as_str).is_some_and(|n| SUBAGENT_TOOLS.contains(&n));
                agents.entry(id).or_insert(sub);
            }
        }
    }
    agents
}

fn result_source(agents: &HashMap<&str, bool>, block: &Value) -> &'static str {
    let id = block.get("tool_use_id").and_then(Value::as_str).unwrap_or("");
    if agents.get(id).copied().unwrap_or(false) {
        "agent"
    } else {
        "tool"
    }
}

/// The pieces the proxy's compression loop passes through the interceptor (and so its secret guard), in its order,
/// with the guard's source: the `system` string (`system`); each message's string content (`llm_call` for user and
/// assistant, `system` for a system message, else `tool`); each text block (`system` in a system message, else
/// `llm_call`); each tool_result's string content (`agent` when the request's assistant tool_use with that id is a
/// Task / Agent call, as `RunTracker.tool_source` classifies it, else `tool`). Empty strings are skipped, as
/// `intercept_value` returns them unchecked. System blocks and list-valued tool_result content are not in the loop
/// (they are [`scan_only_slots`]).
pub fn guard_pieces(data: &Value) -> Vec<(Vec<PathPart>, &'static str)> {
    let mut out = Vec::new();
    let nonempty = |v: Option<&Value>| v.and_then(Value::as_str).is_some_and(|s| !s.is_empty());
    if nonempty(data.get("system")) {
        out.push((vec![PathPart::Key("system")], "system"));
    }
    let messages = messages(data);
    let agents = agent_ids(messages);
    for (i, msg) in messages.iter().enumerate() {
        let role = msg.get("role").and_then(Value::as_str).unwrap_or("");
        let base = [PathPart::Key("messages"), PathPart::Index(i), PathPart::Key("content")];
        match msg.get("content") {
            Some(Value::String(s)) if !s.is_empty() => {
                let source = match role {
                    "user" | "assistant" => "llm_call",
                    "system" => "system",
                    _ => "tool",
                };
                out.push((base.to_vec(), source));
            }
            Some(Value::Array(blocks)) => {
                for (j, b) in blocks.iter().enumerate() {
                    let mut p = base.to_vec();
                    p.push(PathPart::Index(j));
                    if is_type(b, "text") && nonempty(b.get("text")) {
                        p.push(PathPart::Key("text"));
                        out.push((p, if role == "system" { "system" } else { "llm_call" }));
                    } else if is_type(b, "tool_result") && nonempty(b.get("content")) {
                        p.push(PathPart::Key("content"));
                        out.push((p, result_source(&agents, b)));
                    }
                }
            }
            _ => {}
        }
    }
    out
}

/// The text of a `document` block (or a document inside a tool_result's list) at `p`: `source.data` of a `text`
/// source, or the content of a `content` source (a string, or the text items of its list). Base64, URL and file
/// sources carry no text slot.
fn document_slots(b: &Value, p: &[PathPart], source: &'static str, out: &mut Vec<(Vec<PathPart>, &'static str)>) {
    let nonempty = |v: Option<&Value>| v.and_then(Value::as_str).is_some_and(|s| !s.is_empty());
    for k in ["title", "context"] {
        if nonempty(b.get(k)) {
            let mut q = p.to_vec();
            q.push(PathPart::Key(k));
            out.push((q, source));
        }
    }
    let Some(src) = b.get("source") else { return };
    let mut q = p.to_vec();
    q.push(PathPart::Key("source"));
    if is_type(src, "text") && nonempty(src.get("data")) {
        q.push(PathPart::Key("data"));
        out.push((q, source));
    } else if is_type(src, "content") {
        q.push(PathPart::Key("content"));
        match src.get("content") {
            Some(Value::String(s)) if !s.is_empty() => out.push((q, source)),
            Some(Value::Array(items)) => {
                for (n, c) in items.iter().enumerate() {
                    if is_type(c, "text") && nonempty(c.get("text")) {
                        let mut r = q.clone();
                        r.extend([PathPart::Index(n), PathPart::Key("text")]);
                        out.push((r, source));
                    }
                }
            }
            _ => {}
        }
    }
}

/// A `search_result` block at `p`: its `title` and the `text` of each text item of its `content` (the `source` is
/// a URL).
fn search_result_slots(b: &Value, p: &[PathPart], source: &'static str, out: &mut Vec<(Vec<PathPart>, &'static str)>) {
    let nonempty = |v: Option<&Value>| v.and_then(Value::as_str).is_some_and(|s| !s.is_empty());
    if nonempty(b.get("title")) {
        let mut q = p.to_vec();
        q.push(PathPart::Key("title"));
        out.push((q, source));
    }
    for (n, c) in b.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
        if nonempty(c.get("text")) {
            let mut q = p.to_vec();
            q.extend([PathPart::Key("content"), PathPart::Index(n), PathPart::Key("text")]);
            out.push((q, source));
        }
    }
}

/// Keys whose string values are never text a person or a tool wrote: ids, types, URLs, media types, encrypted or
/// opaque payloads, timestamps, signatures, names. Everything else under a server tool's result is scanned.
pub const NEVER_TEXT_KEYS: [&str; 14] = [
    "type", "id", "tool_use_id", "url", "media_type", "encrypted_content", "encrypted_index", "file_id", "retrieved_at",
    "page_age", "signature", "cache_control", "error_code", "name",
];

/// Every non-empty string under `v` at `p` except the [`NEVER_TEXT_KEYS`] values, a `source` that is a URL string
/// and the base64 `data` of a non-text source (a server tool's result: web fetch, code execution, MCP, ...).
fn text_values(v: &Value, p: &mut Vec<PathPart>, depth: usize, out: &mut Vec<Vec<PathPart>>) {
    if depth > crate::path::MAX_DEPTH {
        return;
    }
    match v {
        Value::String(s) if !s.is_empty() => out.push(p.clone()),
        Value::Array(a) => {
            for (i, x) in a.iter().enumerate() {
                p.push(PathPart::Index(i));
                text_values(x, p, depth + 1, out);
                p.pop();
            }
        }
        Value::Object(o) => {
            let text_source = is_type(v, "text");
            for (k, x) in o {
                let skip = NEVER_TEXT_KEYS.contains(&k.as_str())
                    || (k == "source" && x.is_string())
                    || (k == "data" && !text_source);
                if !skip {
                    p.push(PathPart::Owned(k.clone()));
                    text_values(x, p, depth + 1, out);
                    p.pop();
                }
            }
        }
        _ => {}
    }
}

/// A server tool's result block (`web_fetch_tool_result`, `code_execution_tool_result`, `mcp_tool_result`, ...):
/// any block type ending in `_tool_result` other than `tool_result` itself.
fn is_server_result(b: &Value) -> bool {
    b.get("type").and_then(Value::as_str).is_some_and(|t| t != "tool_result" && t.ends_with("_tool_result"))
}

/// A tool call whose input's string values are scanned: `tool_use`, and the server-side `server_tool_use` and
/// `mcp_tool_use`.
fn is_tool_call(b: &Value) -> bool {
    matches!(b.get("type").and_then(Value::as_str), Some("tool_use" | "server_tool_use" | "mcp_tool_use"))
}

/// The `description` strings anywhere in tool definitions at `p` (each tool's own and its schema's).
pub(crate) fn description_values(v: &Value, p: &mut Vec<PathPart>, depth: usize, out: &mut Vec<Vec<PathPart>>) {
    if depth > crate::path::MAX_DEPTH {
        return;
    }
    match v {
        Value::Array(a) => {
            for (i, x) in a.iter().enumerate() {
                p.push(PathPart::Index(i));
                description_values(x, p, depth + 1, out);
                p.pop();
            }
        }
        Value::Object(o) => {
            for (k, x) in o {
                p.push(PathPart::Owned(k.clone()));
                if k == "description" && x.as_str().is_some_and(|s| !s.is_empty()) {
                    out.push(p.clone());
                } else {
                    description_values(x, p, depth + 1, out);
                }
                p.pop();
            }
        }
        _ => {}
    }
}

/// The scan-only slots (CT7), in body order after the list system prompt: text blocks of a list `system`
/// (`system`); per message block, the text items and text documents of a list-valued tool_result (`tool` or
/// `agent`, as [`guard_pieces`] classifies the result), a `document` block's text (`system` in a system message,
/// else `llm_call`) and the string values of a tool_use input (`llm_call`). These are scanned (secret guard, PII
/// redaction) but never compressed. Empty strings are skipped.
pub fn scan_only_slots(data: &Value) -> Vec<(Vec<PathPart>, &'static str)> {
    let mut out = Vec::new();
    if crate::ct_off() {
        return out; // M10: the pre-slice list had no scan-only places
    }
    let nonempty = |v: Option<&Value>| v.and_then(Value::as_str).is_some_and(|s| !s.is_empty());
    if let Some(Value::Array(blocks)) = data.get("system") {
        for (j, b) in blocks.iter().enumerate() {
            if is_type(b, "text") && nonempty(b.get("text")) {
                out.push((vec![PathPart::Key("system"), PathPart::Index(j), PathPart::Key("text")], "system"));
            }
        }
    }
    let messages = messages(data);
    let agents = agent_ids(messages);
    for (i, msg) in messages.iter().enumerate() {
        let role = msg.get("role").and_then(Value::as_str).unwrap_or("");
        let Some(blocks) = msg.get("content").and_then(Value::as_array) else { continue };
        for (j, b) in blocks.iter().enumerate() {
            let base = vec![PathPart::Key("messages"), PathPart::Index(i), PathPart::Key("content"), PathPart::Index(j)];
            if is_type(b, "tool_result") {
                let Some(items) = b.get("content").and_then(Value::as_array) else { continue };
                let source = result_source(&agents, b);
                for (n, c) in items.iter().enumerate() {
                    let mut q = base.clone();
                    q.extend([PathPart::Key("content"), PathPart::Index(n)]);
                    if is_type(c, "document") {
                        document_slots(c, &q, source, &mut out);
                    } else if is_type(c, "search_result") {
                        search_result_slots(c, &q, source, &mut out);
                    } else if nonempty(c.get("text")) {
                        // a text item, or any other item type that carries a text
                        q.push(PathPart::Key("text"));
                        out.push((q, source));
                    }
                }
            } else if is_type(b, "document") {
                document_slots(b, &base, if role == "system" { "system" } else { "llm_call" }, &mut out);
            } else if is_type(b, "search_result") {
                search_result_slots(b, &base, if role == "system" { "system" } else { "llm_call" }, &mut out);
            } else if is_server_result(b) {
                let mut p = base.clone();
                p.push(PathPart::Key("content"));
                let mut found = Vec::new();
                text_values(b.get("content").unwrap_or(&Value::Null), &mut p, 0, &mut found);
                out.extend(found.into_iter().map(|q| (q, "tool")));
            } else if is_tool_call(b) && b.get("input").is_some_and(|x| x.is_object() || x.is_array()) {
                let mut p = base.clone();
                p.push(PathPart::Key("input"));
                let mut slots = Vec::new();
                string_slots(b.get("input").unwrap_or(&Value::Null), &p, &mut slots);
                out.extend(
                    slots
                        .into_iter()
                        .filter(|s| at(data, s).and_then(Value::as_str).is_some_and(|t| !t.is_empty()))
                        .map(|s| (s, "llm_call")),
                );
            }
        }
    }
    // tool definitions: their descriptions (each tool's and its schema's), written by whoever built the request
    if let Some(tools) = data.get("tools").filter(|t| t.is_array()) {
        let mut found = Vec::new();
        description_values(tools, &mut vec![PathPart::Key("tools")], 0, &mut found);
        out.extend(found.into_iter().map(|q| (q, "system")));
    }
    out
}

/// `_moderation_pieces`: user text and tool results, and the string values of the assistant's earlier tool_use inputs.
pub fn moderation_pieces(data: &Value) -> Vec<Piece> {
    let mut out = Vec::new();
    let Some(messages) = data.get("messages").and_then(Value::as_array) else {
        return out;
    };
    for (i, msg) in messages.iter().enumerate() {
        let role = msg.get("role").and_then(Value::as_str);
        let base = [PathPart::Key("messages"), PathPart::Index(i), PathPart::Key("content")];
        if role == Some("assistant") {
            if let Some(blocks) = msg.get("content").and_then(Value::as_array) {
                for (j, b) in blocks.iter().enumerate() {
                    let input = b.get("input");
                    if is_type(b, "tool_use") && input.is_some_and(|x| x.is_object() || x.is_array()) {
                        let mut slots = Vec::new();
                        let mut p = base.to_vec();
                        p.extend([PathPart::Index(j), PathPart::Key("input")]);
                        string_slots(input.unwrap_or(&Value::Null), &p, &mut slots);
                        for s in slots {
                            if at(data, &s).and_then(Value::as_str).is_some_and(|t| !t.is_empty()) {
                                out.push(Piece { path: s, tool_input: true, typed: false });
                            }
                        }
                    }
                }
            }
            continue;
        }
        if role != Some("user") {
            continue;
        }
        match msg.get("content") {
            Some(Value::String(s)) if !s.is_empty() => out.push(Piece { path: base.to_vec(), tool_input: false, typed: true }),
            Some(Value::Array(blocks)) => {
                for (j, b) in blocks.iter().enumerate() {
                    let mut p = base.to_vec();
                    p.push(PathPart::Index(j));
                    if is_type(b, "text") && b.get("text").is_some_and(Value::is_string) {
                        p.push(PathPart::Key("text"));
                        out.push(Piece { path: p, tool_input: false, typed: true });
                    } else if is_type(b, "tool_result") && b.get("content").is_some_and(Value::is_string) {
                        p.push(PathPart::Key("content"));
                        out.push(Piece { path: p, tool_input: false, typed: false });
                    } else if is_type(b, "tool_result") {
                        if let Some(cs) = b.get("content").and_then(Value::as_array) {
                            for (n, c) in cs.iter().enumerate() {
                                if is_type(c, "text") && c.get("text").is_some_and(Value::is_string) {
                                    let mut q = p.clone();
                                    q.extend([PathPart::Key("content"), PathPart::Index(n), PathPart::Key("text")]);
                                    out.push(Piece { path: q, tool_input: false, typed: false });
                                }
                            }
                        }
                    }
                }
            }
            _ => {}
        }
    }
    out
}

/// `_add_moderation_notice`: the decision's notice as a text block of the last user message (a string content
/// becomes a one-block list first). Nothing happens without a user message.
pub fn add_moderation_notice(data: &mut Value, text: &str) {
    let Some(messages) = data.get_mut("messages").and_then(Value::as_array_mut) else {
        return;
    };
    for msg in messages.iter_mut().rev() {
        if msg.get("role").and_then(Value::as_str) != Some("user") {
            continue;
        }
        if let Some(Value::String(s)) = msg.get("content") {
            let s = s.clone();
            msg["content"] = json!([{"type": "text", "text": s}]);
        }
        if let Some(blocks) = msg.get_mut("content").and_then(Value::as_array_mut) {
            blocks.push(json!({"type": "text", "text": text}));
        }
        return;
    }
}

/// The strings the proxy tokenizes with the request vault: what its compression loop passes through the vault (the
/// system prompt string, non-empty message strings, text blocks, tool_result strings) and `_vault_tokenize_rest`
/// (text blocks of a list system prompt, tool_use inputs, text inside a tool_result's list). Thinking blocks are
/// never touched.
pub fn vault_slots(data: &Value) -> Vec<Vec<PathPart>> {
    let mut out = Vec::new();
    let nonempty = |v: Option<&Value>| v.and_then(Value::as_str).is_some_and(|s| !s.is_empty());
    match data.get("system") {
        Some(Value::String(s)) if !s.is_empty() => out.push(vec![PathPart::Key("system")]),
        _ => {}
    }
    let messages = data.get("messages").and_then(Value::as_array);
    // the compression loop first, message by message
    for (i, msg) in messages.into_iter().flatten().enumerate() {
        let base = [PathPart::Key("messages"), PathPart::Index(i), PathPart::Key("content")];
        match msg.get("content") {
            Some(Value::String(s)) if !s.is_empty() => out.push(base.to_vec()),
            Some(Value::Array(blocks)) => {
                for (j, b) in blocks.iter().enumerate() {
                    let mut p = base.to_vec();
                    p.push(PathPart::Index(j));
                    if is_type(b, "text") && nonempty(b.get("text")) {
                        p.push(PathPart::Key("text"));
                        out.push(p);
                    } else if is_type(b, "tool_result") && nonempty(b.get("content")) {
                        p.push(PathPart::Key("content"));
                        out.push(p);
                    }
                }
            }
            _ => {}
        }
    }
    // then the rest
    if let Some(Value::Array(blocks)) = data.get("system") {
        for (j, b) in blocks.iter().enumerate() {
            if is_type(b, "text") && b.get("text").is_some_and(Value::is_string) {
                out.push(vec![PathPart::Key("system"), PathPart::Index(j), PathPart::Key("text")]);
            }
        }
    }
    for (i, msg) in messages.into_iter().flatten().enumerate() {
        let Some(blocks) = msg.get("content").and_then(Value::as_array) else { continue };
        for (j, b) in blocks.iter().enumerate() {
            let base = [PathPart::Key("messages"), PathPart::Index(i), PathPart::Key("content"), PathPart::Index(j)];
            if is_type(b, "tool_use") && b.get("input").is_some_and(|x| x.is_object() || x.is_array()) {
                let mut p = base.to_vec();
                p.push(PathPart::Key("input"));
                string_slots(b.get("input").unwrap_or(&Value::Null), &p, &mut out);
            } else if is_type(b, "tool_result") {
                if let Some(cs) = b.get("content").and_then(Value::as_array) {
                    for (n, c) in cs.iter().enumerate() {
                        if is_type(c, "text") && c.get("text").is_some_and(Value::is_string) {
                            let mut q = base.to_vec();
                            q.extend([PathPart::Key("content"), PathPart::Index(n), PathPart::Key("text")]);
                            out.push(q);
                        }
                    }
                }
            }
        }
    }
    out
}

/// Whether the request starts a turn: its last message is the user's (not only tool results).
pub fn starts_turn(data: &Value) -> bool {
    let Some(last) = data.get("messages").and_then(Value::as_array).and_then(|m| m.last()) else {
        return false;
    };
    if last.get("role").and_then(Value::as_str) != Some("user") {
        return false;
    }
    match last.get("content") {
        Some(Value::String(_)) => true,
        Some(Value::Array(blocks)) => blocks.iter().any(|b| !is_type(b, "tool_result")),
        _ => false,
    }
}

/// The input the proxy's conversation key hashes: the first message's content (`""` when there is none).
pub fn conversation_key_input(data: &Value) -> Value {
    messages(data)
        .first()
        .and_then(Value::as_object)
        .map(|o| o.get("content").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()))
}

fn source_of(s: &str) -> Source {
    match s {
        "system" => Source::System,
        "llm_call" => Source::LlmCall,
        "agent" => Source::Agent,
        _ => Source::Tool,
    }
}

/// Describes the string at `path` as a [`Slot`], by where it sits: its message role (`system` for the top-level
/// prompt), its guard source, whether the user typed it (user text, not tool results or documents), whether it is a
/// tool_use input value, and its mode (the compression loop's places are `compress`, every other place
/// `scan_only`).
pub(crate) fn describe(data: &Value, agents: &HashMap<&str, bool>, path: &[PathPart]) -> Slot {
    let key = |n: usize| path.get(n).and_then(PathPart::key);
    let index = |n: usize| match path.get(n) {
        Some(PathPart::Index(i)) => Some(*i),
        _ => None,
    };
    let slot = |role: &str, source: &str, typed: bool, tool_input: bool, mode: Mode| Slot {
        path: path.to_vec(),
        inner: None,
        role: role.to_string(),
        source: source_of(source),
        typed,
        tool_input,
        mode,
    };
    if key(0) == Some("system") {
        let mode = if path.len() == 1 { Mode::Compress } else { Mode::ScanOnly };
        return slot("system", "system", false, false, mode);
    }
    if key(0) == Some("tools") {
        return slot("", "system", false, false, Mode::ScanOnly);
    }
    let msg = index(1).and_then(|i| messages(data).get(i));
    let role = msg.and_then(|m| m.get("role")).and_then(Value::as_str).unwrap_or("");
    let system_or = |other: &'static str| if role == "system" { "system" } else { other };
    if key(0) != Some("messages") || key(2) != Some("content") {
        return slot(role, "llm_call", false, false, Mode::ScanOnly);
    }
    if path.len() == 3 {
        let source = match role {
            "user" | "assistant" => "llm_call",
            "system" => "system",
            _ => "tool",
        };
        return slot(role, source, role == "user", false, Mode::Compress);
    }
    let block = index(3).and_then(|j| msg.and_then(|m| m.get("content")).and_then(|c| c.get(j)));
    let block_type = block.and_then(|b| b.get("type")).and_then(Value::as_str).unwrap_or("");
    match block_type {
        "text" if path.len() == 5 => slot(role, system_or("llm_call"), role == "user", false, Mode::Compress),
        "tool_result" => {
            let source = block.map_or("tool", |b| result_source(agents, b));
            let mode = if path.len() == 5 { Mode::Compress } else { Mode::ScanOnly };
            slot(role, source, false, false, mode)
        }
        "tool_use" | "server_tool_use" | "mcp_tool_use" => slot(role, "llm_call", false, true, Mode::ScanOnly),
        t if t.ends_with("_tool_result") => slot(role, "tool", false, false, Mode::ScanOnly),
        "document" => slot(role, system_or("llm_call"), false, false, Mode::ScanOnly),
        _ => slot(role, system_or("llm_call"), false, false, Mode::ScanOnly),
    }
}

/// Every request text slot: the compression loop's places ([`guard_pieces`], mode `compress`) then the scan-only
/// places ([`scan_only_slots`]).
pub fn slots(data: &Value) -> Vec<Slot> {
    let agents = agent_ids(messages(data));
    let mut out: Vec<Slot> = guard_pieces(data).iter().map(|(p, _)| describe(data, &agents, p)).collect();
    out.extend(scan_only_slots(data).iter().map(|(p, _)| describe(data, &agents, p)));
    out
}

/// [`moderation_pieces`] as slots.
pub(crate) fn moderation_slots(data: &Value) -> Vec<Slot> {
    let agents = agent_ids(messages(data));
    moderation_pieces(data).iter().map(|p| describe(data, &agents, &p.path)).collect()
}

/// [`vault_slots`] as slots.
pub(crate) fn vault_slot_list(data: &Value) -> Vec<Slot> {
    let agents = agent_ids(messages(data));
    vault_slots(data).iter().map(|p| describe(data, &agents, p)).collect()
}

/// Tool starts and results in message order: assistant tool_use blocks (`start`, with the input as sent) and
/// tool_result blocks (`result`, failed only on a literal `is_error: true`).
pub(crate) fn tool_events(data: &Value) -> Vec<crate::ToolEvent> {
    let mut out = Vec::new();
    for (i, msg) in messages(data).iter().enumerate() {
        let role = msg.get("role").and_then(Value::as_str);
        for b in msg.get("content").and_then(Value::as_array).into_iter().flatten() {
            let id_of = |k: &str| b.get(k).and_then(Value::as_str).unwrap_or("").to_string();
            if role == Some("assistant") && is_type(b, "tool_use") {
                let id = id_of("id");
                let name = b.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                let input = b.get("input").cloned().unwrap_or(Value::Null);
                out.push(crate::ToolEvent::Start { message: i, id, name, input });
            } else if role == Some("user") && is_type(b, "tool_result") {
                let id = id_of("tool_use_id");
                out.push(crate::ToolEvent::Result { message: i, id, is_error: b.get("is_error") == Some(&Value::Bool(true)) });
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn notices_turn_a_string_into_blocks() {
        let mut d = json!({"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "x"}]});
        add_moderation_notice(&mut d, "note");
        assert_eq!(d["messages"][0]["content"], json!([{"type": "text", "text": "hi"}, {"type": "text", "text": "note"}]));
    }
}
