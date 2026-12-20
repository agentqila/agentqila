//! Rule-based prompt scorers. Each returns a 0–100 score and findings that
//! say what to change. Cheap enough to run for every new prompt version.

use std::collections::HashMap;
use std::sync::LazyLock;

use cc_hir::estimate_tokens;
use cc_middleend::DictCompressor;
use regex::Regex;
use serde::Serialize;

/// One actionable observation about a prompt.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Finding {
    /// info | warn | bad
    pub severity: String,
    /// Machine-readable category (churn, volatile, size, duplicate, ...).
    pub kind: String,
    /// Human-readable description.
    pub message: String,
    /// Offending text, when there is one.
    pub quote: Option<String>,
    /// Suggested change.
    pub fix: String,
}

/// Score for one scoring dimension plus the findings behind it.
#[derive(Debug, Clone, Serialize)]
pub struct DimensionScore {
    /// Dimension name.
    pub dimension: String,
    /// None when the dimension could not be computed.
    pub score: Option<u8>,
    /// Findings that explain the score.
    pub findings: Vec<Finding>,
}

const MIN_DUP_CHARS: usize = 60;

static VOLATILE: LazyLock<Vec<Regex>> = LazyLock::new(|| {
    [
        r"\b\d{4}-\d{2}-\d{2}\b",                                              // dates
        r"\b\d{2}:\d{2}:\d{2}\b",                                              // times
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",   // UUIDs
        r"(?m)^\s*(Recent commits:|Status:|Current branch:)",                  // git status blocks
    ]
    .iter()
    .map(|r| Regex::new(r).unwrap())
    .collect()
});

static DICT: LazyLock<DictCompressor> = LazyLock::new(DictCompressor::english);

fn finding(severity: &str, kind: &str, message: String, quote: Option<String>, fix: &str) -> Finding {
    Finding { severity: severity.into(), kind: kind.into(), message, quote, fix: fix.into() }
}

fn clamp(score: i32) -> Option<u8> {
    Some(score.clamp(0, 100) as u8)
}

/// Distinct matches of content that changes over time (first 5).
pub fn volatile_items(text: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for re in VOLATILE.iter() {
        for m in re.find_iter(text) {
            let s = m.as_str().trim().to_string();
            if !out.contains(&s) {
                out.push(s);
            }
        }
    }
    out.truncate(5);
    out
}

/// Cost and cache-friendliness of a prompt of the given kind.
pub fn cost_cache(kind: &str, text: &str, context_window: u32, churn: u32) -> DimensionScore {
    let tokens = estimate_tokens(text);
    let share = tokens as f64 / context_window.max(1) as f64;
    let mut score: i32 = 100;
    let mut findings = Vec::new();
    if share > 0.10 {
        score -= (((share - 0.10) * 200.0).round() as i32).min(30);
        findings.push(finding("warn", "size", format!("Uses {:.0}% of the context window on every turn", share * 100.0), None,
            "Move rarely needed sections into files the agent reads on demand."));
    }
    if kind == "user" {
        if tokens > 2000 {
            score -= (((tokens - 2000) / 200) as i32).min(30);
            findings.push(finding("info", "size", format!("Long request ({tokens} tokens)"), None,
                "Attach large material as files the agent can read instead of pasting it."));
        }
    } else {
        if churn > 0 {
            score -= (churn as i32 * 10).min(40);
            findings.push(finding("bad", "churn", format!("Changed {churn} time(s) within one conversation; each change re-caches the whole conversation"), None,
                "Keep this prompt fixed during a session; make edits between sessions."));
        }
        let vol = volatile_items(text);
        if !vol.is_empty() {
            score -= (vol.len() as i32 * 5).min(30);
            findings.push(finding("warn", "volatile", format!("Contains content that changes over time: {}", vol.join(", ")), vol.first().cloned(),
                "Move dates, git status and IDs out of the cached prompt, or to the end of the request."));
        }
    }
    DimensionScore { dimension: "cost_cache".into(), score: clamp(score), findings }
}

fn units(text: &str) -> Vec<&str> {
    text.split("\n\n").map(str::trim).filter(|p| p.chars().count() >= MIN_DUP_CHARS).collect()
}

/// (unit, occurrences) for paragraphs that appear more than once; falls back to lines.
fn duplicates(text: &str) -> Vec<(String, usize)> {
    let mut found = repeated(units(text));
    if found.is_empty() {
        found = repeated(text.lines().map(str::trim).filter(|l| l.chars().count() >= MIN_DUP_CHARS).collect());
    }
    found
}

fn repeated(items: Vec<&str>) -> Vec<(String, usize)> {
    let mut counts: HashMap<&str, usize> = HashMap::new();
    let mut order = Vec::new();
    for i in items {
        let c = counts.entry(i).or_insert(0);
        if *c == 0 {
            order.push(i);
        }
        *c += 1;
    }
    order.into_iter().filter(|i| counts[i] > 1).map(|i| (i.to_string(), counts[i])).collect()
}

/// Findings for passages that appear more than once.
pub fn duplicate_findings(text: &str) -> Vec<Finding> {
    duplicates(text)
        .into_iter()
        .map(|(unit, n)| finding("warn", "duplicate", format!("The same passage appears {n} times"), Some(unit),
            "Keep one copy of this passage."))
        .collect()
}

/// How much of the prompt could be removed without losing information.
pub fn compressibility(text: &str, other: &str, other_kind: &str) -> DimensionScore {
    let total = estimate_tokens(text).max(1);
    let mut findings = Vec::new();

    let dups = duplicates(text);
    let dup_tokens: u32 = dups.iter().map(|(u, n)| estimate_tokens(u) * (*n as u32 - 1)).sum();
    if dup_tokens > 0 {
        findings.push(finding("warn", "duplicate", format!("{} repeated passage(s), {dup_tokens} tokens", dups.len()),
            dups.first().map(|d| d.0.clone()), "Remove the repeated copies."));
    }

    let other_units = units(other);
    let cross: Vec<&str> = units(text).into_iter().filter(|u| other_units.contains(u)).collect();
    let cross_tokens: u32 = cross.iter().map(|u| estimate_tokens(u)).sum();
    if cross_tokens > 0 {
        findings.push(finding("warn", "cross_copy", format!("{cross_tokens} tokens also appear in the {other_kind} prompt"),
            cross.first().map(|s| s.to_string()), "Keep this text in only one of the two prompts."));
    }

    let dict_tokens = total.saturating_sub(estimate_tokens(&DICT.compress(text)));
    if dict_tokens > 0 {
        findings.push(finding("info", "verbose", format!("{dict_tokens} tokens of verbose phrasing could be shortened"), None,
            "Tighten wording, e.g. \"in order to\" -> \"to\"."));
    }

    let removable = (dup_tokens + cross_tokens + dict_tokens).min(total);
    let score = 100 - (removable as f64 * 100.0 / total as f64).round() as i32;
    DimensionScore { dimension: "compressibility".into(), score: clamp(score), findings }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn small_stable_system_prompt_scores_100() {
        let d = cost_cache("system", "You are a helpful assistant.", 1_000_000, 0);
        assert_eq!(d.dimension, "cost_cache");
        assert_eq!(d.score, Some(100));
        assert!(d.findings.is_empty());
    }

    #[test]
    fn churn_and_volatile_content_are_penalised_for_cached_prompts() {
        let text = "Today is 2026-10-09. Run 3f2b8a10-1111-4222-8333-444455556666.";
        let d = cost_cache("domain", text, 1_000_000, 2);
        assert_eq!(d.score, Some(100 - 20 - 10));
        assert!(d.findings.iter().any(|f| f.kind == "churn"));
        assert!(d.findings.iter().any(|f| f.kind == "volatile" && f.quote.is_some()));
    }

    #[test]
    fn user_prompts_are_not_penalised_for_volatile_content_or_churn() {
        let d = cost_cache("user", "deploy on 2026-10-09", 1_000_000, 5);
        assert_eq!(d.score, Some(100));
    }

    #[test]
    fn large_context_share_is_penalised() {
        let text = "word ".repeat(40_000); // ~40K tokens, 20% of 200K
        let d = cost_cache("system", &text, 200_000, 0);
        assert!(d.score.unwrap() <= 80);
        assert!(d.findings.iter().any(|f| f.kind == "size"));
    }

    #[test]
    fn duplicate_paragraphs_are_found() {
        let para = "Always run the full test suite before committing any change to the repository.";
        let text = format!("{para}\n\nOther rule here that is long enough to count as a paragraph.\n\n{para}");
        let f = duplicate_findings(&text);
        assert_eq!(f.len(), 1);
        assert_eq!(f[0].kind, "duplicate");
        assert_eq!(f[0].quote.as_deref(), Some(para));
    }

    #[test]
    fn short_repeats_are_ignored() {
        assert!(duplicate_findings("ok\n\nok\n\nok").is_empty());
    }

    #[test]
    fn compressibility_counts_duplicates_and_cross_prompt_copies() {
        let para = "Never commit secrets, API keys or credentials to the repository under any circumstances.";
        let text = format!("{para}\n\n{para}\n\nUnique closing paragraph that only appears in this prompt once.");
        let d = compressibility(&text, para, "system");
        assert_eq!(d.dimension, "compressibility");
        assert!(d.score.unwrap() < 100);
        assert!(d.findings.iter().any(|f| f.kind == "duplicate"));
        assert!(d.findings.iter().any(|f| f.kind == "cross_copy"));
    }

    #[test]
    fn dense_text_is_not_compressible() {
        let d = compressibility("Use tabs. Run tests.", "", "");
        assert_eq!(d.score, Some(100));
    }
}
