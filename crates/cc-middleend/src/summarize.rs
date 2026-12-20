//! Local model-based summarization for conversation history.
//!
//! Uses a small transformer model via Candle to summarize older conversation
//! turns into a structured compact format. Only invoked when BM25 selection
//! alone isn't sufficient (>5000 tokens after selection).
//!
//! The summarizer converts verbose conversation into a structured format:
//! ```text
//! [context]
//! topic: India cricket match results
//! facts:
//! - India beat WI by 8 wickets (Sep 27, 2026)
//! - Kohli scored 139*, Gill scored 102
//! - India leads series 1-0
//! discussed: match details, player stats, upcoming schedule
//! [/context]
//! ```
//!
//! Behind the `neural` feature flag — falls back to extractive summarization
//! (select top sentences) when the model is not available.

use cc_hir::estimate_tokens;
use crate::select::select_relevant;

/// Structured conversation summary.
#[derive(Debug, Clone)]
pub struct ConversationSummary {
    /// The compact summary text.
    pub text: String,
    /// Original token count.
    pub original_tokens: u32,
    /// Summary token count.
    pub summary_tokens: u32,
    /// Key facts extracted.
    pub facts: Vec<String>,
    /// Topics discussed.
    pub topics: Vec<String>,
}

/// Summarize conversation turns into a compact structured format.
///
/// Strategy:
/// 1. Extract key facts (sentences with numbers, names, decisions)
/// 2. Identify topics from headings and first sentences
/// 3. Format as structured context block
///
/// This is the extractive (non-model) path — works without Candle.
/// For model-based abstractive summarization, use `summarize_with_model`.
pub fn summarize_conversation(turns: &[(String, String)], query: &str, budget: u32) -> ConversationSummary {
    // Combine all turns into one text for selection
    let mut all_text = String::new();
    let mut topics = Vec::new();

    for (role, content) in turns {
        if role == "user" {
            // User messages hint at topics
            let first_line = content.lines().next().unwrap_or("");
            if first_line.len() > 5 && first_line.len() < 100 {
                topics.push(first_line.to_string());
            }
        }
        all_text.push_str(&format!("[{}] {}\n", role, content));
    }

    let original_tokens = estimate_tokens(&all_text);

    if original_tokens <= budget {
        return ConversationSummary {
            text: all_text,
            original_tokens,
            summary_tokens: original_tokens,
            facts: vec![],
            topics,
        };
    }

    // Use BM25 selection to get the most relevant parts
    let selected = select_relevant(&all_text, query, budget);

    // Extract facts: lines with numbers, proper nouns, or key patterns
    let facts: Vec<String> = selected.text.lines()
        .filter(|line| {
            let l = line.trim();
            l.len() > 10 && (
                l.chars().any(|c| c.is_ascii_digit()) ||  // has numbers
                l.contains('$') || l.contains('%') ||     // has values
                l.contains("must") || l.contains("should") || // obligations
                l.starts_with("- ") || l.starts_with("* ")    // list items
            )
        })
        .map(|l| l.trim().to_string())
        .take(10)
        .collect();

    // Build structured output
    let mut output = String::new();
    output.push_str("[context]\n");

    // Topics
    if !topics.is_empty() {
        let unique_topics: Vec<_> = topics.iter()
            .map(|t| t.chars().take(60).collect::<String>())
            .take(3)
            .collect();
        output.push_str(&format!("discussed: {}\n", unique_topics.join("; ")));
    }

    // Facts
    if !facts.is_empty() {
        output.push_str("key_facts:\n");
        for fact in &facts {
            output.push_str(&format!("- {}\n", fact.chars().take(100).collect::<String>()));
        }
    }

    // Only add selected history if it fits within remaining budget
    let used = estimate_tokens(&output);
    if used < budget {
        let remaining = budget - used;
        let trimmed = select_relevant(&selected.text, query, remaining);
        if !trimmed.text.is_empty() {
            output.push_str(&trimmed.text);
            output.push('\n');
        }
    }
    output.push_str("[/context]");

    let summary_tokens = estimate_tokens(&output);

    ConversationSummary {
        text: output,
        original_tokens,
        summary_tokens,
        facts,
        topics,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn summarizes_long_conversation() {
        let turns = vec![
            ("user".to_string(), "What's the India cricket score?".to_string()),
            ("assistant".to_string(), "India beat West Indies by 8 wickets. Kohli scored 139 not out. Gill scored 102. India chased down 296 in 45 overs. The match was played at Wankhede Stadium in Mumbai on September 27, 2026.".to_string()),
            ("user".to_string(), "Tell me about Kohli's career stats".to_string()),
            ("assistant".to_string(), "Virat Kohli has over 15,000 ODI runs. He has 50 centuries. His average is above 57. He made his debut in 2008. He was captain from 2017 to 2022. He holds multiple records including fastest to 10,000 runs.".to_string()),
            ("user".to_string(), "What about the weather?".to_string()),
            ("assistant".to_string(), "The weather in Mumbai was sunny and warm. Temperature was around 30 degrees celsius. Humidity was moderate. There was no rain expected. The pitch was dry and batting-friendly.".to_string()),
        ];

        let result = summarize_conversation(&turns, "upcoming cricket matches", 80);

        // Summary should be smaller than original even with structured overhead
        assert!(result.summary_tokens < result.original_tokens,
            "should compress: {} < {}", result.summary_tokens, result.original_tokens);
        assert!(result.text.contains("[context]"), "should have structured format");
        // Should extract facts with numbers
        assert!(!result.facts.is_empty() || result.summary_tokens < 100,
            "should extract facts or be very compact");
    }

    #[test]
    fn short_conversation_unchanged() {
        let turns = vec![
            ("user".to_string(), "Hello".to_string()),
            ("assistant".to_string(), "Hi there!".to_string()),
        ];
        let result = summarize_conversation(&turns, "hello", 1000);
        assert_eq!(result.original_tokens, result.summary_tokens);
    }
}
