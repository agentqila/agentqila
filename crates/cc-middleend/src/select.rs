//! Query-focused context selection.
//!
//! Scores every sentence against the user's query using BM25,
//! ranks by relevance, fills a token budget top-down.
//! Irrelevant sentences are dropped entirely — not rewritten.
//!
//! This is where the real compression happens: 70-90% savings
//! on large tool results by only keeping query-relevant content.

use cc_hir::estimate_tokens;
use std::collections::HashMap;

/// Result of query-focused selection.
#[derive(Debug, Clone)]
pub struct SelectionResult {
    /// Selected text (relevant sentences in original order).
    pub text: String,
    /// Token count of original input.
    pub original_tokens: u32,
    /// Token count of selected output.
    pub selected_tokens: u32,
    /// Number of sentences in input.
    pub total_sentences: u32,
    /// Number of sentences kept.
    pub kept_sentences: u32,
    /// Sentences that were dropped (for tracing).
    pub dropped: Vec<String>,
    /// Positions (as numbered by the sentence splitter) of the kept sentences, strictly increasing. Empty when the
    /// text was returned as is. [`select_positions`] rebuilds the same text from them without the query, so a
    /// recorded selection can be replayed (C3 R3 cache recovery).
    pub kept_positions: Vec<u32>,
    /// Sum of the BM25 relevance scores of the kept sentences. 0 when the text was returned as is or replayed
    /// from positions (no scores computed).
    pub kept_score_mass: f64,
    /// Sum of the relevance scores of all sentences.
    pub total_score_mass: f64,
}

impl SelectionResult {
    /// Share of the relevance score mass that was kept, in [0, 1]. When the total mass is 0 (no scores, or a
    /// replay from positions) it falls back to kept sentences over total sentences; nothing selected from -> 1.0.
    pub fn retention(&self) -> f64 {
        if self.total_score_mass > 0.0 {
            (self.kept_score_mass / self.total_score_mass).clamp(0.0, 1.0)
        } else if self.total_sentences > 0 {
            (self.kept_sentences as f64 / self.total_sentences as f64).clamp(0.0, 1.0)
        } else {
            1.0
        }
    }
}

/// A scored sentence with its position.
struct ScoredSentence {
    text: String,
    position: usize,
    score: f32,
    /// The relevance score without the retention bonus: what the score mass (quality) counts.
    mass: f32,
    tokens: u32,
    is_heading: bool,
}

/// Split text into sentences, handling abbreviations and edge cases.
fn split_sentences(text: &str) -> Vec<(String, usize, bool)> {
    // Log-like output (records, levels, stack frames) is line-structured: a `message.` at the end of one record must
    // not join the next records into one "sentence" (which also turned their newlines into spaces).
    if is_line_oriented(text) {
        return split_lines(text);
    }
    let mut sentences = Vec::new();
    let mut current = String::new();
    let mut pos = 0;

    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            if !current.trim().is_empty() {
                let is_heading = current.trim().starts_with('#')
                    || current.trim().starts_with("**")
                    || (current.trim().len() < 80 && current.trim().ends_with(':'));
                sentences.push((current.trim().to_string(), pos, is_heading));
                pos += 1;
                current.clear();
            }
            continue;
        }

        // Check if this line is a heading
        let is_heading = trimmed.starts_with('#')
            || trimmed.starts_with("**")
            || (trimmed.len() < 80 && trimmed.ends_with(':'));

        if is_heading {
            // Flush current sentence
            if !current.trim().is_empty() {
                sentences.push((current.trim().to_string(), pos, false));
                pos += 1;
                current.clear();
            }
            sentences.push((trimmed.to_string(), pos, true));
            pos += 1;
            continue;
        }

        // Split on sentence boundaries within a line
        let mut i = 0;
        let chars: Vec<char> = trimmed.chars().collect();
        let len = chars.len();

        while i < len {
            current.push(chars[i]);

            // Check for sentence boundary: . ! ? followed by space or end
            if (chars[i] == '.' || chars[i] == '!' || chars[i] == '?')
                && (i + 1 >= len || chars[i + 1] == ' ' || chars[i + 1] == '\n')
            {
                // Skip common abbreviations
                let word_before: String = current.chars().rev().skip(1)
                    .take_while(|c| c.is_alphabetic())
                    .collect::<String>()
                    .chars().rev().collect();
                let is_abbr = matches!(
                    word_before.to_lowercase().as_str(),
                    "mr" | "mrs" | "dr" | "vs" | "etc" | "inc" | "ltd" | "jr"
                    | "sr" | "st" | "no" | "vol" | "dept" | "approx" | "est"
                    | "e" | "i" // e.g., i.e.
                );
                // Skip decimal numbers (3.5)
                let is_decimal = i + 1 < len && chars[i + 1].is_ascii_digit();
                // Skip URLs
                let is_url = current.contains("http://") || current.contains("https://");

                if !is_abbr && !is_decimal && !is_url && current.trim().len() > 5 {
                    sentences.push((current.trim().to_string(), pos, false));
                    pos += 1;
                    current.clear();
                }
            }
            i += 1;
        }

        // Add space between lines if we're continuing a sentence
        if !current.is_empty() && !current.ends_with(' ') {
            current.push(' ');
        }
    }

    // Flush remaining
    if !current.trim().is_empty() {
        sentences.push((current.trim().to_string(), pos, false));
    }

    // No sentence boundaries (grep lines, log lines, lists without end marks): the whole text came out as one
    // huge "sentence", which no budget can select from. Lines are the units then.
    if sentences.len() == 1 && text.lines().filter(|l| !l.trim().is_empty()).count() > 1 {
        return split_lines(text);
    }

    sentences
}

/// Lines needed before a text can count as line-oriented output.
const LINE_ORIENTED_MIN_LINES: usize = 20;

/// Whether a line looks like a log record or a stack frame rather than prose: it starts with a digit, `[`, `{` or
/// indentation, or names a log level.
fn looks_like_record(line: &str) -> bool {
    let first = line.chars().next();
    if first.is_some_and(|c| c.is_ascii_digit() || c == '[' || c == '{' || c == ' ' || c == '\t') {
        return true;
    }
    line.split(|c: char| !c.is_ascii_alphanumeric())
        .any(|w| matches!(w, "TRACE" | "DEBUG" | "INFO" | "WARN" | "WARNING" | "ERROR" | "FATAL" | "CRITICAL"))
}

/// A text of at least [`LINE_ORIENTED_MIN_LINES`] non-empty lines, at least half of them log records or frames.
fn is_line_oriented(text: &str) -> bool {
    let (mut n, mut records) = (0usize, 0usize);
    for l in text.lines().filter(|l| !l.trim().is_empty()) {
        n += 1;
        records += usize::from(looks_like_record(l));
    }
    n >= LINE_ORIENTED_MIN_LINES && records * 2 >= n
}

/// `rest` (the text after a word) is a zero count: `: 0`, `=0`, `": 0.0`, `= none`, `: false` (a key-style counter
/// such as `errors: 0`). Only a literal zero-like value counts: `Error: 0x80070005` or `errors: 3` is not zero.
fn zero_count_after(rest: &str) -> bool {
    let r = rest.trim_start_matches(['"', '\'']).trim_start();
    let Some(r) = r.strip_prefix(':').or_else(|| r.strip_prefix('=')) else { return false };
    let v: String = r
        .trim_start()
        .trim_start_matches(['"', '\''])
        .chars()
        .take_while(|c| c.is_ascii_alphanumeric() || *c == '.')
        .collect();
    matches!(v.to_ascii_lowercase().as_str(), "0" | "0.0" | "none" | "false")
}

/// How much a unit signals a problem (diagnosis 2026-12-14, fix rounds 1 and 3): 2 for an error, 1 for a warning, 0
/// otherwise. Whole words only, case-insensitive: `error`, `errors`, `exception`, `exceptions`, `traceback`, `fatal`,
/// `critical`, `failure`, `failures`, `panic`, `panicked`; `failed` unless it is a zero count (`0 failed`,
/// `failed: 0`); and an exception type (`ValueError`, `NullPointerException`: capitalised, ending in `Error` or
/// `Exception`). Never an identifier (`error_count`, `on_error`, `error_handler`, `handleError`) or a zero counter
/// (`errors: 0`, `errors=none`). Warnings: `warn`, `warning`, `warnings`, under the same rules. An omission marker
/// line is never a signal.
pub(crate) fn signal(text: &str) -> u8 {
    if is_marker(text) {
        return 0;
    }
    let mut warn = false;
    let mut prev = "";
    let mut start = None;
    let bytes = text.as_bytes();
    let mut words: Vec<(usize, usize)> = Vec::new();
    for (i, &c) in bytes.iter().enumerate() {
        let w = c.is_ascii_alphanumeric() || c == b'_';
        match (w, start) {
            (true, None) => start = Some(i),
            (false, Some(s0)) => {
                words.push((s0, i));
                start = None;
            }
            _ => {}
        }
    }
    if let Some(s0) = start {
        words.push((s0, bytes.len()));
    }
    for (s0, e) in words {
        let w = &text[s0..e];
        let rest = &text[e..];
        let before = prev;
        prev = w;
        if w.contains('_') || w.len() < 4 {
            continue;
        }
        let l = w.to_ascii_lowercase();
        let zero = zero_count_after(rest);
        let error_word = matches!(
            l.as_str(),
            "error" | "errors" | "exception" | "exceptions" | "traceback" | "fatal" | "critical" | "failure"
                | "failures" | "panic" | "panicked"
        );
        let exception_type = w.as_bytes()[0].is_ascii_uppercase()
            && w.len() > 5
            && (w.ends_with("Error") || w.ends_with("Exception"))
            && w[1..].bytes().any(|c| c.is_ascii_lowercase());
        let failed = l == "failed" && before != "0";
        if (error_word || exception_type || failed) && !zero {
            return 2;
        }
        warn |= matches!(l.as_str(), "warn" | "warning" | "warnings") && !zero;
    }
    u8::from(warn)
}

/// A stack frame line: indented (`    at x.y(...)`, `  File "..."`). A frame run follows an error line directly and
/// ends at the first non-indented line (blank lines are not units).
fn is_frame(text: &str) -> bool {
    text.starts_with(' ') || text.starts_with('\t')
}

fn is_py_frame_start(text: &str) -> bool {
    text.trim_start().starts_with("File \"")
}

/// At most this many frames follow one error line.
const MAX_FRAME_RUN: usize = 12;
/// Share of the budget (percent) error lines and their frames may take together, and frames alone.
const ERROR_SHARE_PCT: u32 = 75;
const FRAME_SHARE_PCT: u32 = 25;
/// Retention bonuses over any BM25 score: the first and last unit, then warnings. Errors and frames are chosen
/// before the score fill, within their shares (see [`select_relevant`]).
const BONUS_ENDS: f32 = 100.0;
const BONUS_WARN: f32 = 20.0;

/// The class of every unit: 0 plain, 1 warning, 2 error, 3 frame (of the error at `.1`), 4 a frame past the bound.
///
/// A frame run is the indented lines right after an error line. After `Traceback (most recent call last):` a frame
/// is a `File "...", line N, in f` line with the indented code lines under it (an indented `raise X(...)` included),
/// never split; the first 3 and the last 9 frames are kept. Other runs keep their first 12 lines.
fn classes(units: &[(String, usize, bool)]) -> Vec<(u8, usize)> {
    let mut out: Vec<(u8, usize)> = Vec::with_capacity(units.len());
    let mut i = 0;
    while i < units.len() {
        let s = signal(&units[i].0);
        out.push((s, i));
        if s != 2 {
            i += 1;
            continue;
        }
        let e = i;
        let python = units[e].0.trim_start().starts_with("Traceback (most recent call last)");
        let mut j = i + 1;
        while j < units.len() && is_frame(&units[j].0) && (python || signal(&units[j].0) != 2) {
            j += 1;
        }
        if python {
            // frames: each `File "..."` line opens one; lines before the first one are their own frames
            let mut groups: Vec<(usize, usize)> = Vec::new();
            for k in e + 1..j {
                match groups.last_mut() {
                    Some(g) if !is_py_frame_start(&units[k].0) && is_py_frame_start(&units[g.0].0) => g.1 = k,
                    _ => groups.push((k, k)),
                }
            }
            let n = groups.len();
            for (g, (a, b)) in groups.iter().enumerate() {
                let keep = n <= MAX_FRAME_RUN || g < 3 || g >= n - (MAX_FRAME_RUN - 3);
                for _ in *a..=*b {
                    out.push(if keep { (3, e) } else { (4, e) });
                }
            }
        } else {
            for k in 0..j - (e + 1) {
                out.push(if k < MAX_FRAME_RUN { (3, e) } else { (4, e) }); // 4: a frame past the bound, never filled
            }
        }
        i = j;
    }
    out
}

/// The retention bonus of every unit, in order (ends and warnings; see [`classes`]).
fn retention_bonuses(units: &[(String, usize, bool)], cls: &[(u8, usize)], lines_mode: bool) -> Vec<f32> {
    let n = units.len();
    (0..n)
        .map(|i| {
            let mut b = if cls[i].0 == 1 { BONUS_WARN } else { 0.0 };
            if cls[i].0 == 0 && lines_mode && low_severity(&units[i].0) {
                b += BONUS_LOW_SEVERITY;
            }
            if i == 0 || i + 1 == n {
                b += BONUS_ENDS;
            }
            b
        })
        .collect()
}

/// The frame groups that follow unit `i` when it opens one: a `File "..."` line and the frame lines under it, or the
/// one line. Indexes into `units`.
fn frame_group(units: &[(String, usize, bool)], cls: &[(u8, usize)], i: usize) -> Vec<usize> {
    let mut g = vec![i];
    if is_py_frame_start(&units[i].0) {
        let mut k = i + 1;
        while k < units.len() && cls[k] == cls[i] && !is_py_frame_start(&units[k].0) {
            g.push(k);
            k += 1;
        }
    }
    g
}

/// The error lines and frames kept ahead of the score fill: errors alternately from the front and the back (a
/// spread: the first and the last ones) while they fit [`ERROR_SHARE_PCT`] of `budget`, then the frames of kept
/// errors in order, whole frames only, while frames fit [`FRAME_SHARE_PCT`] and both together the error share.
/// Indexes into `units`.
fn priority_units(units: &[(String, usize, bool)], cls: &[(u8, usize)], budget: u32, reserved: u32) -> Vec<usize> {
    let tok = |i: usize| estimate_tokens(&units[i].0) + 1; // + the line join
    let share = budget.saturating_mul(ERROR_SHARE_PCT) / 100;
    let frame_share = budget.saturating_mul(FRAME_SHARE_PCT) / 100;
    let room = budget.saturating_sub(reserved);
    let errs: Vec<usize> = (0..units.len()).filter(|&i| cls[i].0 == 2).collect();
    let mut kept = Vec::new();
    let mut used = 0u32;
    let (mut lo, mut hi) = (0usize, errs.len());
    let mut front = true;
    while lo < hi {
        let i = if front { errs[lo] } else { errs[hi - 1] };
        let t = tok(i);
        if used + t > share || used + t > room {
            break;
        }
        used += t;
        kept.push(i);
        if front { lo += 1 } else { hi -= 1 }
        front = !front;
    }
    let chosen: std::collections::HashSet<usize> = kept.iter().copied().collect();
    let mut frames_used = 0u32;
    let mut i = 0;
    while i < units.len() {
        if cls[i].0 == 3 && chosen.contains(&cls[i].1) {
            let g = frame_group(units, cls, i);
            let t: u32 = g.iter().map(|&k| tok(k)).sum();
            if frames_used + t > frame_share || used + t > share || used + t > room {
                break;
            }
            frames_used += t;
            used += t;
            i = g[g.len() - 1] + 1;
            kept.extend(g);
            continue;
        }
        i += 1;
    }
    kept
}

/// The prefix of an omission marker line. A unit starting with it is an earlier marker: never counted as content and
/// never output again; its counts are merged into the new marker.
pub const MARKER_PREFIX: &str = "[AQ: ";
/// Tokens kept free for the marker when a cut happens (a quarter of a budget under 256).
const MARKER_RESERVE: u32 = 64;
/// Below this score bonus, INFO / DEBUG / TRACE lines of a log are filled after every other line.
const BONUS_LOW_SEVERITY: f32 = -50.0;

fn is_marker(t: &str) -> bool {
    t.starts_with(MARKER_PREFIX)
}

/// `N` of the noise pass's in-band line `[... N more similar lines (class) ...]`.
fn collapsed_count(t: &str) -> Option<u64> {
    let r = t.strip_prefix("[... ")?;
    let (n, rest) = r.split_once(' ')?;
    rest.starts_with("more similar lines").then(|| n.parse().ok()).flatten()
}

/// A log line at INFO, DEBUG or TRACE that signals nothing (only in line-oriented text).
fn low_severity(t: &str) -> bool {
    t.split(|c: char| !c.is_ascii_alphanumeric()).any(|w| matches!(w, "INFO" | "DEBUG" | "TRACE"))
}

fn thousands(n: usize) -> String {
    let s = n.to_string();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// `n` and its noun, singular for one: `1 line`, `2 lines`.
fn count(n: usize, noun: &str) -> String {
    format!("{} {noun}{}", thousands(n), if n == 1 { "" } else { "s" })
}

/// The counts of earlier markers in a text being cut again (so a re-cut keeps one marker).
#[derive(Default)]
struct OldCounts {
    present: bool,
    omitted: usize,
    total: usize,
    collapsed: usize,
    low: usize,
    rel: usize,
}

/// The number after `key` in a marker (commas allowed), or 0.
fn marker_num(m: &str, key: &str) -> usize {
    m.find(key)
        .map(|i| {
            m[i + key.len()..]
                .chars()
                .take_while(|c| c.is_ascii_digit() || *c == ',')
                .filter(|c| c.is_ascii_digit())
                .collect::<String>()
                .parse()
                .unwrap_or(0)
        })
        .unwrap_or(0)
}

fn old_counts(units: &[(String, usize, bool)]) -> OldCounts {
    let mut o = OldCounts::default();
    for (t, _, _) in units.iter().filter(|u| is_marker(&u.0)) {
        o.present = true;
        o.omitted += marker_num(t, "omitted ");
        if let Some(i) = t.find(" of ") {
            o.total = o.total.max(marker_num(&t[i..], " of "));
        }
        o.collapsed += marker_num(t, "collapsed ");
        o.low += t
            .match_indices("; omitted ")
            .map(|(i, k)| &t[i + k.len()..])
            .find(|r| r.trim_start_matches(|c: char| c.is_ascii_digit() || c == ',').starts_with(" INFO/DEBUG"))
            .map(|r| marker_num(r, ""))
            .unwrap_or(0);
        o.rel += marker_num(t, "cut by relevance: ");
    }
    o
}

/// For line-oriented text: each unit's 1-based line range in the ORIGINAL tool output, counting every physical line
/// (blank ones too) and the lines a noise-collapse line stands for; and the original line count.
fn original_lines(text: &str, units: &[(String, usize, bool)]) -> (Vec<(usize, usize)>, usize) {
    let mut spans = Vec::with_capacity(units.len());
    let mut extra: isize = 0; // original lines minus physical lines so far
    let mut physical = 0usize;
    for (p, l) in text.lines().enumerate() {
        physical = p + 1;
        if l.trim().is_empty() {
            continue;
        }
        let start = (p as isize + 1 + extra).max(1) as usize;
        let t = l.trim_end();
        if is_marker(t) {
            spans.push((start, start));
            extra -= 1; // an earlier marker stands for no line of the original
            continue;
        }
        let n = collapsed_count(t).unwrap_or(1).max(1) as usize;
        spans.push((start, start + n - 1));
        extra += n as isize - 1;
    }
    (spans, (physical as isize + extra).max(0) as usize)
}

/// The omission marker of a cut and the unit index it goes before (diagnosis 2026-12-14): one ASCII line,
/// categories in a fixed order, non-zero ones only, exact counts, never any dropped text:
/// `[AQ: <reason>; omitted D of M lines (lines A-B); collapsed R repeated lines; omitted S INFO/DEBUG lines; kept all
/// N ERROR lines and frames; cut by relevance: C lines]`. M and A-B are lines of the original tool output; the range
/// only when one contiguous run was dropped. Earlier markers are merged (their counts added, their total kept).
/// `None` when nothing was dropped.
fn omission_marker(text: &str, units: &[(String, usize, bool)], kept: &std::collections::HashSet<usize>, lines: bool,
                   reason: Option<&str>) -> Option<(usize, String)> {
    let cls = classes(units);
    let noun = if lines { "line" } else { "sentence" };
    let old = old_counts(units);
    let (spans, orig_total) = if lines { original_lines(text, units) } else { (Vec::new(), 0) };
    let (mut total, mut omitted, mut low, mut rel) = (0usize, 0usize, 0usize, 0usize);
    let (mut errs, mut errs_kept, mut frames, mut frames_kept) = (0usize, 0usize, 0usize, 0usize);
    let mut collapsed = 0usize;
    let mut gaps: Vec<(usize, usize)> = Vec::new(); // (first, last) unit index of each dropped run
    let mut first_gap = None;
    for (i, (t, pos, _)) in units.iter().enumerate() {
        if is_marker(t) {
            continue;
        }
        total += 1;
        collapsed += collapsed_count(t).unwrap_or(0) as usize;
        let k = kept.contains(pos);
        match cls[i].0 {
            2 => { errs += 1; errs_kept += usize::from(k) }
            3 | 4 => { frames += 1; frames_kept += usize::from(k) }
            _ => {}
        }
        if k {
            continue;
        }
        omitted += 1;
        first_gap.get_or_insert(i);
        match gaps.last_mut() {
            Some(g) if g.1 + 1 == i || units[g.1 + 1..i].iter().all(|u| is_marker(&u.0)) => g.1 = i,
            _ => gaps.push((i, i)),
        }
        if cls[i].0 < 2 {
            if lines && cls[i].0 == 0 && low_severity(t) {
                low += 1;
            } else {
                rel += 1;
            }
        }
    }
    if omitted == 0 {
        return None;
    }
    let total = if old.present { old.total.max(total) } else if lines { orig_total } else { total };
    let mut m = String::from(MARKER_PREFIX);
    if let Some(r) = reason {
        m.push_str(r);
        m.push_str("; ");
    }
    m.push_str(&format!("omitted {} of {}", thousands(omitted + old.omitted), count(total, noun)));
    if let ([(a, b)], false) = (gaps.as_slice(), old.present) {
        let (sa, sb) = if lines { (spans[*a].0, spans[*b].1) } else { (a + 1, b + 1) };
        m.push_str(&format!(" ({noun}s {sa}-{sb})"));
    }
    if collapsed + old.collapsed > 0 {
        m.push_str(&format!("; collapsed {}", count(collapsed + old.collapsed, "repeated line")));
    }
    if low + old.low > 0 {
        m.push_str(&format!("; omitted {} INFO/DEBUG {}", thousands(low + old.low), if low + old.low == 1 { "line" } else { "lines" }));
    }
    if errs > 0 {
        if errs_kept == errs && frames_kept == frames {
            m.push_str(&format!("; kept all {} ERROR {} and frames", thousands(errs), if errs == 1 { "line" } else { "lines" }));
        } else {
            m.push_str(&format!("; kept {} of {} ERROR {}", thousands(errs_kept), thousands(errs), if errs == 1 { "line" } else { "lines" }));
            if frames > 0 {
                m.push_str(&format!(" and {} of {} frames", thousands(frames_kept), thousands(frames)));
            }
        }
    }
    if rel + old.rel > 0 {
        m.push_str(&format!("; cut by relevance: {}", count(rel + old.rel, noun)));
    }
    m.push(']');
    first_gap.map(|g| (g, m))
}

/// The kept units in order with the marker before the first dropped one; earlier markers are not output again.
fn render(text: &str, units: &[(String, usize, bool)], kept: &std::collections::HashSet<usize>, lines: bool,
          reason: Option<&str>) -> String {
    let marker = omission_marker(text, units, kept, lines, reason);
    let mut out: Vec<&str> = Vec::new();
    for (i, (t, pos, _)) in units.iter().enumerate() {
        if let Some((at, m)) = &marker {
            if *at == i {
                out.push(m.as_str());
            }
        }
        if kept.contains(pos) && !(marker.is_some() && is_marker(t)) {
            out.push(t.as_str());
        }
    }
    out.join("\n")
}

/// Every non-empty line as one unit, numbered in order. A line that looks like a heading is marked as one. Leading
/// indentation is kept (a stack frame stays recognisable as one); trailing whitespace is not.
fn split_lines(text: &str) -> Vec<(String, usize, bool)> {
    text.lines()
        .map(str::trim_end)
        .filter(|l| !l.trim().is_empty())
        .enumerate()
        .map(|(pos, l)| (l.to_string(), pos, l.starts_with('#') || (l.len() < 80 && l.ends_with(':'))))
        .collect()
}

/// Compute BM25-like score for a sentence against query terms.
pub(crate) fn score_sentence(
    sentence: &str,
    query_terms: &[String],
    df: &HashMap<String, u32>,
    n_docs: u32,
    avg_dl: f32,
) -> f32 {
    if query_terms.is_empty() || sentence.is_empty() {
        return 0.0;
    }

    let words: Vec<String> = sentence.split_whitespace()
        .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
        .filter(|w| !w.is_empty())
        .collect();
    let dl = words.len() as f32;
    let k1: f32 = 1.2;
    let b: f32 = 0.75;

    let mut score: f32 = 0.0;

    for qt in query_terms {
        let tf = words.iter().filter(|w| *w == qt).count() as f32;
        if tf == 0.0 {
            continue;
        }
        let doc_freq = *df.get(qt).unwrap_or(&0) as f32;
        let idf = if doc_freq > 0.0 && n_docs > 0 {
            ((n_docs as f32 - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0).ln()
        } else {
            1.0 // unknown term = potentially important
        };
        let numerator = tf * (k1 + 1.0);
        let denominator = tf + k1 * (1.0 - b + b * dl / avg_dl);
        score += idf * numerator / denominator;
    }

    score
}

/// The terms of a query: lowercase, stop words and one-letter words removed, in query order.
pub(crate) fn query_terms(query: &str) -> Vec<String> {
    let stop_words: std::collections::HashSet<&str> = [
        "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did", "will", "would", "shall",
        "should", "may", "might", "must", "can", "could", "of", "in", "to",
        "for", "with", "on", "at", "from", "by", "about", "as", "into",
        "through", "during", "before", "after", "above", "below", "between",
        "and", "but", "or", "nor", "not", "so", "yet", "both", "either",
        "neither", "each", "every", "all", "any", "few", "more", "most",
        "other", "some", "such", "no", "only", "own", "same", "than",
        "too", "very", "just", "because", "if", "when", "where", "how",
        "what", "which", "who", "whom", "this", "that", "these", "those",
        "i", "me", "my", "we", "our", "you", "your", "he", "him", "his",
        "she", "her", "it", "its", "they", "them", "their",
    ].into_iter().collect();

    query
        .split_whitespace()
        .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
        .filter(|w| w.len() > 1 && !stop_words.contains(w.as_str()))
        .collect()
}

/// Select the most relevant sentences from text for a given query.
///
/// Fills a token budget top-down by relevance score.
/// Headings are kept if any sentence under them is kept.
/// Selected sentences are returned in their original order.
pub fn select_relevant(text: &str, query: &str, budget_tokens: u32) -> SelectionResult {
    select_relevant_with(text, query, budget_tokens, None)
}

/// [`select_relevant`] with a reason the marker names first (`safety ceiling` for the hard ceiling of a tool result).
pub fn select_relevant_with(text: &str, query: &str, budget_tokens: u32, reason: Option<&str>) -> SelectionResult {
    let original_tokens = estimate_tokens(text);

    // If text is already small enough, return as-is
    if original_tokens <= budget_tokens {
        return SelectionResult {
            text: text.to_string(),
            original_tokens,
            selected_tokens: original_tokens,
            total_sentences: 0,
            kept_sentences: 0,
            dropped: vec![],
            kept_positions: vec![],
            kept_score_mass: 0.0,
            total_score_mass: 0.0,
        };
    }

    let query_terms = query_terms(query);

    // Split into sentences
    let raw_sentences = split_sentences(text);
    let n_docs = raw_sentences.len() as u32;

    if n_docs == 0 {
        return SelectionResult {
            text: text.to_string(),
            original_tokens,
            selected_tokens: original_tokens,
            total_sentences: 0,
            kept_sentences: 0,
            dropped: vec![],
            kept_positions: vec![],
            kept_score_mass: 0.0,
            total_score_mass: 0.0,
        };
    }

    // Build document frequencies
    let mut df: HashMap<String, u32> = HashMap::new();
    for (sent, _, _) in &raw_sentences {
        let terms: std::collections::HashSet<String> = sent
            .split_whitespace()
            .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
            .filter(|w| !w.is_empty())
            .collect();
        for term in terms {
            *df.entry(term).or_insert(0) += 1;
        }
    }

    let avg_dl = raw_sentences.iter()
        .map(|(s, _, _)| s.split_whitespace().count() as f32)
        .sum::<f32>() / n_docs.max(1) as f32;

    let cls = classes(&raw_sentences);
    let lines_mode = raw_sentences.len() == text.lines().filter(|l| !l.trim().is_empty()).count();
    let bonuses = retention_bonuses(&raw_sentences, &cls, lines_mode);
    // Room for the omission marker (it counts against the budget); the final text is measured and trimmed below.
    let hard_budget = budget_tokens;
    let budget_tokens = budget_tokens - if budget_tokens > MARKER_RESERVE * 4 { MARKER_RESERVE } else { budget_tokens / 4 };

    // Score each sentence
    let mut scored: Vec<ScoredSentence> = raw_sentences.iter()
        .zip(&bonuses)
        .map(|((text, pos, is_heading), bonus)| {
            let mut score = score_sentence(text, &query_terms, &df, n_docs, avg_dl);

            // Position bonus: first 3 and last 2 sentences are usually important
            if *pos < 3 {
                score += 0.5;
            } else if *pos >= raw_sentences.len().saturating_sub(2) {
                score += 0.3;
            }

            // Content type bonus: sentences with numbers, dates, proper nouns
            let has_numbers = text.chars().any(|c| c.is_ascii_digit());
            let has_caps = text.split_whitespace().any(|w| {
                w.len() > 1 && w.chars().next().is_some_and(|c| c.is_uppercase())
                    && !matches!(w, "The" | "This" | "That" | "These" | "Those" | "It" | "If" | "In" | "On" | "At" | "For" | "But" | "And" | "Or")
            });
            if has_numbers { score += 0.2; }
            if has_caps { score += 0.1; }

            // Heading bonus — headings that contain query terms are very relevant
            if *is_heading {
                let heading_match = query_terms.iter().any(|qt| text.to_lowercase().contains(qt.as_str()));
                if heading_match {
                    score += 1.0;
                } else {
                    score += 0.1; // small bonus for structure
                }
            }

            ScoredSentence {
                text: text.clone(),
                position: *pos,
                score: score + bonus,
                mass: score,
                tokens: estimate_tokens(text),
                is_heading: *is_heading,
            }
        })
        .collect();

    let total_score_mass: f64 = scored.iter().map(|s| s.mass.max(0.0) as f64).sum();

    // Sort by score descending
    scored.sort_by(|a, b| b.score.partial_cmp(&a.score).unwrap_or(std::cmp::Ordering::Equal));

    // Fill budget top-down
    let mut selected_positions: std::collections::HashSet<usize> = std::collections::HashSet::new();
    let mut used_tokens: u32 = 0;
    let mut dropped = Vec::new();

    // The first and last unit, then errors and their frames within their shares (fix round 1, I2 / I3).
    let n_units = raw_sentences.len();
    let mut ends: Vec<usize> = if n_units > 1 { vec![0, n_units - 1] } else { vec![0] };
    ends.extend((0..n_units).filter(|&i| is_marker(&raw_sentences[i].0) || collapsed_count(&raw_sentences[i].0).is_some()));
    // the order units were chosen in, the most important first: trimmed from the end if the text runs over
    let mut picks: Vec<usize> = Vec::new();
    for &i in &ends {
        let t = estimate_tokens(&raw_sentences[i].0);
        if used_tokens + t <= budget_tokens && selected_positions.insert(raw_sentences[i].1) {
            used_tokens += t;
            picks.push(raw_sentences[i].1);
        }
    }
    for i in priority_units(&raw_sentences, &cls, budget_tokens, used_tokens) {
        if selected_positions.insert(raw_sentences[i].1) {
            used_tokens += estimate_tokens(&raw_sentences[i].0) + 1;
            picks.push(raw_sentences[i].1);
        }
    }

    // Errors and frames not kept within their shares stay out: the cap leaves the rest of the budget to context.
    let capped: std::collections::HashSet<usize> = raw_sentences
        .iter()
        .zip(&cls)
        .filter(|(_, c)| c.0 >= 2)
        .map(|((_, pos, _), _)| *pos)
        .collect();
    for sent in &scored {
        if selected_positions.contains(&sent.position) {
            continue;
        }
        if capped.contains(&sent.position) {
            dropped.push(sent.text.clone());
            continue;
        }
        if used_tokens + sent.tokens <= budget_tokens {
            selected_positions.insert(sent.position);
            used_tokens += sent.tokens;
            picks.push(sent.position);
        } else {
            if !sent.is_heading {
                dropped.push(sent.text.clone());
            }
        }
    }

    // Also include headings that precede any selected sentence
    for sent in &scored {
        if sent.is_heading && !selected_positions.contains(&sent.position) {
            // Check if any sentence after this heading (within 5 positions) is selected
            let has_selected_child = (sent.position + 1..sent.position + 6)
                .any(|p| selected_positions.contains(&p));
            if has_selected_child && used_tokens + sent.tokens <= budget_tokens + 20 {
                selected_positions.insert(sent.position);
                used_tokens += sent.tokens;
                picks.push(sent.position);
            }
        }
    }

    // When the shares left budget unused (an all-error log), the remaining error lines fill it, still spread.
    let left: Vec<usize> = (0..n_units).filter(|&i| cls[i].0 == 2 && !selected_positions.contains(&raw_sentences[i].1)).collect();
    let (mut lo, mut hi, mut front) = (0usize, left.len(), true);
    while lo < hi {
        let i = if front { left[lo] } else { left[hi - 1] };
        let t = estimate_tokens(&raw_sentences[i].0) + 1;
        if used_tokens + t > budget_tokens {
            break;
        }
        used_tokens += t;
        selected_positions.insert(raw_sentences[i].1);
        picks.push(raw_sentences[i].1);
        if front { lo += 1 } else { hi -= 1 }
        front = !front;
    }
    // Never over the budget: the rendered text (line joins and the marker included) is measured, and the last-chosen
    // units go until it fits.
    let mut result_text = render(text, &raw_sentences, &selected_positions, lines_mode, reason);
    while estimate_tokens(&result_text) > hard_budget {
        let Some(p) = picks.pop() else { break };
        selected_positions.remove(&p);
        result_text = render(text, &raw_sentences, &selected_positions, lines_mode, reason);
    }

    // Rebuild text in original order
    let mut ordered: Vec<(usize, String)> = Vec::new();
    for sent in &scored {
        if selected_positions.contains(&sent.position) {
            ordered.push((sent.position, sent.text.clone()));
        }
    }
    ordered.sort_by_key(|(pos, _)| *pos);
    let kept_positions: Vec<u32> = ordered.iter().map(|(pos, _)| *pos as u32).collect();

    let selected_tokens = estimate_tokens(&result_text);
    let kept_score_mass: f64 =
        scored.iter().filter(|s| selected_positions.contains(&s.position)).map(|s| s.mass.max(0.0) as f64).sum();

    SelectionResult {
        text: result_text,
        original_tokens,
        selected_tokens,
        total_sentences: n_docs,
        kept_sentences: selected_positions.len() as u32,
        dropped,
        kept_positions,
        kept_score_mass,
        total_score_mass,
    }
}

/// Rebuild a selection from kept sentence positions (as recorded in [`SelectionResult::kept_positions`]), without
/// a query or budget: the sentences of `text` at those positions, in their original order, joined as
/// [`select_relevant`] joins them. For the positions `select_relevant(text, q, b)` kept, the text and token counts
/// equal its result (only `dropped` differs: here in text order, there in score order).
///
/// Only the item's own sentences can be chosen: positions that name no sentence are ignored, and repeated or
/// unordered positions count once. Work is linear in the text plus `n log n` in the positions.
pub fn select_positions(text: &str, positions: &[u32]) -> SelectionResult {
    let original_tokens = estimate_tokens(text);
    let raw_sentences = split_sentences(text);
    let n_docs = raw_sentences.len() as u32;
    let mut want: Vec<u32> = positions.to_vec();
    want.sort_unstable();
    want.dedup();
    let mut kept: Vec<&str> = Vec::new();
    let mut kept_positions: Vec<u32> = Vec::new();
    let mut dropped = Vec::new();
    for (sent, pos, is_heading) in &raw_sentences {
        let Ok(p) = u32::try_from(*pos) else {
            continue;
        };
        if want.binary_search(&p).is_ok() {
            kept.push(sent.as_str());
            kept_positions.push(p);
        } else if !*is_heading {
            dropped.push(sent.clone());
        }
    }
    let set: std::collections::HashSet<usize> = kept_positions.iter().map(|&p| p as usize).collect();
    let lines_mode = raw_sentences.len() == text.lines().filter(|l| !l.trim().is_empty()).count();
    let result_text = if kept.is_empty() { String::new() } else { render(text, &raw_sentences, &set, lines_mode, None) };
    let selected_tokens = estimate_tokens(&result_text);
    SelectionResult {
        text: result_text,
        original_tokens,
        selected_tokens,
        total_sentences: n_docs,
        kept_sentences: kept_positions.len() as u32,
        dropped,
        kept_positions,
        kept_score_mass: 0.0,
        total_score_mass: 0.0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn same_selection(a: &SelectionResult, b: &SelectionResult) {
        assert_eq!(a.text, b.text);
        assert_eq!(a.original_tokens, b.original_tokens);
        assert_eq!(a.selected_tokens, b.selected_tokens);
        assert_eq!(a.total_sentences, b.total_sentences);
        assert_eq!(a.kept_sentences, b.kept_sentences);
        assert_eq!(a.kept_positions, b.kept_positions);
    }

    fn oversized() -> String {
        let mut lines = vec!["# Build report".to_string(), "Summary:".to_string()];
        for i in 0..400 {
            lines.push(format!("Step {i} compiled module m{i} in {} ms. The cache was warm.", i * 3));
            if i % 50 == 0 {
                lines.push(String::new());
                lines.push(format!("## Section {i}"));
                lines.push(format!("Error E{i}: the linker failed on target t{i}! Retry later? Yes."));
            }
        }
        lines.join("
")
    }

    #[test]
    fn select_positions_replays_select_relevant() {
        let text = oversized();
        for (q, budget) in [("linker error target", 600), ("cache warm module", 300), ("section", 900), ("", 200)] {
            let sel = select_relevant(&text, q, budget);
            assert!(sel.kept_positions.windows(2).all(|w| w[0] < w[1]), "strictly increasing");
            assert_eq!(sel.kept_positions.len() as u32, sel.kept_sentences);
            same_selection(&select_positions(&text, &sel.kept_positions), &sel);
        }
    }

    #[test]
    fn select_positions_only_chooses_own_sentences() {
        let text = "First fact here. Second fact here.
Third fact here.";
        let r = select_positions(text, &[2, 0, 0, 99, u32::MAX]);
        // the dropped sentence leaves the omission marker in its place (marker follow-up, revision 10)
        assert_eq!(r.text, "First fact here.
[AQ: omitted 1 of 3 sentences (sentences 2-2); cut by relevance: 1 sentence]
Third fact here.");
        assert_eq!(r.kept_positions, vec![0, 2]);
        assert_eq!(r.kept_sentences, 2);
        assert_eq!(r.dropped, vec!["Second fact here.".to_string()]);
        assert_eq!(select_positions(text, &[]).text, "");
        assert_eq!(select_positions("", &[0]).text, "");
    }

    fn grep_output() -> String {
        (0..300)
            .map(|i| format!("src/mod{i}/handler.rs:{}: handler for replica{i} retried the request and the retry policy gave up", i + 10))
            .collect::<Vec<_>>()
            .join("
")
    }

    #[test]
    fn lines_are_the_units_when_a_text_has_no_sentence_boundaries() {
        let text = grep_output();
        let budget = 800;
        assert!(estimate_tokens(&text) > budget * 3);
        let sel = select_relevant(&text, "replica42", budget);
        assert!(!sel.text.trim().is_empty());
        assert!(sel.selected_tokens <= budget, "{} > {budget}", sel.selected_tokens);
        assert!(sel.selected_tokens < sel.original_tokens);
        assert!(sel.text.contains("replica42 retried"), "the line naming the query term is kept");
        assert!(sel.total_sentences > 100);
        // kept lines are whole lines, in their original order
        let kept: Vec<usize> = sel.text.lines().filter(|l| !l.starts_with(MARKER_PREFIX))
            .map(|l| text.lines().position(|t| t == l).unwrap()).collect();
        assert!(kept.windows(2).all(|w| w[0] < w[1]));
        // and the replay from positions gives the same text
        same_selection(&select_positions(&text, &sel.kept_positions), &sel);
    }

    #[test]
    fn text_that_already_has_sentences_is_split_as_before() {
        let text = oversized();
        let before = split_sentences(&text);
        assert!(before.len() > 100, "sentence mode unchanged for prose");
        let two_lines = "alpha beta gamma delta
epsilon zeta eta theta";
        assert_eq!(split_sentences(two_lines).len(), 2);
        assert_eq!(split_sentences("one line without a stop").len(), 1);
    }

    #[test]
    fn under_budget_text_is_returned_byte_for_byte() {
        let text = "src/a.rs:1: one
src/b.rs:2: two
";
        assert_eq!(select_relevant(text, "one", 1000).text, text);
    }

    #[test]
    fn retention_is_the_kept_share_of_score_mass() {
        let text = oversized();
        let sel = select_relevant(&text, "linker error target", 600);
        assert!(sel.total_score_mass > 0.0 && sel.kept_score_mass > 0.0);
        let r = sel.retention();
        assert!(r > 0.0 && r < 1.0, "{r}");
        assert!((r - sel.kept_score_mass / sel.total_score_mass).abs() < 1e-12);
        // a replay has no scores: the count share is used
        let rep = select_positions(&text, &sel.kept_positions);
        assert!((rep.retention() - sel.kept_sentences as f64 / sel.total_sentences as f64).abs() < 1e-12);
        // text returned as is keeps everything
        assert_eq!(select_relevant("Hello world.", "hello", 1000).retention(), 1.0);
    }

    #[test]
    fn small_text_keeps_no_positions() {
        assert!(select_relevant("Hello world.", "hello", 1000).kept_positions.is_empty());
    }

    #[test]
    fn small_text_returned_as_is() {
        let result = select_relevant("Hello world.", "hello", 1000);
        assert_eq!(result.text, "Hello world.");
        assert_eq!(result.original_tokens, result.selected_tokens);
    }

    #[test]
    fn selects_relevant_sentences() {
        let text = "\
India beat West Indies by 8 wickets in the first ODI.
Virat Kohli scored 139 not out.
The match was played at Wankhede Stadium in Mumbai.
Cricket was first played in India in 1721.
The history of Indian cricket goes back to the British era.
The BCCI was founded in 1928.
India chased down 296 in just 45 overs.
Weather in Mumbai was sunny with 30 degrees celsius.
The stadium has a capacity of 33,000 spectators.
Shubman Gill also scored a century.";

        let result = select_relevant(text, "What was the score in the India cricket match?", 50);

        // Should keep the most relevant sentences (match result, scores)
        assert!(result.text.contains("India beat West Indies") || result.text.contains("296"),
            "should keep match result or score: {}", result.text);

        // Should drop clearly irrelevant content
        assert!(!result.text.contains("Weather"), "should drop weather: {}", result.text);
        assert!(!result.text.contains("capacity"), "should drop stadium capacity: {}", result.text);

        // Should save tokens
        assert!(
            result.selected_tokens < result.original_tokens,
            "should save tokens: {} < {}",
            result.selected_tokens, result.original_tokens
        );
        println!("Savings: {} -> {} ({:.0}%)",
            result.original_tokens, result.selected_tokens,
            (1.0 - result.selected_tokens as f32 / result.original_tokens as f32) * 100.0
        );
    }

    #[test]
    fn preserves_original_order() {
        let text = "Third sentence about cricket score.\nFirst sentence about weather.\nSecond sentence about cricket match.";
        let result = select_relevant(text, "cricket score", 50);

        if result.text.contains("Third") && result.text.contains("Second") {
            let pos_third = result.text.find("Third").unwrap();
            let pos_second = result.text.find("Second").unwrap();
            assert!(pos_third < pos_second, "should preserve original order");
        }
    }

    #[test]
    fn handles_headings() {
        let text = "\
# Match Summary
India won by 8 wickets.
Kohli scored 139.

# Stadium History
The stadium was built in 1975.
It has hosted many matches.";

        let result = select_relevant(text, "Who won the match?", 60);
        assert!(result.text.contains("India won"), "should keep match result");
        assert!(result.text.contains("Match Summary"), "should keep relevant heading");
    }

    #[test]
    fn numbers_get_bonus() {
        let text = "\
This is a general statement about cricket.
India scored 296 runs in 45 overs at a rate of 6.58.
The sport is popular worldwide.
Many people enjoy watching cricket.";

        let result = select_relevant(text, "cricket", 48); // the omission marker counts against the budget (round 3)
        // The sentence with numbers should be prioritized
        assert!(result.text.contains("296"), "sentences with numbers should be prioritized");
    }

    #[test]
    fn large_text_significant_savings() {
        // Simulate a large web page with mostly irrelevant content
        let mut lines = Vec::new();
        lines.push("Breaking: India wins cricket match against West Indies.".to_string());
        lines.push("Virat Kohli scored 139 runs.".to_string());
        // Add 50 irrelevant lines
        for i in 0..50 {
            lines.push(format!("This is irrelevant paragraph {} about random topics that have nothing to do with the query.", i));
        }
        lines.push("The final score was 300 for 2.".to_string());

        let text = lines.join("\n");
        let result = select_relevant(&text, "India cricket match score", 200);

        // Should achieve significant savings
        let savings_pct = (1.0 - result.selected_tokens as f32 / result.original_tokens as f32) * 100.0;
        assert!(
            savings_pct > 50.0,
            "should save >50% on large text with mostly irrelevant content, got {:.0}%",
            savings_pct
        );
        // Should keep the key facts
        assert!(result.text.contains("India wins"), "should keep match result");
        assert!(result.text.contains("139"), "should keep Kohli score");
    }
}
