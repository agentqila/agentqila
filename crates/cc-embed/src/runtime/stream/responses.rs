//! An OpenAI Responses stream held back (C3 R4 RA22-RA27), for the embedded runtime ([`super::super::Call`]) and the
//! proxy's standalone [`crate::stream_guard::StreamGuard`] alike. The tool gate sees each event first; this observer
//! then runs, in the order of spec 5.4: holdback (secret guard) -> moderation -> restore -> rebuild of repeated text
//! -> renumbering. The host reads the usage from the provider's terminal event before it gets here.
//!
//! - **RA22** Text deltas (`output_text`, `refusal`, `reasoning_summary_text`, `reasoning_text`,
//!   `audio.transcript`) are held per part (output index, content / summary index). On each delta all of the held
//!   text is scanned before any of it is released, and only up to `cc_safety::stream_hold::release_point` (the last
//!   256 characters and any open secret prefix stay held; a hold above `MAX_HOLD_BYTES` is withheld). The release is
//!   moderated (look-ahead, look-behind), vault-restored and re-emitted as one synthesised delta of the same type that
//!   copies `item_id`, `output_index`, `content_index` / `summary_index` (never `obfuscation`). Logprobs entries are
//!   held with their text and leave only with released text below the moderation watermark.
//! - **RA23** Every emitted event carries `sequence_number` 0, 1, 2, ... in emission order.
//! - **RA24** Tool inputs (`function_call_arguments`, `custom_tool_call_input`, `mcp_call_arguments`,
//!   `code_interpreter_call_code`) are held whole per item until their `.done` (or the item's end), then scanned,
//!   moderated and restored, and emitted as one delta followed by the `.done`.
//! - **RA25** Every event that repeats text (`*.done`, `content_part.*`, `output_item.*`, the `response` of
//!   `created` / `in_progress` / `completed` / `incomplete` / `failed`) is rebuilt: a part this observer held carries
//!   exactly what it released; any other text of the event is scanned whole (as whole-reply scanning reads it) and
//!   replaced by the marker when it must not pass. The provider's copy is never forwarded; a provider text that
//!   differs from its deltas is scanned too and counted `stream_text_mismatch`.
//! - **RA26** A block emits one delta with the marker; that part's later deltas, annotations and logprobs are dropped;
//!   its done events carry the released text (ending in the marker); other parts go on.
//! - **RA27** [`OpenaiResponses::abort`] emits the marker for every open part, then a `response.incomplete`
//!   (`incomplete_details.reason: "content_filter"`) built from released state. An event of an unknown type is dropped
//!   and counted `stream_unknown_event`; its item (by `output_index`) is replaced by the RA20 notice. Lifecycle
//!   events without text pass, rebuilt from their known keys only.
use super::openai::{Guard, SECRET_MARKER};
use crate::runtime::shape::moderation_label;
use crate::runtime::{MODERATION_BEHIND, MODERATION_LOOKAHEAD, TOOL_INPUT_MODERATION_MAX};
use cc_safety::restore::StreamRestorer;
use cc_safety::stream_hold;
use cc_shape::PathPart;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// A held text kind (RA22).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Kind {
    OutputText,
    Refusal,
    Summary,
    Reasoning,
    Audio,
}

impl Kind {
    const ALL: [Kind; 5] = [Kind::OutputText, Kind::Refusal, Kind::Summary, Kind::Reasoning, Kind::Audio];

    fn stem(self) -> &'static str {
        match self {
            Kind::OutputText => "response.output_text",
            Kind::Refusal => "response.refusal",
            Kind::Summary => "response.reasoning_summary_text",
            Kind::Reasoning => "response.reasoning_text",
            Kind::Audio => "response.audio.transcript",
        }
    }

    fn of(t: &str, suffix: &str) -> Option<Kind> {
        Kind::ALL.into_iter().find(|k| t.len() == k.stem().len() + suffix.len() && t.starts_with(k.stem()) && t.ends_with(suffix))
    }

    /// The text field of the `.done` event and of the part object.
    fn field(self) -> Option<&'static str> {
        match self {
            Kind::Refusal => Some("refusal"),
            Kind::Audio => None,
            _ => Some("text"),
        }
    }

    fn index_key(self) -> &'static str {
        if self == Kind::Summary {
            "summary_index"
        } else {
            "content_index"
        }
    }

    fn part_type(self) -> &'static str {
        match self {
            Kind::OutputText => "output_text",
            Kind::Refusal => "refusal",
            Kind::Summary => "summary_text",
            Kind::Reasoning => "reasoning_text",
            Kind::Audio => "audio",
        }
    }

    /// The array of the item the part lives in.
    fn array(self) -> &'static str {
        if self == Kind::Summary {
            "summary"
        } else {
            "content"
        }
    }

    fn of_part_type(t: &str, summary: bool) -> Option<Kind> {
        match (t, summary) {
            ("output_text", false) => Some(Kind::OutputText),
            ("refusal", false) => Some(Kind::Refusal),
            ("reasoning_text", false) => Some(Kind::Reasoning),
            ("summary_text", true) => Some(Kind::Summary),
            _ => None,
        }
    }
}

/// A tool input held whole (RA24): (event stem, its text field, the item type, the item's field).
const TOOLS: [(&str, &str, &str); 4] = [
    ("response.function_call_arguments", "arguments", "function_call"),
    ("response.custom_tool_call_input", "input", "custom_tool_call"),
    ("response.mcp_call_arguments", "arguments", "mcp_call"),
    ("response.code_interpreter_call_code", "code", "code_interpreter_call"),
];

fn tool_of(t: &str, suffix: &str) -> Option<usize> {
    TOOLS.iter().position(|(s, _, _)| t.len() == s.len() + suffix.len() && t.starts_with(s) && t.ends_with(suffix))
}

/// The keys a lifecycle event keeps (RA27: it carries no text; anything else is dropped).
const LIFECYCLE_KEYS: [&str; 10] = [
    "type", "item_id", "output_index", "partial_image_index", "partial_image_b64", "size", "quality", "background",
    "output_format", "delta",
];

/// One held text part.
#[derive(Default)]
struct Part {
    kind: Option<Kind>,
    oi: Option<u64>,
    idx: Option<u64>,
    /// `item_id`, `output_index`, `content_index` / `summary_index` as the provider sent them.
    head: Map<String, Value>,
    pending: String,
    consumed: usize,
    received: usize,
    received_text: String,
    restore: Option<StreamRestorer>,
    restore_ready: bool,
    behind: String,
    logprobs: Vec<(usize, usize, Vec<Value>)>,
    redacted_upto: usize,
    lp_key: bool,
    released: String,
    released_lp: Vec<Value>,
    annotations: Vec<Value>,
    released_ann: Vec<Value>,
    blocked: bool,
    closed: bool,
}

/// One tool input held whole.
#[derive(Default)]
struct ToolIn {
    tool: usize,
    oi: Option<u64>,
    head: Map<String, Value>,
    args: String,
    received: bool,
    over: bool,
    released: Option<String>,
    closed: bool,
}

#[derive(Default, Clone)]
struct Item {
    ty: String,
    /// The last rebuilt item (for a snapshot built from released state).
    skeleton: Value,
    /// RA20 / RA27: the item is replaced by the notice of this type.
    unknown: Option<String>,
}

/// What a poisoned call still knows to end its stream (cheap to keep after every event).
#[derive(Clone, Debug, Default)]
pub(crate) struct Hint {
    seq: u64,
    open: Vec<(Kind, Map<String, Value>)>,
    response: Map<String, Value>,
}

/// The observer of one OpenAI Responses stream.
#[derive(Default)]
pub(crate) struct OpenaiResponses {
    seq: u64,
    parts: Vec<Part>,
    tools: Vec<ToolIn>,
    items: BTreeMap<u64, Item>,
    /// The latest `response` the provider sent, without its `output` (the skeleton of an abort's snapshot).
    response: Map<String, Value>,
    done: bool,
    /// `stream_text_mismatch`: provider texts that differed from their deltas.
    pub(crate) mismatch: usize,
    /// `stream_unknown_event`: events of an unknown type, dropped.
    pub(crate) unknown: usize,
    /// The first terminal event's `response.usage` (read before the rebuild).
    pub(crate) usage: Option<Value>,
    terminal: bool,
    /// Bytes of the provider's `.delta` strings (the estimate of a stream without usage, ruling R2-2).
    pub(crate) delta_bytes: usize,
}

/// A reborrow of an optional guard.
fn reb<'a>(g: &'a mut Option<&mut dyn Guard>) -> Option<&'a mut dyn Guard> {
    match g {
        Some(x) => Some(&mut **x),
        None => None,
    }
}

fn chars(s: &str) -> usize {
    s.chars().count()
}

fn char_at(s: &str, n: usize) -> usize {
    s.char_indices().nth(n).map_or(s.len(), |(i, _)| i)
}

/// The order a provider writes event keys in (others after these, sorted).
const KEY_ORDER: [&str; 22] = [
    "type", "sequence_number", "response", "item_id", "output_index", "content_index", "summary_index",
    "annotation_index", "item", "part", "delta", "text", "refusal", "arguments", "input", "code", "name", "logprobs",
    "annotation", "id", "object", "status",
];

/// Compact JSON (non-ASCII as is), event keys in [`KEY_ORDER`].
pub(crate) fn dump(v: &Value) -> String {
    let mut out = String::new();
    dump_into(v, &mut out);
    out
}

fn dump_into(v: &Value, out: &mut String) {
    match v {
        Value::Object(m) => {
            let rank = |k: &str| KEY_ORDER.iter().position(|o| *o == k).unwrap_or(KEY_ORDER.len());
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort_by(|a, b| (rank(a), a.as_str()).cmp(&(rank(b), b.as_str())));
            out.push('{');
            for (i, k) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&Value::String(k.clone()).to_string());
                out.push(':');
                dump_into(&m[k], out);
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                dump_into(x, out);
            }
            out.push(']');
        }
        _ => out.push_str(&v.to_string()),
    }
}

fn moderation_marker(c: &str) -> String {
    format!("[AgentQila: the rest of this reply was withheld by content moderation ({})]", moderation_label(c))
}

/// Every string value of `v`, by path.
fn string_values(v: &Value, out: &mut Vec<String>) {
    match v {
        Value::String(s) if !s.is_empty() => out.push(s.clone()),
        Value::Array(a) => a.iter().for_each(|x| string_values(x, out)),
        Value::Object(o) => o.values().for_each(|x| string_values(x, out)),
        _ => {}
    }
}

impl OpenaiResponses {
    /// Whether [`Self::abort`] ended the stream.
    pub(crate) fn aborted(&self) -> bool {
        self.done
    }

    fn emit(&mut self, mut o: Map<String, Value>) -> String {
        o.remove("obfuscation");
        o.insert("sequence_number".into(), json!(self.seq));
        self.seq += 1;
        dump(&Value::Object(o))
    }

    fn part_pos(&mut self, kind: Kind, oi: Option<u64>, idx: Option<u64>, head: &Map<String, Value>) -> usize {
        if let Some(p) = self.parts.iter().position(|p| p.kind == Some(kind) && p.oi == oi && p.idx == idx) {
            return p;
        }
        let mut h = Map::new();
        for k in ["item_id", "output_index", kind.index_key()] {
            if let Some(v) = head.get(k) {
                h.insert(k.into(), v.clone());
            }
        }
        self.parts.push(Part { kind: Some(kind), oi, idx, head: h, lp_key: kind == Kind::OutputText, ..Part::default() });
        self.parts.len() - 1
    }

    fn tool_pos(&mut self, tool: usize, oi: Option<u64>, head: &Map<String, Value>) -> usize {
        if let Some(p) = self.tools.iter().position(|t| t.tool == tool && t.oi == oi) {
            return p;
        }
        let mut h = Map::new();
        for k in ["item_id", "output_index"] {
            if let Some(v) = head.get(k) {
                h.insert(k.into(), v.clone());
            }
        }
        self.tools.push(ToolIn { tool, oi, head: h, ..ToolIn::default() });
        self.tools.len() - 1
    }

    /// One event (a JSON object, after the tool gate): the `data` payloads the client gets instead, in order.
    pub(crate) fn feed(&mut self, obj: &Value, g: &mut dyn Guard) -> Vec<String> {
        if self.done {
            return vec![];
        }
        if cc_shape::ra_off() {
            // the pre-track stream (RM10, `ra-off` builds only): every event goes out as it came, nothing is held
            return vec![dump(obj)];
        }
        let Some(o) = obj.as_object() else { return vec![] };
        let t = o.get("type").and_then(Value::as_str).unwrap_or("").to_string();
        let oi = o.get("output_index").and_then(Value::as_u64);
        if t.ends_with(".delta") {
            if let Some(d) = o.get("delta").and_then(Value::as_str) {
                self.delta_bytes += d.len();
            }
        }
        if let Some(kind) = Kind::of(&t, ".delta") {
            let idx = o.get(kind.index_key()).and_then(Value::as_u64);
            let pi = self.part_pos(kind, oi, idx, o);
            let text = match o.get("delta") {
                Some(Value::String(s)) => s.clone(),
                None | Some(Value::Null) => String::new(),
                Some(_) => {
                    // a delta the guard cannot read is never sent
                    let m = g.withhold_secret(true).unwrap_or_else(|| SECRET_MARKER.to_string());
                    return self.block(pi, &m);
                }
            };
            let lp = o.get("logprobs").and_then(Value::as_array).filter(|a| !a.is_empty()).cloned();
            self.push_text(pi, &text, lp, g);
            return self.release(pi, g);
        }
        if let Some(kind) = Kind::of(&t, ".done") {
            let idx = o.get(kind.index_key()).and_then(Value::as_u64);
            let pi = self.part_pos(kind, oi, idx, o);
            let mut out = self.flush_part(pi, g);
            if let Some(f) = kind.field() {
                if let Some(p) = o.get(f).and_then(Value::as_str) {
                    self.check_mismatch(pi, p, g);
                }
            }
            let mut e = self.parts[pi].head.clone();
            e.insert("type".into(), json!(t));
            if let Some(f) = kind.field() {
                e.insert(f.into(), json!(self.parts[pi].released));
            }
            if kind == Kind::OutputText {
                e.insert("logprobs".into(), Value::Array(self.parts[pi].released_lp.clone()));
            }
            out.push(self.emit(e));
            return out;
        }
        if let Some(ti) = tool_of(&t, ".delta") {
            let p = self.tool_pos(ti, oi, o);
            let tl = &mut self.tools[p];
            if tl.closed || tl.over {
                return vec![];
            }
            tl.received = true;
            match o.get("delta") {
                Some(Value::String(s)) => {
                    tl.args.push_str(s);
                    if chars(&tl.args) > TOOL_INPUT_MODERATION_MAX {
                        tl.args.clear();
                        tl.over = true;
                    }
                }
                None | Some(Value::Null) => {}
                Some(_) => tl.over = true,
            }
            return vec![];
        }
        if let Some(ti) = tool_of(&t, ".done") {
            let p = self.tool_pos(ti, oi, o);
            if !self.tools[p].received {
                // a done with no delta: its text is the provider's, taken whole
                if let Some(s) = o.get(TOOLS[ti].1).and_then(Value::as_str) {
                    self.tools[p].args = s.to_string();
                    self.tools[p].received = true;
                }
            } else if let Some(s) = o.get(TOOLS[ti].1).and_then(Value::as_str) {
                if s != self.tools[p].args && !self.tools[p].over {
                    self.mismatch += 1;
                    let _ = g.secret(s);
                }
            }
            if let Some(n) = o.get("name") {
                self.tools[p].head.insert("name".into(), n.clone());
            }
            return self.finish_tool(p, g);
        }
        match t.as_str() {
            "response.content_part.added" | "response.content_part.done" | "response.reasoning_summary_part.added"
            | "response.reasoning_summary_part.done" => self.part_event(&t, o, oi, g),
            "response.output_text.annotation.added" => {
                let idx = o.get("content_index").and_then(Value::as_u64);
                let pi = self.part_pos(Kind::OutputText, oi, idx, o);
                if !self.parts[pi].blocked && !self.parts[pi].closed {
                    if let Some(a) = o.get("annotation") {
                        self.parts[pi].annotations.push(a.clone());
                    }
                } else if self.parts[pi].closed && !self.parts[pi].blocked {
                    // after its text: scanned and sent now
                    if let Some(a) = o.get("annotation").cloned() {
                        return self.annotation_out(pi, a, g).into_iter().collect();
                    }
                }
                vec![]
            }
            "response.output_item.added" | "response.output_item.done" => self.item_event(&t, o, oi, g),
            "response.created" | "response.in_progress" | "response.queued" => {
                let mut e = Map::new();
                e.insert("type".into(), json!(t));
                if let Some(r) = o.get("response") {
                    e.insert("response".into(), self.rebuild_response(r, Some(&mut *g), false));
                }
                vec![self.emit(e)]
            }
            "response.completed" | "response.incomplete" | "response.failed" => {
                let resp = o.get("response").cloned().unwrap_or(Value::Null);
                if !self.terminal {
                    self.terminal = true;
                    self.usage = resp.get("usage").filter(|u| u.is_object()).cloned();
                }
                let mut out = self.end(g);
                let mut e = Map::new();
                e.insert("type".into(), json!(t));
                e.insert("response".into(), self.rebuild_response(&resp, Some(&mut *g), true));
                out.push(self.emit(e));
                out
            }
            "error" => {
                let mut e = Map::new();
                for k in ["type", "code", "param", "message"] {
                    if let Some(v) = o.get(k) {
                        e.insert(k.into(), v.clone());
                    }
                }
                if let Some(m) = o.get("message").and_then(Value::as_str) {
                    if let Some(mark) = g.secret(m) {
                        e.insert("message".into(), json!(mark));
                    }
                }
                vec![self.emit(e)]
            }
            _ if lifecycle(&t) => {
                let mut e = Map::new();
                for k in LIFECYCLE_KEYS {
                    if let Some(v) = o.get(k) {
                        e.insert(k.into(), v.clone());
                    }
                }
                if t != "response.audio.delta" {
                    e.remove("delta");
                }
                vec![self.emit(e)]
            }
            // an unknown event made only of content-free fields (Codex 0.167's `response.compaction.compacting`,
            // `keepalive`): forwarded as sent (renumbered); it carries no text, so it never touches its item
            _ if content_free_event(o) => {
                let mut e = o.clone();
                e.remove("sequence_number");
                vec![self.emit(e)]
            }
            _ => {
                // dropped: it may carry text the observer cannot scan (e.g. `response.metadata`). The item it names
                // is replaced by the notice, as its text may be incomplete, unless that item is opaque compaction
                // state, which no event adds text to (its `.done` copy is checked whole)
                self.unknown += 1;
                if let Some(i) = oi {
                    let it = self.items.entry(i).or_default();
                    if !cc_shape::responses::COMPACTION_ITEMS.contains(&it.ty.as_str()) {
                        let kind = if it.ty.is_empty() { "unknown".to_string() } else { it.ty.clone() };
                        it.unknown.get_or_insert(sanitise(&kind));
                    }
                }
                vec![]
            }
        }
    }

    fn part_event(&mut self, t: &str, o: &Map<String, Value>, oi: Option<u64>, g: &mut dyn Guard) -> Vec<String> {
        let summary = t.starts_with("response.reasoning_summary_part");
        let idx_key = if summary { "summary_index" } else { "content_index" };
        let idx = o.get(idx_key).and_then(Value::as_u64);
        let pty = o.get("part").and_then(|p| p.get("type")).and_then(Value::as_str).unwrap_or("");
        let Some(kind) = Kind::of_part_type(pty, summary) else {
            // a part the observer does not know: dropped, its item replaced by the notice
            self.unknown += 1;
            if let Some(i) = oi {
                self.items.entry(i).or_default().unknown.get_or_insert(sanitise(pty));
            }
            return vec![];
        };
        let pi = self.part_pos(kind, oi, idx, o);
        let mut out = Vec::new();
        if t.ends_with(".done") {
            out.extend(self.flush_part(pi, g));
            if let Some(p) = o.get("part").and_then(|p| p.get(kind.field().unwrap_or("text"))).and_then(Value::as_str) {
                self.check_mismatch(pi, p, g);
            }
        }
        let mut e = self.parts[pi].head.clone();
        e.insert("type".into(), json!(t));
        e.insert("part".into(), self.part_object(pi));
        out.push(self.emit(e));
        out
    }

    /// The part as released so far.
    fn part_object(&self, pi: usize) -> Value {
        let p = &self.parts[pi];
        let kind = p.kind.unwrap_or(Kind::OutputText);
        let mut m = Map::new();
        m.insert("type".into(), json!(kind.part_type()));
        m.insert(kind.field().unwrap_or("text").into(), json!(p.released));
        if kind == Kind::OutputText {
            m.insert("annotations".into(), Value::Array(p.released_ann.clone()));
            if !p.released_lp.is_empty() {
                m.insert("logprobs".into(), Value::Array(p.released_lp.clone()));
            }
        }
        Value::Object(m)
    }

    fn check_mismatch(&mut self, pi: usize, provider: &str, g: &mut dyn Guard) {
        if provider != self.parts[pi].received_text {
            self.mismatch += 1;
            let _ = g.secret(provider); // counted; the released text wins
        }
    }

    fn item_event(&mut self, t: &str, o: &Map<String, Value>, oi: Option<u64>, g: &mut dyn Guard) -> Vec<String> {
        let item = o.get("item").cloned().unwrap_or(Value::Null);
        let mut out = Vec::new();
        if let Some(i) = oi {
            let ty = item.get("type").and_then(Value::as_str).unwrap_or("").to_string();
            let it = self.items.entry(i).or_default();
            if it.ty.is_empty() {
                it.ty = ty;
            }
            if t.ends_with(".done") {
                out.extend(self.flush_item(i, g));
            }
        }
        // remote compaction v2: the opening copy of a compaction item may not carry its ciphertext yet; it is opaque
        // (no slot) and passes as sent, and is never recorded as an unknown item (the `.done` copy is checked)
        let opening = t == "response.output_item.added"
            && cc_shape::responses::is_compaction_skeleton(&item)
            && !oi.and_then(|i| self.items.get(&i)).is_some_and(|it| it.unknown.is_some());
        let rebuilt = if opening { item.clone() } else { self.rebuild_item(oi, &item, Some(&mut *g)) };
        if let Some(i) = oi {
            self.items.entry(i).or_default().skeleton = rebuilt.clone();
        }
        let mut e = Map::new();
        e.insert("type".into(), json!(t));
        if let Some(v) = o.get("output_index") {
            e.insert("output_index".into(), v.clone());
        }
        e.insert("item".into(), rebuilt);
        out.push(self.emit(e));
        out
    }

    fn flush_item(&mut self, oi: u64, g: &mut dyn Guard) -> Vec<String> {
        let mut out = Vec::new();
        for pi in 0..self.parts.len() {
            if self.parts[pi].oi == Some(oi) {
                out.extend(self.flush_part(pi, g));
            }
        }
        for p in 0..self.tools.len() {
            if self.tools[p].oi == Some(oi) && !self.tools[p].closed {
                out.extend(self.finish_tool(p, g));
            }
        }
        out
    }

    fn push_text(&mut self, pi: usize, t: &str, lp: Option<Vec<Value>>, g: &mut dyn Guard) {
        let p = &mut self.parts[pi];
        p.received_text.push_str(t);
        if p.blocked || p.closed {
            return;
        }
        if !p.restore_ready {
            p.restore_ready = true;
            p.restore = g.restorer(false);
        }
        p.pending.push_str(t);
        let start = p.received;
        p.received += chars(t);
        if let Some(lp) = lp {
            p.logprobs.push((start, p.received, lp));
        }
    }

    /// Everything held scanned, then up to the release point moderated, restored and sent.
    fn release(&mut self, pi: usize, g: &mut dyn Guard) -> Vec<String> {
        let p = &self.parts[pi];
        if p.blocked || p.closed || chars(&p.pending) <= stream_hold::SECRET_HOLD_CHARS {
            return vec![];
        }
        let held = p.pending.clone();
        if let Some(m) = g.secret(&held) {
            return self.block(pi, &m);
        }
        let cut = match stream_hold::release_point(&held) {
            Some(c) => c,
            None => match g.withhold_secret(false) {
                Some(m) => return self.block(pi, &m),
                None => held.len(),
            },
        };
        if cut == 0 {
            return vec![];
        }
        self.emit_text(pi, cut, false, g)
    }

    /// Release `pending[..cut]` (all of it and the restorer's tail when `last`).
    fn emit_text(&mut self, pi: usize, cut: usize, last: bool, g: &mut dyn Guard) -> Vec<String> {
        let p = &mut self.parts[pi];
        let release = p.pending[..cut].to_string();
        let rest = p.pending[cut..].to_string();
        let la = rest[..char_at(&rest, MODERATION_LOOKAHEAD)].to_string();
        let (sent, carry, blocked, redacted) = match g.moderate(&release, &la, &p.behind) {
            Some(c) => {
                let kept = &release[..release.len().saturating_sub(c.carry.len())];
                let redacted = c.release != kept;
                (c.release, c.carry, c.blocked.map(|b| b.as_str().to_string()), redacted)
            }
            None => (release.clone(), String::new(), None, false),
        };
        let p = &mut self.parts[pi];
        let kept_len = release.len().saturating_sub(carry.len());
        let behind = format!("{}{}", p.behind, &release[..kept_len]);
        let n = chars(&behind);
        p.behind = behind[char_at(&behind, n.saturating_sub(MODERATION_BEHIND))..].to_string();
        p.pending = format!("{carry}{rest}");
        p.consumed += chars(&release[..kept_len]);
        if redacted {
            p.redacted_upto = p.redacted_upto.max(p.consumed);
        }
        let mut text = match p.restore.as_mut() {
            Some(r) => r.push(&sent),
            None => sent,
        };
        let end_blocked = blocked.is_some();
        if (last || end_blocked) && p.restore.is_some() {
            let mut r = p.restore.take().expect("present");
            text += &r.finish();
            g.restored(r.stats());
        }
        let p = &mut self.parts[pi];
        let visible = p.consumed.saturating_sub(p.restore.as_ref().map_or(0, |r| chars(r.held())));
        let upto = if last && !end_blocked { usize::MAX } else { visible };
        let mut entries = Vec::new();
        while p.logprobs.first().is_some_and(|(_, e, _)| *e <= upto) {
            let (start, _, lp) = p.logprobs.remove(0);
            if start >= p.redacted_upto {
                entries.extend(lp);
            }
        }
        let mut out = Vec::new();
        if !text.is_empty() || !entries.is_empty() {
            out.push(self.delta_event(pi, &text, entries));
        }
        if let Some(c) = blocked {
            g.moderation_blocked(&c);
            out.extend(self.block(pi, &moderation_marker(&c)));
        }
        out
    }

    fn delta_event(&mut self, pi: usize, text: &str, lp: Vec<Value>) -> String {
        let p = &mut self.parts[pi];
        let kind = p.kind.unwrap_or(Kind::OutputText);
        p.released.push_str(text);
        p.released_lp.extend(lp.iter().cloned());
        let mut e = p.head.clone();
        e.insert("type".into(), json!(format!("{}.delta", kind.stem())));
        e.insert("delta".into(), json!(text));
        if p.lp_key {
            e.insert("logprobs".into(), Value::Array(lp));
        }
        self.emit(e)
    }

    /// RA26: one delta with the marker; the part's later text, annotations and logprobs are dropped.
    fn block(&mut self, pi: usize, marker: &str) -> Vec<String> {
        let p = &mut self.parts[pi];
        if p.blocked {
            return vec![];
        }
        p.blocked = true;
        p.pending.clear();
        p.logprobs.clear();
        p.annotations.clear();
        p.restore = None;
        vec![self.delta_event(pi, marker, vec![])]
    }

    /// The end of a part: all held text scanned and released, then its annotations (once).
    fn flush_part(&mut self, pi: usize, g: &mut dyn Guard) -> Vec<String> {
        if self.parts[pi].closed {
            return vec![];
        }
        let mut out = Vec::new();
        if !self.parts[pi].blocked {
            let held = self.parts[pi].pending.clone();
            if !held.is_empty() {
                if let Some(m) = g.secret(&held) {
                    out.extend(self.block(pi, &m));
                } else if stream_hold::unterminated_secret(&held) {
                    if let Some(m) = g.withhold_secret(false) {
                        out.extend(self.block(pi, &m));
                    }
                }
            }
        }
        if !self.parts[pi].blocked {
            let p = &self.parts[pi];
            if !p.pending.is_empty() || !p.logprobs.is_empty() || p.restore.is_some() {
                let cut = p.pending.len();
                out.extend(self.emit_text(pi, cut, true, g));
            }
        }
        self.parts[pi].closed = true;
        if !self.parts[pi].blocked {
            for a in std::mem::take(&mut self.parts[pi].annotations) {
                out.extend(self.annotation_out(pi, a, g));
            }
        }
        out
    }

    /// An annotation of released text: scanned (its strings), then sent renumbered; dropped when it must not pass.
    fn annotation_out(&mut self, pi: usize, a: Value, g: &mut dyn Guard) -> Option<String> {
        let mut texts = Vec::new();
        string_values(&a, &mut texts);
        for t in texts {
            if g.secret(&t).is_some() {
                return None;
            }
        }
        let n = self.parts[pi].released_ann.len();
        self.parts[pi].released_ann.push(a.clone());
        let mut e = self.parts[pi].head.clone();
        e.insert("type".into(), json!("response.output_text.annotation.added"));
        e.insert("annotation_index".into(), json!(n));
        e.insert("annotation".into(), a);
        Some(self.emit(e))
    }

    /// RA24: a tool input scanned whole, moderated, restored; one delta and the done.
    fn finish_tool(&mut self, p: usize, g: &mut dyn Guard) -> Vec<String> {
        if self.tools[p].closed {
            return vec![];
        }
        self.tools[p].closed = true;
        let text = self.tool_text(p, g);
        let (stem, field, _) = TOOLS[self.tools[p].tool];
        self.tools[p].released = Some(text.clone());
        let head = self.tools[p].head.clone();
        let mut out = Vec::new();
        if !text.is_empty() {
            let mut e = head.clone();
            e.remove("name");
            e.insert("type".into(), json!(format!("{stem}.delta")));
            e.insert("delta".into(), json!(text));
            out.push(self.emit(e));
        }
        let mut e = head;
        e.insert("type".into(), json!(format!("{stem}.done")));
        e.insert(field.into(), json!(text));
        out.push(self.emit(e));
        out
    }

    fn tool_text(&mut self, p: usize, g: &mut dyn Guard) -> String {
        let withheld = |label: &str| json!({"withheld_by_content_moderation": label}).to_string();
        let t = &mut self.tools[p];
        if t.over {
            g.withhold_secret(true);
            return withheld("secret");
        }
        let full = std::mem::take(&mut t.args);
        if full.is_empty() {
            return full;
        }
        let parsed = serde_json::from_str::<Value>(&full).ok().filter(|v| v.is_object() || v.is_array());
        let mut secret = g.secret(&full).is_some();
        if let Some(v) = &parsed {
            let mut texts = Vec::new();
            string_values(v, &mut texts);
            for s in texts {
                secret |= g.secret(&s).is_some();
            }
        }
        if secret {
            return withheld("secret");
        }
        let mut text = full.clone();
        let blocked = match parsed {
            Some(mut obj) => {
                let (w, edited) = g.moderate_input(&mut obj);
                if edited && w.is_none() {
                    text = serde_json::to_string(&obj).unwrap_or(full.clone());
                }
                w
            }
            None => g.moderate_opaque(&full),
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

    /// RA25: an item as the client may see it. A part or input this observer held carries what it released; every
    /// other text of the item is scanned whole (`g`), or blanked when there is no guard to ask (an abort).
    fn rebuild_item(&mut self, oi: Option<u64>, item: &Value, g: Option<&mut dyn Guard>) -> Value {
        if let Some(kind) = oi.and_then(|i| self.items.get(&i)).and_then(|it| it.unknown.clone()) {
            return cc_shape::reply_ops::notice_item(&kind);
        }
        let wrapped = json!({"output": [item]});
        if let Some((_, kind)) = cc_shape::responses::unknown_output_items(&wrapped).into_iter().next() {
            if let Some(i) = oi {
                self.items.entry(i).or_default().unknown = Some(kind.clone());
            }
            return cc_shape::reply_ops::notice_item(&kind);
        }
        let mut g = g;
        let mut it = item.clone();
        let ty = it.get("type").and_then(Value::as_str).unwrap_or("").to_string();
        // the places this observer holds, blanked for the scan, then written from released state
        let mut held: Vec<(Vec<PathPart>, Value)> = Vec::new();
        if oi.is_some() {
            for pi in 0..self.parts.len() {
                let p = &self.parts[pi];
                let Some(kind) = p.kind else { continue };
                if p.oi != oi || kind == Kind::Audio {
                    continue;
                }
                let fits = match kind {
                    Kind::OutputText | Kind::Refusal => ty == "message",
                    Kind::Summary | Kind::Reasoning => ty == "reasoning",
                    Kind::Audio => false,
                };
                if !fits {
                    continue;
                }
                let idx = p.idx.unwrap_or(0) as usize;
                let arr = kind.array();
                let part = self.part_object(pi);
                // RA25: a provider copy that differs from the deltas is scanned too and counted
                let field = kind.field().unwrap_or("text");
                let provider = it.get(arr).and_then(|a| a.get(idx)).and_then(|q| q.get(field)).and_then(Value::as_str);
                if let Some(t) = provider.filter(|t| *t != self.parts[pi].received_text).map(str::to_string) {
                    self.mismatch += 1;
                    if let Some(g) = reb(&mut g) {
                        let _ = g.secret(&t);
                    }
                }
                let Some(o) = it.as_object_mut() else { break };
                let a = o.entry(arr).or_insert_with(|| json!([]));
                if !a.is_array() {
                    *a = json!([]);
                }
                let list = a.as_array_mut().expect("array");
                while list.len() <= idx {
                    list.push(json!({"type": kind.part_type(), kind.field().unwrap_or("text"): ""}));
                }
                list[idx] = json!({"type": kind.part_type(), kind.field().unwrap_or("text"): ""});
                held.push((vec![PathPart::Key(arr), PathPart::Index(idx)], part));
            }
            for t in &self.tools {
                let (_, field, item_ty) = TOOLS[t.tool];
                if t.oi != oi || item_ty != ty {
                    continue;
                }
                let released = t.released.clone().unwrap_or_default();
                if let Some(o) = it.as_object_mut() {
                    o.insert(field.into(), json!(""));
                }
                held.push((vec![PathPart::Key(field)], json!(released)));
            }
        }
        // every other text of the item, scanned as whole-reply scanning reads it
        let mut wrapped = json!({"output": [it]});
        let slots = cc_shape::reply_slots(cc_shape::Family::OpenaiResponses, &wrapped);
        let texts = cc_shape::slot_texts(&wrapped, &slots);
        let mut edits = Vec::new();
        for (slot, text) in slots.iter().zip(texts) {
            let Some(text) = text.filter(|t| !t.is_empty()) else { continue };
            // RA29 (Task 13, the Task 10 ruling): fetched text in a streamed item gets the indirect-injection check too
            let fetched = matches!(slot.source, cc_shape::Source::Rag | cc_shape::Source::Mcp | cc_shape::Source::Tool | cc_shape::Source::Agent);
            let new = match reb(&mut g) {
                Some(g) => {
                    let verdict = if fetched { g.fetched(&text, slot.source.as_str()) } else { g.secret(&text) };
                    if let Some(m) = verdict {
                        Some(m)
                    } else {
                        g.moderate_opaque(&text).map(|c| {
                            g.moderation_blocked(&c);
                            moderation_marker(&c)
                        })
                    }
                }
                None => Some(String::new()),
            };
            if let Some(n) = new {
                edits.push(cc_shape::Edit { path: slot.path.clone(), inner: slot.inner.clone(), text: n });
            }
        }
        cc_shape::set_slots(&mut wrapped, &edits);
        let mut it = wrapped["output"][0].take();
        for (path, v) in held {
            if let Some(slot) = cc_shape::path::at_mut(&mut it, &path) {
                *slot = v;
            }
        }
        it
    }

    /// RA25: a `response` object rebuilt: each output item, the `output_text` convenience text, an error message.
    /// `terminal`: the final copy (`response.completed` / `.incomplete` / `.failed`); before it a compaction item
    /// may still lack its ciphertext (`is_compaction_skeleton`), passed as sent.
    fn rebuild_response(&mut self, resp: &Value, g: Option<&mut dyn Guard>, terminal: bool) -> Value {
        let Some(r) = resp.as_object() else { return resp.clone() };
        let mut r = r.clone();
        let mut skel = r.clone();
        skel.remove("output");
        skel.remove("output_text");
        self.response = skel;
        let mut g = g;
        if let Some(Value::Array(items)) = r.get("output").cloned() {
            let mut out = Vec::new();
            for (i, it) in items.iter().enumerate() {
                let opening = !terminal
                    && cc_shape::responses::is_compaction_skeleton(it)
                    && !self.items.get(&(i as u64)).is_some_and(|x| x.unknown.is_some());
                let rebuilt = if opening { it.clone() } else { self.rebuild_item(Some(i as u64), it, reb(&mut g)) };
                out.push(rebuilt);
            }
            r.insert("output".into(), Value::Array(out));
        } else if r.contains_key("output") {
            r.insert("output".into(), json!([]));
        }
        if r.contains_key("output_text") {
            r.insert("output_text".into(), json!(output_text(r.get("output"))));
        }
        if let Some(Value::Object(err)) = r.get_mut("error") {
            if let Some(m) = err.get("message").and_then(Value::as_str).map(str::to_string) {
                let hit = match reb(&mut g) {
                    Some(g) => g.secret(&m),
                    None => Some(SECRET_MARKER.to_string()),
                };
                if let Some(mark) = hit {
                    err.insert("message".into(), json!(mark));
                }
            }
        }
        // the rest of the object (outside `output`) as whole-reply scanning reads it; the echoed instructions are
        // the client's own (restore only)
        let mut probe = Value::Object(r.clone());
        probe["output"] = json!([]);
        let slots = cc_shape::reply_slots(cc_shape::Family::OpenaiResponses, &probe);
        let texts = cc_shape::slot_texts(&probe, &slots);
        let mut edits = Vec::new();
        for (slot, text) in slots.iter().zip(texts) {
            let Some(text) = text.filter(|t| !t.is_empty()) else { continue };
            if slot.mode == cc_shape::Mode::RestoreOnly {
                // the echoed instructions were scanned on the way in: vault tokens restored, as a whole reply does
                if let Some(g) = reb(&mut g) {
                    if let Some(mut r) = g.restorer(false) {
                        let out = r.push(&text) + &r.finish();
                        g.restored(r.stats());
                        if out != text {
                            edits.push(cc_shape::Edit { path: slot.path.clone(), inner: slot.inner.clone(), text: out });
                        }
                    }
                }
                continue;
            }
            let hit = match reb(&mut g) {
                Some(g) => g.secret(&text),
                None => Some(String::new()),
            };
            if let Some(n) = hit {
                edits.push(cc_shape::Edit { path: slot.path.clone(), inner: slot.inner.clone(), text: n });
            }
        }
        let mut v = Value::Object(r);
        cc_shape::set_slots(&mut v, &edits);
        v
    }

    /// The end of the stream or a terminal event: every open part and input flushed.
    pub(crate) fn end(&mut self, g: &mut dyn Guard) -> Vec<String> {
        if self.done {
            return vec![];
        }
        let mut out = Vec::new();
        for pi in 0..self.parts.len() {
            out.extend(self.flush_part(pi, g));
        }
        for p in 0..self.tools.len() {
            out.extend(self.finish_tool(p, g));
        }
        out
    }

    /// RA27: the stream ends here: the marker for every open part, then `response.incomplete` from released state.
    pub(crate) fn abort(&mut self) -> Vec<String> {
        if self.done {
            return vec![];
        }
        let mut out = Vec::new();
        for pi in 0..self.parts.len() {
            let p = &self.parts[pi];
            if !p.closed && !p.blocked {
                out.extend(self.block(pi, SECRET_MARKER));
            }
            self.parts[pi].closed = true;
        }
        let items: Vec<(u64, Value)> = self.items.iter().map(|(i, it)| (*i, it.skeleton.clone())).collect();
        let mut output = Vec::new();
        for (i, sk) in items {
            let mut sk = if sk.is_object() { sk } else { json!({"type": "message", "role": "assistant", "content": []}) };
            if let Some(o) = sk.as_object_mut() {
                o.insert("status".into(), json!("incomplete"));
            }
            output.push(self.rebuild_item(Some(i), &sk, None));
        }
        let mut r = self.response.clone();
        r.insert("object".into(), json!("response"));
        r.insert("status".into(), json!("incomplete"));
        r.insert("incomplete_details".into(), json!({"reason": "content_filter"}));
        r.insert("output".into(), Value::Array(output));
        let mut e = Map::new();
        e.insert("type".into(), json!("response.incomplete"));
        e.insert("response".into(), Value::Object(r));
        out.push(self.emit(e));
        self.done = true;
        out
    }

    /// What [`Self::abort_for`] needs if the call is poisoned after this event.
    pub(crate) fn hint(&self) -> Hint {
        let open = self
            .parts
            .iter()
            .filter(|p| !p.closed && !p.blocked)
            .map(|p| (p.kind.unwrap_or(Kind::OutputText), p.head.clone()))
            .collect();
        let mut response = Map::new();
        for k in ["id", "object", "created_at", "model"] {
            if let Some(v) = self.response.get(k) {
                response.insert(k.into(), v.clone());
            }
        }
        Hint { seq: self.seq, open, response }
    }

    /// [`Self::abort`] of a stream known only by its hint (a poisoned call): the markers and an empty
    /// `response.incomplete`.
    pub(crate) fn abort_for(h: &Hint) -> Vec<String> {
        let mut o = OpenaiResponses { seq: h.seq, response: h.response.clone(), ..OpenaiResponses::default() };
        for (kind, head) in &h.open {
            o.parts.push(Part { kind: Some(*kind), head: head.clone(), lp_key: *kind == Kind::OutputText, ..Part::default() });
        }
        o.abort()
    }
}

/// RA27: the lifecycle events that carry no text (passed rebuilt from [`LIFECYCLE_KEYS`]).
fn lifecycle(t: &str) -> bool {
    let Some(rest) = t.strip_prefix("response.") else { return false };
    if matches!(t, "response.image_generation_call.partial_image" | "response.audio.delta" | "response.audio.done") {
        return true;
    }
    let Some((head, tail)) = rest.rsplit_once('.') else { return false };
    let call = head.ends_with("_call") || head == "mcp_list_tools";
    call && matches!(tail, "in_progress" | "searching" | "completed" | "interpreting" | "generating" | "failed")
}

/// An event that cannot carry content: its `type` is a short token, and its only other fields are the stream's
/// positions (`sequence_number`, `output_index`, `content_index`, `summary_index`: integers) and `item_id` (a short
/// id token). Anything else (a text, an object, another field) is not content-free.
fn content_free_event(o: &Map<String, Value>) -> bool {
    let token = |v: &Value, max: usize| {
        v.as_str().is_some_and(|s| !s.is_empty() && s.len() <= max && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.')))
    };
    o.iter().all(|(k, v)| match k.as_str() {
        "type" => token(v, 64),
        "item_id" => token(v, 128),
        "sequence_number" | "output_index" | "content_index" | "summary_index" => v.is_u64(),
        _ => false,
    })
}

fn sanitise(s: &str) -> String {
    let t: String = s.chars().filter(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-')).take(64).collect();
    if t.is_empty() {
        "unknown".into()
    } else {
        t
    }
}

/// The SDKs' `output_text`: the `output_text` parts of the message items, in order.
fn output_text(output: Option<&Value>) -> String {
    let mut s = String::new();
    for it in output.and_then(Value::as_array).into_iter().flatten() {
        if it.get("type").and_then(Value::as_str) != Some("message") {
            continue;
        }
        for p in it.get("content").and_then(Value::as_array).into_iter().flatten() {
            if p.get("type").and_then(Value::as_str) == Some("output_text") {
                s.push_str(p.get("text").and_then(Value::as_str).unwrap_or(""));
            }
        }
    }
    s
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_safety::moderation::ReplyCheck;
    use cc_safety::restore::RestoreStats;

    /// A guard with the real secret verdict and no moderation or vault.
    struct G;

    impl Guard for G {
        fn secret(&mut self, text: &str) -> Option<String> {
            crate::runtime::reply_secret_verdict(text, false, None).0
        }
        fn withhold_secret(&mut self, _force: bool) -> Option<String> {
            Some(SECRET_MARKER.to_string())
        }
        fn moderate(&mut self, _r: &str, _l: &str, _b: &str) -> Option<ReplyCheck> {
            None
        }
        fn moderate_input(&mut self, _o: &mut Value) -> (Option<String>, bool) {
            (None, false)
        }
        fn moderate_opaque(&mut self, _t: &str) -> Option<String> {
            None
        }
        fn restorer(&mut self, _j: bool) -> Option<StreamRestorer> {
            None
        }
        fn restored(&mut self, _s: RestoreStats) {}
        fn moderation_blocked(&mut self, _c: &str) {}
    }

    const BODY: &str = "Xq7Zt3Lm9Pw2Rk5Vn8Bc4Hd6Jf1Gs0Ya7Ue3Wq";

    fn secrets() -> Vec<(String, String)> {
        let b = BODY;
        vec![
            (format!("AKIA{}", &b.to_uppercase()[..16]), format!("AKIA{}", &b.to_uppercase()[..16])),
            (format!("ghp_{}", &b[..36]), format!("ghp_{}", &b[..36])),
            (format!("sk-ant-api03-{}", &b[..30]), format!("sk-ant-api03-{}", &b[..30])),
            (format!("sk-proj-{}", &b[..32]), format!("sk-proj-{}", &b[..32])),
            (format!("password = \"{}\"", &b[..14]), b[..14].to_string()),
            (format!("postgres://admin:{}@db.internal/x", &b[..12]), format!("admin:{}", &b[..12])),
            (format!("Bearer {}", &b[..28]), b[..28].to_string()),
        ]
    }

    fn filler(n: usize) -> String {
        "lorem ipsum dolor sit amet, ".repeat(n / 28 + 1)[..n].to_string()
    }

    fn split(text: &str, cuts: &[usize]) -> Vec<String> {
        let mut cs: Vec<usize> = cuts.iter().copied().filter(|c| *c > 0 && *c < text.len() && text.is_char_boundary(*c)).collect();
        cs.sort_unstable();
        cs.dedup();
        let (mut out, mut at) = (Vec::new(), 0);
        for c in cs {
            out.push(text[at..c].to_string());
            at = c;
        }
        out.push(text[at..].to_string());
        out
    }

    /// The place a piece of text is streamed in (spec RM1).
    #[derive(Clone, Copy, Debug)]
    enum Place {
        Text,
        Refusal,
        Summary,
        Function,
        Custom,
        Code,
    }

    const PLACES: [Place; 6] = [Place::Text, Place::Refusal, Place::Summary, Place::Function, Place::Custom, Place::Code];

    fn item_of(place: Place, oi: usize, text: &str, done: bool) -> Value {
        let id = format!("it_{oi}");
        let t = if done { text } else { "" };
        match place {
            Place::Text => json!({"id": id, "type": "message", "role": "assistant", "status": "completed",
                                  "content": if done { json!([{"type": "output_text", "text": t, "annotations": []}]) } else { json!([]) }}),
            Place::Refusal => json!({"id": id, "type": "message", "role": "assistant",
                                     "content": if done { json!([{"type": "refusal", "refusal": t}]) } else { json!([]) }}),
            Place::Summary => json!({"id": id, "type": "reasoning", "summary": if done { json!([{"type": "summary_text", "text": t}]) } else { json!([]) }}),
            Place::Function => json!({"id": id, "type": "function_call", "call_id": "c1", "name": "f", "arguments": t}),
            Place::Custom => json!({"id": id, "type": "custom_tool_call", "call_id": "c2", "name": "g", "input": t}),
            Place::Code => json!({"id": id, "type": "code_interpreter_call", "container_id": "x", "code": t, "outputs": []}),
        }
    }

    /// A provider stream of `items` (place, pieces) and its terminal snapshot carrying the whole text.
    fn stream(items: &[(Place, Vec<String>)], lp: bool) -> Vec<Value> {
        let mut out = vec![json!({"type": "response.created", "sequence_number": 0,
                                  "response": {"id": "resp_1", "object": "response", "status": "in_progress", "model": "gpt-4o", "output": []}})];
        let mut done_items = Vec::new();
        for (oi, (place, pieces)) in items.iter().enumerate() {
            let id = format!("it_{oi}");
            let whole: String = pieces.concat();
            out.push(json!({"type": "response.output_item.added", "output_index": oi, "item": item_of(*place, oi, "", false)}));
            let (stem, idx_key, ptype, field) = match place {
                Place::Text => ("response.output_text", "content_index", "output_text", "text"),
                Place::Refusal => ("response.refusal", "content_index", "refusal", "refusal"),
                Place::Summary => ("response.reasoning_summary_text", "summary_index", "summary_text", "text"),
                Place::Function => ("response.function_call_arguments", "", "", "arguments"),
                Place::Custom => ("response.custom_tool_call_input", "", "", "input"),
                Place::Code => ("response.code_interpreter_call_code", "", "", "code"),
            };
            let part_ev = if matches!(place, Place::Summary) { "response.reasoning_summary_part" } else { "response.content_part" };
            if !idx_key.is_empty() {
                out.push(json!({"type": format!("{part_ev}.added"), "item_id": id, "output_index": oi, idx_key: 0,
                                "part": {"type": ptype, field: ""}}));
            }
            for p in pieces {
                let mut e = json!({"type": format!("{stem}.delta"), "item_id": id, "output_index": oi, "delta": p, "obfuscation": "zz"});
                if !idx_key.is_empty() {
                    e[idx_key] = json!(0);
                }
                if lp && matches!(place, Place::Text) {
                    e["logprobs"] = json!([{"token": p, "logprob": -0.5, "top_logprobs": []}]);
                }
                out.push(e);
            }
            let mut d = json!({"type": format!("{stem}.done"), "item_id": id, "output_index": oi, field: whole});
            if !idx_key.is_empty() {
                d[idx_key] = json!(0);
                out.push(d);
                out.push(json!({"type": format!("{part_ev}.done"), "item_id": id, "output_index": oi, idx_key: 0,
                                "part": {"type": ptype, field: whole}}));
            } else {
                out.push(d);
            }
            let it = item_of(*place, oi, &whole, true);
            out.push(json!({"type": "response.output_item.done", "output_index": oi, "item": it}));
            done_items.push(it);
        }
        out.push(json!({"type": "response.completed", "response": {"id": "resp_1", "object": "response", "status": "completed",
                        "model": "gpt-4o", "output": done_items, "usage": {"input_tokens": 3, "output_tokens": 5}}}));
        out
    }

    fn run(events: &[Value]) -> (Vec<String>, OpenaiResponses) {
        let mut o = OpenaiResponses::default();
        let mut out = Vec::new();
        for e in events {
            out.extend(o.feed(e, &mut G));
        }
        out.extend(o.end(&mut G));
        (out, o)
    }

    fn clean(out: &[String], hidden: &str, ctx: &str) {
        let whole = out.concat();
        for i in 0..hidden.len().saturating_sub(5) {
            assert!(!whole.contains(&hidden[i..i + 6]), "{ctx}: {:?} reached the client", &hidden[i..i + 6]);
        }
    }

    fn renumbered(out: &[String]) {
        for (i, f) in out.iter().enumerate() {
            let v: Value = serde_json::from_str(f).unwrap();
            assert_eq!(v["sequence_number"], json!(i), "renumbered");
            assert!(v.get("obfuscation").is_none());
        }
    }

    /// RM1 (exhaustive here, the observer alone): every secret type, every byte offset of the secret and one either
    /// side, 1 / 2 / 7 events, every place, logprobs off / on, 1 / 2 output items.
    #[test]
    fn stream_rm1_every_secret_every_offset_every_place_never_reaches_the_client() {
        let mut n = 0;
        for (secret, hidden) in secrets() {
            let text = format!("{} then {secret} and {}", filler(300), filler(300));
            let start = text.find(&secret).unwrap();
            for k in start.saturating_sub(1)..=start + secret.len() + 1 {
                let cuts: [Vec<usize>; 3] = [vec![], vec![k], vec![k.saturating_sub(40), k.saturating_sub(3), k, k + 1, k + 7, k + 50]];
                for cut in &cuts {
                    for place in PLACES {
                        for lp in [false, true] {
                            if lp && !matches!(place, Place::Text) {
                                continue;
                            }
                            for two in [false, true] {
                                let mut items = vec![(place, split(&text, cut))];
                                if two {
                                    items.push((Place::Text, split(&filler(700), &[100, 350, 351, 600])));
                                }
                                let (out, _) = run(&stream(&items, lp));
                                let ctx = format!("{place:?} k={k} pieces={} lp={lp} two={two}", items[0].1.len());
                                clean(&out, &hidden, &ctx);
                                renumbered(&out);
                                let last: Value = serde_json::from_str(out.last().unwrap()).unwrap();
                                assert_eq!(last["type"], "response.completed", "{ctx}");
                                if two {
                                    let snap = &last["response"]["output"][1]["content"][0]["text"];
                                    assert_eq!(snap, &json!(filler(700)), "{ctx}: the other item changed");
                                }
                                n += 1;
                            }
                        }
                    }
                }
            }
        }
        assert!(n > 10_000, "{n}");
    }

    fn deltas_of(out: &[String], ty: &str, oi: u64) -> String {
        out.iter()
            .map(|f| serde_json::from_str::<Value>(f).unwrap())
            .filter(|v| v["type"] == ty && v["output_index"] == json!(oi))
            .map(|v| v["delta"].as_str().unwrap_or("").to_string())
            .collect()
    }

    #[test]
    fn stream_a_benign_20kb_text_reassembles_byte_for_byte_and_the_snapshot_matches() {
        let text: String = (0..4000).map(|i| ["alpha ", "beta, ", "gamma\n", "déjà vu ", "42 "][i % 5]).collect();
        let mut cuts = Vec::new();
        let (mut at, mut step) = (0, 1);
        while at < text.len() {
            at += step;
            step = step % 37 + 3;
            cuts.push(at);
        }
        let pieces = split(&text, &cuts);
        let (out, o) = run(&stream(&[(Place::Text, pieces.clone())], true));
        assert_eq!(deltas_of(&out, "response.output_text.delta", 0), text);
        let last: Value = serde_json::from_str(out.last().unwrap()).unwrap();
        assert_eq!(last["response"]["output"][0]["content"][0]["text"], json!(text));
        let toks: Vec<String> = last["response"]["output"][0]["content"][0]["logprobs"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| e["token"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(toks, pieces, "every logprob, in order");
        assert_eq!(o.mismatch, 0);
        renumbered(&out);
    }

    #[test]
    fn stream_a_block_carries_the_marker_into_every_done_and_the_snapshot() {
        let (secret, hidden) = secrets().remove(0);
        let text = format!("{} key {secret} {}", filler(300), filler(300));
        let (out, _) = run(&stream(&[(Place::Text, split(&text, &[10, 305, 320]))], false));
        clean(&out, &hidden, "block");
        let streamed = deltas_of(&out, "response.output_text.delta", 0);
        assert!(streamed.ends_with(SECRET_MARKER));
        for f in &out {
            let v: Value = serde_json::from_str(f).unwrap();
            if v["type"] == "response.output_text.done" {
                assert_eq!(v["text"], json!(streamed));
            }
            if v["type"] == "response.completed" {
                assert_eq!(v["response"]["output"][0]["content"][0]["text"], json!(streamed));
            }
        }
    }

    #[test]
    fn stream_a_secret_only_in_the_snapshot_is_scanned_and_counted() {
        let (secret, hidden) = secrets().remove(1);
        let mut ev = stream(&[(Place::Text, vec!["hello".into()])], false);
        let n = ev.len();
        ev[n - 1]["response"]["output"][0]["content"][0]["text"] = json!(format!("hello {secret}"));
        ev[n - 1]["response"]["output"].as_array_mut().unwrap().push(json!({"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": format!("x {secret}"), "annotations": []}]}));
        let (out, o) = run(&ev);
        clean(&out, &hidden, "snapshot");
        assert_eq!(o.mismatch, 1);
        let last: Value = serde_json::from_str(out.last().unwrap()).unwrap();
        assert_eq!(last["response"]["output"][0]["content"][0]["text"], "hello");
        assert_eq!(last["response"]["output"][1]["content"][0]["text"], SECRET_MARKER);
    }

    #[test]
    fn stream_unknown_events_are_dropped_and_their_item_replaced() {
        let mut ev = stream(&[(Place::Text, vec!["hi".into()])], false);
        ev.insert(3, json!({"type": "response.new_thing.delta", "output_index": 0, "delta": "AKIA..."}));
        let (out, o) = run(&ev);
        assert_eq!(o.unknown, 1);
        assert!(!out.concat().contains("new_thing.delta"));
        let last: Value = serde_json::from_str(out.last().unwrap()).unwrap();
        assert!(last["response"]["output"][0]["content"][0]["text"].as_str().unwrap().contains("withheld: not governed"));
    }

    #[test]
    fn stream_an_abort_ends_with_markers_and_an_incomplete_snapshot() {
        let ev = stream(&[(Place::Text, split(&filler(600), &[100, 300]))], false);
        let mut o = OpenaiResponses::default();
        let mut out = Vec::new();
        for e in &ev[..5] {
            out.extend(o.feed(e, &mut G));
        }
        out.extend(o.abort());
        assert!(o.feed(&ev[5], &mut G).is_empty());
        let last: Value = serde_json::from_str(out.last().unwrap()).unwrap();
        assert_eq!(last["type"], "response.incomplete");
        assert_eq!(last["response"]["incomplete_details"]["reason"], "content_filter");
        assert!(deltas_of(&out, "response.output_text.delta", 0).ends_with(SECRET_MARKER));
        renumbered(&out);
        let h = OpenaiResponses::abort_for(&Hint { seq: 4, ..Hint::default() });
        assert_eq!(serde_json::from_str::<Value>(&h[0]).unwrap()["sequence_number"], 4);
    }

    /// G with a vault restorer of one token.
    struct V;

    impl Guard for V {
        fn secret(&mut self, t: &str) -> Option<String> {
            G.secret(t)
        }
        fn withhold_secret(&mut self, f: bool) -> Option<String> {
            G.withhold_secret(f)
        }
        fn moderate(&mut self, _r: &str, _l: &str, _b: &str) -> Option<ReplyCheck> {
            None
        }
        fn moderate_input(&mut self, _o: &mut Value) -> (Option<String>, bool) {
            (None, false)
        }
        fn moderate_opaque(&mut self, _t: &str) -> Option<String> {
            None
        }
        fn restorer(&mut self, json: bool) -> Option<StreamRestorer> {
            let m: std::collections::HashMap<String, String> = [("[EMAIL_1]".to_string(), "a@b.example".to_string())].into();
            cc_safety::restore::Restorer::new(&m, json).ok().map(|r| r.stream())
        }
        fn restored(&mut self, _s: RestoreStats) {}
        fn moderation_blocked(&mut self, _c: &str) {}
    }

    #[test]
    fn stream_the_instructions_echo_is_restored_like_a_whole_reply() {
        let mut ev = stream(&[(Place::Text, vec!["hi".into()])], false);
        let n = ev.len();
        ev[n - 1]["response"]["instructions"] = json!("mail [EMAIL_1]");
        let mut o = OpenaiResponses::default();
        let mut out = Vec::new();
        for e in &ev {
            out.extend(o.feed(e, &mut V));
        }
        let last: Value = serde_json::from_str(out.last().unwrap()).unwrap();
        assert_eq!(last["response"]["instructions"], "mail a@b.example");
    }

    #[test]
    fn stream_tool_inputs_are_held_whole_and_lifecycle_passes() {
        let mut ev = stream(&[(Place::Function, vec!["{\"a\":".into(), "1}".into()])], false);
        ev.insert(2, json!({"type": "response.web_search_call.searching", "output_index": 0, "item_id": "x", "extra": "AKIA"}));
        let (out, _) = run(&ev);
        let types: Vec<String> = out.iter().map(|f| serde_json::from_str::<Value>(f).unwrap()["type"].as_str().unwrap().to_string()).collect();
        let i = types.iter().position(|t| t == "response.function_call_arguments.delta").unwrap();
        assert_eq!(types[i + 1], "response.function_call_arguments.done");
        assert_eq!(types.iter().filter(|t| t.ends_with("arguments.delta")).count(), 1);
        assert!(!out.concat().contains("extra"));
    }
}
