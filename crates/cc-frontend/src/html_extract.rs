//! HTML5 parsing and conservative Markdown extraction.
//! No text-density pruning, invented table rows or paragraph-keyword deletion.
//! Supplied HTML is parsed without executing JavaScript or computing CSS layout.
use ego_tree::NodeRef;
use scraper::{ElementRef, Html, Node, Selector};
use std::sync::LazyLock;
use url::Url;

static MAIN: LazyLock<Selector> = LazyLock::new(|| Selector::parse("main, [role=main]").unwrap());
static ARTICLE: LazyLock<Selector> = LazyLock::new(|| Selector::parse("article").unwrap());
static BODY: LazyLock<Selector> = LazyLock::new(|| Selector::parse("body").unwrap());

/// Configuration for HTML-to-Markdown extraction.
#[derive(Debug, Clone)]
pub struct HtmlExtractConfig {
    /// Maximum Unicode characters including a truncation marker; unlimited by default.
    /// Only complete top-level blocks are retained when a limit is specified.
    pub max_chars: usize,
    /// Render links; their text is retained even when disabled.
    pub include_links: bool,
    /// Add heuristic surface-pattern tags, not semantic-quality guarantees.
    pub semantic_tags: bool,
    /// Source provenance and base URL for relative links.
    pub source_url: Option<String>,
}
impl Default for HtmlExtractConfig {
    fn default() -> Self {
        Self {
            max_chars: usize::MAX,
            include_links: true,
            semantic_tags: false,
            source_url: None,
        }
    }
}
/// Compatibility marker for semantic-tag consumers.
pub struct SemanticTag;
/// Explicit content-selection policy.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HtmlContentMode {
    /// Prefer visible main/article containers and exclude explicit navigation chrome.
    MainContent,
    /// Retain body content including navigation; still omit scripts and hidden elements.
    AllContent,
}
/// Extraction output and observable limitations.
#[derive(Debug, Clone)]
pub struct HtmlExtraction {
    /// Markdown, with sanitized HTML for tables containing spans.
    pub markdown: String,
    /// Raw HTML byte count.
    pub input_bytes: usize,
    /// UTF-8 output byte count, not tokens.
    pub output_bytes: usize,
    /// Complete retained blocks.
    pub blocks_kept: usize,
    /// Explicitly excluded subtrees during rendering.
    pub excluded_subtrees: usize,
    /// An explicit main/article region was selected.
    pub selected_main: bool,
    /// The configured limit omitted blocks.
    pub truncated: bool,
    /// Wall-clock extraction latency in milliseconds, including HTML parsing.
    pub latency_ms: f64,
    /// Output/input UTF-8 byte ratio; may exceed one for tiny inputs.
    pub byte_ratio: f64,
    /// Limitations encountered during extraction.
    pub warnings: Vec<String>,
}
/// Extract Markdown using the main-content policy.
pub fn extract_html(html: &str, config: &HtmlExtractConfig) -> String {
    extract_html_detailed(html, config, HtmlContentMode::MainContent).markdown
}
/// Parse HTML5, select content, render Markdown and report truncation.
pub fn extract_html_detailed(
    html: &str,
    config: &HtmlExtractConfig,
    mode: HtmlContentMode,
) -> HtmlExtraction {
    let started = std::time::Instant::now();
    let document = Html::parse_document(html);
    let mut renderer = Renderer {
        config,
        mode,
        base: config
            .source_url
            .as_deref()
            .and_then(|s| Url::parse(s).ok()),
        excluded: 0,
        warnings: vec![],
    };
    let mut roots = Vec::new();
    if mode == HtmlContentMode::MainContent {
        for selector in [&*MAIN, &*ARTICLE] {
            roots = document
                .select(selector)
                .filter(|e| !excluded(*e, mode) && e.text().any(|s| !s.trim().is_empty()))
                .filter(|e| {
                    !e.ancestors()
                        .filter_map(ElementRef::wrap)
                        .any(|a| excluded(a, mode) || selector.matches(&a))
                })
                .collect();
            if !roots.is_empty() {
                break;
            }
        }
    }
    let selected_main = !roots.is_empty();
    if roots.is_empty() {
        roots.push(
            document
                .select(&BODY)
                .next()
                .unwrap_or_else(|| document.root_element()),
        );
    }
    let mut blocks = Vec::new();
    for root in roots {
        renderer.blocks(*root, &mut blocks, 0);
    }
    if config.semantic_tags {
        if let Some(source) = &config.source_url {
            blocks.insert(
                0,
                format!(
                    "[source: {} | type: web_content]",
                    source.replace(['\n', '\r'], " ")
                ),
            );
        }
    }
    let (mut used, mut keep) = (0usize, 0usize);
    for block in &blocks {
        let count = block
            .chars()
            .count()
            .saturating_add(if keep == 0 { 0 } else { 2 });
        if used.saturating_add(count) > config.max_chars {
            break;
        }
        used += count;
        keep += 1;
    }
    let truncated = keep < blocks.len();
    let marker = "[truncated: character limit]";
    if truncated {
        while keep > 0 && used.saturating_add(marker.len() + 2) > config.max_chars {
            keep -= 1;
            used =
                used.saturating_sub(blocks[keep].chars().count() + if keep == 0 { 0 } else { 2 });
        }
        renderer
            .warnings
            .push("Character limit omitted complete blocks; output is incomplete.".into());
    }
    let mut markdown = blocks[..keep].join("\n\n");
    if truncated && marker.len() <= config.max_chars {
        if !markdown.is_empty() {
            markdown.push_str("\n\n");
        }
        markdown.push_str(marker);
    }
    HtmlExtraction {
        input_bytes: html.len(),
        output_bytes: markdown.len(),
        byte_ratio: if html.is_empty() {
            1.0
        } else {
            markdown.len() as f64 / html.len() as f64
        },
        latency_ms: started.elapsed().as_secs_f64() * 1000.0,
        markdown,
        blocks_kept: keep,
        excluded_subtrees: renderer.excluded,
        selected_main,
        truncated,
        warnings: renderer.warnings,
    }
}
/// Recognize HTML documents and common fragments, not ordinary comparisons.
pub fn looks_like_html(input: &str) -> bool {
    let prefix = input.trim_start();
    if !prefix.starts_with('<') {
        return false;
    }
    let lower: String = prefix
        .chars()
        .take(256)
        .flat_map(char::to_lowercase)
        .collect();
    [
        "<!doctype html",
        "<html",
        "<body",
        "<main",
        "<article",
        "<section",
        "<div",
        "<p",
        "<h1",
        "<h2",
        "<table",
        "<ul",
        "<ol",
        "<pre",
        "<!--",
    ]
    .iter()
    .any(|tag| {
        lower.starts_with(tag)
            && (tag.ends_with("--")
                || lower.as_bytes().get(tag.len()).is_none_or(|b| {
                    b.is_ascii_whitespace() || *b == b'>' || *b == b'/'
                }))
    })
}
fn excluded(element: ElementRef<'_>, mode: HtmlContentMode) -> bool {
    let e = element.value();
    if matches!(
        e.name(),
        "head" | "script" | "style" | "template" | "iframe" | "object" | "embed"
    ) {
        return true;
    }
    if e.attr("hidden").is_some()
        || e.attr("aria-hidden")
            .is_some_and(|v| v.eq_ignore_ascii_case("true"))
    {
        return true;
    }
    if let Some(style) = e.attr("style") {
        if style
            .split(';')
            .filter_map(|d| d.split_once(':'))
            .any(|(k, v)| {
                let v = v.trim().trim_end_matches("!important").trim();
                (k.trim().eq_ignore_ascii_case("display") && v.eq_ignore_ascii_case("none"))
                    || (k.trim().eq_ignore_ascii_case("visibility")
                        && v.eq_ignore_ascii_case("hidden"))
            })
        {
            return true;
        }
    }
    if mode == HtmlContentMode::AllContent {
        return false;
    }
    if matches!(e.name(), "nav" | "menu") {
        return true;
    }
    if e.name() == "footer"
        && !element
            .ancestors()
            .filter_map(ElementRef::wrap)
            .any(|a| matches!(a.value().name(), "main" | "article"))
    {
        return true;
    }
    if e.attr("role")
        .is_some_and(|r| matches!(r, "navigation" | "menubar" | "toolbar"))
    {
        return true;
    }
    const CHROME: &[&str] = &[
        "sidebar",
        "navbar",
        "advertisement",
        "ad-banner",
        "cookie-banner",
        "cookie-consent",
        "share-bar",
        "social-links",
    ];
    e.attr("class")
        .into_iter()
        .chain(e.attr("id"))
        .flat_map(str::split_ascii_whitespace)
        .any(|t| CHROME.iter().any(|c| t.eq_ignore_ascii_case(c)))
}
struct Renderer<'a> {
    config: &'a HtmlExtractConfig,
    mode: HtmlContentMode,
    base: Option<Url>,
    excluded: usize,
    warnings: Vec<String>,
}
impl Renderer<'_> {
    fn blocks(&mut self, node: NodeRef<'_, Node>, blocks: &mut Vec<String>, depth: usize) {
        if let Some(e) = ElementRef::wrap(node) {
            if excluded(e, self.mode) {
                self.excluded += 1;
                return;
            }
            if matches!(
                e.value().name(),
                "html" | "body" | "main" | "article" | "section" | "div"
            ) && depth < 128
            {
                let mut inline = String::new();
                for child in node.children() {
                    if ElementRef::wrap(child).is_some_and(|e| block_tag(e.value().name())) {
                        push_block(blocks, std::mem::take(&mut inline));
                        self.blocks(child, blocks, depth + 1);
                    } else {
                        inline.push_str(&self.render(child, depth + 1));
                    }
                }
                push_block(blocks, inline);
                return;
            }
        }
        push_block(blocks, self.render(node, depth));
    }
    fn children(&mut self, node: NodeRef<'_, Node>, depth: usize) -> String {
        let mut out = String::new();
        for child in node.children() {
            out.push_str(&self.render(child, depth + 1));
        }
        out
    }
    fn render(&mut self, node: NodeRef<'_, Node>, depth: usize) -> String {
        if let Node::Text(text) = node.value() {
            return escape_text(&collapse_space(text));
        }
        let Some(e) = ElementRef::wrap(node) else {
            return String::new();
        };
        if excluded(e, self.mode) {
            self.excluded += 1;
            return String::new();
        }
        if depth > 128 {
            if !self.warnings.iter().any(|w| w.starts_with("Deep")) {
                self.warnings
                    .push("Deep nesting rendered as visible plain text after depth 128.".into());
            }
            return self.deep_text(node);
        }
        let tag = e.value().name();
        if tag == "pre" {
            let text: String = e.text().collect();
            let fence = "`".repeat((longest_run(&text, '`') + 1).max(3));
            let language = e
                .child_elements()
                .find(|c| c.value().name() == "code")
                .and_then(|c| c.value().attr("class"))
                .and_then(|c| {
                    c.split_whitespace()
                        .find_map(|s| s.strip_prefix("language-"))
                })
                .filter(|s| {
                    s.chars()
                        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '+'))
                })
                .unwrap_or("");
            return format!(
                "\n\n{fence}{language}\n{}{fence}\n\n",
                if text.ends_with('\n') {
                    text
                } else {
                    format!("{text}\n")
                }
            );
        }
        if tag == "table" {
            return self.table(e, depth);
        }
        if matches!(tag, "ul" | "ol") {
            return self.list(e, depth);
        }
        if tag == "img" {
            return e.value().attr("alt").map(escape_text).unwrap_or_default();
        }
        if tag == "svg" {
            return e
                .value()
                .attr("aria-label")
                .map(escape_text)
                .unwrap_or_else(|| {
                    e.child_elements()
                        .filter(|c| matches!(c.value().name(), "title" | "desc"))
                        .map(|c| escape_text(&c.text().collect::<String>()))
                        .collect::<Vec<_>>()
                        .join(" ")
                });
        }
        let inner = self.children(node, depth);
        let text = inner.trim();
        // Whitespace-only inline spans can separate a number from its unit.
        if text.is_empty() && !matches!(tag, "br" | "hr") {
            return inner;
        }
        match tag {
            "h1" | "h2" | "h3" | "h4" | "h5" | "h6" => format!(
                "\n\n{} {}\n\n",
                "#".repeat((tag.as_bytes()[1] - b'0') as usize),
                text
            ),
            "p" => format!(
                "\n\n{}\n\n",
                if self.config.semantic_tags {
                    semantic_tag(text)
                } else {
                    text.into()
                }
            ),
            "div" | "section" | "article" | "main" | "header" | "footer" | "aside" | "figure"
            | "figcaption" | "dl" | "dt" | "dd" | "details" | "summary" => {
                format!("\n\n{text}\n\n")
            }
            "blockquote" => format!(
                "\n\n{}\n\n",
                text.lines()
                    .map(|l| format!("> {l}"))
                    .collect::<Vec<_>>()
                    .join("\n")
            ),
            "br" => "  \n".into(),
            "hr" => "\n\n---\n\n".into(),
            "strong" | "b" => wrap_inline("**", &inner),
            "em" | "i" => wrap_inline("*", &inner),
            "del" | "s" => wrap_inline("~~", &inner),
            "sub" | "sup" => format!("<{tag}>{inner}</{tag}>"),
            "code" | "kbd" | "samp" => {
                let raw = e.text().collect::<String>().replace('\n', " ");
                let ticks = "`".repeat(longest_run(&raw, '`') + 1);
                if raw.starts_with('`')
                    || raw.ends_with('`')
                    || (raw.starts_with(' ') && raw.ends_with(' '))
                {
                    format!("{ticks} {raw} {ticks}")
                } else {
                    format!("{ticks}{raw}{ticks}")
                }
            }
            "a" if self.config.include_links => {
                if let Some(href) = e.value().attr("href").and_then(|u| self.link(u)) {
                    format!(
                        "{}[{text}]({href}){}",
                        if inner.starts_with(char::is_whitespace) {
                            " "
                        } else {
                            ""
                        },
                        if inner.ends_with(char::is_whitespace) {
                            " "
                        } else {
                            ""
                        }
                    )
                } else {
                    inner
                }
            }
            _ => inner,
        }
    }
    // Span/nested tables use HTML cells; Markdown inside raw HTML is not rendered.
    fn sanitized_html(&mut self, node: NodeRef<'_, Node>, depth: usize) -> String {
        if let Node::Text(text) = node.value() {
            return escape_html(text);
        }
        let Some(e) = ElementRef::wrap(node) else {
            return String::new();
        };
        if excluded(e, self.mode) {
            self.excluded += 1;
            return String::new();
        }
        if depth > 128 {
            return escape_html(&self.deep_text(node));
        }
        let tag = e.value().name();
        if tag == "img" {
            return escape_html(e.value().attr("alt").unwrap_or(""));
        }
        let inner: String = node
            .children()
            .map(|n| self.sanitized_html(n, depth + 1))
            .collect();
        if tag == "a" && self.config.include_links {
            return e
                .value()
                .attr("href")
                .and_then(|u| self.link(u))
                .map(|url| format!("<a href=\"{}\">{inner}</a>", escape_html(&url)))
                .unwrap_or(inner);
        }
        if matches!(tag, "br" | "hr") {
            return format!("<{tag}>");
        }
        if matches!(
            tag,
            "p" | "div"
                | "strong"
                | "b"
                | "em"
                | "i"
                | "sup"
                | "sub"
                | "pre"
                | "code"
                | "ul"
                | "ol"
                | "li"
                | "blockquote"
                | "table"
                | "tr"
                | "td"
                | "th"
                | "caption"
        ) {
            let mut attrs = String::new();
            for name in ["colspan", "rowspan", "start", "value"] {
                if let Some(value) = e.value().attr(name).filter(|v| v.parse::<i64>().is_ok()) {
                    attrs.push_str(&format!(" {name}=\"{value}\""));
                }
            }
            if tag == "ol" && e.value().attr("reversed").is_some() {
                attrs.push_str(" reversed");
            }
            format!("<{tag}{attrs}>{inner}</{tag}>")
        } else {
            inner
        }
    }
    fn deep_text(&mut self, node: NodeRef<'_, Node>) -> String {
        let mut stack = vec![node];
        let mut out = String::new();
        while let Some(n) = stack.pop() {
            if let Node::Text(t) = n.value() {
                out.push_str(&escape_text(&collapse_space(t)));
            }
            if let Some(e) = ElementRef::wrap(n) {
                if excluded(e, self.mode) {
                    self.excluded += 1;
                    continue;
                }
                stack.extend(n.children().rev());
            }
        }
        out
    }
    fn link(&self, href: &str) -> Option<String> {
        let href = href.trim();
        if href.is_empty() {
            return None;
        }
        let parsed = Url::parse(href)
            .ok()
            .or_else(|| self.base.as_ref().and_then(|b| b.join(href).ok()));
        let value = if let Some(url) = parsed {
            if !matches!(url.scheme(), "http" | "https" | "mailto" | "tel") {
                return None;
            }
            url.to_string()
        } else {
            if href.split('/').next().is_some_and(|s| s.contains(':')) {
                return None;
            }
            href.to_string()
        };
        Some(
            value
                .replace(' ', "%20")
                .replace('(', "%28")
                .replace(')', "%29")
                .replace('<', "%3C")
                .replace('>', "%3E")
                .replace('\n', "%0A")
                .replace('\r', "%0D"),
        )
    }
    fn list(&mut self, e: ElementRef<'_>, depth: usize) -> String {
        let ordered = e.value().name() == "ol";
        let reversed = e.value().attr("reversed").is_some();
        let count = e
            .child_elements()
            .filter(|c| c.value().name() == "li")
            .count() as i64;
        let mut number = e
            .value()
            .attr("start")
            .and_then(|s| s.parse::<i64>().ok())
            .unwrap_or(if reversed { count } else { 1 });
        let mut lines = Vec::new();
        for li in e.child_elements().filter(|c| c.value().name() == "li") {
            if excluded(li, self.mode) {
                self.excluded += 1;
                continue;
            }
            if let Some(value) = li.value().attr("value").and_then(|s| s.parse::<i64>().ok()) {
                number = value;
            }
            let body = self.children(*li, depth + 1);
            let marker = if ordered {
                format!("{number}. ")
            } else {
                "- ".into()
            };
            let indent = " ".repeat(marker.len());
            let mut parts = body.trim().lines();
            if let Some(first) = parts.next() {
                lines.push(format!("{marker}{first}"));
                lines.extend(parts.map(|s| format!("{indent}{s}")));
            }
            number = if reversed {
                number.saturating_sub(1)
            } else {
                number.saturating_add(1)
            };
        }
        format!("\n\n{}\n\n", lines.join("\n"))
    }
    fn table(&mut self, table: ElementRef<'_>, depth: usize) -> String {
        let rows: Vec<_> = table
            .descendants()
            .filter_map(ElementRef::wrap)
            .filter(|e| e.value().name() == "tr")
            .filter(|e| {
                e.ancestors()
                    .filter_map(ElementRef::wrap)
                    .find(|a| a.value().name() == "table")
                    .is_some_and(|a| a.id() == table.id())
            })
            .filter(|e| {
                !e.ancestors()
                    .take_while(|a| a.id() != table.id())
                    .filter_map(ElementRef::wrap)
                    .any(|a| excluded(a, self.mode))
            })
            .collect();
        let mut rendered: Vec<Vec<(String, String, String, bool)>> = Vec::new();
        let complex = rows.iter().flat_map(|r| r.child_elements()).any(|c| {
            c.value().attr("colspan").is_some_and(|v| v != "1")
                || c.value().attr("rowspan").is_some_and(|v| v != "1")
                || c.descendants().filter_map(ElementRef::wrap).any(|e| {
                    matches!(
                        e.value().name(),
                        "table" | "pre" | "ul" | "ol" | "blockquote"
                    )
                })
        });
        for row in rows {
            if excluded(row, self.mode) {
                self.excluded += 1;
                continue;
            }
            let mut cells = Vec::new();
            for cell in row
                .child_elements()
                .filter(|e| matches!(e.value().name(), "td" | "th"))
            {
                let cols = cell.value().attr("colspan").unwrap_or("1").to_string();
                let rows = cell.value().attr("rowspan").unwrap_or("1").to_string();
                let body = if excluded(cell, self.mode) {
                    self.excluded += 1;
                    String::new()
                } else {
                    if complex {
                        cell.children()
                            .map(|n| self.sanitized_html(n, depth + 1))
                            .collect()
                    } else {
                        self.children(*cell, depth + 1)
                    }
                };
                cells.push((
                    body.trim().to_string(),
                    cols,
                    rows,
                    cell.value().name() == "th",
                ));
            }
            if !cells.is_empty() {
                rendered.push(cells);
            }
        }
        if rendered.is_empty() {
            return String::new();
        }
        let caption = table
            .child_elements()
            .find(|e| e.value().name() == "caption")
            .map(|e| self.render(*e, depth + 1))
            .unwrap_or_default();
        if complex {
            self.warnings
                .push("Table spans retained in HTML; columns were not guessed.".into());
            let mut out = format!("\n\n{}\n\n<table>\n", caption.trim());
            for row in rendered {
                out.push_str("<tr>");
                for (text, cols, rows, header) in row {
                    let tag = if header { "th" } else { "td" };
                    out.push_str(&format!(
                        "<{tag} colspan=\"{}\" rowspan=\"{}\">{}</{tag}>",
                        escape_html(&cols),
                        escape_html(&rows),
                        text
                    ));
                }
                out.push_str("</tr>\n");
            }
            out.push_str("</table>\n\n");
            return out;
        }
        let width = rendered.iter().map(Vec::len).max().unwrap_or(0);
        let has_header = rendered[0].iter().all(|c| c.3);
        let mut lines = Vec::new();
        if !has_header {
            lines.push(format!("| {} |", vec![""; width].join(" | ")));
        }
        for (i, row) in rendered.into_iter().enumerate() {
            if i == 0 && !has_header {
                lines.push(format!("| {} |", vec!["---"; width].join(" | ")));
            }
            let mut cells: Vec<_> = row
                .into_iter()
                .map(|c| c.0.replace('|', "\\|").replace('\n', "<br>"))
                .collect();
            cells.resize(width, String::new());
            lines.push(format!("| {} |", cells.join(" | ")));
            if i == 0 && has_header {
                lines.push(format!("| {} |", vec!["---"; width].join(" | ")));
            }
        }
        format!("\n\n{}\n\n{}\n\n", caption.trim(), lines.join("\n"))
    }
}
fn push_block(blocks: &mut Vec<String>, text: String) {
    let text = text.trim();
    if text.is_empty() {
        return;
    }
    // Normalize container whitespace without touching whitespace within code fences.
    let mut fence = 0usize;
    let mut blank = false;
    let mut lines = Vec::new();
    for line in text.lines() {
        let trimmed = line.trim_start();
        let ticks = trimmed.chars().take_while(|c| *c == '`').count();
        if ticks >= 3 {
            if fence == 0 {
                fence = ticks;
            } else if ticks >= fence && trimmed[ticks..].trim().is_empty() {
                fence = 0;
            }
        }
        if fence == 0 && line.trim().is_empty() {
            if !blank {
                lines.push("");
            }
            blank = true;
        } else {
            lines.push(line);
            blank = false;
        }
    }
    blocks.push(lines.join("\n"));
}
fn block_tag(tag: &str) -> bool {
    matches!(
        tag,
        "p" | "div"
            | "main"
            | "article"
            | "section"
            | "h1"
            | "h2"
            | "h3"
            | "h4"
            | "h5"
            | "h6"
            | "ul"
            | "ol"
            | "pre"
            | "table"
            | "blockquote"
            | "dl"
            | "header"
            | "footer"
            | "aside"
            | "nav"
            | "figure"
            | "details"
    )
}
fn collapse_space(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut space = false;
    for ch in text.chars() {
        if ch.is_whitespace() {
            if !space {
                out.push(' ');
            }
            space = true;
        } else {
            out.push(ch);
            space = false;
        }
    }
    out
}
fn escape_text(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '\\' | '`' | '*' | '_' | '[' | ']' | '#' => {
                out.push('\\');
                out.push(ch);
            }
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '&' => out.push_str("&amp;"),
            _ => out.push(ch),
        }
    }
    out
}
fn escape_html(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}
fn wrap_inline(marker: &str, text: &str) -> String {
    format!(
        "{}{marker}{}{marker}{}",
        if text.starts_with(char::is_whitespace) {
            " "
        } else {
            ""
        },
        text.trim(),
        if text.ends_with(char::is_whitespace) {
            " "
        } else {
            ""
        }
    )
}
fn longest_run(text: &str, target: char) -> usize {
    let (mut longest, mut current) = (0, 0);
    for ch in text.chars() {
        current = if ch == target { current + 1 } else { 0 };
        longest = longest.max(current);
    }
    longest
}
fn semantic_tag(text: &str) -> String {
    let lower: String = text
        .chars()
        .take(100)
        .flat_map(char::to_lowercase)
        .collect();
    if [" is a ", " is an ", " refers to ", " defined as "]
        .iter()
        .any(|p| lower.contains(p))
    {
        format!("[definition] {text} [/definition]")
    } else if text.chars().any(|c| c.is_ascii_digit())
        && ["percent", "billion", "million", "founded"]
            .iter()
            .any(|p| lower.contains(p))
    {
        format!("[key_fact] {text} [/key_fact]")
    } else {
        text.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn attributes_entities_and_relative_links() {
        let config = HtmlExtractConfig {
            source_url: Some("https://example.com/docs/page".into()),
            ..Default::default()
        };
        let out = extract_html(
            "<P title='a > b'>Caf&eacute; &#x1F680; <A HREF='../next?q=1&amp;x=2'>next</A></P>",
            &config,
        );
        assert!(
            out.contains("Café 🚀") && out.contains("[next](https://example.com/next?q=1&x=2)"),
            "{out}"
        );
    }
    #[test]
    fn code_preserves_indentation_and_fences() {
        let out = extract_html("<pre><code class='language-python'>if ready:\n    print(&quot;```&quot;)\n\n    return 3.5\n</code></pre>", &Default::default());
        assert!(
            out.contains("````python\nif ready:\n    print(\"```\")\n\n    return 3.5\n````"),
            "{out}"
        );
    }
    #[test]
    fn nested_hidden_and_void_tags_do_not_swallow_content() {
        let out = extract_html("<div hidden><div>hidden</div>still hidden</div><picture><source srcset=x><img alt='Chart 42'></picture><p>Visible fact</p>", &Default::default());
        assert!(
            !out.contains("hidden") && out.contains("Chart 42") && out.contains("Visible fact"),
            "{out}"
        );
    }
    #[test]
    fn important_words_and_headers_are_not_boilerplate() {
        let out = extract_html("<article><header><h1>Privacy policy</h1></header><p class='login-policy'>Users must not subscribe without consent.</p><aside>Exception: minors cannot enroll.</aside><footer>Source: policy 2026.</footer></article>", &Default::default());
        for fact in [
            "Privacy policy",
            "must not subscribe",
            "minors cannot enroll",
            "policy 2026",
        ] {
            assert!(out.contains(fact), "{out}");
        }
    }
    #[test]
    fn no_invented_rows_or_removed_repetition() {
        let out = extract_html(
            &"<p>Retries</p><p>3</p><p>Do not delete.</p>".repeat(6),
            &Default::default(),
        );
        assert!(!out.contains('|'));
        assert_eq!(out.matches("Do not delete.").count(), 6);
    }
    #[test]
    fn ordered_and_nested_lists() {
        let out = extract_html(
            "<ol start=3><li>First<ul><li>Nested</li></ul></li><li value=8>Second</li></ol>",
            &Default::default(),
        );
        assert!(
            out.contains("3. First") && out.contains("   - Nested") && out.contains("8. Second"),
            "{out}"
        );
    }
    #[test]
    fn tables_preserve_empty_cells_and_separator() {
        let out = extract_html(
            "<table><tr><th>Name<th>Value<tr><td>A<td><tr><td>B<td>3.5</table>",
            &Default::default(),
        );
        assert!(
            out.contains("| Name | Value |\n| --- | --- |\n| A |  |\n| B | 3.5 |"),
            "{out}"
        );
    }
    #[test]
    fn table_spans_are_not_guessed() {
        let out = extract_html_detailed(
            "<table><tr><th colspan=2>Group</th></tr><tr><td>A</td><td>2</td></tr></table>",
            &Default::default(),
            HtmlContentMode::AllContent,
        );
        assert!(out.markdown.contains("colspan=\"2\"") && !out.warnings.is_empty());
    }
    #[test]
    fn links_disabled_and_unsafe_schemes() {
        let html = "<p><a href=/ok>Good</a> <a href='javascript:bad()'>Label</a></p>";
        assert_eq!(
            extract_html(
                html,
                &HtmlExtractConfig {
                    include_links: false,
                    ..Default::default()
                }
            ),
            "Good Label"
        );
        assert!(!extract_html(html, &Default::default()).contains("javascript:"));
    }
    #[test]
    fn all_content_policy_is_explicit() {
        let html = "<nav>Navigation</nav><main><h1>Title</h1><p>Fact</p></main><p>Outside</p>";
        let main = extract_html_detailed(html, &Default::default(), HtmlContentMode::MainContent);
        let all = extract_html_detailed(html, &Default::default(), HtmlContentMode::AllContent);
        assert!(main.selected_main && !main.markdown.contains("Outside"));
        assert!(all.markdown.contains("Outside") && all.markdown.contains("Navigation"));
    }
    #[test]
    fn unicode_limits_and_no_default_truncation() {
        let out = extract_html_detailed(
            "<p>你好世界</p><pre>some code that cannot fit within this limit at all</pre>",
            &HtmlExtractConfig {
                max_chars: 40,
                ..Default::default()
            },
            HtmlContentMode::AllContent,
        );
        assert!(
            out.truncated
                && out.markdown.chars().count() <= 40
                && out.markdown.contains("你好世界")
                && !out.markdown.contains("```")
        );
        assert!(
            !extract_html_detailed(
                &"<p>नमस्ते 世界 🚀</p>".repeat(1000),
                &Default::default(),
                HtmlContentMode::AllContent
            )
            .truncated
        );
    }
    #[test]
    fn fragments_uppercase_and_comparisons() {
        assert!(looks_like_html("<HTML><BODY>test</BODY></HTML>"));
        assert!(looks_like_html("<table><tr><td>test</td></tr></table>"));
        assert!(!looks_like_html("x < y"));
        assert!(!looks_like_html("<Person>"));
    }
    #[test]
    fn deep_input_is_bounded() {
        let html = format!(
            "{}<p>Keep 42</p>{}",
            "<div>".repeat(1000),
            "</div>".repeat(1000)
        );
        let out = extract_html_detailed(&html, &Default::default(), HtmlContentMode::AllContent);
        assert!(out.markdown.contains("Keep 42") && !out.warnings.is_empty());
    }
    #[test]
    fn inline_spacing_and_scientific_notation_survive() {
        let out = extract_html(
            "<p>Do<strong> not </strong>delete CO<sub>2</sub> or x<sup>2</sup>.</p>",
            &Default::default(),
        );
        assert_eq!(out, "Do **not** delete CO<sub>2</sub> or x<sup>2</sup>.");
        assert_eq!(
            extract_html("<p>40,000<span>&nbsp;</span>km</p>", &Default::default()),
            "40,000 km"
        );
    }
    #[test]
    fn character_limit_zero_and_empty_input_are_explicit() {
        let out = extract_html_detailed(
            "<p>Do not delete.</p>",
            &HtmlExtractConfig {
                max_chars: 0,
                ..Default::default()
            },
            HtmlContentMode::AllContent,
        );
        assert!(out.truncated && out.markdown.is_empty());
        let empty = extract_html_detailed("", &Default::default(), HtmlContentMode::MainContent);
        assert!(empty.markdown.is_empty() && !empty.truncated);
    }

    #[test]
    fn span_tables_render_real_html_and_safe_links() {
        let out = extract_html("<table><tr><td colspan='2'><strong>Do not</strong> use <a href='https://example.com'>5 mg</a><script>bad()</script></td></tr></table>", &Default::default());
        assert!(out.contains("<strong>Do not</strong>"));
        assert!(out.contains("<a href=\"https://example.com/\">5 mg</a>"));
        assert!(!out.contains("bad()") && !out.contains("**Do not**"));
    }

    #[test]
    fn code_in_an_ordinary_table_preserves_whitespace() {
        let out = extract_html("<table><tr><th>Example</th></tr><tr><td><pre><code>if x &lt; 5:\n    keep()\n\n    stop()</code></pre></td></tr></table>", &Default::default());
        assert!(out.contains("<pre><code>if x &lt; 5:\n    keep()\n\n    stop()</code></pre>"));
        assert!(!out.contains("<br>"));
    }

    #[test]
    fn generated_malformed_html_is_deterministic_and_respects_character_limits() {
        let fragments = [
            "<div>",
            "</span>",
            "<p>",
            "<table><tr><td>",
            "<b title='>'>",
            "<ol start='9223372036854775807'><li>",
            "&amp;",
            "文🙂",
            "<!-- broken",
            "</table>",
        ];
        let mut seed = 73u64;
        for _ in 0..500 {
            let mut input = String::new();
            for _ in 0..32 {
                seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
                input.push_str(fragments[(seed >> 32) as usize % fragments.len()]);
            }
            let config = HtmlExtractConfig {
                max_chars: 100,
                ..Default::default()
            };
            let a = extract_html(&input, &config);
            assert!(a.chars().count() <= 100);
            assert_eq!(a, extract_html(&input, &config));
        }
    }
}
