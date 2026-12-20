//! A streamed reply through the runtime: the proxy's `StreamObserver` (`proxy/cc_proxy.py`) for frames the host has
//! already cut (`{event, data}`), in its order: the tool gate first (a withheld call's block is replaced and no other
//! watcher sees it), then Anthropic text held back for the secret scan up to `cc_safety::stream_hold::release_point`
//! (the last [`TEXT_HOLDBACK`] characters and any open secret prefix; all held text is scanned before any of it is
//! released; a block replaces the rest of the text block with the guard's marker; an unclosed quoted value at the
//! block's end is withheld), reply moderation (with look-ahead and look-behind) and vault restore, a tool_use input held whole
//! until its block ends (moderated, then restored), OpenAI's usage-only chunk dropped when the runtime asked for it,
//! OpenAI chunks held back per choice by [`openai::OpenaiChat`] (C3 R3 CT11-CT13: secret guard, moderation, restore,
//! tool-call arguments), and at the end the usage record, the response scan, the reply moderation, vault restore and
//! tool withhold steps.
//!
//! Not carried over (see the task report): the run-linking and tool-loop watchers, and the CBE evaluation.
use super::shape::{moderation_label, py_dumps, stop_of};
use super::{Call, Frame, MODERATION_BEHIND, MODERATION_LOOKAHEAD, TEXT_HOLDBACK, TOOL_INPUT_MODERATION_MAX};
use cc_safety::restore::StreamRestorer;
use serde_json::{json, Map, Value};
use std::collections::HashSet;

pub(crate) mod cohere;
pub(crate) mod gemini;
pub(crate) mod openai;
pub(crate) mod responses;

/// `_TEXT_DELTAS`: Anthropic deltas that never go to the gate.
const TEXT_DELTAS: [&str; 4] = ["text_delta", "thinking_delta", "signature_delta", "citations_delta"];
/// `_RESPONSES_CALL_DELTAS`: the Responses tool-input deltas, which go to the gate.
const RESPONSES_CALL_DELTAS: [&str; 3] =
    ["response.function_call_arguments.delta", "response.custom_tool_call_input.delta", "response.mcp_call_arguments.delta"];

/// The open Anthropic text block.
pub(super) struct Held {
    bedrock: bool,
    index: Value,
    pending: String,
    blocked: bool,
    restore: Option<StreamRestorer>,
    behind: String,
}

/// A tool_use input held until its block ends.
pub(super) struct ToolMod {
    /// The streamed block's tool_use id and name (Anthropic; empty for Bedrock).
    tid: String,
    name: String,
    bedrock: bool,
    index: Value,
    parts: Vec<String>,
    raws: Vec<Frame>,
    n: usize,
    pass: bool,
    fail: bool,
    sr: Option<StreamRestorer>,
}

/// The stream's state.
#[derive(Default)]
pub(super) struct StreamState {
    pub finished: bool,
    gated: HashSet<String>,
    pub gate_withheld: Vec<Value>,
    pub gate_errors: usize,
    pub gate_stop_changed: bool,
    gate_done: bool,
    held: Option<Held>,
    tool_mod: Vec<ToolMod>,
    pub usage: Map<String, Value>,
    out_tokens: Option<Value>,
    reported: bool,
    pub restore: (usize, usize, usize),
    /// The OpenAI chat observer (CT11).
    openai: openai::OpenaiChat,
    /// The OpenAI Responses observer (C3 R4 RA22-RA27).
    pub(super) responses: responses::OpenaiResponses,
    /// The Cohere v2 chat observer (P3).
    cohere: cohere::CohereChat,
    /// The Gemini observer (P1).
    pub(super) gemini: gemini::GeminiStream,
}

/// What ends the stream of a call poisoned mid-stream (CT13 / RA27).
#[derive(Clone, Debug)]
pub(crate) enum Hint {
    /// An OpenAI chat stream's open choice indexes.
    Chat(Vec<Value>),
    /// An OpenAI Responses stream.
    Responses(responses::Hint),
    /// A Cohere v2 chat stream's open content indexes.
    Cohere(Vec<u64>),
}

/// The client frames of the Responses observer's payloads: `event:` is each payload's `type`.
fn responses_frames(out: Vec<String>) -> Vec<Frame> {
    out.into_iter()
        .map(|data| {
            let event = serde_json::from_str::<Value>(&data).ok().and_then(|v| v.get("type").and_then(Value::as_str).map(str::to_string));
            Frame { event, data }
        })
        .collect()
}

fn chars(s: &str) -> usize {
    s.chars().count()
}

/// The byte offset of the `n`th character (the end when `s` is shorter).
fn char_at(s: &str, n: usize) -> usize {
    s.char_indices().nth(n).map_or(s.len(), |(i, _)| i)
}

fn key(v: Option<&Value>) -> String {
    v.map_or_else(|| "null".to_string(), Value::to_string)
}

fn sse(event: &str, obj: &Value) -> Frame {
    Frame { event: Some(event.to_string()), data: py_dumps(obj, true) }
}

/// A Bedrock stream frame: the parsed event as a one-key object, named by its key.
fn bedrock_frame(name: &str, payload: Value) -> Frame {
    let mut m = Map::new();
    m.insert(name.to_string(), payload);
    Frame { event: Some(name.to_string()), data: py_dumps(&Value::Object(m), true) }
}

fn json_delta(bedrock: bool, index: &Value, partial: &str) -> Frame {
    if bedrock {
        return bedrock_frame("contentBlockDelta", json!({"contentBlockIndex": index, "delta": {"toolUse": {"input": partial}}}));
    }
    sse("content_block_delta", &json!({"type": "content_block_delta", "index": index,
                                        "delta": {"type": "input_json_delta", "partial_json": partial}}))
}

fn text_delta(bedrock: bool, index: &Value, text: &str) -> Frame {
    if bedrock {
        return bedrock_frame("contentBlockDelta", json!({"contentBlockIndex": index, "delta": {"text": text}}));
    }
    sse("content_block_delta", &json!({"type": "content_block_delta", "index": index,
                                        "delta": {"type": "text_delta", "text": text}}))
}

fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

impl Call {
    fn new_restorer(&self, json_mode: bool) -> Option<StreamRestorer> {
        let v = self.vault.as_ref().filter(|v| v.minted() > 0)?;
        v.restorer(json_mode).ok().map(|r| r.stream())
    }

    /// One frame from the provider: the frames the client gets instead (none, the frame itself, or others).
    pub(super) fn stream_event(&mut self, frame: Frame) -> Vec<Frame> {
        let payload = frame.data.trim().to_string();
        if (self.openai() || self.gemini())
            && (self.st.openai.aborted() || self.st.responses.aborted() || self.st.cohere.aborted() || self.st.gemini.aborted())
        {
            return vec![];
        }
        if payload == "[DONE]" && self.gemini() {
            return vec![frame];
        }
        if payload == "[DONE]" {
            if self.cohere {
                let mut out = self.cohere_end();
                out.push(frame);
                return out;
            }
            if self.responses {
                let mut out = self.responses_end();
                out.push(frame);
                return out;
            }
            if !self.openai() {
                return vec![frame];
            }
            // every choice still open is flushed before the end of the stream
            let mut out = self.openai_end();
            out.push(frame);
            return out;
        }
        let obj: Option<Value> = serde_json::from_str(&payload).ok().filter(Value::is_object);
        let Some(obj) = obj else {
            let out = self.gate_opaque(frame, &payload);
            // an OpenAI payload that is not a JSON object cannot be held: it is dropped (fix round 1, I-3b)
            return if self.openai() { vec![] } else { out };
        };
        if self.responses {
            // RA36: the stream's response id joins the conversation's chain (the first event that carries it)
            if let Some(id) = obj.get("response").and_then(|r| r.get("id")).and_then(Value::as_str).map(str::to_string) {
                self.note_response_id(&id);
            }
        }
        if self.gate.is_some() && self.gate_routes(&obj) {
            if let Some(out) = self.gate_event(&frame, &payload, &obj) {
                return out;
            }
        }
        self.dispatch(frame, &obj)
    }

    /// `_gate_routes`: tool-call starts, deltas and ends and message ends go to the gate; text deltas never.
    fn gate_routes(&self, obj: &Value) -> bool {
        if self.bedrock() {
            // everything but a text-like delta (a tool-input delta goes to the gate)
            return obj.get("contentBlockDelta").is_none_or(|d| d.pointer("/delta/toolUse").is_some());
        }
        if self.anthropic() {
            let t = obj.get("type").and_then(Value::as_str);
            if t != Some("content_block_delta") || self.st.gated.contains(&key(obj.get("index"))) {
                return true;
            }
            return match obj.get("delta") {
                Some(Value::Object(d)) => !d.get("type").and_then(Value::as_str).is_some_and(|t| TEXT_DELTAS.contains(&t)),
                _ => true,
            };
        }
        if self.cohere {
            // tool-call events and the end go to the gate; text, plan and citation events never
            let t = obj.get("type").and_then(Value::as_str).unwrap_or("");
            return t.starts_with("tool-call") || t == "message-end";
        }
        if self.gemini() {
            return obj.get("candidates").is_some();
        }
        if self.responses {
            // the proxy's `_gate_routes`: every event but a text delta (tool-input deltas go to the gate)
            let t = obj.get("type").and_then(Value::as_str);
            return !t.is_some_and(|t| t.ends_with(".delta") && !RESPONSES_CALL_DELTAS.contains(&t));
        }
        let Some(choices) = obj.get("choices").and_then(Value::as_array) else {
            return obj.get("choices").is_some();
        };
        for c in choices {
            let Some(c) = c.as_object() else { return true };
            let delta = c.get("delta");
            let tool = delta.and_then(Value::as_object).is_some_and(|d| d.contains_key("tool_calls") || d.contains_key("function_call"));
            if truthy(c.get("finish_reason")) || tool {
                return true;
            }
            if delta.is_some_and(|d| !d.is_null() && !d.is_object()) {
                return true;
            }
        }
        false
    }

    /// `_gate_opaque`: data that is not a JSON object passes only when the gate says so.
    fn gate_opaque(&mut self, frame: Frame, payload: &str) -> Vec<Frame> {
        let Some(gate) = self.gate.as_mut() else { return vec![frame] };
        let ans: Value = serde_json::from_str(&gate.event(payload)).unwrap_or(Value::Null);
        if ans.get("ok") != Some(&Value::Bool(true)) {
            self.st.gate_errors += 1;
            return vec![];
        }
        if let Some(w) = ans.get("withheld").and_then(Value::as_array) {
            self.st.gate_withheld.extend(w.iter().cloned());
        }
        if ans.get("action").and_then(Value::as_str) == Some("pass") {
            vec![frame]
        } else {
            vec![]
        }
    }

    /// `_gate`: the gate's answer for one event; `None` to go on with it as it is.
    fn gate_event(&mut self, frame: &Frame, payload: &str, obj: &Value) -> Option<Vec<Frame>> {
        let gate = self.gate.as_mut()?;
        let ans: Value = serde_json::from_str(&gate.event(payload)).unwrap_or(Value::Null);
        if ans.get("ok") != Some(&Value::Bool(true)) {
            self.st.gate_errors += 1;
            return Some(vec![]);
        }
        if let Some(w) = ans.get("withheld").and_then(Value::as_array) {
            self.st.gate_withheld.extend(w.iter().cloned());
        }
        let anthropic = self.anthropic();
        match ans.get("action").and_then(Value::as_str) {
            Some("pass") => {
                return (anthropic && self.st.gated.contains(&key(obj.get("index")))).then(|| vec![frame.clone()]);
            }
            Some("replace") => {}
            _ => return Some(vec![]),
        }
        let bedrock_start = self.bedrock() && obj.get("contentBlockStart").is_some();
        let start = (anthropic && obj.get("type").and_then(Value::as_str) == Some("content_block_start")) || bedrock_start;
        if start && !bedrock_start {
            self.st.gated.insert(key(obj.get("index")));
        }
        let mut out = Vec::new();
        for ev in ans.get("events").and_then(Value::as_array).into_iter().flatten() {
            let Some(data) = ev.get("data").and_then(Value::as_str) else { continue };
            let name = ev.get("event").and_then(Value::as_str).filter(|n| !n.is_empty()).map(str::to_string);
            let new_frame = Frame { event: name, data: data.to_string() };
            let new_obj: Option<Value> = serde_json::from_str(data).ok();
            if !start && Some(stop_of(obj)) != new_obj.as_ref().map(stop_of) {
                self.st.gate_stop_changed = true;
            }
            match new_obj.filter(Value::is_object) {
                Some(o) if !start => out.extend(self.dispatch(new_frame, &o)),
                _ => out.push(new_frame),
            }
        }
        Some(out)
    }

    /// `_dispatch`: OpenAI chunks (usage kept; the usage-only chunk dropped when the runtime asked for it), else
    /// Anthropic events.
    fn dispatch(&mut self, frame: Frame, obj: &Value) -> Vec<Frame> {
        if self.bedrock() {
            return self.bedrock_event(frame, obj);
        }
        if self.cohere {
            // the usage rides on `message-end`: `delta.usage`
            if let Some(u) = obj.get("delta").and_then(|d| d.get("usage")).and_then(Value::as_object) {
                for (k, v) in u {
                    self.st.usage.insert(k.clone(), v.clone());
                }
            }
            let mut co = std::mem::take(&mut self.st.cohere);
            let out = co.feed(&frame.data, obj, self);
            self.st.cohere = co;
            return responses_frames(out);
        }
        if self.gemini() {
            return self.gemini_feed(frame, obj);
        }
        if self.responses {
            let mut ro = std::mem::take(&mut self.st.responses);
            let out = ro.feed(obj, self);
            self.st.responses = ro;
            return responses_frames(out);
        }
        if obj.get("choices").is_some() {
            if let Some(u) = obj.get("usage").and_then(Value::as_object) {
                for (k, v) in u {
                    self.st.usage.insert(k.clone(), v.clone());
                }
                if self.strip_usage_chunk && cc_rules::stream_usage::is_usage_chunk(obj) {
                    return vec![];
                }
            }
            let mut oc = std::mem::take(&mut self.st.openai);
            let out = oc.feed(&frame.data, obj, self);
            self.st.openai = oc;
            return out.into_iter().map(|data| Frame { event: frame.event.clone(), data }).collect();
        }
        self.anthropic_event(frame, obj)
    }

    fn anthropic_event(&mut self, frame: Frame, obj: &Value) -> Vec<Frame> {
        let t = obj.get("type").and_then(Value::as_str).unwrap_or("");
        match t {
            "message_start" => {
                if let Some(u) = obj.get("message").and_then(|m| m.get("usage")).and_then(Value::as_object) {
                    for (k, v) in u {
                        self.st.usage.insert(k.clone(), v.clone());
                    }
                }
            }
            "message_delta" => {
                // the proxy keeps its own output count (0 until a message_delta names one)
                let prev = self.st.out_tokens.clone().unwrap_or(json!(0));
                let out = obj.get("usage").and_then(|u| u.get("output_tokens")).cloned().unwrap_or(prev);
                self.st.out_tokens = Some(out.clone());
                self.st.usage.insert("output_tokens".into(), out);
            }
            "message_stop" => self.stream_report(),
            _ => {}
        }
        let index = obj.get("index").cloned().unwrap_or(Value::Null);
        let delta = obj.get("delta").cloned().unwrap_or(Value::Null);
        let dtype = delta.get("type").and_then(Value::as_str).unwrap_or("");
        if let Some(h) = &self.st.held {
            if t == "content_block_delta" && dtype == "text_delta" {
                let text = delta.get("text").and_then(Value::as_str).unwrap_or("").to_string();
                return self.text(&text);
            }
            if t == "content_block_stop" && index == h.index {
                return self.end_text(Some(frame));
            }
            return vec![frame];
        }
        if let Some(pos) = self.st.tool_mod.iter().position(|tm| tm.index == index) {
            if t == "content_block_delta" && dtype == "input_json_delta" {
                let part = match delta.get("partial_json") {
                    Some(Value::String(s)) => s.clone(),
                    Some(Value::Null) | None => String::new(),
                    Some(v) => v.to_string(),
                };
                return self.tool_mod_delta(pos, &index, part, frame);
            }
            if t == "content_block_stop" {
                let tm = self.st.tool_mod.remove(pos);
                let mut out = self.tool_mod_finish(tm);
                out.push(frame);
                return out;
            }
        }
        let cb_type = obj.get("content_block").and_then(|c| c.get("type")).and_then(Value::as_str);
        if t == "content_block_start" && cb_type == Some("text") {
            let restore = self.new_restorer(false);
            self.st.held = Some(Held { bedrock: false, index, pending: String::new(), blocked: false, restore, behind: String::new() });
        } else if t == "content_block_start" && cb_type == Some("tool_use") {
            let sr = self.new_restorer(true);
            let tid = obj.get("content_block").and_then(|c| c.get("id")).and_then(Value::as_str).unwrap_or("").to_string();
            let name = obj.get("content_block").and_then(|c| c.get("name")).and_then(Value::as_str).unwrap_or("").to_string();
            self.st.tool_mod.push(ToolMod { tid, name, bedrock: false, index, parts: vec![], raws: vec![], n: 0, pass: false, fail: false, sr });
        }
        vec![frame]
    }

    /// One Bedrock ConverseStream event (the one-key object `{"contentBlockDelta": {...}}`): text held back and
    /// scanned, moderated and restored as Anthropic's text blocks are (a text block has no start event: its first
    /// delta opens it, its stop closes it), a tool's input held whole until its block ends (moderated, then
    /// restored), the usage of `metadata` kept for the record at the end.
    fn bedrock_event(&mut self, frame: Frame, obj: &Value) -> Vec<Frame> {
        if let Some(u) = obj.get("metadata").and_then(|m| m.get("usage")).and_then(Value::as_object) {
            for (k, v) in u {
                self.st.usage.insert(k.clone(), v.clone());
            }
            return vec![frame];
        }
        if let Some(e) = obj.get("contentBlockStart") {
            let index = e.get("contentBlockIndex").cloned().unwrap_or(Value::Null);
            if e.pointer("/start/toolUse").is_some() {
                let sr = self.new_restorer(true);
                self.st.tool_mod.push(ToolMod { tid: String::new(), name: String::new(), bedrock: true, index, parts: vec![], raws: vec![], n: 0, pass: false, fail: false, sr });
            }
            return vec![frame];
        }
        if let Some(e) = obj.get("contentBlockDelta") {
            let index = e.get("contentBlockIndex").cloned().unwrap_or(Value::Null);
            if let Some(text) = e.pointer("/delta/text").and_then(Value::as_str) {
                let mut out = Vec::new();
                if self.st.held.as_ref().is_some_and(|h| h.index != index) {
                    out.extend(self.end_text(None)); // a new text block while another is open: flush it first
                }
                if self.st.held.is_none() {
                    let restore = self.new_restorer(false);
                    self.st.held = Some(Held { bedrock: true, index, pending: String::new(), blocked: false, restore, behind: String::new() });
                }
                out.extend(self.text(text));
                return out;
            }
            if let Some(input) = e.pointer("/delta/toolUse/input") {
                if let Some(pos) = self.st.tool_mod.iter().position(|tm| tm.index == index) {
                    let part = match input {
                        Value::String(s) => s.clone(),
                        Value::Null => String::new(),
                        v => v.to_string(),
                    };
                    return self.tool_mod_delta(pos, &index, part, frame);
                }
            }
            return vec![frame];
        }
        if let Some(e) = obj.get("contentBlockStop") {
            let index = e.get("contentBlockIndex").cloned().unwrap_or(Value::Null);
            if self.st.held.as_ref().is_some_and(|h| h.index == index) {
                return self.end_text(Some(frame));
            }
            if let Some(pos) = self.st.tool_mod.iter().position(|tm| tm.index == index) {
                let tm = self.st.tool_mod.remove(pos);
                let mut out = self.tool_mod_finish(tm);
                out.push(frame);
                return out;
            }
        }
        vec![frame]
    }

    fn tool_mod_delta(&mut self, pos: usize, index: &Value, part: String, frame: Frame) -> Vec<Frame> {
        let fail_closed = self.moderation_fail_closed();
        let tm = &mut self.st.tool_mod[pos];
        if tm.fail {
            return vec![];
        }
        if tm.pass {
            let out = push(&mut tm.sr, &part);
            return vec![json_delta(tm.bedrock, index, &out)];
        }
        tm.n += chars(&part);
        tm.parts.push(part);
        tm.raws.push(frame);
        if tm.n > TOOL_INPUT_MODERATION_MAX {
            // too big to hold: moderation gives up on this input (fail closed: it is withheld at its end)
            let held: String = tm.parts.concat();
            tm.parts.clear();
            tm.pass = true;
            self.moderation_error = Some("InputTooLarge");
            if fail_closed {
                tm.pass = false;
                tm.parts = vec!["{".to_string()];
                tm.fail = true;
                return vec![];
            }
            let out = push(&mut tm.sr, &held);
            return vec![json_delta(tm.bedrock, index, &out)];
        }
        vec![]
    }

    /// `_tool_mod_finish`: the moderated, then restored, input of a tool_use block.
    fn tool_mod_finish(&mut self, mut tm: ToolMod) -> Vec<Frame> {
        if tm.pass {
            let tail = finish_restorer(&mut tm.sr, &mut self.st.restore);
            return if tail.is_empty() { vec![] } else { vec![json_delta(tm.bedrock, &tm.index, &tail)] };
        }
        let full = tm.parts.concat();
        if full.is_empty() {
            return vec![];
        }
        self.observe_stream_tool(&tm.tid, &tm.name, &full);
        let mut text = full.clone();
        let withheld: Option<String> = if tm.fail {
            self.moderation_error = Some("InputTooLarge");
            Some("moderation_error".to_string())
        } else {
            match serde_json::from_str::<Value>(&full) {
                Ok(mut obj) if obj.is_object() || obj.is_array() => {
                    let (withheld, edited) = self.moderate_tool_input(&mut obj);
                    if edited && withheld.is_none() {
                        text = py_dumps(&obj, false);
                    }
                    withheld
                }
                _ => {
                    let m = self.rt.moderator();
                    self.reply_mod.check(m, &full, "", "").blocked.map(|c| c.as_str().to_string())
                }
            }
        };
        if let Some(w) = withheld {
            let input = json!({"withheld_by_content_moderation": moderation_label(&w)});
            self.moderation_blocked = Some(w);
            return vec![json_delta(tm.bedrock, &tm.index, &py_dumps(&input, true))];
        }
        let mut out = push(&mut tm.sr, &text);
        if tm.sr.is_some() {
            out += &finish_restorer(&mut tm.sr, &mut self.st.restore);
        }
        if out == full {
            return tm.raws;
        }
        if out.is_empty() {
            vec![]
        } else {
            vec![json_delta(tm.bedrock, &tm.index, &out)]
        }
    }

    /// `_text`: add a text delta to the open block; release up to `cc_safety::stream_hold::release_point` (all but the
    /// last [`TEXT_HOLDBACK`] characters, and never an open secret prefix).
    fn text(&mut self, text: &str) -> Vec<Frame> {
        let Some(mut h) = self.st.held.take() else { return vec![] };
        let out = self.text_in(&mut h, text);
        self.st.held = Some(h);
        out
    }

    fn text_in(&mut self, h: &mut Held, text: &str) -> Vec<Frame> {
        if h.blocked {
            return vec![];
        }
        h.pending.push_str(text);
        let n = chars(&h.pending);
        if n <= TEXT_HOLDBACK {
            return vec![];
        }
        // the secret scan reads everything held, so a secret crossing the release point is caught before any of it
        // is sent
        let held = h.pending.clone();
        if let Some(marker) = self.reply_secret_check(&held) {
            return vec![secret_block(h, &marker)];
        }
        // fix round 1, I-4: the tail and any open secret prefix stay held; a hold above its limit is withheld
        let cut = match cc_safety::stream_hold::release_point(&held) {
            Some(c) => c,
            None => match openai::Guard::withhold_secret(self, false) {
                Some(m) => return vec![secret_block(h, &m)],
                None => held.len(),
            },
        };
        if cut == 0 {
            return vec![];
        }
        let release = h.pending[..cut].to_string();
        h.pending = h.pending[cut..].to_string();
        let lookahead = h.pending.clone();
        let (release, blocked_by) = self.moderate(h, &release, &lookahead);
        let release = self.restore_text(h, &release, blocked_by.is_some());
        let mut out = Vec::new();
        if !release.is_empty() {
            out.push(text_delta(h.bedrock, &h.index, &release));
        }
        if let Some(c) = blocked_by {
            out.push(self.moderation_block(h, &c));
        }
        out
    }

    /// `_end_text`: the block's end (or the stream's): the held text moderated, restored and sent, then the stop.
    fn end_text(&mut self, stop: Option<Frame>) -> Vec<Frame> {
        let Some(mut h) = self.st.held.take() else { return stop.into_iter().collect() };
        if h.blocked {
            return stop.into_iter().collect();
        }
        let held = h.pending.clone();
        let mut marker = self.reply_secret_check(&held);
        if marker.is_none() && cc_safety::stream_hold::unterminated_secret(&held) {
            marker = openai::Guard::withhold_secret(self, false); // an unclosed quoted value at the block's end
        }
        if let Some(marker) = marker {
            let mut out = vec![secret_block(&mut h, &marker)];
            out.extend(stop);
            return out;
        }
        let pending = std::mem::take(&mut h.pending);
        let (pending, blocked_by) = self.moderate(&mut h, &pending, "");
        let pending = self.restore_text(&mut h, &pending, true);
        let mut out = Vec::new();
        if !pending.is_empty() {
            out.push(text_delta(h.bedrock, &h.index, &pending));
        }
        if let Some(c) = blocked_by {
            out.push(self.moderation_block(&mut h, &c));
        }
        out.extend(stop);
        out
    }

    /// `_moderate`: (text to release, blocking category). A hit crossing the release end goes back to the held text.
    fn moderate(&mut self, h: &mut Held, release: &str, lookahead: &str) -> (String, Option<String>) {
        if release.is_empty() {
            return (release.to_string(), None);
        }
        let la = &lookahead[..char_at(lookahead, MODERATION_LOOKAHEAD)];
        let m = self.rt.moderator();
        let c = self.reply_mod.check(m, release, la, &h.behind);
        let kept = &release[..release.len().saturating_sub(c.carry.len())];
        let behind = format!("{}{}", h.behind, kept);
        let n = chars(&behind);
        h.behind = behind[char_at(&behind, n.saturating_sub(MODERATION_BEHIND))..].to_string();
        if !c.carry.is_empty() {
            h.pending = format!("{}{}", c.carry, h.pending);
        }
        (c.release, c.blocked.map(|b| b.as_str().to_string()))
    }

    /// `_moderation_block`: the rest of the text block withheld behind one marker.
    fn moderation_block(&mut self, h: &mut Held, category: &str) -> Frame {
        h.blocked = true;
        h.pending.clear();
        self.moderation_blocked = Some(category.to_string());
        text_delta(
            h.bedrock,
            &h.index,
            &format!(
                "[AgentQila: the rest of this reply was withheld by content moderation ({})]",
                moderation_label(category)
            ),
        )
    }

    /// `_restore`: vault tokens restored in released text (a partial token held back until the next release).
    fn restore_text(&mut self, h: &mut Held, text: &str, last: bool) -> String {
        let mut out = push(&mut h.restore, text);
        if last && h.restore.is_some() {
            out += &finish_restorer(&mut h.restore, &mut self.st.restore);
        }
        out
    }

    /// The end of the stream (complete or not): what was still held, then the usage record and the reply steps.
    pub(super) fn stream_finish(&mut self) -> Vec<Frame> {
        let mut out = Vec::new();
        if self.st.held.is_some() {
            out.extend(self.end_text(None));
        }
        for tm in std::mem::take(&mut self.st.tool_mod) {
            out.extend(self.tool_mod_finish(tm));
        }
        if self.cohere {
            out.extend(self.cohere_end());
        } else if self.gemini() {
            out.extend(self.gemini_end());
        } else if self.responses {
            out.extend(self.responses_end());

        } else if self.openai() {
            out.extend(self.openai_end());
        }
        self.gate_finish();
        self.stream_report();
        self.st.finished = true;
        out
    }

    /// The OpenAI observer at `[DONE]` or the end of the stream: every open choice flushed.
    fn openai_end(&mut self) -> Vec<Frame> {
        let mut oc = std::mem::take(&mut self.st.openai);
        let out = oc.end(self);
        self.st.openai = oc;
        out.into_iter().map(|data| Frame { event: None, data }).collect()
    }

    /// The Cohere observer at the end of the stream: every open block, the plan and every open call flushed.
    fn cohere_end(&mut self) -> Vec<Frame> {
        let mut co = std::mem::take(&mut self.st.cohere);
        let out = co.end(self);
        self.st.cohere = co;
        responses_frames(out)
    }

    /// The Responses observer at `[DONE]` or the end of the stream: every open part and input flushed.
    fn responses_end(&mut self) -> Vec<Frame> {
        let mut ro = std::mem::take(&mut self.st.responses);
        let out = ro.end(self);
        self.st.responses = ro;
        responses_frames(out)
    }

    /// CT13: an OpenAI stream ended here because its observer failed: the guard's marker for every open choice,
    /// `finish_reason: "stop"` and `[DONE]`; later frames are dropped. Counted as `stream_guard_error`.
    pub(super) fn stream_abort(&mut self) -> Vec<Frame> {
        if self.cohere {
            if self.st.cohere.aborted() {
                return vec![];
            }
            self.stream_error = true;
            return responses_frames(self.st.cohere.abort());
        }
        if self.gemini() {
            // a Gemini stream just ends: later frames are dropped
            if !self.st.gemini.aborted() {
                self.stream_error = true;
                self.st.gemini.abort();
            }
            return vec![];
        }
        if self.responses {
            if self.st.responses.aborted() {
                return vec![];
            }
            self.stream_error = true;
            return responses_frames(self.st.responses.abort());
        }
        if !self.openai() || self.st.openai.aborted() {
            return vec![];
        }
        self.stream_error = true;
        self.st.openai.abort().into_iter().map(|data| Frame { event: None, data }).collect()
    }

    /// An OpenAI chat stream's open choice indexes (`None` for Anthropic): the abort hint of a poisoned call.
    pub(crate) fn stream_hint(&self) -> Option<Hint> {
        if self.cohere {
            return (!self.st.cohere.aborted()).then(|| Hint::Cohere(self.st.cohere.open_indexes()));
        }
        if self.gemini() {
            return None;
        }
        if self.responses {
            return (!self.st.responses.aborted()).then(|| Hint::Responses(self.st.responses.hint()));
        }
        self.openai().then(|| Hint::Chat(self.st.openai.open_indexes()))
    }

    /// The frames that end a stream known by its hint (a poisoned call's [`Self::stream_abort`]).
    pub(crate) fn abort_frames(hint: &Hint) -> Vec<Frame> {
        match hint {
            Hint::Chat(indexes) => openai::OpenaiChat::abort_for(indexes).into_iter().map(|data| Frame { event: None, data }).collect(),
            Hint::Responses(h) => responses_frames(responses::OpenaiResponses::abort_for(h)),
            Hint::Cohere(indexes) => responses_frames(cohere::CohereChat::abort_for(indexes)),
        }
    }

    /// `_gate_finish`: the tool_withhold step (once).
    fn gate_finish(&mut self) {
        if self.gate.is_none() || self.st.gate_done {
            return;
        }
        self.st.gate_done = true;
        if let Some(g) = self.gate.as_mut() {
            let _ = g.finish();
        }
        let withheld = std::mem::take(&mut self.st.gate_withheld);
        let (errors, changed) = (self.st.gate_errors, self.st.gate_stop_changed);
        self.tool_withhold_step(withheld, changed, errors, "stream");
    }

    /// `_report` (once): the usage record, then the reply moderation and vault restore steps.
    fn stream_report(&mut self) {
        if self.st.reported {
            return;
        }
        self.st.reported = true;
        if self.responses && !self.stored {
            // RA33 / ruling R2-2: the first terminal event's usage, read before the rebuild; without one the estimate
            match self.st.responses.usage.clone() {
                Some(u) if u.as_object().is_some_and(|o| !o.is_empty()) => {
                    self.record_usage(&u, self.now);
                }
                _ => {
                    let u = json!({"input_tokens": self.bytes_sent / 4, "input_tokens_details": {"cached_tokens": 0},
                                   "output_tokens": self.st.responses.delta_bytes / 4,
                                   "output_tokens_details": {"reasoning_tokens": 0}});
                    self.estimated = true;
                    self.record_usage(&u, self.now);
                }
            }
        } else if self.responses {
            self.step("usage_record", "skipped", json!({"why": "stored response call (never counted)"}));
        } else if self.st.usage.is_empty() {
            self.usage_skipped("no usage in stream");
        } else {
            let usage = Value::Object(self.st.usage.clone());
            self.record_usage(&usage, self.now);
        }
        self.response_scan_step();
        self.reply_moderation_step();
        let stats = self.st.restore;
        self.restore_step(stats);
    }
}

impl openai::Guard for Call {
    fn secret(&mut self, text: &str) -> Option<String> {
        self.reply_secret_check(text)
    }

    fn fetched(&mut self, text: &str, source: &str) -> Option<String> {
        self.reply_fetched_check(text, source)
    }

    fn withhold_secret(&mut self, force: bool) -> Option<String> {
        let s = &mut self.scan;
        openai::withhold(self.rt.on_secrets, force, &mut s.scans, &mut s.blocked, &mut s.warned)
    }

    fn moderate(&mut self, release: &str, lookahead: &str, behind: &str) -> Option<cc_safety::moderation::ReplyCheck> {
        let rt = std::sync::Arc::clone(&self.rt);
        Some(self.reply_mod.check(rt.moderator(), release, lookahead, behind))
    }

    fn moderate_input(&mut self, obj: &mut Value) -> (Option<String>, bool) {
        self.moderate_tool_input(obj)
    }

    fn moderate_opaque(&mut self, text: &str) -> Option<String> {
        let rt = std::sync::Arc::clone(&self.rt);
        self.reply_mod.check(rt.moderator(), text, "", "").blocked.map(|c| c.as_str().to_string())
    }

    fn restorer(&mut self, json: bool) -> Option<StreamRestorer> {
        self.new_restorer(json)
    }

    fn restored(&mut self, s: cc_safety::restore::RestoreStats) {
        self.st.restore.0 += s.restored;
        self.st.restore.1 += s.unresolved;
        if s.restored > 0 {
            self.st.restore.2 += 1;
        }
    }

    fn moderation_blocked(&mut self, category: &str) {
        self.moderation_blocked = Some(category.to_string());
    }
}

/// `_block`: the rest of a text block replaced by the guard's marker; later text is dropped.
fn secret_block(h: &mut Held, marker: &str) -> Frame {
    h.blocked = true;
    h.pending.clear();
    text_delta(h.bedrock, &h.index, marker)
}

fn push(sr: &mut Option<StreamRestorer>, text: &str) -> String {
    match sr {
        Some(r) => r.push(text),
        None => text.to_string(),
    }
}

/// Everything a restorer still holds, restored; its counts added to `(restored, unresolved, blocks)`.
fn finish_restorer(sr: &mut Option<StreamRestorer>, stats: &mut (usize, usize, usize)) -> String {
    let Some(r) = sr.as_mut() else { return String::new() };
    let tail = r.finish();
    let s = r.stats();
    stats.0 += s.restored;
    stats.1 += s.unresolved;
    if s.restored > 0 {
        stats.2 += 1;
    }
    *sr = None;
    tail
}
