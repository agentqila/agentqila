//! Audit types for validated prose edits.
//!
//! A pass proposes edits; the executor validates and accepts them.
//! Accepted edits build a validated reference for quality checks.

use serde::{Deserialize, Serialize};
use std::ops::Range;

/// A rewrite proposed by an audited pass. The executor validates it
/// against the checkpoint before granting any quality exemption.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProposedEdit {
    /// Identifier of the rule that produced this edit.
    pub rule_id: String,
    /// Graph node ID this edit applies to.
    pub node_id: u32,
    /// Byte range in the **pre-edit** node content.
    pub byte_range: Range<usize>,
    /// Exact original text at `byte_range` (for replay verification).
    pub original_text: String,
    /// Replacement text.
    pub replacement: String,
}

/// An edit accepted by the executor after independent validation.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AcceptedEdit {
    /// The validated proposed edit.
    pub edit: ProposedEdit,
    /// Hash of the node content at the time of validation.
    pub revision_hash: u64,
}

/// Known rule IDs that the executor recognises as authorized.
pub const AUTHORIZED_RULES: &[&str] = &[
    "in_order_to",
    "due_to_the_fact_that",
    "as_a_result_of",
];

/// Check whether a rule ID is authorized.
pub fn is_authorized_rule(rule_id: &str) -> bool {
    AUTHORIZED_RULES.contains(&rule_id)
}

/// Replay proposed edits against source text. Returns the expected output
/// if all edits are valid and non-overlapping, or `None` on any violation.
///
/// Edits are applied in reverse byte order so earlier offsets remain valid.
pub fn replay_edits(source: &str, edits: &[ProposedEdit]) -> Option<String> {
    if edits.is_empty() {
        return Some(source.to_string());
    }
    // Sort by start position
    let mut sorted: Vec<&ProposedEdit> = edits.iter().collect();
    sorted.sort_by_key(|e| e.byte_range.start);

    // Validate: no overlaps, in-bounds, original text matches
    for (i, edit) in sorted.iter().enumerate() {
        // Range in bounds
        if edit.byte_range.end > source.len() {
            return None;
        }
        // Check UTF-8 boundary safety
        if !source.is_char_boundary(edit.byte_range.start)
            || !source.is_char_boundary(edit.byte_range.end)
        {
            return None;
        }
        // Original text must match exactly
        if source[edit.byte_range.clone()] != edit.original_text {
            return None;
        }
        // No overlap with next edit
        if i + 1 < sorted.len() && edit.byte_range.end > sorted[i + 1].byte_range.start {
            return None;
        }
    }

    // Apply in reverse order to preserve byte offsets
    let mut result = source.to_string();
    for edit in sorted.iter().rev() {
        result.replace_range(edit.byte_range.clone(), &edit.replacement);
    }
    Some(result)
}

/// Compute a simple hash of text content for revision tracking.
pub fn content_hash(text: &str) -> u64 {
    use std::hash::{Hash, Hasher};
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    text.hash(&mut hasher);
    hasher.finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn authorized_rule_check() {
        assert!(is_authorized_rule("in_order_to"));
        assert!(is_authorized_rule("due_to_the_fact_that"));
        assert!(!is_authorized_rule("unknown_rule"));
        assert!(!is_authorized_rule(""));
    }

    #[test]
    fn content_hash_deterministic() {
        let h1 = content_hash("hello world");
        let h2 = content_hash("hello world");
        assert_eq!(h1, h2);
    }

    #[test]
    fn content_hash_differs_for_different_text() {
        let h1 = content_hash("hello world");
        let h2 = content_hash("hello world!");
        assert_ne!(h1, h2);
    }

    #[test]
    fn replay_single_edit() {
        let source = "In order to start, press enter.";
        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..11, // "In order to"
            original_text: "In order to".into(),
            replacement: "To".into(),
        }];
        let result = replay_edits(source, &edits).unwrap();
        assert_eq!(result, "To start, press enter.");
    }

    #[test]
    fn replay_rejects_wrong_original_text() {
        let source = "In order to start, press enter.";
        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..11,
            original_text: "WRONG TEXT".into(), // doesn't match
            replacement: "To".into(),
        }];
        assert!(replay_edits(source, &edits).is_none());
    }

    #[test]
    fn replay_rejects_overlapping_edits() {
        let source = "In order to do things due to the fact that reasons.";
        let edits = vec![
            ProposedEdit {
                rule_id: "in_order_to".into(),
                node_id: 0,
                byte_range: 0..11,
                original_text: "In order to".into(),
                replacement: "To".into(),
            },
            ProposedEdit {
                rule_id: "in_order_to".into(),
                node_id: 0,
                byte_range: 5..15, // overlaps with first edit
                original_text: "er to do t".into(),
                replacement: "X".into(),
            },
        ];
        assert!(replay_edits(source, &edits).is_none());
    }

    #[test]
    fn replay_rejects_out_of_bounds() {
        let source = "Short.";
        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..100, // past end
            original_text: "Short.".into(),
            replacement: "X".into(),
        }];
        assert!(replay_edits(source, &edits).is_none());
    }

    #[test]
    fn replay_multiple_non_overlapping_edits() {
        let source = "In order to start. Due to the fact that it works, proceed.";
        let edits = vec![
            ProposedEdit {
                rule_id: "in_order_to".into(),
                node_id: 0,
                byte_range: 0..11,
                original_text: "In order to".into(),
                replacement: "To".into(),
            },
            ProposedEdit {
                rule_id: "due_to_the_fact_that".into(),
                node_id: 0,
                byte_range: 19..39,
                original_text: "Due to the fact that".into(),
                replacement: "Because".into(),
            },
        ];
        let result = replay_edits(source, &edits).unwrap();
        assert_eq!(result, "To start. Because it works, proceed.");
    }
}
