//! A Gemini `streamGenerateContent` (`alt=sse`) stream. Every event is a whole `GenerateContentResponse` chunk
//! (`candidates[k].content.parts[]` carry the delta, `usageMetadata` is cumulative). The observer does, per candidate:
//! text (and thought text) parts are held back as Anthropic text is (the last [`TEXT_HOLDBACK`] characters and any open
//! secret prefix are kept until the next chunk; all held text is scanned before any of it is released; a block
//! replaces the rest of the candidate's text with the guard's marker), moderated (look-ahead and look-behind) and
//! restored; any other part (a function call, code, a tool response) arrives whole and is scanned as the whole-reply
//! walker scans it, a call's `args` moderated and restored value by value, a blocked one replaced by the withheld
//! object. The held text of a candidate is flushed before its next non-text part and at its `finishReason`. The tool
//! gate has already replaced a withheld `functionCall` part when the chunk gets here.
//!
//! Not read: streamed function-call arguments (`partialArgs`, Vertex `streamFunctionCallArguments`): the part is
//! replaced by a notice and the rest of that call dropped (fail closed).
use super::{Held, StreamRestorer};
use crate::runtime::shape::moderation_label;
use crate::runtime::{Call, Frame};
use serde_json::{json, Value};
use std::collections::HashMap;

/// The Gemini stream's state.
#[derive(Default)]
pub(crate) struct GeminiStream {
    /// (candidate index, thought) -> its open text.
    open: HashMap<(i64, bool), Held>,
    /// Candidate indexes in first-seen order (the end flush follows it).
    order: Vec<(i64, bool)>,
    aborted: bool,
}

impl GeminiStream {
    pub(crate) fn aborted(&self) -> bool {
        self.aborted
    }
    pub(crate) fn abort(&mut self) {
        self.aborted = true;
    }
}

const NOTICE_PARTIAL: &str = "[AgentQila: streamed function-call arguments are not supported and were withheld]";

fn held(index: i64, restore: Option<StreamRestorer>) -> Held {
    Held { bedrock: false, index: json!(index), pending: String::new(), blocked: false, restore, behind: String::new() }
}

impl Call {
    /// One chunk: the frames the client gets for it (the chunk itself, rewritten, or none).
    pub(super) fn gemini_feed(&mut self, frame: Frame, obj: &Value) -> Vec<Frame> {
        if let Some(u) = obj.get("usageMetadata").and_then(Value::as_object) {
            for (k, v) in u {
                self.st.usage.insert(k.clone(), v.clone());
            }
        }
        let mut chunk = obj.clone();
        let mut changed = false;
        let Some(cands) = chunk.get_mut("candidates").and_then(Value::as_array_mut) else {
            return vec![frame];
        };
        for (pos, cand) in cands.iter_mut().enumerate() {
            let k = cand.get("index").and_then(Value::as_i64).unwrap_or(pos as i64);
            let finished = cand.get("finishReason").is_some_and(|f| !f.is_null());
            let Some(content) = cand.get_mut("content").filter(|c| c.is_object()) else {
                if finished {
                    changed |= self.gemini_flush_into(cand, k, true);
                }
                continue;
            };
            let Some(parts) = content.get_mut("parts").and_then(Value::as_array_mut) else {
                if finished {
                    changed |= self.gemini_flush_into(cand, k, true);
                }
                continue;
            };
            let mut out: Vec<Value> = Vec::new();
            for part in std::mem::take(parts) {
                let thought = part.get("thought").and_then(Value::as_bool).unwrap_or(false);
                let text = part.get("text").and_then(Value::as_str).map(str::to_string);
                if let Some(text) = text.filter(|_| part.get("functionCall").is_none() && part.get("function_call").is_none()) {
                    changed = true;
                    let rel = self.gemini_text(k, thought, &text);
                    if !rel.is_empty() {
                        let mut p = part.clone();
                        p["text"] = Value::String(rel);
                        out.push(p);
                    }
                    continue;
                }
                if part.get("functionCall").and_then(|c| c.get("partialArgs")).is_some()
                    || part.get("functionCall").and_then(|c| c.get("partial_args")).is_some()
                {
                    changed = true;
                    out.extend(self.gemini_flush_parts(k));
                    out.push(json!({"text": NOTICE_PARTIAL}));
                    continue;
                }
                // a part that is not text: the held text goes first, then this part scanned whole
                let flushed = self.gemini_flush_parts(k);
                changed |= !flushed.is_empty();
                out.extend(flushed);
                let (p, c) = self.gemini_whole_part(part);
                changed |= c;
                out.push(p);
            }
            if finished {
                let flushed = self.gemini_flush_parts(k);
                changed |= !flushed.is_empty();
                out.extend(flushed);
            }
            if let Some(content) = cand.get_mut("content") {
                content["parts"] = Value::Array(out);
            }
        }
        if !changed {
            return vec![frame];
        }
        vec![Frame { event: frame.event, data: super::py_dumps(&chunk, true) }]
    }

    /// Adds `text` to the candidate's open text; the text that may be released now.
    fn gemini_text(&mut self, k: i64, thought: bool, text: &str) -> String {
        let key = (k, thought);
        let mut h = match self.st.gemini.open.remove(&key) {
            Some(h) => h,
            None => {
                self.st.gemini.order.push(key);
                let sr = self.new_restorer(false);
                held(k, sr)
            }
        };
        let out = self.gemini_text_in(&mut h, text);
        self.st.gemini.open.insert(key, h);
        out
    }

    fn gemini_text_in(&mut self, h: &mut Held, text: &str) -> String {
        if h.blocked {
            return String::new();
        }
        h.pending.push_str(text);
        if super::chars(&h.pending) <= super::TEXT_HOLDBACK {
            return String::new();
        }
        let pending = h.pending.clone();
        if let Some(marker) = self.reply_secret_check(&pending) {
            h.blocked = true;
            h.pending.clear();
            return marker;
        }
        let cut = match cc_safety::stream_hold::release_point(&pending) {
            Some(c) => c,
            None => match super::openai::Guard::withhold_secret(self, false) {
                Some(m) => {
                    h.blocked = true;
                    h.pending.clear();
                    return m;
                }
                None => pending.len(),
            },
        };
        if cut == 0 {
            return String::new();
        }
        let release = h.pending[..cut].to_string();
        h.pending = h.pending[cut..].to_string();
        let lookahead = h.pending.clone();
        let (release, blocked_by) = self.moderate(h, &release, &lookahead);
        let mut out = self.restore_text(h, &release, blocked_by.is_some());
        if let Some(c) = blocked_by {
            out.push_str(&self.gemini_moderation_block(h, &c));
        }
        out
    }

    fn gemini_moderation_block(&mut self, h: &mut Held, category: &str) -> String {
        h.blocked = true;
        h.pending.clear();
        self.moderation_blocked = Some(category.to_string());
        format!("[AgentQila: the rest of this reply was withheld by content moderation ({})]", moderation_label(category))
    }

    /// The held text of one candidate's open texts (thought and answer), released as text parts.
    fn gemini_flush_parts(&mut self, k: i64) -> Vec<Value> {
        let mut out = Vec::new();
        for thought in [true, false] {
            let Some(mut h) = self.st.gemini.open.remove(&(k, thought)) else { continue };
            let text = self.gemini_end_text(&mut h);
            if !text.is_empty() {
                let mut p = json!({"text": text});
                if thought {
                    p["thought"] = json!(true);
                }
                out.push(p);
            }
            self.st.gemini.order.retain(|key| *key != (k, thought));
        }
        out
    }

    fn gemini_end_text(&mut self, h: &mut Held) -> String {
        if h.blocked {
            return String::new();
        }
        let held = h.pending.clone();
        let mut marker = self.reply_secret_check(&held);
        if marker.is_none() && cc_safety::stream_hold::unterminated_secret(&held) {
            marker = super::openai::Guard::withhold_secret(self, false);
        }
        if let Some(m) = marker {
            h.blocked = true;
            h.pending.clear();
            return m;
        }
        let pending = std::mem::take(&mut h.pending);
        let (pending, blocked_by) = self.moderate(h, &pending, "");
        let mut out = self.restore_text(h, &pending, true);
        if let Some(c) = blocked_by {
            out.push_str(&self.gemini_moderation_block(h, &c));
        }
        out
    }

    /// Flushes a candidate's held text into `cand` as a text part appended to its `content.parts`.
    fn gemini_flush_into(&mut self, cand: &mut Value, k: i64, _final: bool) -> bool {
        let parts = self.gemini_flush_parts(k);
        if parts.is_empty() {
            return false;
        }
        if cand.get("content").is_none_or(|c| !c.is_object()) {
            cand["content"] = json!({"role": "model", "parts": []});
        }
        match cand["content"].get_mut("parts").and_then(Value::as_array_mut) {
            Some(list) => list.extend(parts),
            None => cand["content"]["parts"] = Value::Array(parts),
        }
        true
    }

    /// A part that is not text, scanned as the whole-reply walker scans it. (the part, changed)
    fn gemini_whole_part(&mut self, mut part: Value) -> (Value, bool) {
        let mut probe = json!({"candidates": [{"content": {"parts": [part.clone()]}}]});
        let slots = cc_shape::reply_slots(cc_shape::Family::Gemini, &probe);
        let texts = cc_shape::slot_texts(&probe, &slots);
        let mut edits = Vec::new();
        let mut withheld: Vec<Vec<cc_shape::PathPart>> = Vec::new();
        for (slot, text) in slots.iter().zip(texts) {
            let Some(text) = text.filter(|t| !t.is_empty()) else { continue };
            let Some(marker) = self.reply_secret_check(&text) else { continue };
            if slot.tool_input {
                if let Some(i) = cc_shape::gemini::args_index(&slot.path) {
                    let t: Vec<_> = slot.path.iter().take(i + 1).cloned().collect();
                    if !withheld.contains(&t) {
                        withheld.push(t);
                    }
                }
            } else {
                edits.push(cc_shape::Edit { path: slot.path.clone(), inner: None, text: marker });
            }
        }
        let mut changed = cc_shape::set_slots(&mut probe, &edits) > 0;
        let object = json!({"withheld_by_content_moderation": moderation_label("secret")});
        for t in withheld {
            if let Some(v) = crate::runtime::shape::at_mut(&mut probe, &t) {
                *v = object.clone();
                changed = true;
            }
        }
        // the calls' arguments: moderated, then restored, value by value
        let slots = cc_shape::reply_slots(cc_shape::Family::Gemini, &probe);
        changed |= self.moderate_gemini_inputs(&mut probe, &slots);
        for s in slots.iter().filter(|s| s.mode != cc_shape::Mode::ScanNoRestore) {
            let Some(Value::String(t)) = crate::runtime::shape::at(&probe, &s.path).cloned() else { continue };
            let mut sr = self.new_restorer(false);
            if sr.is_none() {
                continue;
            }
            let out = super::push(&mut sr, &t) + &super::finish_restorer(&mut sr, &mut self.st.restore);
            if out != t {
                if let Some(v) = crate::runtime::shape::at_mut(&mut probe, &s.path) {
                    *v = Value::String(out);
                    changed = true;
                }
            }
        }
        if changed {
            if let Some(p) = probe.pointer("/candidates/0/content/parts/0") {
                part = p.clone();
            }
        }
        (part, changed)
    }

    /// The end of the stream: every candidate's open text flushed, as one extra chunk.
    pub(super) fn gemini_end(&mut self) -> Vec<Frame> {
        let keys: Vec<(i64, bool)> = self.st.gemini.order.clone();
        let mut cands = Vec::new();
        let mut seen: Vec<i64> = Vec::new();
        for (k, _) in keys {
            if seen.contains(&k) {
                continue;
            }
            seen.push(k);
            let parts = self.gemini_flush_parts(k);
            if !parts.is_empty() {
                cands.push(json!({"index": k, "content": {"role": "model", "parts": parts}}));
            }
        }
        if cands.is_empty() {
            return vec![];
        }
        vec![Frame { event: None, data: super::py_dumps(&json!({"candidates": cands}), true) }]
    }
}
