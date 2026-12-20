//! Normalised view of a chat request (Anthropic and OpenAI shapes).

use crate::ids::canonical_uuid;
use crate::text::{self, strip_reminders};
use serde_json::Value;

/// Lower-case request header carrying the Claude Code session id.
pub const SESSION_HEADER: &str = "x-claude-code-session-id";

/// Chat role of a message. OpenAI `system`/`tool`/`developer` and anything else is `Other`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    /// A `user` message.
    User,
    /// An `assistant` message.
    Assistant,
    /// Any other role, or a malformed message.
    Other,
}

/// A `tool_use` block of an assistant message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolUse {
    /// The tool_use id.
    pub id: String,
    /// The tool name.
    pub name: String,
    /// `input.prompt` when a string.
    pub prompt: Option<String>,
    /// `input.description` when a string.
    pub description: Option<String>,
    /// `input.subagent_type` when a string.
    pub subagent_type: Option<String>,
}

impl ToolUse {
    /// The tool_use rule shared by the request view, `note_spawns` and the Python binding (which walks Python
    /// dicts with the same rules): `block.type == "tool_use"` and a string `id`; `name` and `input.prompt`,
    /// `input.description`, `input.subagent_type` only when strings (`name` is `""` otherwise).
    pub fn from_block(block: &Value) -> Option<ToolUse> {
        if block.get("type").and_then(Value::as_str) != Some("tool_use") {
            return None;
        }
        let id = block.get("id").and_then(Value::as_str)?;
        let inp = block.get("input");
        Some(ToolUse {
            id: id.to_string(),
            name: opt_str(block.get("name")).unwrap_or_default(),
            prompt: opt_str(inp.and_then(|i| i.get("prompt"))),
            description: opt_str(inp.and_then(|i| i.get("description"))),
            subagent_type: opt_str(inp.and_then(|i| i.get("subagent_type"))),
        })
    }

    /// One Responses call item as a tool use, or None when it is not a call item or has no string `call_id`.
    ///
    /// Names follow the proxy tool gate (`cc-catalog` `responses_call`): `function_call` and `custom_tool_call`
    /// use their string `name` (`""` otherwise); `local_shell_call` is `local_shell`, `shell_call` is `shell`,
    /// `apply_patch_call` is `apply_patch`. The id is `call_id` (what the matching `*_output` item answers).
    ///
    /// Privacy: only what an Anthropic `tool_use` already yields is taken: `prompt`, `description` and
    /// `subagent_type` when strings in the parsed `function_call.arguments` (a JSON string; an object is
    /// accepted). No other argument or output text is copied.
    pub fn from_responses_item(item: &Value) -> Option<ToolUse> {
        let name = match item.get("type").and_then(Value::as_str)? {
            "function_call" | "custom_tool_call" => opt_str(item.get("name")).unwrap_or_default(),
            "local_shell_call" => "local_shell".to_string(),
            "shell_call" => "shell".to_string(),
            "apply_patch_call" => "apply_patch".to_string(),
            _ => return None,
        };
        let id = item.get("call_id").and_then(Value::as_str)?;
        let args = responses_call_arguments(item);
        let field = |k: &str| opt_str(args.as_ref().and_then(|a| a.get(k)));
        Some(ToolUse {
            id: id.to_string(),
            name,
            prompt: field("prompt"),
            description: field("description"),
            subagent_type: field("subagent_type"),
        })
    }
}

/// One message of a request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MessageView {
    /// The message role.
    pub role: Role,
    /// An Anthropic `tool_result` block is present, or the message is an OpenAI `role: "tool"` message.
    pub has_tool_result: bool,
    /// Raw text pieces (the string content or the text blocks); reminders not stripped.
    pub texts: Vec<String>,
    /// `tool_use` blocks (assistant messages only). OpenAI `tool_calls` are not included.
    pub tool_uses: Vec<ToolUse>,
}

fn opt_str(v: Option<&Value>) -> Option<String> {
    v.and_then(Value::as_str).map(str::to_string)
}

impl MessageView {
    /// Build from one message value; a non-object yields an `Other` message with no content.
    pub fn from_json(msg: &Value) -> MessageView {
        let mut mv = MessageView { role: Role::Other, has_tool_result: false, texts: vec![], tool_uses: vec![] };
        let Some(obj) = msg.as_object() else { return mv };
        mv.role = match obj.get("role").and_then(Value::as_str) {
            Some("user") => Role::User,
            Some("assistant") => Role::Assistant,
            Some("tool") => {
                mv.has_tool_result = true;
                Role::Other
            }
            _ => Role::Other,
        };
        match obj.get("content") {
            Some(Value::String(s)) => mv.texts.push(s.clone()),
            Some(Value::Array(blocks)) => {
                for bv in blocks {
                    let Some(b) = bv.as_object() else { continue };
                    match b.get("type").and_then(Value::as_str) {
                        Some("text") => {
                            if let Some(t) = b.get("text").and_then(Value::as_str) {
                                mv.texts.push(t.to_string());
                            }
                        }
                        Some("tool_result") => mv.has_tool_result = true,
                        Some("tool_use") if mv.role == Role::Assistant => {
                            if let Some(tu) = ToolUse::from_block(bv) {
                                mv.tool_uses.push(tu);
                            }
                        }
                        _ => {}
                    }
                }
            }
            _ => {}
        }
        mv
    }

    /// Non-empty text pieces with reminders removed.
    pub fn stripped_texts(&self) -> Vec<String> {
        self.texts.iter().map(|t| strip_reminders(t)).filter(|t| !t.is_empty()).collect()
    }

    /// A human prompt: a user message with text and no tool result.
    pub fn is_user_text(&self) -> bool {
        self.role == Role::User && !self.has_tool_result && self.texts.iter().any(|t| !strip_reminders(t).is_empty())
    }

    /// `(kind, sender)` of a prompt (see [`text::classify_prompt`]); `None` when this is not a user text message.
    pub fn prompt_kind(&self) -> Option<(&'static str, String)> {
        self.is_user_text().then(|| text::classify_prompt(&self.stripped_texts()))
    }

    /// Title of this message (see [`text::title`]).
    pub fn title(&self) -> String {
        text::title(&self.stripped_texts())
    }
}

/// A chat request reduced to what run identity needs.
#[derive(Debug, Clone, PartialEq)]
pub struct RequestView {
    /// First valid (canonical, lower-cased) session id found in the headers.
    pub session_header: Option<String>,
    /// `metadata.user_id` when a string.
    pub user_id: Option<String>,
    /// The `model` field ("" when absent).
    pub model: String,
    /// The body has a non-empty `tools` array.
    pub is_main: bool,
    /// Every entry of `messages` (non-objects kept as `Other` so indices match the body).
    pub messages: Vec<MessageView>,
}

impl RequestView {
    /// Build from request headers and the JSON body. Never fails; malformed parts are empty.
    pub fn from_json(headers: &[(String, String)], body: &Value) -> RequestView {
        let session_header = headers
            .iter()
            .filter(|(k, _)| k.to_lowercase() == SESSION_HEADER)
            .find_map(|(_, v)| canonical_uuid(v));
        let user_id = opt_str(body.get("metadata").and_then(|m| m.get("user_id")));
        let model = opt_str(body.get("model")).unwrap_or_default();
        let is_main = body.get("tools").and_then(Value::as_array).is_some_and(|t| !t.is_empty());
        let raw = body.get("messages").and_then(Value::as_array);
        let messages = raw.map(|m| m.iter().map(MessageView::from_json).collect()).unwrap_or_default();
        RequestView { session_header, user_id, model, is_main, messages }
    }

    /// Number of user/assistant messages (trailing `system` messages are not counted).
    pub fn chat_length(&self) -> usize {
        self.messages.iter().filter(|m| matches!(m.role, Role::User | Role::Assistant)).count()
    }

    /// Index of the last user/assistant message.
    pub fn last_chat_index(&self) -> Option<usize> {
        self.messages.iter().rposition(|m| matches!(m.role, Role::User | Role::Assistant))
    }

    /// The last user/assistant message.
    pub fn last_chat(&self) -> Option<&MessageView> {
        self.last_chat_index().map(|i| &self.messages[i])
    }

    /// Number of conversation prompts in the history: `(human, agent_message)` user text messages (see
    /// [`text::is_turn_kind`]). Machine prompts (task notifications, command output, hooks, nudges, continued
    /// summaries) are not counted.
    pub fn turn_prompt_counts(&self) -> (usize, usize) {
        let (mut h, mut a) = (0, 0);
        for m in &self.messages {
            match m.prompt_kind().map(|k| k.0) {
                Some("human") => h += 1,
                Some("agent_message") => a += 1,
                _ => {}
            }
        }
        (h, a)
    }

    /// Number of conversation prompts (human plus agent_message, see [`Self::turn_prompt_counts`]).
    pub fn prompt_count(&self) -> usize {
        let (h, a) = self.turn_prompt_counts();
        h + a
    }

    /// All `tool_use` blocks of assistant messages, in order.
    pub fn tool_uses(&self) -> impl Iterator<Item = &ToolUse> {
        self.messages.iter().flat_map(|m| m.tool_uses.iter())
    }

    /// Build from an OpenAI Responses request body (Codex): the items of `input` (a string is one user prompt),
    /// or of `output` for a reply body. Never fails; a body that is not Responses-shaped (no `input`/`output`
    /// string or array) gives a view with no messages.
    ///
    /// - `message` items with role `user`/`assistant` become messages; their `input_text`/`output_text`/`text`
    ///   parts are the texts.
    /// - Call items become one assistant message each with one [`ToolUse`] (see [`ToolUse::from_responses_item`]).
    /// - `*_output` items become an `Other` message with `has_tool_result` (never a prompt).
    /// - Anything else (reasoning, malformed items, non-objects) is skipped.
    ///
    /// No headers are read (Codex sends no Claude Code session header); `user_id` is not set.
    pub fn from_responses(body: &Value) -> RequestView {
        let model = opt_str(body.get("model")).unwrap_or_default();
        let is_main = body.get("tools").and_then(Value::as_array).is_some_and(|t| !t.is_empty());
        let mut messages = vec![];
        match responses_items(body) {
            ResponsesItems::Text(s) => messages.push(MessageView {
                role: Role::User,
                has_tool_result: false,
                texts: vec![s.to_string()],
                tool_uses: vec![],
            }),
            ResponsesItems::Items(items) => {
                for it in items {
                    if let Some(m) = responses_message(it) {
                        messages.push(m);
                    }
                }
            }
            ResponsesItems::None => {}
        }
        RequestView { session_header: None, user_id: None, model, is_main, messages }
    }

    /// The tool results of a Responses body, in order: one [`ToolResult`] per `*_output` item with an id (see
    /// [`ToolResult::from_responses_item`]). Empty for a body that is not Responses-shaped.
    pub fn responses_tool_results(body: &Value) -> Vec<ToolResult> {
        match responses_items(body) {
            ResponsesItems::Items(items) => items.iter().filter_map(ToolResult::from_responses_item).collect(),
            _ => vec![],
        }
    }
}

/// Outcome of one tool call: the call id and whether it failed. Structure only: no output text is kept.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolResult {
    /// The id of the call this answers (Anthropic `tool_use_id`, Responses `call_id`).
    pub id: String,
    /// The call failed (see [`ToolResult::from_responses_item`] for the Responses rules).
    pub is_error: bool,
}

impl ToolResult {
    /// One Responses `*_output` item, or None when it is not one or has no string id. The id is `call_id`,
    /// falling back to `id` (a `local_shell_call_output` carries the call id there).
    ///
    /// `is_error` is true when any of these hold (every other case, including missing fields, is success):
    /// - any output item: `status` is `"failed"` or `"incomplete"`, or a non-null `error` field is present;
    /// - `shell_call_output`: an `output[]` chunk has `outcome.type == "timeout"`, or `outcome.type == "exit"`
    ///   with a numeric `exit_code != 0`;
    /// - `local_shell_call_output`: `output` is a JSON string (or object) whose `exit_code` is a number `!= 0`
    ///   (assumed shape);
    /// - `function_call_output` / `custom_tool_call_output`: `output` is a JSON string (or object) whose
    ///   `metadata.exit_code` is a number `!= 0` (Codex shell run as a function tool; assumed shape);
    /// - `apply_patch_call_output`: covered by `status == "failed"`.
    ///
    /// Output text is parsed only to read those numeric fields; nothing of it is returned.
    pub fn from_responses_item(item: &Value) -> Option<ToolResult> {
        let kind = item.get("type").and_then(Value::as_str)?;
        if !OUTPUT_ITEMS.contains(&kind) {
            return None;
        }
        let id = item.get("call_id").and_then(Value::as_str).or_else(|| item.get("id").and_then(Value::as_str))?;
        let status_failed = matches!(item.get("status").and_then(Value::as_str), Some("failed" | "incomplete"));
        let has_error = item.get("error").is_some_and(|e| !e.is_null());
        let nonzero = |v: Option<&Value>| v.and_then(Value::as_f64).is_some_and(|c| c != 0.0);
        let parsed_output = || match item.get("output") {
            Some(Value::String(s)) => serde_json::from_str::<Value>(s).ok(),
            Some(v @ Value::Object(_)) => Some(v.clone()),
            _ => None,
        };
        let kind_failed = match kind {
            "shell_call_output" => item.get("output").and_then(Value::as_array).is_some_and(|chunks| {
                chunks.iter().any(|c| {
                    let o = c.get("outcome");
                    match o.and_then(|o| o.get("type")).and_then(Value::as_str) {
                        Some("timeout") => true,
                        Some("exit") => nonzero(o.and_then(|o| o.get("exit_code"))),
                        _ => false,
                    }
                })
            }),
            "local_shell_call_output" => parsed_output().is_some_and(|o| nonzero(o.get("exit_code"))),
            "function_call_output" | "custom_tool_call_output" => {
                parsed_output().is_some_and(|o| nonzero(o.get("metadata").and_then(|m| m.get("exit_code"))))
            }
            _ => false,
        };
        Some(ToolResult { id: id.to_string(), is_error: status_failed || has_error || kind_failed })
    }
}

/// Responses output item types answering a client-run call.
const OUTPUT_ITEMS: [&str; 5] = [
    "function_call_output",
    "custom_tool_call_output",
    "local_shell_call_output",
    "shell_call_output",
    "apply_patch_call_output",
];

enum ResponsesItems<'a> {
    Text(&'a str),
    Items(&'a [Value]),
    None,
}

fn responses_items(body: &Value) -> ResponsesItems<'_> {
    match body.get("input").or_else(|| body.get("output")) {
        Some(Value::String(s)) => ResponsesItems::Text(s),
        Some(Value::Array(a)) => ResponsesItems::Items(a),
        _ => ResponsesItems::None,
    }
}

fn responses_message(it: &Value) -> Option<MessageView> {
    let kind = it.get("type").and_then(Value::as_str);
    if let Some(tu) = ToolUse::from_responses_item(it) {
        return Some(MessageView { role: Role::Assistant, has_tool_result: false, texts: vec![], tool_uses: vec![tu] });
    }
    if kind.is_some_and(|k| OUTPUT_ITEMS.contains(&k)) {
        return Some(MessageView { role: Role::Other, has_tool_result: true, texts: vec![], tool_uses: vec![] });
    }
    // `type` is optional on an input message (`{"role", "content"}`).
    if !matches!(kind, None | Some("message")) {
        return None;
    }
    let role = match it.get("role").and_then(Value::as_str)? {
        "user" => Role::User,
        "assistant" => Role::Assistant,
        _ => Role::Other,
    };
    let texts = match it.get("content") {
        Some(Value::String(s)) => vec![s.clone()],
        Some(Value::Array(parts)) => parts
            .iter()
            .filter(|p| matches!(p.get("type").and_then(Value::as_str), Some("input_text" | "output_text" | "text")))
            .filter_map(|p| opt_str(p.get("text")))
            .collect(),
        _ => vec![],
    };
    Some(MessageView { role, has_tool_result: false, texts, tool_uses: vec![] })
}

/// The parsed arguments of a Responses `function_call` item (`arguments` is a JSON string on the wire; an
/// object is accepted too), for structure-only consumers such as cc-rules `plan_shape`. None for any other
/// item, a missing field or arguments that are not valid JSON. The caller must not store or log the value.
pub fn responses_call_arguments(item: &Value) -> Option<Value> {
    if item.get("type").and_then(Value::as_str) != Some("function_call") {
        return None;
    }
    match item.get("arguments")? {
        Value::String(s) => serde_json::from_str(s).ok(),
        v @ Value::Object(_) => Some(v.clone()),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn openai_tool_message_is_not_a_prompt() {
        let v = RequestView::from_json(&[], &json!({"messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": null, "tool_calls": [{"id": "c1", "function": {"name": "Task"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "result"},
            {"role": "system", "content": "s"}]}));
        assert!(!v.messages[2].is_user_text());
        assert!(v.messages[2].has_tool_result);
        assert_eq!(v.tool_uses().count(), 0);
        assert_eq!(v.chat_length(), 2);
        assert_eq!(v.last_chat_index(), Some(1));
        assert_eq!(v.prompt_count(), 1);
    }

    #[test]
    fn anthropic_blocks() {
        let v = RequestView::from_json(
            &[("X-Claude-Code-Session-Id".into(), " 3F2A9C4E-1B7D-4E8A-9C0F-5D6E7A8B9C01 ".into())],
            &json!({"model": "m", "tools": [{}], "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Task",
                    "input": {"prompt": "p", "description": "d", "subagent_type": "g"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]}),
        );
        assert!(v.is_main);
        assert_eq!(v.session_header.as_deref(), Some("3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"));
        assert_eq!(v.tool_uses().next().unwrap().prompt.as_deref(), Some("p"));
        assert!(!v.messages[1].is_user_text());
    }
}
