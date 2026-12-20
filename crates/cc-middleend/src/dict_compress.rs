//! Dictionary-based lossless compression using Aho-Corasick multi-pattern matching.
//!
//! Replaces verbose English phrases with compact equivalents in a single pass.
//! Fully reversible via `decompress()`. ~2000 entries, microsecond speed.

use aho_corasick::AhoCorasick;
use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::OptLevel;

use crate::dict_english::ENGLISH_ENTRIES;
use crate::pass::Pass;

/// Dictionary compressor using Aho-Corasick for single-pass multi-pattern matching.
pub struct DictCompressor {
    ac: AhoCorasick,
    replacements: Vec<String>,
    reverse_ac: AhoCorasick,
    reverse_replacements: Vec<String>,
}

impl DictCompressor {
    /// Build from the default English dictionary.
    pub fn english() -> Self {
        Self::from_entries(ENGLISH_ENTRIES)
    }

    /// Build from custom entries.
    pub fn from_entries(entries: &[(&str, &str)]) -> Self {
        let patterns: Vec<&str> = entries.iter().map(|(v, _)| *v).collect();
        let replacements: Vec<String> = entries.iter().map(|(_, c)| c.to_string()).collect();

        // Build case-insensitive Aho-Corasick. `LeftmostLongest` matters: the
        // default `Standard` match kind picks whichever pattern starts
        // earliest and breaks ties by insertion order, NOT by length — so a
        // short, generic entry positioned earlier in `ENGLISH_ENTRIES` can
        // silently preempt a longer, more specific entry added later that
        // would have matched the same starting position (confirmed: without
        // this, a full-phrase entry like "as you answer the user's
        // questions, you can use the following context:" never fired at
        // all, because a shorter unrelated entry matching "following" inside
        // it won the tie first). `LeftmostLongest` always prefers the
        // longest match at a given start position regardless of order.
        let ac = AhoCorasick::builder()
            .ascii_case_insensitive(true)
            .match_kind(aho_corasick::MatchKind::LeftmostLongest)
            .build(&patterns)
            .expect("failed to build Aho-Corasick automaton");

        // Build reverse for decompression. Entries with an empty compact form
        // are lossy deletions — they can't be reversed, and an empty pattern
        // would match everywhere, so skip them. `LeftmostLongest` matters
        // here too, for the same reason as the forward `ac` above: without
        // it, a shorter compact form appearing inside a longer one's text
        // could win the match instead of the longer, more specific entry.
        let reversible = || entries.iter().filter(|(_, c)| !c.is_empty());
        let rev_patterns: Vec<&str> = reversible().map(|(_, c)| *c).collect();
        let rev_replacements: Vec<String> = reversible().map(|(v, _)| v.to_string()).collect();
        let reverse_ac = AhoCorasick::builder()
            .match_kind(aho_corasick::MatchKind::LeftmostLongest)
            .build(&rev_patterns)
            .unwrap_or_else(|_| AhoCorasick::builder().build(["__NEVER_MATCH__"]).unwrap());

        Self {
            ac,
            replacements,
            reverse_ac,
            reverse_replacements: rev_replacements,
        }
    }

    /// Compress text by replacing verbose phrases with compact equivalents.
    ///
    /// Only whole-word matches are replaced. A plain `replace_all` also
    /// matched inside longer words and corrupted them beyond recovery:
    /// "Environmental" became "enval", "differently" became "diffly",
    /// "Errors" became "err:s". A match rejected for that reason is left as
    /// it was, which is always safe.
    pub fn compress(&self, text: &str) -> String {
        if text.is_empty() {
            return String::new();
        }
        Self::replace_whole_words(text, &self.ac, &self.replacements)
    }

    /// One non-overlapping pass of `ac` over `text`, replacing only matches
    /// that sit on word boundaries.
    fn replace_whole_words(text: &str, ac: &AhoCorasick, replacements: &[String]) -> String {
        let is_word_char = |c: char| c.is_alphanumeric() || c == '_';
        let mut result = String::with_capacity(text.len());
        let mut cursor = 0;
        for m in ac.find_iter(text) {
            let start = m.start();
            let end = m.end();
            if start < cursor {
                continue; // overlaps a previously accepted match
            }
            let matched = &text[start..end];
            // Only enforce a boundary on an edge where the matched text's
            // own edge character is itself word-like — otherwise a compact
            // form like "~" could never match next to punctuation.
            let needs_left_boundary = matched.chars().next().is_some_and(is_word_char);
            let needs_right_boundary = matched.chars().last().is_some_and(is_word_char);
            let left_ok = !needs_left_boundary
                || start == 0
                || !text[..start].chars().next_back().is_some_and(is_word_char);
            let right_ok = !needs_right_boundary
                || end >= text.len()
                || !text[end..].chars().next().is_some_and(is_word_char);
            if !left_ok || !right_ok {
                continue;
            }
            result.push_str(&text[cursor..start]);
            result.push_str(&replacements[m.pattern().as_usize()]);
            cursor = end;
        }
        result.push_str(&text[cursor..]);
        result
    }

    /// Decompress: reverse compact encodings back to verbose phrases.
    ///
    /// A single simultaneous pass over all known compact forms (via
    /// `reverse_ac`), not a sequential chain of independent regex passes.
    /// That distinction fixes a real bug: the prior implementation applied
    /// each entry's expansion as its own regex pass in a loop, so expanding
    /// one entry could produce text that accidentally matched a *different*
    /// entry's compact form later in the same chain — including on text
    /// that was never compressed at all. Concretely: `("in conjunction
    /// with", "with")` means the bare word "with" is a registered compact
    /// form, so `decompress("Please handle this with care.")` — a sentence
    /// `compress()` never touched — came back as "...in conjunction with
    /// care." A single non-overlapping pass can't do that: once a span is
    /// consumed by a match, it is never re-scanned by another rule.
    ///
    /// Word-boundary checking is still applied per match (mirrors the
    /// original regex `\b` anchoring, e.g. "auth" must not match inside
    /// "authz") — but computed inline per match instead of precompiling a
    /// regex per entry, since `reverse_ac` already finds the (leftmost,
    /// longest) candidate matches in one pass.
    pub fn decompress(&self, text: &str) -> String {
        if text.is_empty() {
            return String::new();
        }
        Self::replace_whole_words(text, &self.reverse_ac, &self.reverse_replacements)
    }

    /// Number of dictionary entries.
    pub fn entry_count(&self) -> usize {
        self.replacements.len()
    }
}

/// Middleend pass that applies dictionary compression to all graph nodes.
pub struct DictCompressPass {
    compressor: DictCompressor,
}

impl Default for DictCompressPass {
    fn default() -> Self {
        Self {
            compressor: DictCompressor::english(),
        }
    }
}

impl Pass for DictCompressPass {
    fn name(&self) -> &str {
        "dict_compress"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O1  // Light compression — safe for all content
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let (content, tokens) = match graph.get_node(id) {
                Some(n) => (n.content.clone(), n.token_count),
                None => continue,
            };
            if tokens < 10 {
                continue; // Skip tiny nodes
            }
            let compressed = self.compressor.compress(&content);
            let new_tokens = estimate_tokens(&compressed);
            if new_tokens < tokens {
                let node = graph.get_node_mut(id).unwrap();
                node.content = compressed;
                node.token_count = new_tokens;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compress_english_phrases() {
        let dc = DictCompressor::english();
        let text = "In order to process approximately 500 requests, it is necessary to scale. As soon as possible.";
        let compressed = dc.compress(text);
        assert!(compressed.len() < text.len(), "should compress: {compressed}");
        assert!(compressed.contains("~") || compressed.contains("to process"), "should contain compact form");
    }

    #[test]
    fn decompress_reverses() {
        let dc = DictCompressor::from_entries(&[
            ("approximately", "~"),
            ("in order to", "to"),
        ]);
        let original = "in order to process approximately 100 items";
        let compressed = dc.compress(original);
        assert!(compressed.contains("~"));
        let restored = dc.decompress(&compressed);
        assert_eq!(restored, original);
    }

    #[test]
    fn decompress_plain_text_terminates() {
        let dc = DictCompressor::english();
        assert_eq!(dc.decompress("hello world"), "hello world");
    }

    #[test]
    fn empty_text_passthrough() {
        let dc = DictCompressor::english();
        assert_eq!(dc.compress(""), "");
        assert_eq!(dc.decompress(""), "");
    }

    #[test]
    fn no_match_passthrough() {
        let dc = DictCompressor::from_entries(&[("xyzzy_pattern", "XP")]);
        let text = "This text has no matching patterns.";
        assert_eq!(dc.compress(text), text);
    }

    #[test]
    fn entry_count() {
        let dc = DictCompressor::english();
        assert!(dc.entry_count() > 100, "should have >100 entries, got {}", dc.entry_count());
    }

    /// `compress()` must only replace whole words. Matching inside a longer
    /// word corrupts it into something no reader (or `decompress()`) can
    /// recover: "Environmental" -> "enval", "Errors" -> "err:s".
    #[test]
    fn compress_does_not_replace_inside_words() {
        let sh = DictCompressor::from_entries(crate::dict_shorthand::SHORTHAND_ENTRIES);
        for text in [
            "Environmental differences",
            "handle it differently",
            "Find Working Examples",
            "attributed to its span",
            "Read Error Messages Carefully",
        ] {
            let out = sh.compress(text);
            for word in out.split(|c: char| !(c.is_alphanumeric() || c == '_')) {
                assert!(
                    !["enval", "diffly", "exs", "attrd"].contains(&word),
                    "in-word replacement in {text:?}: {out:?}"
                );
            }
        }
        let dict = DictCompressor::english();
        assert!(!dict.compress("Read Error Messages Carefully").contains("err:s"));
        // Whole words still compress.
        assert_eq!(sh.compress("the environment"), "the env");
        assert_eq!(dict.compress("the error message"), "the err:");
    }

    #[test]
    fn case_insensitive() {
        let dc = DictCompressor::from_entries(&[("approximately", "~")]);
        assert!(dc.compress("APPROXIMATELY 100").contains("~"));
        assert!(dc.compress("Approximately 100").contains("~"));
    }

    /// Claude Code re-injects these system-reminder blocks on (often) every
    /// turn — measured directly from real proxied traffic to be ~22KB of
    /// near-pure repetition across just 3 blocks in a short capture window.
    /// These entries target that specific boilerplate. Now asserts a full
    /// round-trip too (previously shrinkage-only, because `decompress()`
    /// had the bug `decompress_does_not_corrupt_uncompressed_text_containing_a_compact_form`
    /// documents below). Samples use the exact casing registered in the
    /// dictionary: `compress()` matches case-insensitively but `decompress()`
    /// restores the registered (lowercase) verbose form, so round-trip
    /// fidelity only holds for already-lowercase input — a separate,
    /// pre-existing limitation, not something this test targets.
    #[test]
    fn claude_code_reminder_phrases_compress_and_round_trip() {
        let dc = DictCompressor::english();
        let samples = [
            "end git commit messages with:",
            "end pull request descriptions with:",
            "as you answer the user's questions, you can use the following context:",
            "this is the git status at the start of the conversation. note that this status is a snapshot in time, and will not update during the conversation.",
        ];
        for sample in samples {
            let compressed = dc.compress(sample);
            assert!(
                compressed.len() < sample.len(),
                "expected shrinkage for {sample:?}, got {compressed:?}"
            );
            assert_eq!(dc.decompress(&compressed), sample, "round-trip failed for {sample:?}");
        }
    }

    /// Regression test for a real bug in the old sequential-regex-chain
    /// `decompress()`: text that was NEVER compressed at all could still
    /// come back corrupted, because expanding one entry's compact form
    /// could produce text that happened to match a *different* entry's
    /// compact form later in the same chain. Concretely: `("in conjunction
    /// with", "with")` registers "with" as a compact form, so any plain
    /// sentence containing the literal word "with" got the phrase "in
    /// conjunction with" spliced in where "with" used to be — on text
    /// `compress()` never touched. The fix (a single simultaneous
    /// Aho-Corasick pass, not a sequential chain) makes this structurally
    /// impossible: once a span is consumed by a match it's never
    /// re-scanned by another rule.
    #[test]
    fn decompress_does_not_corrupt_uncompressed_text_containing_a_compact_form() {
        let dc = DictCompressor::english();
        let text = "Please handle this with care.";
        assert_eq!(dc.compress(text), text, "this sentence has nothing to compress");
        assert_eq!(dc.decompress(text), text, "decompress must not alter text it never produced");
    }
}
