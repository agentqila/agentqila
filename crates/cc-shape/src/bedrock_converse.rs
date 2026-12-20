//! AWS Bedrock Converse and ConverseStream (`POST /model/{modelId}/converse`, `.../converse-stream`; plan
//! `docs/superpowers/plans/2026-11-02-c3-r6p-provider-adapters.md`, P2): every text slot of a request and a reply, the
//! per-purpose views, the moderation notice, the turn test, tool events and the conversation key input.
//!
//! The wire shape (AWS Bedrock Runtime API reference, `Converse`): the model is in the URL, not the body. The body has
//! `system` (a list of `{text}`, `{guardContent}`, `{cachePoint}`), `messages` (each `{role, content: [block]}`),
//! `toolConfig` (`tools[].toolSpec`, `toolChoice`), `inferenceConfig`, `guardrailConfig`, `promptVariables`,
//! `requestMetadata` and `additionalModelRequestFields` (model specific, never read). A content block is a union of
//! `text`, `image`, `document`, `video`, `audio`, `toolUse {toolUseId, name, input}`, `toolResult {toolUseId, content,
//! status}`, `guardContent`, `cachePoint`, `reasoningContent`, `citationsContent` and `searchResult`.
//!
//! Slots, in order: `system[k].text` (`system`, compress), `system[k].guardContent.text.text` (scan only); per message
//! `i` and block `j`: `text` (`user` is `llm_call` and typed, `assistant` `llm_call`; compress); a `toolResult`'s
//! `content[n].text` (`tool`, or `agent` when the call was a `Task` / `Agent`; compress), the string values of its
//! `content[n].json` and the text of its documents (scan only); a `toolUse`'s `input` string values (`llm_call`, tool
//! input, scan only); a `document`'s `source.text`, `source.content[n].text` and `context` (scan only);
//! `guardContent.text.text`; a `searchResult`'s title and text; a `citationsContent`'s `content[n].text`. Then the
//! descriptions in `toolConfig.tools`, `promptVariables.*.text` and the `requestMetadata` values (scan only).
//! `reasoningContent` is never a slot (its signature would not survive a rewrite, as Anthropic's thinking blocks).
//! Empty strings are skipped. A reply's slots are `output.message.content[k]` text and `toolUse.input` values.
use crate::anthropic::{description_values, SUBAGENT_TOOLS};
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

fn blocks(m: &Value) -> &[Value] {
    m.get("content").and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

fn nonempty(v: Option<&Value>) -> bool {
    v.and_then(Value::as_str).is_some_and(|s| !s.is_empty())
}

/// The first `toolUse` with an id classifies it (true: a `Task` / `Agent` call), as on Anthropic.
fn agent_ids(messages: &[Value]) -> HashMap<&str, bool> {
    let mut agents: HashMap<&str, bool> = HashMap::new();
    for m in messages.iter().filter(|m| role_of(m) == "assistant") {
        for b in blocks(m) {
            let Some(u) = b.get("toolUse") else { continue };
            if let Some(id) = u.get("toolUseId").and_then(Value::as_str).filter(|i| !i.is_empty()) {
                let sub = u.get("name").and_then(Value::as_str).is_some_and(|n| SUBAGENT_TOOLS.contains(&n));
                agents.entry(id).or_insert(sub);
            }
        }
    }
    agents
}

fn slot(path: Vec<PathPart>, role: &str, source: Source, typed: bool, tool_input: bool, mode: Mode) -> Slot {
    Slot { path, inner: None, role: role.to_string(), source, typed, tool_input, mode }
}

fn with(base: &[PathPart], more: &[PathPart]) -> Vec<PathPart> {
    let mut p = base.to_vec();
    p.extend(more.iter().cloned());
    p
}

fn k(s: &'static str) -> PathPart {
    PathPart::Key(s)
}

/// The string values of the JSON at `path` (a tool's input, a `json` tool result item) as scan-only slots.
fn json_values(data: &Value, path: &[PathPart], role: &str, source: Source, tool_input: bool, out: &mut Vec<Slot>) {
    let Some(v) = at(data, path).filter(|v| v.is_object() || v.is_array()) else { return };
    let mut paths = Vec::new();
    string_slots(v, path, &mut paths);
    out.extend(
        paths
            .into_iter()
            .filter(|p| at(data, p).and_then(Value::as_str).is_some_and(|t| !t.is_empty()))
            .map(|p| slot(p, role, source, false, tool_input, Mode::ScanOnly)),
    );
}

/// A `document` block at `p`: `context`, `source.text` and the text items of `source.content`.
fn document_slots(b: &Value, p: &[PathPart], role: &str, source: Source, out: &mut Vec<Slot>) {
    let scan = |path: Vec<PathPart>| slot(path, role, source, false, false, Mode::ScanOnly);
    if nonempty(b.get("context")) {
        out.push(scan(with(p, &[k("context")])));
    }
    let Some(src) = b.get("source") else { return };
    if nonempty(src.get("text")) {
        out.push(scan(with(p, &[k("source"), k("text")])));
    }
    for (n, c) in src.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
        if nonempty(c.get("text")) {
            out.push(scan(with(p, &[k("source"), k("content"), PathPart::Index(n), k("text")])));
        }
    }
}

/// A `searchResult` block at `p`: its `title` and the `text` of each `content` item.
fn search_result_slots(b: &Value, p: &[PathPart], role: &str, source: Source, out: &mut Vec<Slot>) {
    let scan = |path: Vec<PathPart>| slot(path, role, source, false, false, Mode::ScanOnly);
    if nonempty(b.get("title")) {
        out.push(scan(with(p, &[k("title")])));
    }
    for (n, c) in b.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
        if nonempty(c.get("text")) {
            out.push(scan(with(p, &[k("content"), PathPart::Index(n), k("text")])));
        }
    }
}

/// Every request text slot, in body order (see the module docs).
pub fn slots(data: &Value) -> Vec<Slot> {
    let mut out = Vec::new();
    for (j, b) in data.get("system").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let base = [k("system"), PathPart::Index(j)];
        if nonempty(b.get("text")) {
            out.push(slot(with(&base, &[k("text")]), "system", Source::System, false, false, Mode::Compress));
        } else if nonempty(b.get("guardContent").and_then(|g| g.get("text")).and_then(|t| t.get("text"))) {
            let p = with(&base, &[k("guardContent"), k("text"), k("text")]);
            out.push(slot(p, "system", Source::System, false, false, Mode::ScanOnly));
        }
    }
    let msgs = messages(data);
    let agents = agent_ids(msgs);
    for (i, m) in msgs.iter().enumerate() {
        let role = role_of(m);
        let llm = if role == "system" { Source::System } else { Source::LlmCall };
        for (j, b) in blocks(m).iter().enumerate() {
            let base = [k("messages"), PathPart::Index(i), k("content"), PathPart::Index(j)];
            if nonempty(b.get("text")) {
                out.push(slot(with(&base, &[k("text")]), role, llm, role == "user", false, Mode::Compress));
            } else if let Some(r) = b.get("toolResult") {
                let id = r.get("toolUseId").and_then(Value::as_str).unwrap_or("");
                let source = if agents.get(id).copied().unwrap_or(false) { Source::Agent } else { Source::Tool };
                let rb = with(&base, &[k("toolResult")]);
                for (n, c) in r.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    let cp = with(&rb, &[k("content"), PathPart::Index(n)]);
                    if nonempty(c.get("text")) {
                        out.push(slot(with(&cp, &[k("text")]), role, source, false, false, Mode::Compress));
                    } else if c.get("json").is_some() {
                        json_values(data, &with(&cp, &[k("json")]), role, source, false, &mut out);
                    } else if let Some(d) = c.get("document") {
                        document_slots(d, &with(&cp, &[k("document")]), role, source, &mut out);
                    } else if let Some(s) = c.get("searchResult") {
                        search_result_slots(s, &with(&cp, &[k("searchResult")]), role, source, &mut out);
                    }
                }
            } else if let Some(u) = b.get("toolUse") {
                if u.get("input").is_some() {
                    json_values(data, &with(&base, &[k("toolUse"), k("input")]), role, Source::LlmCall, true, &mut out);
                }
            } else if let Some(d) = b.get("document") {
                document_slots(d, &with(&base, &[k("document")]), role, llm, &mut out);
            } else if nonempty(b.get("guardContent").and_then(|g| g.get("text")).and_then(|t| t.get("text"))) {
                let p = with(&base, &[k("guardContent"), k("text"), k("text")]);
                out.push(slot(p, role, llm, false, false, Mode::ScanOnly));
            } else if let Some(s) = b.get("searchResult") {
                search_result_slots(s, &with(&base, &[k("searchResult")]), role, llm, &mut out);
            } else if let Some(c) = b.get("citationsContent") {
                for (n, x) in c.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
                    if nonempty(x.get("text")) {
                        let p = with(&base, &[k("citationsContent"), k("content"), PathPart::Index(n), k("text")]);
                        out.push(slot(p, role, llm, false, false, Mode::ScanOnly));
                    }
                }
            }
        }
    }
    // tool definitions: the descriptions of each tool and its schema, written by whoever built the request
    if let Some(tools) = data.get("toolConfig").and_then(|t| t.get("tools")).filter(|t| t.is_array()) {
        let mut found = Vec::new();
        description_values(tools, &mut vec![k("toolConfig"), k("tools")], 0, &mut found);
        out.extend(found.into_iter().map(|p| slot(p, "", Source::System, false, false, Mode::ScanOnly)));
    }
    // Prompt management variables and the invocation-log metadata
    if let Some(vars) = data.get("promptVariables").and_then(Value::as_object) {
        for (name, v) in vars {
            if nonempty(v.get("text")) {
                let p = vec![k("promptVariables"), PathPart::Owned(name.clone()), k("text")];
                out.push(slot(p, "user", Source::LlmCall, false, false, Mode::ScanOnly));
            }
        }
    }
    if let Some(meta) = data.get("requestMetadata").and_then(Value::as_object) {
        for (name, v) in meta {
            if v.as_str().is_some_and(|s| !s.is_empty()) {
                let p = vec![k("requestMetadata"), PathPart::Owned(name.clone())];
                out.push(slot(p, "", Source::LlmCall, false, false, Mode::ScanOnly));
            }
        }
    }
    out
}

/// What request moderation reads: the text of user messages and tool results (user text is typed) and the input
/// values of the assistant's earlier tool calls. System text, documents and other assistant text are skipped, as on
/// the other families.
pub fn moderation_slots(data: &Value) -> Vec<Slot> {
    slots(data)
        .into_iter()
        .filter(|s| match s.role.as_str() {
            "user" => !s.tool_input && s.mode == Mode::Compress,
            "assistant" => s.tool_input,
            _ => false,
        })
        .collect()
}

/// The notice as a text block of the last user message. Nothing happens without a user message.
pub fn add_moderation_notice(data: &mut Value, text: &str) {
    let Some(msgs) = data.get_mut("messages").and_then(Value::as_array_mut) else { return };
    let Some(m) = msgs.iter_mut().rev().find(|m| role_of(m) == "user") else { return };
    if let Some(c) = m.get_mut("content").and_then(Value::as_array_mut) {
        c.push(json!({"text": text}));
    }
}

/// Whether the request starts a turn: its last message is the user's and not only tool results.
pub fn starts_turn(data: &Value) -> bool {
    let Some(last) = messages(data).last() else { return false };
    role_of(last) == "user" && blocks(last).iter().any(|b| b.get("toolResult").is_none())
}

/// The input the conversation key hashes: the first message's content (`""` when there is none).
pub fn conversation_key_input(data: &Value) -> Value {
    messages(data)
        .first()
        .and_then(Value::as_object)
        .map(|o| o.get("content").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()))
}

/// Tool starts and results in message order: assistant `toolUse` blocks and user `toolResult` blocks (failed when
/// `status` is `error`).
pub(crate) fn tool_events(data: &Value) -> Vec<ToolEvent> {
    let mut out = Vec::new();
    for (i, m) in messages(data).iter().enumerate() {
        let role = role_of(m);
        for b in blocks(m) {
            let s = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or("").to_string();
            if let (Some(u), "assistant") = (b.get("toolUse"), role) {
                out.push(ToolEvent::Start {
                    message: i,
                    id: s(u.get("toolUseId")),
                    name: s(u.get("name")),
                    input: u.get("input").cloned().unwrap_or(Value::Null),
                });
            } else if let (Some(r), "user") = (b.get("toolResult"), role) {
                let failed = r.get("status").and_then(Value::as_str) == Some("error");
                out.push(ToolEvent::Result { message: i, id: s(r.get("toolUseId")), is_error: failed });
            }
        }
    }
    out
}

/// The text slots of a whole reply: `output.message.content[k]` text, citation text and `toolUse.input` values.
pub(crate) fn reply_slots(reply: &Value) -> Vec<Slot> {
    let mut out = Vec::new();
    let msg = reply.get("output").and_then(|o| o.get("message"));
    for (n, b) in msg.map(blocks).unwrap_or(&[]).iter().enumerate() {
        let base = [k("output"), k("message"), k("content"), PathPart::Index(n)];
        let reply_slot = |p: Vec<PathPart>, tool_input: bool| slot(p, "assistant", Source::LlmCall, false, tool_input, Mode::ScanOnly);
        if nonempty(b.get("text")) {
            out.push(reply_slot(with(&base, &[k("text")]), false));
        } else if b.get("toolUse").and_then(|u| u.get("input")).is_some() {
            let mut found = Vec::new();
            json_values(reply, &with(&base, &[k("toolUse"), k("input")]), "assistant", Source::LlmCall, true, &mut found);
            out.extend(found);
        } else if let Some(c) = b.get("citationsContent") {
            for (m, x) in c.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
                if nonempty(x.get("text")) {
                    out.push(reply_slot(with(&base, &[k("citationsContent"), k("content"), PathPart::Index(m), k("text")]), false));
                }
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_text_a_tool_input_and_a_tool_result_are_slots() {
        let d = json!({
            "system": [{"text": "be brief"}],
            "messages": [
                {"role": "user", "content": [{"text": "hi"}]},
                {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "Task", "input": {"q": "x"}}}]},
                {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": "out"}], "status": "success"}}]},
            ],
            "toolConfig": {"tools": [{"toolSpec": {"name": "f", "description": "does f", "inputSchema": {"json": {}}}}]},
        });
        let s = slots(&d);
        let kinds: Vec<(&str, bool, Mode)> = s.iter().map(|x| (x.source.as_str(), x.tool_input, x.mode)).collect();
        assert_eq!(
            kinds,
            vec![
                ("system", false, Mode::Compress),
                ("llm_call", false, Mode::Compress),
                ("llm_call", true, Mode::ScanOnly),
                ("agent", false, Mode::Compress),
                ("system", false, Mode::ScanOnly),
            ]
        );
        assert!(!starts_turn(&d));
    }

    #[test]
    fn a_reply_has_text_and_tool_input_slots() {
        let r = json!({"output": {"message": {"role": "assistant", "content": [
            {"text": "ok"}, {"toolUse": {"toolUseId": "a", "name": "f", "input": {"x": "y"}}}]}}});
        assert_eq!(reply_slots(&r).len(), 2);
    }
}
