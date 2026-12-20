//! The unified per-item compression pipeline behind the Python `process()` binding.
//!
//! One call does PII redaction, structural extraction (JSON → TOON, HTML, log noise), BM25 selection of oversized
//! tool output, dictionary and shorthand substitution, the compiler, the safety scan, the never-grow guard and the
//! cost estimate. The binding only converts [`ProcessOutput`] into a Python dict, with the GIL released while this
//! runs (no Python object is touched here).
//!
//! Results are cached ([`process`]): an agent resends its whole conversation on every request, so nearly every item
//! was seen before. Two key kinds share one LRU ([`crate::lru::Lru`], 64 MiB by default):
//! - exact (no `reuse_scope`): the raw input and every parameter;
//! - reuse (`reuse_scope` set): the raw input, the scope and the parameters that decide what may be sent (source,
//!   dictionary/shorthand switches, safety, PII redaction), not the level, task or model. The first result for an
//!   item in a scope is returned for its later copies, so resent history keeps the exact bytes sent before (the
//!   provider's prompt cache depends on that) even when the level or task changes between requests.

use crate::budget::Budgets;
use crate::content_type::detect_content_type;
use crate::lru::{Lru, LruStats};
use cc_middleend::{DictCompressor, GainGate};
use cc_safety::SafetyScanner;
use cc_types::OptLevel;
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, LazyLock, Mutex, RwLock};
use std::time::Instant;

static DICT: LazyLock<DictCompressor> = LazyLock::new(DictCompressor::english);
static SHORTHAND: LazyLock<DictCompressor> =
    LazyLock::new(|| DictCompressor::from_entries(cc_middleend::dict_shorthand::SHORTHAND_ENTRIES));
static SCANNER: LazyLock<SafetyScanner> = LazyLock::new(SafetyScanner::new);

/// Revision of what [`process_uncached`] outputs for given input and parameters. Bump it in any change that alters
/// an output: the checkpoint's compat fingerprint includes it, so parameters pinned by an older pipeline are
/// discarded instead of reproducing different bytes. `tests/determinism.rs` fails when the outputs of its corpus
/// change and this did not (regenerate its golden at the new revision).
pub const PIPELINE_REVISION: u32 = 10;

/// The compat component of the context-types track (CT29): bump it, and say so in the CHANGELOG, when kinds, budgets
/// or the type passes change compiled bytes. A conversation pinned under another epoch starts a new one.
const TYPES_EPOCH: &str = "types:1";

/// The most tokens one tool or agent output may keep at any level (fix round 3): min(a model window, 200,000). The
/// core does not know the model's window; the Python host also caps at its share of it.
pub const SAFETY_CEILING_TOKENS: u32 = 200_000;

/// Inputs above this size are not compiled or scanned (the compiler's own ceiling).
const MAX_INPUT_BYTES: usize = 16 * 1024 * 1024;

/// One item to process. Field meanings match the Python `process()` keyword arguments.
#[derive(Debug, Clone, Copy)]
pub struct ProcessRequest<'a> {
    /// The raw item text.
    pub text: &'a str,
    /// `tool`, `agent`, `llm_call`, `system`, ...: tool output is never rewritten by the compiler.
    pub source_type: &'a str,
    /// Tool or role name (echoed back).
    pub source_name: &'a str,
    /// `O0`..`O3`.
    pub level: &'a str,
    /// Dictionary substitution.
    pub dict_compress_enabled: bool,
    /// Shorthand substitution.
    pub shorthand_enabled: bool,
    /// Safety scanning.
    pub safety_enabled: bool,
    /// Model name, for the cost estimate.
    pub model: &'a str,
    /// Redact PII before any rewriting.
    pub redact_pii: bool,
    /// Task query for BM25 selection of oversized tool output.
    pub task: Option<&'a str>,
    /// Reuse the first result for this item within this scope (see the module docs); `None`: exact key.
    pub reuse_scope: Option<&'a str>,
    /// The workspace's context budgets (C3 R3 CT25); `None`: the defaults.
    pub budgets: Option<&'a Budgets>,
}

impl<'a> ProcessRequest<'a> {
    /// A request with the Python defaults (`level="O2"`, dictionary, shorthand and safety on).
    pub fn new(text: &'a str, source_type: &'a str, source_name: &'a str) -> Self {
        Self {
            text,
            source_type,
            source_name,
            level: "O2",
            dict_compress_enabled: true,
            shorthand_enabled: true,
            safety_enabled: true,
            model: "",
            redact_pii: false,
            task: None,
            reuse_scope: None,
            budgets: None,
        }
    }
}

/// Everything `process()` reports for one item.
#[derive(Debug, Clone, PartialEq)]
#[allow(missing_docs)]
pub struct ProcessOutput {
    pub content_type: &'static str,
    /// The context kind ([`crate::content_type::kind`]): `content_type` plus diff, table and document.
    pub kind: &'static str,
    /// The item's budget in tokens (`None`: no budget applies to it).
    pub budget_tokens: Option<u32>,
    /// The item (as received) is over its budget.
    pub budget_hit: bool,
    pub pii_redacted: bool,
    pub extract_applied: &'static str,
    pub extract_ms: f64,
    pub tokens_saved_by_extract: u32,
    pub tokens_before_extract: u32,
    pub extract_lines_before: usize,
    pub extract_lines_after: usize,
    pub select_applied: bool,
    pub select_skip: &'static str,
    pub select_ms: f64,
    pub tokens_saved_by_select: u32,
    pub dict_ms: f64,
    pub tokens_saved_by_dict: u32,
    pub ratio_after_dict: f64,
    pub shorthand_ms: f64,
    pub tokens_saved_by_shorthand: u32,
    pub ratio_after_shorthand: f64,
    pub never_grow_reverted: bool,
    pub compile_ms: f64,
    pub tokens_saved_by_compile: u32,
    pub compile_method: String,
    /// Passes the gain gate skipped in the compiler.
    pub passes_gated: Vec<String>,
    /// Accepted compiler passes, without source content. Origin flags describe cache/reversion.
    pub pass_receipts: Vec<cc_manifest::recorder::PassReceipt>,
    pub output: String,
    pub source_type: String,
    pub source_name: String,
    pub input_tokens: u32,
    pub output_tokens: u32,
    pub tokens_saved: u32,
    pub savings_pct: f64,
    pub compression_ratio: f64,
    pub input_chars: usize,
    pub output_chars: usize,
    pub compression_method: String,
    pub quality_score: f64,
    pub pii_count: usize,
    pub secrets_count: usize,
    pub secret_types: Vec<String>,
    pub safety_score: f64,
    pub total_ms: f64,
    pub cost_without: f64,
    pub cost_with: f64,
    pub cost_saved: f64,
    pub effective_level: String,
    /// The result came from the cache: the stage timings are zero, `total_ms` is the lookup.
    pub from_cache: bool,
    /// The compiler's own compile cache served this item's compile (seen as the shared compiler's hit count
    /// moving across the call; approximate while other threads compile with the same compiler).
    pub compile_cache_hit: bool,
    /// The item was recompiled with the parameters pinned in the checkpoint and reproduced the bytes sent before
    /// (verified against the pin's keyed output digest).
    pub from_checkpoint: bool,
    /// What the checkpoint did for this item: `""` (no checkpoint path: a cache hit, no open checkpoint or no
    /// checkpoint scope), `restored`, `pinned` (a new pin), `exists` / `capped` (not pinned), `mismatched` (a pin
    /// that failed verification: compiled at the current parameters and re-pinned) or `error` (not pinned).
    pub checkpoint: &'static str,
}

fn round(x: f64, places: i32) -> f64 {
    let f = 10f64.powi(places);
    (x * f).round() / f
}

/// Input price per million tokens for the cost estimate.
fn input_price(model: &str) -> f64 {
    match model {
        "gpt-4o" => 2.50,
        "gpt-4o-mini" => 0.15,
        m if m.contains("claude") && m.contains("sonnet") => 3.00,
        m if m.contains("claude") && m.contains("opus") => 15.00,
        m if m.contains("claude") && m.contains("haiku") => 0.80,
        m if m.contains("gemini") => 1.25,
        _ => 3.00,
    }
}

fn set_cost(out: &mut ProcessOutput, model: &str) {
    let price = input_price(model);
    let without = out.input_tokens as f64 / 1_000_000.0 * price;
    let with = out.output_tokens as f64 / 1_000_000.0 * price;
    out.cost_without = round(without, 6);
    out.cost_with = round(with, 6);
    out.cost_saved = round(without - with, 6);
}

// ── Compilers, one per (level, safety, gain gate) ───────────────────────────────

static GATE: LazyLock<RwLock<GainGate>> = LazyLock::new(|| RwLock::new(GainGate::default()));

type CompilerKey = (OptLevel, bool, u32, u32, bool);
static COMPILERS: LazyLock<Mutex<HashMap<CompilerKey, Arc<crate::ContextCompiler>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

/// The process-wide gain gate used by [`process`] (see [`GainGate`]).
pub fn gain_gate() -> GainGate {
    GATE.read().map(|g| *g).unwrap_or_default()
}

/// Set the gain gate for later [`process`] calls. The result cache key does not include the gate: call
/// [`clear_process_cache`] when results made under the old gate must not be reused.
///
/// The gate is part of the checkpoint's compat fingerprint ([`compat_for`]): a different gate starts a new epoch,
/// so an open checkpoint's book is replaced by an empty one under the new fingerprint (the old pins described
/// another compiler; the host's store keeps them under their own fingerprint).
pub fn set_gain_gate(gate: GainGate) {
    if let Ok(mut g) = GATE.write() {
        *g = gate;
    }
    let mut slot = CHECKPOINT.write().unwrap_or_else(|e| e.into_inner());
    if let Some(cp) = slot.as_ref() {
        let compat = compat_for(gate);
        if cp.book.compat() != compat {
            *slot = Some(Arc::new(cp.next_epoch(compat)));
        }
    }
}

/// A persistent compiler, so its own compile cache is shared across calls.
fn shared_compiler(level: OptLevel, safety: bool) -> Arc<crate::ContextCompiler> {
    let gate = gain_gate();
    let key = (level, safety, gate.min_gain_pct.to_bits(), gate.min_gain_tokens, gate.enabled);
    let mut map = COMPILERS.lock().unwrap_or_else(|e| e.into_inner());
    map.entry(key)
        .or_insert_with(|| {
            let config = cc_types::CompilerConfig { level, safety, ..Default::default() };
            Arc::new(crate::ContextCompiler::new(config, u32::MAX).with_gain_gate(gate))
        })
        .clone()
}

// ── The result cache ─────────────────────────────────────────────────────────

/// Default byte budget of the result cache.
pub const DEFAULT_PROCESS_CACHE_BYTES: usize = 64 * 1024 * 1024;
/// Default entry cap of the result cache.
pub const DEFAULT_PROCESS_CACHE_ENTRIES: usize = 131_072;

static CACHE: LazyLock<Mutex<Lru<[u8; 32], ProcessOutput>>> =
    LazyLock::new(|| Mutex::new(Lru::new(DEFAULT_PROCESS_CACHE_ENTRIES, DEFAULT_PROCESS_CACHE_BYTES)));

/// Hits, misses, evictions, entries and bytes of the result cache, and its limits.
pub fn process_cache_stats() -> (LruStats, usize, usize) {
    let cache = CACHE.lock().unwrap_or_else(|e| e.into_inner());
    let (e, b) = cache.limits();
    (cache.stats(), e, b)
}

/// Replace the result cache with an empty one bounded by `max_entries` and `max_bytes` (0 entries disables it).
pub fn configure_process_cache(max_entries: usize, max_bytes: usize) {
    *CACHE.lock().unwrap_or_else(|e| e.into_inner()) = Lru::new(max_entries, max_bytes);
}

/// Drop every cached result.
pub fn clear_process_cache() {
    CACHE.lock().unwrap_or_else(|e| e.into_inner()).clear();
}

fn cache_key(req: &ProcessRequest) -> [u8; 32] {
    let mut h = blake3::Hasher::new();
    let mut field = |s: &str| {
        h.update(&(s.len() as u64).to_le_bytes());
        h.update(s.as_bytes());
    };
    match req.reuse_scope {
        Some(scope) => {
            field("reuse");
            field(scope);
        }
        None => {
            field("exact");
            field(req.level);
            field(req.task.unwrap_or("\u{0}none"));
            field(req.model);
            // The budget decides BM25 selection and the budget facts, so it is part of an exact key (a reuse key
            // keeps the first result whatever changes, by design).
            field(&format!("{:?}", req.budgets)); // BTreeMap-backed: sorted, so the key is stable
        }
    }
    field(req.source_type);
    field(req.source_name);
    let flags = [req.dict_compress_enabled, req.shorthand_enabled, req.safety_enabled, req.redact_pii];
    field(&format!("{flags:?}"));
    field(req.text);
    *h.finalize().as_bytes()
}

// ── The checkpoint (C3 R3 cache recovery) ────────────────────────────────────
//
// The result cache is lost on restart; the checkpoint keeps the reuse decisions instead (never content): for each
// item of a conversation, the level it was first compiled at and, when BM25 selection fired, the kept sentence
// positions, plus a keyed digest of the bytes sent. On a result-cache miss in a checkpoint scope, a pinned item is
// recompiled with those parameters and used only if its output reproduces the digest; otherwise it is compiled at
// the current parameters (today's cold behaviour) and re-pinned. A pin can only choose a level and a subset of the
// item's own sentences, so no fault in the checkpoint can send bytes other than a genuine compile of the item.

/// The process-wide checkpoint used by [`process`] ([`open_checkpoint`]); `None`: today's behaviour.
static CHECKPOINT: LazyLock<RwLock<Option<Arc<Checkpoint>>>> = LazyLock::new(|| RwLock::new(None));

/// Digest of the dictionary and shorthand tables (their entries, in order, length-framed).
static TABLES_DIGEST: LazyLock<[u8; 32]> = LazyLock::new(|| {
    let mut h = blake3::Hasher::new();
    let mut field = |x: &[u8]| {
        h.update(&(x.len() as u64).to_le_bytes());
        h.update(x);
    };
    for (name, table) in [
        ("dict", cc_middleend::dict_english::ENGLISH_ENTRIES),
        ("shorthand", cc_middleend::dict_shorthand::SHORTHAND_ENTRIES),
    ] {
        field(name.as_bytes());
        field(&(table.len() as u64).to_le_bytes());
        for (from, to) in table {
            field(from.as_bytes());
            field(to.as_bytes());
        }
    }
    *h.finalize().as_bytes()
});

/// The compat fingerprint (CR7) of this compiler under `gate`: crate version, [`PIPELINE_REVISION`], the dictionary
/// and shorthand tables and the gain-gate settings. Pins made under another fingerprint are never used.
pub fn compat_for(gate: GainGate) -> cc_checkpoint::Compat {
    let output_digest = crate::config::current().output_digest();
    let (revision, pct, tokens, enabled) = (
        PIPELINE_REVISION.to_le_bytes(),
        gate.min_gain_pct.to_bits().to_le_bytes(),
        gate.min_gain_tokens.to_le_bytes(),
        [u8::from(gate.enabled)],
    );
    let mut parts: Vec<&[u8]> = vec![
        env!("CARGO_PKG_VERSION").as_bytes(),
        &revision,
        &TABLES_DIGEST[..],
        &pct,
        &tokens,
        &enabled,
        // C3 R3 CT29: context kinds and budgets (diff, table and document kinds; budget facts).
        TYPES_EPOCH.as_bytes(),
    ];
    // A configuration that changes what a step outputs (thresholds, log collapse) is another compiler; the
    // defaults add nothing, so their fingerprint is the one it always was.
    if let Some(d) = output_digest.as_ref() {
        parts.push(&d[..]);
    }
    cc_checkpoint::Compat::from_parts(&parts)
}

/// The compat fingerprint under the current gain gate.
pub fn compat() -> cc_checkpoint::Compat {
    compat_for(gain_gate())
}

/// Counts of what the checkpoint did in [`process`] (no content, no digests).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CheckpointStats {
    /// Items recompiled with their pin whose output verified (`from_checkpoint`).
    pub pins_restored: u64,
    /// New pins recorded.
    pub pins_pinned: u64,
    /// Pins that failed verification (forged, copied, stale or a changed compiler): compiled at the current
    /// parameters and re-pinned.
    pub pins_mismatched: u64,
    /// Pins the book refused (a bad workspace or pin; not expected).
    pub pin_errors: u64,
    /// The book's own counts.
    pub book: cc_checkpoint::BookStats,
}

#[derive(Default)]
struct CheckpointCounters {
    restored: AtomicU64,
    pinned: AtomicU64,
    mismatched: AtomicU64,
    errors: AtomicU64,
}

/// An open checkpoint: the install key and the in-memory pin book (the host loads and flushes the book).
pub struct Checkpoint {
    key: cc_checkpoint::Key,
    book: cc_checkpoint::PinBook,
    counters: CheckpointCounters,
}

impl std::fmt::Debug for Checkpoint {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Checkpoint").field("key", &self.key).field("book", &self.book).finish()
    }
}

/// Where an item lives in the checkpoint.
struct Located<'a> {
    scope_id: cc_checkpoint::Digest,
    item: cc_checkpoint::Digest,
    workspace: &'a str,
}

/// The workspace of a checkpoint scope string (`ns ␟ workspace ␟ conv`, see [`cc_checkpoint::scope`]); `None` for
/// any other reuse scope, which keeps today's behaviour.
fn scope_workspace(scope: &str) -> Option<&str> {
    use cc_checkpoint::digest::{MAX_SCOPE_PART, SCOPE_SEPARATOR};
    let mut parts = scope.split(SCOPE_SEPARATOR);
    let (ns, ws, conv) = (parts.next()?, parts.next()?, parts.next()?);
    if parts.next().is_some() || ns.is_empty() || conv.is_empty() {
        return None;
    }
    if [ns, ws, conv].iter().any(|p| p.len() > MAX_SCOPE_PART) {
        return None;
    }
    Some(ws)
}

/// The pin level of a request level. The compiler compiles every level other than `O0`, `O1` and `O3` at O2, so
/// replaying such a request at `O2` gives the same output.
fn level_code(level: &str) -> u8 {
    match level {
        "O0" => 0,
        "O1" => 1,
        "O3" => 3,
        _ => 2,
    }
}

fn level_name(code: u8) -> Option<&'static str> {
    ["O0", "O1", "O2", "O3"].get(usize::from(code)).copied()
}

/// Seconds since the Unix epoch (0 if the clock is before it), as the book takes them.
fn now_s() -> u32 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| u32::try_from(d.as_secs()).unwrap_or(u32::MAX))
}

impl Checkpoint {
    /// A checkpoint with an empty book under the current [`compat`] fingerprint.
    pub fn new(key: cc_checkpoint::Key, config: cc_checkpoint::BookConfig) -> Checkpoint {
        Checkpoint { key, book: cc_checkpoint::PinBook::new(compat(), config), counters: CheckpointCounters::default() }
    }

    /// The same key and limits with an empty book under `compat` (a new gain-gate epoch); the counts carry over.
    fn next_epoch(&self, compat: cc_checkpoint::Compat) -> Checkpoint {
        let c = &self.counters;
        let counters = CheckpointCounters {
            restored: AtomicU64::new(c.restored.load(Relaxed)),
            pinned: AtomicU64::new(c.pinned.load(Relaxed)),
            mismatched: AtomicU64::new(c.mismatched.load(Relaxed)),
            errors: AtomicU64::new(c.errors.load(Relaxed)),
        };
        Checkpoint {
            key: self.key.clone(),
            book: cc_checkpoint::PinBook::new(compat, self.book.config().clone()),
            counters,
        }
    }

    /// The install key (for the host's scope ids and record MACs).
    pub fn key(&self) -> &cc_checkpoint::Key {
        &self.key
    }

    /// The pin book (for the host's load, touch, drain and sweep).
    pub fn book(&self) -> &cc_checkpoint::PinBook {
        &self.book
    }

    /// What the checkpoint did so far.
    pub fn stats(&self) -> CheckpointStats {
        let c = &self.counters;
        CheckpointStats {
            pins_restored: c.restored.load(Relaxed),
            pins_pinned: c.pinned.load(Relaxed),
            pins_mismatched: c.mismatched.load(Relaxed),
            pin_errors: c.errors.load(Relaxed),
            book: self.book.stats(),
        }
    }

    fn locate<'a>(&self, req: &ProcessRequest<'a>) -> Option<Located<'a>> {
        let scope = req.reuse_scope?;
        let workspace = scope_workspace(scope)?;
        let scope_id = cc_checkpoint::scope_id(&self.key, scope);
        let fields = cc_checkpoint::ItemFields {
            text: req.text,
            source_type: req.source_type,
            source_name: req.source_name,
            dict_compress_enabled: req.dict_compress_enabled,
            shorthand_enabled: req.shorthand_enabled,
            safety_enabled: req.safety_enabled,
            redact_pii: req.redact_pii,
        };
        let item = cc_checkpoint::item_digest(&self.key, &scope_id, &fields);
        Some(Located { scope_id, item, workspace })
    }

    /// The pin for `req`'s item in its checkpoint scope, if any: the lookup [`process`] makes on a result-cache miss
    /// (scope check, keyed scope and item digests, book read).
    pub fn lookup(&self, req: &ProcessRequest) -> Option<cc_checkpoint::Pin> {
        let at = self.locate(req)?;
        self.book.get(&at.scope_id, &at.item, now_s())
    }

    /// The pin path of [`process`] for a result-cache miss; `None` when `req` is not in a checkpoint scope.
    fn compile(&self, req: &ProcessRequest) -> Option<ProcessOutput> {
        let at = self.locate(req)?;
        let now = now_s();
        let out_digest = |output: &str| cc_checkpoint::out_digest(&self.key, &at.scope_id, &at.item, output);
        let pinned = self.book.get(&at.scope_id, &at.item, now);
        if let Some(pin) = &pinned {
            if let Some(level) = level_name(pin.level) {
                let selection = match &pin.mask {
                    Some(mask) => Selection::Mask(mask),
                    None => Selection::Off,
                };
                let (mut out, _) = compile_item(req, level, selection);
                if cc_checkpoint::digest_eq(&out_digest(&out.output), &pin.out) {
                    self.counters.restored.fetch_add(1, Relaxed);
                    out.from_checkpoint = true;
                    out.checkpoint = "restored";
                    return Some(out);
                }
            }
        }
        // No pin, or one that did not reproduce its digest: today's compile at the current parameters.
        let (mut out, kept) = compile_item(req, req.level, Selection::Bm25);
        let pin = cc_checkpoint::Pin {
            item: at.item,
            level: level_code(req.level),
            mask: kept,
            out: out_digest(&out.output),
            at: now,
        };
        out.checkpoint = if pinned.is_some() {
            self.counters.mismatched.fetch_add(1, Relaxed);
            // `false` (the pin expired or was evicted meanwhile, or the byte cap): nothing re-pinned, still cold.
            let _ = self.book.replace(&at.scope_id, pin, now);
            "mismatched"
        } else {
            match self.book.insert_if_absent(&at.scope_id, at.workspace, pin, now) {
                Ok(cc_checkpoint::InsertOutcome::Inserted) => {
                    self.counters.pinned.fetch_add(1, Relaxed);
                    "pinned"
                }
                Ok(cc_checkpoint::InsertOutcome::Exists) => "exists",
                Ok(cc_checkpoint::InsertOutcome::Capped) => "capped",
                Err(_) => {
                    self.counters.errors.fetch_add(1, Relaxed);
                    "error"
                }
            }
        };
        Some(out)
    }
}

/// The item digests of `reqs` that a compile of them would neither find in the result cache nor in the open
/// checkpoint's book (C3 R3 SO16, read-through): only requests in a checkpoint scope count, digests as the pin path
/// computes them ([`Checkpoint::lookup`]), each once, in request order; empty when no checkpoint is open. Grouped by
/// the scope's id (`(scope_id, [item])`, scopes in first-seen order). A read only: no LRU use, no TTL refresh.
pub fn checkpoint_missing(reqs: &[ProcessRequest]) -> Vec<(cc_checkpoint::Digest, Vec<cc_checkpoint::Digest>)> {
    let Some(cp) = checkpoint() else {
        return Vec::new();
    };
    let mut by_scope: Vec<(cc_checkpoint::Digest, Vec<cc_checkpoint::Digest>)> = Vec::new();
    for req in reqs {
        if req.reuse_scope.is_none() {
            continue;
        }
        let Some(at) = cp.locate(req) else { continue };
        if CACHE.lock().unwrap_or_else(|e| e.into_inner()).contains(&cache_key(req)) {
            continue;
        }
        match by_scope.iter_mut().find(|(s, _)| *s == at.scope_id) {
            Some((_, items)) => items.push(at.item),
            None => by_scope.push((at.scope_id, vec![at.item])),
        }
    }
    let now = now_s();
    by_scope
        .into_iter()
        .map(|(sid, items)| {
            let missing = cp.book.missing(&sid, &items, now);
            (sid, missing)
        })
        .filter(|(_, items)| !items.is_empty())
        .collect()
}

/// Open the process-wide checkpoint with `key` and an empty book under the current [`compat`] fingerprint,
/// replacing any open one. From then on, a [`process`] result-cache miss whose `reuse_scope` is a checkpoint scope
/// ([`cc_checkpoint::scope`]) takes the pin path; every other request is unchanged.
pub fn open_checkpoint(key: cc_checkpoint::Key, config: cc_checkpoint::BookConfig) -> Arc<Checkpoint> {
    let cp = Arc::new(Checkpoint::new(key, config));
    *CHECKPOINT.write().unwrap_or_else(|e| e.into_inner()) = Some(cp.clone());
    cp
}

/// Close the process-wide checkpoint (later calls take today's path) and return it, for a final flush.
pub fn close_checkpoint() -> Option<Arc<Checkpoint>> {
    CHECKPOINT.write().unwrap_or_else(|e| e.into_inner()).take()
}

/// The open checkpoint, if any. A gain-gate change replaces it ([`set_gain_gate`]), so hosts fetch it for each load
/// or flush rather than keeping it.
pub fn checkpoint() -> Option<Arc<Checkpoint>> {
    CHECKPOINT.read().unwrap_or_else(|e| e.into_inner()).clone()
}

fn weight(out: &ProcessOutput) -> usize {
    out.output.len() + out.source_name.len() + out.secret_types.iter().map(|s| s.len() + 24).sum::<usize>()
        + out.pass_receipts.iter().map(|r| r.pass.len() + 40).sum::<usize>() + 512
}

/// Process one item, reusing a cached result for an input seen before (see the module docs).
pub fn process(req: &ProcessRequest) -> ProcessOutput {
    let start = Instant::now();
    let key = cache_key(req);
    let hit = CACHE.lock().unwrap_or_else(|e| e.into_inner()).get(&key);
    if let Some(mut out) = hit {
        // Nothing ran: the stage timings are zero, `total_ms` is the lookup.
        out.from_cache = true;
        out.from_checkpoint = false;
        out.checkpoint = "";
        // A reuse key keeps the first bytes whatever changes; the budget facts describe this request's budgets.
        out.budget_tokens = crate::budget::limit(req.budgets, req.source_type, req.source_name, out.kind);
        out.budget_hit = out.budget_tokens.is_some_and(|b| out.input_tokens > b);
        out.extract_ms = 0.0;
        out.select_ms = 0.0;
        out.dict_ms = 0.0;
        out.shorthand_ms = 0.0;
        out.compile_ms = 0.0;
        out.total_ms = round(start.elapsed().as_secs_f64() * 1000.0, 2);
        set_cost(&mut out, req.model);
        return out;
    }
    // A miss: the checkpoint's pin path when one is open and this is a checkpoint scope, else today's compile.
    let pinned = match req.reuse_scope {
        Some(_) => checkpoint().and_then(|cp| cp.compile(req)),
        None => None,
    };
    let out = pinned.unwrap_or_else(|| process_uncached(req));
    let w = weight(&out);
    CACHE.lock().unwrap_or_else(|e| e.into_inner()).put(key, out.clone(), w);
    out
}

/// Process every request, in parallel on up to `max_threads` threads (0: the available parallelism; never more
/// than 8 either way),
/// through the result cache. Results are in request order and equal to calling [`process`] on each in turn,
/// except that a request repeated within `reqs` may be processed twice instead of hitting the cache.
pub fn process_many(reqs: &[ProcessRequest], max_threads: usize) -> Vec<ProcessOutput> {
    use std::sync::atomic::{AtomicUsize, Ordering};
    let threads = if max_threads == 0 {
        std::thread::available_parallelism().map_or(1, |n| n.get())
    } else {
        max_threads
    }
    .min(8)
    .min(reqs.len())
    .max(1);
    if threads == 1 {
        return reqs.iter().map(process).collect();
    }
    let next = AtomicUsize::new(0);
    let mut slots: Vec<Option<ProcessOutput>> = vec![None; reqs.len()];
    let done: Vec<Vec<(usize, ProcessOutput)>> = std::thread::scope(|scope| {
        let workers: Vec<_> = (0..threads)
            .map(|_| {
                scope.spawn(|| {
                    let mut out = Vec::new();
                    loop {
                        let i = next.fetch_add(1, Ordering::Relaxed);
                        if i >= reqs.len() {
                            break out;
                        }
                        out.push((i, process(&reqs[i])));
                    }
                })
            })
            .collect();
        workers.into_iter().map(|w| w.join().unwrap_or_default()).collect()
    });
    for (i, out) in done.into_iter().flatten() {
        slots[i] = Some(out);
    }
    // A worker that panicked left its slots empty: process those here (and panic here, as process would).
    slots
        .into_iter()
        .zip(reqs)
        .map(|(slot, req)| slot.unwrap_or_else(|| process(req)))
        .collect()
}

/// How the BM25 selection step chooses sentences.
#[derive(Debug, Clone, Copy)]
enum Selection<'a> {
    /// Today's behaviour: BM25 against the task.
    Bm25,
    /// A pinned selection: exactly these sentence positions, task or not (same size and type triggers).
    Mask(&'a [u32]),
    /// A pin recorded that selection did not fire: never select.
    Off,
}

/// The general guard (CT24 follow-up): a pass that returns empty or whitespace-only text for non-empty input
/// keeps its input. Compression must never turn text into nothing.
fn keep_if_blank(input: &str, output: String) -> String {
    if !input.trim().is_empty() && output.trim().is_empty() {
        input.to_string()
    } else {
        output
    }
}

/// Words of `text`: maximal alphanumeric runs, lowercased.
fn word_set(text: &str) -> std::collections::HashSet<String> {
    text.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).map(str::to_lowercase).collect()
}

/// Retention of a lossy rewrite: distinct words of the input that still appear in the output, over the distinct
/// words of the input, clamped to [0, 1]. An input with no words retains 1.0.
///
/// Lossless steps are not scored and count as 1.0: JSON to TOON (same values, reversible), the diff `index` header
/// strip, exact dedup stubs, and dictionary / shorthand substitution (reversible abbreviation; a word-share would
/// misreport a renamed word as a lost one). Scored: log noise collapse, HTML text extraction, the type folds and
/// samples, and BM25 selection (which uses its own score-mass share, see `SelectionResult::retention`).
fn distinct_token_retention(input: &str, output: &str) -> f64 {
    let before = word_set(input);
    if before.is_empty() {
        return 1.0;
    }
    let after = word_set(output);
    let kept = before.iter().filter(|w| after.contains(*w)).count();
    (kept as f64 / before.len() as f64).clamp(0.0, 1.0)
}

/// `html` with tag markup removed, so markup names (div, class) are not counted as lost content.
fn strip_tags(html: &str) -> String {
    let mut out = String::with_capacity(html.len());
    let mut in_tag = false;
    for c in html.chars() {
        match c {
            '<' => {
                in_tag = true;
                out.push(' ');
            }
            '>' if in_tag => in_tag = false,
            _ if !in_tag => out.push(c),
            _ => {}
        }
    }
    out
}

/// Process one item without the result cache.
pub fn process_uncached(req: &ProcessRequest) -> ProcessOutput {
    compile_item(req, req.level, Selection::Bm25).0
}

/// The pipeline at `level` with `selection`; also returns the kept sentence positions when selection was applied.
fn compile_item(req: &ProcessRequest, level: &str, selection: Selection) -> (ProcessOutput, Option<Vec<u32>>) {
    let ProcessRequest {
        text,
        source_type,
        source_name,
        dict_compress_enabled,
        shorthand_enabled,
        safety_enabled,
        model,
        redact_pii,
        task,
        budgets,
        ..
    } = *req;
    let pipeline_start = Instant::now();

    let original_tokens = cc_hir::estimate_tokens(text);
    let original_chars = text.len();
    let mut current = text.to_string();

    // ── Content type detection ──
    let content_type = detect_content_type(text);
    let kind = crate::content_type::kind(text);
    // Search output (`path:line: text`) is typed code, but it is lines of results, not source: it keeps the passes
    // and the budget it had as text (log collapse, BM25 selection, the tool budget); no code fold applies to it.
    let search = crate::content_type::is_search_output(text);
    let budget_tokens = crate::budget::limit(budgets, source_type, source_name, if search { "text" } else { kind });
    let budget_hit = budget_tokens.is_some_and(|b| original_tokens > b);
    let select_trigger = crate::budget::select_trigger(budgets, source_name);
    // The level contract for tool and agent output (docs/compression.md, diagnosis 2026-12-14 ruling B(ii)): O0 is
    // lossless only; O1 adds noise collapse, HTML extraction and BM25 selection to the budget; O2 adds the type folds
    // (code, tables, JSON records, documents, diffs); O3 halves the budget. Other sources keep their own level
    // handling (the compiler passes below).
    let tool_out = matches!(source_type, "tool" | "agent");
    let lossy_extract = !(tool_out && level == "O0");
    let budget_cut = lossy_extract;
    let folds_on = !(tool_out && matches!(level, "O0" | "O1"));
    let scale = |b: u32| if tool_out && level == "O3" { (b / 2).max(1) } else { b };

    // ── Step 0: PII redaction, before any rewriting ──
    // Dictionary and shorthand compression must not run first: they rewrite words inside emails and numbers
    // (e.g. "example" -> "ex"), which breaks the PII and leaves nothing to redact. Secrets are never redacted
    // here; they stay in the text so the guardrail can block (or, in warn mode, forward) them. PII is masked
    // even next to a secret: in warn mode the piece is forwarded, so its PII must not ride along unmasked.
    let mut pii_found: usize = 0;
    let mut pii_redacted = false;
    if redact_pii && safety_enabled && !current.is_empty() {
        let (redacted, scan) = SCANNER.scan_and_redact_pii(&current);
        pii_found = scan.pii.len();
        if redacted != current {
            current = redacted;
            pii_redacted = true;
        }
    }

    // ── Step 0.5: content-type-aware structural extraction ──
    // Format-aware compaction, safe even for "tool" content where lossy word substitution is disabled. JSON is
    // re-encoded into TOON (same values, denser notation). HTML is stripped of markup noise. Tool output that
    // is not code collapses runs of progress noise in place (never reorders, never touches a line that mentions
    // an error, failure or warning); logs pasted into a user message are left alone. Only ever applied if it
    // actually shrinks the text. Lossless and cheap, so it runs at every level, O0 included: the level only
    // gates the lossy or expensive stages (dictionary, shorthand, compiler passes).
    // CT8 (C3 R3): the text before any fold, kept for the secrets count when a pass below drops part of it.
    let before_folds = (safety_enabled && !current.is_empty()).then(|| current.clone());
    let extract_start = Instant::now();
    let tokens_before_extract = cc_hir::estimate_tokens(&current);
    let mut extract_applied = "none";
    // Quality: the product of the retention of each lossy step that fired (1.0 for a step that did not fire).
    let mut step_retention: f64 = 1.0;
    let mut extract_lines: (usize, usize) = (0, 0);
    // The parsed JSON value, kept for record sampling when the TOON text is still over budget.
    let mut json_value: Option<serde_json::Value> = None;
    // CT24: the lossless diff header step (`index <sha>..<sha>` lines) runs at every level.
    if kind == "diff" && !current.is_empty() {
        if let Some(stripped) = cc_middleend::fold::strip_diff_index(&current) {
            if !stripped.trim().is_empty() {
                current = stripped;
                extract_applied = "diff_header";
            }
        }
    }
    if !current.is_empty() {
        match content_type {
            "json" => {
                if let Ok(value) = serde_json::from_str::<serde_json::Value>(&current) {
                    let toon = cc_store::toon::to_toon(&value);
                    if !toon.is_empty() && toon.len() < current.len() {
                        current = toon;
                        extract_applied = "toon";
                    }
                    json_value = Some(value);
                }
            }
            "html" if lossy_extract => {
                let extracted = cc_frontend::html_extract::extract_html(&current, &Default::default());
                if !extracted.is_empty() && extracted.len() < current.len() {
                    step_retention *= distinct_token_retention(&strip_tags(&current), &extracted);
                    current = extracted;
                    extract_applied = "html_extract";
                }
            }
            "code" if !search => {}
            _ if source_type == "tool" && lossy_extract => {
                let lc = crate::config::current();
                let collapsed = cc_frontend::log_extract::collapse_noise_with(
                    &current,
                    cc_frontend::log_extract::CollapseConfig { min_run: lc.log_min_run, keep_head: lc.log_keep_head, keep_tail: lc.log_keep_tail },
                );
                if collapsed.len() < current.len() && !collapsed.trim().is_empty() {
                    extract_lines = (current.lines().count(), collapsed.lines().count());
                    step_retention *= distinct_token_retention(&current, &collapsed);
                    current = collapsed;
                    extract_applied = "log_collapse";
                }
            }
            _ => {}
        }
    }
    // CT24: the lossy type folds. Only for tool and agent output, only at O1 and above, only over budget, never
    // user-typed text or `system`; each appends one in-band note. Changed diff lines are never dropped.
    let mut fold_applied = false;
    // An HTML page is extracted first (above); when the extracted text is still over the document budget it is
    // folded by section like any document.
    let html_extracted = extract_applied == "html_extract";
    let (fold_kind, fold_budget, fold_over) = if html_extracted {
        let b = crate::budget::limit(budgets, source_type, source_name, "document");
        (
            "document",
            b,
            b.is_some_and(|b| cc_hir::estimate_tokens(&current) > b),
        )
    } else {
        (kind, budget_tokens, budget_hit)
    };
    // C3 R3 Task 13: a JSON record array is TOON first; when the TOON text is still over the budget the records are
    // sampled. A table over its budget is sampled by rows.
    let json_over = json_value.is_some() && budget_tokens.is_some_and(|b| cc_hir::estimate_tokens(&current) > b);
    if (fold_over || json_over) && folds_on && tool_out && !current.is_empty() {
        if let Some(limit) = fold_budget.map(scale) {
            let folded = match fold_kind {
                "diff" => cc_middleend::fold::fold_diff(&current).map(|f| (f.text, "diff_fold")),
                "code" if !search => cc_middleend::fold::fold_code(&current, task, limit).map(|f| (f.text, "code_fold")),
                "table" if !search => {
                    cc_middleend::sample::sample_table(&current, task, limit).map(|t| (t.text, "table_sample"))
                }
                "json" => json_value.as_ref().and_then(|v| {
                    cc_middleend::sample::sample_records(v, task, limit, &|x| cc_store::toon::to_toon(x))
                        .map(|r| (r.text, "records_sample"))
                }),
                "document" => cc_middleend::sections::fold_sections(&current, task, limit)
                    .map(|f| (f.text, if html_extracted { "html_extract+section_fold" } else { "section_fold" })),
                _ => None,
            };
            if let Some((text, name)) = folded {
                if !text.trim().is_empty() {
                    step_retention *= distinct_token_retention(&current, &text);
                    current = text;
                    extract_applied = name;
                    fold_applied = true;
                }
            }
        }
    }
    let extract_ms = extract_start.elapsed().as_secs_f64() * 1000.0;
    let tokens_after_extract = cc_hir::estimate_tokens(&current);
    let tokens_saved_by_extract = tokens_before_extract.saturating_sub(tokens_after_extract);

    // ── Step 0.6: query-focused selection — oversized tool content only ──
    // A safety valve, not a default compressor: BM25 drops whole sentences that don't match the task query,
    // real information loss, so it only fires on tool content already so large that some loss is the realistic
    // alternative. Never applied to code. Runs at every level, like the extractors above.
    let select_start = Instant::now();
    let mut select_applied = false;
    let mut tokens_saved_by_select: u32 = 0;
    let mut kept_positions: Option<Vec<u32>> = None;
    let select_skip: &'static str = if source_type != "tool" {
        "not tool output"
    } else if content_type == "code" && !search {
        "code is never selected"
    } else if kind == "diff" {
        "a diff is folded, never selected"
    } else if fold_applied && fold_kind == "document" {
        "a document is folded by section, never selected"
    } else if fold_applied && matches!(extract_applied, "table_sample" | "records_sample") {
        "a table or record array is sampled, never selected"
    } else if current.is_empty() {
        "empty"
    } else if !budget_cut {
        "the level keeps the whole output"
    } else {
        let query = match selection {
            Selection::Bm25 => task.filter(|q| !q.is_empty()),
            Selection::Mask(_) => Some(""),
            Selection::Off => None,
        };
        match query {
            None if matches!(selection, Selection::Off) => "pinned: no selection",
            None => "no task",
            Some(q) => {
                let tokens_now = cc_hir::estimate_tokens(&current);
                let trigger = select_trigger.map(scale).unwrap_or(u32::MAX);
                if tokens_now <= trigger {
                    if trigger == crate::config::current().budget_tool_tokens { "under 6000 tokens" } else { "under budget" }
                } else {
                    let sel = match selection {
                        Selection::Mask(m) => cc_middleend::select::select_positions(&current, m),
                        _ => cc_middleend::select::select_relevant(&current, q, trigger),
                    };
                    // Compression never turns text into nothing: a blank selection keeps the input.
                    if sel.selected_tokens < tokens_now && !sel.text.trim().is_empty() {
                        tokens_saved_by_select = tokens_now - sel.selected_tokens;
                        step_retention *= sel.retention();
                        current = sel.text;
                        kept_positions = Some(sel.kept_positions);
                        select_applied = true;
                        ""
                    } else {
                        "no gain"
                    }
                }
            }
        }
    };
    // Hard safety ceiling (diagnosis 2026-12-14, fix round 3): at every level, O0 and a null budget included, one tool
    // or agent output never goes on over SAFETY_CEILING_TOKENS; above it the text is cut to the ceiling by the same
    // selection, and the marker says `safety ceiling`.
    let ceiling = budgets.and_then(|b| b.ceiling).map_or(SAFETY_CEILING_TOKENS, |c| c.min(SAFETY_CEILING_TOKENS));
    if tool_out && cc_hir::estimate_tokens(&current) > ceiling {
        let sel = cc_middleend::select::select_relevant_with(&current, task.unwrap_or(""), ceiling,
                                                             Some("safety ceiling"));
        if !sel.text.trim().is_empty() && sel.selected_tokens < cc_hir::estimate_tokens(&current) {
            tokens_saved_by_select += cc_hir::estimate_tokens(&current) - sel.selected_tokens;
            step_retention *= sel.retention();
            current = sel.text;
            select_applied = true;
        }
    }
    let select_ms = select_start.elapsed().as_secs_f64() * 1000.0;

    // ── Step 1: Dictionary compression ──
    let dict_start = Instant::now();
    let tokens_before_dict = cc_hir::estimate_tokens(&current);
    if dict_compress_enabled && !current.is_empty() {
        current = keep_if_blank(&current, DICT.compress(&current));
    }
    let dict_ms = dict_start.elapsed().as_secs_f64() * 1000.0;
    let tokens_after_dict = cc_hir::estimate_tokens(&current);
    let tokens_saved_by_dict = tokens_before_dict.saturating_sub(tokens_after_dict);
    let ratio_after_dict = if tokens_before_dict > 0 {
        round(tokens_after_dict as f64 / tokens_before_dict as f64, 3)
    } else {
        1.0
    };

    // ── Step 2: Shorthand compression ──
    let shorthand_start = Instant::now();
    let tokens_before_shorthand = cc_hir::estimate_tokens(&current);
    if shorthand_enabled && !current.is_empty() {
        current = keep_if_blank(&current, SHORTHAND.compress(&current));
    }
    let shorthand_ms = shorthand_start.elapsed().as_secs_f64() * 1000.0;
    let tokens_after_shorthand = cc_hir::estimate_tokens(&current);
    let tokens_saved_by_shorthand = tokens_before_shorthand.saturating_sub(tokens_after_shorthand);
    let ratio_after_shorthand = if tokens_before_shorthand > 0 {
        round(tokens_after_shorthand as f64 / tokens_before_shorthand as f64, 3)
    } else {
        1.0
    };

    // ── Step 3: Rust compiler (if level > O0) ──
    let compile_start = Instant::now();
    let tokens_before_compile = cc_hir::estimate_tokens(&current);
    let mut pii_count: usize = 0;
    let mut secrets_count: usize = 0;
    // Pattern names of the secrets found (never the values), for the execution trace.
    let mut secret_types: Vec<String> = Vec::new();
    let mut safety_score: f64 = 1.0;
    let mut quality_score: f64 = 1.0;
    let mut compile_method = "passthrough".to_string();
    let mut passes_gated: Vec<String> = Vec::new();
    let mut pass_receipts = Vec::new();
    let mut compile_cache_hit = false;

    // Tool output is never rewritten by the compiler: on real traffic it stripped indentation and dropped
    // repeated lines from file reads and command output, for 0.09% savings. Tool output is only changed by the
    // deliberate extractors above; here it is just scanned.
    let is_tool = source_type == "tool" || source_type == "agent";
    if level != "O0" && !current.is_empty() && !is_tool {
        let opt_level = match level {
            "O1" => OptLevel::O1,
            "O3" => OptLevel::O3,
            _ => OptLevel::O2,
        };
        let compiler = shared_compiler(opt_level, safety_enabled);
        match compiler.compile(&current) {
            Ok(compile_result) => {
                compile_cache_hit = compile_result.stats.from_cache;
                current = keep_if_blank(&current, compile_result.output.to_string());
                quality_score = compile_result.stats.quality_score as f64;
                pii_count = compile_result.safety.pii.len();
                secrets_count = compile_result.safety.secrets.len();
                secret_types = compile_result.safety.secrets.iter().map(|m| m.secret_type.clone()).collect();
                safety_score = compile_result.safety.safety_score as f64;
                passes_gated = compile_result.stats.passes_gated;
                pass_receipts = compile_result.stats.pass_receipts;
                compile_method = format!("rust_{}", level);
            }
            Err(_) => {
                // Fallback: keep current text, report passthrough
                compile_method = format!("rust_{}_fallback", level);
            }
        }
    } else if safety_enabled && !current.is_empty() {
        // O0 or tool output with safety enabled — scan only. The scan is what an O0 compile ran (same
        // patterns, no redaction); parsing and emitting the text it then threw away is skipped. Content a
        // rule blocks, or above the size ceiling, reports no findings, as the failed compile did.
        if current.len() <= MAX_INPUT_BYTES {
            let scan = SCANNER.scan(&current);
            if scan.blocked.is_none() {
                pii_count = scan.pii.len();
                secrets_count = scan.secrets.len();
                secret_types = scan.secrets.iter().map(|m| m.secret_type.clone()).collect();
                safety_score = scan.safety_score as f64;
            }
        }
        compile_method = "scan_only".to_string();
    }
    // The compiler's node-survival score (non-tool text) times the retention of the lossy steps before it.
    quality_score *= step_retention;

    // PII found before redaction is still a finding, even though it is no longer in the text
    pii_count = pii_count.max(pii_found);

    // CT8 (C3 R3, scan before any lossy pass): HTML extraction, log collapse and BM25 selection drop text, so the
    // secrets are counted on the text before them too; a secret in a dropped region still reaches the guard. Only
    // the counts change, never the output.
    let folded = select_applied || fold_applied || matches!(extract_applied, "html_extract" | "log_collapse");
    if let (true, Some(before)) = (folded, before_folds.as_deref()) {
        if before.len() <= MAX_INPUT_BYTES {
            let scan = SCANNER.scan(before);
            if scan.blocked.is_none() && scan.secrets.len() > secrets_count {
                secrets_count = scan.secrets.len();
                secret_types.extend(scan.secrets.iter().map(|m| m.secret_type.clone()));
                pii_count = pii_count.max(scan.pii.len());
            }
        }
    }

    let compile_ms = compile_start.elapsed().as_secs_f64() * 1000.0;
    let tokens_after_compile = cc_hir::estimate_tokens(&current);
    let tokens_saved_by_compile = tokens_before_compile.saturating_sub(tokens_after_compile);

    // ── Never-grow guard ──
    // Compiler framing (trailing newlines, code fences) can add tokens to short inputs. Compression must not
    // make the output larger than the input, so return the original text when the result grew.
    //
    // The same guard covers "no gain": a result that is not smaller (equal tokens) is not a result. Returning it
    // would hand the provider bytes that differ from the client's (a trailing newline, CRLF folded to LF) for
    // nothing, and the cache-miss guard compares prefixes byte for byte. A PII redaction is a real change that
    // must stay even when it saves no tokens.
    let mut never_grow_reverted = false;
    let result_tokens = cc_hir::estimate_tokens(&current);
    if result_tokens > original_tokens || (result_tokens == original_tokens && !pii_redacted && current != text) {
        current = text.to_string();
        compile_method = "passthrough".to_string();
        never_grow_reverted = true;
        // The original text went out: nothing was cut.
        quality_score = 1.0;
    }

    // ── Final metrics ──
    let total_ms = pipeline_start.elapsed().as_secs_f64() * 1000.0;
    let output_tokens = cc_hir::estimate_tokens(&current);
    let output_chars = current.len();
    let total_saved = original_tokens.saturating_sub(output_tokens);
    let savings_pct = if original_tokens > 0 {
        (total_saved as f64 / original_tokens as f64 * 100.0 * 10.0).round() / 10.0
    } else {
        0.0
    };
    let compression_ratio = if original_tokens > 0 {
        round(output_tokens as f64 / original_tokens as f64, 4)
    } else {
        1.0
    };

    let mut methods = Vec::new();
    if dict_compress_enabled && tokens_saved_by_dict > 0 {
        methods.push("dict");
    }
    if shorthand_enabled && tokens_saved_by_shorthand > 0 {
        methods.push("shorthand");
    }
    if level != "O0" {
        methods.push(level);
    }
    let compression_method = if methods.is_empty() { "passthrough".to_string() } else { methods.join("+") };

    secret_types.sort();
    secret_types.dedup();

    let mut out = ProcessOutput {
        content_type,
        kind,
        budget_tokens,
        budget_hit,
        pii_redacted,
        extract_applied,
        extract_ms: round(extract_ms, 2),
        tokens_saved_by_extract,
        tokens_before_extract,
        extract_lines_before: extract_lines.0,
        extract_lines_after: extract_lines.1,
        select_applied,
        select_skip,
        select_ms: round(select_ms, 2),
        tokens_saved_by_select,
        dict_ms: round(dict_ms, 2),
        tokens_saved_by_dict,
        ratio_after_dict,
        shorthand_ms: round(shorthand_ms, 2),
        tokens_saved_by_shorthand,
        ratio_after_shorthand,
        never_grow_reverted,
        compile_ms: round(compile_ms, 2),
        tokens_saved_by_compile,
        compile_method,
        passes_gated,
        pass_receipts,
        output: current,
        source_type: source_type.to_string(),
        source_name: source_name.to_string(),
        input_tokens: original_tokens,
        output_tokens,
        tokens_saved: total_saved,
        savings_pct,
        compression_ratio,
        input_chars: original_chars,
        output_chars,
        compression_method,
        quality_score: round(quality_score, 4),
        pii_count,
        secrets_count,
        secret_types,
        safety_score: round(safety_score, 4),
        total_ms: round(total_ms, 2),
        cost_without: 0.0,
        cost_with: 0.0,
        cost_saved: 0.0,
        effective_level: level.to_string(),
        from_cache: false,
        compile_cache_hit,
        from_checkpoint: false,
        checkpoint: "",
    };
    set_cost(&mut out, model);
    (out, kept_positions)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn prose(n: usize) -> String {
        (0..n)
            .map(|i| format!("Paragraph {i} explains how the proxy handles   request {i}.  It is resent later."))
            .collect::<Vec<_>>()
            .join("\n\n")
    }

    fn noisy_log() -> String {
        let mut lines = Vec::new();
        for i in 0..40 {
            lines.push(format!("INFO module m{i} compiled in {} ms", i * 7));
            for j in 0..60 {
                lines.push(format!("Downloading crate dep{j}-{i} [=====>    ] {}%", j));
            }
        }
        lines.push("ERROR linker failed on target final".to_string());
        lines.join("
")
    }

    fn big_report() -> String {
        (0..1500)
            .map(|i| {
                if i % 10 == 0 {
                    format!("The database migration {i} moved schema rows for table t{i} into the archive.")
                } else {
                    format!("Weather Note {i}: the wind came from the West over Lake Town today.")
                }
            })
            .collect::<Vec<_>>()
            .join("
")
    }

    #[test]
    fn distinct_token_retention_is_the_kept_share() {
        assert_eq!(distinct_token_retention("a b c d", "a b c d"), 1.0);
        assert_eq!(distinct_token_retention("a b c d", "a b"), 0.5);
        assert_eq!(distinct_token_retention("", "x"), 1.0);
        assert_eq!(distinct_token_retention("a b", "z"), 0.0);
        // product of two steps
        let (r1, r2) = (distinct_token_retention("a b c d", "a b"), distinct_token_retention("a b", "a"));
        assert_eq!(r1 * r2, 0.25);
    }

    #[test]
    fn untouched_tool_output_scores_exactly_one() {
        let out = process_uncached(&ProcessRequest::new("short plain tool output", "tool", "Bash"));
        assert_eq!(out.quality_score, 1.0);
        // reversible JSON -> TOON is lossless
        let json = serde_json::json!({"rows": (0..30).map(|i| serde_json::json!({"id": i, "name": format!("n{i}")})).collect::<Vec<_>>()}).to_string();
        let out = process_uncached(&ProcessRequest::new(&json, "tool", "Bash"));
        assert_eq!(out.extract_applied, "toon");
        assert_eq!(out.quality_score, 1.0);
    }

    #[test]
    fn log_noise_stripping_lowers_quality_but_not_to_zero() {
        let text = noisy_log();
        let out = process_uncached(&ProcessRequest::new(&text, "tool", "Bash"));
        assert_eq!(out.extract_applied, "log_collapse");
        assert!(out.quality_score > 0.0 && out.quality_score < 1.0, "{}", out.quality_score);
    }

    #[test]
    fn oversized_tool_output_with_a_task_scores_below_one_through_process() {
        let text = big_report();
        let mut req = ProcessRequest::new(&text, "tool", "Bash");
        req.task = Some("database migration schema rows");
        let out = process(&req);
        assert!(out.select_applied, "{}", out.select_skip);
        assert!(out.quality_score > 0.0 && out.quality_score < 1.0, "{}", out.quality_score);
        // without a task nothing is selected and the score stays 1.0
        let plain = process(&ProcessRequest::new(&text, "tool", "Bash"));
        assert!(!plain.select_applied);
        assert_eq!(plain.quality_score, 1.0);
    }

    #[test]
    fn step_retentions_multiply() {
        // log collapse alone vs log collapse then BM25 selection on the same noisy log: the second is lower
        let mut log = noisy_log();
        for i in 0..800 {
            log.push_str(&format!("
INFO step {i} finished the cache check for shard s{i} without trouble."));
        }
        let alone = process_uncached(&ProcessRequest::new(&log, "tool", "Bash"));
        let mut req = ProcessRequest::new(&log, "tool", "Bash");
        req.task = Some("linker failed target");
        let both = process_uncached(&req);
        assert_eq!(both.extract_applied, "log_collapse");
        assert!(both.select_applied, "{}", both.select_skip);
        assert!(!alone.select_applied);
        assert!(both.quality_score < alone.quality_score, "{} !< {}", both.quality_score, alone.quality_score);
    }

    /// CT8: a secret in the part of tool output a lossy pass drops is still counted (it reaches the guard).
    #[test]
    fn a_secret_in_text_a_fold_drops_is_still_counted() {
        let secret = "AKIAIOSFODNN7EXAMPLE";
        let mut lines: Vec<String> = (0..1200)
            .map(|i| {
                if i % 2 == 0 {
                    format!("The database migration {i} moved schema rows for table t{i} into the archive.")
                } else {
                    format!("Weather Note {i}: the wind came from the West over Lake Town today.")
                }
            })
            .collect();
        lines.insert(601, format!("Weather Note: the wind came from the West, key {secret} kept nearby."));
        let text = lines.join("\n");
        let mut req = ProcessRequest::new(&text, "tool", "Bash");
        req.task = Some("database migration schema rows");
        let out = process_uncached(&req);
        assert!(out.select_applied, "{}", out.select_skip);
        assert!(!out.output.contains(secret), "the test needs the fold to drop the secret");
        assert!(out.secrets_count >= 1 && out.secret_types.iter().any(|t| t.contains("aws")), "{:?}", out.secret_types);
        // safety off: nothing is scanned, as before
        req.safety_enabled = false;
        assert_eq!(process_uncached(&req).secrets_count, 0);
        // HTML extraction drops markup: a secret in an attribute is counted too
        let html = format!("<html><body><a href=\"https://x.test/?k={secret}\">docs</a>{}</body></html>",
                           "<p>Plain paragraph text for the page body.</p>".repeat(40));
        let out = process_uncached(&ProcessRequest::new(&html, "tool", "fetch"));
        if out.extract_applied == "html_extract" && !out.output.contains(secret) {
            assert!(out.secrets_count >= 1);
        }
    }

    #[test]
    fn a_repeated_item_is_a_cache_hit_with_the_same_output() {
        let text = format!("{} unique-a1", prose(30));
        let req = ProcessRequest::new(&text, "llm_call", "assistant");
        let first = process(&req);
        let second = process(&req);
        assert!(!first.from_cache);
        assert!(second.from_cache);
        assert_eq!(second.compile_ms, 0.0);
        assert_eq!(first.output, second.output);
        assert_eq!(first.tokens_saved, second.tokens_saved);
        assert!(!first.pass_receipts.is_empty());
        assert_eq!(first.pass_receipts, second.pass_receipts);
    }

    #[test]
    fn exact_keys_differ_by_level_reuse_keys_do_not() {
        let text = format!("{} unique-b2", prose(20));
        let mut a = ProcessRequest::new(&text, "llm_call", "assistant");
        a.level = "O1";
        let mut b = a;
        b.level = "O2";
        assert_ne!(cache_key(&a), cache_key(&b));
        a.reuse_scope = Some("conv-1");
        b.reuse_scope = Some("conv-1");
        assert_eq!(cache_key(&a), cache_key(&b));
        let mut c = b;
        c.reuse_scope = Some("conv-2");
        assert_ne!(cache_key(&b), cache_key(&c));
        let mut d = b;
        d.redact_pii = true;
        assert_ne!(cache_key(&b), cache_key(&d), "a stricter policy never reuses a laxer result");
    }

    #[test]
    fn reuse_keeps_the_first_bytes_when_the_level_changes() {
        let text = format!("{} unique-c3", prose(25));
        let mut first = ProcessRequest::new(&text, "llm_call", "assistant");
        first.level = "O0";
        first.reuse_scope = Some("conv-stable");
        let a = process(&first);
        let mut later = first;
        later.level = "O2";
        let b = process(&later);
        assert!(b.from_cache);
        assert_eq!(a.output, b.output);
    }

    #[test]
    fn process_many_equals_one_by_one_and_fills_the_cache() {
        let texts: Vec<String> = (0..40).map(|i| format!("{} unique-many-{i}", prose(5 + i % 7))).collect();
        let reqs: Vec<ProcessRequest> = texts
            .iter()
            .enumerate()
            .map(|(i, t)| {
                let mut r = ProcessRequest::new(t, if i % 3 == 0 { "tool" } else { "llm_call" }, "x");
                r.reuse_scope = Some("many");
                r
            })
            .collect();
        let expected: Vec<String> = reqs.iter().map(|r| process_uncached(r).output).collect();
        let many = process_many(&reqs, 4);
        assert_eq!(many.iter().map(|o| o.output.clone()).collect::<Vec<_>>(), expected);
        assert!(reqs.iter().all(|r| process(r).from_cache));
    }

    #[test]
    fn o0_keeps_tool_output_whole_and_o1_runs_the_extractors_and_selection() {
        let mut req = ProcessRequest::new("", "tool", "WebFetch");
        req.dict_compress_enabled = false;
        req.shorthand_enabled = false;
        let html = format!(
            "<!doctype html><html><head><script>var x = 1;</script><style>p{{color:red}}</style></head><body>{}</body></html>",
            "<div class=\"wrap\"><p>Release notes for the proxy cache.</p></div>".repeat(30)
        );
        let json = format!("[{}]", (0..40).map(|i| format!("{{\"id\": {i}, \"name\": \"item {i}\", \"ok\": true}}")).collect::<Vec<_>>().join(", "));
        let log: String = (0..60).map(|i| format!("Downloading package {i}... 10%\nDownloading package {i}... 50%\n")).collect();
        // O0: lossless only. TOON is a lossless re-encoding and still runs; HTML extraction and log collapse do not.
        req.level = "O0";
        req.text = &html;
        assert_eq!(process_uncached(&req).output, html);
        req.text = &json;
        assert_eq!(process_uncached(&req).extract_applied, "toon");
        req.text = &log;
        req.source_name = "Bash";
        assert_eq!(process_uncached(&req).output, log);
        req.task = Some("find x");
        assert_eq!(process_uncached(&req).select_skip, "the level keeps the whole output");
        // O1: the extractors and selection run.
        req.level = "O1";
        req.task = None;
        req.source_name = "WebFetch";
        req.text = &html;
        assert_eq!(process_uncached(&req).extract_applied, "html_extract");
        req.text = &log;
        req.source_name = "Bash";
        let out = process_uncached(&req);
        assert_eq!(out.compile_method, "scan_only");
        assert_eq!(out.extract_applied, "log_collapse");
        req.task = Some("find x");
        assert_ne!(process_uncached(&req).select_skip, "the level keeps the whole output");
    }

    #[test]
    fn uncached_output_is_deterministic() {
        let text = prose(40);
        let req = ProcessRequest::new(&text, "llm_call", "assistant");
        assert_eq!(process_uncached(&req).output, process_uncached(&req).output);
    }

    #[test]
    fn a_blank_pass_output_keeps_the_input() {
        assert_eq!(keep_if_blank("abc", String::new()), "abc");
        assert_eq!(keep_if_blank("abc", "  
 ".to_string()), "abc");
        assert_eq!(keep_if_blank("abc", "ab".to_string()), "ab");
        // blank input has nothing to protect
        assert_eq!(keep_if_blank("  ", String::new()), "");
        assert_eq!(keep_if_blank("", String::new()), "");
    }

    #[test]
    fn tool_output_is_scanned_not_rewritten() {
        let text = "build ok\nkey AKIAIOSFODNN7EXAMPLE in env\nmail ops@example.com";
        let mut req = ProcessRequest::new(text, "tool", "Bash");
        req.dict_compress_enabled = false; // the interceptor never rewords tool output
        req.shorthand_enabled = false;
        let out = process_uncached(&req);
        assert_eq!(out.compile_method, "scan_only");
        assert_eq!(out.output, text);
        assert!(out.secrets_count + out.pii_count > 0);
    }
}
