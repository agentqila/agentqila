//! An OpenAI Chat Completions stream held back (C3 R3 CT11-CT13), for the embedded runtime ([`super::super::Call`])
//! and the proxy's standalone [`crate::stream_guard::StreamGuard`] alike.
//!
//! Per choice index, the content and the refusal are held separately. On each chunk all of the held text is scanned
//! by the secret guard before any of it is released, and only up to `cc_safety::stream_hold::release_point` (the last
//! 256 characters stay held, and so does an open secret prefix such as an unclosed `token = "`); the release is then
//! moderated (look-ahead and look-behind) and vault-restored, and re-emitted as a synthesised chunk that copies the
//! triggering chunk's `id`, `object`, `created`, `model`, `system_fingerprint` and `service_tier`. Logprobs entries
//! are held with their text and go out only with released text (never with redacted text, never after a block).
//! Tool-call argument deltas are held whole per call until the choice's `finish_reason`, then scanned (as whole-reply
//! scanning reads them), moderated and restored, and sent as one delta before the `finish_reason` chunk.
//!
//! A block (CT12) emits one content delta with the marker; later content, refusal and logprobs of that choice are
//! dropped, its `finish_reason` passes, other choices go on. At the end of a choice an unclosed quoted secret value is
//! withheld as a secret. [`OpenaiChat::abort`] (CT13) ends the stream: the guard's marker for every open choice, then
//! `finish_reason: "stop"` and `[DONE]`.
use crate::runtime::shape::{moderation_label, py_dumps, string_slots, at, at_mut};
use crate::runtime::{MODERATION_BEHIND, MODERATION_LOOKAHEAD, TOOL_INPUT_MODERATION_MAX};
use cc_safety::moderation::ReplyCheck;
use cc_safety::restore::{RestoreStats, StreamRestorer};
use cc_safety::stream_hold;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// The secret guard's marker (`Decision::marker` of the secrets rule).
pub const SECRET_MARKER: &str = "[BLOCKED by guardrail 'secrets/detected']";
/// The chunk fields a synthesised chunk copies from the chunk that triggered it.
const META: [&str; 6] = ["id", "object", "created", "model", "system_fingerprint", "service_tier"];

/// Held text that cannot be scanned whole (an unclosed quoted value at the end, a hold above its limit), counted as
/// one scan: the marker in block mode or when `force` (counted blocked), `None` with secrets relaxed (counted
/// warned). One rule for the Anthropic text, the OpenAI observer and the proxy's guard.
pub(crate) fn withhold(on_secrets: Option<&str>, force: bool, scans: &mut usize, blocked: &mut usize, warned: &mut usize) -> Option<String> {
    *scans += 1;
    if force || matches!(on_secrets, None | Some("block")) {
        *blocked += 1;
        Some(SECRET_MARKER.to_string())
    } else {
        *warned += 1;
        None
    }
}

/// What the observer asks of its host: the secret guard, reply moderation and the vault restorers.
pub(crate) trait Guard {
    /// The secret check of held text: the marker when the client must not get it (counted as a scan).
    fn secret(&mut self, text: &str) -> Option<String>;
    /// The check of text the provider fetched or ran (a Responses `file_search` result, MCP output, code
    /// interpreter logs; RA29): the secret check plus the indirect-injection rules of `source` (`rag`, `mcp`,
    /// `tool`, `agent`). Default: the secret check only.
    fn fetched(&mut self, text: &str, _source: &str) -> Option<String> {
        self.secret(text)
    }
    /// Held text that cannot be scanned whole (an unclosed quoted value at the end, a hold above its limit): the
    /// marker in block mode (or always when `force`), counted blocked; `None` in warn mode, counted warned.
    fn withhold_secret(&mut self, force: bool) -> Option<String>;
    /// Reply moderation of a release (`ReplyModerator::check`); `None` when moderation is off.
    fn moderate(&mut self, release: &str, lookahead: &str, behind: &str) -> Option<ReplyCheck>;
    /// A tool-call input's string values moderated in place: (blocking category, changed).
    fn moderate_input(&mut self, obj: &mut Value) -> (Option<String>, bool);
    /// An input that is not JSON, moderated whole: the blocking category.
    fn moderate_opaque(&mut self, text: &str) -> Option<String>;
    /// A new vault restorer (`json`: for arguments text); `None` when nothing was tokenized.
    fn restorer(&mut self, json: bool) -> Option<StreamRestorer>;
    /// A finished restorer's counts.
    fn restored(&mut self, stats: RestoreStats);
    /// Moderation withheld text or an input of this category.
    fn moderation_blocked(&mut self, category: &str);
}

/// Held text of one field (content or refusal) of one choice.
#[derive(Default)]
struct Text {
    pending: String,
    /// Characters of the stream moved out of `pending` so far (released, redacted or restored).
    consumed: usize,
    restore: Option<StreamRestorer>,
    restore_ready: bool,
    behind: String,
    /// (start, end of its text in characters of the stream, logprobs entries).
    logprobs: Vec<(usize, usize, Vec<Value>)>,
    /// The furthest character of the stream a moderation redaction covered: an entry starting before it is never
    /// sent (its token would carry redacted text).
    redacted_upto: usize,
    /// Characters received so far.
    received: usize,
}

/// One tool call held whole.
#[derive(Default)]
struct Tool {
    /// The call's fields other than `function` / `custom` (id, type, ...), first seen wins.
    head: Map<String, Value>,
    /// `function` or `custom`.
    kind: String,
    /// The function's fields other than `arguments` / `input` (name, ...).
    fields: Map<String, Value>,
    args: String,
    over: bool,
}

#[derive(Default)]
struct Choice {
    index: Value,
    content: Text,
    refusal: Text,
    blocked: bool,
    tools: BTreeMap<u64, Tool>,
    tool_index: Vec<Value>,
    function_call: Option<Tool>,
    finished: bool,
    logprobs_key: bool,
    /// The `role` of a chunk whose text was held: sent with the choice's first synthesised delta.
    role: Option<Value>,
}

/// The observer of one OpenAI chat stream.
#[derive(Default)]
pub(crate) struct OpenaiChat {
    choices: Vec<Choice>,
    meta: Map<String, Value>,
    done: bool,
    /// M10 (`ct-off` builds under `CC_CT_OFF=1`): the text already delivered, scanned at the end.
    pre_slice_text: String,
}

fn chars(s: &str) -> usize {
    s.chars().count()
}

fn char_at(s: &str, n: usize) -> usize {
    s.char_indices().nth(n).map_or(s.len(), |(i, _)| i)
}

fn truthy(v: Option<&Value>) -> bool {
    !matches!(v, None | Some(Value::Null) | Some(Value::Bool(false)))
        && !matches!(v, Some(Value::String(s)) if s.is_empty())
}

/// The order a provider writes chunk keys in (an unknown key goes after these, sorted): synthesised and rewritten
/// chunks read like the provider's own.
const KEY_ORDER: [&str; 26] = [
    "index", "id", "object", "created", "model", "system_fingerprint", "service_tier", "choices", "type", "delta",
    "role", "content", "refusal", "tool_calls", "function_call", "function", "custom", "name", "arguments", "input",
    "token", "logprob", "bytes", "top_logprobs", "logprobs", "finish_reason",
];

/// Python's `json.dumps` (ensure_ascii, default separators) with object keys in [`KEY_ORDER`].
fn frame(obj: &Value) -> String {
    let mut out = String::new();
    dump(obj, &mut out);
    out
}

fn dump(v: &Value, out: &mut String) {
    match v {
        Value::Object(m) => {
            let rank = |k: &str| KEY_ORDER.iter().position(|o| *o == k).unwrap_or(KEY_ORDER.len());
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort_by(|a, b| (rank(a), a.as_str()).cmp(&(rank(b), b.as_str())));
            out.push('{');
            for (i, k) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                out.push_str(&py_dumps(&Value::String(k.clone()), true));
                out.push_str(": ");
                dump(&m[k], out);
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dump(x, out);
            }
            out.push(']');
        }
        _ => out.push_str(&py_dumps(v, true)),
    }
}

impl OpenaiChat {
    fn choice(&mut self, index: &Value) -> &mut Choice {
        if let Some(i) = self.choices.iter().position(|c| &c.index == index) {
            return &mut self.choices[i];
        }
        self.choices.push(Choice { index: index.clone(), ..Choice::default() });
        self.choices.last_mut().expect("just pushed")
    }

    /// A synthesised chunk of choice `index` with `delta` (and logprobs when the stream carries them).
    fn chunk(&self, index: &Value, delta: Value, logprobs: Option<Value>, finish: Option<Value>) -> String {
        let mut o = Map::new();
        for k in META {
            if let Some(v) = self.meta.get(k) {
                o.insert(k.to_string(), v.clone());
            }
        }
        let mut c = Map::new();
        c.insert("index".into(), index.clone());
        c.insert("delta".into(), delta);
        if let Some(lp) = logprobs {
            c.insert("logprobs".into(), lp);
        }
        c.insert("finish_reason".into(), finish.unwrap_or(Value::Null));
        o.insert("choices".into(), Value::Array(vec![Value::Object(c)]));
        frame(&Value::Object(o))
    }

    /// `delta` with the choice's held `role` (once).
    fn with_role(&mut self, ci: usize, mut delta: Value) -> Value {
        if let (Some(r), Some(d)) = (self.choices[ci].role.take(), delta.as_object_mut()) {
            d.insert("role".into(), r);
        }
        delta
    }

    fn lp(&self, ci: usize, field: &str, entries: Vec<Value>) -> Option<Value> {
        if !self.choices[ci].logprobs_key {
            return None;
        }
        if entries.is_empty() {
            return Some(Value::Null);
        }
        let mut m = Map::new();
        m.insert("content".into(), Value::Null);
        m.insert("refusal".into(), Value::Null);
        m.insert(field.to_string(), Value::Array(entries));
        Some(Value::Object(m))
    }

    /// One chunk (`choices` present, already gated): the frames the client gets instead (`data` strings).
    pub(crate) fn feed(&mut self, raw: &str, obj: &Value, g: &mut dyn Guard) -> Vec<String> {
        if self.done {
            return vec![];
        }
        if cc_shape::ct_off() {
            // the pre-slice stream: every frame goes out as it came, the text is scanned after delivery
            for c in obj.get("choices").and_then(Value::as_array).into_iter().flatten() {
                if let Some(t) = c.get("delta").and_then(|d| d.get("content")).and_then(Value::as_str) {
                    self.pre_slice_text.push_str(t);
                }
            }
            return vec![raw.to_string()];
        }
        if let Some(o) = obj.as_object() {
            for k in META {
                if let Some(v) = o.get(k) {
                    self.meta.insert(k.to_string(), v.clone());
                }
            }
        }
        let Some(list) = obj.get("choices").and_then(Value::as_array) else { return vec![raw.to_string()] };
        let mut out = Vec::new();
        let mut residual = Vec::new();
        let mut touched = false;
        for (pos, c) in list.iter().enumerate() {
            let Some(co) = c.as_object() else {
                residual.push(c.clone());
                continue;
            };
            let index = co.get("index").cloned().unwrap_or(json!(pos));
            let (held, rest) = self.take_choice(&index, co, g, &mut out);
            touched |= held;
            if let Some(r) = rest {
                residual.push(r);
            }
        }
        if !touched || residual.as_slice() == list.as_slice() {
            out.push(raw.to_string()); // nothing of this chunk was held or changed: its own bytes
            return out;
        }
        let usage = obj.get("usage").is_some_and(|u| !u.is_null());
        if !residual.is_empty() || usage {
            let mut o = obj.clone();
            o["choices"] = Value::Array(residual);
            out.push(frame(&o));
        }
        out
    }

    /// One choice of a chunk: (whether anything of it was held, what stays of it in the chunk).
    fn take_choice(&mut self, index: &Value, co: &Map<String, Value>, g: &mut dyn Guard, out: &mut Vec<String>) -> (bool, Option<Value>) {
        let delta = co.get("delta").and_then(Value::as_object).cloned().unwrap_or_default();
        let finish = truthy(co.get("finish_reason"));
        // a string, or a list of text parts held as their concatenated text (any other part: blocked)
        let mut bad_part = false;
        let mut text = |k: &str| match delta.get(k) {
            Some(Value::String(t)) if !t.is_empty() => Some(t.clone()),
            Some(Value::Array(ps)) => {
                let mut s = String::new();
                for p in ps {
                    match (p.get("type").and_then(Value::as_str), p.get("text").and_then(Value::as_str)) {
                        (Some("text"), Some(t)) => s.push_str(t),
                        _ => bad_part = true,
                    }
                }
                (!s.is_empty()).then_some(s)
            }
            _ => None,
        };
        let (content, refusal) = (text("content"), text("refusal"));
        let tools = delta.get("tool_calls").filter(|v| !v.is_null()).cloned();
        let fcall = delta.get("function_call").filter(|v| !v.is_null()).cloned();
        let lp_of = |k: &str| {
            co.get("logprobs").and_then(|l| l.get(k)).and_then(Value::as_array).filter(|a| !a.is_empty()).cloned()
        };
        let (lp_content, lp_refusal) = (lp_of("content"), lp_of("refusal"));
        let held = content.is_some() || refusal.is_some() || tools.is_some() || fcall.is_some() || lp_content.is_some()
            || lp_refusal.is_some() || bad_part;
        if !held && !finish {
            self.choice(index); // known, so an abort ends it too
            return (false, Some(Value::Object(co.clone())));
        }
        let ci = {
            let ch = self.choice(index);
            ch.logprobs_key |= co.contains_key("logprobs");
            self.choices.iter().position(|c| &c.index == index).expect("present")
        };
        // CT11: the role goes with the choice's first released delta (or this chunk's finish, when nothing was)
        if let Some(r) = delta.get("role").filter(|r| !r.is_null()) {
            let ch = &mut self.choices[ci];
            if !ch.finished && ch.role.is_none() {
                ch.role = Some(r.clone());
            }
        }
        if !self.choices[ci].finished {
            if let Some(t) = content {
                self.push_text(ci, true, &t, lp_content, g);
            } else if let Some(lp) = lp_content {
                self.push_text(ci, true, "", Some(lp), g);
            }
            if let Some(t) = refusal {
                self.push_text(ci, false, &t, lp_refusal, g);
            } else if let Some(lp) = lp_refusal {
                self.push_text(ci, false, "", Some(lp), g);
            }
            if let Some(Value::Array(calls)) = tools {
                for (pos, tc) in calls.iter().enumerate() {
                    self.push_tool(ci, pos, tc);
                }
            }
            if bad_part && !self.choices[ci].blocked {
                // a part the guard cannot read is never sent
                let m = g.withhold_secret(true).unwrap_or_else(|| SECRET_MARKER.to_string());
                out.extend(self.block(ci, &m));
            }
            if let Some(fc) = fcall {
                let ch = &mut self.choices[ci];
                let t = ch.function_call.get_or_insert_with(|| Tool { kind: "function_call".into(), ..Tool::default() });
                merge_function(t, &fc);
            }
            if finish {
                out.extend(self.flush(ci, g));
                self.choices[ci].finished = true;
            } else {
                out.extend(self.release(ci, true, g));
                out.extend(self.release(ci, false, g));
            }
        }
        let mut rest = co.clone();
        let mut d = delta;
        for k in ["content", "refusal", "tool_calls", "function_call"] {
            if d.get(k).is_some_and(|v| !v.is_null() && v.as_str() != Some("")) {
                d.remove(k);
            }
        }
        d.remove("role");
        if finish {
            if let Some(r) = self.choices[ci].role.take() {
                d.insert("role".into(), r);
            }
        }
        let keep = finish || d.values().any(|v| !v.is_null() && v.as_str() != Some(""));
        if !keep {
            return (true, None);
        }
        rest.insert("delta".into(), Value::Object(d));
        if rest.contains_key("logprobs") {
            rest.insert("logprobs".into(), Value::Null);
        }
        (true, Some(Value::Object(rest)))
    }

    fn text_mut(&mut self, ci: usize, content: bool) -> &mut Text {
        let ch = &mut self.choices[ci];
        if content {
            &mut ch.content
        } else {
            &mut ch.refusal
        }
    }

    fn push_text(&mut self, ci: usize, content: bool, t: &str, lp: Option<Vec<Value>>, g: &mut dyn Guard) {
        if self.choices[ci].blocked {
            return;
        }
        let tx = self.text_mut(ci, content);
        if !tx.restore_ready {
            tx.restore_ready = true;
            tx.restore = g.restorer(false);
        }
        tx.pending.push_str(t);
        let start = tx.received;
        tx.received += chars(t);
        if let Some(lp) = lp {
            let end = tx.received;
            tx.logprobs.push((start, end, lp));
        }
    }

    fn push_tool(&mut self, ci: usize, pos: usize, tc: &Value) {
        let ch = &mut self.choices[ci];
        let idx = tc.get("index").and_then(Value::as_u64).unwrap_or(pos as u64);
        if !ch.tools.contains_key(&idx) {
            ch.tool_index.push(tc.get("index").cloned().unwrap_or(json!(idx)));
        }
        let t = ch.tools.entry(idx).or_default();
        let Some(o) = tc.as_object() else {
            t.over = true; // not a call: withheld at its end
            return;
        };
        for (k, v) in o {
            match k.as_str() {
                "function" | "custom" => {
                    t.kind = k.clone();
                    merge_function(t, v);
                }
                _ => {
                    t.head.entry(k.clone()).or_insert_with(|| v.clone());
                }
            }
        }
    }

    /// The release of one field: everything held scanned, then up to the release point moderated and restored.
    fn release(&mut self, ci: usize, content: bool, g: &mut dyn Guard) -> Vec<String> {
        if self.choices[ci].blocked {
            return vec![];
        }
        let tx = self.text_mut(ci, content);
        if chars(&tx.pending) <= stream_hold::SECRET_HOLD_CHARS {
            return vec![];
        }
        let held = tx.pending.clone();
        if let Some(m) = g.secret(&held) {
            return self.block(ci, &m);
        }
        let cut = match stream_hold::release_point(&held) {
            Some(c) => c,
            None => match g.withhold_secret(false) {
                Some(m) => return self.block(ci, &m),
                None => held.len(),
            },
        };
        if cut == 0 {
            return vec![];
        }
        self.emit(ci, content, cut, false, g)
    }

    /// Release `pending[..cut]` (all of it when `last`): moderation, restore, logprobs, the frames.
    fn emit(&mut self, ci: usize, content: bool, cut: usize, last: bool, g: &mut dyn Guard) -> Vec<String> {
        let field = if content { "content" } else { "refusal" };
        let index = self.choices[ci].index.clone();
        let tx = self.text_mut(ci, content);
        let release = tx.pending[..cut].to_string();
        let rest = tx.pending[cut..].to_string();
        let la = rest[..char_at(&rest, MODERATION_LOOKAHEAD)].to_string();
        let (sent, carry, blocked, redacted) = match g.moderate(&release, &la, &tx.behind) {
            Some(c) => {
                let kept = &release[..release.len().saturating_sub(c.carry.len())];
                let redacted = c.release != kept;
                (c.release, c.carry, c.blocked.map(|b| b.as_str().to_string()), redacted)
            }
            None => (release.clone(), String::new(), None, false),
        };
        let tx = self.text_mut(ci, content);
        let kept_len = release.len().saturating_sub(carry.len());
        let behind = format!("{}{}", tx.behind, &release[..kept_len]);
        let n = chars(&behind);
        tx.behind = behind[char_at(&behind, n.saturating_sub(MODERATION_BEHIND))..].to_string();
        tx.pending = format!("{carry}{rest}");
        tx.consumed += chars(&release[..kept_len]);
        if redacted {
            tx.redacted_upto = tx.redacted_upto.max(tx.consumed);
        }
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
        let tx = self.text_mut(ci, content);
        let visible = tx.consumed.saturating_sub(tx.restore.as_ref().map_or(0, |r| chars(r.held())));
        let upto = if last && !end_blocked { usize::MAX } else { visible };
        let mut entries = Vec::new();
        while tx.logprobs.first().is_some_and(|(_, e, _)| *e <= upto) {
            let (start, _, lp) = tx.logprobs.remove(0);
            if start >= tx.redacted_upto {
                entries.extend(lp);
            }
        }
        let mut out = Vec::new();
        if !text.is_empty() || !entries.is_empty() {
            let lp = self.lp(ci, field, entries);
            let delta = self.with_role(ci, json!({ field: text }));
            out.push(self.chunk(&index, delta, lp, None));
        }
        if let Some(c) = blocked {
            g.moderation_blocked(&c);
            let marker = format!(
                "[AgentQila: the rest of this reply was withheld by content moderation ({})]",
                moderation_label(&c)
            );
            out.extend(self.block(ci, &marker));
        }
        out
    }

    /// CT12: one content delta with the marker; the choice's later text and logprobs are dropped.
    fn block(&mut self, ci: usize, marker: &str) -> Vec<String> {
        let ch = &mut self.choices[ci];
        ch.blocked = true;
        for tx in [&mut ch.content, &mut ch.refusal] {
            tx.pending.clear();
            tx.logprobs.clear();
            tx.restore = None;
        }
        let index = ch.index.clone();
        let lp = self.choices[ci].logprobs_key.then_some(Value::Null);
        let delta = self.with_role(ci, json!({"content": marker}));
        vec![self.chunk(&index, delta, lp, None)]
    }

    /// The end of a choice: all held text scanned and released, then its tool calls.
    fn flush(&mut self, ci: usize, g: &mut dyn Guard) -> Vec<String> {
        let mut out = Vec::new();
        // both fields are scanned before either is released: a secret in one withholds the other's held text too
        for content in [true, false] {
            if self.choices[ci].blocked {
                break;
            }
            let held = self.text_mut(ci, content).pending.clone();
            if held.is_empty() {
                continue;
            }
            if let Some(m) = g.secret(&held) {
                out.extend(self.block(ci, &m));
            } else if stream_hold::unterminated_secret(&held) {
                if let Some(m) = g.withhold_secret(false) {
                    out.extend(self.block(ci, &m));
                }
            }
        }
        for content in [true, false] {
            if self.choices[ci].blocked {
                break;
            }
            let tx = self.text_mut(ci, content);
            if tx.pending.is_empty() && tx.logprobs.is_empty() && tx.restore.is_none() {
                continue;
            }
            let cut = tx.pending.len();
            out.extend(self.emit(ci, content, cut, true, g));
        }
        out.extend(self.flush_tools(ci, g));
        out
    }

    fn flush_tools(&mut self, ci: usize, g: &mut dyn Guard) -> Vec<String> {
        let ch = &mut self.choices[ci];
        let tools = std::mem::take(&mut ch.tools);
        let order = std::mem::take(&mut ch.tool_index);
        let fc = ch.function_call.take();
        let index = ch.index.clone();
        let mut calls = Vec::new();
        for (i, (_, mut t)) in tools.into_iter().enumerate() {
            let args = self.finish_args(&mut t, g);
            let mut call = Map::new();
            call.insert("index".into(), order.get(i).cloned().unwrap_or(json!(i)));
            for (k, v) in &t.head {
                if k != "index" {
                    call.insert(k.clone(), v.clone());
                }
            }
            let kind = if t.kind.is_empty() { "function".to_string() } else { t.kind.clone() };
            let mut f = t.fields.clone();
            f.insert(if kind == "custom" { "input" } else { "arguments" }.into(), Value::String(args));
            call.insert(kind, Value::Object(f));
            calls.push(Value::Object(call));
        }
        let mut out = Vec::new();
        if !calls.is_empty() {
            let delta = self.with_role(ci, json!({"tool_calls": calls}));
            out.push(self.chunk(&index, delta, None, None));
        }
        if let Some(mut t) = fc {
            let args = self.finish_args(&mut t, g);
            let mut f = t.fields.clone();
            f.insert("arguments".into(), Value::String(args));
            let delta = self.with_role(ci, json!({"function_call": f}));
            out.push(self.chunk(&index, delta, None, None));
        }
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
        // the secret guard reads exactly what whole-reply scanning reads for this call
        let mut call = json!({"type": "function", "function": {"name": "", "arguments": full}});
        if t.kind == "custom" {
            call = json!({"type": "custom", "custom": {"name": "", "input": full}});
        }
        let reply = json!({"choices": [{"index": 0, "message": {"role": "assistant", "tool_calls": [call]}}]});
        let slots = cc_shape::reply_slots(cc_shape::Family::OpenaiChat, &reply);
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

    /// `[DONE]` or the end of the stream: every open choice flushed (no finish chunk: the provider's own, if any,
    /// was already sent or never came).
    pub(crate) fn end(&mut self, g: &mut dyn Guard) -> Vec<String> {
        if self.done {
            return vec![];
        }
        if !self.pre_slice_text.is_empty() {
            let text = std::mem::take(&mut self.pre_slice_text);
            let _ = g.secret(&text); // counted only: it was already sent
        }
        let mut out = Vec::new();
        for ci in 0..self.choices.len() {
            if !self.choices[ci].finished {
                out.extend(self.flush(ci, g));
                self.choices[ci].finished = true;
            }
        }
        out
    }

    /// CT13: the stream ends here: the marker for every open choice, `finish_reason: "stop"`, `[DONE]`.
    pub(crate) fn abort(&mut self) -> Vec<String> {
        if self.done {
            return vec![];
        }
        self.done = true;
        let mut open: Vec<(Value, bool, bool)> = self
            .choices
            .iter()
            .filter(|c| !c.finished)
            .map(|c| (c.index.clone(), c.blocked, c.logprobs_key))
            .collect();
        if self.choices.is_empty() {
            open.push((json!(0), false, false));
        }
        let mut out = Vec::new();
        for (index, blocked, lp) in open {
            let lp = lp.then_some(Value::Null);
            if !blocked {
                out.push(self.chunk(&index, json!({"content": SECRET_MARKER}), lp.clone(), None));
            }
            out.push(self.chunk(&index, json!({}), lp, Some(json!("stop"))));
        }
        for c in &mut self.choices {
            c.finished = true;
            c.blocked = true;
        }
        out.push("[DONE]".to_string());
        out
    }

    /// The choices not finished yet (none once aborted).
    pub(crate) fn open_indexes(&self) -> Vec<Value> {
        if self.done {
            return vec![];
        }
        self.choices.iter().filter(|c| !c.finished).map(|c| c.index.clone()).collect()
    }

    /// [`Self::abort`] of a stream known only by its open choices (choice 0 when none was seen).
    pub(crate) fn abort_for(indexes: &[Value]) -> Vec<String> {
        let mut o = OpenaiChat::default();
        o.meta.insert("object".into(), json!("chat.completion.chunk"));
        for i in indexes {
            o.choices.push(Choice { index: i.clone(), ..Choice::default() });
        }
        o.abort()
    }

    /// Whether [`Self::abort`] ended the stream.
    pub(crate) fn aborted(&self) -> bool {
        self.done
    }
}

/// A `function` / `custom` / `function_call` delta merged into a held call.
fn merge_function(t: &mut Tool, v: &Value) {
    let Some(f) = v.as_object() else {
        t.over = true;
        return;
    };
    for (k, v) in f {
        match (k.as_str(), v) {
            ("arguments" | "input", Value::String(s)) => {
                if t.over {
                    continue;
                }
                t.args.push_str(s);
                if chars(&t.args) > TOOL_INPUT_MODERATION_MAX {
                    t.args.clear();
                    t.over = true; // too big to hold: withheld at its end (the guard cannot read it whole)
                }
            }
            ("arguments" | "input", Value::Null) => {}
            ("arguments" | "input", _) => t.over = true,
            ("name", Value::String(s)) => match t.fields.get_mut("name") {
                Some(Value::String(n)) => n.push_str(s),
                _ => {
                    t.fields.insert("name".into(), v.clone());
                }
            },
            _ => {
                t.fields.entry(k.clone()).or_insert_with(|| v.clone());
            }
        }
    }
}

/// The string values of a tool input moderated in place by `check` (the runtime's `moderate_tool_input`).
pub(crate) fn moderate_values(obj: &mut Value, mut check: impl FnMut(&str) -> ReplyCheck) -> (Option<String>, bool) {
    let mut slots = Vec::new();
    string_slots(obj, &[], &mut slots);
    let mut changed = false;
    for path in slots {
        let Some(text) = at(obj, &path).and_then(Value::as_str).map(str::to_string) else { continue };
        let c = check(&text);
        if let Some(w) = c.blocked {
            return (Some(w.as_str().to_string()), changed);
        }
        if c.release != text {
            if let Some(slot) = at_mut(obj, &path) {
                *slot = Value::String(c.release);
                changed = true;
            }
        }
    }
    (None, changed)
}
