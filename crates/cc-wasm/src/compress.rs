//! Compression exports (feature `compress`, on by default).
//!
//! Exposes dict_compress, shorthand, analyze, cost, and model_profile
//! for use in browsers and edge workers (Cloudflare Workers, Deno Deploy, etc).

use wasm_bindgen::prelude::*;
use std::sync::LazyLock;

// Re-use the same dictionary and shorthand compressors
static DICT: LazyLock<cc_middleend::DictCompressor> = LazyLock::new(cc_middleend::DictCompressor::english);

static SHORTHAND: LazyLock<cc_middleend::DictCompressor> = LazyLock::new(|| {
    cc_middleend::DictCompressor::from_entries(cc_middleend::dict_shorthand::SHORTHAND_ENTRIES)
});

/// Compress text using the full pipeline (dict + shorthand).
#[wasm_bindgen]
pub fn compress(text: &str) -> String {
    let step1 = DICT.compress(text);
    SHORTHAND.compress(&step1)
}

/// Decompress text (shorthand expand + dict decompress).
#[wasm_bindgen]
pub fn decompress(text: &str) -> String {
    let step1 = SHORTHAND.decompress(text);
    DICT.decompress(&step1)
}

/// Compress using dictionary only (2046 entries, Aho-Corasick).
#[wasm_bindgen]
pub fn dict_compress(text: &str) -> String {
    DICT.compress(text)
}

/// Decompress dictionary compression.
#[wasm_bindgen]
pub fn dict_decompress(text: &str) -> String {
    DICT.decompress(text)
}

/// Compress using shorthand only (139 abbreviation entries).
#[wasm_bindgen]
pub fn shorthand_compress(text: &str) -> String {
    SHORTHAND.compress(text)
}

/// Expand shorthand abbreviations.
#[wasm_bindgen]
pub fn shorthand_expand(text: &str) -> String {
    SHORTHAND.decompress(text)
}

/// Estimate token count for text.
#[wasm_bindgen]
pub fn estimate_tokens(text: &str) -> u32 {
    cc_hir::estimate_tokens(text)
}

/// Get number of dictionary entries.
#[wasm_bindgen]
pub fn dict_entry_count() -> usize {
    DICT.entry_count()
}

/// Get number of shorthand entries.
#[wasm_bindgen]
pub fn shorthand_entry_count() -> usize {
    SHORTHAND.entry_count()
}

/// Compress and return JSON stats.
#[wasm_bindgen]
pub fn compress_with_stats(text: &str) -> String {
    let input_tokens = cc_hir::estimate_tokens(text);
    let compressed = compress(text);
    let output_tokens = cc_hir::estimate_tokens(&compressed);
    let input_chars = text.len();
    let output_chars = compressed.len();
    let saved_tokens = input_tokens.saturating_sub(output_tokens);
    let char_savings_pct = if input_chars > 0 {
        ((input_chars - output_chars) as f64 / input_chars as f64 * 100.0 * 10.0).round() / 10.0
    } else { 0.0 };

    format!(
        r#"{{"input_tokens":{},"output_tokens":{},"saved_tokens":{},"input_chars":{},"output_chars":{},"char_savings_pct":{},"compressed":"{}"}}"#,
        input_tokens, output_tokens, saved_tokens,
        input_chars, output_chars, char_savings_pct,
        compressed.replace('"', "\\\"")
    )
}

/// Calculate cost savings for a model.
#[wasm_bindgen]
pub fn cost_calculate(model: &str, input_tokens: u32, output_tokens: u32) -> String {
    let (input_price, _output_price, _cached_price) = match model {
        "gpt-4o" => (2.50f64, 10.00, 1.25),
        "gpt-4o-mini" => (0.15, 0.60, 0.075),
        "gpt-4.1" => (2.00, 8.00, 0.50),
        "gpt-4.1-mini" => (0.40, 1.60, 0.10),
        "o3" => (2.00, 8.00, 0.50),
        "o3-mini" | "o4-mini" => (0.40, 1.60, 0.10),
        m if m.contains("opus") => (15.00, 75.00, 1.50),
        m if m.contains("sonnet") => (3.00, 15.00, 0.30),
        m if m.contains("haiku") => (0.80, 4.00, 0.08),
        m if m.contains("gemini") && m.contains("pro") => (1.25, 10.00, 0.315),
        m if m.contains("gemini") && m.contains("flash") => (0.15, 0.60, 0.0375),
        _ => (3.00, 15.00, 0.30),
    };

    let saved = input_tokens.saturating_sub(output_tokens);
    let cost_without = input_tokens as f64 / 1_000_000.0 * input_price;
    let cost_with = output_tokens as f64 / 1_000_000.0 * input_price;
    let cost_saved = cost_without - cost_with;
    let savings_pct = if input_tokens > 0 {
        (saved as f64 / input_tokens as f64 * 100.0 * 10.0).round() / 10.0
    } else { 0.0 };

    format!(
        r#"{{"model":"{}","saved_tokens":{},"savings_pct":{},"cost_without":{},"cost_with":{},"cost_saved":{}}}"#,
        model, saved, savings_pct,
        (cost_without * 1000000.0).round() / 1000000.0,
        (cost_with * 1000000.0).round() / 1000000.0,
        (cost_saved * 1000000.0).round() / 1000000.0,
    )
}

/// Get model compression profile as JSON.
#[wasm_bindgen]
pub fn model_profile(model: &str) -> String {
    let tier = if model.contains("opus") || model == "gpt-4o" || model == "gpt-4-turbo"
        || model == "gpt-4.1" || model == "o3" || model.contains("sonnet")
        || (model.contains("gemini") && model.contains("pro")) {
        "frontier"
    } else if model.contains("mini") || model.contains("haiku") || model.contains("flash") || model.contains("nano") {
        "mid"
    } else if model.contains("ollama") || model.contains("local") || model.contains("phi")
        || model.contains("gemma") || model.contains("llama") {
        "small"
    } else {
        "mid"
    };

    let (level, shorthand, max_ratio, min_quality) = match tier {
        "frontier" => ("O2", "aggressive", 0.3, 0.85),
        "mid" => ("O1", "moderate", 0.5, 0.92),
        "small" => ("O1", "light", 0.7, 0.96),
        _ => ("O1", "moderate", 0.5, 0.92),
    };

    format!(
        r#"{{"model":"{}","tier":"{}","level":"{}","shorthand":"{}","max_compression_ratio":{},"min_quality":{}}}"#,
        model, tier, level, shorthand, max_ratio, min_quality
    )
}
