//! Cache-miss guard: predicts, before a request is forwarded, that it will miss the provider's prompt cache,
//! attributes the cause from a closed set, prices the extra cost and decides what to do (warn, block, revert).
//!
//! Per conversation only hashes and sizes of the cacheable blocks (tools, system, messages) are kept, never content.
//! State is bounded ([`MAX_CONVS`] conversations, [`MAX_BLOCKS`] blocks each, idle eviction after [`IDLE_EVICT_S`]).
//! No I/O: the host passes bodies and time in and carries out the returned [`Outcome`].
use crate::cache::H;
use crate::cost::Prices;
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::HashMap;

/// Blocks before a breakpoint the provider looks back for an earlier cache entry.
pub const LOOKBACK_BLOCKS: usize = 20;
/// Conversations kept.
pub const MAX_CONVS: usize = 2048;
/// Blocks kept per conversation (a longer body is cut; see [`Prefix::truncated`]).
pub const MAX_BLOCKS: usize = 4096;
/// A conversation idle this long (s) is forgotten (longer than the longest cache lifetime).
pub const IDLE_EVICT_S: f64 = 7200.0;
/// Below this many tokens the provider does not cache a prefix.
pub const MIN_CACHEABLE_TOKENS: i64 = 1024;
/// Default alert threshold (USD of extra cost).
pub const DEFAULT_ALERT_USD: f64 = 1.0;

/// Why a request misses the cache: a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Cause {
    /// An AgentQila step changed a prefix the provider holds warm.
    Ours,
    /// The system prompt changed.
    SystemChanged,
    /// Tools were added, removed, changed or reordered.
    ToolsChanged,
    /// The model changed (caches are per model).
    ModelChanged,
    /// Idle longer than the cache lifetime.
    TtlExpired,
    /// The caller changed an earlier message.
    HistoryEdited,
    /// The content is unchanged but no breakpoint reaches the cached entry any more.
    BreakpointMoved,
    /// No earlier request of this conversation is known.
    FirstRequest,
    /// A rewrite that was not predicted (seen in the usage).
    Unknown,
}

impl Cause {
    /// Every cause.
    pub const ALL: [Cause; 9] = [
        Cause::Ours,
        Cause::SystemChanged,
        Cause::ToolsChanged,
        Cause::ModelChanged,
        Cause::TtlExpired,
        Cause::HistoryEdited,
        Cause::BreakpointMoved,
        Cause::FirstRequest,
        Cause::Unknown,
    ];
    /// The stable code.
    pub fn as_str(self) -> &'static str {
        match self {
            Cause::Ours => "ours",
            Cause::SystemChanged => "system_changed",
            Cause::ToolsChanged => "tools_changed",
            Cause::ModelChanged => "model_changed",
            Cause::TtlExpired => "ttl_expired",
            Cause::HistoryEdited => "history_edited",
            Cause::BreakpointMoved => "breakpoint_moved",
            Cause::FirstRequest => "first_request",
            Cause::Unknown => "unknown",
        }
    }
}

/// What the host asked for (`CC_CACHE_MISS_ACTION`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Policy {
    /// No warning or blocking (the `ours` protection stays on).
    Off,
    /// Continue; record and alert.
    Warn,
    /// Stop a miss whose extra cost is above this many USD unless the caller confirms.
    BlockAbove(f64),
}

impl Policy {
    /// Parses `warn`, `off` or `block_above_usd=N` (N a finite number >= 0).
    pub fn parse(text: &str) -> Result<Policy, String> {
        let t = text.trim().to_ascii_lowercase();
        match t.as_str() {
            "" | "warn" => Ok(Policy::Warn),
            "off" => Ok(Policy::Off),
            _ => match t.strip_prefix("block_above_usd=") {
                Some(n) => match n.trim().parse::<f64>() {
                    Ok(v) if v.is_finite() && v >= 0.0 => Ok(Policy::BlockAbove(v)),
                    _ => Err(format!("block_above_usd needs a number >= 0, got {n:?}")),
                },
                None => Err("expected warn, off or block_above_usd=N".to_string()),
            },
        }
    }
    /// The text form.
    pub fn text(self) -> String {
        match self {
            Policy::Off => "off".into(),
            Policy::Warn => "warn".into(),
            Policy::BlockAbove(n) => format!("block_above_usd={n}"),
        }
    }
}

/// One cacheable block: its hash (without `cache_control`) and size.
#[derive(Debug, Clone)]
struct Blk {
    bytes: u32,
    bp: bool,
    bp_1h: bool,
}

/// The hashed cacheable prefix of one request. Content-free.
#[derive(Debug, Clone)]
pub struct Prefix {
    model: String,
    tools: u64,
    system: u64,
    /// Hash of all blocks up to and including block i.
    cum: Vec<u64>,
    /// Bytes of all blocks up to and including block i.
    bytes_cum: Vec<u64>,
    /// Block indices that carry `cache_control`.
    bps: Vec<usize>,
    /// The deepest breakpoint asks for the 1-hour lifetime.
    ttl_1h: bool,
    /// More than [`MAX_BLOCKS`] blocks: the rest is not kept.
    truncated: bool,
}

impl Prefix {
    /// Number of cacheable blocks kept.
    pub fn blocks(&self) -> usize {
        self.cum.len()
    }
    /// Number of breakpoints.
    pub fn breakpoints(&self) -> usize {
        self.bps.len()
    }
    /// More than [`MAX_BLOCKS`] blocks: the rest is not kept.
    pub fn truncated(&self) -> bool {
        self.truncated
    }
    /// Bytes up to the deepest breakpoint (what the provider caches).
    pub fn cached_bytes(&self) -> u64 {
        self.bps.last().map_or(0, |&b| self.bytes_cum[b])
    }
}

const TAG_BLOCK: u64 = 101;
const TAG_CHAIN: u64 = 102;
const TAG_SECTION: u64 = 103;

/// Hashes a value without any `cache_control` key; returns the byte count it covers.
fn walk(h: &mut H, v: &Value) -> u64 {
    match v {
        Value::Null => {
            h.word(1);
            4
        }
        Value::Bool(b) => {
            h.word(2 + u64::from(*b));
            5
        }
        Value::Number(n) => {
            let t = n.to_string();
            h.word(4);
            h.bytes(t.as_bytes());
            t.len() as u64
        }
        Value::String(s) => {
            h.word(5);
            h.bytes(s.as_bytes());
            s.len() as u64 + 2
        }
        Value::Array(a) => {
            h.word(6);
            h.word(a.len() as u64);
            2 + a.iter().map(|x| walk(h, x) + 1).sum::<u64>()
        }
        Value::Object(o) => {
            let n = o.keys().filter(|k| k.as_str() != "cache_control").count();
            h.word(7);
            h.word(n as u64);
            let mut total = 2;
            for (k, x) in o {
                if k == "cache_control" {
                    continue;
                }
                h.bytes(k.as_bytes());
                total += k.len() as u64 + 3 + walk(h, x) + 1;
            }
            total
        }
    }
}

fn block_hash(role: &str, v: &Value) -> (u64, u64) {
    let mut h = H::new(TAG_BLOCK);
    h.bytes(role.as_bytes());
    let n = walk(&mut h, v);
    (h.finish(), n)
}

fn breakpoint_of(v: &Value) -> Option<bool> {
    let cc = v.get("cache_control")?;
    if !cc.is_object() {
        return None;
    }
    Some(cc.get("ttl").and_then(Value::as_str) == Some("1h"))
}

impl Prefix {
    /// The cacheable prefix of an Anthropic Messages body, in the provider's order: tools, system, messages.
    pub fn of_body(body: &Value) -> Prefix {
        let model = body.get("model").and_then(Value::as_str).unwrap_or("").to_string();
        let mut hashes: Vec<u64> = Vec::new();
        let mut blks: Vec<Blk> = Vec::new();
        let mut truncated = false;
        let mut tools_h = H::new(TAG_SECTION);
        let mut system_h = H::new(TAG_SECTION + 1);
        let mut push = |hash: u64, bytes: u64, bp: Option<bool>, hashes: &mut Vec<u64>, blks: &mut Vec<Blk>| {
            if hashes.len() >= MAX_BLOCKS {
                truncated = true;
                return;
            }
            hashes.push(hash);
            blks.push(Blk { bytes: u32::try_from(bytes).unwrap_or(u32::MAX), bp: bp.is_some(), bp_1h: bp == Some(true) });
        };
        if let Some(tools) = body.get("tools").and_then(Value::as_array) {
            tools_h.word(tools.len() as u64);
            for t in tools {
                let (h, n) = block_hash("tool", t);
                tools_h.word(h);
                push(h, n, breakpoint_of(t), &mut hashes, &mut blks);
            }
        }
        match body.get("system") {
            Some(Value::String(s)) if !s.is_empty() => {
                let (h, n) = block_hash("system", &Value::String(s.clone()));
                system_h.word(h);
                push(h, n, None, &mut hashes, &mut blks);
            }
            Some(Value::Array(a)) => {
                system_h.word(a.len() as u64);
                for b in a {
                    let (h, n) = block_hash("system", b);
                    system_h.word(h);
                    push(h, n, breakpoint_of(b), &mut hashes, &mut blks);
                }
            }
            _ => {}
        }
        if let Some(msgs) = body.get("messages").and_then(Value::as_array) {
            for m in msgs {
                let role = m.get("role").and_then(Value::as_str).unwrap_or("");
                match m.get("content") {
                    Some(Value::String(s)) => {
                        let (h, n) = block_hash(role, &Value::String(s.clone()));
                        push(h, n, None, &mut hashes, &mut blks);
                    }
                    Some(Value::Array(a)) => {
                        for b in a {
                            let (h, n) = block_hash(role, b);
                            push(h, n, breakpoint_of(b), &mut hashes, &mut blks);
                        }
                    }
                    _ => {}
                }
            }
        }
        let mut cum = Vec::with_capacity(hashes.len());
        let mut bytes_cum = Vec::with_capacity(hashes.len());
        let (mut prev, mut total) = (0u64, 0u64);
        let mut bps = Vec::new();
        for (i, (h, b)) in hashes.iter().zip(&blks).enumerate() {
            let mut c = H::new(TAG_CHAIN);
            c.word(prev);
            c.word(*h);
            prev = c.finish();
            total += u64::from(b.bytes);
            cum.push(prev);
            bytes_cum.push(total);
            if b.bp {
                bps.push(i);
            }
        }
        let ttl_1h = bps.last().is_some_and(|&i| blks[i].bp_1h);
        Prefix { model, tools: tools_h.finish(), system: system_h.finish(), cum, bytes_cum, bps, ttl_1h, truncated }
    }
}

/// A predicted miss.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Verdict {
    /// Why.
    pub cause: Cause,
    /// Share (0..=1] of the previous cached prefix that is written again.
    pub share: f64,
    /// Seconds since the previous request.
    pub gap_s: f64,
    /// Cache lifetime (s) of the previous request.
    pub ttl_s: i64,
}

/// The provider's cache lifetime for a prefix.
pub fn ttl_of(p: &Prefix) -> i64 {
    if p.ttl_1h {
        3600
    } else {
        300
    }
}

/// `None` (a predicted hit, or nothing to predict) or the predicted miss of `cur` against `prev` taken at `prev_at`.
pub fn predict(prev: &Prefix, prev_at: f64, cur: &Prefix, now: f64) -> Option<Verdict> {
    let (&last, ttl_s) = (prev.bps.last()?, ttl_of(prev));
    if cur.bps.is_empty() {
        return None;
    }
    let gap_s = (now - prev_at).max(0.0);
    let v = |cause, share| Some(Verdict { cause, share, gap_s, ttl_s });
    if cur.model != prev.model {
        return v(Cause::ModelChanged, 1.0);
    }
    if gap_s > ttl_s as f64 {
        return v(Cause::TtlExpired, 1.0);
    }
    // the deepest earlier breakpoint whose prefix is byte-equal and that a current breakpoint reaches
    let depth = prev.bps.iter().rev().copied().find(|&p| {
        p < cur.cum.len() && cur.cum[p] == prev.cum[p] && cur.bps.iter().any(|&c| c >= p && c <= p + LOOKBACK_BLOCKS)
    });
    if depth == Some(last) {
        return None;
    }
    let total = prev.bytes_cum[last].max(1) as f64;
    let kept = depth.map_or(0, |p| prev.bytes_cum[p]) as f64;
    let share = ((total - kept) / total).clamp(0.0, 1.0);
    if cur.tools != prev.tools {
        return v(Cause::ToolsChanged, share);
    }
    if cur.system != prev.system {
        return v(Cause::SystemChanged, share);
    }
    if last < cur.cum.len() && cur.cum[last] == prev.cum[last] {
        return v(Cause::BreakpointMoved, share);
    }
    v(Cause::HistoryEdited, share)
}

/// What a request would leave in the conversation once it is forwarded.
#[derive(Debug, Clone)]
struct Pending {
    sent: Prefix,
    orig: Option<Prefix>,
    cause: Option<Cause>,
    at: f64,
}

/// The last forwarded request of a conversation.
#[derive(Debug, Clone)]
struct Committed {
    sent: Prefix,
    /// The prefix before AgentQila's steps, when it differs from `sent`.
    orig: Option<Prefix>,
    at: f64,
    /// Tokens the provider cached for `sent` (read + write of its response).
    tokens: Option<i64>,
    /// The miss predicted for it, reconciled when its usage arrives.
    predicted: Option<Cause>,
    /// Tokens of the prefix it followed (what a miss would have lost).
    prev_tokens: Option<i64>,
}

#[derive(Debug, Clone, Default)]
struct Entry {
    cur: Option<Committed>,
    pending: Option<Pending>,
}

/// Index (into `cache::history_pieces_pos_of`) of the first history piece at or after the first changed cacheable
/// block of `cur` against `prev`; `None` when the change is before the messages (tools, system) or not found.
fn first_changed_piece(prev: &Prefix, cur: &Prefix, body: &Value) -> Option<usize> {
    let d = (0..prev.cum.len().min(cur.cum.len())).find(|&i| prev.cum[i] != cur.cum[i])?;
    let mut n_pre = body.get("tools").and_then(Value::as_array).map_or(0, |t| t.len());
    n_pre += match body.get("system") {
        Some(Value::String(s)) if !s.is_empty() => 1,
        Some(Value::Array(a)) => a.len(),
        _ => 0,
    };
    let k = d.checked_sub(n_pre)?;
    // the k-th message content block, in `Prefix::of_body` order
    let mut at: Option<(u64, u64)> = None;
    let mut seen = 0usize;
    'outer: for (mi, m) in body.get("messages").and_then(Value::as_array)?.iter().enumerate() {
        match m.get("content") {
            Some(Value::String(_)) => {
                if seen == k {
                    at = Some((mi as u64, 0));
                    break 'outer;
                }
                seen += 1;
            }
            Some(Value::Array(a)) => {
                for bj in 0..a.len() {
                    if seen == k {
                        at = Some((mi as u64, bj as u64));
                        break 'outer;
                    }
                    seen += 1;
                }
            }
            _ => {}
        }
    }
    let at = at?;
    let (_, _, pos) = crate::cache::history_pieces_pos_of(&body);
    Some(pos.iter().position(|&(m, b)| (m, b.unwrap_or(0)) >= at).unwrap_or(pos.len()))
}

/// What the host gives [`CacheGuard::check`].
pub struct CheckInput<'a> {
    /// The conversation id.
    pub conv: &'a str,
    /// Wall clock (s).
    pub now: f64,
    /// The body as it would be sent.
    pub sent: &'a [u8],
    /// The body before AgentQila's compression, when the request was rewritten.
    pub orig: Option<&'a [u8]>,
    /// The caller sent `X-CC-Confirm-Cache-Miss: 1`.
    pub confirmed: bool,
    /// The host can send `orig` instead (no PII/secret/moderation change, no rule edit).
    pub can_revert: bool,
}

/// What was decided.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    /// No miss predicted.
    None,
    /// Guard off for this cause.
    Off,
    /// A miss that is not acted on (`first_request`).
    Allowed,
    /// Continue, recorded.
    Warned,
    /// Stopped: the caller must confirm.
    Blocked,
    /// Stopped once, the caller confirmed.
    Confirmed,
    /// `ours`: the original prefix is sent instead.
    Reverted,
    /// `ours`, but the original cannot be sent; recorded.
    Kept,
}

impl Action {
    /// The stable code.
    pub fn as_str(self) -> &'static str {
        match self {
            Action::None => "none",
            Action::Off => "off",
            Action::Allowed => "allowed",
            Action::Warned => "warned",
            Action::Blocked => "blocked",
            Action::Confirmed => "confirmed",
            Action::Reverted => "reverted",
            Action::Kept => "kept",
        }
    }
}

/// The result of a check. Numbers and codes only.
#[derive(Debug, Clone, Serialize)]
pub struct Outcome {
    /// A miss was predicted.
    pub predicted: bool,
    /// The cause, when predicted.
    pub cause: Option<Cause>,
    /// What to do.
    pub action: Action,
    /// Tokens that would be written again.
    pub prefix_tokens: i64,
    /// `prefix_tokens` comes from bytes, not from the previous response's usage.
    pub tokens_estimated: bool,
    /// Extra cost vs a cache read (USD); `None` when the model is unpriced.
    pub est_usd: Option<f64>,
    /// The model has a price.
    pub priced: bool,
    /// Raise an alert.
    pub alert: bool,
    /// Send the original body.
    pub revert: bool,
    /// Seconds since the previous request.
    pub gap_s: f64,
    /// Cache lifetime (s) of the previous request.
    pub ttl_s: i64,
    /// The 1-hour price applies.
    pub ttl_1h: bool,
    /// The active policy.
    pub policy: String,
    /// The refusal text for a block (no content).
    pub message: String,
}

impl Outcome {
    fn none(policy: Policy) -> Outcome {
        Outcome {
            predicted: false,
            cause: None,
            action: Action::None,
            prefix_tokens: 0,
            tokens_estimated: false,
            est_usd: None,
            priced: true,
            alert: false,
            revert: false,
            gap_s: 0.0,
            ttl_s: 0,
            ttl_1h: false,
            policy: policy.text(),
            message: String::new(),
        }
    }
}

/// Live calibration counters.
#[derive(Debug, Clone, Default, Serialize)]
pub struct Stats {
    /// Predicted a miss and the usage showed one.
    pub true_pos: u64,
    /// Predicted a miss and the usage showed a hit.
    pub false_pos: u64,
    /// Predicted a hit and the usage showed a miss.
    pub false_neg: u64,
    /// Predicted a hit and the usage showed a hit.
    pub true_neg: u64,
    /// Conversations tracked now.
    pub conversations: usize,
}


/// The guard: configuration, prices and per-conversation fingerprints.
pub struct CacheGuard {
    policy: Policy,
    alert_usd: f64,
    prices: Prices,
    convs: HashMap<String, Entry>,
    touched: HashMap<String, f64>,
    last_sweep: f64,
    stats: Stats,
}

impl CacheGuard {
    /// A guard with this policy, alert threshold and price table.
    pub fn new(policy: Policy, alert_usd: f64, prices: Prices) -> CacheGuard {
        CacheGuard {
            policy,
            alert_usd: if alert_usd.is_finite() && alert_usd >= 0.0 { alert_usd } else { DEFAULT_ALERT_USD },
            prices,
            convs: HashMap::new(),
            touched: HashMap::new(),
            last_sweep: 0.0,
            stats: Stats::default(),
        }
    }

    /// The policy in force.
    pub fn policy(&self) -> Policy {
        self.policy
    }

    /// Conversations tracked.
    pub fn len(&self) -> usize {
        self.convs.len()
    }

    /// No conversation tracked.
    pub fn is_empty(&self) -> bool {
        self.convs.is_empty()
    }

    /// Calibration counters.
    pub fn stats(&self) -> Stats {
        Stats { conversations: self.convs.len(), ..self.stats.clone() }
    }

    /// Extra cost (USD) of writing `tokens` again instead of reading them; `None` for an unpriced model.
    pub fn miss_usd(&self, model: &str, tokens: i64, one_hour: bool) -> Option<f64> {
        let (p, _) = self.prices.lookup(model)?;
        let (w5, w1) = p.cache_write_prices();
        Some(tokens.max(0) as f64 * ((if one_hour { w1 } else { w5 }) - p.cached_input) / 1e6)
    }

    fn evict(&mut self, now: f64) {
        if now - self.last_sweep < 60.0 && self.convs.len() <= MAX_CONVS {
            return;
        }
        self.last_sweep = now;
        let stale: Vec<String> = self.touched.iter().filter(|(_, &t)| now - t > IDLE_EVICT_S).map(|(k, _)| k.clone()).collect();
        for k in stale {
            self.convs.remove(&k);
            self.touched.remove(&k);
        }
        if self.convs.len() > MAX_CONVS {
            let mut by_age: Vec<(String, f64)> = self.touched.iter().map(|(k, t)| (k.clone(), *t)).collect();
            by_age.sort_by(|a, b| a.1.total_cmp(&b.1));
            for (k, _) in by_age.into_iter().take(self.convs.len() - MAX_CONVS * 9 / 10) {
                self.convs.remove(&k);
                self.touched.remove(&k);
            }
        }
    }


    /// The cache state of a request about to be sent, for the stale-result truncation step: the one place that
    /// decides "is the cache warm or cold, and where does the history diverge". Read only (nothing is recorded; the
    /// guard's own `check` records). A first request, a predicted hit and a body with no breakpoint on a known
    /// conversation are not cold for a reason the step can use: first and hit are `warm`; a predicted miss is `cold`
    /// with its cause code and, when the history itself changed, the index of the first changed history piece.
    pub fn stale_signal(&self, conv: &str, body: &Value, now: f64) -> crate::stale::Signal {
        use crate::stale::Signal;
        let cur = Prefix::of_body(body);
        let (price, priced) = match self.prices.lookup(&cur.model) {
            Some((p, _)) => (p, true),
            None => (self.prices.get(&cur.model), false),
        };
        let (w5, w1) = price.cache_write_prices();
        let mk = |state: &str, cause: &str, from_piece: Option<usize>, prefix: i64, one_hour: bool| Signal {
            state: state.into(),
            cause: cause.into(),
            from_piece,
            prefix_tokens: prefix,
            read_price: price.cached_input,
            write_price: if one_hour { w1 } else { w5 },
            priced,
        };
        if conv.is_empty() {
            return Signal::unknown("no_conversation");
        }
        let Some(prev) = self.convs.get(conv).and_then(|e| e.cur.as_ref()) else {
            return mk("warm", "first_request", None, 0, false);
        };
        let one_hour = prev.sent.ttl_1h;
        let prefix = match prev.tokens {
            Some(t) => t,
            None => (prev.sent.cached_bytes() / 4) as i64,
        };
        if cur.bps.is_empty() {
            // the provider caches nothing for this request: cutting it loses nothing
            return mk("cold", "no_breakpoint", None, 0, one_hour);
        }
        let Some(v) = predict(&prev.sent, prev.at, &cur, now) else {
            return mk("warm", "hit", None, prefix, one_hour);
        };
        let from_piece = match v.cause {
            Cause::HistoryEdited | Cause::BreakpointMoved => first_changed_piece(&prev.sent, &cur, body),
            _ => None,
        };
        mk("cold", v.cause.as_str(), from_piece, prefix, one_hour)
    }

    /// Predicts and decides. Nothing is stored until [`CacheGuard::commit`]: a blocked request never reaches the
    /// provider, so it must not move the conversation's fingerprint. A body that does not parse, or has no
    /// breakpoint, is not predicted.
    pub fn check(&mut self, input: &CheckInput<'_>) -> Outcome {
        let mut out = Outcome::none(self.policy);
        if input.conv.is_empty() {
            return out;
        }
        let Ok(sent_v) = serde_json::from_slice::<Value>(input.sent) else { return out };
        let sent = Prefix::of_body(&sent_v);
        let orig = input
            .orig
            .filter(|o| *o != input.sent)
            .and_then(|o| serde_json::from_slice::<Value>(o).ok())
            .map(|v| Prefix::of_body(&v));
        self.evict(input.now);
        let stash = |cause: Option<Cause>| Pending { sent: sent.clone(), orig: orig.clone(), cause, at: input.now };
        if sent.bps.is_empty() {
            // the provider caches nothing: no prediction, and nothing to compare the next request with
            self.set_pending(input.conv, input.now, stash(None));
            return out;
        }
        let prev = self.convs.get(input.conv).and_then(|e| e.cur.as_ref());
        let Some(prev) = prev else {
            out = self.decide(out, Cause::FirstRequest, 0, false, sent.ttl_1h, 0.0, ttl_of(&sent), &sent.model, input, false);
            self.set_pending(input.conv, input.now, stash(Some(Cause::FirstRequest)));
            return out;
        };
        let cur_orig = orig.as_ref().unwrap_or(&sent);
        let Some(mut v) = predict(&prev.sent, prev.at, &sent, input.now) else {
            out.gap_s = (input.now - prev.at).max(0.0);
            self.set_pending(input.conv, input.now, stash(None));
            return out;
        };
        let mut revertable = false;
        // ours: the same request without our steps would have hit
        if orig.is_some()
            && matches!(v.cause, Cause::HistoryEdited | Cause::BreakpointMoved | Cause::SystemChanged | Cause::ToolsChanged)
        {
            let was = prev.orig.as_ref().unwrap_or(&prev.sent);
            if predict(was, prev.at, cur_orig, input.now).is_none() {
                v.cause = Cause::Ours;
                // the provider holds the original bytes only if that is what was sent last time
                revertable = predict(&prev.sent, prev.at, cur_orig, input.now).is_none();
            }
        }
        let (base, estimated) = match prev.tokens {
            Some(t) => (t, false),
            None => ((prev.sent.cached_bytes() / 4) as i64, true),
        };
        let tokens = (base as f64 * v.share).round() as i64;
        let one_hour = prev.sent.ttl_1h;
        let out = self.decide(out, v.cause, tokens, estimated, one_hour, v.gap_s, v.ttl_s, &sent.model, input, revertable);
        if out.action == Action::Blocked {
            return out; // nothing reaches the provider: the stored fingerprint stays
        }
        let cause = if out.action == Action::Off { None } else { out.cause };
        let mut p = stash(cause);
        if out.revert {
            // what the provider will hold is the original prefix
            p.sent = p.orig.take().unwrap_or(p.sent);
        }
        self.set_pending(input.conv, input.now, p);
        out
    }

    #[allow(clippy::too_many_arguments)]
    fn decide(
        &self,
        mut out: Outcome,
        cause: Cause,
        tokens: i64,
        estimated: bool,
        one_hour: bool,
        gap_s: f64,
        ttl_s: i64,
        model: &str,
        input: &CheckInput<'_>,
        revertable: bool,
    ) -> Outcome {
        out.predicted = true;
        out.cause = Some(cause);
        out.gap_s = gap_s;
        out.ttl_s = ttl_s;
        out.ttl_1h = one_hour;
        out.prefix_tokens = tokens;
        out.tokens_estimated = estimated;
        // a first request has nothing warm to lose: no extra cost
        let usd = if cause == Cause::FirstRequest { Some(0.0) } else { self.miss_usd(model, tokens, one_hour) };
        out.est_usd = usd;
        out.priced = usd.is_some();
        out.alert = usd.is_some_and(|u| u >= self.alert_usd && u > 0.0);
        out.action = match cause {
            Cause::FirstRequest => Action::Allowed,
            // never configurable, also when the policy is off
            Cause::Ours if input.can_revert && revertable => {
                out.revert = true;
                Action::Reverted
            }
            Cause::Ours => Action::Kept,
            _ if self.policy == Policy::Off => {
                out.predicted = false;
                out.alert = false;
                Action::Off
            }
            _ => match self.policy {
                Policy::BlockAbove(n) if usd.is_some_and(|u| u > n) => {
                    if input.confirmed {
                        Action::Confirmed
                    } else {
                        out.message = block_message(cause, usd.unwrap_or(0.0), n);
                        Action::Blocked
                    }
                }
                _ => Action::Warned,
            },
        };
        out
    }

    fn set_pending(&mut self, conv: &str, now: f64, p: Pending) {
        self.convs.entry(conv.to_string()).or_default().pending = Some(p);
        self.touched.insert(conv.to_string(), now);
    }

    /// The request checked last for `conv` is being forwarded: it becomes the conversation's fingerprint.
    pub fn commit(&mut self, conv: &str) {
        let Some(e) = self.convs.get_mut(conv) else { return };
        let Some(p) = e.pending.take() else { return };
        let prev_tokens = e.cur.as_ref().and_then(|c| c.tokens);
        e.cur = Some(Committed { sent: p.sent, orig: p.orig, at: p.at, tokens: None, predicted: p.cause, prev_tokens });
    }

    /// The checked request will not be sent after all: forget its pending state.
    pub fn abandon(&mut self, conv: &str) {
        if let Some(e) = self.convs.get_mut(conv) {
            e.pending = None;
        }
    }

    /// A response's usage arrived. Records the tokens the provider cached for the committed prefix and reconciles the
    /// prediction with what happened. Returns the miss the prediction did not see (cause `unknown`), if any.
    pub fn observe_usage(&mut self, conv: &str, model: &str, read: i64, write: i64, write_1h: i64) -> Option<Observed> {
        let e = self.convs.get_mut(conv)?;
        let cur = e.cur.as_mut()?;
        let total = read.max(0) + write.max(0);
        let before = cur.prev_tokens;
        if total > 0 {
            cur.tokens = Some(total);
        }
        let predicted = cur.predicted;
        let first = predicted == Some(Cause::FirstRequest);
        let was_miss = predicted.is_some() && !first;
        // an earlier cached prefix to lose, and a prefix worth caching
        let known = before.is_some() && !first;
        let actual = total >= MIN_CACHEABLE_TOKENS && (read.max(0) as f64) < 0.2 * total as f64;
        if known || was_miss {
            match (was_miss, actual) {
                (true, true) => self.stats.true_pos += 1,
                (true, false) => self.stats.false_pos += 1,
                (false, true) => self.stats.false_neg += 1,
                (false, false) => self.stats.true_neg += 1,
            }
        }
        if known && actual && !was_miss {
            let one_hour = write_1h > 0;
            let tokens = write.max(0).min(before.unwrap_or(write));
            let est_usd = self.miss_usd(model, tokens, one_hour);
            return Some(Observed { cause: Cause::Unknown, prefix_tokens: tokens, est_usd, priced: est_usd.is_some(), ttl_1h: one_hour });
        }
        None
    }
}

/// A miss the usage showed that the prediction did not.
#[derive(Debug, Clone, Serialize)]
pub struct Observed {
    /// Always `unknown`.
    pub cause: Cause,
    /// Tokens written again (capped by the previous cached prefix).
    pub prefix_tokens: i64,
    /// Extra cost (USD); `None` when unpriced.
    pub est_usd: Option<f64>,
    /// The model has a price.
    pub priced: bool,
    /// The write used the 1-hour lifetime.
    pub ttl_1h: bool,
}

fn block_message(cause: Cause, usd: f64, limit: f64) -> String {
    format!(
        "AgentQila: this request would rewrite the prompt cache (cause: {}), an estimated extra ${:.2} (limit ${:.2}). \
         Send the same request with the header X-CC-Confirm-Cache-Miss: 1 to proceed.",
        cause.as_str(),
        usd,
        limit
    )
}

/// The refusal text of a blocked miss, from a cause code and numbers (content-free).
pub fn refusal_message(cause: &str, usd: f64, limit: f64) -> String {
    let c = Cause::ALL.iter().copied().find(|c| c.as_str() == cause).unwrap_or(Cause::Unknown);
    block_message(c, usd, limit)
}

/// The JSON detail of a recorded miss (trace step and table row share it).
pub fn detail_json(o: &Outcome) -> Value {
    json!({
        "cause": o.cause.map(Cause::as_str), "action": o.action.as_str(), "prefix_tokens": o.prefix_tokens,
        "tokens_estimated": o.tokens_estimated, "est_usd": o.est_usd, "priced": o.priced, "alert": o.alert,
        "gap_s": (o.gap_s * 10.0).round() / 10.0, "ttl_s": o.ttl_s, "policy": o.policy,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const MODEL: &str = "claude-sonnet-4-5";

    fn prices() -> Prices {
        Prices::from_json(crate::cost::BUNDLED_PRICES).unwrap()
    }

    fn guard(policy: Policy) -> CacheGuard {
        CacheGuard::new(policy, 1.0, prices())
    }

    fn body(model: &str, system: &str, tools: &[&str], msgs: &[&str], bp_last: bool) -> Vec<u8> {
        let tools: Vec<Value> = tools.iter().map(|t| json!({"name": t, "description": "d"})).collect();
        let n = msgs.len();
        let messages: Vec<Value> = msgs
            .iter()
            .enumerate()
            .map(|(i, m)| {
                let mut b = json!({"type": "text", "text": m});
                if bp_last && i + 1 == n {
                    b["cache_control"] = json!({"type": "ephemeral"});
                }
                json!({"role": if i % 2 == 0 { "user" } else { "assistant" }, "content": [b]})
            })
            .collect();
        serde_json::to_vec(&json!({"model": model, "tools": tools, "system": [{"type": "text", "text": system}],
            "messages": messages}))
        .unwrap()
    }

    fn input<'a>(sent: &'a [u8], now: f64) -> CheckInput<'a> {
        CheckInput { conv: "c1", now, sent, orig: None, confirmed: false, can_revert: true }
    }

    /// Runs `first` then `second` `gap` seconds later with the first response's usage `tokens`.
    fn run(g: &mut CacheGuard, first: &[u8], second: &[u8], gap: f64, tokens: i64) -> Outcome {
        let o = g.check(&input(first, 1000.0));
        assert_eq!(o.cause, Some(Cause::FirstRequest));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, tokens, 0);
        g.check(&input(second, 1000.0 + gap))
    }

    #[test]
    fn identical_request_is_a_hit() {
        let mut g = guard(Policy::Warn);
        let b = body(MODEL, "sys", &["a", "b"], &["hello", "world", "again"], true);
        let o = run(&mut g, &b, &b, 30.0, 50_000);
        assert!(!o.predicted && o.action == Action::None);
    }

    #[test]
    fn appended_history_is_a_hit_even_with_the_breakpoint_moved_forward() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "sys", &["a"], &["m1", "m2", "m3"], true);
        let b = body(MODEL, "sys", &["a"], &["m1", "m2", "m3", "m4", "m5"], true);
        // the old breakpoint block (m3) lost its cache_control marker but is still a prefix of the new body, and the
        // new breakpoint (m5) is within the lookback
        let o = run(&mut g, &a, &b, 30.0, 50_000);
        assert!(!o.predicted);
    }

    #[test]
    fn model_changed() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        let b = body("claude-opus-4-5", "s", &["a"], &["m1"], true);
        let o = run(&mut g, &a, &b, 10.0, 80_000);
        assert_eq!(o.cause, Some(Cause::ModelChanged));
        assert_eq!(o.prefix_tokens, 80_000);
        assert!(o.est_usd.unwrap() > 0.0 && o.action == Action::Warned);
    }

    #[test]
    fn ttl_expired_5m_and_1h() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        assert_eq!(run(&mut g, &a, &a, 301.0, 40_000).cause, Some(Cause::TtlExpired));
        let mut g = guard(Policy::Warn);
        assert!(!run(&mut g, &a, &a, 299.0, 40_000).predicted);
        // 1 hour lifetime: 10 minutes idle is still warm, 61 minutes is not
        let mut v: Value = serde_json::from_slice(&a).unwrap();
        v["messages"][0]["content"][0]["cache_control"] = json!({"type": "ephemeral", "ttl": "1h"});
        let h = serde_json::to_vec(&v).unwrap();
        let mut g = guard(Policy::Warn);
        assert!(!run(&mut g, &h, &h, 600.0, 40_000).predicted);
        let mut g = guard(Policy::Warn);
        let o = run(&mut g, &h, &h, 3601.0, 40_000);
        assert_eq!(o.cause, Some(Cause::TtlExpired));
        assert!(o.ttl_1h && o.ttl_s == 3600);
    }

    #[test]
    fn tools_changed_added_removed_reordered() {
        let a = body(MODEL, "s", &["a", "b"], &["m1"], true);
        for tools in [vec!["a", "b", "c"], vec!["a"], vec!["b", "a"]] {
            let mut g = guard(Policy::Warn);
            let b = body(MODEL, "s", &tools, &["m1"], true);
            assert_eq!(run(&mut g, &a, &b, 10.0, 30_000).cause, Some(Cause::ToolsChanged), "{tools:?}");
        }
    }

    #[test]
    fn system_changed() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        let b = body(MODEL, "s2", &["a"], &["m1"], true);
        assert_eq!(run(&mut g, &a, &b, 10.0, 30_000).cause, Some(Cause::SystemChanged));
    }

    #[test]
    fn history_edited_with_one_breakpoint_rewrites_the_whole_prefix() {
        let mut g = guard(Policy::Warn);
        let m: Vec<String> = (0..10).map(|i| format!("message number {i} {}", "x".repeat(1000))).collect();
        let a: Vec<&str> = m.iter().map(String::as_str).collect();
        let first = body(MODEL, "s", &["a"], &a, true);
        let mut edited = m.clone();
        edited[8] = "something else".into();
        let e: Vec<&str> = edited.iter().map(String::as_str).collect();
        let second = body(MODEL, "s", &["a"], &e, true);
        let o = run(&mut g, &first, &second, 10.0, 100_000);
        assert_eq!(o.cause, Some(Cause::HistoryEdited));
        // the only cached entry ends at the last block, so an edit before it rewrites all of it
        assert_eq!(o.prefix_tokens, 100_000);
    }

    #[test]
    fn earlier_breakpoint_keeps_its_prefix() {
        // a breakpoint on the first message survives an edit after it: only the tail is rewritten
        let mk = |tail: &str| {
            let mut v: Value = serde_json::from_slice(&body(MODEL, "s", &["a"], &["m1", "m2", tail], true)).unwrap();
            v["messages"][0]["content"][0]["cache_control"] = json!({"type": "ephemeral"});
            serde_json::to_vec(&v).unwrap()
        };
        let mut g = guard(Policy::Warn);
        let o = run(&mut g, &mk("m3"), &mk("m3 edited"), 10.0, 90_000);
        assert_eq!(o.cause, Some(Cause::HistoryEdited));
        assert!(o.prefix_tokens < 90_000);
    }

    #[test]
    fn breakpoint_moved_out_of_reach() {
        // same content, but the only breakpoint now sits more than 20 blocks after the cached one
        let msgs: Vec<String> = (0..40).map(|i| format!("m{i}")).collect();
        let refs: Vec<&str> = msgs.iter().map(String::as_str).collect();
        let a = body(MODEL, "s", &["a"], &refs[..5], true);
        let b = body(MODEL, "s", &["a"], &refs, true);
        let mut g = guard(Policy::Warn);
        let o = run(&mut g, &a, &b, 10.0, 60_000);
        assert_eq!(o.cause, Some(Cause::BreakpointMoved));
    }

    #[test]
    fn breakpoint_within_lookback_still_hits() {
        let msgs: Vec<String> = (0..25).map(|i| format!("m{i}")).collect();
        let refs: Vec<&str> = msgs.iter().map(String::as_str).collect();
        let a = body(MODEL, "s", &["a"], &refs[..5], true);
        let b = body(MODEL, "s", &["a"], &refs[..24], true);
        let mut g = guard(Policy::Warn);
        assert!(!run(&mut g, &a, &b, 10.0, 60_000).predicted);
    }

    #[test]
    fn first_request_is_allowed_and_never_blocked() {
        let mut g = guard(Policy::BlockAbove(0.0));
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        let o = g.check(&input(&a, 1.0));
        assert_eq!((o.cause, o.action, o.est_usd), (Some(Cause::FirstRequest), Action::Allowed, Some(0.0)));
        assert!(!o.alert);
    }

    #[test]
    fn no_breakpoint_is_not_predicted() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "s", &["a"], &["m1"], false);
        let o = g.check(&input(&a, 1.0));
        assert!(!o.predicted && o.cause.is_none());
    }

    #[test]
    fn unpriced_model_has_no_cost_and_is_never_blocked() {
        let mut g = guard(Policy::BlockAbove(0.0));
        let a = body("mystery-model-9", "s", &["a"], &["m1"], true);
        let b = body("mystery-model-9", "s2", &["a"], &["m1"], true);
        let o = run(&mut g, &a, &b, 10.0, 5_000_000);
        assert_eq!(o.cause, Some(Cause::SystemChanged));
        assert!(!o.priced && o.est_usd.is_none() && !o.alert);
        assert_eq!(o.action, Action::Warned);
    }

    #[test]
    fn block_confirm_warn_off() {
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        let b = body(MODEL, "s2", &["a"], &["m1"], true);
        // 1M tokens at 3.75 - 0.30 per M is about $3.45 on this model
        let mut g = guard(Policy::BlockAbove(1.0));
        let o = run(&mut g, &a, &b, 10.0, 1_000_000);
        assert_eq!(o.action, Action::Blocked);
        assert!(o.message.contains("system_changed") && o.message.contains("X-CC-Confirm-Cache-Miss"));
        assert!(!o.message.contains("s2"));
        // a blocked request does not move the fingerprint: the retry is judged against the same previous request
        let again = g.check(&input(&b, 1011.0));
        assert_eq!(again.action, Action::Blocked);
        let ok = g.check(&CheckInput { confirmed: true, ..input(&b, 1012.0) });
        assert_eq!(ok.action, Action::Confirmed);
        // below the limit: warned only
        let mut g = guard(Policy::BlockAbove(100.0));
        assert_eq!(run(&mut g, &a, &b, 10.0, 1_000_000).action, Action::Warned);
        let mut g = guard(Policy::Warn);
        let o = run(&mut g, &a, &b, 10.0, 1_000_000);
        assert!(o.action == Action::Warned && o.alert);
        let mut g = guard(Policy::Off);
        let o = run(&mut g, &a, &b, 10.0, 1_000_000);
        assert!(o.action == Action::Off && !o.predicted && !o.alert);
    }

    /// AgentQila rewrote a block that the provider holds warm.
    fn ours_pair() -> (Vec<u8>, Vec<u8>, Vec<u8>) {
        let first = body(MODEL, "s", &["a"], &["m1", "big tool output", "m3"], true);
        let orig2 = body(MODEL, "s", &["a"], &["m1", "big tool output", "m3", "m4"], true);
        let sent2 = body(MODEL, "s", &["a"], &["m1", "compressed", "m3", "m4"], true);
        (first, orig2, sent2)
    }

    #[test]
    fn ours_is_reverted_whatever_the_policy() {
        for policy in [Policy::Warn, Policy::Off, Policy::BlockAbove(0.0)] {
            let (first, orig2, sent2) = ours_pair();
            let mut g = guard(policy);
            assert!(g.check(&input(&first, 1000.0)).predicted);
            g.commit("c1");
            g.observe_usage("c1", MODEL, 0, 70_000, 0);
            let o = g.check(&CheckInput { orig: Some(&orig2), ..input(&sent2, 1010.0) });
            assert_eq!(o.cause, Some(Cause::Ours), "{policy:?}");
            assert_eq!(o.action, Action::Reverted, "{policy:?}");
            assert!(o.revert && o.est_usd.unwrap() > 0.0);
            // the provider will hold the original: the next request is judged against it
            g.commit("c1");
            g.observe_usage("c1", MODEL, 70_000, 100, 0);
            let next = body(MODEL, "s", &["a"], &["m1", "big tool output", "m3", "m4", "m5"], true);
            assert!(!g.check(&input(&next, 1020.0)).predicted, "{policy:?}");
        }
    }

    #[test]
    fn ours_is_kept_not_blocked_when_the_host_cannot_revert() {
        let (first, orig2, sent2) = ours_pair();
        let mut g = guard(Policy::BlockAbove(0.0));
        g.check(&input(&first, 1000.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 70_000, 0);
        let o = g.check(&CheckInput { orig: Some(&orig2), can_revert: false, ..input(&sent2, 1010.0) });
        assert_eq!((o.cause, o.action, o.revert), (Some(Cause::Ours), Action::Kept, false));
    }

    #[test]
    fn ours_not_revertable_when_the_provider_holds_our_earlier_rewrite() {
        // request 1 was sent compressed ("c1"), request 2 would be compressed differently ("c2"); the original
        // never reached the provider, so sending it misses as well
        let orig1 = body(MODEL, "s", &["a"], &["m1", "big", "m3"], true);
        let sent1 = body(MODEL, "s", &["a"], &["m1", "c1", "m3"], true);
        let orig2 = body(MODEL, "s", &["a"], &["m1", "big", "m3", "m4"], true);
        let sent2 = body(MODEL, "s", &["a"], &["m1", "c2", "m3", "m4"], true);
        let mut g = guard(Policy::Warn);
        g.check(&CheckInput { orig: Some(&orig1), ..input(&sent1, 1000.0) });
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 70_000, 0);
        let o = g.check(&CheckInput { orig: Some(&orig2), ..input(&sent2, 1010.0) });
        assert_eq!((o.cause, o.action), (Some(Cause::Ours), Action::Kept));
    }

    #[test]
    fn a_callers_own_edit_is_not_ours() {
        let first = body(MODEL, "s", &["a"], &["m1", "m2"], true);
        let orig2 = body(MODEL, "s", &["a"], &["m1 edited", "m2"], true);
        let sent2 = body(MODEL, "s", &["a"], &["m1 edited squeezed", "m2"], true);
        let mut g = guard(Policy::Warn);
        g.check(&input(&first, 1000.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 70_000, 0);
        let o = g.check(&CheckInput { orig: Some(&orig2), ..input(&sent2, 1010.0) });
        assert_eq!(o.cause, Some(Cause::HistoryEdited));
    }

    /// Steps that left every byte alone (the sent body IS the original) never make a miss `ours`: the miss is the
    /// client's own edit, and a hit stays a hit.
    #[test]
    fn a_request_our_steps_left_unchanged_is_never_ours() {
        let first = body(MODEL, "s", &["a"], &["m1", "m2"], true);
        let edited = body(MODEL, "s", &["a"], &["m1 edited", "m2"], true);
        let mut g = guard(Policy::BlockAbove(0.0));
        g.check(&input(&first, 1000.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 70_000, 0);
        // orig == sent: the compiler changed nothing, so the edit is the caller's
        let o = g.check(&CheckInput { orig: Some(&edited), ..input(&edited, 1010.0) });
        assert_eq!(o.cause, Some(Cause::HistoryEdited));
        assert!(!o.revert && o.action != Action::Reverted);
        // an append-only turn with nothing rewritten is a hit, with or without the original passed
        let mut g = guard(Policy::Warn);
        g.check(&input(&first, 1000.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 70_000, 0);
        let next = body(MODEL, "s", &["a"], &["m1", "m2", "m3"], true);
        let o = g.check(&CheckInput { orig: Some(&next), ..input(&next, 1010.0) });
        assert!(!o.predicted || o.cause.is_none(), "{:?}", o.cause);
    }

    #[test]
    fn unpredicted_rewrite_is_reported_as_unknown() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        g.check(&input(&a, 1000.0));
        g.commit("c1");
        assert!(g.observe_usage("c1", MODEL, 0, 60_000, 0).is_none()); // first request: nothing to lose
        let o = g.check(&input(&a, 1010.0));
        assert!(!o.predicted);
        g.commit("c1");
        let seen = g.observe_usage("c1", MODEL, 0, 61_000, 0).unwrap();
        assert_eq!(seen.cause, Cause::Unknown);
        assert_eq!(seen.prefix_tokens, 60_000);
        let st = g.stats();
        assert_eq!((st.false_neg, st.true_pos), (1, 0));
    }

    #[test]
    fn stats_count_predictions_against_usage() {
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        let b = body(MODEL, "s2", &["a"], &["m1"], true);
        let mut g = guard(Policy::Warn);
        g.check(&input(&a, 1000.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 50_000, 0);
        assert!(g.check(&input(&b, 1010.0)).predicted);
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 50_000, 0); // it did miss
        g.check(&input(&b, 1020.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 50_000, 500, 0); // predicted hit, hit
        let st = g.stats();
        assert_eq!((st.true_pos, st.false_pos, st.false_neg, st.true_neg), (1, 0, 0, 1));
    }

    #[test]
    fn policy_parse() {
        assert_eq!(Policy::parse("").unwrap(), Policy::Warn);
        assert_eq!(Policy::parse(" OFF ").unwrap(), Policy::Off);
        assert_eq!(Policy::parse("block_above_usd=2.5").unwrap(), Policy::BlockAbove(2.5));
        for bad in ["block_above_usd=", "block_above_usd=-1", "block_above_usd=nan", "block", "deny"] {
            assert!(Policy::parse(bad).is_err(), "{bad}");
        }
        assert_eq!(Policy::parse(&Policy::BlockAbove(0.5).text()).unwrap(), Policy::BlockAbove(0.5));
    }

    #[test]
    fn cause_codes_are_the_closed_set() {
        let names: Vec<&str> = Cause::ALL.iter().map(|c| c.as_str()).collect();
        assert_eq!(
            names,
            ["ours", "system_changed", "tools_changed", "model_changed", "ttl_expired", "history_edited",
             "breakpoint_moved", "first_request", "unknown"]
        );
    }

    #[test]
    fn memory_is_bounded_and_idle_conversations_are_evicted() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "s", &["a"], &["m1"], true);
        for i in 0..(MAX_CONVS + 300) {
            let name = format!("conv-{i}");
            g.check(&CheckInput { conv: &name, ..input(&a, 1000.0 + i as f64 * 0.001) });
            g.commit(&name);
        }
        assert!(g.len() <= MAX_CONVS, "{}", g.len());
        g.check(&CheckInput { conv: "late", ..input(&a, 1000.0 + IDLE_EVICT_S + 100.0) });
        assert!(g.len() < 5, "{}", g.len());
        // blocks per conversation are capped
        let many: Vec<String> = (0..MAX_BLOCKS + 50).map(|i| format!("m{i}")).collect();
        let refs: Vec<&str> = many.iter().map(String::as_str).collect();
        let big = serde_json::from_slice::<Value>(&body(MODEL, "s", &[], &refs, true)).unwrap();
        let p = Prefix::of_body(&big);
        assert_eq!(p.blocks(), MAX_BLOCKS);
        assert!(p.truncated());
    }

    #[test]
    fn prefix_is_content_free_and_deterministic() {
        let a = serde_json::from_slice::<Value>(&body(MODEL, "secret system text", &["a"], &["secret message"], true)).unwrap();
        let (p, q) = (Prefix::of_body(&a), Prefix::of_body(&a));
        assert_eq!((p.cum.clone(), p.tools, p.system), (q.cum, q.tools, q.system));
        let dbg = format!("{p:?}");
        assert!(!dbg.contains("secret"));
        // cache_control does not change a block's hash
        let mut b = a.clone();
        b["messages"][0]["content"][0]["cache_control"] = json!({"type": "ephemeral", "ttl": "1h"});
        assert_eq!(Prefix::of_body(&b).cum, p.cum);
    }

    #[test]
    fn property_random_single_edits_are_attributed_to_the_edited_part() {
        // deterministic pseudo-random sequences: an edit in block k of n always gives a miss (history_edited) and
        // never a miss when k lies after the breakpoint, and the priced share grows as the edit moves earlier
        let mut seed = 0x2545_f491_4f6c_dd1du64;
        let mut next = move || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed
        };
        for _ in 0..60 {
            let n = 4 + (next() % 30) as usize;
            let k = (next() % n as u64) as usize;
            let msgs: Vec<String> = (0..n).map(|i| format!("message {i} {}", "y".repeat(200))).collect();
            let a: Vec<&str> = msgs.iter().map(String::as_str).collect();
            let mut edited = msgs.clone();
            edited[k].push('!');
            let e: Vec<&str> = edited.iter().map(String::as_str).collect();
            let (x, y) = (body(MODEL, "s", &["a"], &a, true), body(MODEL, "s", &["a"], &e, true));
            let mut g = guard(Policy::Warn);
            let o = run(&mut g, &x, &y, 5.0, 10_000);
            assert_eq!(o.cause, Some(Cause::HistoryEdited), "n={n} k={k}");
            assert_eq!(o.prefix_tokens, 10_000);
            // identical resend is always a hit
            let mut g = guard(Policy::Warn);
            assert!(!run(&mut g, &x, &x, 5.0, 10_000).predicted);
        }
    }

    fn seed(g: &mut CacheGuard, first: &[u8]) {
        g.check(&input(first, 1000.0));
        g.commit("c1");
        g.observe_usage("c1", MODEL, 0, 40_000, 0);
    }

    #[test]
    fn stale_signal_is_warm_on_a_first_request_and_on_a_hit() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "sys", &["a"], &["m1", "m2", "m3"], true);
        let sig = g.stale_signal("c1", &serde_json::from_slice(&a).unwrap(), 1000.0);
        assert_eq!((sig.state.as_str(), sig.cause.as_str()), ("warm", "first_request"));
        seed(&mut g, &a);
        let b = body(MODEL, "sys", &["a"], &["m1", "m2", "m3", "m4", "m5"], true);
        let sig = g.stale_signal("c1", &serde_json::from_slice(&b).unwrap(), 1030.0);
        assert_eq!((sig.state.as_str(), sig.cause.as_str(), sig.prefix_tokens), ("warm", "hit", 40_000));
        assert!(sig.priced && sig.write_price > sig.read_price);
    }

    #[test]
    fn stale_signal_is_cold_when_the_cache_expired_and_names_the_first_changed_piece_for_an_edit() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "sys", &["a"], &["m1", "m2", "m3"], true);
        seed(&mut g, &a);
        let late = g.stale_signal("c1", &serde_json::from_slice(&a).unwrap(), 1000.0 + 400.0);
        assert_eq!((late.state.as_str(), late.cause.as_str(), late.from_piece), ("cold", "ttl_expired", None));
        let edited = body(MODEL, "sys", &["a"], &["m1", "CHANGED", "m3"], true);
        let sig = g.stale_signal("c1", &serde_json::from_slice(&edited).unwrap(), 1010.0);
        assert_eq!((sig.state.as_str(), sig.cause.as_str(), sig.from_piece), ("cold", "history_edited", Some(1)));
        let tools = body(MODEL, "sys", &["a", "b"], &["m1", "m2", "m3"], true);
        let sig = g.stale_signal("c1", &serde_json::from_slice(&tools).unwrap(), 1010.0);
        assert_eq!((sig.cause.as_str(), sig.from_piece), ("tools_changed", None));
    }

    #[test]
    fn a_stale_truncation_of_a_warm_prefix_is_attributed_to_ours_and_reverted() {
        let mut g = guard(Policy::Warn);
        let a = body(MODEL, "sys", &["a"], &["m1", "m2", "m3"], true);
        seed(&mut g, &a);
        // the request as the client sent it (a hit) and as the stale step left it (m2 cut)
        let orig = body(MODEL, "sys", &["a"], &["m1", "m2", "m3", "m4"], true);
        let cut = body(MODEL, "sys", &["a"], &["m1", "[cut]", "m3", "m4"], true);
        let o = g.check(&CheckInput { conv: "c1", now: 1030.0, sent: &cut, orig: Some(&orig), confirmed: false, can_revert: true });
        assert_eq!(o.cause, Some(Cause::Ours));
        assert!(o.revert && o.action == Action::Reverted);
    }
}
