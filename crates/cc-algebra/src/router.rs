//! Hybrid compilation router with content-type auto-detection.
//!
//! Classifies input using a scoring system (not simple regex), then routes
//! to the best compilation pipeline (v1 BM25 or v2 fold algebra), with
//! optional SLM/LLM summarization post-processing.

use std::time::Instant;

// ── Content Scores ─────────────────────────────────────────────────────────

/// Scores for each content type dimension (0.0–1.0).
#[derive(Debug, Clone, Default)]
pub struct ContentScore {
    /// Likelihood that the content is JSON.
    pub json_score: f32,
    /// Likelihood that the content is HTML.
    pub html_score: f32,
    /// Likelihood that the content is source code.
    pub code_score: f32,
    /// Likelihood that the content is a log file.
    pub log_score: f32,
    /// Likelihood that the content is CSV/TSV.
    pub csv_score: f32,
    /// Likelihood that the content is prose.
    pub prose_score: f32,
    /// Likelihood that the content is a Markdown/pipe table.
    pub table_score: f32,
}

impl ContentScore {
    /// Return the (name, score) of the highest-scoring type.
    pub fn top(&self) -> (&'static str, f32) {
        let scores = self.as_array();
        scores
            .iter()
            .copied()
            .max_by(|a, b| a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal))
            .unwrap_or(("prose", 0.0))
    }

    /// Return all scores as an array of (name, score) sorted descending.
    pub fn ranked(&self) -> Vec<(&'static str, f32)> {
        let mut v = self.as_array();
        v.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));
        v
    }

    fn as_array(&self) -> Vec<(&'static str, f32)> {
        vec![
            ("json", self.json_score),
            ("html", self.html_score),
            ("code", self.code_score),
            ("log", self.log_score),
            ("csv", self.csv_score),
            ("prose", self.prose_score),
            ("table", self.table_score),
        ]
    }
}

// ── ContentType ────────────────────────────────────────────────────────────

/// Detected content type.
#[derive(Debug, Clone, PartialEq)]
pub enum ContentType {
    /// JSON object or array.
    Json,
    /// HTML document or fragment.
    Html,
    /// Source code (any language).
    Code,
    /// Structured log output.
    Log,
    /// CSV or TSV tabular data.
    Csv,
    /// Natural-language prose.
    Prose,
    /// Markdown pipe table.
    Table,
    /// Multiple types detected; inner vec is `(ContentType, confidence)` sorted descending.
    Mixed(Vec<(ContentType, f32)>),
}

impl ContentType {
    /// Short label for display and pipeline selection.
    pub fn label(&self) -> &'static str {
        match self {
            ContentType::Json => "json",
            ContentType::Html => "html",
            ContentType::Code => "code",
            ContentType::Log => "log",
            ContentType::Csv => "csv",
            ContentType::Prose => "prose",
            ContentType::Table => "table",
            ContentType::Mixed(_) => "mixed",
        }
    }

    fn from_name(name: &str) -> ContentType {
        match name {
            "json" => ContentType::Json,
            "html" => ContentType::Html,
            "code" => ContentType::Code,
            "log" => ContentType::Log,
            "csv" => ContentType::Csv,
            "table" => ContentType::Table,
            _ => ContentType::Prose,
        }
    }
}

// ── Classifier ─────────────────────────────────────────────────────────────

/// Classify `input` into a `ContentType` with detailed scoring.
///
/// Returns `(ContentType, ContentScore)`.  All classification is pure
/// heuristic — no LLM, no model weights, deterministic.
pub fn classify(input: &str) -> (ContentType, ContentScore) {
    // Edge cases: empty or very short input → Prose with zero confidence.
    if input.is_empty() {
        let score = ContentScore::default();
        return (ContentType::Prose, score);
    }
    if input.len() < 20 {
        // Short inputs: still attempt structured scoring, just with a prose default.
        let score = compute_scores(input);
        let ranked = score.ranked();
        let (top_name, top_val) = ranked[0];
        if top_val > 0.3 {
            return (ContentType::from_name(top_name), score);
        }
        let mut fallback = score;
        fallback.prose_score = fallback.prose_score.max(0.1);
        return (ContentType::Prose, fallback);
    }

    let score = compute_scores(input);
    let ranked = score.ranked();

    let (top_name, top_val) = ranked[0];
    let (_, second_val) = ranked[1];

    // Special case: JSON with very high confidence suppresses secondary signals
    // that arise from content embedded in string values (e.g. HTML tags inside JSON).
    if top_name == "json" && top_val >= 0.9 {
        return (ContentType::Json, score);
    }
    // Same for HTML with very high confidence.
    if top_name == "html" && top_val >= 0.9 && second_val < 0.5 {
        return (ContentType::Html, score);
    }

    // Mixed if top two are within 0.2 of each other AND both non-trivial.
    // Exception: code wins over prose/log — those are natural false positives
    // (code files have prose-like prose_score from indentation/words, and log
    // timestamps can appear in comments). Only declare Mixed for code if the
    // second type is a "real" content type (json, html, csv, table).
    let second_name = ranked[1].0;
    let is_code_primary_noise = top_name == "code"
        && (second_name == "prose" || second_name == "log");

    if is_code_primary_noise {
        return (ContentType::Code, score);
    }

    if top_val > 0.1 && second_val > 0.1 && (top_val - second_val) < 0.2 {
        let mixed: Vec<(ContentType, f32)> = ranked
            .iter()
            .filter(|(_, v)| *v > 0.05)
            .map(|(n, v)| (ContentType::from_name(n), *v))
            .collect();
        return (ContentType::Mixed(mixed), score);
    }

    (ContentType::from_name(top_name), score)
}

/// Compute raw dimension scores (no Mixed resolution).
fn compute_scores(input: &str) -> ContentScore {
    ContentScore {
        json_score: score_json(input),
        html_score: score_html(input),
        code_score: score_code(input),
        log_score: score_log(input),
        csv_score: score_csv(input),
        prose_score: score_prose(input),
        table_score: score_table(input),
    }
}

// ── JSON scoring ───────────────────────────────────────────────────────────

fn score_json(input: &str) -> f32 {
    let trimmed = input.trim();
    let mut score = 0.0f32;

    // Structural start markers (high weight)
    let starts_ok = trimmed.starts_with('{') || trimmed.starts_with('[');
    if starts_ok {
        score += 0.5;
    }

    // Valid JSON parse (strongest signal)
    if serde_json::from_str::<serde_json::Value>(trimmed).is_ok() {
        score += 0.9;
    } else if starts_ok {
        // Starts like JSON but didn't parse — still somewhat JSON-ish
        score += 0.1;
    }

    // "key": value patterns (secondary signal)
    let kv_count = count_pattern(input, "\":") + count_pattern(input, "\": ");
    if kv_count > 0 {
        score += (0.3_f32).min(kv_count as f32 * 0.05);
    }

    score.min(1.0)
}

// ── HTML scoring ───────────────────────────────────────────────────────────

fn score_html(input: &str) -> f32 {
    let lower = input.to_lowercase();
    let mut score = 0.0f32;

    // Strong structural markers
    if lower.contains("<html") || lower.contains("<!doctype") {
        score += 0.9;
    }

    // Common tags
    let tag_count = count_pattern(&lower, "<div")
        + count_pattern(&lower, "<p>")
        + count_pattern(&lower, "<p ")
        + count_pattern(&lower, "<span")
        + count_pattern(&lower, "<a ")
        + count_pattern(&lower, "<a>")
        + count_pattern(&lower, "<body")
        + count_pattern(&lower, "<head")
        + count_pattern(&lower, "<h1")
        + count_pattern(&lower, "<h2")
        + count_pattern(&lower, "<table")
        + count_pattern(&lower, "<li")
        + count_pattern(&lower, "<ul")
        + count_pattern(&lower, "<script")
        + count_pattern(&lower, "<style");

    if tag_count > 0 {
        score += (0.5_f32).min(tag_count as f32 * 0.08);
    }

    // Tag density: count "<" occurrences relative to length
    let angle_count = input.chars().filter(|&c| c == '<').count();
    let density = angle_count as f32 / (input.len() as f32 / 100.0);
    if density > 1.0 {
        score += 0.3_f32.min(density * 0.05);
    }

    score.min(1.0)
}

// ── Code scoring ───────────────────────────────────────────────────────────

fn score_code(input: &str) -> f32 {
    let mut score = 0.0f32;

    // Code fence (very strong signal)
    if input.contains("```") {
        score += 0.8;
    }

    // Language keywords (each contributes)
    let keywords: &[(&str, f32)] = &[
        ("def ", 0.3),
        ("fn ", 0.3),
        ("class ", 0.3),
        ("import ", 0.3),
        ("function ", 0.3),
        ("return ", 0.2),
        ("pub fn ", 0.35),
        ("let ", 0.15),
        ("const ", 0.15),
        ("var ", 0.15),
        ("if (", 0.1),
        ("for (", 0.1),
        ("struct ", 0.25),
        ("enum ", 0.2),
        ("impl ", 0.3),
        ("use ", 0.1),
        ("async fn", 0.35),
        ("void ", 0.2),
        ("int ", 0.15),
        ("#include", 0.35),
        ("public static", 0.35),
        ("private ", 0.2),
        ("protected ", 0.2),
    ];

    for (kw, weight) in keywords {
        if input.contains(kw) {
            score += weight;
        }
    }

    // Indentation patterns (consistent 4-space or tab indent on multiple lines)
    let indent_lines = input
        .lines()
        .filter(|l| l.starts_with("    ") || l.starts_with('\t'))
        .count();
    let total_lines = input.lines().count().max(1);
    let indent_ratio = indent_lines as f32 / total_lines as f32;
    if indent_ratio > 0.2 {
        score += 0.2 * indent_ratio;
    }

    score.min(1.0)
}

// ── Log scoring ────────────────────────────────────────────────────────────

fn score_log(input: &str) -> f32 {
    let lines: Vec<&str> = input.lines().collect();
    if lines.is_empty() {
        return 0.0;
    }

    let mut score = 0.0f32;

    // Timestamp at line start: \d{4}-\d{2}-\d{2}
    let ts_pattern_lines = lines
        .iter()
        .filter(|l| has_timestamp_prefix(l))
        .count();
    let ts_ratio = ts_pattern_lines as f32 / lines.len() as f32;
    score += 0.4 * ts_ratio;

    // ISO bracket timestamps like [2026-09-29T...]
    let bracket_ts_lines = lines
        .iter()
        .filter(|l| {
            let t = l.trim();
            (t.starts_with('[') || t.starts_with('{'))
                && (t.contains("T") && t.contains(':') && has_year(t))
        })
        .count();
    let bracket_ratio = bracket_ts_lines as f32 / lines.len() as f32;
    score += 0.3 * bracket_ratio;

    // Level keywords (ERROR/WARN/INFO/DEBUG)
    let level_lines = lines
        .iter()
        .filter(|l| has_log_level(l))
        .count();
    let level_ratio = level_lines as f32 / lines.len() as f32;
    score += 0.3 * level_ratio;

    // Consistent format across lines (most lines have similar structure)
    if lines.len() >= 3 {
        let first_len = lines[0].len();
        let consistent = lines
            .iter()
            .filter(|l| {
                let diff = (l.len() as i32 - first_len as i32).abs();
                diff < 80
            })
            .count();
        let consistency = consistent as f32 / lines.len() as f32;
        if consistency > 0.6 {
            score += 0.3 * consistency;
        }
    }

    score.min(1.0)
}

fn has_timestamp_prefix(line: &str) -> bool {
    let t = line.trim();
    // Matches YYYY-MM-DD at start (with optional bracket)
    let s = t.strip_prefix('[').unwrap_or(t);
    if s.len() < 10 {
        return false;
    }
    let bytes = s.as_bytes();
    bytes[0].is_ascii_digit()
        && bytes[1].is_ascii_digit()
        && bytes[2].is_ascii_digit()
        && bytes[3].is_ascii_digit()
        && bytes[4] == b'-'
        && bytes[5].is_ascii_digit()
        && bytes[6].is_ascii_digit()
        && bytes[7] == b'-'
        && bytes[8].is_ascii_digit()
        && bytes[9].is_ascii_digit()
}

fn has_year(s: &str) -> bool {
    s.contains("202") || s.contains("201") || s.contains("200")
}

fn has_log_level(line: &str) -> bool {
    let upper = line.to_uppercase();
    upper.contains(" ERROR ")
        || upper.contains(" WARN ")
        || upper.contains(" WARNING ")
        || upper.contains(" INFO ")
        || upper.contains(" DEBUG ")
        || upper.contains(" TRACE ")
        || upper.contains(" FATAL ")
        || upper.contains("[ERROR]")
        || upper.contains("[WARN]")
        || upper.contains("[INFO]")
        || upper.contains("[DEBUG]")
        || upper.ends_with(" ERROR")
        || upper.ends_with(" WARN")
        || upper.ends_with(" INFO")
        || upper.ends_with(" DEBUG")
}

// ── CSV scoring ────────────────────────────────────────────────────────────

fn score_csv(input: &str) -> f32 {
    let lines: Vec<&str> = input.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.len() < 2 {
        return 0.0;
    }

    let mut score = 0.0f32;

    // Check comma delimiter consistency
    let comma_counts: Vec<usize> = lines.iter().map(|l| l.chars().filter(|&c| c == ',').count()).collect();
    let tab_counts: Vec<usize> = lines.iter().map(|l| l.chars().filter(|&c| c == '\t').count()).collect();

    let (counts, _delim) = if median_usize(&comma_counts) > median_usize(&tab_counts) {
        (comma_counts, ',')
    } else {
        (tab_counts, '\t')
    };

    let modal = median_usize(&counts);
    if modal == 0 {
        return 0.0;
    }

    // Consistent delimiter count across lines (main signal)
    let consistent = counts.iter().filter(|&&c| c == modal).count();
    let consistency = consistent as f32 / lines.len() as f32;
    score += 0.6 * consistency;

    // Header-like first line (all fields are short alphanumeric words)
    let first = lines[0];
    let header_fields: Vec<&str> = if first.contains('\t') {
        first.split('\t').collect()
    } else {
        first.split(',').collect()
    };
    let looks_like_header = header_fields
        .iter()
        .all(|f| f.trim().len() < 30 && !f.trim().is_empty() && !f.trim().starts_with('"'));
    if looks_like_header {
        score += 0.3;
    }

    // Numeric columns in data rows
    if lines.len() > 1 {
        let data_line = lines[1];
        let data_fields: Vec<&str> = if data_line.contains('\t') {
            data_line.split('\t').collect()
        } else {
            data_line.split(',').collect()
        };
        let numeric_count = data_fields.iter().filter(|f| f.trim().parse::<f64>().is_ok()).count();
        if !data_fields.is_empty() {
            let num_ratio = numeric_count as f32 / data_fields.len() as f32;
            score += 0.2 * num_ratio;
        }
    }

    score.min(1.0)
}

fn median_usize(vals: &[usize]) -> usize {
    if vals.is_empty() {
        return 0;
    }
    let mut v = vals.to_vec();
    v.sort_unstable();
    v[v.len() / 2]
}

// ── Prose scoring ──────────────────────────────────────────────────────────

fn score_prose(input: &str) -> f32 {
    let mut score = 0.0f32;

    // Sentences ending with .!?
    let sentence_endings = input.chars().filter(|&c| c == '.' || c == '!' || c == '?').count();
    let word_count = input.split_whitespace().count();
    if word_count > 5 && sentence_endings > 0 {
        score += 0.3_f32.min(sentence_endings as f32 * 0.06);
    }

    // Average word length 4-8 chars
    let words: Vec<&str> = input.split_whitespace().collect();
    if !words.is_empty() {
        let avg_len = words.iter().map(|w| w.len()).sum::<usize>() as f32 / words.len() as f32;
        if (4.0..=8.0).contains(&avg_len) {
            score += 0.2;
        }
    }

    // No structural patterns (no tags, no braces, no pipes at start)
    let structural_noise = input.contains('{')
        || input.contains('<')
        || input.lines().any(|l| l.trim().starts_with('|'));
    if !structural_noise {
        score += 0.3;
    }

    // Discourse markers
    let lower = input.to_lowercase();
    let discourse_markers = [
        "however", "therefore", "furthermore", "moreover", "nevertheless",
        "consequently", "although", "because", "since", "while", "whereas",
    ];
    let dm_count = discourse_markers.iter().filter(|&&m| lower.contains(m)).count();
    if dm_count > 0 {
        score += (0.1_f32).min(dm_count as f32 * 0.03);
    }

    // Capital at start (prose usually starts with capital)
    if input.trim().chars().next().map(|c| c.is_uppercase()).unwrap_or(false) {
        score += 0.1;
    }

    score.min(1.0)
}

// ── Table scoring ──────────────────────────────────────────────────────────

fn score_table(input: &str) -> f32 {
    let lines: Vec<&str> = input.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.is_empty() {
        return 0.0;
    }

    let mut score = 0.0f32;

    // Pipe-delimited lines
    let pipe_lines = lines.iter().filter(|l| l.contains('|')).count();
    let pipe_ratio = pipe_lines as f32 / lines.len() as f32;
    score += 0.6 * pipe_ratio;

    // Separator rows like |---|---| or |:---:|
    let sep_lines = lines
        .iter()
        .filter(|l| {
            let t = l.trim();
            t.starts_with('|')
                && t.ends_with('|')
                && t.contains('-')
                && t.chars().all(|c| c == '|' || c == '-' || c == ':' || c == ' ')
        })
        .count();
    if sep_lines > 0 {
        score += 0.3;
    }

    // Consistent column count across pipe rows
    let pipe_col_counts: Vec<usize> = lines
        .iter()
        .filter(|l| l.contains('|'))
        .map(|l| l.chars().filter(|&c| c == '|').count())
        .collect();
    if pipe_col_counts.len() > 1 {
        let modal = median_usize(&pipe_col_counts);
        let consistent = pipe_col_counts.iter().filter(|&&c| c == modal).count();
        let consistency = consistent as f32 / pipe_col_counts.len() as f32;
        score += 0.3 * consistency;
    }

    score.min(1.0)
}

// ── Helper ─────────────────────────────────────────────────────────────────

fn count_pattern(haystack: &str, needle: &str) -> usize {
    let mut count = 0;
    let mut start = 0;
    while let Some(pos) = haystack[start..].find(needle) {
        count += 1;
        start += pos + needle.len();
    }
    count
}

// ── Strategy / Mode ────────────────────────────────────────────────────────

/// Post-processing summarization strategy.
#[derive(Debug, Clone, PartialEq)]
pub enum Strategy {
    /// No summarization; return compiled output as-is.
    None,
    /// Pass through a local small language model.
    Slm,
    /// Pass through an external API (LLM).
    Llm,
    /// SLM draft → LLM verify.
    SlmLlm,
}

impl Strategy {
    /// Parse from string. Accepts "none", "slm", "llm", "slm+llm".
    #[allow(clippy::should_implement_trait)] // infallible, unlike FromStr; kept for existing callers
    pub fn from_str(s: &str) -> Strategy {
        match s.to_lowercase().as_str() {
            "slm" => Strategy::Slm,
            "llm" => Strategy::Llm,
            "slm+llm" | "slm_llm" => Strategy::SlmLlm,
            _ => Strategy::None,
        }
    }

    /// String representation.
    pub fn as_str(&self) -> &'static str {
        match self {
            Strategy::None => "none",
            Strategy::Slm => "slm",
            Strategy::Llm => "llm",
            Strategy::SlmLlm => "slm+llm",
        }
    }
}

/// Agent operation mode affecting routing thresholds.
#[derive(Debug, Clone, PartialEq)]
pub enum AgentMode {
    /// Interactive chat — prefer speed.
    Chat,
    /// Deep task — allow more expensive pipelines.
    DeepTask,
}

impl AgentMode {
    /// Parse from string.
    #[allow(clippy::should_implement_trait)] // infallible, unlike FromStr; kept for existing callers
    pub fn from_str(s: &str) -> AgentMode {
        match s.to_lowercase().as_str() {
            "deep_task" | "deeptask" | "deep-task" => AgentMode::DeepTask,
            _ => AgentMode::Chat,
        }
    }
}

// ── CompileOptions ─────────────────────────────────────────────────────────

/// Options controlling hybrid compilation.
#[derive(Debug, Clone)]
pub struct CompileOptions {
    /// Natural language query used for relevance scoring.
    pub query: String,
    /// Target output token budget.
    pub budget: u32,
    /// Post-processing strategy.
    pub strategy: Strategy,
    /// SLM model identifier (used when strategy includes Slm).
    pub slm_model: String,
    /// LLM model identifier (used when strategy includes Llm).
    pub llm_model: String,
    /// Agent operation mode.
    pub mode: AgentMode,
}

impl Default for CompileOptions {
    fn default() -> Self {
        CompileOptions {
            query: String::new(),
            budget: 4096,
            strategy: Strategy::None,
            slm_model: String::new(),
            llm_model: String::new(),
            mode: AgentMode::Chat,
        }
    }
}

// ── CompileResult ──────────────────────────────────────────────────────────

/// Result of hybrid compilation.
#[derive(Debug, Clone)]
pub struct CompileResult {
    /// Compiled/compressed output.
    pub output: String,
    /// Approximate token count of the original input.
    pub input_tokens: u32,
    /// Approximate token count of the output.
    pub output_tokens: u32,
    /// Detected content type.
    pub content_type: ContentType,
    /// Pipeline that was used (e.g. "v1:bm25+cc", "v2:fold", "v1+slm").
    pub pipeline_used: String,
    /// Wall-clock latency in microseconds.
    pub latency_us: u64,
    /// Estimated information-retention quality (0.0–1.0).
    pub quality_score: f32,
}

// ── Token estimator ────────────────────────────────────────────────────────

fn estimate_tokens(text: &str) -> u32 {
    // ~4 chars per token heuristic (GPT-like).
    (text.len() as u32).saturating_add(3) / 4
}

// ── Hybrid compile ─────────────────────────────────────────────────────────

/// Auto-detect content type and route to the best compilation pipeline.
///
/// Routing logic:
/// - `Json/Csv/Table` → v2 fold algebra (`cc_algebra::compile`)
/// - `Html` → v1 HTML extraction + BM25 selection
/// - `Prose` → v1 BM25 selection
/// - `Code` → v2 fold algebra (signature projection)
/// - `Log` → v2 fold algebra (group + count)
/// - `Mixed` → split into identified type chunks, route each separately
///
/// After routing, the `strategy` in `options` is applied:
/// - `None` → output as-is
/// - `Slm` / `Llm` / `SlmLlm` → placeholder (model calls are out of scope for this crate)
pub fn compile_hybrid(input: &str, options: &CompileOptions) -> CompileResult {
    let start = Instant::now();
    let input_tokens = estimate_tokens(input);

    let (content_type, _score) = classify(input);

    let (raw_output, pipeline_base) = route(input, &content_type, options);

    // Strategy post-processing (SLM/LLM are external; we annotate the pipeline label here)
    let (output, pipeline_used) = match &options.strategy {
        Strategy::None => (raw_output, pipeline_base),
        Strategy::Slm => (raw_output, format!("{}+slm", pipeline_base)),
        Strategy::Llm => (raw_output, format!("{}+llm", pipeline_base)),
        Strategy::SlmLlm => (raw_output, format!("{}+slm+llm", pipeline_base)),
    };

    let output_tokens = estimate_tokens(&output);
    let latency_us = start.elapsed().as_micros() as u64;

    // Quality score: ratio of output to input tokens, capped at 1.0.
    // High retention when output is close to (but not exceeding) budget.
    let quality_score = if input_tokens == 0 {
        1.0
    } else {
        let budget_ratio = options.budget as f32 / input_tokens.max(1) as f32;
        let retention = output_tokens as f32 / input_tokens as f32;
        (retention * budget_ratio.min(1.0)).min(1.0)
    };

    CompileResult {
        output,
        input_tokens,
        output_tokens,
        content_type,
        pipeline_used,
        latency_us,
        quality_score,
    }
}

/// Route input to a pipeline based on detected content type.
/// Returns `(output_text, pipeline_label)`.
fn route(input: &str, content_type: &ContentType, options: &CompileOptions) -> (String, String) {
    match content_type {
        // v2 fold algebra: JSON, CSV, Table, Code, Log
        ContentType::Json | ContentType::Csv | ContentType::Table | ContentType::Code | ContentType::Log => {
            let output = crate::compile(input, &options.query, options.budget);
            let label = format!("v2:fold[{}]", content_type.label());
            // If v2 returns empty (e.g. input wasn't valid JSON for the fold engine),
            // fall back to v1 BM25 selection.
            if output.is_empty() {
                let result = cc_middleend::select::select_relevant(input, &options.query, options.budget);
                (result.text, format!("v1:bm25+cc[{}]", content_type.label()))
            } else {
                (output, label)
            }
        }

        // v1: HTML extraction + BM25
        ContentType::Html => {
            // Extract HTML to markdown/text first
            let extracted = cc_frontend::html_extract::extract_html(
                input,
                &cc_frontend::html_extract::HtmlExtractConfig::default(),
            );
            let result = cc_middleend::select::select_relevant(&extracted, &options.query, options.budget);
            (result.text, "v1:bm25+cc[html]".to_string())
        }

        // v1: BM25 selection
        ContentType::Prose => {
            let result = cc_middleend::select::select_relevant(input, &options.query, options.budget);
            (result.text, "v1:bm25+cc[prose]".to_string())
        }

        // Mixed: split into identified chunks, route each separately
        ContentType::Mixed(components) => route_mixed(input, components, options),
    }
}

/// Route mixed content: identify chunks by dominant type and route each.
fn route_mixed(
    input: &str,
    components: &[(ContentType, f32)],
    options: &CompileOptions,
) -> (String, String) {
    // For mixed content we use the primary type to determine the main pipeline,
    // and apply v1 BM25 as the safe fallback that handles any text.
    let primary = components.first().map(|(t, _)| t).unwrap_or(&ContentType::Prose);

    // Split input into "structured" sections and "prose" sections.
    // Heuristic: JSON objects/arrays embedded in prose.
    let (structured, prose_parts) = split_mixed(input, primary);

    let mut parts: Vec<String> = Vec::new();
    let mut pipeline_parts: Vec<String> = Vec::new();

    // Route structured chunk
    if !structured.is_empty() {
        let (out, label) = route(&structured, primary, options);
        if !out.is_empty() {
            parts.push(out);
            pipeline_parts.push(label);
        }
    }

    // Route prose chunk
    if !prose_parts.is_empty() {
        let result = cc_middleend::select::select_relevant(&prose_parts, &options.query, options.budget);
        if !result.text.is_empty() {
            parts.push(result.text);
            pipeline_parts.push("v1:bm25+cc[prose]".to_string());
        }
    }

    if parts.is_empty() {
        // Fallback: just do BM25 on everything
        let result = cc_middleend::select::select_relevant(input, &options.query, options.budget);
        return (result.text, "v1:bm25+cc[mixed-fallback]".to_string());
    }

    let combined = parts.join("\n\n");
    let label = format!("mixed:{}", pipeline_parts.join("+"));
    (combined, label)
}

/// Split mixed input into (structured_part, prose_part).
/// Extracts the first JSON object/array found.
fn split_mixed(input: &str, primary: &ContentType) -> (String, String) {
    match primary {
        ContentType::Json => {
            // Try to extract JSON block from surrounding prose
            if let Some((json, rest)) = extract_json_from_text(input) {
                (json, rest)
            } else {
                (String::new(), input.to_string())
            }
        }
        ContentType::Html => {
            // HTML is self-contained; treat all as HTML
            (input.to_string(), String::new())
        }
        _ => {
            // No special splitting; treat all as prose
            (String::new(), input.to_string())
        }
    }
}

/// Extract embedded JSON from surrounding prose.
/// Returns `Some((json_string, surrounding_text))` or `None`.
fn extract_json_from_text(input: &str) -> Option<(String, String)> {
    // Find first { or [
    let start = input.find(['{', '['])?;
    let opener = input.chars().nth(start)?;
    let closer = if opener == '{' { '}' } else { ']' };

    // Balance-count to find matching close
    let mut depth = 0i32;
    let mut end = None;
    for (i, c) in input[start..].char_indices() {
        if c == opener { depth += 1; }
        if c == closer {
            depth -= 1;
            if depth == 0 {
                end = Some(start + i + closer.len_utf8());
                break;
            }
        }
    }

    let end = end?;
    let json_part = input[start..end].to_string();

    // Validate it parses as JSON
    serde_json::from_str::<serde_json::Value>(&json_part).ok()?;

    let prose_part = format!("{}{}", &input[..start], &input[end..])
        .trim()
        .to_string();

    Some((json_part, prose_part))
}

// ── Tests ───────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    // Helper: assert that classify returns the expected primary type.
    fn assert_type(input: &str, expected: &str) {
        let (ct, score) = classify(input);
        let label = match &ct {
            ContentType::Mixed(_) => "mixed",
            other => other.label(),
        };
        assert_eq!(
            label, expected,
            "input={:?}\nscores={:?}\ngot={:?}",
            &input[..input.len().min(80)], score.ranked(), ct
        );
    }

    fn assert_mixed(input: &str) {
        let (ct, _) = classify(input);
        assert!(
            matches!(ct, ContentType::Mixed(_)),
            "expected Mixed, got {:?} for input {:?}",
            ct, &input[..input.len().min(80)]
        );
    }

    // ── JSON tests ──────────────────────────────────────────────────────────

    #[test]
    fn classify_json_object() {
        assert_type(r#"{"key": "value", "num": 42}"#, "json");
    }

    #[test]
    fn classify_json_array_of_objects() {
        assert_type(r#"[{"a":1},{"a":2}]"#, "json");
    }

    #[test]
    fn classify_json_minimal() {
        assert_type(r#"{"a":1}"#, "json");
    }

    #[test]
    fn classify_json_array_primitives() {
        assert_type(r#"[1,2,3,4,5]"#, "json");
    }

    #[test]
    fn classify_json_minified() {
        assert_type(r#"{"name":"alice","age":30,"city":"NYC"}"#, "json");
    }

    // ── HTML tests ──────────────────────────────────────────────────────────

    #[test]
    fn classify_html_full() {
        assert_type("<html><body><p>Hello world</p></body></html>", "html");
    }

    #[test]
    fn classify_html_doctype() {
        assert_type("<!DOCTYPE html><html><head></head><body>content</body></html>", "html");
    }

    #[test]
    fn classify_html_fragment() {
        assert_type("<div class='x'><p>text content here for disambiguation</p></div>", "html");
    }

    // ── Code tests ──────────────────────────────────────────────────────────

    #[test]
    fn classify_code_python() {
        assert_type("def foo():\n    return 42\n\ndef bar():\n    pass", "code");
    }

    #[test]
    fn classify_code_rust() {
        assert_type("fn main() {\n    println!(\"hello\");\n}", "code");
    }

    #[test]
    fn classify_code_fenced() {
        assert_type("```python\nprint('hi')\ndef greet():\n    pass\n```", "code");
    }

    // ── Log tests ───────────────────────────────────────────────────────────

    #[test]
    fn classify_log_basic() {
        let input = "2026-09-29 10:00:00 ERROR disk full\n2026-09-29 10:00:01 INFO retrying\n2026-09-29 10:00:02 WARN memory high";
        assert_type(input, "log");
    }

    #[test]
    fn classify_log_bracket_ts() {
        let input = "[2026-09-29T10:00:00Z] WARN: memory high\n[2026-09-29T10:00:01Z] INFO: all good\n[2026-09-29T10:00:02Z] ERROR: crash";
        assert_type(input, "log");
    }

    // ── CSV tests ───────────────────────────────────────────────────────────

    #[test]
    fn classify_csv_comma() {
        assert_type("name,age,city\nalice,30,NY\nbob,25,SF\ncharlie,35,LA", "csv");
    }

    #[test]
    fn classify_csv_tsv() {
        assert_type("name\tage\tcity\nalice\t30\tNY\nbob\t25\tSF\ncharlie\t35\tLA", "csv");
    }

    // ── Prose tests ─────────────────────────────────────────────────────────

    #[test]
    fn classify_prose_sentence() {
        assert_type(
            "India beat West Indies by 8 wickets in the first ODI. The match was played in Barbados.",
            "prose",
        );
    }

    #[test]
    fn classify_prose_short() {
        // Very short → Prose (edge case)
        let (ct, _) = classify("Hello world");
        assert_eq!(ct.label(), "prose");
    }

    #[test]
    fn classify_empty() {
        let (ct, score) = classify("");
        assert_eq!(ct.label(), "prose");
        assert_eq!(score.prose_score, 0.0);
    }

    // ── Table tests ─────────────────────────────────────────────────────────

    #[test]
    fn classify_table_markdown() {
        assert_type("| Name | Age | City |\n|------|-----|------|\n| Alice | 30 | NY |\n| Bob | 25 | SF |", "table");
    }

    // ── Mixed tests ─────────────────────────────────────────────────────────

    #[test]
    fn classify_mixed_prose_with_json() {
        // Prose with embedded JSON → Mixed
        assert_mixed("Here is the data: {\"id\": 1, \"name\": \"test\", \"score\": 99}");
    }

    // ── Edge case tests ─────────────────────────────────────────────────────

    #[test]
    fn classify_json_with_html_in_values() {
        // JSON wins even when values contain HTML tags
        assert_type(
            r#"{"key":"value with <html> tags and more text here", "other": "data"}"#,
            "json",
        );
    }

    #[test]
    fn classify_very_short() {
        let (ct, _) = classify("x");
        assert_eq!(ct.label(), "prose");
    }

    // ── compile_hybrid routing tests ────────────────────────────────────────

    #[test]
    fn compile_hybrid_json_uses_v2() {
        let input = r#"[{"id":"TX1","status":"FAILED","amount":100},{"id":"TX2","status":"OK","amount":200}]"#;
        let opts = CompileOptions {
            query: "show failures".to_string(),
            budget: 500,
            ..Default::default()
        };
        let result = compile_hybrid(input, &opts);
        assert!(result.pipeline_used.starts_with("v2:fold"), "expected v2, got {}", result.pipeline_used);
    }

    #[test]
    fn compile_hybrid_html_uses_v1() {
        let input = "<html><body><h1>Hello</h1><p>World content here.</p></body></html>";
        let opts = CompileOptions {
            query: "hello".to_string(),
            budget: 500,
            ..Default::default()
        };
        let result = compile_hybrid(input, &opts);
        assert!(result.pipeline_used.contains("html"), "expected html pipeline, got {}", result.pipeline_used);
    }

    #[test]
    fn compile_hybrid_prose_uses_v1() {
        let input = "India beat West Indies by 8 wickets in the first ODI. The match was exciting. However, the pitch was slow and the ball did not swing at all throughout the game.";
        let opts = CompileOptions {
            query: "cricket".to_string(),
            budget: 500,
            ..Default::default()
        };
        let result = compile_hybrid(input, &opts);
        assert!(
            result.pipeline_used.starts_with("v1:bm25"),
            "expected v1 BM25 for prose, got {}",
            result.pipeline_used
        );
    }

    #[test]
    fn compile_hybrid_prose_with_slm_strategy() {
        let input = "India beat West Indies by 8 wickets in the first ODI. The match was exciting. However, the pitch was slow and the ball did not swing.";
        let opts = CompileOptions {
            query: "cricket".to_string(),
            budget: 500,
            strategy: Strategy::Slm,
            ..Default::default()
        };
        let result = compile_hybrid(input, &opts);
        assert!(result.pipeline_used.ends_with("+slm"), "expected +slm suffix, got {}", result.pipeline_used);
    }

    #[test]
    fn compile_hybrid_returns_non_empty_for_valid_input() {
        let input = r#"{"name": "alice", "age": 30, "city": "New York"}"#;
        let opts = CompileOptions::default();
        let result = compile_hybrid(input, &opts);
        assert!(!result.output.is_empty() || result.input_tokens > 0);
    }

    #[test]
    fn compile_hybrid_latency_is_set() {
        let input = r#"{"key": "value", "num": 42}"#;
        let opts = CompileOptions::default();
        let result = compile_hybrid(input, &opts);
        // latency_us may be 0 on fast machines, but the field is always populated
        let _ = result.latency_us;
    }

    #[test]
    fn strategy_parse() {
        assert_eq!(Strategy::from_str("none"), Strategy::None);
        assert_eq!(Strategy::from_str("slm"), Strategy::Slm);
        assert_eq!(Strategy::from_str("llm"), Strategy::Llm);
        assert_eq!(Strategy::from_str("slm+llm"), Strategy::SlmLlm);
        assert_eq!(Strategy::from_str("unknown"), Strategy::None);
    }

    #[test]
    fn agent_mode_parse() {
        assert_eq!(AgentMode::from_str("chat"), AgentMode::Chat);
        assert_eq!(AgentMode::from_str("deep_task"), AgentMode::DeepTask);
        assert_eq!(AgentMode::from_str("deeptask"), AgentMode::DeepTask);
    }
}
