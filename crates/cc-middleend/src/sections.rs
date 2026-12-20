//! Document section selection (C3 R3, Task 12).
//!
//! A long Markdown document over its budget keeps its **outline** (every heading, in order) and the sections that
//! matter most for the task; the other sections are replaced, under their heading, by
//! `[cc: section "<heading>" (n tokens) folded]`. Sections are ranked by BM25 against the task, ties broken by
//! original order, so the pass is deterministic and, with no task, keeps the document's opening sections. Under
//! budget the text is not touched. Headings inside fenced code blocks are not headings.

use crate::select::{query_terms, score_sentence};
use cc_hir::estimate_tokens;
use std::collections::HashMap;

/// A section is folded only when its marker is smaller than its body by at least this many tokens.
const MIN_GAIN_TOKENS: u32 = 4;

/// One section of a document.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Section {
    /// The heading title without its `#` marks; `None` for the text before the first heading.
    pub title: Option<String>,
    /// Index of the heading line (`None` for the text before the first heading).
    pub heading_line: Option<usize>,
    /// First body line, and one past the last (the next heading's line or the end).
    pub body: (usize, usize),
    /// Estimated tokens of the body.
    pub tokens: u32,
}

/// The result of [`fold_sections`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SectionFold {
    /// The document with its low-ranked sections folded.
    pub text: String,
    /// Sections in the document (the unnamed lead included when it has text).
    pub sections: usize,
    /// Sections folded.
    pub folded: usize,
    /// Estimated body tokens the folded sections held.
    pub folded_tokens: u32,
}

fn heading_title(line: &str) -> Option<String> {
    let t = line.trim_end_matches('\r');
    let indent = t.len() - t.trim_start_matches(' ').len();
    if indent > 3 {
        return None;
    }
    let rest = t.trim_start_matches(' ');
    let hashes = rest.chars().take_while(|c| *c == '#').count();
    if !(1..=6).contains(&hashes) {
        return None;
    }
    let after = &rest[hashes..];
    if !after.starts_with(' ') && !after.starts_with('\t') {
        return None;
    }
    let title = after.trim().trim_end_matches('#').trim();
    (!title.is_empty()).then(|| title.to_string())
}

/// The lines of `text` (split on `\n`), and the sections found in them.
fn parse(text: &str) -> (Vec<&str>, Vec<Section>) {
    let lines: Vec<&str> = text.split('\n').collect();
    let mut heads: Vec<(usize, String)> = Vec::new();
    let mut fence: Option<char> = None;
    for (i, l) in lines.iter().enumerate() {
        let t = l.trim_start();
        let marker = if t.starts_with("```") {
            Some('`')
        } else if t.starts_with("~~~") {
            Some('~')
        } else {
            None
        };
        if let Some(m) = marker {
            fence = match fence {
                None => Some(m),
                Some(open) if open == m => None,
                other => other,
            };
            continue;
        }
        if fence.is_none() {
            if let Some(title) = heading_title(l) {
                heads.push((i, title));
            }
        }
    }
    let mut sections = Vec::new();
    let tokens = |a: usize, b: usize| estimate_tokens(&lines[a..b].join("\n"));
    let first = heads.first().map_or(lines.len(), |h| h.0);
    if lines[..first].iter().any(|l| !l.trim().is_empty()) {
        sections.push(Section { title: None, heading_line: None, body: (0, first), tokens: tokens(0, first) });
    }
    for (k, (line, title)) in heads.iter().enumerate() {
        let end = heads.get(k + 1).map_or(lines.len(), |h| h.0);
        sections.push(Section {
            title: Some(title.clone()),
            heading_line: Some(*line),
            body: (line + 1, end),
            tokens: tokens(line + 1, end),
        });
    }
    (lines, sections)
}

/// Every heading line of `text`, in order (the outline that [`fold_sections`] always keeps).
pub fn outline(text: &str) -> Vec<String> {
    let (lines, sections) = parse(text);
    sections.iter().filter_map(|s| s.heading_line).map(|i| lines[i].trim_end_matches('\r').to_string()).collect()
}

fn marker(title: Option<&str>, tokens: u32) -> String {
    let name = title.unwrap_or("(opening)").replace('"', "'");
    format!("[cc: section \"{name}\" ({tokens} tokens) folded]")
}

/// Folds the low-ranked sections of an over-budget document. `None` when the document fits `budget_tokens`, has no
/// heading, or nothing is worth folding (a section is folded only when its marker is clearly smaller).
///
/// The outline and the markers are paid for first; the remaining budget goes to the sections in order of their BM25
/// score against `task` (ties: original order), skipping a section that does not fit and trying the next one.
pub fn fold_sections(text: &str, task: Option<&str>, budget_tokens: u32) -> Option<SectionFold> {
    let total = estimate_tokens(text);
    if total <= budget_tokens {
        return None;
    }
    let (lines, sections) = parse(text);
    if !sections.iter().any(|s| s.heading_line.is_some()) {
        return None;
    }
    let markers: Vec<String> = sections.iter().map(|s| marker(s.title.as_deref(), s.tokens)).collect();
    let marker_tokens: Vec<u32> = markers.iter().map(|m| estimate_tokens(m)).collect();
    let foldable: Vec<bool> = sections
        .iter()
        .zip(&marker_tokens)
        .map(|(s, m)| s.body.0 < s.body.1 && s.tokens >= m + MIN_GAIN_TOKENS)
        .collect();

    // Rank every foldable section by BM25 over (heading + body).
    let terms = query_terms(task.unwrap_or(""));
    let texts: Vec<String> = sections
        .iter()
        .map(|s| {
            let head = s.heading_line.map(|i| lines[i]).unwrap_or("");
            format!("{head}\n{}", lines[s.body.0..s.body.1].join("\n"))
        })
        .collect();
    let words = |t: &str| -> Vec<String> {
        t.split_whitespace()
            .map(|w| w.to_lowercase().trim_matches(|c: char| !c.is_alphanumeric()).to_string())
            .filter(|w| !w.is_empty())
            .collect()
    };
    let mut df: HashMap<String, u32> = HashMap::new();
    let mut total_words = 0usize;
    for t in &texts {
        let w = words(t);
        total_words += w.len();
        let mut seen = w;
        seen.sort_unstable();
        seen.dedup();
        for term in seen {
            *df.entry(term).or_insert(0) += 1;
        }
    }
    let n = sections.len() as u32;
    let avg_dl = (total_words as f32 / n.max(1) as f32).max(1.0);
    let scores: Vec<f32> = sections
        .iter()
        .zip(&texts)
        .map(|(s, t)| {
            let mut score = score_sentence(t, &terms, &df, n, avg_dl);
            if let Some(title) = &s.title {
                let low = title.to_lowercase();
                if terms.iter().any(|q| low.contains(q.as_str())) {
                    score += 1.0;
                }
            }
            score
        })
        .collect();

    // Everything foldable starts folded; the budget left after the outline, the markers and the sections that
    // cannot be folded is spent on bringing sections back, best first.
    let mut kept = vec![true; sections.len()];
    let mut used: u32 = 0;
    for (i, s) in sections.iter().enumerate() {
        used += s.heading_line.map_or(0, |h| estimate_tokens(lines[h]));
        if foldable[i] {
            kept[i] = false;
            used += marker_tokens[i];
        } else {
            used += s.tokens;
        }
    }
    let mut order: Vec<usize> = (0..sections.len()).filter(|i| foldable[*i]).collect();
    order.sort_by(|a, b| scores[*b].partial_cmp(&scores[*a]).unwrap_or(std::cmp::Ordering::Equal).then(a.cmp(b)));
    for i in order {
        let extra = sections[i].tokens.saturating_sub(marker_tokens[i]);
        if used + extra <= budget_tokens {
            kept[i] = true;
            used += extra;
        }
    }
    let folded = kept.iter().filter(|k| !**k).count();
    if folded == 0 {
        return None;
    }

    let trailing_newline = lines.last() == Some(&"");
    let end = if trailing_newline { lines.len() - 1 } else { lines.len() };
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let mut at = 0usize; // next source line to copy
    for (i, s) in sections.iter().enumerate() {
        let (b0, b1) = s.body;
        // Lines before this section's body (its heading, or the gap before it) stay.
        out.extend(lines[at..b0.min(end)].iter().map(|l| (*l).to_string()));
        if kept[i] {
            out.extend(lines[b0.min(end)..b1.min(end)].iter().map(|l| (*l).to_string()));
        } else {
            out.push(markers[i].clone());
            // Keep the blank line that separated this section from the next heading.
            if b1 > b0 && b1 <= end && lines[b1 - 1].trim().is_empty() {
                out.push(String::new());
            }
        }
        at = b1.min(end);
    }
    out.extend(lines[at..end].iter().map(|l| (*l).to_string()));
    let mut folded_text = out.join("\n");
    if trailing_newline {
        folded_text.push('\n');
    }
    (estimate_tokens(&folded_text) < total).then(|| SectionFold {
        text: folded_text,
        sections: sections.len(),
        folded,
        folded_tokens: sections.iter().zip(&kept).filter(|(_, k)| !**k).map(|(s, _)| s.tokens).sum(),
    })
}
