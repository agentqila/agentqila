//! URL shortener pass — replaces inline URLs with compact references.
//!
//! Converts `[text](https://very-long-url.com/path/to/page)` to `[text][r1]`
//! and appends a reference footer. Saves 15-50 tokens per URL.
//!
//! The footer is placed at the end so the LLM can still access URLs if needed,
//! but they don't consume tokens in every paragraph.

use cc_mir::TokenGraph;
use regex::Regex;
use std::collections::HashMap;
use std::sync::LazyLock;

use crate::pass::Pass;
use cc_types::OptLevel;

static URL_INLINE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[([^\]]+)\]\((https?://[^\)]+)\)").unwrap());

static URL_BARE_RE: LazyLock<Regex> = LazyLock::new(|| {
    // Match bare URLs — stop at whitespace, closing parens, quotes, angle brackets
    Regex::new(r#"(https?://[^\s\)\]>"']+)"#).unwrap()
});

/// URL reference entry.
#[derive(Debug, Clone)]
pub struct UrlRef {
    /// Reference ID (r1, r2, etc.).
    pub id: String,
    /// Full URL.
    pub url: String,
    /// Link text (if from markdown link).
    pub text: Option<String>,
}

/// Shortens URLs in graph node content, appending a reference footer.
pub struct UrlShortenerPass {
    /// Minimum URL length to shorten.
    min_url_length: usize,
}

impl Default for UrlShortenerPass {
    fn default() -> Self {
        Self { min_url_length: 30 }
    }
}

impl UrlShortenerPass {
    /// Create with custom minimum URL length.
    pub fn new(min_url_length: usize) -> Self {
        Self { min_url_length }
    }
}

impl Pass for UrlShortenerPass {
    fn name(&self) -> &str {
        "url_shortener"
    }
    fn native_level(&self) -> OptLevel {
        OptLevel::O1
    }

    fn run(&self, graph: &mut TokenGraph) {
        // References travel with their content, never in another droppable chunk.
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let node = graph.get_node_mut(id).unwrap();
            if !matches!(
                node.classification.content_type,
                cc_types::ContentType::Documentation
                    | cc_types::ContentType::RetrievedDoc
                    | cc_types::ContentType::KnowledgeBase
            ) || node.content.contains('`')
                || node.content.contains("~~~")
                || node.content.contains("[r")
            {
                continue;
            }
            let (candidate, refs) = shorten_urls(&node.content);
            if refs.iter().any(|r| r.url.len() < self.min_url_length) {
                continue;
            }
            if candidate.len() < node.content.len()
                && cc_hir::estimate_tokens(&candidate) < node.token_count
            {
                node.content = candidate;
                node.token_count = cc_hir::estimate_tokens(&node.content);
            }
        }
    }
}

/// Standalone function: shorten URLs in text without graph.
pub fn shorten_urls(text: &str) -> (String, Vec<UrlRef>) {
    let mut refs = Vec::new();
    let mut url_map: HashMap<String, String> = HashMap::new();
    let mut counter = 1u32;
    let mut result = text.to_string();

    // Markdown links
    for cap in URL_INLINE_RE.captures_iter(text) {
        let full = cap.get(0).unwrap().as_str();
        let link_text = cap.get(1).unwrap().as_str();
        let url = cap.get(2).unwrap().as_str();
        if url.len() < 30 {
            continue;
        }

        let ref_id = url_map
            .entry(url.to_string())
            .or_insert_with(|| {
                let id = format!("r{}", counter);
                counter += 1;
                refs.push(UrlRef {
                    id: id.clone(),
                    url: url.to_string(),
                    text: Some(link_text.to_string()),
                });
                id
            })
            .clone();
        result = result.replace(full, &format!("[{}][{}]", link_text, ref_id));
    }

    // Bare URLs (skip those already handled as markdown links)
    for cap in URL_BARE_RE.captures_iter(&result.clone()) {
        let url = cap.get(1).unwrap().as_str();
        if url.len() < 30 {
            continue;
        }
        if url_map.contains_key(url) {
            continue;
        }
        // Skip if this URL is inside a markdown link (preceded by `](`)
        if let Some(pos) = result.find(url) {
            if pos >= 2 && result.get(pos - 2..pos) == Some("](") {
                continue;
            }
        }

        let ref_id = format!("r{}", counter);
        counter += 1;
        refs.push(UrlRef {
            id: ref_id.clone(),
            url: url.to_string(),
            text: None,
        });
        url_map.insert(url.to_string(), ref_id.clone());
        result = result.replace(url, &format!("[{}]", ref_id));
    }

    if !refs.is_empty() {
        result.push_str("\n\n[references]\n");
        for r in &refs {
            result.push_str(&format!("[{}]: {}\n", r.id, r.url));
        }
    }

    (result, refs)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shortens_markdown_links() {
        let text = "See [Python Docs](https://docs.python.org/3/library/asyncio-task.html#creating-tasks) for details.";
        let (result, refs) = shorten_urls(text);
        assert!(result.contains("[Python Docs][r1]"), "result: {}", result);
        assert!(
            result.contains("[r1]: https://docs.python.org"),
            "result: {}",
            result
        );
        assert_eq!(refs.len(), 1);
    }

    #[test]
    fn shortens_bare_urls() {
        let text = "Visit https://docs.python.org/3/library/asyncio-task.html for more info";
        let (result, refs) = shorten_urls(text);
        assert!(
            result.contains("Visit [r1] for more info"),
            "body should have ref, result: {}",
            result
        );
        assert!(
            result.contains("[references]"),
            "should have references section"
        );
        assert_eq!(refs.len(), 1);
    }

    #[test]
    fn deduplicates_same_url() {
        let text = "See [Link1](https://example.com/very-long-path/to/resource) and [Link2](https://example.com/very-long-path/to/resource).";
        let (result, refs) = shorten_urls(text);
        assert_eq!(refs.len(), 1, "same URL should be one ref");
        assert!(
            result.contains("[Link1][r1]") && result.contains("[Link2][r1]"),
            "result: {}",
            result
        );
    }

    #[test]
    fn skips_short_urls() {
        let text = "See [Link](https://x.co/ab) for details.";
        let (result, refs) = shorten_urls(text);
        assert!(refs.is_empty(), "short URL should not be shortened");
        assert!(result.contains("https://x.co/ab"), "short URL preserved");
    }

    #[test]
    fn multiple_urls() {
        let text = "See [Docs](https://docs.python.org/3/library/long-path-here) and [API](https://api.example.com/v2/long-endpoint-path).";
        let (result, refs) = shorten_urls(text);
        assert_eq!(refs.len(), 2);
        assert!(
            result.contains("[r1]") && result.contains("[r2]"),
            "result: {}",
            result
        );
    }

    #[test]
    fn calculates_savings() {
        let text = "Check [Python](https://docs.python.org/3/library/asyncio-task.html) and [Rust](https://doc.rust-lang.org/std/collections/struct.HashMap.html) docs";
        let (result, refs) = shorten_urls(text);
        assert_eq!(refs.len(), 2, "refs: {:?}", refs);
        // The references section adds chars, but the body is shorter
        assert!(result.contains("[Python][r1]"), "result: {}", result);
    }
}
