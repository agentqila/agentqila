//! A Cohere v2 chat stream held back (P3), for the embedded runtime ([`super::super::Call`]) and the proxy's
//! standalone [`crate::stream_guard::StreamGuard`] alike.
//!
//! The events (`message-start`, `content-start`, `content-delta`, `content-end`, `tool-plan-delta`, `tool-call-start`,
//! `tool-call-delta`, `tool-call-end`, `citation-start`, `citation-end`, `message-end`) arrive already gated (a
//! withheld call is gone). Text of each content block (`text` or `thinking`) and the tool plan is held as OpenAI chat
//! text is: all held text is scanned by the secret guard before any of it is released, only up to
//! `cc_safety::stream_hold::release_point` (the last 256 characters and an open secret prefix stay held); the release
//! is moderated (look-ahead, look-behind) and vault-restored and re-emitted as a `content-delta` of the same block.
//! A tool call is held whole from `tool-call-start` to `tool-call-end`, its arguments scanned (as whole-reply scanning
//! reads them), moderated and restored, and sent as one start, one delta and one end. A citation is scanned and
//! dropped (with its end) when it carries a secret. A block (the guard's marker) replaces the rest of the text block;
//! later deltas of the block are dropped and its `content-end` passes. `logprobs` of a held delta are not carried
//! (they cannot be aligned with released text). [`CohereChat::abort`] ends the stream: the marker, `content-end` for
//! every open block, then `message-end` `COMPLETE`.
use super::openai::{Guard, SECRET_MARKER};
use crate::runtime::shape::{moderation_label, string_slots, at};
use crate::runtime::{MODERATION_BEHIND, MODERATION_LOOKAHEAD, TOOL_INPUT_MODERATION_MAX};
use cc_safety::restore::StreamRestorer;
use cc_safety::stream_hold;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The held-text key of the tool plan (a content index is never this large).
const PLAN: u64 = u64::MAX;

fn chars(s: &str) -> usize {
    s.chars().count()
}

fn char_at(s: &str, n: usize) -> usize {
    s.char_indices().nth(n).map_or(s.len(), |(i, _)| i)
}

#[derive(Default)]
struct Text {
    /// `text`, `thinking` or `plan`.
    kind: &'static str,
    pending: String,
    restore: Option<StreamRestorer>,
    restore_ready: bool,
    behind: String,
    blocked: bool,
    ended: bool,
}

#[derive(Default)]
struct Tool {
    id: Value,
    kind: Value,
    name: Value,
    args: String,
    over: bool,
}

/// The observer of one Cohere v2 chat stream.
#[derive(Default)]
pub(crate) struct CohereChat {
    texts: BTreeMap<u64, Text>,
    tools: BTreeMap<u64, Tool>,
    dropped_citations: BTreeSet<u64>,
    done: bool,
}

fn event_of(v: &Value) -> String {
    v.to_string()
}

fn delta_frame(kind: &str, index: u64, text: &str) -> String {
    match kind {
        "plan" => event_of(&json!({"type": "tool-plan-delta", "delta": {"message": {"tool_plan": text}}})),
        "thinking" => event_of(&json!({"type": "content-delta", "index": index, "delta": {"message": {"content": {"thinking": text}}}})),
        _ => event_of(&json!({"type": "content-delta", "index": index, "delta": {"message": {"content": {"text": text}}}})),
    }
}

fn end_frame(index: u64) -> String {
    event_of(&json!({"type": "content-end", "index": index}))
}

impl CohereChat {
    fn text(&mut self, index: u64, kind: &'static str) -> &mut Text {
        self.texts.entry(index).or_insert_with(|| Text { kind, ..Text::default() })
    }

    /// One event (already gated): the payloads the client gets instead.
    pub(crate) fn feed(&mut self, raw: &str, obj: &Value, g: &mut dyn Guard) -> Vec<String> {
        if self.done {
            return vec![];
        }
        let ty = obj.get("type").and_then(Value::as_str).unwrap_or("");
        let index = obj.get("index").and_then(Value::as_u64);
        let mut out = Vec::new();
        // the plan ends with the first event that is not a plan delta
        if ty != "tool-plan-delta" {
            out.extend(self.flush_plan(g));
        }
        let content = obj.pointer("/delta/message/content");
        match ty {
            "content-start" => {
                let Some(i) = index else { return self.refuse_unreadable(g) };
                let kind = if content.and_then(|c| c.get("type")).and_then(Value::as_str) == Some("thinking") { "thinking" } else { "text" };
                self.text(i, kind);
                let first = content.and_then(|c| c.get(kind)).and_then(Value::as_str).unwrap_or("").to_string();
                let mut start = obj.clone();
                if !first.is_empty() {
                    if let Some(c) = start.pointer_mut("/delta/message/content") {
                        c[kind] = json!("");
                    }
                    self.push(i, &first, g);
                }
                out.push(if first.is_empty() { raw.to_string() } else { event_of(&start) });
                out.extend(self.release(i, g));
            }
            "content-delta" => {
                let Some(i) = index else { return self.refuse_unreadable(g) };
                let (kind, text) = match content {
                    Some(c) if c.get("thinking").is_some() => ("thinking", c.get("thinking")),
                    Some(c) => ("text", c.get("text")),
                    None => ("text", None),
                };
                self.text(i, kind);
                match text {
                    Some(Value::String(t)) => {
                        let t = t.clone();
                        self.push(i, &t, g);
                    }
                    Some(Value::Null) | None => {}
                    // a part the guard cannot read is never sent
                    Some(_) => out.extend(self.block(i, &g.withhold_secret(true).unwrap_or_else(|| SECRET_MARKER.to_string()))),
                }
                out.extend(self.release(i, g));
            }
            "content-end" => {
                let Some(i) = index else { return self.refuse_unreadable(g) };
                out.extend(self.flush(i, g));
                if let Some(t) = self.texts.get_mut(&i) {
                    t.ended = true;
                }
                out.push(raw.to_string());
            }
            "tool-plan-delta" => {
                let text = obj.pointer("/delta/message/tool_plan").and_then(Value::as_str).unwrap_or("").to_string();
                self.text(PLAN, "plan");
                self.push(PLAN, &text, g);
                out.extend(self.release(PLAN, g));
            }
            "tool-call-start" => {
                let Some(i) = index else { return self.refuse_unreadable(g) };
                let call = obj.pointer("/delta/message/tool_calls");
                let t = self.tools.entry(i).or_default();
                if let Some(c) = call {
                    t.id = c.get("id").cloned().unwrap_or(Value::Null);
                    t.kind = c.get("type").cloned().unwrap_or(json!("function"));
                    t.name = c.get("function").and_then(|f| f.get("name")).cloned().unwrap_or(Value::Null);
                    push_args(t, c.get("function").and_then(|f| f.get("arguments")));
                }
            }
            "tool-call-delta" => {
                let Some(i) = index else { return self.refuse_unreadable(g) };
                let args = obj.pointer("/delta/message/tool_calls/function/arguments");
                push_args(self.tools.entry(i).or_default(), args);
            }
            "tool-call-end" => {
                let Some(i) = index else { return self.refuse_unreadable(g) };
                out.extend(self.flush_tool(i, g));
            }
            "citation-start" => {
                let i = index.unwrap_or(0);
                let cite = obj.pointer("/delta/message/citations").cloned().unwrap_or(Value::Null);
                if self.cited_secret(&cite, g) {
                    self.dropped_citations.insert(i);
                } else {
                    out.push(raw.to_string());
                }
            }
            "citation-end" => {
                if !self.dropped_citations.remove(&index.unwrap_or(0)) {
                    out.push(raw.to_string());
                }
            }
            "message-end" => {
                out.extend(self.end(g));
                out.push(raw.to_string());
            }
            _ => out.push(raw.to_string()),
        }
        out
    }

    /// An event that cannot be placed (no index): the stream cannot be held safely, so it ends here.
    fn refuse_unreadable(&mut self, g: &mut dyn Guard) -> Vec<String> {
        let _ = g.withhold_secret(true);
        self.abort()
    }

    /// Whether a citation carries a secret (its text and the string values of its sources).
    fn cited_secret(&mut self, cite: &Value, g: &mut dyn Guard) -> bool {
        let mut paths = Vec::new();
        string_slots(cite, &[], &mut paths);
        let mut found = false;
        for p in paths {
            if let Some(t) = at(cite, &p).and_then(Value::as_str).filter(|t| !t.is_empty()) {
                if g.secret(t).is_some() {
                    found = true;
                }
            }
        }
        found
    }

    fn push(&mut self, i: u64, t: &str, g: &mut dyn Guard) {
        let Some(tx) = self.texts.get_mut(&i) else { return };
        if tx.blocked {
            return;
        }
        if !tx.restore_ready {
            tx.restore_ready = true;
            tx.restore = g.restorer(false);
        }
        tx.pending.push_str(t);
    }

    /// The release of one block: everything held scanned, then up to the release point moderated and restored.
    fn release(&mut self, i: u64, g: &mut dyn Guard) -> Vec<String> {
        let Some(tx) = self.texts.get_mut(&i) else { return vec![] };
        if tx.blocked || chars(&tx.pending) <= stream_hold::SECRET_HOLD_CHARS {
            return vec![];
        }
        let held = tx.pending.clone();
        if let Some(m) = g.secret(&held) {
            return self.block(i, &m);
        }
        let cut = match stream_hold::release_point(&held) {
            Some(c) => c,
            None => match g.withhold_secret(false) {
                Some(m) => return self.block(i, &m),
                None => held.len(),
            },
        };
        if cut == 0 {
            return vec![];
        }
        self.emit(i, cut, false, g)
    }

    /// Release `pending[..cut]` (all of it when `last`): moderation, restore, the frame.
    fn emit(&mut self, i: u64, cut: usize, last: bool, g: &mut dyn Guard) -> Vec<String> {
        let Some(tx) = self.texts.get_mut(&i) else { return vec![] };
        let kind = tx.kind;
        let release = tx.pending[..cut].to_string();
        let rest = tx.pending[cut..].to_string();
        let la = rest[..char_at(&rest, MODERATION_LOOKAHEAD)].to_string();
        let (sent, carry, blocked) = match g.moderate(&release, &la, &tx.behind) {
            Some(c) => (c.release, c.carry, c.blocked.map(|b| b.as_str().to_string())),
            None => (release.clone(), String::new(), None),
        };
        let kept_len = release.len().saturating_sub(carry.len());
        let behind = format!("{}{}", tx.behind, &release[..kept_len]);
        let n = chars(&behind);
        tx.behind = behind[char_at(&behind, n.saturating_sub(MODERATION_BEHIND))..].to_string();
        tx.pending = format!("{carry}{rest}");
        let mut text = match tx.restore.as_mut() {
            Some(r) => r.push(&sent),
            None => sent,
        };
        let end_blocked = blocked.is_some();
        if (last || end_blocked) && tx.restore.is_some() {
            let mut r = tx.restore.take().expect("present");
            text += &r.finish();
            g.restored(r.stats());
        }
        let mut out = Vec::new();
        if !text.is_empty() {
            out.push(delta_frame(kind, i, &text));
        }
        if let Some(c) = blocked {
            g.moderation_blocked(&c);
            let marker = format!(
                "[AgentQila: the rest of this reply was withheld by content moderation ({})]",
                moderation_label(&c)
            );
            out.extend(self.block(i, &marker));
        }
        out
    }

    /// One delta with the marker; the block's later text is dropped.
    fn block(&mut self, i: u64, marker: &str) -> Vec<String> {
        let Some(tx) = self.texts.get_mut(&i) else { return vec![] };
        tx.blocked = true;
        tx.pending.clear();
        tx.restore = None;
        let kind = tx.kind;
        vec![delta_frame(kind, i, marker)]
    }

    /// The end of a block: all held text scanned and released.
    fn flush(&mut self, i: u64, g: &mut dyn Guard) -> Vec<String> {
        let Some(tx) = self.texts.get(&i) else { return vec![] };
        if tx.blocked {
            return vec![];
        }
        let held = tx.pending.clone();
        if !held.is_empty() {
            if let Some(m) = g.secret(&held) {
                return self.block(i, &m);
            }
            if stream_hold::unterminated_secret(&held) {
                if let Some(m) = g.withhold_secret(false) {
                    return self.block(i, &m);
                }
            }
        }
        let tx = self.texts.get(&i).expect("present");
        if tx.pending.is_empty() && tx.restore.is_none() {
            return vec![];
        }
        let cut = tx.pending.len();
        self.emit(i, cut, true, g)
    }

    fn flush_plan(&mut self, g: &mut dyn Guard) -> Vec<String> {
        if self.texts.get(&PLAN).is_none_or(|t| t.ended) {
            return vec![];
        }
        let out = self.flush(PLAN, g);
        if let Some(t) = self.texts.get_mut(&PLAN) {
            t.ended = true;
        }
        out
    }

    /// A call held whole, sent as a start, a delta and an end.
    fn flush_tool(&mut self, i: u64, g: &mut dyn Guard) -> Vec<String> {
        let Some(mut t) = self.tools.remove(&i) else { return vec![] };
        let args = self.finish_args(&mut t, g);
        let start = json!({"type": "tool-call-start", "index": i, "delta": {"message": {"tool_calls": {
            "id": t.id, "type": t.kind, "function": {"name": t.name, "arguments": ""}}}}});
        let mut out = vec![event_of(&start)];
        if !args.is_empty() {
            out.push(event_of(&json!({"type": "tool-call-delta", "index": i,
                "delta": {"message": {"tool_calls": {"function": {"arguments": args}}}}})));
        }
        out.push(event_of(&json!({"type": "tool-call-end", "index": i})));
        out
    }

    /// A held call's arguments: scanned (as whole-reply scanning reads them), moderated, restored.
    fn finish_args(&mut self, t: &mut Tool, g: &mut dyn Guard) -> String {
        let withheld = |label: &str| json!({"withheld_by_content_moderation": label}).to_string();
        if t.over {
            g.withhold_secret(true);
            return withheld("secret");
        }
        let full = std::mem::take(&mut t.args);
        if full.is_empty() {
            return full;
        }
        let call = json!({"type": "function", "function": {"name": "", "arguments": full}});
        let reply = json!({"message": {"role": "assistant", "tool_calls": [call]}});
        let slots = cc_shape::reply_slots(cc_shape::Family::CohereChat, &reply);
        let texts = cc_shape::slot_texts(&reply, &slots);
        let mut secret = false;
        for text in texts.into_iter().flatten().filter(|t| !t.is_empty()) {
            if g.secret(&text).is_some() {
                secret = true;
            }
        }
        if secret {
            return withheld("secret");
        }
        let mut text = full.clone();
        let blocked = match serde_json::from_str::<Value>(&full) {
            Ok(mut obj) if obj.is_object() || obj.is_array() => {
                let (w, edited) = g.moderate_input(&mut obj);
                if edited && w.is_none() {
                    text = serde_json::to_string(&obj).unwrap_or(full.clone());
                }
                w
            }
            _ => g.moderate_opaque(&full),
        };
        if let Some(c) = blocked {
            g.moderation_blocked(&c);
            return withheld(moderation_label(&c));
        }
        if let Some(mut r) = g.restorer(true) {
            text = r.push(&text) + &r.finish();
            g.restored(r.stats());
        }
        text
    }

    /// The end of the stream (or `message-end`): every open block, the plan and every open call flushed.
    pub(crate) fn end(&mut self, g: &mut dyn Guard) -> Vec<String> {
        if self.done {
            return vec![];
        }
        let mut out = self.flush_plan(g);
        let open: Vec<u64> = self.texts.iter().filter(|(k, t)| **k != PLAN && !t.ended).map(|(k, _)| *k).collect();
        for i in open {
            out.extend(self.flush(i, g));
            if let Some(t) = self.texts.get_mut(&i) {
                t.ended = true;
            }
            out.push(end_frame(i));
        }
        let calls: Vec<u64> = self.tools.keys().copied().collect();
        for i in calls {
            out.extend(self.flush_tool(i, g));
        }
        out
    }

    /// The stream ends here (the host could not run the guard): the marker for every open block, its end, then
    /// `message-end` with `COMPLETE`; every later event answers nothing.
    pub(crate) fn abort(&mut self) -> Vec<String> {
        if self.done {
            return vec![];
        }
        self.done = true;
        let mut open: Vec<(u64, bool)> =
            self.texts.iter().filter(|(k, t)| **k != PLAN && !t.ended).map(|(k, t)| (*k, t.blocked)).collect();
        if open.is_empty() {
            open.push((0, false));
        }
        let mut out = Vec::new();
        for (i, blocked) in open {
            if !blocked {
                out.push(delta_frame("text", i, SECRET_MARKER));
            }
            out.push(end_frame(i));
        }
        out.push(event_of(&json!({"type": "message-end", "delta": {"finish_reason": "COMPLETE"}})));
        for t in self.texts.values_mut() {
            t.ended = true;
            t.blocked = true;
        }
        self.tools.clear();
        out
    }

    /// The content indexes not ended yet (none once aborted).
    pub(crate) fn open_indexes(&self) -> Vec<u64> {
        if self.done {
            return vec![];
        }
        self.texts.iter().filter(|(k, t)| **k != PLAN && !t.ended).map(|(k, _)| *k).collect()
    }

    /// [`Self::abort`] of a stream known only by its open indexes (index 0 when none was seen).
    pub(crate) fn abort_for(indexes: &[u64]) -> Vec<String> {
        let mut o = CohereChat::default();
        for i in indexes {
            o.texts.insert(*i, Text { kind: "text", ..Text::default() });
        }
        o.abort()
    }

    /// Whether [`Self::abort`] ended the stream.
    pub(crate) fn aborted(&self) -> bool {
        self.done
    }
}

fn push_args(t: &mut Tool, v: Option<&Value>) {
    match v {
        Some(Value::String(s)) if !t.over => {
            t.args.push_str(s);
            if chars(&t.args) > TOOL_INPUT_MODERATION_MAX {
                t.args.clear();
                t.over = true; // too big to hold: withheld at its end (the guard cannot read it whole)
            }
        }
        Some(Value::Null) | None | Some(Value::String(_)) => {}
        Some(_) => t.over = true,
    }
}
