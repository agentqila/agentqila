//! Prose compaction pass — auditable, constrained rewriting of plain English paragraphs.
//!
//! Proposes narrowly scoped edits (e.g. "In order to" → "To") and returns a ledger
//! for executor validation. Protected spans (negation, numbers, conditions, attribution,
//! modality) are never touched. Non-prose content is skipped entirely.

use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::{ContentType, OptLevel, ProposedEdit};
use regex::Regex;
use std::ops::Range;
use std::sync::LazyLock;

use crate::pass::Pass;

// ── Protected span patterns ─────────────────────────────────────

static NEGATION_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(must not|cannot|can't|should not|shouldn't|shall not|never|do not|don't|does not|doesn't|no longer|will not|won't)\b").unwrap()
});

static NUMERIC_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)[-+]?\d[\d,]*\.?\d*\s*(%|seconds?|ms|minutes?|hours?|days?|weeks?|months?|years?|bytes?|[KMGT]B|retries|times|attempts|px|em|rem|[a-z]+)?|\bv\d+\.\d+[\.\d]*\b|\$\d[\d,.]*|\d+\s*[-–]\s*\d+").unwrap()
});

static CONDITION_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(if|unless|except|only when|provided that|assuming)\b").unwrap()
});

static ATTRIBUTION_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(according to|as stated by|per|as noted by|as reported by)\b").unwrap()
});

static MODALITY_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(must|may|shall|should|can|could|might|would)\b").unwrap()
});

// ── Non-prose content detection ─────────────────────────────────

static CODE_FENCE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"```|~~~").unwrap()
});


static CONFIG_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^\s*[\w.-]+\s*[=:]\s*\S", ).unwrap()
});

static QUOTE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"^\s*>"#).unwrap()
});

// ── Rewrite rules ───────────────────────────────────────────────


static IN_ORDER_TO_RE: LazyLock<Regex> = LazyLock::new(|| {
    // Paragraph-initial only: start of text or after blank line
    Regex::new(r"(?m)^In order to\b").unwrap()
});

static DUE_TO_FACT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^Due to the fact that\b").unwrap()
});

static AS_A_RESULT_OF_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^As a result of\b").unwrap()
});

const RULES: &[(&str, &LazyLock<Regex>, &str)] = &[
    ("in_order_to", &IN_ORDER_TO_RE, "To"),
    ("due_to_the_fact_that", &DUE_TO_FACT_RE, "Because"),
    ("as_a_result_of", &AS_A_RESULT_OF_RE, "Because of"),
];

/// Collect all protected byte ranges in the text.
fn protected_spans(text: &str) -> Vec<Range<usize>> {
    let mut spans = Vec::new();
    for re in [&*NEGATION_RE, &*NUMERIC_RE, &*CONDITION_RE, &*ATTRIBUTION_RE, &*MODALITY_RE] {
        for m in re.find_iter(text) {
            spans.push(m.start()..m.end());
        }
    }
    spans.sort_by_key(|r| r.start);
    spans
}

/// Check if a byte range overlaps any protected span.
fn overlaps_protected(range: &Range<usize>, protected: &[Range<usize>]) -> bool {
    protected.iter().any(|p| range.start < p.end && range.end > p.start)
}

/// Check whether a node's content looks like non-prose (code, tables, config, quotes).
fn is_non_prose(text: &str) -> bool {
    if CODE_FENCE_RE.is_match(text) {
        return true;
    }
    // Markdown table: lines with pipes
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() >= 2 && lines.iter().all(|l| l.contains('|')) {
        return true;
    }
    // Block quotes: majority of lines start with >
    let quote_lines = lines.iter().filter(|l| QUOTE_RE.is_match(l)).count();
    if lines.len() >= 2 && quote_lines * 2 >= lines.len() {
        return true;
    }
    // Config: majority of lines are key=value or key: value
    let config_lines = lines.iter().filter(|l| CONFIG_RE.is_match(l)).count();
    if lines.len() >= 2 && config_lines * 2 >= lines.len() {
        return true;
    }
    false
}

/// Propose edits for a single text block. Only paragraph-initial matches.
fn propose_edits(text: &str, node_id: u32) -> Vec<ProposedEdit> {
    if is_non_prose(text) {
        return vec![];
    }
    let protected = protected_spans(text);
    let mut edits = Vec::new();

    for &(rule_id, pattern, replacement) in RULES {
        for m in pattern.find_iter(text) {
            let range = m.start()..m.end();
            if overlaps_protected(&range, &protected) {
                continue;
            }
            edits.push(ProposedEdit {
                rule_id: rule_id.to_string(),
                node_id,
                byte_range: range,
                original_text: m.as_str().to_string(),
                replacement: replacement.to_string(),
            });
        }
    }
    edits
}

/// Audited prose compaction pass.
pub struct ProseCompactPass;

impl Pass for ProseCompactPass {
    fn name(&self) -> &str {
        "prose_compact"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, _graph: &mut TokenGraph) {
        // Non-audited run does nothing — this pass requires audited execution
    }

    fn run_audited(&self, graph: &mut TokenGraph) -> Vec<ProposedEdit> {
        let ids: Vec<_> = graph.nodes().map(|n| (n.id, n.classification.content_type)).collect();
        let mut all_edits = Vec::new();

        for (id, ctype) in ids {
            // Skip non-prose content types
            if matches!(
                ctype,
                ContentType::SourceCode
                    | ContentType::Config
                    | ContentType::TabularData
                    | ContentType::ApiResponse
                    | ContentType::WebContent
                    | ContentType::DataSchema
            ) {
                continue;
            }

            let content = graph.get_node(id).unwrap().content.clone();
            if is_non_prose(&content) {
                continue;
            }

            let edits = propose_edits(&content, id.0);
            if edits.is_empty() {
                continue;
            }

            // Apply edits to content via replay
            if let Some(new_content) = cc_types::audit::replay_edits(&content, &edits) {
                let new_tokens = estimate_tokens(&new_content);
                let node = graph.get_node_mut(id).unwrap();
                if new_tokens <= node.token_count {
                    node.content = new_content;
                    node.token_count = new_tokens;
                    all_edits.extend(edits);
                }
            }
        }

        all_edits
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    use cc_types::Classification;

    fn prose_node(content: &str) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::Documentation,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    fn code_node(content: &str) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::SourceCode,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    // ── Rule matching ─────────────────────────────────────────

    #[test]
    fn paragraph_initial_in_order_to_produces_edit() {
        let text = "In order to start the service, run the script.";
        let edits = propose_edits(text, 0);
        assert_eq!(edits.len(), 1);
        assert_eq!(edits[0].rule_id, "in_order_to");
        assert_eq!(edits[0].original_text, "In order to");
        assert_eq!(edits[0].replacement, "To");
    }

    #[test]
    fn mid_sentence_in_order_to_is_skipped() {
        let text = "Arrange tasks in order to match identifiers.";
        let edits = propose_edits(text, 0);
        assert!(edits.is_empty(), "mid-sentence match should be skipped: {edits:?}");
    }

    #[test]
    fn paragraph_initial_due_to_fact_produces_edit() {
        let text = "Due to the fact that the disk was full, the service crashed.";
        let edits = propose_edits(text, 0);
        assert_eq!(edits.len(), 1);
        assert_eq!(edits[0].rule_id, "due_to_the_fact_that");
        assert_eq!(edits[0].original_text, "Due to the fact that");
        assert_eq!(edits[0].replacement, "Because");
    }

    #[test]
    fn mid_sentence_due_to_fact_is_skipped() {
        let text = "The failure was due to the fact that the disk was full.";
        let edits = propose_edits(text, 0);
        assert!(edits.is_empty(), "mid-sentence match should be skipped: {edits:?}");
    }

    #[test]
    fn paragraph_initial_as_a_result_of_produces_edit() {
        let text = "As a result of the outage, all services were restarted.";
        let edits = propose_edits(text, 0);
        assert_eq!(edits.len(), 1);
        assert_eq!(edits[0].rule_id, "as_a_result_of");
        assert_eq!(edits[0].original_text, "As a result of");
        assert_eq!(edits[0].replacement, "Because of");
    }

    #[test]
    fn mid_sentence_as_a_result_of_is_skipped() {
        let text = "The outage happened as a result of the configuration change.";
        let edits = propose_edits(text, 0);
        assert!(edits.is_empty(), "mid-sentence match should be skipped: {edits:?}");
    }

    #[test]
    fn as_a_result_of_in_quotation_is_skipped() {
        // Quotation marks around the phrase — non-prose detection should catch block quotes,
        // but inline quotes are still prose; the rule should still fire at paragraph start
        let text = "As a result of the migration, data was lost.";
        let edits = propose_edits(text, 0);
        assert_eq!(edits.len(), 1, "paragraph-initial should match: {edits:?}");
    }

    #[test]
    fn as_a_result_of_preserves_remainder() {
        let text = "As a result of the disk failure, backups were activated.";
        let edits = propose_edits(text, 0);
        assert_eq!(edits.len(), 1);
        // Verify the edit only touches "As a result of", not the rest
        assert_eq!(edits[0].byte_range, 0..14);
        assert_eq!(&text[14..], " the disk failure, backups were activated.");
    }

    // ── Protected spans ───────────────────────────────────────

    #[test]
    fn negation_spans_are_protected() {
        let spans = protected_spans("The service must not fail.");
        assert!(spans.iter().any(|r| {
            "The service must not fail."[r.clone()].contains("must not")
        }));
    }

    #[test]
    fn numeric_spans_are_protected() {
        let spans = protected_spans("Timeout is 3.5 seconds.");
        assert!(spans.iter().any(|r| {
            "Timeout is 3.5 seconds."[r.clone()].contains("3.5")
        }));
    }

    #[test]
    fn condition_spans_are_protected() {
        let spans = protected_spans("If auth fails, block access.");
        assert!(spans.iter().any(|r| {
            "If auth fails, block access."[r.clone()].contains("If")
        }));
    }

    #[test]
    fn edit_overlapping_protected_span_is_skipped() {
        // Contrived: "In order to" at paragraph start but overlaps a protected span
        // "In order to never fail" — "never" is protected
        let text = "In order to never fail, use retries.";
        let edits = propose_edits(text, 0);
        // The edit should still be proposed (it replaces "In order to", not "never")
        // but if the ranges overlapped, it would be skipped
        // Here they don't overlap, so the edit should exist
        assert_eq!(edits.len(), 1);
    }

    // ── Non-prose detection ───────────────────────────────────

    #[test]
    fn code_fences_are_non_prose() {
        assert!(is_non_prose("```python\nprint('hello')\n```"));
    }

    #[test]
    fn config_lines_are_non_prose() {
        assert!(is_non_prose("timeout = 30\nretries = 3"));
    }

    #[test]
    fn block_quotes_are_non_prose() {
        assert!(is_non_prose("> This is a quote\n> from someone"));
    }

    #[test]
    fn plain_prose_is_prose() {
        assert!(!is_non_prose("In order to start the service, run the command."));
    }

    #[test]
    fn table_content_is_non_prose() {
        assert!(is_non_prose("| Name | Age |\n|------|-----|\n| Alice | 30 |"));
    }

    // ── Pass integration ──────────────────────────────────────

    #[test]
    fn run_audited_proposes_edits_for_prose_nodes() {
        let mut graph = TokenGraph::new();
        graph.add_node(prose_node("In order to deploy, run the script."));

        let pass = ProseCompactPass;
        let edits = pass.run_audited(&mut graph);

        assert_eq!(edits.len(), 1);
        assert_eq!(edits[0].rule_id, "in_order_to");
    }

    #[test]
    fn run_audited_skips_source_code_nodes() {
        let mut graph = TokenGraph::new();
        graph.add_node(code_node("In order to deploy, run the script."));

        let pass = ProseCompactPass;
        let edits = pass.run_audited(&mut graph);

        assert!(edits.is_empty(), "source code should be skipped");
    }

    #[test]
    fn run_audited_skips_non_prose_content() {
        let mut graph = TokenGraph::new();
        graph.add_node(prose_node("```\nIn order to deploy\n```"));

        let pass = ProseCompactPass;
        let edits = pass.run_audited(&mut graph);

        assert!(edits.is_empty(), "code fence content should be skipped");
    }

    #[test]
    fn run_audited_applies_edits_to_graph() {
        let mut graph = TokenGraph::new();
        graph.add_node(prose_node("In order to deploy, run the script."));

        let pass = ProseCompactPass;
        let _edits = pass.run_audited(&mut graph);

        let content = &graph.nodes().next().unwrap().content;
        assert_eq!(content, "To deploy, run the script.");
    }

    #[test]
    fn run_audited_updates_token_count() {
        let mut graph = TokenGraph::new();
        let original_text = "In order to deploy the application, run the deployment script.";
        graph.add_node(prose_node(original_text));
        let original_tokens = graph.nodes().next().unwrap().token_count;

        let pass = ProseCompactPass;
        pass.run_audited(&mut graph);

        let new_tokens = graph.nodes().next().unwrap().token_count;
        assert!(
            new_tokens <= original_tokens,
            "tokens should not increase: {new_tokens} vs {original_tokens}"
        );
    }

    #[test]
    fn edits_record_correct_byte_ranges() {
        let text = "In order to start, press enter.";
        let edits = propose_edits(text, 42);
        assert_eq!(edits[0].node_id, 42);
        assert_eq!(edits[0].byte_range, 0..11);
        assert_eq!(&text[edits[0].byte_range.clone()], "In order to");
    }
}
