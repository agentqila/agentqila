//! Stale-result truncation (`CC_STALE_TRUNCATE`): replaces OLD, large `tool_result` blocks and OLD Write/Edit
//! `tool_use` inputs of an Anthropic messages body with a short deterministic marker, but only where that costs
//! nothing: when the provider cache is already cold (or the history is being rewritten from some point on anyway).
//!
//! A cut at position p makes the provider write everything after p again at 1.25x instead of reading it at 0.1x, so
//! a warm cache is never touched by a new cut. Because the client resends the full originals every turn, a block cut
//! once must be cut identically on every later request or the prefix would revert and miss again: the [`Ledger`]
//! remembers the cut ids per conversation and [`run`] replays them.
//!
//! This module decides everything (what, when, whether it pays, whether it is risky); hosts apply the returned
//! [`Op`]s to their request object ([`apply_ops`] does it for a [`Value`]) and map the outcome to a response.
use crate::cache::history_pieces_pos_of;
use serde::Serialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet, VecDeque};

/// Marker prefix; a block starting with it is never cut again (idempotence).
pub const MARKER_PREFIX: &str = "[cc:truncated v1 ";
/// Stable error code of a blocked request (risk mode `block`).
pub const BLOCK_CODE: &str = "stale_truncate_risk";
/// Tool names whose `tool_use` input is cut (large string fields only).
pub const WRITE_TOOLS: [&str; 6] = ["Write", "Edit", "MultiEdit", "NotebookEdit", "create_file", "str_replace"];

/// Step mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    /// Does nothing.
    Off,
    /// Computes and reports what would be cut; never changes the request.
    Shadow,
    /// Cuts.
    On,
}

impl Mode {
    /// `off` / `shadow` / `on` (anything else is off).
    pub fn parse(s: &str) -> Mode {
        match s.trim().to_ascii_lowercase().as_str() {
            "shadow" => Mode::Shadow,
            "on" => Mode::On,
            _ => Mode::Off,
        }
    }
    /// The word.
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Off => "off",
            Mode::Shadow => "shadow",
            Mode::On => "on",
        }
    }
}

/// What a risk does to the request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OnRisk {
    /// Record the reason, forward unchanged (fail open).
    Warn,
    /// Refuse the request with [`BLOCK_CODE`].
    Block,
}

impl OnRisk {
    /// `warn` / `block` (anything else is warn).
    pub fn parse(s: &str) -> OnRisk {
        if s.trim().eq_ignore_ascii_case("block") {
            OnRisk::Block
        } else {
            OnRisk::Warn
        }
    }
}

/// Tunables.
#[derive(Debug, Clone, PartialEq)]
pub struct Config {
    /// Blocks at or under this many bytes are never cut.
    pub threshold_bytes: usize,
    /// Bytes kept from the start and from the end of a cut text.
    pub keep_bytes: usize,
    /// Messages from the K-th last assistant message on are recent (never cut).
    pub recent_turns: usize,
    /// The gate needs at least this many tokens saved.
    pub min_saved_tokens: i64,
    /// Turns the cache is expected to be reused for (break-even horizon).
    pub horizon_turns: i64,
    /// Per-request cap (USD) on the worst-case extra cost of the cache rewrite; `<= 0` = no cap.
    pub max_extra_usd: f64,
}

impl Default for Config {
    fn default() -> Config {
        Config { threshold_bytes: 2048, keep_bytes: 200, recent_turns: 4, min_saved_tokens: 500, horizon_turns: 10, max_extra_usd: 0.05 }
    }
}

/// The cache state of one request, from the cache-miss guard (`CacheGuard::stale_signal`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Signal {
    /// `cold` (predicted miss), `warm` (hit, restored, or first request since start: assumed warm) or `unknown`.
    pub state: String,
    /// Why (the predicted-miss cause, or `hit` / `restored` / `first_request` / `no_fingerprint`).
    pub cause: String,
    /// Cold from a changed history: index of the first differing history piece (None = the whole prefix is rewritten).
    pub from_piece: Option<usize>,
    /// Tokens the conversation's previous response left in the cache.
    pub prefix_tokens: i64,
    /// Cache read price, USD per million tokens.
    pub read_price: f64,
    /// Cache write price (5m or 1h as the conversation uses), USD per million tokens.
    pub write_price: f64,
    /// Whether the price table lists the model (false = prices are a guess: the step does not act).
    pub priced: bool,
}

impl Signal {
    /// A signal for hosts that cannot judge the cache.
    pub fn unknown(cause: &str) -> Signal {
        Signal { state: "unknown".into(), cause: cause.into(), from_piece: None, prefix_tokens: 0, read_price: 0.0, write_price: 0.0, priced: false }
    }
    /// Parses a signal from JSON (None when malformed).
    pub fn from_value(v: &Value) -> Option<Signal> {
        Some(Signal {
            state: v.get("state")?.as_str()?.to_string(),
            cause: v.get("cause").and_then(Value::as_str).unwrap_or("").to_string(),
            from_piece: v.get("from_piece").and_then(Value::as_u64).map(|x| x as usize),
            prefix_tokens: v.get("prefix_tokens").and_then(Value::as_i64).unwrap_or(0),
            read_price: v.get("read_price").and_then(Value::as_f64).unwrap_or(0.0),
            write_price: v.get("write_price").and_then(Value::as_f64).unwrap_or(0.0),
            priced: v.get("priced").and_then(Value::as_bool).unwrap_or(false),
        })
    }
}

/// The cost model's verdict.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Gate {
    /// Whether truncation pays.
    pub pays: bool,
    /// `pays`, `nothing_to_cut`, `below_min_saving`, `break_even_exceeds_horizon` or `unpriced`.
    pub reason: String,
    /// Estimated tokens saved per later turn.
    pub saved_tokens: i64,
    /// Tokens that would be written again at the write price only because of the cut (0 when the cache is cold).
    pub extra_rewrite_tokens: i64,
    /// Turns until the saving repays the extra rewrite (0 = immediately; None = never).
    pub break_even_turns: Option<i64>,
}

/// The cost model: does cutting `saved_tokens` pay, given the cache read and write prices (USD per million tokens)?
/// `extra_rewrite_tokens` is the cached prefix that is rewritten only because of the cut (0 when cold: the provider
/// rewrites it anyway). Each later turn saves `saved_tokens` at the read price; the extra rewrite costs
/// `(write - read)` per token once. When cold, the cut also avoids writing the saved tokens once.
pub fn gate(saved_tokens: i64, extra_rewrite_tokens: i64, read_price: f64, write_price: f64, cfg: &Config) -> Gate {
    let mk = |pays: bool, reason: &str, be: Option<i64>| Gate {
        pays,
        reason: reason.into(),
        saved_tokens,
        extra_rewrite_tokens,
        break_even_turns: be,
    };
    if saved_tokens <= 0 {
        return mk(false, "nothing_to_cut", None);
    }
    if read_price <= 0.0 || write_price <= 0.0 || write_price < read_price {
        return mk(false, "unpriced", None);
    }
    if saved_tokens < cfg.min_saved_tokens {
        return mk(false, "below_min_saving", None);
    }
    let extra_cost = extra_rewrite_tokens.max(0) as f64 * (write_price - read_price);
    if extra_cost == 0.0 {
        return mk(true, "pays", Some(0));
    }
    let per_turn = saved_tokens as f64 * read_price;
    let be = (extra_cost / per_turn).ceil() as i64;
    if be <= cfg.horizon_turns {
        mk(true, "pays", Some(be))
    } else {
        mk(false, "break_even_exceeds_horizon", Some(be))
    }
}

/// One edit for the host to apply to its request object.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Op {
    /// `tool_result` (replace the block's `content` with `text`) or `tool_use_input` (replace the named string fields).
    pub kind: String,
    /// Message index.
    pub message: usize,
    /// Block index.
    pub block: usize,
    /// Replacement content of a tool_result.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// Replacement string fields of a tool_use input.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fields: Option<Map<String, Value>>,
}

/// One cut, content-free (ids, sizes and a hash prefix only).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Cut {
    /// `tool_result` or `tool_use_input`.
    pub kind: String,
    /// Tool name ("" when the call is not in the history).
    pub tool: String,
    /// The tool_use id.
    pub id: String,
    /// Bytes before and after.
    pub bytes_before: usize,
    /// Bytes after.
    pub bytes_after: usize,
    /// Content hash prefix (16 hex).
    pub hash: String,
    /// A re-cut of a block cut on an earlier request (ledger), not a new decision.
    pub replay: bool,
}

/// The step's result.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Report {
    /// Mode word.
    pub mode: String,
    /// `applied`, `skipped`, `shadow` or `risk`.
    pub action: String,
    /// Reason code.
    pub reason: String,
    /// Set when the outcome is a risk (reason code of the risk).
    pub risk: Option<String>,
    /// `Some(BLOCK_CODE)` when the host must refuse the request.
    pub block: Option<String>,
    /// Cache state word and cause.
    pub cache: String,
    /// Cost model verdict (when it ran).
    pub gate: Option<Gate>,
    /// Cuts (applied, or in shadow what would be).
    pub cuts: Vec<Cut>,
    /// Number of candidate blocks looked at.
    pub candidates: usize,
    /// Bytes of the cut blocks before and after (their sum, not the body).
    pub bytes_before: usize,
    /// After.
    pub bytes_after: usize,
    /// Edits for the host (empty unless `applied`).
    pub ops: Vec<Op>,
    /// Worst-case extra cost (USD) of the cache rewrite caused by the new cuts: the cached tokens after the first
    /// cut written at the write price instead of read at the read price (what the per-request cap is checked on).
    pub est_extra_usd: f64,
    /// Estimated saving (USD) of the new cuts over the next `horizon_turns` turns, plus the one-time write avoided
    /// when the cache is cold.
    pub est_saving_usd: f64,
    /// `est_saving_usd - est_extra_usd`.
    pub net_usd: f64,
    /// The turns the saving is estimated over.
    pub horizon_turns: i64,
    /// This month running estimated extra cost after this request (set by [`State::process`]).
    pub month_used_usd: Option<f64>,
    /// `month_80pct` or `month_cap_reached` once, when this request crossed the line (set by [`State::process`]).
    pub alert: Option<String>,
}

impl Report {
    fn new(mode: Mode, action: &str, reason: &str, cache: &str) -> Report {
        Report {
            mode: mode.as_str().into(),
            action: action.into(),
            reason: reason.into(),
            risk: None,
            block: None,
            cache: cache.into(),
            gate: None,
            cuts: Vec::new(),
            candidates: 0,
            bytes_before: 0,
            bytes_after: 0,
            ops: Vec::new(),
            est_extra_usd: 0.0,
            est_saving_usd: 0.0,
            net_usd: 0.0,
            horizon_turns: 0,
            month_used_usd: None,
            alert: None,
        }
    }
}

/// Per-conversation memory of the cut ids (bounded).
#[derive(Debug, Default)]
pub struct Ledger {
    convs: HashMap<String, HashSet<String>>,
    order: VecDeque<String>,
    max_convs: usize,
    max_ids: usize,
}

impl Ledger {
    /// A ledger keeping at most `max_convs` conversations of at most `max_ids` ids.
    pub fn new(max_convs: usize, max_ids: usize) -> Ledger {
        Ledger { convs: HashMap::new(), order: VecDeque::new(), max_convs: max_convs.max(1), max_ids: max_ids.max(1) }
    }
    /// The ids cut for a conversation.
    pub fn ids(&self, conv: &str) -> Option<&HashSet<String>> {
        self.convs.get(conv)
    }
    /// Number of conversations held.
    pub fn conversations(&self) -> usize {
        self.convs.len()
    }
    /// Whether the conversation has any cut id.
    pub fn is_empty_for(&self, conv: &str) -> bool {
        self.convs.get(conv).map_or(true, HashSet::is_empty)
    }
    /// Records cut ids.
    pub fn record(&mut self, conv: &str, ids: impl IntoIterator<Item = String>) {
        if !self.convs.contains_key(conv) {
            if self.convs.len() >= self.max_convs {
                if let Some(old) = self.order.pop_front() {
                    self.convs.remove(&old);
                }
            }
            self.order.push_back(conv.to_string());
            self.convs.insert(conv.to_string(), HashSet::new());
        }
        let set = self.convs.get_mut(conv).expect("inserted above");
        for id in ids {
            if set.len() < self.max_ids {
                set.insert(id);
            }
        }
    }
}

fn hex16(text: &str) -> String {
    let d = Sha256::digest(text.as_bytes());
    d[..8].iter().map(|b| format!("{b:02x}")).collect()
}

fn floor_boundary(s: &str, mut i: usize) -> usize {
    i = i.min(s.len());
    while i > 0 && !s.is_char_boundary(i) {
        i -= 1;
    }
    i
}

fn ceil_boundary(s: &str, mut i: usize) -> usize {
    i = i.min(s.len());
    while i < s.len() && !s.is_char_boundary(i) {
        i += 1;
    }
    i
}

/// The marker for `text` (deterministic). Its first line is `[cc:truncated v1 tool=.. id=.. bytes=.. tokens~=..
/// sha256=..]`, then the first and last `keep` bytes, then how to get the original back.
pub fn marker(tool: &str, id: &str, text: &str, keep: usize) -> String {
    let n = text.len();
    let head_end = floor_boundary(text, keep);
    let tail_start = ceil_boundary(text, n.saturating_sub(keep)).max(head_end);
    let omitted = tail_start - head_end;
    let tool = if tool.is_empty() { "unknown" } else { tool };
    format!(
        "{MARKER_PREFIX}tool={tool} id={id} bytes={n} tokens~={} sha256={}]\n{}\n[... {omitted} bytes omitted ...]\n{}\n[cc: the full output was removed from this old turn to save tokens; to get it back, re-run the {tool} tool or re-read the file.]",
        n / 4,
        hex16(text),
        &text[..head_end],
        &text[tail_start..],
    )
}

fn is_marker(s: &str) -> bool {
    s.starts_with(MARKER_PREFIX)
}

fn has_cache_control(b: &Value) -> bool {
    b.get("cache_control").is_some_and(|c| !c.is_null())
}

/// The text of a tool_result's content when it is cuttable: a string, or an array of only text blocks (joined).
/// `None` for anything with an image or another block type.
fn result_text(content: &Value) -> Option<String> {
    match content {
        Value::String(s) => Some(s.clone()),
        Value::Array(a) if !a.is_empty() => {
            let mut out = String::new();
            for b in a {
                if b.get("type").and_then(Value::as_str) != Some("text") || has_cache_control(b) {
                    return None;
                }
                out.push_str(b.get("text")?.as_str()?);
            }
            Some(out)
        }
        _ => None,
    }
}

struct Plan {
    cuts: Vec<Cut>,
    ops: Vec<Op>,
    candidates: usize,
    risk: Option<String>,
    /// Byte share of the messages before the first cut (for the warm what-if).
    first_cut_share: f64,
}

/// Plans the cuts of `body`. `allowed(message, block)` says whether a block's position may be cut; `replay` ids are
/// cut whatever their age (they were cut before); `new_ok` false plans replays only.
fn plan(body: &Value, cfg: &Config, replay: Option<&HashSet<String>>, new_ok: bool, allowed: &dyn Fn(usize, usize) -> bool) -> Plan {
    let mut p = Plan { cuts: Vec::new(), ops: Vec::new(), candidates: 0, risk: None, first_cut_share: 1.0 };
    let Some(msgs) = body.get("messages").and_then(Value::as_array) else { return p };
    // tool_use id -> (name, message index); answered ids
    let mut uses: HashMap<&str, (&str, usize)> = HashMap::new();
    let mut answered: HashSet<&str> = HashSet::new();
    let mut assistants: Vec<usize> = Vec::new();
    for (mi, m) in msgs.iter().enumerate() {
        let role = m.get("role").and_then(Value::as_str).unwrap_or("");
        if role == "assistant" {
            assistants.push(mi);
        }
        if let Some(blocks) = m.get("content").and_then(Value::as_array) {
            for b in blocks {
                match b.get("type").and_then(Value::as_str) {
                    Some("tool_use") => {
                        if let Some(id) = b.get("id").and_then(Value::as_str) {
                            uses.insert(id, (b.get("name").and_then(Value::as_str).unwrap_or(""), mi));
                        }
                    }
                    Some("tool_result") => {
                        if let Some(id) = b.get("tool_use_id").and_then(Value::as_str) {
                            answered.insert(id);
                        }
                    }
                    _ => {}
                }
            }
        }
    }
    // old = before the K-th last assistant message; the last message is never old
    let cutoff = if cfg.recent_turns == 0 {
        msgs.len().saturating_sub(1)
    } else if assistants.len() >= cfg.recent_turns {
        assistants[assistants.len() - cfg.recent_turns]
    } else {
        0
    };
    let last = msgs.len().saturating_sub(1);
    let total_bytes: usize = msgs.iter().map(|m| m.to_string().len()).sum::<usize>().max(1);
    let mut before_first = 0usize;
    let mut seen_cut = false;
    let mut running = 0usize;
    for (mi, m) in msgs.iter().enumerate() {
        let msg_bytes = if seen_cut { 0 } else { m.to_string().len() };
        let Some(blocks) = m.get("content").and_then(Value::as_array) else {
            running += msg_bytes;
            continue;
        };
        let role = m.get("role").and_then(Value::as_str).unwrap_or("");
        for (bj, b) in blocks.iter().enumerate() {
            let ty = b.get("type").and_then(Value::as_str).unwrap_or("");
            if has_cache_control(b) {
                continue;
            }
            if ty == "tool_result" && role == "user" {
                let id = b.get("tool_use_id").and_then(Value::as_str);
                let is_replay = id.is_some_and(|i| replay.is_some_and(|r| r.contains(&format!("r:{i}"))));
                let old = mi < cutoff && mi != last;
                if !(old || is_replay) || (!is_replay && !new_ok) {
                    continue;
                }
                if b.get("is_error").and_then(Value::as_bool) == Some(true) {
                    continue;
                }
                let Some(text) = b.get("content").and_then(result_text) else { continue };
                if is_marker(&text) {
                    continue;
                }
                if text.len() <= cfg.threshold_bytes && !is_replay {
                    continue;
                }
                if !is_replay && !allowed(mi, bj) {
                    continue;
                }
                p.candidates += 1;
                let Some(id) = id else {
                    p.risk = Some("marker_invalid".into());
                    continue;
                };
                let Some(&(tool, use_mi)) = uses.get(id) else { continue }; // orphan result: left alone
                if use_mi >= mi {
                    continue;
                }
                let mk = marker(tool, id, &text, cfg.keep_bytes);
                if mk.len() + 64 > text.len() {
                    continue; // never grow
                }
                if !seen_cut {
                    seen_cut = true;
                    before_first = running;
                }
                p.cuts.push(Cut {
                    kind: "tool_result".into(),
                    tool: tool.into(),
                    id: id.into(),
                    bytes_before: text.len(),
                    bytes_after: mk.len(),
                    hash: hex16(&text),
                    replay: is_replay,
                });
                p.ops.push(Op { kind: "tool_result".into(), message: mi, block: bj, text: Some(mk), fields: None });
            } else if ty == "tool_use" && role == "assistant" {
                let Some(id) = b.get("id").and_then(Value::as_str) else { continue };
                let name = b.get("name").and_then(Value::as_str).unwrap_or("");
                if !WRITE_TOOLS.contains(&name) {
                    continue;
                }
                let is_replay = replay.is_some_and(|r| r.contains(&format!("u:{id}")));
                let old = mi < cutoff && mi != last;
                if !(old || is_replay) || (!is_replay && !new_ok) {
                    continue;
                }
                if !answered.contains(id) {
                    continue; // still unanswered
                }
                let Some(input) = b.get("input").and_then(Value::as_object) else { continue };
                if !is_replay && (b.get("input").map_or(0, |i| i.to_string().len()) <= cfg.threshold_bytes || !allowed(mi, bj)) {
                    continue;
                }
                let mut fields = Map::new();
                let (mut before, mut after) = (0usize, 0usize);
                let mut hash_src = String::new();
                for (k, v) in input {
                    let Some(s) = v.as_str() else { continue };
                    if is_marker(s) || s.len() <= cfg.keep_bytes * 2 + 256 {
                        continue;
                    }
                    let mk = marker(name, &format!("{id}.{k}"), s, cfg.keep_bytes);
                    if mk.len() + 64 > s.len() {
                        continue;
                    }
                    before += s.len();
                    after += mk.len();
                    hash_src.push_str(&hex16(s));
                    fields.insert(k.clone(), Value::String(mk));
                }
                p.candidates += 1;
                if fields.is_empty() {
                    continue;
                }
                if !seen_cut {
                    seen_cut = true;
                    before_first = running;
                }
                p.cuts.push(Cut {
                    kind: "tool_use_input".into(),
                    tool: name.into(),
                    id: id.into(),
                    bytes_before: before,
                    bytes_after: after,
                    hash: hex16(&hash_src),
                    replay: is_replay,
                });
                p.ops.push(Op { kind: "tool_use_input".into(), message: mi, block: bj, text: None, fields: Some(fields) });
            }
        }
        running += msg_bytes;
    }
    if seen_cut {
        p.first_cut_share = before_first as f64 / total_bytes as f64;
    }
    p
}

/// Applies ops to a body (hosts holding a [`Value`]; the Python binding applies the same ops to its dict).
pub fn apply_ops(body: &mut Value, ops: &[Op]) -> bool {
    for op in ops {
        let Some(b) = body.get_mut("messages").and_then(|m| m.get_mut(op.message)).and_then(|m| m.get_mut("content")).and_then(|c| c.get_mut(op.block)) else {
            return false;
        };
        match (op.kind.as_str(), &op.text, &op.fields) {
            ("tool_result", Some(t), _) => b["content"] = Value::String(t.clone()),
            ("tool_use_input", _, Some(f)) => {
                let Some(input) = b.get_mut("input").and_then(Value::as_object_mut) else { return false };
                for (k, v) in f {
                    input.insert(k.clone(), v.clone());
                }
            }
            _ => return false,
        }
    }
    true
}

/// Invariants of an applied plan: the body is valid JSON that did not grow, protected areas are untouched, and a
/// second pass over the result cuts nothing new (idempotent). `false` = a risk.
fn verify(before: &Value, after: &Value, cfg: &Config, replay: Option<&HashSet<String>>, new_ok: bool, allowed: &dyn Fn(usize, usize) -> bool) -> bool {
    if after.to_string().len() > before.to_string().len() {
        return false;
    }
    for k in ["system", "tools", "model", "tool_choice", "max_tokens"] {
        if before.get(k) != after.get(k) {
            return false;
        }
    }
    let (Some(bm), Some(am)) = (before.get("messages").and_then(Value::as_array), after.get("messages").and_then(Value::as_array)) else {
        return false;
    };
    if bm.len() != am.len() || bm.last() != am.last() {
        return false;
    }
    // idempotent: nothing left to cut (ids already cut are markers now, so replays are skipped as markers)
    let again = plan(after, cfg, replay, new_ok, allowed);
    again.cuts.is_empty()
}

/// Runs the step on `body` for one request. In `On` mode with a cut plan the cuts are returned as ops (the body
/// itself is untouched: the host applies them); `ledger` and `conv` carry the replay memory.
pub fn run(body: &Value, cfg: &Config, sig: &Signal, mode: Mode, on_risk: OnRisk, ledger: &mut Ledger, conv: &str) -> Report {
    run_with(body, cfg, sig, mode, on_risk, ledger, conv, false)
}

/// [`run`] with the monthly cap state: `month_off` true = no NEW cuts this month (replays of earlier cuts go on, so
/// the sent bytes stay stable).
#[allow(clippy::too_many_arguments)]
pub fn run_with(body: &Value, cfg: &Config, sig: &Signal, mode: Mode, on_risk: OnRisk, ledger: &mut Ledger, conv: &str, month_off: bool) -> Report {
    let month_off = month_off && mode == Mode::On;
    if mode == Mode::Off {
        return Report::new(mode, "skipped", "off", &sig.state);
    }
    if body.get("messages").and_then(Value::as_array).is_none() {
        return Report::new(mode, "skipped", "no_messages", &sig.state);
    }
    let ledger_key = format!("{}:{conv}", mode.as_str());
    let replay: Option<HashSet<String>> = ledger.ids(&ledger_key).cloned();
    // cold positions allowed
    let (from_msg, from_blk) = match (sig.state.as_str(), sig.from_piece) {
        ("cold", Some(idx)) => {
            let (_, _, pos) = history_pieces_pos_of(&body);
            match pos.get(idx) {
                Some(&(m, b)) => (m as usize, b.map_or(0, |x| x as usize)),
                None => (usize::MAX, 0),
            }
        }
        _ => (0, 0),
    };
    let allowed = move |m: usize, b: usize| (m, b) >= (from_msg, from_blk);
    let cold = sig.state == "cold";
    let new_ok = cold && !month_off;
    let cache_word = format!("{}:{}", sig.state, sig.cause);
    let mut risk: Option<(String, Option<Gate>)> = None;
    let mut rep = Report::new(mode, "skipped", "warm", &cache_word);
    let mut pl = plan(body, cfg, replay.as_ref(), new_ok, &allowed);
    rep.candidates = pl.candidates;
    if sig.state == "unknown" {
        // unjudgeable cache: a risk only when there is something the step would have cut
        let all = plan(body, cfg, replay.as_ref(), true, &|_, _| true);
        if all.cuts.is_empty() && pl.cuts.is_empty() {
            rep.reason = "nothing_to_cut".into();
            return rep;
        }
        risk = Some(("cache_unknown".into(), None));
    } else if let Some(r) = pl.risk.take() {
        risk = Some((r, None));
    }
    let new_cuts = pl.cuts.iter().filter(|c| !c.replay).count();
    let saved_bytes: usize = pl.cuts.iter().map(|c| c.bytes_before - c.bytes_after).sum();
    let saved_tokens = (saved_bytes / 4) as i64;
    if new_ok && new_cuts > 0 {
        let g = gate(saved_tokens, 0, sig.read_price, sig.write_price, cfg);
        let new_bytes: usize = pl.cuts.iter().filter(|c| !c.replay).map(|c| c.bytes_before - c.bytes_after).sum();
        let new_tokens = (new_bytes / 4) as f64;
        let after_cut = (sig.prefix_tokens as f64 * (1.0 - pl.first_cut_share)).max(0.0);
        rep.horizon_turns = cfg.horizon_turns;
        rep.est_extra_usd = after_cut * (sig.write_price - sig.read_price).max(0.0) / 1e6;
        rep.est_saving_usd = new_tokens * (sig.read_price * cfg.horizon_turns as f64 + sig.write_price) / 1e6;
        rep.net_usd = rep.est_saving_usd - rep.est_extra_usd;
        if !sig.priced {
            risk.get_or_insert(("unpriced_model".into(), Some(g.clone())));
        } else if cfg.max_extra_usd > 0.0 && rep.est_extra_usd > cfg.max_extra_usd {
            risk.get_or_insert(("extra_cost_cap".into(), Some(g.clone())));
        } else if !g.pays {
            risk.get_or_insert(("cost_not_pay".into(), Some(g.clone())));
        }
        rep.gate = Some(g);
    } else if !cold && sig.state == "warm" && mode == Mode::Shadow {
        // what-if for the record: what cutting now would cost on a warm cache
        let all = plan(body, cfg, replay.as_ref(), true, &|_, _| true);
        let wb: usize = all.cuts.iter().filter(|c| !c.replay).map(|c| c.bytes_before - c.bytes_after).sum();
        let wt = (wb / 4) as i64;
        let extra = (sig.prefix_tokens as f64 * (1.0 - all.first_cut_share)).round() as i64;
        rep.gate = Some(gate(wt, extra, sig.read_price, sig.write_price, cfg));
        rep.candidates = all.candidates;
        rep.cuts = all.cuts.into_iter().filter(|c| !c.replay).collect();
        rep.bytes_before = rep.cuts.iter().map(|c| c.bytes_before).sum();
        rep.bytes_after = rep.cuts.iter().map(|c| c.bytes_after).sum();
        rep.reason = "warm_would_cut".into();
        return rep;
    }
    // verify an applied plan
    if risk.is_none() && !pl.ops.is_empty() {
        let mut after = body.clone();
        if !apply_ops(&mut after, &pl.ops) || !verify(body, &after, cfg, replay.as_ref(), cold, &allowed) {
            risk = Some(("invariant_failed".into(), None));
        }
    }
    if let Some((code, g)) = risk {
        if g.is_some() {
            rep.gate = g;
        }
        rep.risk = Some(code.clone());
        rep.reason = code;
        if mode == Mode::Shadow {
            rep.action = "shadow".into();
            return rep;
        }
        rep.action = "risk".into();
        if on_risk == OnRisk::Block {
            rep.block = Some(BLOCK_CODE.into());
        }
        return rep; // warn: no ops, request unchanged
    }
    if pl.cuts.is_empty() {
        rep.reason = if month_off && cold { "month_cap_reached".into() } else if cold { "nothing_to_cut".into() } else { "warm".into() };
        return rep;
    }
    rep.bytes_before = pl.cuts.iter().map(|c| c.bytes_before).sum();
    rep.bytes_after = pl.cuts.iter().map(|c| c.bytes_after).sum();
    let ids: Vec<String> = pl
        .cuts
        .iter()
        .map(|c| format!("{}:{}", if c.kind == "tool_result" { "r" } else { "u" }, c.id))
        .collect();
    rep.cuts = pl.cuts;
    ledger.record(&ledger_key, ids);
    if mode == Mode::Shadow {
        rep.action = "shadow".into();
        rep.reason = if new_cuts > 0 { "would_cut".into() } else { "would_replay".into() };
        return rep;
    }
    rep.action = "applied".into();
    rep.reason = if new_cuts > 0 { "cut".into() } else { "replay".into() };
    rep.ops = pl.ops;
    rep
}


/// UTC month key (`YYYY-MM`) of an epoch time.
pub fn utc_month(now: f64) -> String {
    let days = (now / 86400.0).floor() as i64;
    // civil from days (Hinnant)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}")
}

/// One workspace running estimated extra cost for one UTC month.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Month {
    /// `YYYY-MM`.
    pub month: String,
    /// Estimated extra cost so far (USD).
    pub used_usd: f64,
    /// The 80% alert was raised.
    pub warned: bool,
    /// The cap was reached (and its alert raised).
    pub capped: bool,
}

/// Share of the monthly cap at which the warning alert is raised.
pub const MONTH_WARN_SHARE: f64 = 0.8;

impl Month {
    /// A fresh month.
    pub fn new(month: &str) -> Month {
        Month { month: month.into(), used_usd: 0.0, warned: false, capped: false }
    }
    /// Adds an estimated extra cost; returns the alert this crossing raises (once each): `month_80pct` or
    /// `month_cap_reached`. `cap <= 0` = no cap, no alerts.
    pub fn add(&mut self, usd: f64, cap: f64) -> Option<&'static str> {
        self.used_usd += usd.max(0.0);
        if cap <= 0.0 {
            return None;
        }
        if self.used_usd >= cap && !self.capped {
            self.capped = true;
            self.warned = true;
            return Some("month_cap_reached");
        }
        if self.used_usd >= cap * MONTH_WARN_SHARE && !self.warned {
            self.warned = true;
            return Some("month_80pct");
        }
        None
    }
    /// Whether new cuts are off for the month.
    pub fn exhausted(&self, cap: f64) -> bool {
        cap > 0.0 && self.used_usd >= cap
    }
}

/// The step with its memory: the cut ledger and each workspace month.
#[derive(Debug)]
pub struct State {
    /// The cut ids per conversation.
    pub ledger: Ledger,
    months: HashMap<String, Month>,
}

impl State {
    /// A state with a bounded ledger.
    pub fn new(max_convs: usize, max_ids: usize) -> State {
        State { ledger: Ledger::new(max_convs, max_ids), months: HashMap::new() }
    }
    /// Restores a workspace month (from the host table after a restart).
    pub fn load_month(&mut self, workspace: &str, m: Month) {
        self.months.insert(workspace.into(), m);
    }
    /// A workspace month as of `now` (a stale month reads as a fresh one).
    pub fn month(&self, workspace: &str, now: f64) -> Month {
        let key = utc_month(now);
        match self.months.get(workspace) {
            Some(m) if m.month == key => m.clone(),
            _ => Month::new(&key),
        }
    }
    /// [`run_with`] plus the month: no new cuts once `month_cap_usd` is used up (`<= 0`: no monthly cap); an applied
    /// request worst-case extra cost is added to the month, and `alert` / `month_used_usd` are set on the report.
    #[allow(clippy::too_many_arguments)]
    pub fn process(&mut self, body: &Value, cfg: &Config, sig: &Signal, mode: Mode, on_risk: OnRisk, conv: &str, workspace: &str, now: f64, month_cap_usd: f64) -> Report {
        let mut month = self.month(workspace, now);
        let mut rep = run_with(body, cfg, sig, mode, on_risk, &mut self.ledger, conv, month.exhausted(month_cap_usd));
        if mode == Mode::On && rep.action == "applied" && rep.est_extra_usd > 0.0 {
            rep.alert = month.add(rep.est_extra_usd, month_cap_usd).map(String::from);
        }
        if mode == Mode::On {
            rep.month_used_usd = Some(month.used_usd);
            self.months.insert(workspace.into(), month);
        }
        rep
    }
}

/// Builds a signal for tests and hosts from raw parts.
pub fn signal_json(s: &Signal) -> Value {
    json!({"state": s.state, "cause": s.cause, "from_piece": s.from_piece, "prefix_tokens": s.prefix_tokens,
           "read_price": s.read_price, "write_price": s.write_price, "priced": s.priced})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg0() -> Config {
        Config { max_extra_usd: 0.0, ..Config::default() }
    }

    fn big(n: usize, c: char) -> String {
        std::iter::repeat(c).take(n).collect()
    }

    /// user prompt, then `turns` rounds of (assistant tool_use Read, user tool_result).
    fn convo(turns: usize, size: usize) -> Value {
        let mut m = vec![json!({"role":"user","content":"start"})];
        for i in 0..turns {
            m.push(json!({"role":"assistant","content":[{"type":"tool_use","id":format!("t{i}"),"name":"Read","input":{"p":"a"}}]}));
            m.push(json!({"role":"user","content":[{"type":"tool_result","tool_use_id":format!("t{i}"),"content":big(size, (b'a' + (i % 26) as u8) as char)}]}));
        }
        json!({"model":"claude-sonnet-4-5","system":"sys","tools":[{"name":"Read"}],"messages":m})
    }

    fn cold() -> Signal {
        Signal { state: "cold".into(), cause: "cache expired".into(), from_piece: None, prefix_tokens: 50_000, read_price: 0.3, write_price: 3.75, priced: true }
    }
    fn warm() -> Signal {
        Signal { state: "warm".into(), cause: "hit".into(), from_piece: None, prefix_tokens: 50_000, read_price: 0.3, write_price: 3.75, priced: true }
    }
    fn ledger() -> Ledger {
        Ledger::new(100, 1000)
    }
    fn go(body: &Value, sig: &Signal, mode: Mode, risk: OnRisk, l: &mut Ledger) -> Report {
        run(body, &cfg0(), sig, mode, risk, l, "c")
    }
    fn applied(body: &Value, rep: &Report) -> Value {
        let mut b = body.clone();
        assert!(apply_ops(&mut b, &rep.ops));
        b
    }

    #[test]
    fn cold_cuts_old_results_and_keeps_recent() {
        let body = convo(10, 5000);
        let r = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!(r.action, "applied", "{r:?}");
        assert_eq!(r.cuts.len(), 6);
        let out = applied(&body, &r);
        assert!(out.to_string().len() < body.to_string().len());
        let msgs = out["messages"].as_array().unwrap();
        for i in 0..6 {
            let c = msgs[2 + 2 * i]["content"][0]["content"].as_str().unwrap();
            assert!(c.starts_with(MARKER_PREFIX) && c.contains("tool=Read") && c.contains(&format!("id=t{i} ")) && c.contains("bytes=5000") && c.contains("sha256=") && c.contains("re-run the Read tool"));
        }
        assert_eq!(msgs[14], body["messages"][14]);
        assert_eq!(msgs.last(), body["messages"].as_array().unwrap().last());
    }

    #[test]
    fn marker_keeps_first_and_last_bytes() {
        let text = format!("{}{}{}", big(200, 'h'), big(3000, 'm'), big(200, 't'));
        let m = marker("Bash", "x1", &text, 200);
        assert!(m.contains(&big(200, 'h')) && m.contains(&big(200, 't')) && !m.contains(&big(300, 'm')));
        assert!(m.contains("3000 bytes omitted") && m.len() < 700);
    }

    #[test]
    fn marker_is_utf8_safe() {
        let text = "é".repeat(2000);
        let m = marker("T", "i", &text, 201); // an odd byte count falls inside a char
        assert!(m.contains("bytes=4000"));
    }

    #[test]
    fn deterministic_and_idempotent() {
        let body = convo(10, 5000);
        let a = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        let b = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!(a.ops, b.ops);
        let once = applied(&body, &a);
        let again = go(&once, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert!(again.ops.is_empty() && again.cuts.is_empty(), "{again:?}");
        assert_eq!(again.reason, "nothing_to_cut");
    }

    #[test]
    fn warm_cache_is_never_cut() {
        let body = convo(10, 5000);
        let r = go(&body, &warm(), Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!((r.action.as_str(), r.reason.as_str()), ("skipped", "warm"));
        assert!(r.ops.is_empty());
    }

    #[test]
    fn later_warm_turns_replay_the_same_bytes() {
        let body = convo(10, 5000);
        let mut l = ledger();
        let first = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut l);
        let sent1 = applied(&body, &first);
        // next turn: the client resends the originals plus a new round; the cache is warm now
        let next = convo(11, 5000);
        let second = go(&next, &warm(), Mode::On, OnRisk::Warn, &mut l);
        assert_eq!(second.reason, "replay");
        let sent2 = applied(&next, &second);
        let (m1, m2) = (sent1["messages"].as_array().unwrap(), sent2["messages"].as_array().unwrap());
        assert_eq!(m1[..21], m2[..21], "the already sent prefix is byte-identical");
    }

    #[test]
    fn protects_errors_images_markers_and_cache_control() {
        let mut body = convo(8, 5000);
        let msgs = body["messages"].as_array_mut().unwrap();
        msgs[2]["content"][0]["is_error"] = json!(true);
        msgs[4]["content"][0]["content"] = json!([{"type":"image","source":{"data":"x"}},{"type":"text","text":big(5000,'z')}]);
        msgs[6]["content"][0]["content"] = json!(format!("{MARKER_PREFIX}already]{}", big(5000, 'q')));
        msgs[8]["content"][0]["cache_control"] = json!({"type":"ephemeral"});
        let r = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        let ids: Vec<&str> = r.cuts.iter().map(|c| c.id.as_str()).collect();
        assert!(!ids.contains(&"t0") && !ids.contains(&"t1") && !ids.contains(&"t2") && !ids.contains(&"t3"), "{ids:?}");
    }

    #[test]
    fn small_results_and_threshold() {
        let body = convo(10, 2048);
        assert!(go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger()).ops.is_empty());
        let body = convo(10, 2049);
        let cfg = Config { min_saved_tokens: 0, ..cfg0() };
        let r = run(&body, &cfg, &cold(), Mode::On, OnRisk::Warn, &mut ledger(), "c");
        assert!(!r.cuts.is_empty());
    }

    #[test]
    fn never_grows() {
        let body = convo(10, 2100);
        let cfg = Config { keep_bytes: 1000, min_saved_tokens: 0, ..cfg0() };
        let r = run(&body, &cfg, &cold(), Mode::On, OnRisk::Warn, &mut ledger(), "c");
        assert!(r.cuts.iter().all(|c| c.bytes_after + 64 <= c.bytes_before));
        let out = applied(&body, &r);
        assert!(out.to_string().len() <= body.to_string().len());
    }

    #[test]
    fn unanswered_tool_use_and_system_tools_untouched() {
        let mut body = convo(8, 100);
        let msgs = body["messages"].as_array_mut().unwrap();
        msgs[1]["content"][0] = json!({"type":"tool_use","id":"w","name":"Write","input":{"file_path":"f","content":big(6000,'w')}});
        // unanswered: no result carries id "w"
        let r = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert!(r.cuts.is_empty());
        // answered: the cut keeps the key and replaces the big field
        let msgs = body["messages"].as_array_mut().unwrap();
        msgs[2]["content"][0]["tool_use_id"] = json!("w");
        let r = go(&body, &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!(r.cuts.len(), 1, "{r:?}");
        let out = applied(&body, &r);
        assert_eq!(out["messages"][1]["content"][0]["input"]["file_path"], "f");
        assert!(out["messages"][1]["content"][0]["input"]["content"].as_str().unwrap().starts_with(MARKER_PREFIX));
        assert_eq!(out["system"], body["system"]);
        assert_eq!(out["tools"], body["tools"]);
    }

    #[test]
    fn partial_rewrite_only_cuts_from_the_divergence() {
        let body = convo(10, 5000);
        // pieces: 0 = "start", then one result per round (piece 1+i); diverging at piece 5 (result t4)
        let mut sig = cold();
        sig.from_piece = Some(5);
        let r = go(&body, &sig, Mode::On, OnRisk::Warn, &mut ledger());
        let ids: Vec<&str> = r.cuts.iter().map(|c| c.id.as_str()).collect();
        assert_eq!(ids, vec!["t4", "t5"], "{ids:?}");
    }

    #[test]
    fn shadow_never_changes_and_records() {
        let body = convo(10, 5000);
        let r = go(&body, &cold(), Mode::Shadow, OnRisk::Block, &mut ledger());
        assert_eq!(r.action, "shadow");
        assert!(r.ops.is_empty() && !r.cuts.is_empty() && r.block.is_none());
        let w = go(&body, &warm(), Mode::Shadow, OnRisk::Block, &mut ledger());
        assert_eq!(w.reason, "warm_would_cut");
        assert!(w.gate.is_some() && w.ops.is_empty() && !w.cuts.is_empty());
        let u = go(&body, &Signal::unknown("no_fingerprint"), Mode::Shadow, OnRisk::Block, &mut ledger());
        assert!(u.block.is_none() && u.risk.as_deref() == Some("cache_unknown"));
    }

    #[test]
    fn off_does_nothing() {
        let r = go(&convo(10, 5000), &cold(), Mode::Off, OnRisk::Block, &mut ledger());
        assert_eq!((r.action.as_str(), r.reason.as_str()), ("skipped", "off"));
    }

    #[test]
    fn risk_warn_fails_open_block_refuses() {
        let body = convo(10, 5000);
        let unk = Signal::unknown("no_fingerprint");
        let w = go(&body, &unk, Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!((w.action.as_str(), w.risk.as_deref()), ("risk", Some("cache_unknown")));
        assert!(w.ops.is_empty() && w.block.is_none());
        let b = go(&body, &unk, Mode::On, OnRisk::Block, &mut ledger());
        assert_eq!(b.block.as_deref(), Some(BLOCK_CODE));
        // nothing to cut with an unknown cache is not a risk
        let small = convo(10, 100);
        assert!(go(&small, &unk, Mode::On, OnRisk::Block, &mut ledger()).block.is_none());
    }

    #[test]
    fn cost_not_paying_is_a_risk() {
        let body = convo(10, 5000);
        let mut sig = cold();
        sig.read_price = 0.0;
        let r = go(&body, &sig, Mode::On, OnRisk::Block, &mut ledger());
        assert_eq!(r.risk.as_deref(), Some("cost_not_pay"));
        assert_eq!(r.gate.as_ref().unwrap().reason, "unpriced");
        assert_eq!(r.block.as_deref(), Some(BLOCK_CODE));
    }

    #[test]
    fn gate_break_even() {
        let cfg = Config::default();
        assert_eq!(gate(0, 0, 0.3, 3.75, &cfg).reason, "nothing_to_cut");
        assert_eq!(gate(100, 0, 0.3, 3.75, &cfg).reason, "below_min_saving");
        let g = gate(5000, 0, 0.3, 3.75, &cfg);
        assert!(g.pays && g.break_even_turns == Some(0));
        // warm: 100k tokens rewritten at (3.75-0.3), saving 5k/turn at 0.3 => 230 turns
        let g = gate(5000, 100_000, 0.3, 3.75, &cfg);
        assert!(!g.pays && g.reason == "break_even_exceeds_horizon" && g.break_even_turns == Some(230));
        let g = gate(50_000, 100_000, 0.3, 3.75, &cfg);
        assert!(!g.pays && g.break_even_turns == Some(23));
        let g = gate(50_000, 10_000, 0.3, 3.75, &cfg);
        assert!(g.pays && g.break_even_turns == Some(3));
        assert_eq!(gate(5000, 0, 3.0, 1.0, &cfg).reason, "unpriced");
    }

    #[test]
    fn ledger_is_bounded() {
        let mut l = Ledger::new(2, 3);
        l.record("a", ["1".into(), "2".into(), "3".into(), "4".into()]);
        assert_eq!(l.ids("a").unwrap().len(), 3);
        l.record("b", ["x".into()]);
        l.record("c", ["y".into()]);
        assert!(l.ids("a").is_none() && l.ids("c").is_some());
    }

    #[test]
    fn mode_and_risk_parse() {
        assert_eq!(Mode::parse("ON"), Mode::On);
        assert_eq!(Mode::parse("shadow"), Mode::Shadow);
        assert_eq!(Mode::parse("junk"), Mode::Off);
        assert_eq!(OnRisk::parse("block"), OnRisk::Block);
        assert_eq!(OnRisk::parse(""), OnRisk::Warn);
    }

    #[test]
    fn fewer_than_k_assistant_turns_cuts_nothing() {
        let r = go(&convo(3, 5000), &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert!(r.cuts.is_empty());
    }

    #[test]
    fn property_sweep_invariants() {
        // a small deterministic generator: many shapes, the invariants hold for all
        let mut x: u64 = 0x9E3779B97F4A7C15;
        let mut next = move |n: u64| {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            x % n
        };
        for _ in 0..200 {
            let turns = 1 + next(14) as usize;
            let mut body = convo(turns, 100 + next(9000) as usize);
            let msgs = body["messages"].as_array_mut().unwrap();
            for m in msgs.iter_mut() {
                if next(7) == 0 {
                    if let Some(b) = m["content"].get_mut(0) {
                        if b["type"] == "tool_result" {
                            b["is_error"] = json!(true);
                        }
                    }
                }
            }
            let cfg = Config { threshold_bytes: 500 + next(4000) as usize, keep_bytes: next(600) as usize, recent_turns: next(6) as usize, min_saved_tokens: 0, horizon_turns: 10, max_extra_usd: 0.0 };
            let sig = if next(2) == 0 { cold() } else { Signal { from_piece: Some(next(10) as usize), ..cold() } };
            let r = run(&body, &cfg, &sig, Mode::On, OnRisk::Warn, &mut ledger(), "c");
            let r2 = run(&body, &cfg, &sig, Mode::On, OnRisk::Warn, &mut ledger(), "c");
            assert_eq!(r.ops, r2.ops, "deterministic");
            let out = applied(&body, &r);
            assert!(out.to_string().len() <= body.to_string().len(), "never grows");
            assert_eq!(out["messages"].as_array().unwrap().last(), body["messages"].as_array().unwrap().last());
            let again = run(&out, &cfg, &sig, Mode::On, OnRisk::Warn, &mut ledger(), "c");
            assert!(again.ops.is_empty(), "idempotent");
            for c in &r.cuts {
                assert!(c.bytes_after + 64 <= c.bytes_before);
            }
            // error results are never cut
            for (i, m) in body["messages"].as_array().unwrap().iter().enumerate() {
                if m["content"][0]["is_error"] == json!(true) {
                    assert_eq!(out["messages"][i], body["messages"][i]);
                }
            }
        }
    }

    #[test]
    fn unpriced_model_does_not_act() {
        let body = convo(10, 5000);
        let sig = Signal { priced: false, ..cold() };
        let r = go(&body, &sig, Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!((r.action.as_str(), r.risk.as_deref()), ("risk", Some("unpriced_model")));
        assert!(r.ops.is_empty() && r.block.is_none());
        let b = go(&body, &sig, Mode::On, OnRisk::Block, &mut ledger());
        assert_eq!(b.block.as_deref(), Some(BLOCK_CODE));
        // shadow only records
        let sh = go(&body, &sig, Mode::Shadow, OnRisk::Block, &mut ledger());
        assert!(sh.block.is_none() && sh.risk.as_deref() == Some("unpriced_model"));
    }

    #[test]
    fn per_request_extra_cost_cap() {
        let body = convo(10, 5000);
        // ~50k cached tokens after the first cut at (3.75 - 0.3) per million: about 0.17 USD worst case
        let cfg = Config { max_extra_usd: 0.05, ..cfg0() };
        let r = run(&body, &cfg, &cold(), Mode::On, OnRisk::Warn, &mut ledger(), "c");
        assert_eq!(r.risk.as_deref(), Some("extra_cost_cap"), "{r:?}");
        assert!(r.ops.is_empty() && r.block.is_none() && r.est_extra_usd > 0.05);
        let b = run(&body, &cfg, &cold(), Mode::On, OnRisk::Block, &mut ledger(), "c");
        assert_eq!(b.block.as_deref(), Some(BLOCK_CODE));
        // a small cached prefix is under the cap and applies
        let small = Signal { prefix_tokens: 2_000, ..cold() };
        let ok = run(&body, &cfg, &small, Mode::On, OnRisk::Warn, &mut ledger(), "c");
        assert_eq!(ok.action, "applied", "{ok:?}");
        assert!(ok.est_extra_usd < 0.05);
    }

    #[test]
    fn report_carries_cost_saving_and_net() {
        let r = go(&convo(10, 5000), &cold(), Mode::On, OnRisk::Warn, &mut ledger());
        assert_eq!(r.horizon_turns, 10);
        assert!(r.est_extra_usd > 0.0 && r.est_saving_usd > 0.0);
        assert!((r.net_usd - (r.est_saving_usd - r.est_extra_usd)).abs() < 1e-12);
    }

    #[test]
    fn utc_month_keys() {
        assert_eq!(utc_month(0.0), "1970-01");
        assert_eq!(utc_month(1_762_214_400.0), "2025-11"); // 2025-11-04
        assert_eq!(utc_month(1_764_547_199.0), "2025-11"); // 2025-11-30 23:59:59
        assert_eq!(utc_month(1_764_547_200.0), "2025-12");
        assert_eq!(utc_month(951_782_400.0), "2000-02"); // leap day region
    }

    #[test]
    fn month_alerts_once_at_80_percent_then_cap_turns_new_cuts_off() {
        let mut m = Month::new("2026-11");
        assert_eq!(m.add(0.5, 1.0), None);
        assert_eq!(m.add(0.31, 1.0), Some("month_80pct"));
        assert_eq!(m.add(0.05, 1.0), None, "the warning is raised once");
        assert!(!m.exhausted(1.0));
        assert_eq!(m.add(0.2, 1.0), Some("month_cap_reached"));
        assert_eq!(m.add(0.2, 1.0), None);
        assert!(m.exhausted(1.0));
        assert_eq!(Month::new("x").add(5.0, 0.0), None, "no cap, no alerts");
    }

    #[test]
    fn state_month_flow_alert_exhaust_replay_and_rollover() {
        let now = 1_762_214_400.0; // 2025-11-04
        let cfg = Config { max_extra_usd: 0.0, ..Config::default() };
        let mut st = State::new(100, 1000);
        let body = convo(10, 5000);
        let sig = Signal { prefix_tokens: 50_000, ..cold() }; // about 0.17 USD per request
        // cap 0.4: the 1st request (0.17) is under 80% (0.32); the 2nd (0.34) crosses it
        let r1 = st.process(&body, &cfg, &sig, Mode::On, OnRisk::Warn, "c1", "", now, 0.4);
        assert_eq!((r1.action.as_str(), r1.alert.clone()), ("applied", None));
        let r2 = st.process(&body, &cfg, &sig, Mode::On, OnRisk::Warn, "c2", "", now, 0.4);
        assert_eq!(r2.alert.as_deref(), Some("month_80pct"));
        let r3 = st.process(&body, &cfg, &sig, Mode::On, OnRisk::Warn, "c3", "", now, 0.4);
        assert_eq!(r3.alert.as_deref(), Some("month_cap_reached"));
        // exhausted: no new cuts for another conversation, the reason is recorded
        let r4 = st.process(&body, &cfg, &sig, Mode::On, OnRisk::Warn, "c4", "", now, 0.4);
        assert_eq!((r4.action.as_str(), r4.reason.as_str()), ("skipped", "month_cap_reached"));
        assert!(r4.ops.is_empty());
        // ... but a conversation that was already cut keeps replaying the same bytes
        let r5 = st.process(&body, &cfg, &warm(), Mode::On, OnRisk::Warn, "c1", "", now, 0.4);
        assert_eq!(r5.reason, "replay");
        // another workspace has its own month; next month starts fresh
        let r6 = st.process(&body, &cfg, &sig, Mode::On, OnRisk::Warn, "c6", "other", now, 0.4);
        assert_eq!(r6.action, "applied");
        let next_month = now + 40.0 * 86400.0;
        let r7 = st.process(&body, &cfg, &sig, Mode::On, OnRisk::Warn, "c7", "", next_month, 0.4);
        assert_eq!(r7.action, "applied");
        assert!(r7.month_used_usd.unwrap() < 0.2);
        // shadow never counts against the month
        let sh = st.process(&body, &cfg, &sig, Mode::Shadow, OnRisk::Warn, "c8", "w2", now, 0.4);
        assert!(sh.month_used_usd.is_none());
    }
}
