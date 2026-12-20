//! Prompt-cache prediction, ported from `guard.py` (`fingerprint`, `history_digests`, `predict_cause`) and
//! `llm_usage` (`cache_ttl`, cause texts, `advice_for`).
//!
//! Fingerprints are fast 64-bit hashes that only mean something inside the process that took them: they are never
//! stored, only compared with each other. Equal inputs always give equal fingerprints.
use crate::pyfmt;
use serde_json::Value;
use std::borrow::Cow;

/// Anthropic's default cache lifetime (s).
pub const CACHE_TTL_SECONDS: i64 = 300;
/// The 1-hour cache lifetime (s).
pub const CACHE_TTL_1H_SECONDS: i64 = 3600;
/// `llm_usage.CAUSE_HISTORY_CHANGED`.
pub const CAUSE_HISTORY_CHANGED: &str = "conversation history changed: the system prompt still hit, but an earlier \
message or tool result was sent differently (rewritten by AQ, or edited/cleared by the client)";
/// `llm_usage.CAUSE_SYSTEM_CHANGED`.
pub const CAUSE_SYSTEM_CHANGED: &str =
    "system prompt or tools changed (e.g. CLAUDE.md, a skill, MCP tools or settings edited)";
/// A restored conversation's first response still missed the cache (CR17): the compile checkpoint did not
/// reproduce the prefix (an item compiled cold, or the provider evicted it).
pub const CAUSE_RESTORED_MISS: &str = "proxy restarted: the checkpoint did not restore this conversation's prefix";
/// Prefix of an expiry cause (`guard._CAUSE_EXPIRED`).
pub const CAUSE_EXPIRED: &str = "cache expired";

/// `llm_usage.RECOMMENDATIONS`, in Python's order; `{duration}` is filled in by [`advice_for`].
pub const RECOMMENDATIONS: [(&str, &str); 5] = [
    (
        "proxy restarted",
        "Restart the CC proxy between sessions, not in the middle of one: each restart forces the whole conversation \
to be cached again.",
    ),
    (
        "cache expired",
        "The cache lasts {duration}. After a longer pause the next turn re-caches everything; for long breaks, \
starting a fresh session is cheaper than resuming a long one.",
    ),
    (
        "model changed",
        "Avoid switching models mid-conversation: each model has its own cache, so the switch re-caches the full \
history.",
    ),
    (
        "system prompt or tools changed",
        "Edit CLAUDE.md, skills, MCP servers and settings between sessions; a change mid-session invalidates the \
entire cache.",
    ),
    (
        "conversation history changed",
        "An earlier message or tool result was sent differently. In long sessions the client may clear old tool \
results; use /compact or start a new session at a natural break. If it repeats without that, report it: CC may be \
rewriting history.",
    ),
];

/// `llm_usage.cache_ttl`.
pub fn cache_ttl(uses_1h: bool) -> i64 {
    if uses_1h {
        CACHE_TTL_1H_SECONDS
    } else {
        CACHE_TTL_SECONDS
    }
}

/// `llm_usage.cause_model_changed`.
pub fn cause_model_changed(prev: &str, model: &str) -> String {
    format!("model changed: {prev} → {model}, and caches are per model")
}

/// `llm_usage.cause_expired`.
pub fn cause_expired(gap_s: f64, ttl: i64) -> String {
    format!("cache expired: {} min idle (cache lasts {} min)", pyfmt::fixed(gap_s / 60.0, 0), ttl.div_euclid(60))
}

/// `llm_usage.advice_for`: the recommendation for a cause, "" if none.
pub fn advice_for(cause: &str, ttl: i64) -> String {
    for (prefix, text) in RECOMMENDATIONS {
        if cause.starts_with(prefix) {
            return text.replace("{duration}", &format!("{} minutes", ttl.div_euclid(60)));
        }
    }
    String::new()
}

/// A request's cache-relevant shape as sent upstream.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Fingerprint {
    /// Model name.
    pub model: String,
    /// Digest of the system prompt.
    pub system: u64,
    /// Digest of the tools.
    pub tools: u64,
    /// Ordered digests of the history pieces.
    pub history: Vec<u64>,
    /// Size and kind of each history piece, parallel to `history` (empty when unknown). Content-free: byte lengths
    /// and a kind tag only. Used to price a changed history from its first differing piece onward and to say which
    /// kind of piece changed.
    pub pieces: Vec<Piece>,
}

/// What kind of history piece a digest covers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PieceKind {
    /// A message whose content is a string.
    Message,
    /// A text block.
    Text,
    /// A string tool_result block.
    ToolResult,
    /// A truthy non-string text block, digested structurally.
    Json,
    /// An explicit or hand-made piece.
    Other,
}

impl PieceKind {
    /// Stable name (`message`, `text`, `tool_result`, `json`, `other`).
    pub fn as_str(self) -> &'static str {
        match self {
            PieceKind::Message => "message",
            PieceKind::Text => "text",
            PieceKind::ToolResult => "tool_result",
            PieceKind::Json => "json",
            PieceKind::Other => "other",
        }
    }
}

/// Size (bytes) and kind of one history piece.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Piece {
    /// Byte length of the piece.
    pub bytes: u32,
    /// Its kind.
    pub kind: PieceKind,
}

fn len32(n: usize) -> u32 {
    u32::try_from(n).unwrap_or(u32::MAX)
}

const K: u64 = 0x517c_c1b7_2722_0a95;

/// A fast word-at-a-time hasher (FxHash-style rounds, murmur3 finalizer). Not keyed: fingerprints never leave the
/// process and are not exposed to untrusted comparison.
#[derive(Clone, Copy)]
pub(crate) struct H(u64);

impl H {
    pub(crate) fn new(tag: u64) -> H {
        H(tag.wrapping_mul(K) ^ 0x9e37_79b9_7f4a_7c15)
    }
    #[inline]
    pub(crate) fn word(&mut self, w: u64) {
        self.0 = (self.0.rotate_left(5) ^ w).wrapping_mul(K);
    }
    pub(crate) fn bytes(&mut self, b: &[u8]) {
        // Four independent lanes over 32-byte blocks (no serial multiply chain), folded into the state.
        let (blocks, tail) = b.as_chunks::<32>();
        if !blocks.is_empty() {
            let mut lanes = [self.0 ^ 1, self.0 ^ 2, self.0 ^ 3, self.0 ^ 4];
            for blk in blocks {
                let (words, _) = blk.as_chunks::<8>();
                for (lane, w) in lanes.iter_mut().zip(words) {
                    *lane = (lane.rotate_left(5) ^ u64::from_le_bytes(*w)).wrapping_mul(K);
                }
            }
            for lane in lanes {
                self.word(lane);
            }
        }
        let (words, rest) = tail.as_chunks::<8>();
        for w in words {
            self.word(u64::from_le_bytes(*w));
        }
        if !rest.is_empty() {
            let mut buf = [0u8; 8];
            buf[..rest.len()].copy_from_slice(rest);
            self.word(u64::from_le_bytes(buf));
        }
        self.word(b.len() as u64);
    }
    pub(crate) fn finish(self) -> u64 {
        let mut h = self.0;
        h ^= h >> 33;
        h = h.wrapping_mul(0xff51_afd7_ed55_8ccd);
        h ^= h >> 33;
        h = h.wrapping_mul(0xc4ce_b9fe_1a85_ec53);
        h ^ (h >> 33)
    }
    fn view<J: JsonView>(&mut self, v: &J) {
        match v.kind() {
            Kind::Null => self.word(1),
            Kind::Bool(b) => self.word(2 + u64::from(b)),
            Kind::Number(t) => {
                self.word(4);
                self.bytes(t.as_bytes());
            }
            Kind::Str(s) => {
                self.word(5);
                self.bytes(s.as_bytes());
            }
            Kind::Array(n) => {
                self.word(6);
                self.word(n as u64);
                v.each_item(&mut |x| self.view(x));
            }
            Kind::Object(n) => {
                self.word(7);
                self.word(n as u64);
                v.each_entry(&mut |k, x| {
                    self.bytes(k.as_bytes());
                    self.view(x);
                });
            }
        }
    }
}

/// A key the engine reads from a request body (a closed set, so hosts can intern them).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Key {
    /// `model`
    Model,
    /// `system`
    System,
    /// `tools`
    Tools,
    /// `messages`
    Messages,
    /// `content`
    Content,
    /// `type`
    Type,
    /// `text`
    Text,
    /// `max_tokens`
    MaxTokens,
    /// `role`
    Role,
    /// `thinking`
    Thinking,
    /// `output_config`
    OutputConfig,
    /// `effort`
    Effort,
    /// `budget_tokens`
    BudgetTokens,
    /// `id`
    Id,
    /// `name`
    Name,
    /// `input`
    Input,
    /// `command`
    Command,
    /// `tool_use_id`
    ToolUseId,
    /// `is_error`
    IsError,
    /// `max_completion_tokens` (OpenAI chat)
    MaxCompletionTokens,
    /// `max_output_tokens` (OpenAI Responses)
    MaxOutputTokens,
}

impl Key {
    /// Every key.
    pub const ALL: [Key; 21] = [
        Key::Model,
        Key::System,
        Key::Tools,
        Key::Messages,
        Key::Content,
        Key::Type,
        Key::Text,
        Key::MaxTokens,
        Key::Role,
        Key::Thinking,
        Key::OutputConfig,
        Key::Effort,
        Key::BudgetTokens,
        Key::Id,
        Key::Name,
        Key::Input,
        Key::Command,
        Key::ToolUseId,
        Key::IsError,
        Key::MaxCompletionTokens,
        Key::MaxOutputTokens,
    ];
    /// The key with this text.
    pub fn from_name(name: &str) -> Option<Key> {
        Key::ALL.into_iter().find(|k| k.as_str() == name)
    }
    /// The key's text.
    pub fn as_str(self) -> &'static str {
        match self {
            Key::Model => "model",
            Key::System => "system",
            Key::Tools => "tools",
            Key::Messages => "messages",
            Key::Content => "content",
            Key::Type => "type",
            Key::Text => "text",
            Key::MaxTokens => "max_tokens",
            Key::Role => "role",
            Key::Thinking => "thinking",
            Key::OutputConfig => "output_config",
            Key::Effort => "effort",
            Key::BudgetTokens => "budget_tokens",
            Key::Id => "id",
            Key::Name => "name",
            Key::Input => "input",
            Key::Command => "command",
            Key::ToolUseId => "tool_use_id",
            Key::IsError => "is_error",
            Key::MaxCompletionTokens => "max_completion_tokens",
            Key::MaxOutputTokens => "max_output_tokens",
        }
    }
}

/// What one JSON-like node is.
#[derive(Debug, Clone, PartialEq)]
pub enum Kind<'a> {
    /// null / None
    Null,
    /// A boolean.
    Bool(bool),
    /// A number, as its canonical text (ints and floats stay apart: `1` vs `1.0`).
    Number(Cow<'a, str>),
    /// A string (a host reports anything it cannot map as its display text).
    Str(Cow<'a, str>),
    /// An array of this many items.
    Array(usize),
    /// An object of this many entries.
    Object(usize),
}

/// Read access to a JSON-like request body, so a host can hand the engine its own objects (e.g. Python dicts)
/// without converting them to [`Value`] first. Object entries are visited in the host's order: key order is part of
/// what is sent, so it is part of the fingerprint.
pub trait JsonView: Sized {
    /// What this node is.
    fn kind(&self) -> Kind<'_>;
    /// The node as a number (never a boolean).
    fn as_f64(&self) -> Option<f64>;
    /// An object member.
    fn field(&self, key: Key) -> Option<Self>;
    /// Visits array items in order.
    fn each_item(&self, f: &mut dyn FnMut(&Self));
    /// The array item at `index` (`None` when this is not an array or the index is out of range).
    fn item(&self, index: usize) -> Option<Self>;
    /// Visits object entries in order.
    fn each_entry(&self, f: &mut dyn FnMut(&str, &Self));
    /// Display text of a non-string node (a non-string `model`).
    fn display(&self) -> String;
}

impl<'a> JsonView for &'a Value {
    fn kind(&self) -> Kind<'_> {
        match self {
            Value::Null => Kind::Null,
            Value::Bool(b) => Kind::Bool(*b),
            Value::Number(n) => Kind::Number(Cow::Owned(n.to_string())),
            Value::String(s) => Kind::Str(Cow::Borrowed(s)),
            Value::Array(a) => Kind::Array(a.len()),
            Value::Object(o) => Kind::Object(o.len()),
        }
    }
    fn as_f64(&self) -> Option<f64> {
        Value::as_f64(self)
    }
    fn field(&self, key: Key) -> Option<Self> {
        let v: &'a Value = self;
        v.get(key.as_str())
    }
    fn each_item(&self, f: &mut dyn FnMut(&Self)) {
        if let Value::Array(a) = self {
            for x in a {
                f(&x);
            }
        }
    }
    fn item(&self, index: usize) -> Option<Self> {
        let v: &'a Value = self;
        v.as_array().and_then(|a| a.get(index))
    }
    fn each_entry(&self, f: &mut dyn FnMut(&str, &Self)) {
        if let Value::Object(o) = self {
            for (k, x) in o {
                f(k, &x);
            }
        }
    }
    fn display(&self) -> String {
        self.to_string()
    }
}

/// Python truthiness of a node.
pub fn truthy<J: JsonView>(v: &J) -> bool {
    match v.kind() {
        Kind::Null => false,
        Kind::Bool(b) => b,
        Kind::Number(_) => v.as_f64() != Some(0.0),
        Kind::Str(s) => !s.is_empty(),
        Kind::Array(n) | Kind::Object(n) => n > 0,
    }
}

const TAG_SYSTEM_TEXT: u64 = 11;
const TAG_JSON: u64 = 12;
const TAG_TOOLS_TEXT: u64 = 13;
const TAG_MSG: u64 = 21;
const TAG_BLOCK: u64 = 22;
const TAG_PIECE: u64 = 23;
const TAG_BLOCK_JSON: u64 = 24;
const TAG_RAW: u64 = 31;

fn text_digest(tag: u64, s: &str) -> u64 {
    let mut h = H::new(tag);
    h.bytes(s.as_bytes());
    h.finish()
}

fn json_digest<J: JsonView>(v: &J) -> u64 {
    let mut h = H::new(TAG_JSON);
    h.view(v);
    h.finish()
}

fn empty_json_array_digest() -> u64 {
    let mut h = H::new(TAG_JSON);
    h.word(6);
    h.word(0);
    h.finish()
}

/// `guard.history_digests`: per-piece digests of a request body's history, in order — non-empty string message
/// content, text blocks and string tool_result content, each keyed by its (message, block) index.
pub fn history_digests(body: &Value) -> Vec<u64> {
    history_digests_of(&body)
}

/// [`history_digests`] over any [`JsonView`]. A text block whose `text` is truthy but not a string is digested
/// structurally.
pub fn history_digests_of<J: JsonView>(body: &J) -> Vec<u64> {
    history_pieces_of(body).0
}

/// [`history_digests_of`] with each piece's size and kind ([`Fingerprint::pieces`]).
pub fn history_pieces_of<J: JsonView>(body: &J) -> (Vec<u64>, Vec<Piece>) {
    let (a, b, _) = history_pieces_pos_of(body);
    (a, b)
}

/// [`history_pieces_of`] plus each piece's (message index, block index; `None` for a string message content).
pub fn history_pieces_pos_of<J: JsonView>(body: &J) -> (Vec<u64>, Vec<Piece>, Vec<(u64, Option<u64>)>) {
    let mut out = Vec::new();
    let mut meta = Vec::new();
    let mut pos: Vec<(u64, Option<u64>)> = Vec::new();
    let Some(msgs) = body.field(Key::Messages) else { return (out, meta, pos) };
    if !matches!(msgs.kind(), Kind::Array(_)) {
        return (out, meta, pos);
    }
    let mut i: u64 = 0;
    msgs.each_item(&mut |msg| {
        let mi = i;
        i += 1;
        if !matches!(msg.kind(), Kind::Object(_)) {
            return;
        }
        let Some(content) = msg.field(Key::Content) else { return };
        match content.kind() {
            Kind::Str(c) => {
                if !c.is_empty() {
                    let mut h = H::new(TAG_MSG);
                    h.word(mi);
                    h.bytes(c.as_bytes());
                    out.push(h.finish());
                    meta.push(Piece { bytes: len32(c.len()), kind: PieceKind::Message });
                    pos.push((mi, None));
                }
            }
            Kind::Array(_) => {
                let mut j: u64 = 0;
                content.each_item(&mut |b| {
                    let bj = j;
                    j += 1;
                    if !matches!(b.kind(), Kind::Object(_)) {
                        return;
                    }
                    let Some(t) = b.field(Key::Type) else { return };
                    let (is_text, is_result) = match t.kind() {
                        Kind::Str(t) => (t == "text", t == "tool_result"),
                        _ => (false, false),
                    };
                    let piece = if is_text {
                        b.field(Key::Text)
                    } else if is_result {
                        b.field(Key::Content).filter(|x| matches!(x.kind(), Kind::Str(_)))
                    } else {
                        None
                    };
                    let Some(x) = piece else { return };
                    if let Kind::Str(s) = x.kind() {
                        if !s.is_empty() {
                            let mut h = H::new(TAG_BLOCK);
                            h.word(mi);
                            h.word(bj);
                            h.bytes(s.as_bytes());
                            out.push(h.finish());
                            let kind = if is_text { PieceKind::Text } else { PieceKind::ToolResult };
                            meta.push(Piece { bytes: len32(s.len()), kind });
                            pos.push((mi, Some(bj)));
                        }
                        return;
                    }
                    if truthy(&x) {
                        let mut h = H::new(TAG_BLOCK_JSON);
                        h.word(mi);
                        h.word(bj);
                        h.view(&x);
                        out.push(h.finish());
                        meta.push(Piece { bytes: len32(x.display().len()), kind: PieceKind::Json });
                        pos.push((mi, Some(bj)));
                    }
                });
            }
            _ => {}
        }
    });
    (out, meta, pos)
}

/// A fingerprint's model, system and tools digests, with no history.
pub fn fingerprint_head<J: JsonView>(body: &J) -> Fingerprint {
    let model = match body.field(Key::Model) {
        Some(v) => match v.kind() {
            Kind::Str(s) => s.into_owned(),
            _ if truthy(&v) => v.display(),
            _ => String::new(),
        },
        None => String::new(),
    };
    let system = match body.field(Key::System) {
        Some(v) => match v.kind() {
            Kind::Str(s) => text_digest(TAG_SYSTEM_TEXT, &s),
            _ if truthy(&v) => json_digest(&v),
            _ => text_digest(TAG_SYSTEM_TEXT, ""),
        },
        None => text_digest(TAG_SYSTEM_TEXT, ""),
    };
    let tools = match body.field(Key::Tools) {
        Some(v) if truthy(&v) => json_digest(&v),
        _ => empty_json_array_digest(),
    };
    Fingerprint { model, system, tools, history: Vec::new(), pieces: Vec::new() }
}

/// `guard.fingerprint(data)`: model, system, tools and history digests of a request body as sent upstream.
pub fn fingerprint_of(body: &Value) -> Fingerprint {
    fingerprint_of_view(&body)
}

/// [`fingerprint_of`] over any [`JsonView`].
pub fn fingerprint_of_view<J: JsonView>(body: &J) -> Fingerprint {
    let mut fp = fingerprint_head(body);
    (fp.history, fp.pieces) = history_pieces_of(body);
    fp
}

/// Digests of explicit (position, text) history pieces (tests, replays), as [`fingerprint_of_pieces`] takes them.
pub fn piece_digests<P: AsRef<str>, T: AsRef<str>>(pieces: &[(P, T)]) -> Vec<u64> {
    pieces
        .iter()
        .map(|(pos, text)| {
            let mut h = H::new(TAG_PIECE);
            h.bytes(pos.as_ref().as_bytes());
            h.bytes(text.as_ref().as_bytes());
            h.finish()
        })
        .collect()
}

/// `guard.fingerprint(data, pieces=...)` for explicit pieces (tests, replays): the system text, the tools as text
/// and (position, text) history pieces. Its history digests never equal [`fingerprint_of`]'s, so only fingerprints
/// taken the same way are compared (as in Python).
pub fn fingerprint_of_pieces(model: &str, system: &str, tools: &str, pieces: &[(i64, String)]) -> Fingerprint {
    let pieces: Vec<(String, &str)> = pieces.iter().map(|(p, t)| (p.to_string(), t.as_str())).collect();
    Fingerprint {
        model: model.to_string(),
        system: text_digest(TAG_SYSTEM_TEXT, system),
        tools: text_digest(TAG_TOOLS_TEXT, tools),
        history: piece_digests(&pieces),
        pieces: pieces.iter().map(|(_, t)| Piece { bytes: len32(t.len()), kind: PieceKind::Other }).collect(),
    }
}

/// A fingerprint from raw parts, each digested as bytes (host tests and replays that build fingerprints by hand).
pub fn fingerprint_from_parts(model: &str, system: &[u8], tools: &[u8], history: &[&[u8]]) -> Fingerprint {
    let raw = |tag: u64, b: &[u8]| {
        let mut h = H::new(TAG_RAW);
        h.word(tag);
        h.bytes(b);
        h.finish()
    };
    Fingerprint {
        model: model.to_string(),
        system: raw(1, system),
        tools: raw(2, tools),
        history: history.iter().map(|b| raw(3, b)).collect(),
        pieces: history.iter().map(|b| Piece { bytes: len32(b.len()), kind: PieceKind::Other }).collect(),
    }
}

/// Where a changed history first differs from the previous request's (content-free diagnostics).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Divergence {
    /// Index of the first previous piece that is missing or sent differently.
    pub index: usize,
    /// Its kind (this request's piece at that index, else the previous one's).
    pub kind: PieceKind,
    /// Piece count of the previous request.
    pub prev_pieces: usize,
    /// Piece count of this request.
    pub cur_pieces: usize,
}

/// A predicted miss: its cause, the share of the previous cached prefix written again, and where the history first
/// differs (a changed history only).
#[derive(Debug, Clone, PartialEq)]
pub struct Prediction {
    /// The cause text.
    pub cause: String,
    /// Share (0..=1] of the previous cached prefix written again: 1 for a model, system or tools change and for
    /// expiry; for a changed history, the previous history from its first differing piece onward (by bytes when the
    /// pieces' sizes are known, else by piece count): the provider still reads the matching prefix before it.
    pub share: f64,
    /// Where the history first differs.
    pub divergence: Option<Divergence>,
}

/// Index of the first piece of `prev`'s history that `fp` does not repeat at the same place, or `None` when `fp`'s
/// history starts with all of it.
pub fn first_divergence(prev: &Fingerprint, fp: &Fingerprint) -> Option<usize> {
    (0..prev.history.len()).find(|&i| fp.history.get(i) != Some(&prev.history[i]))
}

/// Share of `prev`'s history from piece `index` onward: by bytes when its piece sizes are known (and not all zero),
/// else by piece count.
pub fn tail_share(prev: &Fingerprint, index: usize) -> f64 {
    let n = prev.history.len();
    if index >= n {
        return 0.0;
    }
    if prev.pieces.len() == n {
        let total: u64 = prev.pieces.iter().map(|p| u64::from(p.bytes)).sum();
        if total > 0 {
            let tail: u64 = prev.pieces[index..].iter().map(|p| u64::from(p.bytes)).sum();
            return tail as f64 / total as f64;
        }
    }
    (n - index) as f64 / n as f64
}

/// The cache prediction of `fp` against the conversation's previous request: `None` (predicted hit, or no previous
/// request) or the predicted miss, priced like the provider's cache (see [`Prediction::share`]).
pub fn predict(prev: Option<&Fingerprint>, prev_at: f64, uses_1h: bool, fp: &Fingerprint, now: f64) -> Option<Prediction> {
    let prev = prev?;
    let full = |cause: String| Some(Prediction { cause, share: 1.0, divergence: None });
    if fp.model != prev.model {
        return full(cause_model_changed(&prev.model, &fp.model));
    }
    let ttl = cache_ttl(uses_1h);
    let gap = now - prev_at;
    if gap > ttl as f64 {
        return full(cause_expired(gap, ttl));
    }
    if fp.system != prev.system || fp.tools != prev.tools {
        return full(CAUSE_SYSTEM_CHANGED.to_string());
    }
    let index = first_divergence(prev, fp)?;
    let kind_in = |f: &Fingerprint| f.pieces.get(index).filter(|_| f.pieces.len() == f.history.len()).map(|p| p.kind);
    let kind = kind_in(fp).or_else(|| kind_in(prev)).unwrap_or(PieceKind::Other);
    Some(Prediction {
        cause: CAUSE_HISTORY_CHANGED.to_string(),
        share: tail_share(prev, index),
        divergence: Some(Divergence { index, kind, prev_pieces: prev.history.len(), cur_pieces: fp.history.len() }),
    })
}

/// `guard.predict_cause`: why this request will miss what the conversation's previous request cached, or `None`
/// (predicted hit, or no previous request).
pub fn predict_cause(prev: Option<&Fingerprint>, prev_at: f64, uses_1h: bool, fp: &Fingerprint, now: f64) -> Option<String> {
    predict(prev, prev_at, uses_1h, fp, now).map(|p| p.cause)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn body_fingerprint_is_stable_and_sensitive() {
        let body = json!({"model": "m", "system": "s", "tools": [{"name": "t"}],
            "messages": [{"role": "user", "content": "hi"},
                         {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "tool_result", "content": "r"},
                                                      {"type": "image"}]}]});
        let a = fingerprint_of(&body);
        assert_eq!(a, fingerprint_of(&body.clone()));
        assert_eq!(a.history.len(), 3);
        let mut b = body.clone();
        b["messages"][1]["content"][0]["text"] = json!("b");
        assert_ne!(fingerprint_of(&b).history, a.history);
        let mut c = body.clone();
        c["tools"] = json!([{"name": "u"}]);
        assert_ne!(fingerprint_of(&c).tools, a.tools);
        let mut d = body;
        d["system"] = json!([{"type": "text", "text": "s"}]);
        assert_ne!(fingerprint_of(&d).system, a.system);
    }

    #[test]
    fn view_path_matches_rules_of_the_python_guard() {
        // non-string truthy text blocks count (digested structurally); empty and falsy ones don't
        let body = json!({"messages": [{"role": "user", "content": [
            {"type": "text", "text": ["x"]}, {"type": "text", "text": ""}, {"type": "text", "text": 0},
            {"type": "tool_result", "content": [{"type": "text", "text": "list content: not a piece"}]}]},
            "not a message", {"role": "user"}]});
        assert_eq!(history_digests(&body).len(), 1);
        // tools: falsy tools hash like an empty list; a non-string falsy model is ""
        assert_eq!(fingerprint_of(&json!({"tools": null})).tools, fingerprint_of(&json!({"tools": []})).tools);
        assert_eq!(fingerprint_of(&json!({"model": 0})).model, "");
        assert_eq!(fingerprint_of(&json!({"model": 5})).model, "5");
        // the head has no history; explicit pieces equal fingerprint_of_pieces' digests
        assert!(fingerprint_head(&&body).history.is_empty());
        let fp = fingerprint_of_pieces("m", "s", "t", &[(0, "a".into()), (1, "b".into())]);
        assert_eq!(fp.history, piece_digests(&[("0", "a"), ("1", "b")]));
    }

    #[test]
    fn hand_made_fingerprints_compare_by_prefix() {
        let a = fingerprint_from_parts("m", b"s", b"t", &[b"1", b"2"]);
        let longer = fingerprint_from_parts("m", b"s", b"t", &[b"1", b"2", b"3"]);
        assert_eq!(predict_cause(Some(&a), 0.0, false, &longer, 1.0), None);
        let edited = fingerprint_from_parts("m", b"s", b"t", &[b"1", b"X", b"3"]);
        assert_eq!(predict_cause(Some(&a), 0.0, false, &edited, 1.0).as_deref(), Some(CAUSE_HISTORY_CHANGED));
        let sys = fingerprint_from_parts("m", b"x", b"t", &[b"1", b"2"]);
        assert_eq!(predict_cause(Some(&a), 0.0, false, &sys, 1.0).as_deref(), Some(CAUSE_SYSTEM_CHANGED));
    }

    fn parts(h: &[&str]) -> Fingerprint {
        let b: Vec<&[u8]> = h.iter().map(|x| x.as_bytes()).collect();
        fingerprint_from_parts("m", b"s", b"t", &b)
    }

    fn close(a: f64, b: f64) -> bool {
        (a - b).abs() < 1e-9
    }

    #[test]
    fn a_changed_history_is_priced_from_its_first_differing_piece() {
        // four previous pieces of 10, 10, 10 and 70 bytes
        let tail = "x".repeat(70);
        let prev = parts(&["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc", &tail]);
        let at = |cur: &Fingerprint| predict(Some(&prev), 0.0, false, cur, 1.0);
        // the first piece changed: the whole history is written again
        let p = at(&parts(&["AAAAAAAAAA", "bbbbbbbbbb", "cccccccccc", &tail, "new"])).unwrap();
        assert_eq!(p.cause, CAUSE_HISTORY_CHANGED);
        assert!(close(p.share, 1.0));
        let d = p.divergence.unwrap();
        assert_eq!((d.index, d.kind, d.prev_pieces, d.cur_pieces), (0, PieceKind::Other, 4, 5));
        // a middle piece: from it onward (10 + 70 of 100 bytes)
        let p = at(&parts(&["aaaaaaaaaa", "bbbbbbbbbb", "CCCCCCCCCC", &tail, "new"])).unwrap();
        assert!(close(p.share, 0.8));
        assert_eq!(p.divergence.unwrap().index, 2);
        // only the last piece of a long history: small
        let mut long: Vec<String> = (0..99).map(|i| format!("piece{i:05}")).collect();
        long.push("last-piece".into());
        let prev_l = parts(&long.iter().map(String::as_str).collect::<Vec<_>>());
        long[99] = "LAST-PIECE".into();
        long.push("new".into());
        let cur_l = parts(&long.iter().map(String::as_str).collect::<Vec<_>>());
        let p = predict(Some(&prev_l), 0.0, false, &cur_l, 1.0).unwrap();
        assert!(close(p.share, 0.01), "{}", p.share);
        assert_eq!(p.divergence.unwrap().index, 99);
        // identical history, and identical then extended: a hit
        assert_eq!(at(&prev.clone()), None);
        assert_eq!(at(&parts(&["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc", &tail, "new"])), None);
        // a shorter history: from where it ends
        let p = at(&parts(&["aaaaaaaaaa", "bbbbbbbbbb"])).unwrap();
        assert!(close(p.share, 0.8));
        let d = p.divergence.unwrap();
        assert_eq!((d.index, d.prev_pieces, d.cur_pieces), (2, 4, 2));
        // model, system or tools changed, or expired: the whole prefix, no divergence
        for cur in [
            fingerprint_from_parts("n", b"s", b"t", &[b"aaaaaaaaaa"]),
            fingerprint_from_parts("m", b"S", b"t", &[]),
            fingerprint_from_parts("m", b"s", b"T", &[]),
        ] {
            let p = at(&cur).unwrap();
            assert!(close(p.share, 1.0) && p.divergence.is_none(), "{}", p.cause);
        }
        let p = predict(Some(&prev), 0.0, false, &prev.clone(), 1000.0).unwrap();
        assert!(p.cause.starts_with(CAUSE_EXPIRED) && close(p.share, 1.0));
    }

    #[test]
    fn body_pieces_carry_kind_and_size_and_price_by_count_without_sizes() {
        let body = json!({"messages": [{"role": "user", "content": "hello"},
            {"role": "user", "content": [{"type": "text", "text": "abc"}, {"type": "tool_result", "content": "result"}]}]});
        let fp = fingerprint_of(&body);
        let k: Vec<(u32, PieceKind)> = fp.pieces.iter().map(|p| (p.bytes, p.kind)).collect();
        assert_eq!(k, vec![(5, PieceKind::Message), (3, PieceKind::Text), (6, PieceKind::ToolResult)]);
        let mut changed = body.clone();
        changed["messages"][1]["content"][1]["content"] = json!("RESULT");
        let p = predict(Some(&fp), 0.0, false, &fingerprint_of(&changed), 1.0).unwrap();
        assert_eq!(p.divergence.unwrap().kind, PieceKind::ToolResult);
        assert!(close(p.share, 6.0 / 14.0));
        let mut bare = fp.clone();
        bare.pieces.clear();
        assert!(close(tail_share(&bare, 2), 1.0 / 3.0));
    }

    #[test]
    fn advice_fills_the_duration() {
        assert!(advice_for("cache expired: 6 min idle (cache lasts 5 min)", 300).starts_with("The cache lasts 5 minutes."));
        assert_eq!(advice_for("unknown", 300), "");
    }
}
