//! Gemini `generateContent` / `streamGenerateContent` (Gemini API and Vertex AI publisher models, P1): every text slot,
//! the per-purpose views, the moderation notice, the turn test, tool events, the conversation key input, and the
//! reply walkers.
//!
//! Request (`GenerateContentRequest`): `systemInstruction.parts[]`, `contents[i].parts[j]`, `tools[]`. Both JSON
//! spellings of a field are read (`systemInstruction` and `system_instruction`: the proto JSON mapping accepts
//! either), so a body that uses the other spelling is scanned the same.
//!
//! Slots, in body order: the system instruction's text parts (`system`, compress); per content `i`, per part `j`:
//! `text` (a `user` or role-less content is `llm_call`, typed; `model` is `llm_call`; any other role is `tool`),
//! the string values of `functionCall.args` and `toolCall.args` (`llm_call`, tool input, scan only), the string
//! values of `functionResponse.response` (`tool`, or `agent` when the call was `Task` / `Agent`; compress) and of
//! `toolResponse.response` (`tool`, scan only), `executableCode.code` (tool input) and `codeExecutionResult.output`
//! (`tool`); a `thought` text is scan only. Then the `description` strings of the tool declarations (`system`, scan
//! only). `inlineData` and `fileData` are never read. The slot role is `user`, `assistant` (a `model` content),
//! `tool`, `system`, so request moderation selects what it selects for OpenAI chat.
//!
//! Reply (`GenerateContentResponse`): `candidates[k].content.parts[j]` the same way, all scan only; the text of a
//! `codeExecutionResult` and of a `toolResponse` is scanned and never restored (the provider produced it).
use crate::anthropic::{description_values, SUBAGENT_TOOLS};
use crate::path::{at, string_slots, PathPart};
use crate::{Mode, Slot, Source, ToolEvent};
use serde_json::{json, Value};
use std::collections::HashMap;

fn contents(data: &Value) -> impl Iterator<Item = (usize, &Value)> {
    data.get("contents").and_then(Value::as_array).into_iter().flatten().enumerate()
}

fn role_of(c: &Value) -> &str {
    match c.get("role").and_then(Value::as_str) {
        Some("") | None => "user",
        Some(r) => r,
    }
}

/// The slot role of a content: `user`, `assistant` (`model`), `tool` (`function` or other).
fn slot_role(role: &str) -> &'static str {
    match role {
        "user" => "user",
        "model" => "assistant",
        _ => "tool",
    }
}

fn parts_of(c: &Value) -> &[Value] {
    c.get("parts").and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

/// Both spellings of a part's member, camelCase first: (static key for paths, value).
fn members<'a>(part: &'a Value, names: [&'static str; 2]) -> impl Iterator<Item = (&'static str, &'a Value)> {
    names.into_iter().filter_map(move |n| part.get(n).filter(|v| v.is_object()).map(|v| (n, v)))
}

const CALL: [&str; 2] = ["functionCall", "function_call"];
const RESPONSE: [&str; 2] = ["functionResponse", "function_response"];
const EXEC: [&str; 2] = ["executableCode", "executable_code"];
const EXEC_RESULT: [&str; 2] = ["codeExecutionResult", "code_execution_result"];
const TOOL_CALL: [&str; 2] = ["toolCall", "tool_call"];
const TOOL_RESPONSE: [&str; 2] = ["toolResponse", "tool_response"];
const SYSTEM: [&str; 2] = ["systemInstruction", "system_instruction"];

fn nonempty(v: Option<&Value>) -> bool {
    v.and_then(Value::as_str).is_some_and(|s| !s.is_empty())
}

/// What a part contributes: the slot walker shared by requests (`reply: false`) and replies.
struct Ctx<'a> {
    role: &'static str,
    base: &'a [PathPart],
    reply: bool,
    typed_text: bool,
    text_source: Source,
    agent_ids: &'a HashMap<String, bool>,
}

fn push_leaves(v: &Value, path: Vec<PathPart>, mk: &dyn Fn(Vec<PathPart>) -> Slot, out: &mut Vec<Slot>) {
    let mut found = Vec::new();
    string_slots(v, &path, &mut found);
    for p in found {
        if at_nonempty(v, &path, &p) {
            out.push(mk(p));
        }
    }
}

/// The string at `p` (a path below `base`, rooted at the object `root_value` found at `base`) is not empty.
fn at_nonempty(root_value: &Value, base: &[PathPart], p: &[PathPart]) -> bool {
    at(root_value, &p[base.len()..]).and_then(Value::as_str).is_some_and(|s| !s.is_empty())
}

fn part_slots(part: &Value, j: usize, ctx: &Ctx<'_>, out: &mut Vec<Slot>) {
    let mut base = ctx.base.to_vec();
    base.push(PathPart::Index(j));
    let mk = |path: Vec<PathPart>, source: Source, typed: bool, tool_input: bool, mode: Mode, role: &'static str| Slot {
        path,
        inner: None,
        role: role.to_string(),
        source,
        typed,
        tool_input,
        mode,
    };
    let thought = part.get("thought").and_then(Value::as_bool).unwrap_or(false);
    if nonempty(part.get("text")) {
        let mut p = base.clone();
        p.push(PathPart::Key("text"));
        let mode = if ctx.reply || thought { Mode::ScanOnly } else { Mode::Compress };
        out.push(mk(p, ctx.text_source, ctx.typed_text, false, mode, ctx.role));
    }
    for (name, call) in members(part, CALL).chain(members(part, TOOL_CALL)) {
        if let Some(args) = call.get("args").filter(|a| a.is_object() || a.is_array()) {
            let mut p = base.clone();
            p.extend([PathPart::Key(name), PathPart::Key("args")]);
            let role = if ctx.reply { "assistant" } else { ctx.role };
            push_leaves(args, p, &|q| mk(q, Source::LlmCall, false, true, Mode::ScanOnly, role), out);
        }
    }
    for (name, resp) in members(part, RESPONSE) {
        let fname = resp.get("name").and_then(Value::as_str).unwrap_or("");
        let id = resp.get("id").and_then(Value::as_str).unwrap_or("");
        let agent = ctx.agent_ids.get(id).copied().unwrap_or(false) || SUBAGENT_TOOLS.contains(&fname);
        let source = if agent { Source::Agent } else { Source::Tool };
        if let Some(r) = resp.get("response").filter(|r| r.is_object() || r.is_array()) {
            let mut p = base.clone();
            p.extend([PathPart::Key(name), PathPart::Key("response")]);
            let mode = if ctx.reply { Mode::ScanNoRestore } else { Mode::Compress };
            push_leaves(r, p, &|q| mk(q, source, false, false, mode, "tool"), out);
        }
    }
    for (name, resp) in members(part, TOOL_RESPONSE) {
        if let Some(r) = resp.get("response").filter(|r| r.is_object() || r.is_array()) {
            let mut p = base.clone();
            p.extend([PathPart::Key(name), PathPart::Key("response")]);
            let mode = if ctx.reply { Mode::ScanNoRestore } else { Mode::ScanOnly };
            push_leaves(r, p, &|q| mk(q, Source::Tool, false, false, mode, "tool"), out);
        }
    }
    for (name, code) in members(part, EXEC) {
        if nonempty(code.get("code")) {
            let mut p = base.clone();
            p.extend([PathPart::Key(name), PathPart::Key("code")]);
            let role = if ctx.reply { "assistant" } else { ctx.role };
            out.push(mk(p, Source::LlmCall, false, !ctx.reply, Mode::ScanOnly, role));
        }
    }
    for (name, res) in members(part, EXEC_RESULT) {
        if nonempty(res.get("output")) {
            let mut p = base.clone();
            p.extend([PathPart::Key(name), PathPart::Key("output")]);
            let mode = if ctx.reply { Mode::ScanNoRestore } else { Mode::ScanOnly };
            out.push(mk(p, Source::Tool, false, false, mode, "tool"));
        }
    }
}

/// The ids of the calls that were `Task` / `Agent` calls (true), by `functionCall.id`.
fn agent_ids(data: &Value) -> HashMap<String, bool> {
    let mut agents = HashMap::new();
    for (_, c) in contents(data) {
        for part in parts_of(c) {
            for (_, call) in members(part, CALL) {
                if let Some(id) = call.get("id").and_then(Value::as_str).filter(|i| !i.is_empty()) {
                    let name = call.get("name").and_then(Value::as_str).unwrap_or("");
                    agents.entry(id.to_string()).or_insert(SUBAGENT_TOOLS.contains(&name));
                }
            }
        }
    }
    agents
}

/// Every request text slot, in body order (see the module docs).
pub fn slots(data: &Value) -> Vec<Slot> {
    let mut out = Vec::new();
    let agents = agent_ids(data);
    for key in SYSTEM {
        if let Some(sys) = data.get(key).filter(|s| s.is_object()) {
            let base = [PathPart::Key(key), PathPart::Key("parts")];
            for (j, part) in parts_of(sys).iter().enumerate() {
                if nonempty(part.get("text")) {
                    let mut p = base.to_vec();
                    p.extend([PathPart::Index(j), PathPart::Key("text")]);
                    out.push(Slot {
                        path: p,
                        inner: None,
                        role: "system".into(),
                        source: Source::System,
                        typed: false,
                        tool_input: false,
                        mode: Mode::Compress,
                    });
                }
            }
        }
    }
    for (i, c) in contents(data) {
        let role = role_of(c);
        let source = match role {
            "user" | "model" => Source::LlmCall,
            _ => Source::Tool,
        };
        let base = [PathPart::Key("contents"), PathPart::Index(i), PathPart::Key("parts")];
        let ctx = Ctx { role: slot_role(role), base: &base, reply: false, typed_text: role == "user", text_source: source, agent_ids: &agents };
        for (j, part) in parts_of(c).iter().enumerate() {
            part_slots(part, j, &ctx, &mut out);
        }
    }
    if let Some(defs) = data.get("tools").filter(|t| t.is_array()) {
        let mut found = Vec::new();
        description_values(defs, &mut vec![PathPart::Key("tools")], 0, &mut found);
        out.extend(found.into_iter().map(|p| Slot {
            path: p,
            inner: None,
            role: String::new(),
            source: Source::System,
            typed: false,
            tool_input: false,
            mode: Mode::ScanOnly,
        }));
    }
    out
}

/// What request moderation reads: user text (typed), tool results and the argument values of the model's calls, as
/// for OpenAI chat.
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

/// The moderation notice as a text part of the last user content. Nothing happens without one.
pub fn add_moderation_notice(data: &mut Value, text: &str) {
    let Some(list) = data.get_mut("contents").and_then(Value::as_array_mut) else { return };
    let Some(c) = list.iter_mut().rev().find(|c| role_of(c) == "user") else { return };
    match c.get_mut("parts").and_then(Value::as_array_mut) {
        Some(parts) => parts.push(json!({"text": text})),
        None => c["parts"] = json!([{"text": text}]),
    }
}

/// Whether the request starts a turn: its last content is the user's and not only function responses.
pub fn starts_turn(data: &Value) -> bool {
    let Some(last) = data.get("contents").and_then(Value::as_array).and_then(|a| a.last()) else { return false };
    if role_of(last) != "user" {
        return false;
    }
    let parts = parts_of(last);
    parts.is_empty() || parts.iter().any(|p| RESPONSE.iter().all(|n| p.get(*n).is_none()))
}

/// The input the conversation key hashes: the parts of the first content (`""` when there is none).
pub fn conversation_key_input(data: &Value) -> Value {
    data.get("contents")
        .and_then(Value::as_array)
        .and_then(|a| a.first())
        .and_then(Value::as_object)
        .map(|o| o.get("parts").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()))
}

/// Tool starts (each `functionCall` part of a content) and results (each `functionResponse` part), in content order.
/// A call or response without an `id` has the id `""`; a result is never an error (Gemini has no flag).
pub(crate) fn tool_events(data: &Value) -> Vec<ToolEvent> {
    let mut out = Vec::new();
    let s = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or("").to_string();
    for (i, c) in contents(data) {
        for part in parts_of(c) {
            for (_, call) in members(part, CALL) {
                out.push(ToolEvent::Start {
                    message: i,
                    id: s(call.get("id")),
                    name: s(call.get("name")),
                    input: call.get("args").cloned().unwrap_or(Value::Null),
                });
            }
            for (_, resp) in members(part, RESPONSE) {
                out.push(ToolEvent::Result { message: i, id: s(resp.get("id")), is_error: false });
            }
        }
    }
    out
}

/// The tool calls a reply issues: (id, name, args) per `functionCall` part of every candidate.
pub fn reply_tool_calls(reply: &Value) -> Vec<(String, String, Value)> {
    let s = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or("").to_string();
    let mut out = Vec::new();
    for cand in reply.get("candidates").and_then(Value::as_array).into_iter().flatten() {
        for part in cand.get("content").map(parts_of).unwrap_or(&[]) {
            for (_, call) in members(part, CALL) {
                out.push((s(call.get("id")), s(call.get("name")), call.get("args").cloned().unwrap_or_else(|| json!({}))));
            }
        }
    }
    out
}

/// The text slots of a whole reply (see the module docs): every candidate's parts, scan only.
pub fn reply_slots(reply: &Value) -> Vec<Slot> {
    let mut out = Vec::new();
    let agents = HashMap::new();
    for (k, cand) in reply.get("candidates").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let Some(content) = cand.get("content").filter(|c| c.is_object()) else { continue };
        let base = [PathPart::Key("candidates"), PathPart::Index(k), PathPart::Key("content"), PathPart::Key("parts")];
        let ctx = Ctx { role: "assistant", base: &base, reply: true, typed_text: false, text_source: Source::LlmCall, agent_ids: &agents };
        for (j, part) in parts_of(content).iter().enumerate() {
            part_slots(part, j, &ctx, &mut out);
        }
    }
    out
}

/// Whether a reply slot path is inside a model-issued tool input (`...args...`): the index of the `args` key.
pub fn args_index(path: &[PathPart]) -> Option<usize> {
    path.iter().position(|p| p.key() == Some("args"))
}

/// What a Gemini request path asks for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Method {
    /// `:generateContent`.
    Generate,
    /// `:streamGenerateContent` with `alt=sse` (the form both SDKs use).
    Stream,
    /// `:countTokens`.
    Count,
}

/// A recognised Gemini route: the model (or endpoint / tuned model) id from the path and the method.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Route {
    /// The id after `models/`, `tunedModels/` or `endpoints/` (percent-escapes left as sent).
    pub model: String,
    /// The method.
    pub method: Method,
}

/// The route of `path` (with or without its `?query`), behind any prefix: Gemini API
/// `/v1beta/models/{m}:generateContent`, Vertex `/v1/projects/{p}/locations/{l}/publishers/google/models/{m}:...`.
/// `None` for anything else, for a publisher other than `google`, and for `:streamGenerateContent` without `alt=sse`
/// (a JSON-array stream this family does not read), so the caller refuses it `unsupported_path`.
pub fn route(path: &str) -> Option<Route> {
    let (p, query) = path.split_once('?').unwrap_or((path, ""));
    let p = p.trim_end_matches('/');
    let (head, method) = p.rsplit_once(':')?;
    let method = match method {
        "generateContent" => Method::Generate,
        "streamGenerateContent" => Method::Stream,
        "countTokens" => Method::Count,
        _ => return None,
    };
    if method == Method::Stream && !query.split('&').any(|q| q == "alt=sse") {
        return None;
    }
    let segs: Vec<&str> = head.split('/').collect();
    let n = segs.len();
    if n < 2 || segs[n - 1].is_empty() {
        return None;
    }
    if !matches!(segs[n - 2], "models" | "tunedModels" | "endpoints") {
        return None;
    }
    // a Vertex partner model (`publishers/anthropic/models/...`) is another API
    if let Some(i) = segs.iter().position(|s| *s == "publishers") {
        if segs.get(i + 1) != Some(&"google") {
            return None;
        }
    }
    Some(Route { model: segs[n - 1].to_string(), method })
}

/// Whether a `:countTokens` body wraps the request (`generateContentRequest`), which this reader does not walk.
pub fn count_wraps_request(data: &Value) -> bool {
    data.get("generateContentRequest").is_some() || data.get("generate_content_request").is_some()
}
