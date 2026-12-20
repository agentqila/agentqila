//! Token count estimation utilities.
//!
//! These are ESTIMATES, not exact counts. Real token counts depend on
//! the target model's tokenizer (cl100k_base for GPT, Claude's tokenizer,
//! SentencePiece for Gemini). The estimates are consistent enough for
//! compression ratio comparisons and budget allocation.

/// Estimate token count from text.
///
/// Uses character-based estimation (len/4) which properly reflects
/// shorthand compression savings (e.g. "configuration" → "config").
/// GPT-4 averages ~4 chars per token for English text.
/// For exact counts, use a model-specific tokenizer (tiktoken, sentencepiece).
pub fn estimate_tokens(text: &str) -> u32 {
    if text.is_empty() {
        return 0;
    }
    let chars = text.len() as f32;
    // ~4 chars per token is the average for GPT-4/Claude on English text
    (chars / 4.0).ceil().max(1.0) as u32
}

/// Count characters in text (ground truth — no estimation).
pub fn count_chars(text: &str) -> u32 {
    text.chars().count().min(u32::MAX as usize) as u32
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_string_is_zero_tokens() {
        assert_eq!(estimate_tokens(""), 0);
    }

    #[test]
    fn single_word() {
        assert_eq!(estimate_tokens("hello"), 2); // 5 chars / 4 = 1.25 → ceil = 2
    }

    #[test]
    fn code_snippet() {
        let code = "def hello():\n    print('hello world')\n    return True";
        let tokens = estimate_tokens(code);
        // 52 chars / 4 = 13
        assert!((10..=20).contains(&tokens), "got {tokens}");
    }

    #[test]
    fn whitespace_only_is_not_free() {
        // Pre-existing bug fix: this asserted 0 tokens for non-empty
        // whitespace-only input, but real tokenizers (tiktoken, Claude's)
        // don't give whitespace a free ride — only a genuinely EMPTY
        // string is 0 tokens (see `empty_string_is_zero_tokens`). The
        // implementation's char/4 estimate already reflects that; the test
        // was wrong, not the function.
        assert!(estimate_tokens("   \n\t  \n  ") > 0);
    }
}
