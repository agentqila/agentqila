//! Content-type detection from text structure, shared by `process` and the Python bindings.

/// Largest byte index <= `max_bytes` that lands on a UTF-8 char boundary.
/// `s.len().min(max_bytes)` alone isn't enough — it keeps a slice in bounds
/// but says nothing about landing between characters, and this codebase's
/// own text (em dashes, arrows, box-drawing) hits that constantly.
pub fn safe_byte_floor(s: &str, max_bytes: usize) -> usize {
    let mut idx = max_bytes.min(s.len());
    while idx > 0 && !s.is_char_boundary(idx) {
        idx -= 1;
    }
    idx
}

/// Detect content type from text structure.
pub fn detect_content_type(text: &str) -> &'static str {
    let trimmed = text.trim();
    if trimmed.starts_with('{') || trimmed.starts_with('[') {
        return "json";
    }
    // A file read with line numbers is source, whatever it contains. JSX in
    // it must not be mistaken for HTML.
    if is_line_numbered(trimmed) {
        return "code";
    }
    // grep / ripgrep output (`path:line: text`) is code search, never YAML: its colons are not mappings.
    if is_search_output(trimmed) {
        return "code";
    }
    // Only real HTML. Any leading `<` used to count, which sent Claude Code's
    // `<system-reminder>` instruction blocks through the HTML stripper.
    if is_html_document(trimmed) {
        return "html";
    }
    if trimmed.starts_with("---") || (trimmed.len() > 10 && trimmed[..safe_byte_floor(trimmed, 50)].contains(": ")) {
        return "yaml";
    }

    // Code detection
    let code_indicators = ["def ", "function ", "class ", "import ", "const ", "let ", "var ",
                          "fn ", "pub ", "struct ", "impl ", "#include", "package "];
    let code_score: usize = code_indicators.iter().filter(|ind| text.contains(*ind)).count();
    if code_score >= 2 {
        return "code";
    }

    if is_log_stream(text) {
        return "logs";
    }

    "text"
}

/// Every kind [`kind`] can answer, in the order facts are listed.
pub const KINDS: [&str; 9] = ["json", "html", "code", "diff", "table", "document", "logs", "yaml", "text"];

/// The context kind of a text (C3 R3 CT23): `diff`, `table` and `document` are new, everything else is exactly
/// [`detect_content_type`]. The passes still switch on `detect_content_type`; the kind drives budgets and facts, so
/// an item never moves between today's passes because a new kind exists.
pub fn kind(text: &str) -> &'static str {
    let trimmed = text.trim();
    let today = detect_content_type(text);
    if is_diff(trimmed) {
        return "diff";
    }
    // JSON, line-numbered source and real HTML keep their place ahead of the new kinds.
    if matches!(today, "json" | "html") || is_line_numbered(trimmed) {
        return today;
    }
    if is_table(trimmed) {
        return "table";
    }
    if is_document(trimmed) {
        return "document";
    }
    today
}

/// Every label [`sub_kind`] can answer. The first nine are [`KINDS`]; the rest refine them for the compression matrix.
pub const SUB_KINDS: [&str; 18] = [
    "json", "html", "code", "diff", "table", "document", "logs", "yaml", "text",
    "json_records", "log_repeats", "log_unique", "stack_trace", "grep_hits", "file_listing", "shell_output", "base64_blob",
    "filler_prose",
];

/// Share of words that are filler (see [`filler_ratio`]) at or above which prose is labelled `filler_prose`.
pub const FILLER_THRESHOLD: f64 = 0.08;

/// A finer label than [`kind`] for the compression matrix (plan 2026-11-05, slice M2). It NEVER feeds a pass, a budget
/// or a fact: [`kind`] and [`detect_content_type`] are unchanged, so no compiled byte moves. JSON, HTML, diff and table
/// keep their kind (`json_records` only refines JSON); the other kinds may be refined to `stack_trace`, `grep_hits`,
/// `file_listing`, `shell_output`, `base64_blob`, `log_repeats` / `log_unique`, and prose to `filler_prose`.
pub fn sub_kind(text: &str) -> &'static str {
    let t = text.trim();
    let base = kind(text);
    match base {
        "json" => return if is_json_records(t) { "json_records" } else { "json" },
        "html" | "diff" | "table" => return base,
        _ => {}
    }
    if is_stack_trace(t) {
        return "stack_trace";
    }
    if base == "code" && is_search_output(t) {
        return "grep_hits";
    }
    if is_shell_output(t) {
        return "shell_output";
    }
    if is_base64_blob(t) {
        return "base64_blob";
    }
    if base != "code" && is_file_listing(t) {
        return "file_listing";
    }
    if base == "logs" {
        return if log_has_repeats(t) { "log_repeats" } else { "log_unique" };
    }
    if matches!(base, "text" | "document") && filler_ratio(t) >= FILLER_THRESHOLD {
        return "filler_prose";
    }
    base
}

/// A JSON array of at least 5 objects that all have the same keys (the shape the TOON step targets), also when the
/// array sits under a single top-level key.
fn is_json_records(t: &str) -> bool {
    let Ok(v) = serde_json::from_str::<serde_json::Value>(t) else { return false };
    let arr = match &v {
        serde_json::Value::Array(a) => Some(a),
        serde_json::Value::Object(o) if o.len() == 1 => o.values().next().and_then(|x| x.as_array()),
        _ => None,
    };
    let Some(a) = arr else { return false };
    if a.len() < 5 {
        return false;
    }
    let keys = |x: &serde_json::Value| x.as_object().map(|o| o.keys().cloned().collect::<std::collections::BTreeSet<_>>());
    let Some(first) = keys(&a[0]) else { return false };
    a.iter().all(|x| keys(x).as_ref() == Some(&first))
}

/// One stack frame line: Python `File "x", line N`, Java / JS `at f(...)`, Rust backtrace `12: module::function`.
fn is_frame_line(l: &str) -> bool {
    let s = l.trim_start();
    if s.starts_with("File \"") && s.contains("\", line ") {
        return true;
    }
    if let Some(rest) = s.strip_prefix("at ") {
        let head = rest.split_whitespace().next().unwrap_or("");
        return head.contains('(') || (head.contains(':') && head.contains('/')) || head.contains('.');
    }
    let digits = s.bytes().take_while(u8::is_ascii_digit).count();
    digits > 0 && s[digits..].starts_with(": ") && s.contains("::")
}

/// At least 3 frame lines that make up a quarter of the non-blank lines.
fn is_stack_trace(t: &str) -> bool {
    let lines: Vec<&str> = t.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.len() < 4 {
        return false;
    }
    let frames = lines.iter().filter(|l| is_frame_line(l)).count();
    frames >= 3 && frames * 4 >= lines.len()
}

/// The first non-blank line is a prompt echo (`$ cmd`, `user@host:~$ cmd`, `PS C:\> cmd`) and there are at least 2
/// more lines.
fn is_shell_output(t: &str) -> bool {
    let is_prompt = |l: &str| {
        let s = l.trim_start();
        s.starts_with("$ ")
            || (s.starts_with("PS ") && s.contains("> "))
            || s.split_once("$ ").is_some_and(|(h, _)| h.contains('@') && h.contains(':') && !h.contains(' '))
    };
    let lines: Vec<&str> = t.lines().filter(|l| !l.trim().is_empty()).collect();
    lines.len() >= 3 && lines.first().is_some_and(|l| is_prompt(l))
}

/// One long unbroken run of base64 text (optionally a `data:...;base64,` URI, optionally wrapped at a fixed width).
fn is_base64_blob(t: &str) -> bool {
    let body = t.split_once(";base64,").map_or(t, |(_, b)| b);
    if body.len() < 200 {
        return false;
    }
    let lines: Vec<&str> = body.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
    let last = lines.len().saturating_sub(1);
    if lines.iter().enumerate().any(|(i, l)| i != last && l.len() < 40) {
        return false;
    }
    let joined: String = lines.concat();
    joined.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '/' | '=' | '-' | '_'))
        && joined.chars().any(|c| c.is_ascii_uppercase())
        && joined.chars().any(|c| c.is_ascii_lowercase())
        && joined.chars().any(|c| c.is_ascii_digit())
}

/// A bare path token, or an `ls -l` entry (tree glyphs allowed).
fn is_pathish(l: &str) -> bool {
    let s = l.trim().trim_start_matches(|c: char| matches!(c, '├' | '└' | '│' | '─' | ' ' | '|' | '`'));
    if s.is_empty() || s.len() > 200 {
        return false;
    }
    let b = s.as_bytes();
    if s.len() > 10 && matches!(b[0], b'd' | b'-' | b'l') && s[1..10].chars().all(|c| matches!(c, 'r' | 'w' | 'x' | '-' | 's' | 't')) {
        return true;
    }
    let tok = s.trim_end_matches('/');
    !tok.contains(char::is_whitespace)
        && (tok.contains('/') || tok.contains('.'))
        && tok.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '/' | '.' | '_' | '-' | '~' | '+' | '@' | '\\'))
}

/// At least 5 lines, 80% of them a bare path or an `ls -l` entry.
fn is_file_listing(t: &str) -> bool {
    let lines: Vec<&str> = t.lines().filter(|l| !l.trim().is_empty()).take(200).collect();
    lines.len() >= 5 && lines.iter().filter(|l| is_pathish(l)).count() * 10 >= lines.len() * 8
}

/// The message of a log line with the timestamp / level prefix dropped and digit runs and long hex ids replaced by
/// `#`, so two lines of the same message compare equal.
fn log_shape(l: &str) -> String {
    let mut out = String::new();
    let mut prefix = true;
    for w in l.split_whitespace() {
        let is_ts = w.bytes().next().is_some_and(|b| b.is_ascii_digit()) && (w.contains(':') || w.contains('-'));
        let is_lv = matches!(w.trim_matches(|c| c == '[' || c == ']' || c == ':'), "INFO" | "ERROR" | "WARN" | "DEBUG" | "TRACE" | "FATAL");
        if prefix && (is_ts || is_lv) {
            continue;
        }
        prefix = false;
        if !out.is_empty() {
            out.push(' ');
        }
        if w.len() >= 6 && w.bytes().all(|b| b.is_ascii_hexdigit()) {
            out.push('#');
            continue;
        }
        for c in w.chars() {
            let c = if c.is_ascii_digit() { '#' } else { c };
            if !(c == '#' && out.ends_with('#')) {
                out.push(c);
            }
        }
    }
    out
}

/// Three or more consecutive log lines with the same message once timestamps, numbers and ids are stripped.
fn log_has_repeats(t: &str) -> bool {
    let shapes: Vec<String> = t.lines().filter(|l| !l.trim().is_empty()).map(log_shape).collect();
    shapes.windows(3).any(|w| w[0] == w[1] && w[1] == w[2])
}

/// Words and phrases that carry no information in a document. Lower case; phrases match on word boundaries.
const FILLER: &[&str] = &[
    "very", "really", "basically", "actually", "just", "quite", "simply", "essentially", "literally", "certainly",
    "definitely", "obviously", "clearly", "honestly", "generally", "typically", "perhaps", "maybe", "rather", "somewhat",
    "please note that", "it is important to note that", "it should be noted that", "in order to", "kind of", "sort of",
    "as a matter of fact", "needless to say", "at the end of the day", "for what it is worth",
];

/// Share of the words of `text` (0.0 to 1.0) that belong to a filler word or phrase. Empty text is 0.
pub fn filler_ratio(text: &str) -> f64 {
    let words: Vec<String> = text
        .split(|c: char| !(c.is_alphanumeric() || c == '\''))
        .filter(|w| !w.is_empty())
        .map(str::to_lowercase)
        .collect();
    if words.is_empty() {
        return 0.0;
    }
    let phrases: Vec<Vec<&str>> = FILLER.iter().map(|p| p.split(' ').collect()).collect();
    let (mut i, mut hit) = (0usize, 0usize);
    while i < words.len() {
        // The longest phrase that starts here wins.
        let m = phrases
            .iter()
            .filter(|p| i + p.len() <= words.len() && p.iter().zip(&words[i..]).all(|(a, b)| a == b))
            .map(|p| p.len())
            .max();
        match m {
            Some(n) => {
                hit += n;
                i += n;
            }
            None => i += 1,
        }
    }
    hit as f64 / words.len() as f64
}

/// `diff --git`, or a `---` / `+++` file header pair followed by a `@@ -` hunk header, in the first 20 lines.
fn is_diff(text: &str) -> bool {
    let lines: Vec<&str> = text.lines().take(20).collect();
    if lines.iter().any(|l| l.starts_with("diff --git ")) {
        return true;
    }
    lines.windows(3).any(|w| w[0].starts_with("--- ") && w[1].starts_with("+++ ") && w[2].starts_with("@@ -"))
}

/// At least 5 lines with the same count (2 or more) of one delimiter in every line, or a Markdown pipe table.
fn is_table(text: &str) -> bool {
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).take(50).collect();
    if lines.len() < 5 {
        return false;
    }
    let is_rule = |l: &str| {
        let t = l.trim().trim_matches('|');
        !t.is_empty() && t.chars().all(|c| matches!(c, '-' | ':' | '|' | ' ')) && t.contains('-')
    };
    let first = lines[0].trim();
    if first.starts_with('|') && first.ends_with('|') && is_rule(lines[1]) {
        return true;
    }
    [',', '\t', '|'].iter().any(|d| {
        let n = lines[0].matches(*d).count();
        n >= 2 && lines.iter().all(|l| l.matches(*d).count() == n)
    })
}

/// Markdown headings outside code fences.
fn heading_count(text: &str) -> usize {
    let mut fenced = false;
    let mut n = 0;
    for l in text.lines() {
        let t = l.trim_start();
        if t.starts_with("```") || t.starts_with("~~~") {
            fenced = !fenced;
        } else if !fenced {
            let hashes = l.chars().take_while(|c| *c == '#').count();
            if (1..=6).contains(&hashes) && l[hashes..].starts_with(' ') && !l[hashes..].trim().is_empty() {
                n += 1;
            }
        }
    }
    n
}

/// Prose with at least 3 Markdown headings, or 2 and 2,000 characters. A leading `---` (front matter) stays YAML.
fn is_document(text: &str) -> bool {
    if text.starts_with("---") {
        return false;
    }
    let h = heading_count(text);
    h >= 3 || (h >= 2 && text.len() >= 2000)
}

/// Most of the first lines start with a line number followed by a tab or
/// `→`, as in Claude Code's Read output.
fn is_line_numbered(text: &str) -> bool {
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).take(10).collect();
    if lines.len() < 3 {
        return false;
    }
    let numbered = lines
        .iter()
        .filter(|l| {
            let rest = l.trim_start().trim_start_matches(|c: char| c.is_ascii_digit());
            rest.len() < l.trim_start().len() && (rest.starts_with('\t') || rest.starts_with('→'))
        })
        .count();
    numbered * 10 >= lines.len() * 8
}

/// Most of the first lines read `path:line:` or `path:line:col:` (grep -n, ripgrep, compiler locations). The path
/// has no spaces and contains a `.` or a separator, so `12:30:01 INFO ...` log lines do not match.
pub fn is_search_output(text: &str) -> bool {
    let text = text.trim();
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).take(20).collect();
    if lines.len() < 3 {
        return false;
    }
    let hits = lines.iter().filter(|l| is_search_line(l)).count();
    hits * 10 >= lines.len() * 8
}

fn is_search_line(line: &str) -> bool {
    // A drive letter's colon is part of the path.
    let b = line.as_bytes();
    let drive = b.len() > 2 && b[1] == b':' && b[0].is_ascii_alphabetic() && matches!(b[2], b'\\' | b'/');
    let rest = if drive { &line[2..] } else { line };
    let Some((path, tail)) = rest.split_once(':') else { return false };
    let digits = tail.bytes().take_while(u8::is_ascii_digit).count();
    !path.is_empty()
        && !path.contains(char::is_whitespace)
        && (path.contains('.') || path.contains('/') || path.contains('\\'))
        && digits > 0
        && tail[digits..].starts_with(':')
}

/// Starts with markup and contains a standard HTML tag.
fn is_html_document(text: &str) -> bool {
    if !text.starts_with('<') {
        return false;
    }
    const TAGS: &[&str] = &[
        "!doctype", "html", "head", "body", "div", "p", "span", "a", "script", "style",
        "table", "tr", "td", "ul", "ol", "li", "meta", "link", "section", "article",
        "nav", "header", "footer", "form", "img", "br", "h1", "h2", "h3", "h4",
    ];
    let lower = text[..safe_byte_floor(text, 4000)].to_ascii_lowercase();
    TAGS.iter().any(|t| {
        let open = format!("<{t}");
        lower.match_indices(&open).any(|(i, _)| {
            matches!(lower[i + open.len()..].chars().next(), Some(' ' | '>' | '/' | '\n' | '\t'))
        })
    })
}

/// A stream of timestamped or levelled log lines, the shape the log collapser
/// was built for. The collapser reorders lines and keeps one per pattern, so
/// test runs, compiler output and tracebacks are excluded: it would scramble
/// the details an agent needs from them.
fn is_log_stream(text: &str) -> bool {
    const NOT_A_LOG: &[&str] = &[
        "Traceback (most recent call last)", "panicked at", "test session starts",
        "test result:", "PASSED", "FAILED", "--> ", "error[E",
    ];
    if NOT_A_LOG.iter().any(|m| text.contains(m)) {
        return false;
    }
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.len() < 20 {
        return false;
    }
    let is_digit_at = |b: &[u8], i: usize| b.get(i).is_some_and(|c| c.is_ascii_digit());
    let log_like = lines
        .iter()
        .filter(|l| {
            let l = l.trim_start();
            let b = l.as_bytes();
            // 2026-10-08... or 13:20:42...
            let ts = (is_digit_at(b, 0) && is_digit_at(b, 3) && b.get(4) == Some(&b'-'))
                || (is_digit_at(b, 0) && is_digit_at(b, 1) && b.get(2) == Some(&b':'));
            let head = &l[..safe_byte_floor(l, 40)];
            let level = ["INFO", "ERROR", "WARN", "DEBUG", "TRACE", "FATAL"]
                .iter()
                .any(|lv| head.contains(lv));
            ts || level
        })
        .count();
    log_like * 10 >= lines.len() * 8
}
