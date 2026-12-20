//! Compression of a whole request body (C3 R3 wider context types, CT20 / CT21): the walk over a body's
//! compression slots ([`cc_shape::compress_slots`]) that embedded hosts run instead of a walker of their own, and
//! the per-slot items the proxy's OpenAI branch passes to its interceptor in the same order.
//!
//! Every slot goes through [`crate::process::process`] with what the proxy's loop gives the interceptor for the
//! same place: its guard source, its name (which decides whether word-level substitution may run), the task (the
//! last user text) for tool and sub-agent output, and the reuse scope (resent history keeps the bytes it was first
//! sent with). The body is re-serialised only when a slot changed, as the proxy writes it
//! ([`cc_shape::rewrite_body`]); an unchanged body is `None` (the host forwards its original bytes).
//!
//! The secret guard runs before this (embedded: in `pre`), so a slot it withheld (its block marker) is never
//! compressed, and compression never decides what is withheld: a failure here leaves the body unchanged.

use crate::budget::Budgets;
use crate::process::{process_many, ProcessRequest};
use cc_shape::{Edit, Family, PathPart, Slot, Source};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// The names whose text is never reworded (the interceptor's `_PROTECTED_NAMES`).
const PROTECTED_NAMES: [&str; 9] = [
    "system_prompt",
    "skills",
    "tool_schemas",
    "response_schema",
    "user_message",
    "assistant_response",
    "user",
    "assistant",
    "system",
];

/// One compression slot as the proxy's interceptor sees it.
#[derive(Clone, Debug, PartialEq)]
pub struct Item {
    /// The slot (path, role, guard source).
    pub slot: Slot,
    /// The interceptor's name for it (`system_prompt`, `user_message`, a role, a tool's name, ...).
    pub name: String,
    /// The slot is tool or sub-agent output, compressed against the request's task.
    pub task: bool,
    /// Its position in the proxy's record-once book (`system`, `m3`, `m3.1`, `m3.refusal`).
    pub position: String,
    /// Tool or sub-agent output: the originating tool's own name (`None` when the call that made it is not in the
    /// request, or for any other slot). The grant check reads this, never the display `name`.
    pub tool: Option<String>,
}

/// Whether word-level substitution may run for `source` and `name` (the interceptor's `_process_kwargs` rule).
pub fn lossy_ok(source: &str, name: &str) -> bool {
    !matches!(source, "tool" | "system") && !PROTECTED_NAMES.contains(&name)
}

fn messages(body: &Value) -> &[Value] {
    body.get("messages").and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

fn str_at<'a>(v: &'a Value, key: &str) -> &'a str {
    v.get(key).and_then(Value::as_str).unwrap_or("")
}

/// `cc_runs._classify`: a tool call's display name (a sub-agent by its `subagent_type`, else its `description`).
fn display_name(name: &str, input: Option<&Value>) -> String {
    if cc_shape::anthropic::SUBAGENT_TOOLS.contains(&name) {
        let label = input.and_then(|i| {
            [i.get("subagent_type"), i.get("description")]
                .into_iter()
                .flatten()
                .find(|v| !v.is_null() && v.as_str() != Some(""))
        });
        return match label {
            Some(Value::String(s)) => s.clone(),
            Some(other) => other.to_string(),
            None => name.to_string(),
        };
    }
    if name.is_empty() { "tool".into() } else { name.into() }
}

/// The tool name of every tool call id in the request (first call with an id wins, as the tracker records it).
fn tool_names(family: Family, body: &Value) -> Vec<(String, String, String)> {
    let mut out: Vec<(String, String, String)> = Vec::new();
    let mut put = |id: &str, name: String, raw: &str| {
        if !id.is_empty() && !out.iter().any(|(i, _, _)| i == id) {
            out.push((id.to_string(), name, raw.to_string()));
        }
    };
    for m in messages(body).iter().filter(|m| str_at(m, "role") == "assistant") {
        match family {
            Family::Gemini => {}
            Family::Anthropic => {
                for b in m.get("content").and_then(Value::as_array).into_iter().flatten() {
                    if str_at(b, "type") == "tool_use" {
                        let raw = b.get("name").and_then(Value::as_str).unwrap_or("");
                        put(str_at(b, "id"), display_name(if raw.is_empty() { "tool" } else { raw }, b.get("input")), raw);
                    }
                }
            }
            Family::BedrockConverse => {
                for b in m.get("content").and_then(Value::as_array).into_iter().flatten() {
                    if let Some(u) = b.get("toolUse") {
                        let raw = u.get("name").and_then(Value::as_str).unwrap_or("");
                        put(str_at(u, "toolUseId"), display_name(if raw.is_empty() { "tool" } else { raw }, u.get("input")), raw);
                    }
                }
            }
            Family::OpenaiChat | Family::OpenaiResponses | Family::CohereChat => {
                for c in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten() {
                    let f = c.get("function");
                    let name = f.and_then(|f| f.get("name")).and_then(Value::as_str).unwrap_or("tool");
                    let args = f.and_then(|f| f.get("arguments")).and_then(Value::as_str);
                    let input = args.and_then(|a| serde_json::from_str::<Value>(a).ok());
                    put(str_at(c, "id"), display_name(name, input.as_ref()), f.and_then(|f| f.get("name")).and_then(Value::as_str).unwrap_or(""));
                }
            }
        }
    }
    out
}

fn index(p: Option<&PathPart>) -> Option<usize> {
    match p {
        Some(PathPart::Index(i)) => Some(*i),
        _ => None,
    }
}

/// The compression slots of `body` in the order the proxy's loop visits them, with the interceptor's names.
pub fn items(family: Family, body: &Value) -> Vec<Item> {
    if family == Family::OpenaiResponses {
        return responses_items(body);
    }
    if family == Family::Gemini {
        return gemini_items(body);
    }
    let msgs = messages(body);
    let tools = tool_names(family, body);
    let tool_of = |id: &str| tools.iter().find(|(i, _, _)| i == id).map_or_else(|| "tool".to_string(), |(_, n, _)| n.clone());
    // the originating tool's own name; an id the request does not explain stays `None` (never taken as granted)
    let raw_of = |id: &str| tools.iter().find(|(i, _, _)| i == id).map(|(_, _, r)| r.clone()).filter(|r| !r.is_empty());
    cc_shape::compress_slots(family, body)
        .into_iter()
        .map(|slot| {
            let p = &slot.path;
            let source = slot.source;
            let tool_like = matches!(source, Source::Tool | Source::Agent);
            if p.first().and_then(PathPart::key) == Some("system") {
                return Item { slot, name: "system_prompt".into(), task: false, position: "system".into(), tool: None };
            }
            let i = index(p.get(1)).unwrap_or(0);
            let msg = msgs.get(i).unwrap_or(&Value::Null);
            let role = str_at(msg, "role");
            let whole = p.len() == 3 && p.get(2).and_then(PathPart::key) == Some("content");
            let refusal = p.len() == 3 && p.get(2).and_then(PathPart::key) == Some("refusal");
            let part = index(p.get(3));
            let position = match (refusal, part) {
                (true, _) => format!("m{i}.refusal"),
                (false, Some(j)) => format!("m{i}.{j}"),
                (false, None) => format!("m{i}"),
            };
            let named = |name: &str| name.to_string();
            let mut tool: Option<String> = None;
            let (name, task) = match family {
                Family::BedrockConverse => {
                    // a text block is a whole message's part; a tool result's text is the tool's output
                    let id = part
                        .and_then(|j| msg.get("content").and_then(|c| c.get(j)))
                        .and_then(|b| b.get("toolResult"))
                        .map_or("", |r| str_at(r, "toolUseId"));
                    if tool_like {
                        tool = raw_of(id);
                        (tool_of(id), true)
                    } else {
                        let name = match role {
                            "user" => "user_message".to_string(),
                            "assistant" => "assistant_response".to_string(),
                            other => named(other),
                        };
                        (name, false)
                    }
                }
                Family::Anthropic => {
                    if whole {
                        let name = match role {
                            "user" => "user_message".to_string(),
                            "assistant" => "assistant_response".to_string(),
                            "system" => "system".to_string(),
                            other => named(other),
                        };
                        (name, false)
                    } else {
                        let block = part.and_then(|j| msg.get("content").and_then(|c| c.get(j))).unwrap_or(&Value::Null);
                        if str_at(block, "type") == "tool_result" {
                            tool = raw_of(str_at(block, "tool_use_id"));
                            (tool_of(str_at(block, "tool_use_id")), true)
                        } else {
                            (named(role), false)
                        }
                    }
                }
                Family::Gemini => (named(role), false),
                Family::OpenaiChat | Family::OpenaiResponses | Family::CohereChat => {
                    let tool_name = || match role {
                        "function" => display_name(str_at(msg, "name"), None),
                        _ => tool_of(str_at(msg, "tool_call_id")),
                    };
                    if tool_like {
                        tool = match role {
                            "function" => Some(str_at(msg, "name").to_string()).filter(|n| !n.is_empty()),
                            _ => raw_of(str_at(msg, "tool_call_id")),
                        };
                        (tool_name(), true)
                    } else if refusal {
                        ("assistant_response".to_string(), false)
                    } else if whole {
                        let name = match role {
                            "user" => "user_message".to_string(),
                            "assistant" => "assistant_response".to_string(),
                            "system" | "developer" => "system_prompt".to_string(),
                            other => named(other),
                        };
                        (name, false)
                    } else {
                        (named(role), false)
                    }
                }
            };
            Item { slot, name, task, position, tool }
        })
        .collect()
}

/// The compression slots of a Gemini body, named as the chat slots are: the system instruction `system_prompt`, a
/// user / model text part `user_message` / `assistant_response`, the values of a `functionResponse` the name of the
/// function it answers (a tool output, `task`). Positions: `system`, `m<i>.<j>`.
fn gemini_items(body: &Value) -> Vec<Item> {
    let list = body.get("contents").and_then(Value::as_array).map_or(&[][..], Vec::as_slice);
    cc_shape::compress_slots(Family::Gemini, body)
        .into_iter()
        .map(|slot| {
            let p = &slot.path;
            if matches!(p.first().and_then(PathPart::key), Some("systemInstruction" | "system_instruction")) {
                return Item { slot, name: "system_prompt".into(), task: false, position: "system".into(), tool: None };
            }
            let i = index(p.get(1)).unwrap_or(0);
            let j = index(p.get(3)).unwrap_or(0);
            let position = format!("m{i}.{j}");
            let part = list.get(i).and_then(|c| c.get("parts")).and_then(|ps| ps.get(j)).unwrap_or(&Value::Null);
            let call = ["functionResponse", "function_response"].iter().find_map(|k| part.get(*k)).filter(|r| r.is_object());
            if let Some(r) = call {
                let raw = str_at(r, "name");
                let tool = Some(raw.to_string()).filter(|n| !n.is_empty());
                return Item { slot, name: display_name(raw, None), task: true, position, tool };
            }
            let role = list.get(i).map_or("user", |c| match str_at(c, "role") {
                "" => "user",
                r => r,
            });
            let name = match role {
                "user" => "user_message".to_string(),
                "model" => "assistant_response".to_string(),
                other => other.to_string(),
            };
            Item { slot, name, task: false, position, tool: None }
        })
        .collect()
}

/// The compression slots of a Responses body (C3 R4 RA39), named as the chat slots are: `instructions` and
/// `system` / `developer` messages `system_prompt`, a whole user / assistant message `user_message` /
/// `assistant_response`, a content part its role, a tool output the name of the call it answers (`call_id`). Record-once
/// positions: `input` (a string input), `i<k>`, `i<k>.<j>` (a part or output element), `instructions`.
fn responses_items(body: &Value) -> Vec<Item> {
    let list = body.get("input").and_then(Value::as_array).map_or(&[][..], Vec::as_slice);
    // call id -> (display name, raw name) of the first call with it, as chat
    let mut calls: Vec<(String, String, String)> = Vec::new();
    for it in list {
        if matches!(str_at(it, "type"), "function_call" | "custom_tool_call") {
            let id = str_at(it, "call_id");
            if id.is_empty() || calls.iter().any(|(i, _, _)| i == id) {
                continue;
            }
            let raw = str_at(it, "name");
            let input = it.get("arguments").and_then(Value::as_str).and_then(|a| serde_json::from_str::<Value>(a).ok());
            calls.push((id.to_string(), display_name(if raw.is_empty() { "tool" } else { raw }, input.as_ref()), raw.to_string()));
        }
    }
    cc_shape::compress_slots(Family::OpenaiResponses, body)
        .into_iter()
        .map(|slot| {
            let p = &slot.path;
            let first = p.first().and_then(PathPart::key).unwrap_or("");
            if first == "instructions" {
                return Item { slot, name: "system_prompt".into(), task: false, position: "instructions".into(), tool: None };
            }
            let Some(i) = index(p.get(1)) else {
                // a string `input`
                return Item { slot, name: "user_message".into(), task: false, position: "input".into(), tool: None };
            };
            let item = list.get(i).unwrap_or(&Value::Null);
            let position = match p.get(3).and_then(|x| index(Some(x))) {
                Some(j) => format!("i{i}.{j}"),
                None => format!("i{i}"),
            };
            let (name, task, tool) = if matches!(slot.source, Source::Tool | Source::Agent) {
                let id = str_at(item, "call_id");
                let found = calls.iter().find(|(c, _, _)| c == id);
                let name = found.map_or_else(|| "tool".to_string(), |(_, n, _)| n.clone());
                (name, true, found.map(|(_, _, r)| r.clone()).filter(|r| !r.is_empty()))
            } else {
                let role = str_at(item, "role");
                let whole = p.len() == 3 && p.get(2).and_then(PathPart::key) == Some("content");
                let name = match (whole, role) {
                    (true, "user") => "user_message".to_string(),
                    (true, "assistant") => "assistant_response".to_string(),
                    (_, "system" | "developer") => "system_prompt".to_string(),
                    (_, other) => other.to_string(),
                };
                (name, false, None)
            };
            Item { slot, name, task, position, tool }
        })
        .collect()
}

/// [`task_text`] of a request of `family`: for Responses the string `input`, else the last user message item's text
/// (its string `content`, or first non-empty `input_text` part).
pub fn task_text_for(family: Family, body: &Value) -> String {
    match family {
        Family::BedrockConverse => return converse_task_text(body),
        Family::Gemini => return gemini_task_text(body),
        Family::OpenaiResponses => {}
        _ => return task_text(body),
    }
    match body.get("input") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(list)) => {
            for m in list.iter().rev() {
                let msg = m.is_object() && matches!(m.get("type").and_then(Value::as_str), None | Some("message"));
                if !msg || str_at(m, "role") != "user" {
                    continue;
                }
                match m.get("content") {
                    Some(Value::String(s)) => return s.clone(),
                    Some(Value::Array(parts)) => {
                        let t = parts.iter().find_map(|b| {
                            (str_at(b, "type") == "input_text").then(|| str_at(b, "text")).filter(|t| !t.is_empty())
                        });
                        if let Some(t) = t {
                            return t.to_string();
                        }
                    }
                    _ => {}
                }
            }
            String::new()
        }
        _ => String::new(),
    }
}

/// Converse: the last `user` message with a non-empty `{"text"}` block and no `toolResult` block; its text blocks
/// joined by a newline (blocks are untyped, so [`task_text`] cannot read them). `""` when there is none.
fn converse_task_text(body: &Value) -> String {
    for m in messages(body).iter().rev() {
        let Some(blocks) = m.get("content").and_then(Value::as_array) else { continue };
        if str_at(m, "role") != "user" || blocks.iter().any(|b| b.get("toolResult").is_some()) {
            continue;
        }
        let texts: Vec<&str> = blocks.iter().map(|b| str_at(b, "text")).filter(|t| !t.is_empty()).collect();
        if !texts.is_empty() {
            return texts.join("\n");
        }
    }
    String::new()
}

/// Gemini: the last `contents[]` entry whose role is `user` or absent, with a non-empty `text` part and no
/// `functionResponse` part; its texts joined by a newline. `""` when there is none.
fn gemini_task_text(body: &Value) -> String {
    let list = body.get("contents").and_then(Value::as_array).map_or(&[][..], Vec::as_slice);
    for c in list.iter().rev() {
        if !matches!(c.get("role").and_then(Value::as_str), None | Some("") | Some("user")) {
            continue;
        }
        let Some(parts) = c.get("parts").and_then(Value::as_array) else { continue };
        if parts.iter().any(|p| p.get("functionResponse").is_some() || p.get("function_response").is_some()) {
            continue;
        }
        let texts: Vec<&str> = parts.iter().map(|p| str_at(p, "text")).filter(|t| !t.is_empty()).collect();
        if !texts.is_empty() {
            return texts.join("\n");
        }
    }
    String::new()
}

/// The task tool output is compressed against: the text of the current human turn's prompt (`cc_runs::text::turn_task`,
/// the rule the proxy's Anthropic loop applies through `runs_turn_task`: reminder-stripped, machine prompts and tool
/// results skipped, a prompt's text blocks joined with a newline); `""` when the history has no human prompt.
pub fn task_text(body: &Value) -> String {
    let views: Vec<cc_runs::view::MessageView> = messages(body).iter().map(cc_runs::view::MessageView::from_json).collect();
    cc_runs::text::turn_task(&views, false).0
}

/// How [`compress_body`] compresses.
#[derive(Clone, Debug)]
pub struct Options {
    /// `O0`..`O3`.
    pub level: String,
    /// The reuse scope (the call's conversation): an item's first result is reused for its later copies.
    pub reuse_scope: Option<String>,
    /// Model name, for the cost estimate only.
    pub model: String,
    /// Dictionary and shorthand substitution where the slot allows it (the interceptor's `compression_dict`).
    pub dict: bool,
    /// The compiler's safety scan (off by default: the guard ran before compression).
    pub safety: bool,
    /// The workspace's context budgets (CT25); `None`: the defaults.
    pub budgets: Option<Budgets>,
}

impl Default for Options {
    fn default() -> Self {
        Options { level: "O2".into(), reuse_scope: None, model: String::new(), dict: true, safety: false, budgets: None }
    }
}

/// What [`compress_body`] did.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Compressed {
    /// The re-serialised body, or `None` when no slot changed (or it could not be written: see `error`).
    pub body: Option<String>,
    /// Compression slots visited (non-empty, not withheld).
    pub slots: usize,
    /// Slots whose text changed.
    pub changed: usize,
    /// Estimated tokens of the visited slots before and after.
    pub tokens_before: u64,
    /// See `tokens_before`.
    pub tokens_after: u64,
    /// Why the body was left unchanged although slots changed (`bad_body`, `reserialise`), else `None`.
    pub error: Option<&'static str>,
    /// The visited slots by context kind (CT28): items and estimated input tokens. Content-free; sorted by kind.
    pub kinds: BTreeMap<&'static str, KindCount>,
    /// Visited slots over their budget (`budget_hit`).
    pub budget_hits: usize,
    /// What each compression stage did over the visited slots (see [`STAGES`]); content-free numbers.
    pub stages: BTreeMap<&'static str, StageStat>,
}

/// The compression stages a request's slots pass through, in pipeline order (the proxy's trace components).
pub const STAGES: [&str; 6] = ["json_toon", "html_extract", "log_collapse", "bm25_select", "dictionary", "compiler"];

/// One stage over a request's visited slots, folded as the proxy's trace rows fold them
/// (`trace_content.aggregate_content`): slots seen, the strongest action, and the tokens in and out over the slots
/// where the stage applied.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StageStat {
    /// Slots that reached the stage.
    pub items: u64,
    /// Slots the stage changed.
    pub applied: u64,
    /// The strongest action any slot had: error, blocked, applied, warned, passed, skipped.
    pub action: &'static str,
    /// Estimated tokens in and out over the applied slots.
    pub tokens_before: u64,
    /// See `tokens_before`.
    pub tokens_after: u64,
    /// Wall milliseconds the stage spent (the sum over slots; cached results cost 0).
    pub ms: f64,
}

fn rank(a: &str) -> u8 {
    match a {
        "error" => 0,
        "blocked" => 1,
        "applied" => 2,
        "warned" => 3,
        "passed" => 4,
        _ => 5,
    }
}

/// Folds one slot's outcome of every stage into `acc` (the rules of `trace_content._rust_outcomes`).
fn fold_stages(acc: &mut BTreeMap<&'static str, StageStat>, source: &str, lossy: bool, r: &crate::process::ProcessOutput) {
    let reverted = r.never_grow_reverted;
    let t0 = u64::from(r.tokens_before_extract);
    let t1 = t0.saturating_sub(u64::from(r.tokens_saved_by_extract));
    let applied_extract = match r.extract_applied {
        "toon" => Some("json_toon"),
        "html_extract" => Some("html_extract"),
        "log_collapse" => Some("log_collapse"),
        _ => None,
    };
    let ct = r.content_type;
    let mut put = |c: &'static str, action: &'static str, before: u64, after: u64, ms: f64| {
        let st = acc.entry(c).or_default();
        st.items += 1;
        st.ms += ms;
        if st.action.is_empty() || rank(action) < rank(st.action) {
            st.action = action;
        }
        if action == "applied" {
            st.applied += 1;
            st.tokens_before += before;
            st.tokens_after += after;
        }
    };
    let rv = |a: &'static str| if reverted && a == "applied" { "passed" } else { a };
    for (comp, wants) in [("json_toon", Some("json")), ("html_extract", Some("html")), ("log_collapse", None)] {
        if applied_extract == Some(comp) {
            put(comp, rv("applied"), t0, t1, r.extract_ms);
        } else if comp == "log_collapse" {
            let a = if source != "tool" || matches!(ct, "code" | "json" | "html") { "skipped" } else { "passed" };
            put(comp, a, 0, 0, 0.0);
        } else if Some(ct) == wants {
            put(comp, "passed", 0, 0, 0.0);
        } else {
            put(comp, "skipped", 0, 0, 0.0);
        }
    }
    let t2 = t1.saturating_sub(u64::from(r.tokens_saved_by_select));
    if r.select_applied {
        put("bm25_select", rv("applied"), t1, t2, r.select_ms);
    } else {
        let why = r.select_skip;
        let a = if why.starts_with("under") || why == "no gain" { "passed" } else { "skipped" };
        put("bm25_select", a, 0, 0, r.select_ms);
    }
    let dsaved = u64::from(r.tokens_saved_by_dict) + u64::from(r.tokens_saved_by_shorthand);
    let t3 = t2.saturating_sub(dsaved);
    let dms = r.dict_ms + r.shorthand_ms;
    if !lossy {
        put("dictionary", "skipped", 0, 0, 0.0);
    } else if dsaved > 0 {
        put("dictionary", rv("applied"), t2, t3, dms);
    } else {
        put("dictionary", "passed", 0, 0, dms);
    }
    let method = r.compile_method.as_str();
    let csaved = u64::from(r.tokens_saved_by_compile);
    if matches!(source, "tool" | "agent") && matches!(method, "passthrough" | "scan_only") {
        put("compiler", "skipped", 0, 0, r.compile_ms);
    } else if method == "scan_only" {
        put("compiler", "skipped", 0, 0, r.compile_ms);
    } else if reverted {
        put("compiler", "passed", 0, 0, r.compile_ms);
    } else if csaved > 0 {
        put("compiler", "applied", t3, t3.saturating_sub(csaved), r.compile_ms);
    } else if method.ends_with("_fallback") {
        put("compiler", "error", 0, 0, r.compile_ms);
    } else {
        put("compiler", "passed", 0, 0, r.compile_ms);
    }
}

/// Items and tokens of one context kind.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct KindCount {
    /// Slots of the kind.
    pub items: u64,
    /// Their estimated input tokens.
    pub tokens: u64,
}

/// The default reuse scope of an embedded call: its workspace and the conversation key of its body (the proxy's
/// key, so `cache_control` never moves it).
pub fn embedded_scope(family: Family, body: &Value, workspace: &str) -> String {
    let conv = cc_runs::ids::conversation_key(&cc_shape::conversation_key_input(family, body));
    let clean = |s: &str| s.replace(['\u{1f}', '\u{1e}'], "");
    format!("embedded:{}\u{1e}{}", clean(workspace), conv)
}

/// Compresses every compression slot of `body` (see the module docs).
pub fn compress_body(family: Family, body: &str, opts: &Options) -> Compressed {
    let Ok(value) = serde_json::from_str::<Value>(body) else {
        return Compressed { error: Some("bad_body"), ..Compressed::default() };
    };
    if !value.is_object() {
        return Compressed::default();
    }
    let items = items(family, &value);
    let slots: Vec<Slot> = items.iter().map(|i| i.slot.clone()).collect();
    let texts = cc_shape::slot_texts(&value, &slots);
    let task = task_text_for(family, &value);
    let mut visited: Vec<(&Item, String)> = Vec::new();
    for (item, text) in items.iter().zip(texts) {
        let Some(text) = text.filter(|t| !t.is_empty()) else { continue };
        if text.starts_with(cc_safety::secret_guard::BLOCK_PREFIX) {
            continue; // withheld by the guard: sent as the marker, never compressed
        }
        visited.push((item, text));
    }
    let reqs: Vec<ProcessRequest> = visited
        .iter()
        .map(|(item, text)| {
            let source = item.slot.source.as_str();
            let lossy = opts.dict && lossy_ok(source, &item.name);
            ProcessRequest {
                text,
                source_type: source,
                source_name: &item.name,
                level: &opts.level,
                dict_compress_enabled: lossy,
                shorthand_enabled: lossy,
                safety_enabled: opts.safety,
                model: &opts.model,
                redact_pii: false,
                task: item.task.then_some(task.as_str()),
                reuse_scope: opts.reuse_scope.as_deref(),
                budgets: opts.budgets.as_ref(),
            }
        })
        .collect();
    let outs = process_many(&reqs, 0);
    let mut out = Compressed { slots: visited.len(), ..Compressed::default() };
    let mut edits = Vec::new();
    for ((item, text), r) in visited.iter().zip(outs) {
        out.tokens_before += u64::from(r.input_tokens);
        out.tokens_after += u64::from(r.output_tokens);
        let k = out.kinds.entry(r.kind).or_default();
        k.items += 1;
        k.tokens += u64::from(r.input_tokens);
        out.budget_hits += usize::from(r.budget_hit);
        let src = item.slot.source.as_str();
        fold_stages(&mut out.stages, src, opts.dict && lossy_ok(src, &item.name), &r);
        if r.output != *text {
            edits.push(Edit { path: item.slot.path.clone(), inner: None, text: r.output });
        }
    }
    out.changed = edits.len();
    if edits.is_empty() {
        return out;
    }
    match cc_shape::rewrite_body(body, &edits) {
        Some(b) => out.body = Some(b),
        None => out.error = Some("reserialise"),
    }
    out
}

/// The content-free facts the rule engine reads about a request (`ContextFacts`): visited slots by context kind
/// (items and estimated tokens), and the tool outputs whose tool is not granted. One function for every host, so a
/// rule on a fact decides the same way in the proxy and embedded.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ContextSummary {
    /// Visited slots by context kind.
    pub kinds: BTreeMap<&'static str, KindCount>,
    /// Tool or sub-agent output slots whose tool is not granted (fail closed, see [`context_summary`]).
    pub ungranted: u64,
    /// The ungranted slots by the originating tool's name (`-`: the name could not be resolved). Sorted.
    pub ungranted_tools: BTreeMap<String, u64>,
    /// Binary documents in the request (Anthropic `document` blocks with a base64 source; OpenAI `file` parts with
    /// inline data), as `cc-attach`'s descriptors see them (CT27). They are never extracted or changed in part 1;
    /// extraction moves to R5 with attachments.
    pub document_binary: u64,
    /// A Responses request's state facts (C3 R4 RA10, RA14); `None` on any other API.
    pub responses: Option<cc_shape::responses::RequestFacts>,
    /// A Responses request's built-in tool facts (C3 R4 RA29, RA31, RA35); `None` on any other API.
    pub builtin: Option<cc_shape::responses::BuiltinFacts>,
}

/// Binary documents in `body`: the occurrences `cc-attach` describes as a `document` / `file` / `input_file` block
/// whose bytes are inline (base64 or a data URL). Content-free; the body is not changed.
pub fn count_document_binary(family: Family, body: &Value) -> u64 {
    // The fingerprint keys are not read here, so any fixed key will do.
    let keys = cc_attach::observe::Keys::new(&[0u8; 32]);
    // the wire API group comes from the family table (one place), not from a branch here
    let api = cc_policy::providers::family_info(family.as_str()).map_or("openai", |f| f.wire_api);
    let Ok(bytes) = serde_json::to_vec(body) else { return 0 };
    cc_attach::observe::observe_request(&bytes, api, "", "", &keys)
        .occurrences
        .iter()
        .filter(|o| matches!(o.block.as_str(), "document" | "file" | "input_file") && matches!(o.source.as_str(), "base64" | "data_url"))
        .count() as u64
}

/// [`ContextSummary`] of `body` as it is about to be sent. `withheld`: the tool keys the host's tool gate withheld
/// (`None`: no gate applies, nothing is ungranted). With a gate, a tool output is ungranted when its tool is in the
/// set, and also when the tool cannot be resolved (the call that made it is not in the request): never granted by
/// default. Slots counted are those [`compress_body`] visits (non-empty, not withheld by the secret guard).
pub fn context_summary(family: Family, body: &Value, withheld: Option<&[String]>) -> ContextSummary {
    context_summary_with(family, body, withheld, &[])
}

/// [`context_summary`] given the base URLs of the CC MCP gateway routes (`mcp_server_ungoverned` counts the Responses
/// `mcp` tools whose `server_url` is not one; with none given, every tool server is ungoverned).
pub fn context_summary_with(family: Family, body: &Value, withheld: Option<&[String]>, gateways: &[String]) -> ContextSummary {
    let items = items(family, body);
    let slots: Vec<Slot> = items.iter().map(|i| i.slot.clone()).collect();
    let texts = cc_shape::slot_texts(body, &slots);
    let mut out = ContextSummary {
        document_binary: count_document_binary(family, body),
        responses: (family == Family::OpenaiResponses).then(|| cc_shape::responses::request_facts(body)),
        builtin: (family == Family::OpenaiResponses).then(|| cc_shape::responses::builtin_facts(body, gateways)),
        ..Default::default()
    };
    for (item, text) in items.iter().zip(texts) {
        let Some(text) = text.filter(|t| !t.is_empty()) else { continue };
        if text.starts_with(cc_safety::secret_guard::BLOCK_PREFIX) {
            continue;
        }
        let k = out.kinds.entry(crate::content_type::kind(&text)).or_default();
        k.items += 1;
        k.tokens += u64::from(cc_hir::estimate_tokens(&text));
        if let (Some(w), true) = (withheld, matches!(item.slot.source, Source::Tool | Source::Agent)) {
            let denied = match &item.tool {
                Some(t) => w.iter().any(|x| x == t),
                None => true,
            };
            if denied {
                out.ungranted += 1;
                *out.ungranted_tools.entry(item.tool.clone().unwrap_or_else(|| "-".into())).or_default() += 1;
            }
        }
    }
    out
}

/// [`context_summary`] as JSON text, for the bindings and hosts: `{kinds: {kind: {items, tokens}},
/// tool_outputs_ungranted, ungranted_tools: {tool: n}}` (the `ContextFacts` shape). `withheld_json`: a JSON array of
/// tool keys, or empty / `null` for no gate. `bad_family` / `bad_body` / `bad_withheld` on bad input.
pub fn context_facts_json(family: &str, body: &str, withheld_json: &str) -> Result<String, &'static str> {
    context_facts_json_with(family, body, withheld_json, "")
}

/// [`context_facts_json`] given the MCP gateway base URLs as a JSON array of strings (empty / `null`: none;
/// `bad_gateways` when it is not one).
pub fn context_facts_json_with(family: &str, body: &str, withheld_json: &str, gateways_json: &str) -> Result<String, &'static str> {
    let gateways: Vec<String> = match gateways_json.trim() {
        "" | "null" => Vec::new(),
        t => serde_json::from_str::<Vec<String>>(t).map_err(|_| "bad_gateways")?,
    };
    let fam = Family::parse(family).ok_or("bad_family")?;
    let value: Value = serde_json::from_str(body).map_err(|_| "bad_body")?;
    if !value.is_object() {
        return Err("bad_body");
    }
    let withheld: Option<Vec<String>> = match withheld_json.trim() {
        "" | "null" => None,
        t => {
            let v: Value = serde_json::from_str(t).map_err(|_| "bad_withheld")?;
            let a = v.as_array().ok_or("bad_withheld")?;
            Some(a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect())
        }
    };
    Ok(context_facts_value(&context_summary_with(fam, &value, withheld.as_deref(), &gateways)).to_string())
}

/// The `ContextFacts` JSON of a [`ContextSummary`].
pub fn context_facts_value(s: &ContextSummary) -> Value {
    let mut v = json!({
        "kinds": s.kinds.iter().map(|(k, c)| (k.to_string(), json!({"items": c.items, "tokens": c.tokens}))).collect::<Map<String, Value>>(),
        "tool_outputs_ungranted": s.ungranted,
        "ungranted_tools": s.ungranted_tools,
        "document_binary": s.document_binary,
    });
    if let Some(r) = &s.responses {
        v["server_history"] = json!(r.server_history());
        v["item_references"] = json!(r.item_references);
        v["stored_prompt"] = json!(r.stored_prompt);
        v["response_stored"] = json!(r.response_stored);
        v["responses_unknown_fields"] = json!(r.unknown_fields);
    }
    if let Some(b) = &s.builtin {
        v["builtin_calls"] = json!(b.calls);
        v["mcp_authorization_present"] = json!(b.mcp_authorization_present);
        v["mcp_server_ungoverned"] = json!(b.mcp_server_ungoverned);
    }
    v
}

/// [`items`] as JSON text, for the bindings: `[{path, source, role, name, task, position}]` (`bad_family`,
/// `bad_body` on bad input).
pub fn items_json(family: &str, body: &str) -> Result<String, &'static str> {
    let family = Family::parse(family).ok_or("bad_family")?;
    let value: Value = serde_json::from_str(body).map_err(|_| "bad_body")?;
    let list: Vec<Value> = items(family, &value)
        .into_iter()
        .map(|i| {
            let mut out = json!({
                "path": cc_shape::path::path_to_json(&i.slot.path),
                "source": i.slot.source.as_str(),
                "role": i.slot.role,
                "name": i.name,
                "task": i.task,
                "position": i.position,
            });
            if matches!(i.slot.source, Source::Tool | Source::Agent) {
                let idx = index(i.slot.path.get(1));
                let reference = idx.and_then(|n| match family {
                    Family::OpenaiChat => value.get("messages")?.as_array()?.get(n)?.get("tool_call_id")?.as_str(),
                    Family::OpenaiResponses => value.get("input")?.as_array()?.get(n)?.get("call_id")?.as_str(),
                    _ => None,
                });
                if let Some(reference) = reference { out["reference"] = json!(reference); }
            }
            out
        })
        .collect();
    Ok(json!({ "items": list, "task": task_text_for(family, &value) }).to_string())
}

/// [`compress_body`] as JSON text, for the bindings. `opts`: `{level, reuse_scope, workspace, model, dict, safety, budgets}`
/// (all optional; without `reuse_scope` the scope is [`embedded_scope`] of `workspace`). Answers `{body, slots,
/// changed, tokens_before, tokens_after, error, kinds, budget_hits}` (`body` null: forward the original bytes).
pub fn compress_body_json(family: &str, body: &str, opts: &str) -> Result<String, &'static str> {
    let fam = Family::parse(family).ok_or("bad_family")?;
    let o: Map<String, Value> = if opts.trim().is_empty() {
        Map::new()
    } else {
        serde_json::from_str(opts).map_err(|_| "bad_opts")?
    };
    let s = |k: &str| o.get(k).and_then(Value::as_str);
    let b = |k: &str, d: bool| o.get(k).and_then(Value::as_bool).unwrap_or(d);
    let level = s("level").unwrap_or("O2");
    if !matches!(level, "O0" | "O1" | "O2" | "O3") {
        return Err("bad_opts");
    }
    let reuse_scope = match s("reuse_scope") {
        Some(scope) => Some(scope.to_string()),
        None => serde_json::from_str::<Value>(body)
            .ok()
            .map(|v| embedded_scope(fam, &v, s("workspace").unwrap_or(""))),
    };
    let options = Options {
        level: level.into(),
        reuse_scope,
        model: s("model").unwrap_or("").into(),
        dict: b("dict", true),
        safety: b("safety", false),
        budgets: o.get("budgets").filter(|v| !v.is_null()).map(Budgets::from_value),
    };
    let r = compress_body(fam, body, &options);
    Ok(json!({
        "body": r.body,
        "slots": r.slots,
        "changed": r.changed,
        "tokens_before": r.tokens_before,
        "tokens_after": r.tokens_after,
        "error": r.error,
        "kinds": r.kinds.iter().map(|(k, c)| (k.to_string(), json!({"items": c.items, "tokens": c.tokens}))).collect::<Map<String, Value>>(),
        "budget_hits": r.budget_hits,
        "stages": r.stages.iter().map(|(k, st)| (k.to_string(), json!({
            "items": st.items, "applied": st.applied, "action": st.action,
            "tokens_before": st.tokens_before, "tokens_after": st.tokens_after, "ms": st.ms,
        }))).collect::<Map<String, Value>>(),
    })
    .to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(family: Family, body: &Value) -> Vec<(String, &'static str, String, bool)> {
        items(family, body)
            .into_iter()
            .map(|i| (i.position, i.slot.source.as_str(), i.name, i.task))
            .collect()
    }

    #[test]
    fn anthropic_items_are_the_proxy_loop_in_order() {
        let body = json!({"system": "be brief", "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                {"type": "tool_use", "id": "t2", "name": "Task", "input": {"subagent_type": "explorer"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a b"},
                {"type": "tool_result", "tool_use_id": "t2", "content": "found"},
                {"type": "text", "text": "next"}]}]});
        let want = vec![
            ("system".into(), "system", "system_prompt".into(), false),
            ("m0".into(), "llm_call", "user_message".into(), false),
            ("m1.0".into(), "llm_call", "assistant".into(), false),
            ("m2.0".into(), "tool", "Bash".into(), true),
            ("m2.1".into(), "agent", "explorer".into(), true),
            ("m2.2".into(), "llm_call", "user".into(), false),
        ];
        assert_eq!(names(Family::Anthropic, &body), want);
        assert_eq!(task_text(&body), "hi"); // the human turn, not the tool loop's trailing text
    }

    #[test]
    fn openai_items_name_tools_by_their_call() {
        let body = json!({"messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": [{"type": "text", "text": "find it"}, {"type": "image_url", "image_url": {"url": "x"}}]},
            {"role": "assistant", "content": null, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{\"q\": \"x\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "[1, 2]"},
            {"role": "assistant", "content": "done", "refusal": "no"}]});
        let want = vec![
            ("m0".into(), "system", "system_prompt".into(), false),
            ("m1.0".into(), "llm_call", "user".into(), false),
            ("m3".into(), "tool", "search".into(), true),
            ("m4".into(), "llm_call", "assistant_response".into(), false),
            ("m4.refusal".into(), "llm_call", "assistant_response".into(), false),
        ];
        assert_eq!(names(Family::OpenaiChat, &body), want);
        assert_eq!(task_text(&body), "find it");
    }

    #[test]
    fn responses_items_are_named_like_chat_and_a_json_output_becomes_toon() {
        let rows: Vec<Value> = (0..30).map(|i| json!({"id": i, "name": format!("item-{i}"), "ok": i % 2 == 0})).collect();
        let out = serde_json::to_string_pretty(&rows).unwrap();
        let body = json!({"model": "gpt-5", "instructions": "be brief", "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "find it"}]},
            {"type": "function_call", "call_id": "c1", "name": "search", "arguments": "{\"q\": \"x\"}"},
            {"type": "function_call_output", "call_id": "c1", "output": out},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "more"}]});
        let want = vec![
            ("instructions".into(), "system", "system_prompt".into(), false),
            ("i0.0".into(), "llm_call", "user".into(), false),
            ("i2".into(), "tool", "search".into(), true),
            ("i3".into(), "llm_call", "assistant_response".into(), false),
            ("i4".into(), "llm_call", "user_message".into(), false),
        ];
        assert_eq!(names(Family::OpenaiResponses, &body), want);
        assert_eq!(task_text_for(Family::OpenaiResponses, &body), "more");
        let r = compress_body(Family::OpenaiResponses, &body.to_string(), &Options::default());
        let v: Value = serde_json::from_str(&r.body.expect("rewritten")).unwrap();
        let toon = v["input"][2]["output"].as_str().unwrap();
        assert!(toon.len() < out.len() && !toon.starts_with('['), "{toon}");
        assert_eq!(v["input"][4]["content"], "more");
        assert_eq!(names(Family::OpenaiResponses, &json!({"input": "hi"})), vec![("input".into(), "llm_call", "user_message".into(), false)]);
    }

    #[test]
    fn a_previous_response_id_chain_with_only_new_input_has_one_slot() {
        let body = json!({"previous_response_id": "resp_1", "input": "next question"});
        assert_eq!(names(Family::OpenaiResponses, &body).len(), 1);
    }

    #[test]
    fn a_json_tool_message_becomes_toon_and_the_rest_keeps_its_order() {
        let rows: Vec<Value> = (0..30).map(|i| json!({"id": i, "name": format!("item-{i}"), "ok": i % 2 == 0})).collect();
        let tool = serde_json::to_string_pretty(&rows).unwrap();
        let msgs = json!([
            {"role": "user", "content": "list"},
            {"role": "assistant", "content": null, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "rows", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": tool}]);
        // the client's key order (model first), which serde_json would sort
        let body = format!(r#"{{"model":"gpt-4o","messages":{msgs}}}"#);
        let r = compress_body(Family::OpenaiChat, &body, &Options::default());
        let out: Value = serde_json::from_str(r.body.as_deref().unwrap()).unwrap();
        let sent = out["messages"][2]["content"].as_str().unwrap();
        assert!(sent.len() < tool.len() / 2 && sent.contains("{id,name,ok}:") && !sent.contains('"'), "TOON: {sent}");
        assert!(r.tokens_after < r.tokens_before && r.changed >= 1 && r.error.is_none());
        // the proxy's key order (model first), not serde's sorted order
        assert!(r.body.unwrap().starts_with(r#"{"model":"gpt-4o","messages":"#));
    }

    #[test]
    fn an_unchanged_body_is_none_and_a_withheld_slot_is_left_alone() {
        let body = json!({"messages": [{"role": "tool", "content": "short"}]}).to_string();
        let r = compress_body(Family::OpenaiChat, &body, &Options { level: "O0".into(), ..Options::default() });
        assert_eq!((r.body, r.slots, r.changed), (None, 1, 0));
        let marker = format!("{} by secret guard]", cc_safety::secret_guard::BLOCK_PREFIX);
        let body = json!({"messages": [{"role": "user", "content": marker}]}).to_string();
        let r = compress_body(Family::OpenaiChat, &body, &Options::default());
        assert_eq!((r.body, r.slots), (None, 0));
        assert_eq!(compress_body(Family::Anthropic, "nope", &Options::default()).error, Some("bad_body"));
    }

    #[test]
    fn the_same_text_compresses_the_same_in_both_families() {
        let rows: Vec<Value> = (0..30).map(|i| json!({"id": i, "v": format!("value {i}")})).collect();
        let tool = serde_json::to_string_pretty(&rows).unwrap();
        let ant = json!({"messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "rows", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": tool}]}]});
        let oai = json!({"messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": null, "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "rows", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": tool}]});
        let o = Options::default();
        let a: Value = serde_json::from_str(&compress_body(Family::Anthropic, &ant.to_string(), &o).body.unwrap()).unwrap();
        let b: Value = serde_json::from_str(&compress_body(Family::OpenaiChat, &oai.to_string(), &o).body.unwrap()).unwrap();
        assert_eq!(a["messages"][2]["content"][0]["content"], b["messages"][2]["content"]);
        assert_eq!(a["messages"][0]["content"], b["messages"][0]["content"]);
    }

    #[test]
    fn the_json_ops_answer_and_refuse() {
        let body = json!({"messages": [{"role": "user", "content": "hello there"}]}).to_string();
        let v: Value = serde_json::from_str(&compress_body_json("openai_chat", &body, r#"{"level":"O2"}"#).unwrap()).unwrap();
        assert_eq!(v["slots"], 1);
        assert_eq!(compress_body_json("nope", &body, ""), Err("bad_family"));
        assert_eq!(compress_body_json("anthropic", &body, r#"{"level":"O9"}"#), Err("bad_opts"));
        let i: Value = serde_json::from_str(&items_json("anthropic", &body).unwrap()).unwrap();
        assert_eq!(i["items"][0]["name"], "user_message");
        assert_eq!(i["items"][0]["path"], json!(["messages", 0, "content"]));
        assert_eq!(i["task"], "hello there");
    }
}
