//! Compilation cache — avoid recompiling unchanged content.
//!
//! Three cache levels:
//! - **Content cache**: hash(input) → CompileResult (skip everything)
//! - **Graph cache**: hash(input) → TokenGraph (skip parsing, still optimize)
//! - **Manifest cache**: reuse manifest entries for unchanged content
//!
//! The system prompt is the #1 cache hit — identical on every call.

use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::sync::{Arc, Mutex};

/// Cache statistics.
#[derive(Debug, Clone, Default)]
pub struct CacheStats {
    /// Total lookups.
    pub lookups: u64,
    /// Cache hits.
    pub hits: u64,
    /// Cache misses.
    pub misses: u64,
    /// Tokens saved by cache hits (avoided recompilation).
    pub tokens_saved: u64,
    /// Time saved in microseconds.
    pub time_saved_us: u64,
    /// Entries evicted to stay within the limits.
    pub evictions: u64,
    /// Entries held now.
    pub entries: usize,
    /// Approximate bytes held now.
    pub bytes: usize,
    /// Entry cap.
    pub max_entries: usize,
    /// Byte budget.
    pub max_bytes: usize,
}

impl CacheStats {
    /// Hit rate as a percentage.
    pub fn hit_rate(&self) -> f32 {
        if self.lookups == 0 {
            0.0
        } else {
            self.hits as f32 / self.lookups as f32 * 100.0
        }
    }
}

/// A cached compilation result.
#[derive(Debug, Clone)]
pub struct CachedEntry {
    /// The compiled stream, retaining formatting, roles and token counts on cache hits.
    pub output: cc_lir::TokenStream,
    /// Input token count.
    pub input_tokens: u32,
    /// Output token count.
    pub output_tokens: u32,
    /// Compression ratio.
    pub compression_ratio: f32,
    /// Quality score.
    pub quality_score: f32,
    /// Passes that were run.
    pub passes_run: Vec<String>,
    /// Passes skipped by the gain gate.
    pub passes_gated: Vec<String>,
    /// Content-free receipts retained for cached outputs.
    pub pass_receipts: Vec<cc_manifest::recorder::PassReceipt>,
    /// Compilation time in microseconds.
    pub compile_time_us: u64,
    /// When this entry was created (unix ms).
    pub created_at: u64,
    /// How many times this entry was used (informational; eviction is by recency).
    pub hit_count: u64,
    /// The safety scan of the input, when the entry is looked up before scanning (`None`: scan on a hit).
    pub safety: Option<cc_safety::ScanResult>,
}

/// Hash a string's full content with blake3 (same primitive `cc-store`'s
/// content-addressed `SegmentId` uses), so two inputs produce the same
/// fingerprint if and only if they are byte-identical — no sampling, so no
/// collision risk from an edit landing between sample points. blake3 hashes
/// multi-megabyte inputs in the sub-millisecond range, well inside this
/// cache's purpose of avoiding a much more expensive recompile.
fn fingerprint_str(hasher: &mut DefaultHasher, s: &str) {
    let digest = blake3::hash(s.as_bytes());
    // blake3's 32-byte digest carries far more entropy than the u64 cache
    // key needs; folding the first 8 bytes in is sufficient collision
    // resistance for a process-local cache and keeps `cache_key`'s return
    // type (`u64`) unchanged.
    hasher.write(&digest.as_bytes()[..8]);
}

/// Who may share a cache entry: the verified project and the digest of the policy in force (context-engine
/// invariant I6). Both are hashed into every key, so a lookup from another project or another policy version never
/// hits, even in a cache shared by several projects. [`CacheScope::local`] is the single-user loopback install.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CacheScope {
    /// Project id (`local` on a single-user install).
    pub project: String,
    /// Digest of the policy in force (empty when none applies).
    pub policy_digest: String,
}

impl CacheScope {
    /// A scope for `project` under the policy with `policy_digest`.
    pub fn new(project: &str, policy_digest: &str) -> Self {
        Self { project: project.to_string(), policy_digest: policy_digest.to_string() }
    }

    /// The single-user loopback scope: project `local`, no policy digest.
    pub fn local() -> Self {
        Self::new("local", "")
    }

    fn hash_into(&self, hasher: &mut DefaultHasher) {
        "scope".hash(hasher);
        // `str` hashing writes the bytes and a terminator, so ("ab", "c") and ("a", "bc") differ.
        self.project.hash(hasher);
        self.policy_digest.hash(hasher);
    }
}

impl Default for CacheScope {
    fn default() -> Self {
        Self::local()
    }
}

/// Default byte budget of a [`CompileCache`]: 64 MiB of cached output.
pub const DEFAULT_CACHE_BYTES: usize = 64 * 1024 * 1024;
/// Default entry cap of a [`CompileCache`].
pub const DEFAULT_CACHE_ENTRIES: usize = 65_536;

/// Thread-safe compilation cache: least-recently-used eviction under an entry cap and a byte budget.
#[derive(Clone)]
pub struct CompileCache {
    inner: Arc<Mutex<CacheInner>>,
}

struct CacheInner {
    entries: crate::lru::Lru<u64, CachedEntry>,
    tokens_saved: u64,
    time_saved_us: u64,
}

/// Approximate heap size of a cached entry, for the byte budget.
fn entry_bytes(entry: &CachedEntry) -> usize {
    let chunks: usize = entry
        .output
        .chunks
        .iter()
        .map(|c| c.content.len() + c.role.len() + c.section.as_ref().map_or(0, String::len) + 64)
        .sum();
    let safety = entry.safety.as_ref().map_or(0, |s| {
        (s.pii.len() + s.secrets.len() + s.flags.len() + s.moderation.len()) * 128
    });
    chunks + safety + entry.passes_run.iter().map(|p| p.len() + 24).sum::<usize>()
        + entry.pass_receipts.iter().map(|r| r.pass.len() + 40).sum::<usize>() + 256
}

impl CompileCache {
    /// A cache holding at most `max_entries` entries within the default byte budget.
    pub fn new(max_entries: usize) -> Self {
        Self::with_limits(max_entries, DEFAULT_CACHE_BYTES)
    }

    /// A cache bounded by `max_entries` and `max_bytes` (approximate bytes of cached output).
    pub fn with_limits(max_entries: usize, max_bytes: usize) -> Self {
        Self {
            inner: Arc::new(Mutex::new(CacheInner {
                entries: crate::lru::Lru::new(max_entries, max_bytes),
                tokens_saved: 0,
                time_saved_us: 0,
            })),
        }
    }

    /// The default cache: [`DEFAULT_CACHE_ENTRIES`] entries within [`DEFAULT_CACHE_BYTES`].
    pub fn default_cache() -> Self {
        Self::with_limits(DEFAULT_CACHE_ENTRIES, DEFAULT_CACHE_BYTES)
    }

    /// Compute cache key from input text and task: blake3 of the full input, the task and the level.
    pub fn cache_key(input: &str, task: Option<&str>, level: &str) -> u64 {
        Self::scoped_key(&CacheScope::local(), input, task, level)
    }

    /// [`CompileCache::cache_key`] within `scope`: equal inputs in different scopes get different keys.
    pub fn scoped_key(scope: &CacheScope, input: &str, task: Option<&str>, level: &str) -> u64 {
        let mut hasher = DefaultHasher::new();
        scope.hash_into(&mut hasher);
        fingerprint_str(&mut hasher, input);
        task.hash(&mut hasher);
        level.hash(&mut hasher);
        hasher.finish()
    }

    /// Compute cache key for multi-source compilation.
    /// Includes ordered source IDs, content fingerprints, task, and level.
    pub fn multi_source_key(
        sources: &[(u32, &str)], // (source_id, content)
        task: Option<&str>,
        level: &str,
    ) -> u64 {
        Self::scoped_multi_source_key(&CacheScope::local(), sources, task, level)
    }

    /// [`CompileCache::multi_source_key`] within `scope`.
    pub fn scoped_multi_source_key(
        scope: &CacheScope,
        sources: &[(u32, &str)], // (source_id, content)
        task: Option<&str>,
        level: &str,
    ) -> u64 {
        let mut hasher = DefaultHasher::new();
        scope.hash_into(&mut hasher);
        "multi_source".hash(&mut hasher);
        for (id, content) in sources {
            id.hash(&mut hasher);
            fingerprint_str(&mut hasher, content);
        }
        task.hash(&mut hasher);
        level.hash(&mut hasher);
        hasher.finish()
    }

    /// Look up a cached result; a hit makes the entry the most recently used.
    pub fn get(&self, key: u64) -> Option<CachedEntry> {
        let mut inner = self.inner.lock().ok()?;
        let found = inner.entries.get(&key);
        if let Some(entry) = &found {
            inner.tokens_saved += entry.input_tokens as u64;
            inner.time_saved_us += entry.compile_time_us;
        }
        found
    }

    /// Store a compilation result, evicting the least recently used entries to stay within the limits.
    pub fn put(&self, key: u64, entry: CachedEntry) {
        if let Ok(mut inner) = self.inner.lock() {
            let bytes = entry_bytes(&entry);
            inner.entries.put(key, entry, bytes);
        }
    }

    /// Get cache statistics.
    pub fn stats(&self) -> CacheStats {
        self.inner
            .lock()
            .map(|inner| {
                let s = inner.entries.stats();
                let (max_entries, max_bytes) = inner.entries.limits();
                CacheStats {
                    lookups: s.hits + s.misses,
                    hits: s.hits,
                    misses: s.misses,
                    tokens_saved: inner.tokens_saved,
                    time_saved_us: inner.time_saved_us,
                    evictions: s.evictions,
                    entries: s.entries,
                    bytes: s.bytes,
                    max_entries,
                    max_bytes,
                }
            })
            .unwrap_or_default()
    }

    /// Clear the cache.
    pub fn clear(&self) {
        if let Ok(mut inner) = self.inner.lock() {
            inner.entries.clear();
        }
    }

    /// Number of entries in the cache.
    pub fn len(&self) -> usize {
        self.inner
            .lock()
            .map(|inner| inner.entries.len())
            .unwrap_or(0)
    }

    /// Whether the cache is empty.
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cache_miss_then_hit() {
        let cache = CompileCache::new(10);
        let key = CompileCache::cache_key("hello world", Some("test"), "O2");

        assert!(cache.get(key).is_none());

        cache.put(
            key,
            CachedEntry {
                output: cc_lir::TokenStream::from_text("compressed"),
                input_tokens: 100,
                output_tokens: 50,
                compression_ratio: 0.5,
                quality_score: 0.95,
                passes_run: vec!["near_dedup".to_string()],
                passes_gated: vec![],
                pass_receipts: vec![],
                compile_time_us: 5000,
                created_at: 0,
                hit_count: 0,
                safety: None,
            },
        );

        let result = cache.get(key);
        assert!(result.is_some());
        assert_eq!(result.unwrap().output.to_text(), "compressed\n");
    }

    #[test]
    fn cache_stats() {
        let cache = CompileCache::new(10);
        let key = CompileCache::cache_key("test", None, "O2");

        cache.get(key); // miss
        cache.put(
            key,
            CachedEntry {
                output: cc_lir::TokenStream::from_text("out"),
                input_tokens: 100,
                output_tokens: 50,
                compression_ratio: 0.5,
                quality_score: 0.95,
                passes_run: vec![],
                passes_gated: vec![],
                pass_receipts: vec![],
                compile_time_us: 1000,
                created_at: 0,
                hit_count: 0,
                safety: None,
            },
        );
        cache.get(key); // hit
        cache.get(key); // hit

        let stats = cache.stats();
        assert_eq!(stats.lookups, 3);
        assert_eq!(stats.hits, 2);
        assert_eq!(stats.misses, 1);
        assert!(stats.hit_rate() > 60.0);
    }

    #[test]
    fn evicts_least_used() {
        let cache = CompileCache::new(2);

        for i in 0..3 {
            let key = CompileCache::cache_key(&format!("input{}", i), None, "O2");
            cache.put(
                key,
                CachedEntry {
                    output: cc_lir::TokenStream::from_text(&format!("out{}", i)),
                    input_tokens: 10,
                    output_tokens: 5,
                    compression_ratio: 0.5,
                    quality_score: 0.95,
                    passes_run: vec![],
                    passes_gated: vec![],
                pass_receipts: vec![],
                    compile_time_us: 100,
                    created_at: 0,
                    hit_count: 0,
                    safety: None,
                },
            );
        }

        assert_eq!(cache.len(), 2); // max 2 entries
    }

    fn entry(text: &str) -> CachedEntry {
        CachedEntry {
            output: cc_lir::TokenStream::from_text(text),
            input_tokens: 10,
            output_tokens: 5,
            compression_ratio: 0.5,
            quality_score: 0.95,
            passes_run: vec![],
            passes_gated: vec![],
                pass_receipts: vec![],
            compile_time_us: 100,
            created_at: 0,
            hit_count: 0,
            safety: None,
        }
    }

    #[test]
    fn a_long_lived_cache_full_of_dead_entries_still_hits_for_the_live_conversation() {
        let cache = CompileCache::default_cache();
        // Earlier conversations: more than 1024 entries, each hit once, never used again.
        for i in 0..1100 {
            let key = CompileCache::cache_key(&format!("dead conversation item {i}"), None, "O2");
            cache.put(key, entry("dead"));
            assert!(cache.get(key).is_some());
        }
        // The live conversation: its items are stored, then resent on the next request.
        let live: Vec<u64> = (0..200)
            .map(|i| CompileCache::cache_key(&format!("live item {i}"), None, "O2"))
            .collect();
        for &k in &live {
            cache.put(k, entry("live"));
        }
        let before = cache.stats().hits;
        for &k in &live {
            assert!(cache.get(k).is_some(), "live entry was evicted");
        }
        assert_eq!(cache.stats().hits - before, 200);
    }

    #[test]
    fn a_hit_returns_the_stored_safety_scan_and_the_same_bytes() {
        let config = cc_types::CompilerConfig { level: cc_types::OptLevel::O2, ..cc_types::CompilerConfig::default() };
        let c = crate::ContextCompiler::new(config, 100_000);
        let text = "Deploy notes.  Deploy notes.
key AKIAIOSFODNN7EXAMPLE was rotated; mail ops@example.com";
        let first = c.compile(text).unwrap();
        let second = c.compile(text).unwrap();
        assert_eq!(c.cache_stats().hits, 1);
        assert_eq!(first.output.to_text(), second.output.to_text());
        assert_eq!(first.safety.secrets.len(), second.safety.secrets.len());
        assert_eq!(first.safety.pii.len(), second.safety.pii.len());
        assert!(!second.safety.secrets.is_empty() || !second.safety.pii.is_empty());
    }

    #[test]
    fn stats_count_evictions_and_bytes() {
        let cache = CompileCache::with_limits(4, usize::MAX);
        for i in 0..10 {
            cache.put(CompileCache::cache_key(&format!("x{i}"), None, "O1"), entry("out"));
        }
        let s = cache.stats();
        assert_eq!(s.entries, 4);
        assert_eq!(s.evictions, 6);
        assert!(s.bytes > 0);
    }

    #[test]
    fn two_scopes_never_share_an_entry() {
        let cache = CompileCache::new(10);
        let finance = CacheScope::new("finance", "policy-v1");
        let support = CacheScope::new("support", "policy-v1");
        let finance_v2 = CacheScope::new("finance", "policy-v2");
        let key = CompileCache::scoped_key(&finance, "same text", Some("task"), "O2");
        cache.put(key, entry("finance only"));
        assert!(cache.get(CompileCache::scoped_key(&support, "same text", Some("task"), "O2")).is_none());
        assert!(cache.get(CompileCache::scoped_key(&finance_v2, "same text", Some("task"), "O2")).is_none());
        assert!(cache.get(CompileCache::cache_key("same text", Some("task"), "O2")).is_none());
        assert_eq!(cache.get(key).unwrap().output.to_text(), "finance only\n");

        let sources = [(0, "hello"), (1, "world")];
        let mkey = CompileCache::scoped_multi_source_key(&finance, &sources, None, "O1");
        cache.put(mkey, entry("finance multi"));
        assert!(cache.get(CompileCache::scoped_multi_source_key(&support, &sources, None, "O1")).is_none());
        assert!(cache.get(mkey).is_some());
    }

    #[test]
    fn a_scoped_compiler_still_hits_its_own_cache() {
        let config = cc_types::CompilerConfig { level: cc_types::OptLevel::O1, ..cc_types::CompilerConfig::default() };
        let c = crate::ContextCompiler::new(config, 100_000).with_cache_scope(CacheScope::new("finance", "policy-v1"));
        c.compile("Revenue rose.  Revenue rose.").unwrap();
        c.compile("Revenue rose.  Revenue rose.").unwrap();
        assert_eq!(c.cache_stats().hits, 1);
    }

    #[test]
    fn scope_fields_do_not_run_together() {
        let a = CompileCache::scoped_key(&CacheScope::new("ab", "c"), "x", None, "O2");
        let b = CompileCache::scoped_key(&CacheScope::new("a", "bc"), "x", None, "O2");
        assert_ne!(a, b);
    }

    #[test]
    fn unscoped_keys_are_the_local_scope() {
        assert_eq!(
            CompileCache::cache_key("x", Some("t"), "O2"),
            CompileCache::scoped_key(&CacheScope::local(), "x", Some("t"), "O2")
        );
        assert_eq!(
            CompileCache::multi_source_key(&[(0, "x")], None, "O1"),
            CompileCache::scoped_multi_source_key(&CacheScope::default(), &[(0, "x")], None, "O1")
        );
    }

    #[test]
    fn different_tasks_different_keys() {
        let k1 = CompileCache::cache_key("input", Some("task1"), "O2");
        let k2 = CompileCache::cache_key("input", Some("task2"), "O2");
        assert_ne!(k1, k2);
    }

    #[test]
    fn same_input_same_key() {
        let k1 = CompileCache::cache_key("hello", Some("task"), "O2");
        let k2 = CompileCache::cache_key("hello", Some("task"), "O2");
        assert_eq!(k1, k2);
    }

    #[test]
    fn multi_source_key_includes_all_sources() {
        let key1 = CompileCache::multi_source_key(
            &[(0, "hello"), (1, "world")],
            None,
            "O1",
        );
        let key2 = CompileCache::multi_source_key(
            &[(0, "hello"), (1, "world")],
            None,
            "O1",
        );
        assert_eq!(key1, key2, "same sources produce same key");
    }

    #[test]
    fn multi_source_key_differs_by_order() {
        let key1 = CompileCache::multi_source_key(
            &[(0, "hello"), (1, "world")],
            None,
            "O1",
        );
        let key2 = CompileCache::multi_source_key(
            &[(1, "world"), (0, "hello")],
            None,
            "O1",
        );
        assert_ne!(key1, key2, "different order produces different key");
    }

    #[test]
    fn multi_source_key_differs_from_single() {
        let single = CompileCache::cache_key("helloworld", None, "O1");
        let multi = CompileCache::multi_source_key(
            &[(0, "hello"), (1, "world")],
            None,
            "O1",
        );
        assert_ne!(single, multi);
    }

    // --- fingerprint / large-input tests -----------------------------------

    #[test]
    fn large_input_produces_stable_key() {
        let large = "x".repeat(100_000);
        let k1 = CompileCache::cache_key(&large, None, "O2");
        let k2 = CompileCache::cache_key(&large, None, "O2");
        assert_eq!(k1, k2, "same large input must produce same key");
    }

    #[test]
    fn large_input_different_from_similar() {
        let large1 = "x".repeat(100_000);
        let mut large2 = "x".repeat(100_000);
        // Change a byte in the middle
        unsafe { large2.as_bytes_mut()[50_000] = b'y'; }
        let k1 = CompileCache::cache_key(&large1, None, "O2");
        let k2 = CompileCache::cache_key(&large2, None, "O2");
        assert_ne!(k1, k2, "different content should produce different key");
    }

    #[test]
    fn large_input_different_length() {
        let large1 = "x".repeat(100_000);
        let large2 = "x".repeat(100_001);
        let k1 = CompileCache::cache_key(&large1, None, "O2");
        let k2 = CompileCache::cache_key(&large2, None, "O2");
        assert_ne!(k1, k2, "different length must produce different key");
    }

    #[test]
    fn small_input_still_works() {
        let k1 = CompileCache::cache_key("hello world", Some("test"), "O2");
        let k2 = CompileCache::cache_key("hello world", Some("test"), "O2");
        assert_eq!(k1, k2);
    }

    #[test]
    fn fingerprint_catches_tail_change() {
        let large1 = "x".repeat(10_000);
        let mut large2 = "x".repeat(10_000);
        // Change last byte
        unsafe { large2.as_bytes_mut()[9_999] = b'y'; }
        let k1 = CompileCache::cache_key(&large1, None, "O2");
        let k2 = CompileCache::cache_key(&large2, None, "O2");
        assert_ne!(k1, k2);
    }
}
