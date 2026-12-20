//! Repetition collapse pass — detects and collapses repeated lines/patterns in any content.

use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::OptLevel;

use crate::pass::Pass;

/// Generic repetition detection pass. Finds consecutive identical or
/// near-identical lines and collapses them into a summary with counts.
pub struct RepetitionCollapsePass;

impl Pass for RepetitionCollapsePass {
    fn name(&self) -> &str {
        "repetition_collapse"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let content = match graph.get_node(id) {
                Some(n) => n.content.clone(),
                None => continue,
            };
            if let Some(collapsed) = collapse_repetitions(&content) {
                let new_tokens = estimate_tokens(&collapsed);
                let node = graph.get_node_mut(id).unwrap();
                if new_tokens < node.token_count {
                    node.content = collapsed;
                    node.token_count = new_tokens;
                }
            }
        }
    }
}

/// Character-level similarity ratio between two strings (0.0 to 1.0).
fn similarity(a: &str, b: &str) -> f64 {
    if a == b {
        return 1.0;
    }
    let a_len = a.len();
    let b_len = b.len();
    if a_len == 0 || b_len == 0 {
        return 0.0;
    }
    // Quick length check — if lengths differ by more than 50%, not similar.
    let ratio = a_len.min(b_len) as f64 / a_len.max(b_len) as f64;
    if ratio < 0.5 {
        return ratio;
    }
    // Count matching characters (order-sensitive, simple approach).
    let matching = a
        .chars()
        .zip(b.chars())
        .filter(|(ca, cb)| ca == cb)
        .count();
    (2.0 * matching as f64) / (a_len + b_len) as f64
}

/// Collapse repetitions within content.
///
/// 1. Split content into lines.
/// 2. Find consecutive identical or near-identical lines (>80% overlap).
/// 3. Replace groups of 3+ similar lines with:
///    `first_line\n[... N similar lines]\nlast_line`
/// 4. Also detect repeated phrases: if a phrase (5+ words) appears 3+ times, note it.
fn collapse_repetitions(content: &str) -> Option<String> {
    let lines: Vec<&str> = content.lines().collect();
    if lines.len() < 4 {
        return None;
    }

    let mut output: Vec<String> = Vec::new();
    let mut i = 0;

    while i < lines.len() {
        let current = lines[i].trim();
        if current.is_empty() {
            output.push(String::new());
            i += 1;
            continue;
        }

        // Find consecutive similar lines
        let mut j = i + 1;
        while j < lines.len() {
            let next = lines[j].trim();
            if next.is_empty() {
                break;
            }
            if similarity(current, next) < 0.8 {
                break;
            }
            j += 1;
        }

        let group_size = j - i;
        if group_size >= 3 {
            // Collapse: keep first, summary, last
            output.push(lines[i].to_string());
            if group_size > 2 {
                output.push(format!("[... {} similar lines]", group_size - 2));
            }
            output.push(lines[j - 1].to_string());
        } else {
            // Keep all lines in small groups
            for line in &lines[i..j] {
                output.push(line.to_string());
            }
        }
        i = j;
    }

    // Also detect repeated phrases across non-consecutive lines
    let phrase_note = detect_repeated_phrases(&lines);

    let mut result = output.join("\n");
    if let Some(note) = phrase_note {
        result.push('\n');
        result.push_str(&note);
    }

    if result.len() < content.len() {
        Some(result)
    } else {
        None
    }
}

/// Detect phrases (5+ words) that appear 3+ times across all lines.
fn detect_repeated_phrases(lines: &[&str]) -> Option<String> {
    use std::collections::HashMap;

    let mut phrase_counts: HashMap<String, u32> = HashMap::new();

    for line in lines {
        let words: Vec<&str> = line.split_whitespace().collect();
        if words.len() < 5 {
            continue;
        }
        // Extract 5-word windows
        for window in words.windows(5) {
            let phrase = window.join(" ");
            *phrase_counts.entry(phrase).or_insert(0) += 1;
        }
    }

    let mut repeated: Vec<(String, u32)> = phrase_counts
        .into_iter()
        .filter(|(_, count)| *count >= 3)
        .collect();
    // Ties by phrase: HashMap order differs per process, and the output must not.
    repeated.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));

    if repeated.is_empty() {
        return None;
    }

    // Report top 3 repeated phrases
    let notes: Vec<String> = repeated
        .iter()
        .take(3)
        .map(|(phrase, count)| format!("[repeated phrase x{}: \"{}\"]", count, phrase))
        .collect();

    Some(notes.join("\n"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    use cc_types::Classification;

    fn make_node(content: &str) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn repeated_phrase_notes_are_the_same_on_every_run() {
        // Many phrases tie at the same count; HashMap order changes per map, the notes must not.
        let lines: Vec<String> = (0..4)
            .flat_map(|_| (0..6).map(|k| format!("alpha{k} beta{k} gamma{k} delta{k} epsilon{k} zeta{k}")))
            .collect();
        let refs: Vec<&str> = lines.iter().map(String::as_str).collect();
        let first = detect_repeated_phrases(&refs);
        for _ in 0..20 {
            assert_eq!(detect_repeated_phrases(&refs), first);
        }
    }

    #[test]
    fn collapses_consecutive_identical_lines() {
        let input = "header line\n\
                     repeated line here\n\
                     repeated line here\n\
                     repeated line here\n\
                     repeated line here\n\
                     repeated line here\n\
                     footer line\n";
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(input));

        let pass = RepetitionCollapsePass;
        let before = graph.total_tokens();
        pass.run(&mut graph);
        let after = graph.total_tokens();

        assert!(
            after < before,
            "should reduce tokens: before={}, after={}",
            before,
            after
        );
        let content = &graph.nodes().next().unwrap().content;
        assert!(
            content.contains("similar lines"),
            "should have collapse marker: {}",
            content
        );
    }

    #[test]
    fn collapses_near_identical_lines() {
        let lines: Vec<String> = (0..10)
            .map(|i| format!("Processing item {} of the batch successfully completed", i))
            .collect();
        let input = lines.join("\n");

        let collapsed = collapse_repetitions(&input);
        assert!(collapsed.is_some(), "should collapse near-identical lines");
        let result = collapsed.unwrap();
        assert!(
            result.contains("similar lines"),
            "should have summary: {}",
            result
        );
        assert!(
            result.len() < input.len(),
            "should be shorter: {} vs {}",
            result.len(),
            input.len()
        );
    }

    #[test]
    fn preserves_diverse_content() {
        let input = "First line about topic A.\n\
                     Second line about topic B.\n\
                     Third line about topic C.\n\
                     Fourth line about topic D.\n\
                     Fifth line about topic E.\n";
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(input));

        let pass = RepetitionCollapsePass;
        let before_content = graph.nodes().next().unwrap().content.clone();
        pass.run(&mut graph);
        let after_content = &graph.nodes().next().unwrap().content;

        // Content should remain unchanged (lines are different enough)
        assert_eq!(
            &before_content, after_content,
            "diverse content should not be collapsed"
        );
    }

    #[test]
    fn no_collapse_for_short_content() {
        let input = "line one\nline two\nline three\n";
        assert!(
            collapse_repetitions(input).is_none(),
            "should not collapse very short content"
        );
    }

    #[test]
    fn similarity_identical() {
        assert!((similarity("hello world", "hello world") - 1.0).abs() < f64::EPSILON);
    }

    #[test]
    fn similarity_different() {
        assert!(similarity("hello", "completely different text") < 0.5);
    }

    #[test]
    fn detects_repeated_phrases() {
        let lines = vec![
            "the quick brown fox jumps over the lazy dog",
            "the quick brown fox jumps again today",
            "the quick brown fox jumps for the third time",
            "something else entirely different here today",
        ];
        let result = detect_repeated_phrases(&lines);
        assert!(result.is_some(), "should detect repeated phrase");
        assert!(
            result.unwrap().contains("the quick brown fox jumps"),
            "should find the repeated phrase"
        );
    }
}
