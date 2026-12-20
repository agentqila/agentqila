//! TextRank — graph-based extractive summarization.
//!
//! Selects the most important sentences from text without any ML model.
//! Algorithm: build a similarity graph between sentences, run PageRank,
//! select top-N sentences by rank.
//!
//! Best for: news articles, HTML pages, documents, PDFs, emails.
//! Compression: 50-80% while keeping the most informative sentences verbatim.

use crate::pass::Pass;
use cc_mir::TokenGraph;
use cc_types::{ContentType, OptLevel};
use std::collections::{BTreeMap, HashMap, HashSet};

/// TextRank configuration.
#[derive(Debug, Clone)]
pub struct TextRankConfig {
    /// Target compression ratio (0.3 = keep 30% of sentences).
    pub keep_ratio: f32,
    /// Minimum sentences to keep regardless of ratio.
    pub min_sentences: usize,
    /// Maximum sentences to keep.
    pub max_sentences: usize,
    /// Damping factor for PageRank (standard: 0.85).
    pub damping: f32,
    /// Number of PageRank iterations.
    pub iterations: usize,
}

impl Default for TextRankConfig {
    fn default() -> Self {
        Self {
            keep_ratio: 0.3,
            min_sentences: 3,
            max_sentences: 20,
            damping: 0.85,
            iterations: 30,
        }
    }
}

/// Extract the most important sentences from text using TextRank.
///
/// Returns the selected sentences in their original order.
pub fn textrank_extract(text: &str, config: &TextRankConfig) -> String {
    let sentences = split_sentences(text);
    if sentences.len() <= config.min_sentences {
        return text.to_string();
    }

    // Build TF-IDF vectors for each sentence
    let idf = compute_idf(&sentences);
    let vectors: Vec<BTreeMap<String, f32>> = sentences.iter()
        .map(|s| compute_tfidf(s, &idf))
        .collect();

    // Build similarity graph
    let n = sentences.len();
    let mut similarity: Vec<Vec<f32>> = vec![vec![0.0; n]; n];
    for i in 0..n {
        for j in (i + 1)..n {
            let sim = cosine_similarity(&vectors[i], &vectors[j]);
            similarity[i][j] = sim;
            similarity[j][i] = sim;
        }
    }

    // Run PageRank
    let scores = pagerank(&similarity, config.damping, config.iterations);

    // Select top sentences
    let target_count = target_count(sentences.len(), config);

    let mut ranked: Vec<(usize, f32)> = scores.into_iter().enumerate().collect();
    ranked.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));

    let selected: HashSet<usize> = ranked.into_iter()
        .take(target_count)
        .map(|(idx, _)| idx)
        .collect();

    // Return sentences in original order
    let result: Vec<&str> = sentences.iter()
        .enumerate()
        .filter(|(idx, _)| selected.contains(idx))
        .map(|(_, s)| *s)
        .collect();

    result.join(" ")
}

/// Split text into sentences.
fn split_sentences(text: &str) -> Vec<&str> {
    let mut sentences = Vec::new();
    let mut start = 0;

    for (i, ch) in text.char_indices() {
        if ch == '.' || ch == '!' || ch == '?' || ch == '\n' {
            let candidate = text[start..=i].trim();
            if candidate.len() > 10 {
                sentences.push(candidate);
            }
            start = i + 1;
        }
    }

    // Last sentence without terminator
    let remaining = text[start..].trim();
    if remaining.len() > 10 {
        sentences.push(remaining);
    }

    sentences
}

/// Compute IDF (Inverse Document Frequency) across sentences.
fn compute_idf(sentences: &[&str]) -> HashMap<String, f32> {
    let n = sentences.len() as f32;
    let mut doc_freq: HashMap<String, u32> = HashMap::new();

    for sentence in sentences {
        let words: HashSet<String> = sentence.split_whitespace()
            .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
            .filter(|w| w.len() > 2)
            .collect();
        for word in words {
            *doc_freq.entry(word).or_insert(0) += 1;
        }
    }

    doc_freq.into_iter()
        .map(|(word, freq)| {
            let idf = (n / freq as f32).ln() + 1.0;
            (word, idf)
        })
        .collect()
}

/// Compute TF-IDF vector for a sentence. Ordered by term: the similarity sums iterate it, f32 addition is not
/// associative, and a `HashMap`'s order differs per map and per process.
fn compute_tfidf(sentence: &str, idf: &HashMap<String, f32>) -> BTreeMap<String, f32> {
    let words: Vec<String> = sentence.split_whitespace()
        .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
        .filter(|w| w.len() > 2)
        .collect();

    let word_count = words.len() as f32;
    let mut tf: BTreeMap<String, f32> = BTreeMap::new();

    for word in &words {
        *tf.entry(word.clone()).or_insert(0.0) += 1.0 / word_count;
    }

    tf.into_iter()
        .map(|(word, freq)| {
            let idf_val = idf.get(&word).copied().unwrap_or(1.0);
            (word, freq * idf_val)
        })
        .collect()
}

/// Cosine similarity between two TF-IDF vectors.
fn cosine_similarity(a: &BTreeMap<String, f32>, b: &BTreeMap<String, f32>) -> f32 {
    let dot: f32 = a.iter()
        .filter_map(|(k, v)| b.get(k).map(|bv| v * bv))
        .sum();

    let mag_a: f32 = a.values().map(|v| v * v).sum::<f32>().sqrt();
    let mag_b: f32 = b.values().map(|v| v * v).sum::<f32>().sqrt();

    if mag_a == 0.0 || mag_b == 0.0 { 0.0 } else { dot / (mag_a * mag_b) }
}

/// PageRank on a similarity graph.
fn pagerank(similarity: &[Vec<f32>], damping: f32, iterations: usize) -> Vec<f32> {
    let n = similarity.len();
    if n == 0 { return vec![]; }

    let mut scores = vec![1.0 / n as f32; n];

    for _ in 0..iterations {
        let mut new_scores = vec![0.0f32; n];
        for i in 0..n {
            let mut sum = 0.0f32;
            for j in 0..n {
                if i == j { continue; }
                let out_sum: f32 = (0..n).filter(|&k| k != j).map(|k| similarity[j][k]).sum();
                if out_sum > 0.0 {
                    sum += similarity[j][i] * scores[j] / out_sum;
                }
            }
            new_scores[i] = (1.0 - damping) / n as f32 + damping * sum;
        }
        scores = new_scores;
    }

    scores
}

/// TextRank pass — extractive summarization for prose-heavy content.
#[derive(Default)]
pub struct TextRankPass {
    /// Configuration for the TextRank algorithm.
    pub config: TextRankConfig,
}


impl TextRankPass {
    /// Prose-heavy content with enough text; code, config and schemas are never summarized.
    fn eligible(&self, tokens: u32, ctype: ContentType) -> bool {
        tokens >= 50 && !matches!(ctype, ContentType::SourceCode | ContentType::Config | ContentType::DataSchema)
    }
}

/// How many sentences `textrank_extract` keeps out of `n`.
fn target_count(n: usize, config: &TextRankConfig) -> usize {
    ((n as f32 * config.keep_ratio) as usize)
        .max(config.min_sentences)
        .min(config.max_sentences)
        .min(n)
}

impl Pass for TextRankPass {
    fn name(&self) -> &str {
        "textrank"
    }
    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn retention_bounded(&self) -> bool {
        true
    }

    fn min_words_removed(&self, graph: &TokenGraph) -> Option<usize> {
        // A true lower bound: a changed node becomes exactly `target` of its split sentences (each trimmed, so
        // joining them with single spaces neither merges nor splits words), hence at most the words of its
        // `target` longest sentences. Taking the minimum over the nodes covers a change to any one node.
        let mut least = usize::MAX;
        for node in graph.nodes() {
            if !self.eligible(node.token_count, node.classification.content_type) {
                continue;
            }
            let sentences = split_sentences(&node.content);
            if sentences.len() <= self.config.min_sentences {
                continue; // returned unchanged
            }
            let target = target_count(sentences.len(), &self.config);
            let mut counts: Vec<usize> = sentences.iter().map(|s| s.split_whitespace().count()).collect();
            counts.sort_unstable_by(|a, b| b.cmp(a));
            let kept: usize = counts.iter().take(target).sum();
            least = least.min(node.content.split_whitespace().count().saturating_sub(kept));
        }
        Some(least)
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let (content, ctype, tokens) = match graph.get_node(id) {
                Some(n) => (n.content.clone(), n.classification.content_type, n.token_count),
                None => continue,
            };
            // Only apply to prose-heavy content with enough text
            if !self.eligible(tokens, ctype) {
                continue;
            }
            let extracted = textrank_extract(&content, &self.config);
            let new_tokens = cc_hir::estimate_tokens(&extracted);
            if new_tokens < tokens && !extracted.is_empty() {
                let node = graph.get_node_mut(id).unwrap();
                node.content = extracted;
                node.token_count = new_tokens;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn similarity_sums_do_not_depend_on_hash_order() {
        // f32 addition is not associative: summing a HashMap's values in its (per-map, per-process) order gives
        // results that differ in the last bits, and near-tied sentences then swap ranks.
        let words: Vec<String> = (0..40).map(|i| format!("term{i:02}")).collect();
        let a = compute_tfidf(&words.join(" "), &compute_idf(&[&words.join(" "), "term01 term02 other words"]));
        let bits = cosine_similarity(&a, &a).to_bits();
        for _ in 0..32 {
            let b = compute_tfidf(&words.join(" "), &compute_idf(&[&words.join(" "), "term01 term02 other words"]));
            assert_eq!(cosine_similarity(&b, &b).to_bits(), bits);
            assert_eq!(cosine_similarity(&a, &b).to_bits(), bits);
        }
    }

    #[test]
    fn extracts_key_sentences() {
        let text = "The AgentQila optimizes LLM token usage. \
                    It uses a three-stage pipeline for compression. \
                    The front-end parses input into a semantic tree. \
                    The middle-end runs optimization passes like deduplication. \
                    The back-end emits the final token stream. \
                    Whitespace normalization removes unnecessary spaces. \
                    Near-duplicate detection merges similar content. \
                    Relevance scoring prioritizes task-relevant nodes. \
                    The quality estimator ensures information preservation. \
                    Budget allocation distributes tokens by complexity.";

        let config = TextRankConfig { keep_ratio: 0.3, min_sentences: 2, ..Default::default() };
        let result = textrank_extract(text, &config);

        assert!(result.len() < text.len(), "should be shorter: {}  vs {}", result.len(), text.len());
        assert!(!result.is_empty());
        // Should keep the most important sentences (about the compiler and pipeline)
    }

    #[test]
    fn preserves_short_text() {
        let text = "One sentence. Two sentences.";
        let result = textrank_extract(text, &TextRankConfig::default());
        assert_eq!(result, text);
    }

    #[test]
    fn handles_empty() {
        let result = textrank_extract("", &TextRankConfig::default());
        assert!(result.is_empty());
    }

    #[test]
    fn news_article_compression() {
        let article = "The United Nations General Assembly opened its 78th session today. \
                       World leaders gathered in New York to address global challenges. \
                       Climate change was a key topic of discussion among delegates. \
                       The Secretary-General called for urgent action on rising temperatures. \
                       Several nations pledged new commitments to reduce carbon emissions. \
                       The assembly also discussed food security and pandemic preparedness. \
                       A special session on AI governance was held for the first time. \
                       Delegates debated the ethical implications of artificial intelligence. \
                       The session will continue through the end of September. \
                       Side events and bilateral meetings are scheduled throughout the week.";

        let config = TextRankConfig { keep_ratio: 0.3, min_sentences: 3, max_sentences: 4, ..Default::default() };
        let result = textrank_extract(article, &config);

        assert!(result.len() < article.len() * 2 / 3, "should compress significantly");
        // Should keep sentences about UNGA, climate, and AI (most connected topics)
    }

    #[test]
    fn maintains_original_order() {
        let text = "First important point about the system. \
                    Some filler text here that adds little value. \
                    Second important point about architecture. \
                    More filler and background information provided. \
                    Third key insight about the implementation.";

        let config = TextRankConfig { keep_ratio: 0.5, min_sentences: 2, ..Default::default() };
        let result = textrank_extract(text, &config);

        // Selected sentences should maintain their relative order
        if result.contains("First") && result.contains("Third") {
            let first_pos = result.find("First").unwrap();
            let third_pos = result.find("Third").unwrap();
            assert!(first_pos < third_pos, "should maintain order");
        }
    }
}
