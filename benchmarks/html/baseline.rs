//! HTML content extraction — Trafilatura-inspired main-content detection.
//!
//! Two-phase approach:
//!   1. Parse HTML into a flat list of blocks, score each by text density
//!      (text chars vs markup), link density, and content signals.
//!   2. Find the densest contiguous run of content blocks (main content),
//!      convert to clean markdown, strip boilerplate.
//!
//! Zero external dependencies — uses regex (already in workspace).

use regex::Regex;
use std::sync::LazyLock;

// ── Regex patterns ───────────────────────────────────────────────

static TAG_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"<(/?)(\w+)([^>]*)>").unwrap()
});
static ATTR_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?:class|id)\s*=\s*"([^"]*)""#).unwrap()
});
static HREF_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"href\s*=\s*"([^"]*)""#).unwrap()
});
static ROLE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"role\s*=\s*"([^"]*)""#).unwrap()
});
static STYLE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"style\s*=\s*"([^"]*)""#).unwrap()
});
static WS_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s+").unwrap());
static BLANK_LINES_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\n{3,}").unwrap());
static HTML_ENTITY_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"&(amp|lt|gt|quot|apos|#x27|#39|nbsp);").unwrap()
});

/// Tags whose entire subtree is non-content.
const SKIP_TAGS: &[&str] = &[
    "script", "style", "noscript", "svg", "iframe", "canvas",
    "template", "dialog", "object", "embed", "picture", "source",
];

/// Tags that are structural boilerplate containers.
const NAV_TAGS: &[&str] = &[
    "nav", "footer", "header", "aside", "menu", "menuitem",
    "form", "button", "select", "input", "label", "fieldset",
];

/// Class/ID substrings that mark boilerplate containers.
const BOILERPLATE_CLASSES: &[&str] = &[
    "sidebar", "advert", "cookie", "popup", "modal", "banner",
    "social", "share", "comment", "related", "newsletter",
    "signup", "login", "breadcrumb", "navbox", "noprint",
    "mw-sidebar", "mw-panel", "mw-navigation", "toc",
    "catlinks", "printfooter", "reflist", "metadata",
    "menu", "topbar", "navbar", "nav-", "footer", "header",
    "masthead", "mega-menu", "dropdown", "mobile-nav",
    "app-download", "app-banner", "promo", "sponsored",
    "ad-unit", "ad-slot", "ad-container", "advertisement",
    "sticky-bar", "floating", "overlay", "tooltip",
    "follow-us", "social-links", "share-bar",
];

/// Class substrings indicating hidden elements.
const HIDDEN_CLASSES: &[&str] = &[
    "invisible", "opacity-0", "pointer-events-none", "hidden",
    "sr-only", "visually-hidden", "d-none", "display-none",
];

/// Roles that are interactive chrome, not content.
const SKIP_ROLES: &[&str] = &["menu", "menubar", "toolbar", "dialog", "alert", "navigation"];

/// Text fragments (lowercase) that signal boilerplate lines.
const BOILERPLATE_TEXT: &[&str] = &[
    "sign in", "log in", "create account", "subscribe", "donate",
    "jump to content", "skip to content", "toggle sidebar",
    "privacy policy", "terms of use", "cookie policy",
    "all rights reserved", "copyright",
    "view match performance", "view profile", "view player",
    "more videos", "more news", "featured videos",
    "follow us", "move to top", "download app", "get the app",
    "about us", "advertise", "careers", "contact us",
    "terms of service", "privacy notice",
];

// ── Configuration ────────────────────────────────────────────────

/// Configuration for HTML extraction.
#[derive(Debug, Clone)]
pub struct HtmlExtractConfig {
    /// Maximum output characters.
    pub max_chars: usize,
    /// Whether to include links as markdown `[text](url)`.
    pub include_links: bool,
    /// Whether to add semantic tags (`[key_fact]`, `[definition]`, etc.).
    pub semantic_tags: bool,
    /// Source URL for provenance tagging.
    pub source_url: Option<String>,
}

impl Default for HtmlExtractConfig {
    fn default() -> Self {
        Self {
            max_chars: 8000,
            include_links: true,
            semantic_tags: true,
            source_url: None,
        }
    }
}

/// Semantic tags the compiler understands for priority-based pruning.
pub struct SemanticTag;

// ── Block model ──────────────────────────────────────────────────

/// A parsed block of content from the HTML.
#[derive(Debug, Clone)]
struct Block {
    /// The markdown-formatted text of this block.
    text: String,
    /// Number of text characters (excluding markup).
    text_chars: usize,
    /// Number of characters inside `<a>` tags.
    link_chars: usize,
    /// Number of `<a>` tags in this block.
    link_count: usize,
    /// Total tag characters (markup overhead).
    tag_chars: usize,
    /// Whether this block is inside a boilerplate container.
    is_boilerplate: bool,
    /// Block kind for markdown formatting.
    kind: BlockKind,
}

#[derive(Debug, Clone, PartialEq)]
enum BlockKind {
    Heading(u8),
    Paragraph,
    ListItem,
    TableRow,
    Code,
    Other,
}

impl Block {
    /// Text density: ratio of text to total (text + tags). High = content.
    fn text_density(&self) -> f64 {
        let total = (self.text_chars + self.tag_chars) as f64;
        if total == 0.0 { return 0.0; }
        self.text_chars as f64 / total
    }

    /// Link density: ratio of link text to all text. High = navigation.
    fn link_density(&self) -> f64 {
        if self.text_chars == 0 { return 0.0; }
        self.link_chars as f64 / self.text_chars as f64
    }

    /// Content score: positive = likely content, negative = likely boilerplate.
    fn content_score(&self) -> f64 {
        if self.is_boilerplate { return -10.0; }

        let mut score = 0.0;

        // Very short blocks: small positive (they're often data values in tables/scorecards)
        // Only penalize empty blocks. Short data ("62", "103.33") should not be penalized.
        if self.text_chars == 0 { return -0.5; }
        if self.text_chars < 3 { return 0.1; }

        // Text density bonus
        score += self.text_density() * 2.0;

        // Link density penalty
        score -= self.link_density() * 3.0;

        // Length bonus (longer blocks = more likely content)
        if self.text_chars > 50 { score += 1.0; }
        if self.text_chars > 150 { score += 1.0; }

        // Heading/table/list bonus (structured content)
        match self.kind {
            BlockKind::Heading(_) => score += 1.5,
            BlockKind::TableRow => score += 1.0,
            BlockKind::ListItem => score += 0.5,
            BlockKind::Code => score += 2.0,
            _ => {}
        }

        // All-links penalty (nav blocks with many links)
        if self.link_count > 3 && self.link_density() > 0.6 {
            score -= 5.0;
        }

        score
    }
}

// ── Phase 1: Parse HTML into blocks ──────────────────────────────

/// Extract structured content from raw HTML.
///
/// Uses a Trafilatura-inspired approach: parse into blocks, score by
/// text density, find the main content region, emit clean markdown.
pub fn extract_html(html: &str, config: &HtmlExtractConfig) -> String {
    if html.is_empty() {
        return String::new();
    }

    // Phase 1: Parse into blocks
    let blocks = parse_blocks(html);

    // Phase 2: Score and select main content
    let content_blocks = select_main_content(&blocks);

    // Phase 3: Format as markdown
    format_markdown(&content_blocks, config)
}

fn parse_blocks(html: &str) -> Vec<Block> {
    let mut blocks: Vec<Block> = Vec::new();
    let mut skip_depth: i32 = 0;
    let mut nav_depth: i32 = 0;
    let mut current_text = String::new();
    let mut current_text_chars: usize = 0;
    let mut current_link_chars: usize = 0;
    let mut current_link_count: usize = 0;
    let mut current_tag_chars: usize = 0;
    let mut current_kind = BlockKind::Other;
    let mut in_link = false;
    let mut link_href = String::new();
    let mut link_text = String::new();

    let mut pos = 0;
    let bytes = html.as_bytes();
    let len = bytes.len();

    let flush = |text: &mut String, text_chars: &mut usize, link_chars: &mut usize,
                 link_count: &mut usize, tag_chars: &mut usize, kind: &mut BlockKind,
                 is_bp: bool, blocks: &mut Vec<Block>| {
        let trimmed = WS_RE.replace_all(text.trim(), " ").to_string();
        if !trimmed.is_empty() {
            blocks.push(Block {
                text: trimmed,
                text_chars: *text_chars,
                link_chars: *link_chars,
                link_count: *link_count,
                tag_chars: *tag_chars,
                is_boilerplate: is_bp,
                kind: kind.clone(),
            });
        }
        text.clear();
        *text_chars = 0;
        *link_chars = 0;
        *link_count = 0;
        *tag_chars = 0;
        *kind = BlockKind::Other;
    };

    while pos < len {
        if bytes[pos] == b'<' {
            if let Some(tag_end) = html[pos..].find('>') {
                let tag_str = &html[pos..pos + tag_end + 1];
                let tag_len = tag_end + 1;
                pos += tag_len;

                if let Some(caps) = TAG_RE.captures(tag_str) {
                    let is_closing = caps.get(1).is_some_and(|m| m.as_str() == "/");
                    let tag_name = caps.get(2).map_or("", |m| m.as_str()).to_lowercase();
                    let attrs = caps.get(3).map_or("", |m| m.as_str());

                    // Count tag chars for density
                    current_tag_chars += tag_len;

                    // Skip tags
                    if SKIP_TAGS.contains(&tag_name.as_str()) {
                        if is_closing {
                            skip_depth = (skip_depth - 1).max(0);
                        } else if !tag_str.ends_with("/>") {
                            skip_depth += 1;
                        }
                        continue;
                    }
                    if skip_depth > 0 { continue; }

                    // Nav tags
                    if NAV_TAGS.contains(&tag_name.as_str()) {
                        if is_closing {
                            nav_depth = (nav_depth - 1).max(0);
                        } else {
                            nav_depth += 1;
                        }
                        continue;
                    }

                    // Boilerplate detection by class/role/style
                    if !is_closing {
                        let is_bp_container = is_boilerplate_element(attrs);
                        if is_bp_container {
                            nav_depth += 1;
                            continue;
                        }
                    }

                    if nav_depth > 0 {
                        if is_closing && matches!(tag_name.as_str(),
                            "div" | "section" | "aside" | "span" | "ul" | "ol") {
                            nav_depth = (nav_depth - 1).max(0);
                        }
                        continue;
                    }

                    // Block-level elements flush
                    match tag_name.as_str() {
                        "h1" | "h2" | "h3" | "h4" | "h5" | "h6" => {
                            if is_closing {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                            } else {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                                current_kind = BlockKind::Heading(tag_name.as_bytes()[1] - b'0');
                            }
                        }
                        "p" | "article" | "section" | "blockquote" | "div" => {
                            if is_closing || !is_closing {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                                if !is_closing {
                                    current_kind = BlockKind::Paragraph;
                                }
                            }
                        }
                        "li" => {
                            if is_closing {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                            } else {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                                current_kind = BlockKind::ListItem;
                            }
                        }
                        "tr" => {
                            if is_closing {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                            } else {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                                current_kind = BlockKind::TableRow;
                            }
                        }
                        "td" | "th" => {
                            if is_closing {
                                current_text.push_str(" | ");
                            }
                        }
                        "pre" => {
                            if is_closing {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                            } else {
                                flush(&mut current_text, &mut current_text_chars,
                                      &mut current_link_chars, &mut current_link_count,
                                      &mut current_tag_chars, &mut current_kind,
                                      false, &mut blocks);
                                current_kind = BlockKind::Code;
                            }
                        }
                        "code" => {} // handled by pre
                        "br" | "hr" => {
                            flush(&mut current_text, &mut current_text_chars,
                                  &mut current_link_chars, &mut current_link_count,
                                  &mut current_tag_chars, &mut current_kind,
                                  false, &mut blocks);
                        }
                        "a" => {
                            if is_closing {
                                if in_link {
                                    let text = link_text.trim().to_string();
                                    if !text.is_empty() {
                                        let text_len = text.len();
                                        current_link_chars += text_len;
                                        current_link_count += 1;
                                        if !link_href.is_empty()
                                            && !link_href.starts_with('#')
                                            && !link_href.starts_with("javascript:")
                                        {
                                            current_text.push_str(&format!("[{}]({})", text, link_href));
                                        } else {
                                            current_text.push_str(&text);
                                        }
                                        current_text_chars += text_len;
                                    }
                                }
                                in_link = false;
                                link_href.clear();
                                link_text.clear();
                            } else {
                                if let Some(href_cap) = HREF_RE.captures(attrs) {
                                    link_href = href_cap.get(1).map_or("", |m| m.as_str()).to_string();
                                    in_link = true;
                                    link_text.clear();
                                }
                            }
                        }
                        "ul" | "ol" | "table" | "thead" | "tbody" => {
                            // container tags — just flush
                            flush(&mut current_text, &mut current_text_chars,
                                  &mut current_link_chars, &mut current_link_count,
                                  &mut current_tag_chars, &mut current_kind,
                                  false, &mut blocks);
                        }
                        _ => {}
                    }
                }
                continue;
            }
        }

        // Text content
        if skip_depth == 0 && nav_depth == 0 {
            let ch = html[pos..].chars().next().unwrap_or(' ');
            if in_link {
                link_text.push(ch);
            } else {
                current_text.push(ch);
                if !ch.is_whitespace() {
                    current_text_chars += ch.len_utf8();
                }
            }
        }
        pos += html[pos..].chars().next().map_or(1, |c| c.len_utf8());
    }

    // Flush remaining
    flush(&mut current_text, &mut current_text_chars,
          &mut current_link_chars, &mut current_link_count,
          &mut current_tag_chars, &mut current_kind,
          false, &mut blocks);

    blocks
}

/// Check if an element's attributes mark it as boilerplate.
fn is_boilerplate_element(attrs: &str) -> bool {
    if let Some(class_cap) = ATTR_RE.captures(attrs) {
        let class_val = class_cap.get(1).map_or("", |m| m.as_str()).to_lowercase();
        if BOILERPLATE_CLASSES.iter().any(|bp| class_val.contains(bp)) {
            return true;
        }
        if HIDDEN_CLASSES.iter().any(|h| class_val.contains(h)) {
            return true;
        }
    }
    if let Some(role_cap) = ROLE_RE.captures(attrs) {
        let role_val = role_cap.get(1).map_or("", |m| m.as_str()).to_lowercase();
        if SKIP_ROLES.iter().any(|r| role_val == *r) {
            return true;
        }
    }
    if let Some(style_cap) = STYLE_RE.captures(attrs) {
        let style_val = style_cap.get(1).map_or("", |m| m.as_str()).to_lowercase();
        if style_val.contains("display:none") || style_val.contains("display: none")
            || style_val.contains("visibility:hidden") || style_val.contains("visibility: hidden") {
            return true;
        }
    }
    false
}

// ── Phase 2: Select main content ─────────────────────────────────

/// Find the densest contiguous run of content blocks.
///
/// Trafilatura-inspired: compute content_score per block, then find the
/// contiguous sub-array with maximum sum (Kadane's algorithm variant).
/// This naturally selects the "main article" and excludes nav/footer.
fn select_main_content(blocks: &[Block]) -> Vec<&Block> {
    if blocks.is_empty() {
        return Vec::new();
    }

    // For small documents (< 10 blocks), just return all non-boilerplate blocks.
    if blocks.len() < 10 {
        return blocks.iter()
            .filter(|b| !b.is_boilerplate)
            .collect();
    }

    let raw_scores: Vec<f64> = blocks.iter().map(|b| b.content_score()).collect();
    let n = raw_scores.len();

    // Smooth scores over a sliding window — this helps with data-heavy pages
    // (scorecards, tables) where individual blocks are small but the region
    // as a whole is clearly content.
    let window = 5;
    let scores: Vec<f64> = (0..n).map(|i| {
        let start = i.saturating_sub(window / 2);
        let end = (i + window / 2 + 1).min(n);
        let sum: f64 = raw_scores[start..end].iter().sum();
        sum / (end - start) as f64
    }).collect();

    // Kadane's algorithm to find max-sum contiguous subarray
    let mut best_start = 0;
    let mut best_end = 0;
    let mut best_sum = f64::NEG_INFINITY;
    let mut current_start = 0;
    let mut current_sum = 0.0;

    for (i, &score) in scores.iter().enumerate() {
        current_sum += score;
        if current_sum > best_sum {
            best_sum = current_sum;
            best_start = current_start;
            best_end = i;
        }
        if current_sum < 0.0 {
            current_sum = 0.0;
            current_start = i + 1;
        }
    }

    // If no positive region found, take everything with positive score
    if best_sum <= 0.0 {
        return blocks.iter().filter(|b| b.content_score() > 0.0).collect();
    }

    // Return the main content region, filtering out boilerplate blocks within
    blocks[best_start..=best_end]
        .iter()
        .filter(|b| !b.is_boilerplate)
        .collect()
}

// ── Phase 3: Consolidate and format as markdown ──────────────────

/// Threshold: blocks shorter than this are candidates for row consolidation.
const SHORT_BLOCK_THRESHOLD: usize = 40;

/// Consolidate adjacent short blocks into table rows, then format as markdown.
///
/// Modern web pages (especially data-heavy ones like scorecards) put each
/// value in its own `<div>`. This produces many tiny blocks like:
///   "John Campbell", "62", "60", "6", "3", "103.33"
/// We merge consecutive short blocks into `| col | col | ... |` rows.
fn format_markdown(blocks: &[&Block], config: &HtmlExtractConfig) -> String {
    // Step 1: Consolidate short blocks into rows
    let consolidated = consolidate_rows(blocks);

    // Step 2: Merge standalone names into following table rows
    let consolidated = merge_names_into_rows(consolidated);

    // Step 3: Format
    let mut lines: Vec<String> = Vec::new();

    if config.semantic_tags {
        if let Some(ref url) = config.source_url {
            lines.push(format!("[source: {} | type: web_content]", url));
        }
    }

    for item in &consolidated {
        let lower = item.text.to_lowercase();

        // Skip boilerplate text
        if BOILERPLATE_TEXT.iter().any(|bp| lower.contains(bp)) {
            continue;
        }

        let formatted = match &item.kind {
            ConsolidatedKind::Heading(level) => {
                let prefix = "#".repeat(*level as usize);
                format!("{} {}", prefix, decode_entities(&item.text))
            }
            ConsolidatedKind::TableRow => {
                format!("| {} |", decode_entities(&item.text))
            }
            ConsolidatedKind::ListItem => {
                format!("- {}", decode_entities(&item.text))
            }
            ConsolidatedKind::Code => {
                format!("```\n{}\n```", item.text)
            }
            ConsolidatedKind::Text => {
                let decoded = decode_entities(&item.text);
                if decoded.is_empty() { continue; }
                if config.semantic_tags {
                    if is_definition(&decoded) {
                        format!("[definition] {} [/definition]", decoded)
                    } else if is_key_fact(&decoded) {
                        format!("[key_fact] {} [/key_fact]", decoded)
                    } else {
                        decoded
                    }
                } else {
                    decoded
                }
            }
        };

        if !formatted.is_empty() {
            lines.push(formatted);
        }
    }

    // Dedup consecutive identical lines
    lines.dedup();

    // Remove lines appearing > 4 times (UI chrome), but keep table rows
    {
        let mut counts: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
        for line in &lines {
            *counts.entry(line.to_lowercase()).or_insert(0) += 1;
        }
        lines.retain(|line| {
            let count = counts.get(&line.to_lowercase()).copied().unwrap_or(0);
            count <= 4 || line.starts_with('#') || line.starts_with('|') || line.starts_with('-')
        });
    }

    // Truncate to max_chars
    let mut total_chars = 0;
    let mut truncate_at = lines.len();
    for (i, line) in lines.iter().enumerate() {
        total_chars += line.len() + 1;
        if total_chars > config.max_chars {
            truncate_at = i;
            break;
        }
    }
    if truncate_at < lines.len() {
        lines.truncate(truncate_at);
        lines.push(format!("[truncated: {} chars shown]", config.max_chars));
    }

    let text = lines.join("\n");
    BLANK_LINES_RE.replace_all(&text, "\n\n").to_string()
}

#[derive(Debug, PartialEq)]
enum ConsolidatedKind {
    Heading(u8),
    TableRow,
    ListItem,
    Code,
    Text,
}

#[derive(Debug)]
struct ConsolidatedItem {
    text: String,
    kind: ConsolidatedKind,
}

/// Merge adjacent short blocks into pipe-separated table rows.
///
/// Detects row boundaries using heuristics:
/// - A "label" block (mostly alphabetic, like a player name) after numeric
///   blocks signals a new row.
/// - Numbers/stats following a label are part of the same row.
fn consolidate_rows(blocks: &[&Block]) -> Vec<ConsolidatedItem> {
    let mut result: Vec<ConsolidatedItem> = Vec::new();
    let mut row_buffer: Vec<String> = Vec::new();
    let mut last_was_numeric = false;

    let flush_buffer = |buf: &mut Vec<String>, out: &mut Vec<ConsolidatedItem>| {
        if buf.is_empty() { return; }
        if buf.len() >= 2 {
            out.push(ConsolidatedItem {
                text: buf.join(" | "),
                kind: ConsolidatedKind::TableRow,
            });
        } else {
            out.push(ConsolidatedItem {
                text: buf[0].clone(),
                kind: ConsolidatedKind::Text,
            });
        }
        buf.clear();
    };

    for block in blocks {
        let text = block.text.trim();
        if text.is_empty() { continue; }

        // Headings always break the row
        if let BlockKind::Heading(level) = &block.kind {
            flush_buffer(&mut row_buffer, &mut result);
            last_was_numeric = false;
            result.push(ConsolidatedItem {
                text: text.to_string(),
                kind: ConsolidatedKind::Heading(*level),
            });
            continue;
        }

        // Code/table/list — emit directly
        if block.kind == BlockKind::Code {
            flush_buffer(&mut row_buffer, &mut result);
            last_was_numeric = false;
            result.push(ConsolidatedItem {
                text: text.to_string(),
                kind: ConsolidatedKind::Code,
            });
            continue;
        }
        if block.kind == BlockKind::TableRow {
            flush_buffer(&mut row_buffer, &mut result);
            last_was_numeric = false;
            result.push(ConsolidatedItem {
                text: text.trim_end_matches(" | ").to_string(),
                kind: ConsolidatedKind::TableRow,
            });
            continue;
        }
        if block.kind == BlockKind::ListItem {
            flush_buffer(&mut row_buffer, &mut result);
            last_was_numeric = false;
            result.push(ConsolidatedItem {
                text: text.to_string(),
                kind: ConsolidatedKind::ListItem,
            });
            continue;
        }

        // Nav-heavy block — skip
        if block.link_density() > 0.8 && block.link_count > 2 {
            flush_buffer(&mut row_buffer, &mut result);
            last_was_numeric = false;
            continue;
        }

        // Short block → candidate for row consolidation
        if text.len() <= SHORT_BLOCK_THRESHOLD && !text.contains('\n') {
            let decoded = decode_entities(text);
            let is_numeric = is_numeric_value(&decoded);
            let is_label = is_label_text(&decoded);

            // Row boundary detection:
            // 1. A label after numeric values = new data row
            // 2. A label after another label with 3+ items buffered = new row
            //    (handles header→first-data and data→data transitions)
            if is_label && !row_buffer.is_empty() && (last_was_numeric || row_buffer.len() >= 3) {
                flush_buffer(&mut row_buffer, &mut result);
            }

            row_buffer.push(decoded);
            last_was_numeric = is_numeric;
            // If we just started a new row with a label, also check if the
            // *next* block after a label is also a label — that means this
            // one should be its own text line (e.g. section headers like
            // "Fall of Wickets"), not merged into a data row. We handle
            // that naturally: if the next iteration sees another label after
            // a non-numeric, it won't flush.
            continue;
        }

        // Long block → flush and emit
        flush_buffer(&mut row_buffer, &mut result);
        last_was_numeric = false;
        result.push(ConsolidatedItem {
            text: text.to_string(),
            kind: ConsolidatedKind::Text,
        });
    }

    flush_buffer(&mut row_buffer, &mut result);
    result
}

/// Post-process: when a standalone Text item (likely a player name) is
/// immediately followed by a TableRow, prepend the name as the first cell.
///
/// Input:  Text("Keacy Carty"), TableRow("c Shubman Gill b ... | 13 | 31 | ...")
/// Output: TableRow("Keacy Carty | c Shubman Gill b ... | 13 | 31 | ...")
fn merge_names_into_rows(items: Vec<ConsolidatedItem>) -> Vec<ConsolidatedItem> {
    let mut result: Vec<ConsolidatedItem> = Vec::new();
    let mut iter = items.into_iter().peekable();

    while let Some(item) = iter.next() {
        let is_short_label = item.kind == ConsolidatedKind::Text
            && item.text.len() <= SHORT_BLOCK_THRESHOLD
            && is_label_text(&item.text);

        if is_short_label {
            if let Some(next) = iter.peek() {
                if next.kind == ConsolidatedKind::TableRow {
                    let next = iter.next().unwrap();
                    result.push(ConsolidatedItem {
                        text: format!("{} | {}", item.text, next.text),
                        kind: ConsolidatedKind::TableRow,
                    });
                    continue;
                }
            }
        }

        result.push(item);
    }
    result
}

/// Check if text looks like a numeric/stat value (score, SR, overs, etc.)
fn is_numeric_value(text: &str) -> bool {
    let trimmed = text.trim();
    if trimmed.is_empty() { return false; }
    // Pure number: "62", "103.33", "0.4"
    if trimmed.parse::<f64>().is_ok() { return true; }
    // Score format: "295-7", "135-1"
    if trimmed.contains('-') && trimmed.split('-').all(|p| p.trim().parse::<u32>().is_ok()) {
        return true;
    }
    // Partnership format: "62(60)", "135(116)"
    if trimmed.contains('(') && trimmed.contains(')') {
        let without_parens = trimmed.replace(['(', ')'], "");
        if without_parens.chars().all(|c| c.is_ascii_digit()) {
            return true;
        }
    }
    false
}

/// Check if text looks like a label/name (mostly alphabetic, like player names or headers).
fn is_label_text(text: &str) -> bool {
    let trimmed = text.trim();
    if trimmed.is_empty() { return false; }
    // Must have at least some alphabetic content
    let alpha_count = trimmed.chars().filter(|c| c.is_alphabetic()).count();
    let total = trimmed.len();
    // > 50% alphabetic and at least 2 alpha chars
    alpha_count >= 2 && (alpha_count as f64 / total as f64) > 0.5
}

// ── Helpers ──────────────────────────────────────────────────────

fn decode_entities(text: &str) -> String {
    HTML_ENTITY_RE.replace_all(text, |caps: &regex::Captures| {
        match &caps[1] {
            "amp" => "&",
            "lt" => "<",
            "gt" => ">",
            "quot" => "\"",
            "apos" | "#x27" | "#39" => "'",
            "nbsp" => " ",
            _ => "",
        }.to_string()
    }).to_string()
}

fn is_definition(text: &str) -> bool {
    let lower = text.to_lowercase();
    let patterns = [" is a ", " is an ", " refers to ", " means ", " defined as ",
                     " is the ", " are the ", " describes "];
    let start = &lower[..lower.len().min(100)];
    patterns.iter().any(|p| start.contains(p))
}

fn is_key_fact(text: &str) -> bool {
    if text.len() < 20 || text.len() > 200 { return false; }
    let has_number = text.chars().any(|c| c.is_ascii_digit());
    let has_specific = ["percent", "%", "billion", "million", "founded", "launched",
                        "discovered", "invented", "first", "largest", "fastest"]
        .iter().any(|kw| text.to_lowercase().contains(kw));
    has_number && has_specific
}

// ── Tests ────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_headings() {
        let html = "<h1>Title</h1><h2>Section</h2><p>Content here.</p>";
        let result = extract_html(html, &HtmlExtractConfig { semantic_tags: false, ..Default::default() });
        assert!(result.contains("# Title"), "result: {}", result);
        assert!(result.contains("## Section"), "result: {}", result);
        assert!(result.contains("Content here"), "result: {}", result);
    }

    #[test]
    fn strips_scripts_and_styles() {
        let html = "<p>Real content</p><script>var x = 1;</script><style>.foo{}</style><p>More content</p>";
        let result = extract_html(html, &HtmlExtractConfig::default());
        assert!(result.contains("Real content"));
        assert!(result.contains("More content"));
        assert!(!result.contains("var x"));
        assert!(!result.contains(".foo"));
    }

    #[test]
    fn strips_navigation() {
        let html = "<nav><a href='/home'>Home</a><a href='/about'>About</a></nav><p>Article content here.</p>";
        let result = extract_html(html, &HtmlExtractConfig::default());
        assert!(result.contains("Article content"));
        assert!(!result.contains("Home"));
    }

    #[test]
    fn preserves_links() {
        let html = r#"<p>See <a href="https://example.com">Example Site</a> for details.</p>"#;
        let result = extract_html(html, &HtmlExtractConfig::default());
        assert!(result.contains("[Example Site](https://example.com)"), "result: {}", result);
    }

    #[test]
    fn extracts_lists() {
        let html = "<ul><li>First item</li><li>Second item</li></ul>";
        let result = extract_html(html, &HtmlExtractConfig { semantic_tags: true, ..Default::default() });
        assert!(result.contains("- First item"), "result: {}", result);
        assert!(result.contains("- Second item"), "result: {}", result);
    }

    #[test]
    fn tags_definitions() {
        let html = "<p>A quantum computer is a computer that uses quantum states.</p>";
        let result = extract_html(html, &HtmlExtractConfig { semantic_tags: true, ..Default::default() });
        assert!(result.contains("[definition]"), "result: {}", result);
    }

    #[test]
    fn tags_key_facts() {
        let html = "<p>Founded in 1994, the company grew to 50 billion in revenue.</p>";
        let result = extract_html(html, &HtmlExtractConfig { semantic_tags: true, ..Default::default() });
        assert!(result.contains("[key_fact]"), "result: {}", result);
    }

    #[test]
    fn adds_source_provenance() {
        let config = HtmlExtractConfig {
            source_url: Some("https://example.com/article".to_string()),
            ..Default::default()
        };
        let result = extract_html("<p>Content</p>", &config);
        assert!(result.contains("[source: https://example.com/article"), "result: {}", result);
    }

    #[test]
    fn skips_boilerplate_by_class() {
        let html = r#"<div class="sidebar">Sidebar junk</div><p>Real article content.</p>"#;
        let result = extract_html(html, &HtmlExtractConfig::default());
        assert!(result.contains("Real article content"));
        assert!(!result.contains("Sidebar junk"));
    }

    #[test]
    fn handles_empty_html() {
        let result = extract_html("", &HtmlExtractConfig::default());
        assert!(result.is_empty() || result.contains("[source:"));
    }

    #[test]
    fn respects_max_chars() {
        let html: String = (0..100)
            .map(|i| format!("<p>Paragraph number {} with enough text to exceed the character limit easily.</p>", i))
            .collect();
        let config = HtmlExtractConfig { max_chars: 200, semantic_tags: false, ..Default::default() };
        let result = extract_html(&html, &config);
        assert!(result.len() < 400, "len={}", result.len());
        assert!(result.contains("[truncated:"), "result: {}...", &result[..result.len().min(200)]);
    }

    #[test]
    fn strips_hidden_elements() {
        let html = r#"<div role="menu" class="invisible opacity-0">Hidden menu</div><p>Visible content.</p>"#;
        let result = extract_html(html, &HtmlExtractConfig::default());
        assert!(result.contains("Visible content"));
        assert!(!result.contains("Hidden menu"));
    }

    #[test]
    fn strips_nav_link_blocks() {
        let html = r#"
            <div><a href="/a">Link1</a><a href="/b">Link2</a><a href="/c">Link3</a><a href="/d">Link4</a></div>
            <p>This is the real article content with enough text to be clearly identified as main content by the density scorer.</p>
            <p>Another paragraph of real content that helps establish this as the main content region of the page.</p>
        "#;
        let result = extract_html(html, &HtmlExtractConfig::default());
        assert!(result.contains("real article content"), "result: {}", result);
    }

    #[test]
    fn extracts_table_rows() {
        let html = "<table><tr><td>Name</td><td>Score</td></tr><tr><td>Alice</td><td>100</td></tr></table>";
        let result = extract_html(html, &HtmlExtractConfig { semantic_tags: false, ..Default::default() });
        assert!(result.contains("Name"), "result: {}", result);
        assert!(result.contains("Score"), "result: {}", result);
        assert!(result.contains("Alice"), "result: {}", result);
    }

    #[test]
    fn decodes_html_entities() {
        let html = "<p>Tom &amp; Jerry &lt;3</p>";
        let result = extract_html(html, &HtmlExtractConfig { semantic_tags: false, ..Default::default() });
        assert!(result.contains("Tom & Jerry <3"), "result: {}", result);
    }

    #[test]
    fn main_content_selection_prefers_dense_region() {
        // Simulate: nav (low density) -> article (high density) -> footer (low density)
        let blocks = vec![
            Block { text: "Home About".into(), text_chars: 10, link_chars: 10, link_count: 2,
                    tag_chars: 50, is_boilerplate: false, kind: BlockKind::Other },
            Block { text: "Important article content here".into(), text_chars: 30, link_chars: 0, link_count: 0,
                    tag_chars: 5, is_boilerplate: false, kind: BlockKind::Paragraph },
            Block { text: "More detailed explanation of the topic at hand".into(), text_chars: 45, link_chars: 0, link_count: 0,
                    tag_chars: 5, is_boilerplate: false, kind: BlockKind::Paragraph },
            Block { text: "Copyright 2024".into(), text_chars: 14, link_chars: 14, link_count: 1,
                    tag_chars: 40, is_boilerplate: false, kind: BlockKind::Other },
        ];

        let selected = select_main_content(&blocks);
        let texts: Vec<&str> = selected.iter().map(|b| b.text.as_str()).collect();
        assert!(texts.iter().any(|t| t.contains("Important")), "selected: {:?}", texts);
        assert!(texts.iter().any(|t| t.contains("More detailed")), "selected: {:?}", texts);
    }
}
