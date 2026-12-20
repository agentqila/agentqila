//! Discourse structure analysis — identify nucleus vs elaboration.
//!
//! Uses discourse connectors to classify sentences as:
//! - Nucleus: core claims, decisions, facts (always keep)
//! - Elaboration: examples, explanations, background (compress first)
//! - Evidence: supporting data, references (keep if space allows)
//!
//! No ML — uses connector words and sentence position heuristics.
//! Best for: documents, articles, emails, mixed prose+facts.

use regex::Regex;
use std::sync::LazyLock;

/// Role of a text segment in the discourse.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DiscourseRole {
    /// Core claim, decision, or essential fact. Always keep.
    Nucleus,
    /// Example, explanation, or restatement. Compress first.
    Elaboration,
    /// Supporting data, statistics, references. Keep if space.
    Evidence,
    /// Background context. Compress aggressively.
    Background,
    /// Meta-text (greetings, transitions, filler). Remove.
    Meta,
}

impl DiscourseRole {
    /// Priority weight for budget allocation (higher = more important).
    pub fn priority(&self) -> f32 {
        match self {
            Self::Nucleus => 1.0,
            Self::Evidence => 0.8,
            Self::Elaboration => 0.5,
            Self::Background => 0.3,
            Self::Meta => 0.0,
        }
    }
}

/// A segment of text with its discourse role.
#[derive(Debug, Clone)]
pub struct DiscourseSegment {
    /// The text content.
    pub text: String,
    /// Its role in the discourse.
    pub role: DiscourseRole,
    /// Confidence in the role classification (0.0–1.0).
    pub confidence: f32,
}

// ── Discourse connector patterns ─────────────────────────────────

static ELABORATION_STARTERS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(for example|for instance|such as|specifically|in particular|that is|i\.e\.|e\.g\.|namely|to illustrate|in other words|more specifically)").unwrap()
});

static EVIDENCE_STARTERS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(because|since|as a result|therefore|consequently|due to|according to|research shows|data shows|evidence suggests|studies show|the data indicates|statistics show)").unwrap()
});

static BACKGROUND_STARTERS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(historically|previously|in the past|traditionally|it was|originally|before|back in|at that time|initially)").unwrap()
});

static META_PATTERNS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(hi\b|hello\b|dear\b|regards\b|sincerely\b|best regards|thanks\b|thank you|hope this|please find|attached\b|let me know|feel free|as mentioned|as discussed|as noted|moving on|in summary|to summarize|in conclusion|overall\b)").unwrap()
});

static CONTRAST_MARKERS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(however|but|although|despite|nevertheless|on the other hand|in contrast|whereas|while|yet|instead|rather)\b").unwrap()
});

/// Analyze discourse structure of text.
///
/// Splits text into segments and classifies each as nucleus, elaboration,
/// evidence, background, or meta. Uses connector words and sentence
/// position heuristics.
pub fn analyze_discourse(text: &str) -> Vec<DiscourseSegment> {
    let sentences = split_into_segments(text);
    let mut segments = Vec::new();

    for (i, sentence) in sentences.iter().enumerate() {
        let trimmed = sentence.trim();
        if trimmed.is_empty() {
            continue;
        }

        let (role, confidence) = classify_segment(trimmed, i, sentences.len());
        segments.push(DiscourseSegment {
            text: trimmed.to_string(),
            role,
            confidence,
        });
    }

    segments
}

/// Compress text by keeping only nucleus and evidence segments.
///
/// Returns compressed text with elaboration/background/meta removed.
pub fn discourse_compress(text: &str, keep_elaboration: bool) -> String {
    let segments = analyze_discourse(text);
    if segments.is_empty() {
        return String::new();
    }

    let kept: Vec<&str> = segments.iter()
        .filter(|s| match s.role {
            DiscourseRole::Nucleus => true,
            DiscourseRole::Evidence => true,
            DiscourseRole::Elaboration => keep_elaboration,
            DiscourseRole::Background => false,
            DiscourseRole::Meta => false,
        })
        .map(|s| s.text.as_str())
        .collect();

    kept.join(" ")
}

/// Classify a segment's discourse role.
fn classify_segment(text: &str, position: usize, _total: usize) -> (DiscourseRole, f32) {
    // Meta-text (greetings, closings, filler) — highest priority check
    if META_PATTERNS.is_match(text) {
        return (DiscourseRole::Meta, 0.85);
    }

    // Connector-based classification takes precedence over position
    // Evidence (because, according to, research shows)
    if EVIDENCE_STARTERS.is_match(text) {
        return (DiscourseRole::Evidence, 0.85);
    }

    // Elaboration (for example, specifically, i.e.)
    if ELABORATION_STARTERS.is_match(text) {
        return (DiscourseRole::Elaboration, 0.85);
    }

    // Background (historically, previously, in the past)
    if BACKGROUND_STARTERS.is_match(text) {
        return (DiscourseRole::Background, 0.8);
    }

    // Position-based heuristics (only if no connector matched)
    // First sentence is often nucleus
    if position == 0 {
        return (DiscourseRole::Nucleus, 0.7);
    }

    // Sentences with contrast markers are often nucleus (making a point)
    if CONTRAST_MARKERS.is_match(text) {
        return (DiscourseRole::Nucleus, 0.75);
    }

    // Sentences with numbers/data are evidence
    let digit_ratio = text.chars().filter(|c| c.is_ascii_digit()).count() as f32 / text.len().max(1) as f32;
    if digit_ratio > 0.05 {
        return (DiscourseRole::Evidence, 0.7);
    }

    // Short sentences tend to be nucleus (declarative statements)
    if text.split_whitespace().count() < 10 {
        return (DiscourseRole::Nucleus, 0.6);
    }

    // Long sentences tend to be elaboration
    if text.split_whitespace().count() > 30 {
        return (DiscourseRole::Elaboration, 0.55);
    }

    // Default: nucleus (keep by default — safer than removing)
    (DiscourseRole::Nucleus, 0.5)
}

fn split_into_segments(text: &str) -> Vec<&str> {
    let mut segments = Vec::new();
    let mut start = 0;

    for (i, ch) in text.char_indices() {
        if ch == '.' || ch == '!' || ch == '?' {
            let next_char = text[i + 1..].chars().next();
            if next_char == Some(' ') || next_char == Some('\n') || next_char.is_none() {
                let segment = text[start..=i].trim();
                if segment.len() > 5 {
                    segments.push(segment);
                }
                start = i + 1;
            }
        } else if ch == '\n' {
            let segment = text[start..i].trim();
            if segment.len() > 5 {
                segments.push(segment);
            }
            start = i + 1;
        }
    }

    let remaining = text[start..].trim();
    if remaining.len() > 5 {
        segments.push(remaining);
    }

    segments
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_elaboration() {
        let segments = analyze_discourse("The system is fast. For example, it processes 1M tokens per second.");
        assert!(segments.iter().any(|s| s.role == DiscourseRole::Elaboration),
            "segments: {:?}", segments);
    }

    #[test]
    fn classifies_evidence() {
        let segments = analyze_discourse("We should use Rust. Because it provides memory safety without garbage collection.");
        assert!(segments.iter().any(|s| s.role == DiscourseRole::Evidence),
            "segments: {:?}", segments);
    }

    #[test]
    fn classifies_background() {
        let segments = analyze_discourse("The new system works well. Historically, we used Python for everything.");
        assert!(segments.iter().any(|s| s.role == DiscourseRole::Background),
            "segments: {:?}", segments);
    }

    #[test]
    fn classifies_meta() {
        let segments = analyze_discourse("Hello team. The deployment is scheduled for Friday. Best regards.");
        let meta_count = segments.iter().filter(|s| s.role == DiscourseRole::Meta).count();
        assert!(meta_count >= 1, "should detect meta text: {:?}", segments);
    }

    #[test]
    fn compress_removes_elaboration() {
        let text = "The compiler uses three stages. For example, the front-end parses input. Because parsing is essential, it runs first. Historically, single-pass compilers were common.";
        let compressed = discourse_compress(text, false);
        assert!(compressed.contains("three stages"), "should keep nucleus");
        assert!(!compressed.contains("Historically"), "should remove background");
    }

    #[test]
    fn empty_text() {
        let segments = analyze_discourse("");
        assert!(segments.is_empty());
    }

    #[test]
    fn contrast_is_nucleus() {
        let segments = analyze_discourse("Python is popular. However, Rust provides better performance.");
        assert!(segments.iter().any(|s| s.role == DiscourseRole::Nucleus && s.text.contains("However")),
            "contrast should be nucleus: {:?}", segments);
    }

    #[test]
    fn first_sentence_is_nucleus() {
        let segments = analyze_discourse("The main finding is significant. More details follow in the appendix.");
        assert_eq!(segments[0].role, DiscourseRole::Nucleus);
    }
}
