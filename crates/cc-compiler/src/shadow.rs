//! The compression shadow recorder (decision D19, plan 2026-11-05-compression-shadow).
//!
//! On live traffic, WITHOUT changing a byte of the request, work out what each lossless technique (and BM25 selection)
//! WOULD have saved per content sub-kind, so real traffic can show where the compression-matrix findings apply.
//! [`analyze`] reads the request body (never changes it), classifies every `tool_result` and large text block over the
//! size threshold with [`crate::content_type::sub_kind`], runs the matrix recipes through the existing pipeline
//! ([`crate::process::process_uncached`]) and returns COUNTS ONLY: bytes, tokens, a query-term recall proxy bucket,
//! the cache state. No text leaves this module.
//!
//! Head/tail truncation and the stale cut are not recomputed here (the stale step records its own shadow rows).
//! Fail safe: a panic in one block is caught and counted, the time budget stops the work, memory is bounded by the
//! block count and the per-block size cap.

use serde_json::Value;
use std::collections::{BTreeMap, HashSet};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::time::{Duration, Instant};

use crate::content_type::{safe_byte_floor, sub_kind};
use crate::process::{process_uncached, ProcessRequest};

/// The techniques the shadow computes, in report order (matrix ids Z0, Z1, Z2, Z3, Z4, X1).
pub const TECHNIQUES: [&str; 6] = ["whitespace_minify", "json_toon", "dedup", "log_collapse", "html_extract", "bm25_select"];
/// Pseudo technique: a block of this sub-kind was seen (the denominator of every share).
pub const SEEN: &str = "_seen";
/// Number of recall buckets (0.0-0.1, ..., 0.9-1.0 inclusive of 1.0).
pub const RECALL_BUCKETS: usize = 10;
/// Recall below this counts as "recall < 0.8".
pub const RECALL_FLOOR: f64 = 0.8;
/// A block larger than this many bytes is skipped (bounded work and memory).
pub const MAX_BLOCK_BYTES: usize = 512 * 1024;
/// Longest query kept (bytes).
const MAX_QUERY_BYTES: usize = 4000;
/// Most distinctive query terms compared.
const MAX_TERMS: usize = 24;
/// The tool budget (tokens) at which BM25 selection fires in the matrix recipe.
const BM25_TRIGGER_JSON: &str = r#"{"tool":{"*":1000}}"#;

/// Mode of the recorder.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// Nothing runs.
    Off,
    /// A deterministic share of conversations (by conversation hash).
    Sample,
    /// Every request.
    All,
}

/// The shadow settings (their own object: they never change an output, so they stay out of the checkpoint digest).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ShadowConfig {
    /// `CC_COMPRESSION_SHADOW`, default off.
    pub mode: Mode,
    /// `CC_COMPRESSION_SHADOW_SAMPLE_PCT`, 0..=100, default 10.
    pub sample_pct: u32,
    /// `CC_COMPRESSION_SHADOW_BUDGET_MS`, per request, default 20.
    pub budget_ms: u64,
    /// `CC_COMPRESSION_SHADOW_MAX_BLOCKS`, per request, 1..=50, default 50.
    pub max_blocks: usize,
    /// `CC_COMPRESSION_SHADOW_MIN_BYTES`, blocks below this are not looked at, default 1024.
    pub min_bytes: usize,
}

impl Default for ShadowConfig {
    fn default() -> Self {
        Self { mode: Mode::Off, sample_pct: 10, budget_ms: 20, max_blocks: 50, min_bytes: 1024 }
    }
}

impl ShadowConfig {
    /// Builds the settings from the environment; a bad value keeps the default and yields one warning.
    pub fn parse(env: &dyn Fn(&str) -> Option<String>) -> (Self, Vec<String>) {
        let mut c = Self::default();
        let mut w = Vec::new();
        let get = |n: &str| env(n).map(|s| s.trim().to_string()).filter(|s| !s.is_empty());
        if let Some(v) = get("CC_COMPRESSION_SHADOW") {
            match v.to_ascii_lowercase().as_str() {
                "off" => c.mode = Mode::Off,
                "sample" => c.mode = Mode::Sample,
                "all" => c.mode = Mode::All,
                _ => w.push(format!("CC_COMPRESSION_SHADOW {v:?} ignored, it stays off (off|sample|all)")),
            }
        }
        let mut num = |name: &str, lo: u64, hi: u64, set: &mut dyn FnMut(u64)| {
            if let Some(v) = get(name) {
                match v.parse::<u64>() {
                    Ok(n) if (lo..=hi).contains(&n) => set(n),
                    _ => w.push(format!("{name} {v:?} ignored, the default stays ({lo}..={hi})")),
                }
            }
        };
        num("CC_COMPRESSION_SHADOW_SAMPLE_PCT", 0, 100, &mut |n| c.sample_pct = n as u32);
        num("CC_COMPRESSION_SHADOW_BUDGET_MS", 1, 5000, &mut |n| c.budget_ms = n);
        num("CC_COMPRESSION_SHADOW_MAX_BLOCKS", 1, 50, &mut |n| c.max_blocks = n as usize);
        num("CC_COMPRESSION_SHADOW_MIN_BYTES", 64, 10_000_000, &mut |n| c.min_bytes = n as usize);
        (c, w)
    }

    /// Whether the request of `conv` is looked at. Deterministic: the same conversation always gets the same answer
    /// (hash of the conversation key, like the canary); `All` ignores the key; a request with no conversation is
    /// never sampled.
    pub fn selected(&self, conv: &str) -> bool {
        match self.mode {
            Mode::Off => false,
            Mode::All => true,
            Mode::Sample => {
                if conv.is_empty() || self.sample_pct == 0 {
                    return false;
                }
                let h = blake3::hash(conv.as_bytes());
                let n = u64::from_le_bytes(h.as_bytes()[..8].try_into().unwrap_or([0; 8]));
                (n % 100) < self.sample_pct as u64
            }
        }
    }
}

/// The cache state at the request, from the cache guard's signal.
#[derive(Debug, Clone, PartialEq)]
pub struct CacheSignal {
    /// `warm`, `cold` or `unknown`.
    pub state: &'static str,
    /// Tokens in the cached prefix (warm).
    pub prefix_tokens: i64,
    /// USD per million tokens for a cache read.
    pub read_price: f64,
    /// USD per million tokens for a cache write.
    pub write_price: f64,
}

impl CacheSignal {
    /// No signal.
    pub fn unknown() -> Self {
        Self { state: "unknown", prefix_tokens: 0, read_price: 0.0, write_price: 0.0 }
    }

    /// From the JSON of `CacheGuard.stale_signal` (any missing or odd field gives `unknown`).
    pub fn from_value(v: &Value) -> Self {
        let state = match v.get("state").and_then(Value::as_str) {
            Some("warm") => "warm",
            Some("cold") => "cold",
            _ => return Self::unknown(),
        };
        let f = |k: &str| v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite() && *x >= 0.0).unwrap_or(0.0);
        Self { state, prefix_tokens: v.get("prefix_tokens").and_then(Value::as_i64).unwrap_or(0).max(0), read_price: f("read_price"), write_price: f("write_price") }
    }
}

/// Which techniques apply to a sub-kind (the cells of the matrix that were run, plus whitespace and BM25 for the
/// sub-kinds that have no cell yet).
pub fn applicable(sub_kind: &str) -> &'static [&'static str] {
    match sub_kind {
        "json" => &["whitespace_minify", "json_toon", "bm25_select"],
        "json_records" | "table" => &["whitespace_minify", "json_toon", "bm25_select"],
        "html" => &["whitespace_minify", "html_extract", "bm25_select"],
        "log_repeats" | "log_unique" | "stack_trace" => &["whitespace_minify", "dedup", "log_collapse", "bm25_select"],
        "code" | "grep_hits" | "diff" | "text" | "document" => &["whitespace_minify", "dedup", "bm25_select"],
        _ => &["whitespace_minify", "bm25_select"],
    }
}

/// One aggregate cell: everything seen for (sub_kind, technique, cache_state) in a request. Counts only.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Cell {
    /// Blocks the technique was computed for.
    pub blocks: u64,
    /// Of those, blocks where it would have saved something.
    pub blocks_saved: u64,
    /// Bytes of the blocks.
    pub bytes_in: u64,
    /// Bytes it would have saved.
    pub bytes_save: u64,
    /// Estimated tokens of the blocks.
    pub tokens_in: u64,
    /// Estimated tokens it would have saved.
    pub tokens_save: u64,
    /// Warm cache: tokens of the cached prefix a cut at the block would have rewritten.
    pub rewrite_prefix_tokens: u64,
    /// Cost-weighted saving in micro-USD (signed: a cut inside a warm prefix can cost more than it saves).
    pub usd_save_micro: i64,
    /// Recall ratio buckets (0.0-0.1 ... 0.9-1.0).
    pub recall_buckets: [u64; RECALL_BUCKETS],
    /// Sum of the recall ratios, in thousandths.
    pub recall_sum_milli: u64,
    /// Blocks with a recall ratio.
    pub recall_n: u64,
    /// Of those, blocks with recall below [`RECALL_FLOOR`].
    pub recall_lt80: u64,
}

/// The result of one request.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Report {
    /// (sub_kind, technique) to its cell; `_seen` is the pseudo technique of every block.
    pub cells: BTreeMap<(String, String), Cell>,
    /// Blocks looked at.
    pub blocks_seen: u64,
    /// Blocks not looked at because the time budget was spent.
    pub skipped_budget: u64,
    /// Blocks beyond the per-request maximum.
    pub skipped_max_blocks: u64,
    /// Blocks over [`MAX_BLOCK_BYTES`].
    pub skipped_large: u64,
    /// BM25 not computed because the request has no user text to use as the query.
    pub skipped_no_query: u64,
    /// Errors by type (`panic`, `body`).
    pub errors: BTreeMap<&'static str, u64>,
    /// Milliseconds spent.
    pub elapsed_ms: f64,
    /// The cache state of the request.
    pub cache_state: &'static str,
}

/// A text block found in the body.
struct Block<'a> {
    text: &'a str,
    /// Estimated tokens of everything before the block in the request (system and earlier messages).
    offset_tokens: i64,
}

fn push_text(c: &Value, out: &mut Vec<String>) {
    match c {
        Value::String(s) => out.push(s.clone()),
        Value::Array(a) => {
            for b in a {
                if b.get("type").and_then(Value::as_str) == Some("text") {
                    if let Some(t) = b.get("text").and_then(Value::as_str) {
                        out.push(t.to_string());
                    }
                }
            }
        }
        _ => {}
    }
}

/// The current user prompt: the last user message that carries text (system reminders and tool results are not it).
pub fn query_of(body: &Value) -> Option<String> {
    let msgs = body.get("messages")?.as_array()?;
    for m in msgs.iter().rev() {
        if m.get("role").and_then(Value::as_str) != Some("user") {
            continue;
        }
        let mut parts = Vec::new();
        if let Some(c) = m.get("content") {
            push_text(c, &mut parts);
        }
        let joined: Vec<&str> = parts.iter().map(|s| s.as_str()).filter(|s| !s.trim().is_empty() && !s.trim_start().starts_with("<system-reminder>")).collect();
        if !joined.is_empty() {
            let q = joined.join("\n");
            let cut = safe_byte_floor(&q, MAX_QUERY_BYTES);
            return Some(q[..cut].to_string());
        }
    }
    None
}

const STOP: &[&str] = &[
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "had", "her", "was", "one", "our", "out", "has", "his",
    "how", "its", "may", "new", "now", "see", "two", "who", "did", "get", "she", "use", "that", "this", "with", "from", "have",
    "what", "when", "where", "which", "will", "would", "could", "should", "there", "their", "them", "then", "than", "into",
    "about", "please", "just", "also", "been", "were", "your", "does", "some", "more", "make", "like", "need", "want", "show",
];

fn words(text: &str) -> impl Iterator<Item = String> + '_ {
    text.split(|c: char| !c.is_alphanumeric() && c != '_').filter(|w| !w.is_empty()).map(|w| w.to_lowercase())
}

/// The query's distinctive terms: lowercase words of 3+ characters that are not stop words, de-duplicated, in order of
/// first use, at most [`MAX_TERMS`].
pub fn distinctive_terms(query: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for w in words(query) {
        if w.chars().count() >= 3 && !STOP.contains(&w.as_str()) && seen.insert(w.clone()) {
            out.push(w);
            if out.len() >= MAX_TERMS {
                break;
            }
        }
    }
    out
}

/// The query-term recall proxy: of the query terms that appear in `full`, the share that still appear in `selected`.
/// `None` when no query term is in `full` (nothing to lose, nothing to measure). Computed here, nothing is stored.
/// It says whether the selected text still contains the query's words; it is NOT a quality measurement.
pub fn recall_proxy(terms: &[String], full: &str, selected: &str) -> Option<f64> {
    if terms.is_empty() {
        return None;
    }
    let full_set: HashSet<String> = words(full).collect();
    let sel_set: HashSet<String> = words(selected).collect();
    let in_full: Vec<&String> = terms.iter().filter(|t| full_set.contains(*t)).collect();
    if in_full.is_empty() {
        return None;
    }
    let kept = in_full.iter().filter(|t| sel_set.contains(**t)).count();
    Some(kept as f64 / in_full.len() as f64)
}

/// Bucket of a recall ratio: 0..=9 (1.0 falls in the last).
pub fn recall_bucket(r: f64) -> usize {
    ((r.clamp(0.0, 1.0) * RECALL_BUCKETS as f64) as usize).min(RECALL_BUCKETS - 1)
}

/// The tool-result and large-text blocks of a body (in order), with the running token offset. The final user
/// message's own text is the query and is not a block.
fn blocks_of<'a>(body: &'a Value, min_bytes: usize) -> Vec<Block<'a>> {
    let mut out = Vec::new();
    let mut offset: i64 = 0;
    let add_len = |off: &mut i64, s: &str| *off += (s.len() / 4) as i64;
    if let Some(sys) = body.get("system") {
        match sys {
            Value::String(s) => add_len(&mut offset, s),
            Value::Array(a) => {
                for b in a {
                    if let Some(t) = b.get("text").and_then(Value::as_str) {
                        add_len(&mut offset, t);
                    }
                }
            }
            _ => {}
        }
    }
    let Some(msgs) = body.get("messages").and_then(Value::as_array) else { return out };
    let last_user = msgs.iter().rposition(|m| m.get("role").and_then(Value::as_str) == Some("user"));
    for (i, m) in msgs.iter().enumerate() {
        let is_query_msg = Some(i) == last_user;
        match m.get("content") {
            Some(Value::String(s)) => {
                if !is_query_msg && s.len() >= min_bytes {
                    out.push(Block { text: s, offset_tokens: offset });
                }
                add_len(&mut offset, s);
            }
            Some(Value::Array(a)) => {
                for b in a {
                    match b.get("type").and_then(Value::as_str) {
                        Some("text") => {
                            if let Some(t) = b.get("text").and_then(Value::as_str) {
                                if !is_query_msg && t.len() >= min_bytes {
                                    out.push(Block { text: t, offset_tokens: offset });
                                }
                                add_len(&mut offset, t);
                            }
                        }
                        Some("tool_result") => match b.get("content") {
                            Some(Value::String(t)) => {
                                if t.len() >= min_bytes {
                                    out.push(Block { text: t, offset_tokens: offset });
                                }
                                add_len(&mut offset, t);
                            }
                            Some(Value::Array(parts)) => {
                                for p in parts {
                                    if p.get("type").and_then(Value::as_str) == Some("text") {
                                        if let Some(t) = p.get("text").and_then(Value::as_str) {
                                            if t.len() >= min_bytes {
                                                out.push(Block { text: t, offset_tokens: offset });
                                            }
                                            add_len(&mut offset, t);
                                        }
                                    }
                                }
                            }
                            _ => {}
                        },
                        _ => {}
                    }
                }
            }
            _ => {}
        }
    }
    out
}

/// What a technique produced for one block.
struct Outcome {
    bytes_save: usize,
    tokens_save: u32,
    tokens_in: u32,
    /// The text selection kept (BM25 only), for the recall proxy.
    selected: Option<String>,
}

fn run_technique(tech: &str, text: &str, query: Option<&str>) -> Option<Outcome> {
    let budgets;
    let mut req = ProcessRequest::new(text, "tool", "x");
    req.dict_compress_enabled = false;
    req.shorthand_enabled = false;
    req.safety_enabled = false;
    req.redact_pii = false;
    match tech {
        "whitespace_minify" => {
            req.source_type = "llm_call";
            req.level = "O1";
        }
        "dedup" => {
            req.source_type = "llm_call";
            req.level = "O2";
        }
        // O1: the extractors and selection without the type folds (what O0 ran before the level contract).
        "json_toon" | "log_collapse" | "html_extract" => {
            req.level = "O1";
        }
        "bm25_select" => {
            req.level = "O1";
            budgets = crate::budget::Budgets::from_json(BM25_TRIGGER_JSON);
            req.budgets = Some(&budgets);
            req.task = Some(query?);
        }
        _ => return None,
    }
    let o = process_uncached(&req);
    let expect = match tech {
        "json_toon" => Some("toon"),
        "log_collapse" => Some("log_collapse"),
        "html_extract" => Some("html_extract"),
        _ => None,
    };
    if let Some(e) = expect {
        if o.extract_applied != e {
            return Some(Outcome { bytes_save: 0, tokens_save: 0, tokens_in: o.input_tokens, selected: None });
        }
    }
    if tech == "bm25_select" {
        // The marginal saving of selection alone, after any lossless step: tokens from the pass, bytes pro rata.
        if !o.select_applied {
            return Some(Outcome { bytes_save: 0, tokens_save: 0, tokens_in: o.input_tokens, selected: None });
        }
        let per_token = text.len() as f64 / o.input_tokens.max(1) as f64;
        let bytes = (o.tokens_saved_by_select as f64 * per_token).round() as usize;
        return Some(Outcome { bytes_save: bytes.min(text.len()), tokens_save: o.tokens_saved_by_select, tokens_in: o.input_tokens, selected: Some(o.output) });
    }
    let bytes = text.len().saturating_sub(o.output.len());
    Some(Outcome { bytes_save: bytes, tokens_save: o.input_tokens.saturating_sub(o.output_tokens), tokens_in: o.input_tokens, selected: None })
}

fn usd_micro(sig: &CacheSignal, tokens_save: u64, rewrite: u64) -> i64 {
    match sig.state {
        "cold" => (tokens_save as f64 * sig.write_price).round() as i64,
        "warm" => (tokens_save as f64 * sig.read_price - rewrite as f64 * (sig.write_price - sig.read_price)).round() as i64,
        _ => 0,
    }
}

fn error_name(e: &(dyn std::any::Any + Send)) -> &'static str {
    let _ = e;
    "panic"
}

/// Analyses one request body. Never changes `body`; never panics; stops at `budget`.
pub fn analyze(body: &[u8], sig: &CacheSignal, cfg: &ShadowConfig, budget: Duration) -> Report {
    let start = Instant::now();
    let mut rep = Report { cache_state: sig.state, ..Default::default() };
    let Ok(v) = serde_json::from_slice::<Value>(body) else {
        *rep.errors.entry("body").or_default() += 1;
        return rep;
    };
    let query = query_of(&v);
    let terms = query.as_deref().map(distinctive_terms).unwrap_or_default();
    let blocks = blocks_of(&v, cfg.min_bytes);
    let mut no_query_counted = false;
    for (i, b) in blocks.iter().enumerate() {
        if i >= cfg.max_blocks {
            rep.skipped_max_blocks += (blocks.len() - i) as u64;
            break;
        }
        if start.elapsed() >= budget {
            rep.skipped_budget += (blocks.len() - i) as u64;
            break;
        }
        if b.text.len() > MAX_BLOCK_BYTES {
            rep.skipped_large += 1;
            continue;
        }
        let r = catch_unwind(AssertUnwindSafe(|| {
            let sk = sub_kind(b.text);
            let mut local: Vec<(String, Cell)> = Vec::new();
            let tokens_in = cc_hir::estimate_tokens(b.text) as u64;
            local.push((SEEN.to_string(), Cell { blocks: 1, bytes_in: b.text.len() as u64, tokens_in, ..Default::default() }));
            let mut spent = false;
            for tech in applicable(sk) {
                if start.elapsed() >= budget {
                    spent = true;
                    break;
                }
                let q = if *tech == "bm25_select" { query.as_deref() } else { None };
                if *tech == "bm25_select" && q.is_none() {
                    local.push(("_no_query".to_string(), Cell::default()));
                    continue;
                }
                let Some(o) = run_technique(tech, b.text, q) else { continue };
                let mut c = Cell { blocks: 1, bytes_in: b.text.len() as u64, tokens_in: o.tokens_in as u64, ..Default::default() };
                if o.bytes_save > 0 || o.tokens_save > 0 {
                    c.blocks_saved = 1;
                    c.bytes_save = o.bytes_save as u64;
                    c.tokens_save = o.tokens_save as u64;
                    if sig.state == "warm" {
                        c.rewrite_prefix_tokens = (sig.prefix_tokens - b.offset_tokens).max(0) as u64;
                    }
                    c.usd_save_micro = usd_micro(sig, c.tokens_save, c.rewrite_prefix_tokens);
                }
                if let Some(sel) = &o.selected {
                    if let Some(r) = recall_proxy(&terms, b.text, sel) {
                        c.recall_buckets[recall_bucket(r)] += 1;
                        c.recall_sum_milli = (r * 1000.0).round() as u64;
                        c.recall_n = 1;
                        c.recall_lt80 = u64::from(r < RECALL_FLOOR);
                    }
                }
                local.push((tech.to_string(), c));
            }
            (sk, local, spent)
        }));
        match r {
            Ok((sk, local, spent)) => {
                rep.blocks_seen += 1;
                for (tech, c) in local {
                    if tech == "_no_query" {
                        if !no_query_counted {
                            rep.skipped_no_query += 1;
                            no_query_counted = true;
                        }
                        continue;
                    }
                    let e = rep.cells.entry((sk.to_string(), tech)).or_default();
                    merge(e, &c);
                }
                if spent {
                    rep.skipped_budget += (blocks.len() - i - 1) as u64;
                    break;
                }
            }
            Err(e) => *rep.errors.entry(error_name(&*e)).or_default() += 1,
        }
    }
    rep.elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
    rep
}

fn merge(a: &mut Cell, b: &Cell) {
    a.blocks += b.blocks;
    a.blocks_saved += b.blocks_saved;
    a.bytes_in += b.bytes_in;
    a.bytes_save += b.bytes_save;
    a.tokens_in += b.tokens_in;
    a.tokens_save += b.tokens_save;
    a.rewrite_prefix_tokens += b.rewrite_prefix_tokens;
    a.usd_save_micro += b.usd_save_micro;
    for i in 0..RECALL_BUCKETS {
        a.recall_buckets[i] += b.recall_buckets[i];
    }
    a.recall_sum_milli += b.recall_sum_milli;
    a.recall_n += b.recall_n;
    a.recall_lt80 += b.recall_lt80;
}

impl Report {
    /// JSON for the Python layer: counts only.
    pub fn to_value(&self) -> Value {
        use serde_json::json;
        let cells: Vec<Value> = self
            .cells
            .iter()
            .map(|((sk, tech), c)| {
                json!({"sub_kind": sk, "technique": tech, "cache_state": self.cache_state, "blocks": c.blocks,
                       "blocks_saved": c.blocks_saved, "bytes_in": c.bytes_in, "bytes_save": c.bytes_save,
                       "tokens_in": c.tokens_in, "tokens_save": c.tokens_save,
                       "rewrite_prefix_tokens": c.rewrite_prefix_tokens, "usd_save_micro": c.usd_save_micro,
                       "recall_buckets": c.recall_buckets.to_vec(), "recall_sum_milli": c.recall_sum_milli,
                       "recall_n": c.recall_n, "recall_lt80": c.recall_lt80})
            })
            .collect();
        json!({"cells": cells, "blocks_seen": self.blocks_seen, "skipped_budget": self.skipped_budget,
               "skipped_max_blocks": self.skipped_max_blocks, "skipped_large": self.skipped_large,
               "skipped_no_query": self.skipped_no_query, "errors": self.errors, "elapsed_ms": self.elapsed_ms,
               "cache_state": self.cache_state})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn env_of<'a>(pairs: &'a [(&'a str, &'a str)]) -> impl Fn(&str) -> Option<String> + 'a {
        move |k| pairs.iter().find(|(n, _)| *n == k).map(|(_, v)| v.to_string())
    }

    fn pretty_json(n: usize) -> String {
        let rows: Vec<Value> = (0..n).map(|i| json!({"id": i, "name": format!("item {i}"), "status": if i % 7 == 0 { "failed" } else { "ok" }})).collect();
        serde_json::to_string_pretty(&rows).unwrap()
    }

    fn html_page() -> String {
        let mut s = String::from("<html><head><style>.a{color:red}</style><script>var x=1;</script></head><body>");
        for i in 0..80 {
            s.push_str(&format!("<div class=\"row r{i}\" id=\"d{i}\"><span class=\"label\">Entry {i}</span><p>The access code for entry {i} is C{i}X.</p></div>\n"));
        }
        s.push_str("</body></html>");
        s
    }

    fn request(blocks: &[String], prompt: &str) -> Vec<u8> {
        let mut msgs = vec![json!({"role": "user", "content": "start"})];
        for (i, b) in blocks.iter().enumerate() {
            msgs.push(json!({"role": "assistant", "content": [{"type": "tool_use", "id": format!("t{i}"), "name": "Read", "input": {}}]}));
            msgs.push(json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": format!("t{i}"), "content": b}]}));
        }
        msgs.push(json!({"role": "assistant", "content": [{"type": "text", "text": "ok"}]}));
        msgs.push(json!({"role": "user", "content": prompt}));
        serde_json::to_vec(&json!({"model": "claude-sonnet-4-5", "system": "s", "messages": msgs})).unwrap()
    }

    fn cfg() -> ShadowConfig {
        ShadowConfig { mode: Mode::All, ..Default::default() }
    }

    const BIG: Duration = Duration::from_secs(60);

    #[test]
    fn defaults_are_off_and_the_documented_numbers() {
        let (c, w) = ShadowConfig::parse(&env_of(&[]));
        assert!(w.is_empty());
        assert_eq!((c.mode, c.sample_pct, c.budget_ms, c.max_blocks, c.min_bytes), (Mode::Off, 10, 20, 50, 1024));
        assert!(!c.selected("conv"));
    }

    #[test]
    fn settings_parse_and_bad_values_fall_back_with_a_warning() {
        let (c, w) = ShadowConfig::parse(&env_of(&[("CC_COMPRESSION_SHADOW", "Sample"), ("CC_COMPRESSION_SHADOW_SAMPLE_PCT", "25"), ("CC_COMPRESSION_SHADOW_BUDGET_MS", "5")]));
        assert!(w.is_empty(), "{w:?}");
        assert_eq!((c.mode, c.sample_pct, c.budget_ms), (Mode::Sample, 25, 5));
        let (c, w) = ShadowConfig::parse(&env_of(&[("CC_COMPRESSION_SHADOW", "maybe"), ("CC_COMPRESSION_SHADOW_SAMPLE_PCT", "400"), ("CC_COMPRESSION_SHADOW_MAX_BLOCKS", "51")]));
        assert_eq!(c, ShadowConfig::default());
        assert_eq!(w.len(), 3, "{w:?}");
    }

    #[test]
    fn sampling_is_deterministic_per_conversation_and_about_the_share() {
        let c = ShadowConfig { mode: Mode::Sample, sample_pct: 10, ..Default::default() };
        let hits = (0..2000).filter(|i| c.selected(&format!("ws/conv-{i}"))).count();
        assert!((120..=280).contains(&hits), "{hits}");
        for i in 0..50 {
            let k = format!("ws/conv-{i}");
            assert_eq!(c.selected(&k), c.selected(&k));
        }
        assert!(!c.selected(""));
        assert!(!ShadowConfig { sample_pct: 0, ..c }.selected("x"));
        assert!(ShadowConfig { sample_pct: 100, ..c }.selected("x"));
        assert!(cfg().selected(""));
    }

    #[test]
    fn the_applicability_table_follows_the_matrix() {
        assert!(applicable("json_records").contains(&"json_toon"));
        assert!(applicable("html").contains(&"html_extract"));
        assert!(!applicable("html").contains(&"json_toon"));
        assert!(applicable("log_repeats").contains(&"log_collapse"));
        assert!(!applicable("code").contains(&"log_collapse"));
        assert!(applicable("filler_prose") == ["whitespace_minify", "bm25_select"]);
        for sk in crate::content_type::SUB_KINDS {
            let t = applicable(sk);
            assert!(t.contains(&"whitespace_minify") && t.contains(&"bm25_select"), "{sk}");
            assert!(t.iter().all(|x| TECHNIQUES.contains(x)), "{sk}");
        }
    }

    #[test]
    fn recall_proxy_known_cases() {
        let t = distinctive_terms("Which transaction failed, and with what code?");
        assert_eq!(t, vec!["transaction", "failed", "code"]);
        let full = "transaction 7 failed with code E42. transaction 8 ok";
        assert_eq!(recall_proxy(&t, full, "transaction 7 failed with code E42"), Some(1.0));
        assert_eq!(recall_proxy(&t, full, "transaction 8 ok"), Some(1.0 / 3.0));
        assert_eq!(recall_proxy(&t, full, "nothing here"), Some(0.0));
        // a term the full text never had is not held against the selection
        assert_eq!(recall_proxy(&t, "transaction failed", "failed"), Some(0.5));
        assert_eq!(recall_proxy(&t, "unrelated words only", "unrelated"), None);
        assert_eq!(recall_proxy(&[], full, full), None);
        assert_eq!(recall_bucket(0.0), 0);
        assert_eq!(recall_bucket(0.79), 7);
        assert_eq!(recall_bucket(0.8), 8);
        assert_eq!(recall_bucket(1.0), 9);
    }

    #[test]
    fn the_query_is_the_last_user_text_not_a_tool_result_or_reminder() {
        let b = json!({"messages": [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": [{"type": "text", "text": "<system-reminder>x</system-reminder>"}, {"type": "text", "text": "find the retention period"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "result text"}]}]});
        assert_eq!(query_of(&b).as_deref(), Some("find the retention period"));
        assert_eq!(query_of(&json!({"messages": []})), None);
    }

    #[test]
    fn blocks_under_the_threshold_and_the_query_message_are_not_looked_at() {
        let small = "x".repeat(500);
        let body = request(&[small, pretty_json(60)], &format!("{} what is the status of item 14", "pad ".repeat(400)));
        let r = analyze(&body, &CacheSignal::unknown(), &cfg(), BIG);
        assert_eq!(r.blocks_seen, 1);
        let seen = &r.cells[&("json_records".to_string(), SEEN.to_string())];
        assert_eq!(seen.blocks, 1);
    }

    #[test]
    fn json_html_and_logs_route_to_their_techniques() {
        let log = (0..300).map(|i| format!("2026-11-05 10:00:{:02} INFO request {i} completed 200 OK in 12ms", i % 60)).collect::<Vec<_>>().join("\n");
        let body = request(&[pretty_json(80), html_page(), log], "which request failed");
        let r = analyze(&body, &CacheSignal::unknown(), &cfg(), BIG);
        assert_eq!(r.blocks_seen, 3, "{r:?}");
        let keys: Vec<(String, String)> = r.cells.keys().cloned().collect();
        let has = |sk: &str, t: &str| keys.contains(&(sk.to_string(), t.to_string()));
        assert!(has("json_records", "json_toon") && has("json_records", "whitespace_minify") && has("json_records", "bm25_select"), "{keys:?}");
        assert!(has("html", "html_extract"), "{keys:?}");
        assert!(!has("html", "json_toon"));
        let toon = &r.cells[&("json_records".to_string(), "json_toon".to_string())];
        assert!(toon.bytes_save > 0 && toon.tokens_save > 0 && toon.blocks_saved == 1, "{toon:?}");
        let html = &r.cells[&("html".to_string(), "html_extract".to_string())];
        assert!(html.bytes_save > 0, "{html:?}");
    }

    #[test]
    fn bm25_records_recall_and_keeps_the_relevant_sentences() {
        let doc = (0..400).map(|i| if i == 200 { "The retention period for audit records is seven years.".to_string() } else { format!("Paragraph {i} describes the weather and gardening plans in some detail today.") }).collect::<Vec<_>>().join(" ");
        let body = request(&[doc], "what is the retention period for audit records");
        let r = analyze(&body, &CacheSignal::unknown(), &cfg(), BIG);
        let cell = r.cells.iter().find(|((_, t), _)| t == "bm25_select").map(|(_, c)| c).expect("bm25 cell");
        assert_eq!(cell.blocks, 1);
        assert!(cell.tokens_save > 0, "{cell:?}");
        assert_eq!(cell.recall_n, 1);
        assert_eq!(cell.recall_buckets.iter().sum::<u64>(), 1);
        assert_eq!(cell.recall_lt80, 0, "{cell:?}");
    }

    #[test]
    fn never_mutates_input_and_is_deterministic() {
        let body = request(&[pretty_json(70), html_page()], "what is the access code for entry 5");
        let copy = body.clone();
        let sig = CacheSignal { state: "warm", prefix_tokens: 5000, read_price: 0.3, write_price: 3.75 };
        let mut a = analyze(&body, &sig, &cfg(), BIG);
        let mut b = analyze(&body, &sig, &cfg(), BIG);
        assert_eq!(body, copy);
        a.elapsed_ms = 0.0;
        b.elapsed_ms = 0.0;
        assert_eq!(a, b);
    }

    #[test]
    fn the_time_budget_is_respected_and_counted() {
        let blocks: Vec<String> = (0..6).map(|_| pretty_json(60)).collect();
        let body = request(&blocks, "which item failed");
        let r = analyze(&body, &CacheSignal::unknown(), &cfg(), Duration::ZERO);
        assert_eq!(r.blocks_seen, 0);
        assert_eq!(r.skipped_budget, 6);
        assert!(r.cells.is_empty());
    }

    #[test]
    fn the_block_maximum_is_respected_and_counted() {
        let blocks: Vec<String> = (0..5).map(|_| pretty_json(40)).collect();
        let body = request(&blocks, "which item failed");
        let c = ShadowConfig { max_blocks: 2, ..cfg() };
        let r = analyze(&body, &CacheSignal::unknown(), &c, BIG);
        assert_eq!((r.blocks_seen, r.skipped_max_blocks), (2, 3));
    }

    #[test]
    fn cold_is_full_value_and_a_cut_inside_a_warm_prefix_can_cost() {
        let body = request(&[pretty_json(80)], "which item failed");
        let cold = CacheSignal { state: "cold", prefix_tokens: 0, read_price: 0.3, write_price: 3.75 };
        let warm = CacheSignal { state: "warm", prefix_tokens: 200_000, read_price: 0.3, write_price: 3.75 };
        let key = ("json_records".to_string(), "json_toon".to_string());
        let c = analyze(&body, &cold, &cfg(), BIG).cells[&key].clone();
        let w = analyze(&body, &warm, &cfg(), BIG).cells[&key].clone();
        assert!(c.usd_save_micro > 0 && c.rewrite_prefix_tokens == 0);
        assert!(w.rewrite_prefix_tokens > 100_000 && w.usd_save_micro < 0, "{w:?}");
        assert_eq!(c.tokens_save, w.tokens_save);
    }

    #[test]
    fn no_query_means_no_bm25_and_a_count() {
        let body = serde_json::to_vec(&json!({"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": pretty_json(60)}]}]})).unwrap();
        let r = analyze(&body, &CacheSignal::unknown(), &cfg(), BIG);
        assert_eq!(r.skipped_no_query, 1);
        assert!(r.cells.keys().all(|(_, t)| t != "bm25_select"));
    }

    #[test]
    fn a_body_that_is_not_json_is_an_error_not_a_panic() {
        let r = analyze(b"not json", &CacheSignal::unknown(), &cfg(), BIG);
        assert_eq!(r.errors.get("body"), Some(&1));
        assert_eq!(r.blocks_seen, 0);
    }

    #[test]
    fn the_report_holds_counts_only() {
        let secret = "SECRET-TOKEN-ABC123";
        let rows: Vec<Value> = (0..60).map(|i| json!({"id": i, "note": format!("{secret} row {i}")})).collect();
        let body = request(&[serde_json::to_string_pretty(&rows).unwrap()], &format!("find {secret}"));
        let r = analyze(&body, &CacheSignal::unknown(), &cfg(), BIG);
        let text = r.to_value().to_string();
        assert!(!text.contains(secret) && !text.contains("row 5"), "{text}");
    }
}
