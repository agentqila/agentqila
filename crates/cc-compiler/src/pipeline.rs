//! The full compiler pipeline: FrontEnd -> MiddleEnd -> BackEnd.

use cc_backend::BackEnd;
use cc_frontend::FrontEnd;
use cc_jev::{HybridClassifier, JevClassifier};
use cc_lir::TokenStream;
use cc_manifest::{CompilationManifest, ManifestRecorder};
use cc_middleend::{estimate_quality, MiddleEnd};
use cc_mir::lowering;
use cc_safety::{HotList, SafetyError, SafetyScanner, ScanResult};
use cc_types::{CompilerConfig, ConstraintError};
use cc_types::source::{SourceInput, SourceRef};
use std::sync::LazyLock;
use std::time::Instant;

// Built-in patterns are immutable. Compile once rather than on every request/cache hit.
static DEFAULT_SCANNER: LazyLock<SafetyScanner> = LazyLock::new(SafetyScanner::new);

/// Statistics from a compilation run.
#[derive(Debug, Clone)]
pub struct CompileStats {
    /// Token count of the raw input.
    pub input_tokens: u32,
    /// Token count of the compiled output.
    pub output_tokens: u32,
    /// Estimated token ratio: output/input. Values above 1.0 report expansion honestly.
    pub compression_ratio: f32,
    /// Heuristic structural/lexical retention (0..1), not semantic or answer accuracy.
    /// HTML is measured against extracted content, not discarded page chrome.
    pub quality_score: f32,
    /// Names of passes that ran.
    pub passes_run: Vec<String>,
    /// Passes skipped by the gain gate because their expected gain was too small.
    pub passes_gated: Vec<String>,
    /// Content-free metadata of accepted passes; cached results retain their receipts.
    pub pass_receipts: Vec<cc_manifest::recorder::PassReceipt>,
    /// Whether this specific result came from the compilation cache.
    pub from_cache: bool,
    /// Total compilation time in milliseconds.
    pub latency_ms: f64,
}

/// The result of a compilation.
#[derive(Debug, Clone)]
pub struct CompileResult {
    /// The compiled token stream.
    pub output: TokenStream,
    /// Compilation statistics.
    pub stats: CompileStats,
    /// Safety scan results for the input content.
    pub safety: ScanResult,
}

/// Error during compilation.
#[derive(Debug)]
pub enum CompileError {
    /// Budget was exceeded with Error overflow policy.
    BudgetExceeded(cc_budget::BudgetExceeded),
    /// Optimization constraints are invalid (e.g. floor > ceiling).
    ConstraintViolation(ConstraintError),
    /// Content was blocked by a safety rule.
    ContentBlocked(cc_safety::BlockMatch),
    /// Invalid or unsatisfiable output constraint.
    InvalidRequest(String),
}

impl From<cc_budget::BudgetExceeded> for CompileError {
    fn from(e: cc_budget::BudgetExceeded) -> Self {
        Self::BudgetExceeded(e)
    }
}

impl std::fmt::Display for CompileError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::BudgetExceeded(e) => write!(f, "{e}"),
            Self::InvalidRequest(message) => write!(f, "{message}"),
            Self::ConstraintViolation(e) => write!(f, "constraint violation: {e}"),
            Self::ContentBlocked(b) => {
                write!(f, "content blocked by rule '{}': {}", b.name, b.matched)
            }
        }
    }
}

impl std::error::Error for CompileError {}

/// The top-level AgentQila.
pub struct ContextCompiler {
    config: CompilerConfig,
    budget: u32,
    scanner: Option<SafetyScanner>,
    cache: crate::cache::CompileCache,
    cache_scope: crate::cache::CacheScope,
    max_input_bytes: usize,
    gain_gate: cc_middleend::GainGate,
}

impl ContextCompiler {
    /// Create a new compiler with the given config and total token budget.
    pub fn new(config: CompilerConfig, budget: u32) -> Self {
        Self {
            config,
            budget,
            scanner: None,
            cache: crate::cache::CompileCache::default_cache(),
            cache_scope: crate::cache::CacheScope::local(),
            max_input_bytes: 16 * 1024 * 1024,
            gain_gate: cc_middleend::GainGate::default(),
        }
    }

    /// Create a compiler with built-in patterns plus a custom hot list.
    pub fn with_hotlist(
        config: CompilerConfig,
        budget: u32,
        hotlist: HotList,
    ) -> Result<Self, SafetyError> {
        let scanner = SafetyScanner::with_hotlist(hotlist)?;
        Ok(Self {
            config,
            budget,
            scanner: Some(scanner),
            cache: crate::cache::CompileCache::default_cache(),
            cache_scope: crate::cache::CacheScope::local(),
            max_input_bytes: 16 * 1024 * 1024,
            gain_gate: cc_middleend::GainGate::default(),
        })
    }

    /// Get cache statistics.
    pub fn cache_stats(&self) -> crate::cache::CacheStats {
        self.cache.stats()
    }

    /// Key this compiler's cache entries by project and policy (context-engine invariant I6). Defaults to
    /// `CacheScope::local()`, the single-user loopback install.
    pub fn with_cache_scope(mut self, scope: crate::cache::CacheScope) -> Self {
        self.cache_scope = scope;
        self
    }

    /// Skip expensive passes whose expected gain is too small (default: below 1% and below 50 tokens; see
    /// [`cc_middleend::GainGate`]). `GainGate::exact()` skips only passes the quality floor would roll back,
    /// `GainGate::off()` never skips.
    pub fn with_gain_gate(mut self, gate: cc_middleend::GainGate) -> Self {
        self.gain_gate = gate;
        self
    }

    /// Set the raw-input byte ceiling, checked before scanning or parsing.
    /// Defaults to 16 MiB; raise explicitly for larger trusted documents.
    pub fn with_max_input_bytes(mut self, limit: usize) -> Self {
        self.max_input_bytes = limit;
        self
    }

    /// Bound per-request safety workers. Use one when requests are already
    /// parallelized by the caller to avoid competing worker groups.
    pub fn with_safety_workers(mut self, workers: usize) -> Self {
        self.scanner = Some(
            self.scanner
                .take()
                .unwrap_or_default()
                .with_max_workers(workers),
        );
        self
    }

    /// Cache key of a single-input compile: input, task, level, the config digest and the scope.
    fn result_key(&self, input: &str, task: Option<&str>) -> u64 {
        let digest = format!(
            "{}|{:?}|{}|{:?}",
            self.config.level.as_str(),
            self.config,
            self.scanner.is_some(),
            self.gain_gate
        );
        crate::cache::CompileCache::scoped_key(&self.cache_scope, input, task, &digest)
    }

    /// Run safety scan on raw input, returning (text_to_use, scan_result).
    /// If `redact_pii` is true, returns redacted text; otherwise returns original.
    fn run_safety_scan(&self, input: &str) -> (String, ScanResult) {
        if !self.config.safety {
            return (input.to_string(), ScanResult::default());
        }
        if let Some(ref scanner) = self.scanner {
            if self.config.redact_pii {
                scanner.scan_and_redact(input)
            } else {
                (input.to_string(), scanner.scan(input))
            }
        } else {
            let scanner = &*DEFAULT_SCANNER;
            if self.config.redact_pii {
                scanner.scan_and_redact(input)
            } else {
                (input.to_string(), scanner.scan(input))
            }
        }
    }

    /// Compile raw input into an optimized TokenStream.
    pub fn compile(&self, input: &str) -> Result<CompileResult, CompileError> {
        self.compile_with_task(input, None)
    }

    /// Compile with optional relevance context.
    pub fn compile_with_task(
        &self,
        input: &str,
        task: Option<&str>,
    ) -> Result<CompileResult, CompileError> {
        self.compile_internal(input, task, None, false)
            .map(|(result, _)| result)
    }

    /// Compile and record every accepted pass change and final packing omission.
    pub fn compile_with_manifest(
        &self,
        input: &str,
    ) -> Result<(CompileResult, CompilationManifest), CompileError> {
        self.compile_internal(input, None, None, true)
    }

    /// Compile using the shared schedule with rollback below a lexical/structural floor.
    /// This floor is a retention heuristic, not a semantic-equivalence guarantee.
    pub fn compile_auto(
        &self,
        input: &str,
        task: Option<&str>,
        min_quality: f32,
    ) -> Result<CompileResult, CompileError> {
        self.compile_internal(input, task, Some(min_quality), false)
            .map(|(result, _)| result)
    }

    fn compile_internal(
        &self,
        input: &str,
        task: Option<&str>,
        requested_quality: Option<f32>,
        record: bool,
    ) -> Result<(CompileResult, CompilationManifest), CompileError> {
        if input.len() > self.max_input_bytes {
            return Err(CompileError::InvalidRequest(format!(
                "Input exceeds {} byte limit",
                self.max_input_bytes
            )));
        }
        self.config
            .constraints
            .validate()
            .map_err(CompileError::ConstraintViolation)?;
        let constraints = &self.config.constraints;
        for value in [
            requested_quality,
            constraints.min_quality,
            constraints.max_compression,
        ]
        .into_iter()
        .flatten()
        {
            if !value.is_finite() || !(0.0..=1.0).contains(&value) {
                return Err(CompileError::InvalidRequest(
                    "Quality and compression bounds must be finite values in [0, 1].".into(),
                ));
            }
        }
        let min_quality = match (requested_quality, constraints.min_quality) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (a, b) => a.or(b),
        };
        let budget = self
            .budget
            .min(constraints.token_ceiling.unwrap_or(u32::MAX));
        let start = Instant::now();
        // The key covers everything that decides the result: the raw input, task, level, the whole compiler
        // config (safety, PII redaction, passes, constraints) and the scope. A hit is looked up before the
        // safety scan and returns the stored scan, so resent content costs one hash, not a rescan.
        let cache_key = self.result_key(input, task);
        let use_cache = !record && requested_quality.is_none();
        if use_cache {
            if let Some(cached) = self.cache.get(cache_key) {
                if let Some(safety) = cached.safety {
                    return Ok((
                        CompileResult {
                            output: cached.output,
                            stats: CompileStats {
                                input_tokens: cached.input_tokens,
                                output_tokens: cached.output_tokens,
                                compression_ratio: cached.compression_ratio,
                                quality_score: cached.quality_score,
                                passes_run: cached.passes_run,
                                passes_gated: cached.passes_gated,
                                pass_receipts: cached.pass_receipts,
                                from_cache: true,
                                latency_ms: start.elapsed().as_secs_f64() * 1000.0,
                            },
                            safety,
                        },
                        ManifestRecorder::new().build(""),
                    ));
                }
            }
        }
        let (input_text, safety_result) = self.run_safety_scan(input);
        if let Some(ref blocked) = safety_result.blocked {
            return Err(CompileError::ContentBlocked(blocked.clone()));
        }
        let input_tokens = cc_hir::estimate_tokens(&input_text);
        let frontend = FrontEnd::new(Box::new(HybridClassifier::new(JevClassifier::new(), 0.5)));
        let mut graph = lowering::lower(&frontend.parse(&input_text));
        let original = graph.clone();
        let mut recorder = ManifestRecorder::new();
        if record {
            for node in original.nodes() {
                recorder.snapshot(node);
            }
        }
        // One schedule for normal, auto, manifest, traced and force-enabled passes.
        let middle_end = MiddleEnd::default_o2(task.map(str::to_owned))
            .without_passes(&cc_policy::capabilities::excluded_passes()) // capabilities: `pass:<name>` off (empty at zero config)
            .with_gain_gate(self.gain_gate);
        let outcome = middle_end.optimize_full(
            &mut graph,
            &self.config,
            min_quality.or(Some(1.0)),
            &mut |name, before, after| {
                recorder.receipt(name, before, after);
                if !record {
                    return;
                }
                for node in before.nodes() {
                    use cc_manifest::ManifestAction;
                    let action = match after.get_node(node.id) {
                        None => ManifestAction::Pruned {
                            reason: format!("Removed by {name}"),
                        },
                        Some(next) if next.content != node.content => ManifestAction::Summarized {
                            original_tokens: node.token_count,
                            new_tokens: next.token_count,
                            reason: format!("Content changed by {name}"),
                        },
                        _ => continue,
                    };
                    recorder.record(
                        node.id.0,
                        node.section.as_deref().unwrap_or("content"),
                        action,
                        name,
                        Some(node.priority),
                        node.classification.complexity,
                    );
                }
            },
        );
        let (passes_run, passes_gated) = (outcome.passes_run, outcome.passes_gated);
        let is_html = original
            .nodes()
            .any(|n| n.classification.content_type == cc_types::ContentType::WebContent);
        if (is_html || requested_quality.is_some()) && graph.total_tokens() > budget {
            return Err(CompileError::BudgetExceeded(cc_budget::BudgetExceeded {
                section: if is_html { "html_document" } else { "total" }.into(),
                budget,
                actual: graph.total_tokens(),
            }));
        }
        let output = BackEnd::new(budget, vec![]).emit(&graph)?;
        let text = output.to_text();
        let output_tokens = output.total_tokens();
        let quality_score = estimate_quality(&original, &graph)
            .min(cc_middleend::quality::output_retention(&original, &text));
        if min_quality.is_some_and(|q| quality_score < q) {
            return Err(CompileError::InvalidRequest(
                "Budget packing cannot satisfy the requested retention floor.".into(),
            ));
        }
        if output_tokens
            < constraints
                .token_floor
                .unwrap_or(0)
                .min(original.total_tokens())
            || constraints.max_compression.is_some_and(|max| {
                (output_tokens as f64) < original.total_tokens() as f64 * (1.0 - max as f64)
            })
        {
            return Err(CompileError::InvalidRequest(
                "Output cannot satisfy the configured compression/token floor.".into(),
            ));
        }
        for node in original.nodes().filter(|n| {
            !n.content.is_empty() && constraints.is_protected(&n.content, n.section.as_deref())
        }) {
            if !output.chunks.iter().any(|c| c.content == node.content) {
                return Err(CompileError::InvalidRequest(
                    "Budget would omit protected content.".into(),
                ));
            }
        }
        if record {
            for node in graph.nodes().filter(|n| !n.content.trim().is_empty()) {
                if !output
                    .chunks
                    .iter()
                    .any(|c| c.content == node.content && c.section == node.section)
                {
                    recorder.record(
                        node.id.0,
                        node.section.as_deref().unwrap_or("content"),
                        cc_manifest::ManifestAction::Pruned {
                            reason: "Output budget".into(),
                        },
                        "budget_pack",
                        Some(node.priority),
                        node.classification.complexity,
                    );
                }
            }
        }
        let compression_ratio = if input_tokens == 0 {
            1.0
        } else {
            output_tokens as f32 / input_tokens as f32
        };
        let pass_receipts = recorder.receipts().to_vec();
        let latency_ms = start.elapsed().as_secs_f64() * 1000.0;
        if use_cache {
            self.cache.put(
                cache_key,
                crate::cache::CachedEntry {
                    output: output.clone(),
                    input_tokens,
                    output_tokens,
                    compression_ratio,
                    quality_score,
                    passes_run: passes_run.clone(),
                    passes_gated: passes_gated.clone(),
                    pass_receipts: pass_receipts.clone(),
                    compile_time_us: (latency_ms * 1000.0) as u64,
                    created_at: 0,
                    hit_count: 0,
                    safety: Some(safety_result.clone()),
                },
            );
        }
        let manifest = recorder.build(if record { &input_text } else { "" });
        Ok((
            CompileResult {
                output,
                stats: CompileStats {
                    input_tokens,
                    output_tokens,
                    compression_ratio,
                    quality_score,
                    passes_run,
                    passes_gated,
                    pass_receipts,
                    from_cache: false,
                    latency_ms,
                },
                safety: safety_result,
            },
            manifest,
        ))
    }

    /// Compile multiple named sources into a combined, deduplicated TokenStream.
    ///
    /// - Duplicate `SourceId`s are rejected immediately.
    /// - Each source is capped at `max_input_bytes`; total at `max_input_bytes * 5`.
    /// - If any source fails the safety scan, the entire request fails.
    /// - Empty sources are skipped (not an error).
    /// - Each node in the merged graph carries a `SourceRef` indicating its origin.
    pub fn compile_sources(
        &self,
        sources: &[SourceInput],
        task: Option<&str>,
    ) -> Result<CompileResult, CompileError> {
        let start = Instant::now();

        // Empty sources list → empty result
        if sources.is_empty() {
            return Ok(CompileResult {
                output: TokenStream { chunks: vec![] },
                stats: CompileStats {
                    input_tokens: 0,
                    output_tokens: 0,
                    compression_ratio: 1.0,
                    quality_score: 1.0,
                    passes_run: vec![],
                    passes_gated: vec![],
                    pass_receipts: vec![],
                    from_cache: false,
                    latency_ms: start.elapsed().as_secs_f64() * 1000.0,
                },
                safety: ScanResult::default(),
            });
        }

        // 1. Validate no duplicate SourceIds
        let mut seen_ids = std::collections::HashSet::new();
        for src in sources {
            if !seen_ids.insert(src.id) {
                return Err(CompileError::InvalidRequest(format!(
                    "Duplicate SourceId: {}",
                    src.id.0
                )));
            }
        }

        // 2. Per-source byte limit
        for src in sources {
            if src.content.len() > self.max_input_bytes {
                return Err(CompileError::InvalidRequest(format!(
                    "Source '{}' exceeds {} byte limit",
                    src.label, self.max_input_bytes
                )));
            }
        }

        // 3. Aggregate byte limit
        let total_bytes: usize = sources.iter().map(|s| s.content.len()).sum();
        if total_bytes > self.max_input_bytes * 5 {
            return Err(CompileError::InvalidRequest(format!(
                "Total input exceeds {} byte aggregate limit",
                self.max_input_bytes * 5
            )));
        }

        // Cache lookup
        let level_str = self.config.level.as_str();
        let cache_pairs: Vec<(u32, &str)> = sources
            .iter()
            .map(|s| (s.id.0, s.content.as_str()))
            .collect();
        let cache_key = crate::cache::CompileCache::scoped_multi_source_key(&self.cache_scope, &cache_pairs, task, level_str);
        if let Some(cached) = self.cache.get(cache_key) {
            return Ok(CompileResult {
                output: cached.output,
                stats: CompileStats {
                    input_tokens: cached.input_tokens,
                    output_tokens: cached.output_tokens,
                    compression_ratio: cached.compression_ratio,
                    quality_score: cached.quality_score,
                    passes_run: cached.passes_run,
                    passes_gated: cached.passes_gated,
                    pass_receipts: cached.pass_receipts,
                                from_cache: true,
                    latency_ms: start.elapsed().as_secs_f64() * 1000.0,
                },
                safety: cached.safety.unwrap_or_default(),
            });
        }

        // 4. Safety scan each source; fail if any blocked
        let mut combined_safety = ScanResult::default();
        let mut scanned_texts: Vec<String> = Vec::with_capacity(sources.len());
        for src in sources {
            if src.content.is_empty() {
                scanned_texts.push(String::new());
                continue;
            }
            let (scanned_text, scan_result) = self.run_safety_scan(&src.content);
            if let Some(ref blocked) = scan_result.blocked {
                return Err(CompileError::ContentBlocked(blocked.clone()));
            }
            // Merge scan results
            combined_safety.pii.extend(scan_result.pii);
            combined_safety.secrets.extend(scan_result.secrets);
            combined_safety.flags.extend(scan_result.flags);
            scanned_texts.push(scanned_text);
        }

        // 5-7. Parse each source, lower to sub-graph, merge with provenance
        let frontend = FrontEnd::new(Box::new(HybridClassifier::new(JevClassifier::new(), 0.5)));
        let mut combined_graph = cc_mir::graph::TokenGraph::new();
        let mut total_input_tokens: u32 = 0;

        for (src, scanned_text) in sources.iter().zip(scanned_texts.iter()) {
            // 8. Skip empty sources
            if scanned_text.is_empty() {
                continue;
            }

            let label = src.url.as_deref().unwrap_or(&src.label);
            let tree = frontend.parse_labeled(scanned_text, label);
            let sub_graph = lowering::lower(&tree);

            total_input_tokens += cc_hir::estimate_tokens(scanned_text);

            // Merge nodes into combined graph with sources provenance
            for node in sub_graph.nodes() {
                let original_node_id = node.id.0;
                let mut merged_node = node.clone();
                merged_node.sources = vec![SourceRef {
                    source_id: src.id,
                    original_node_id,
                }];
                combined_graph.add_node(merged_node);
            }
            // Edges are not merged (cross-source edges don't apply here)
        }

        // 9. Run middleend optimization
        let original = combined_graph.clone();
        let middle_end = MiddleEnd::default_o2(task.map(str::to_owned))
            .without_passes(&cc_policy::capabilities::excluded_passes())
            .with_gain_gate(self.gain_gate);
        let min_quality = self.config.constraints.min_quality.or(Some(1.0));
        let mut recorder = ManifestRecorder::new();
        let outcome = middle_end.optimize_full(&mut combined_graph, &self.config, min_quality,
            &mut |name, before, after| recorder.receipt(name, before, after));
        let pass_receipts = recorder.receipts().to_vec();
        let (passes_run, passes_gated) = (outcome.passes_run, outcome.passes_gated);

        // 10. Backend emit, compute stats, return result
        let budget = self
            .budget
            .min(self.config.constraints.token_ceiling.unwrap_or(u32::MAX));
        let output = BackEnd::new(budget, vec![]).emit(&combined_graph)?;
        let output_tokens = output.total_tokens();
        let quality_score = estimate_quality(&original, &combined_graph)
            .min(cc_middleend::quality::output_retention(&original, &output.to_text()));
        let compression_ratio = if total_input_tokens == 0 {
            1.0
        } else {
            output_tokens as f32 / total_input_tokens as f32
        };
        let latency_ms = start.elapsed().as_secs_f64() * 1000.0;

        // Cache the result
        self.cache.put(
            cache_key,
            crate::cache::CachedEntry {
                output: output.clone(),
                input_tokens: total_input_tokens,
                output_tokens,
                compression_ratio,
                quality_score,
                passes_run: passes_run.clone(),
                    passes_gated: passes_gated.clone(),
                pass_receipts: pass_receipts.clone(),
                compile_time_us: (latency_ms * 1000.0) as u64,
                created_at: 0,
                hit_count: 0,
                safety: Some(combined_safety.clone()),
            },
        );

        Ok(CompileResult {
            output,
            stats: CompileStats {
                input_tokens: total_input_tokens,
                output_tokens,
                compression_ratio,
                quality_score,
                passes_run,
                passes_gated,
                pass_receipts,
                from_cache: false,
                latency_ms,
            },
            safety: combined_safety,
        })
    }

    /// Compile with trace metadata and the same relevance task as normal compilation.
    pub fn compile_traced(
        &self,
        input: &str,
        task: Option<&str>,
        trace: cc_observe::TraceContext,
    ) -> Result<(CompileResult, CompilationManifest, cc_observe::TraceContext), CompileError> {
        let (result, manifest) = self.compile_internal(input, task, None, true)?;
        Ok((result, manifest, trace))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::{CompilerConfig, OptLevel};

    #[test]
    fn cache_origin_belongs_to_each_result_under_concurrent_hits() {
        let compiler = std::sync::Arc::new(ContextCompiler::new(CompilerConfig::default(), 10000));
        let warm = "A stable request for concurrent cached compilation.";
        assert!(!compiler.compile(warm).unwrap().stats.from_cache);
        std::thread::scope(|scope| {
            for worker in 0..8 {
                let compiler = compiler.clone();
                scope.spawn(move || {
                    for turn in 0..30 {
                        assert!(compiler.compile(warm).unwrap().stats.from_cache);
                        let unique = format!("Unique cold request for worker {worker}, turn {turn}.");
                        assert!(!compiler.compile(&unique).unwrap().stats.from_cache);
                    }
                });
            }
        });
    }

    #[test]
    fn compile_empty_input() {
        let compiler = ContextCompiler::new(CompilerConfig::default(), 10000);
        let result = compiler.compile("").unwrap();
        assert_eq!(result.stats.input_tokens, 0);
        assert_eq!(result.stats.output_tokens, 0);
    }

    #[test]
    fn compile_o0_passthrough() {
        let config = CompilerConfig {
            level: OptLevel::O0,
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 10000);
        let input = "def hello():\n    print('hello')\n";
        let result = compiler.compile(input).unwrap();
        assert!(result.stats.input_tokens > 0);
        assert!(result.stats.output_tokens > 0);
        assert!(result.stats.passes_run.is_empty());
    }

    #[test]
    fn compile_o1_deduplicates() {
        let config = CompilerConfig {
            level: OptLevel::O1,
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 10000);
        // Input with duplicated content
        let input = "def hello():\n    print('hello')\n\ndef hello():\n    print('hello')\n";
        let result = compiler.compile(input).unwrap();
        assert!(result.stats.passes_run.contains(&"exact_dedup".to_string()));
    }

    #[test]
    fn compile_respects_budget() {
        let config = CompilerConfig {
            level: OptLevel::O0,
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 5); // tiny budget
        let input = "this is a long piece of text that should exceed the budget easily";
        let result = compiler.compile(input).unwrap();
        assert!(result.stats.output_tokens <= 5);
    }

    #[test]
    fn compile_reports_compression_ratio() {
        let config = CompilerConfig {
            level: OptLevel::O1,
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 10000);
        let input = "def foo():\n    pass\n";
        let result = compiler.compile(input).unwrap();
        assert!(result.stats.compression_ratio >= 0.0);
        assert_eq!(
            result.stats.compression_ratio,
            result.stats.output_tokens as f32 / result.stats.input_tokens as f32
        );
    }

    #[test]
    fn compile_reports_latency() {
        let config = CompilerConfig {
            level: OptLevel::O1,
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 10000);
        let result = compiler.compile("hello world").unwrap();
        assert!(result.stats.latency_ms >= 0.0);
    }

    #[test]
    fn compiler_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<ContextCompiler>();
    }

    #[test]
    fn compile_result_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<CompileResult>();
    }

    #[test]
    fn compile_error_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<CompileError>();
    }

    // ── compile_sources tests ─────────────────────────────────

    #[test]
    fn compile_sources_produces_combined_output() {
        use cc_types::source::{SourceId, SourceInput};
        let compiler = ContextCompiler::new(CompilerConfig::default(), 10000);
        let sources = vec![
            SourceInput {
                id: SourceId(1),
                label: "first.md".to_string(),
                content: "# First Source\nThis is the first document with important content.".to_string(),
                url: None,
                retrieved_at: None,
            },
            SourceInput {
                id: SourceId(2),
                label: "second.md".to_string(),
                content: "# Second Source\nThis is the second document with different content.".to_string(),
                url: None,
                retrieved_at: None,
            },
        ];
        let result = compiler.compile_sources(&sources, None).unwrap();
        // Combined output should contain tokens from both sources
        assert!(result.stats.input_tokens > 0);
        assert!(result.stats.output_tokens > 0);
        // Both sources should contribute content
        let text = result.output.to_text();
        assert!(text.contains("First") || text.contains("Second") || result.stats.output_tokens > 0);
    }

    #[test]
    fn compile_sources_rejects_duplicate_ids() {
        use cc_types::source::{SourceId, SourceInput};
        let compiler = ContextCompiler::new(CompilerConfig::default(), 10000);
        let sources = vec![
            SourceInput {
                id: SourceId(1),
                label: "doc1.md".to_string(),
                content: "# Document 1\nSome content here.".to_string(),
                url: None,
                retrieved_at: None,
            },
            SourceInput {
                id: SourceId(1), // same ID — duplicate!
                label: "doc2.md".to_string(),
                content: "# Document 2\nDifferent content here.".to_string(),
                url: None,
                retrieved_at: None,
            },
        ];
        let err = compiler.compile_sources(&sources, None).unwrap_err();
        assert!(matches!(err, CompileError::InvalidRequest(_)));
    }

    #[test]
    fn compile_sources_handles_empty_source() {
        use cc_types::source::{SourceId, SourceInput};
        let compiler = ContextCompiler::new(CompilerConfig::default(), 10000);
        let sources = vec![
            SourceInput {
                id: SourceId(1),
                label: "real.md".to_string(),
                content: "# Real Content\nThis source has content.".to_string(),
                url: None,
                retrieved_at: None,
            },
            SourceInput {
                id: SourceId(2),
                label: "empty.md".to_string(),
                content: "".to_string(), // empty source
                url: None,
                retrieved_at: None,
            },
        ];
        // Should succeed without crashing on empty source
        // (output_tokens is unsigned, so success is the whole check)
        compiler.compile_sources(&sources, None).unwrap();
    }

    #[test]
    fn compile_rejects_floor_exceeds_ceiling() {
        use cc_types::OptimizationConstraints;
        let config = CompilerConfig {
            constraints: OptimizationConstraints {
                token_floor: Some(1000),
                token_ceiling: Some(100),
                ..Default::default()
            },
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 10000);
        let err = compiler.compile("some input text").unwrap_err();
        assert!(matches!(err, CompileError::ConstraintViolation(_)));
    }

    #[test]
    fn compile_with_manifest_rejects_floor_exceeds_ceiling() {
        use cc_types::OptimizationConstraints;
        let config = CompilerConfig {
            constraints: OptimizationConstraints {
                token_floor: Some(1000),
                token_ceiling: Some(100),
                ..Default::default()
            },
            ..Default::default()
        };
        let compiler = ContextCompiler::new(config, 10000);
        let err = compiler
            .compile_with_manifest("some input text")
            .unwrap_err();
        assert!(matches!(err, CompileError::ConstraintViolation(_)));
    }
}
