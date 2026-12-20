//! Manifest entry types.

use cc_types::Complexity;
use serde::{Deserialize, Serialize};

/// What happened to a node during optimization.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum ManifestAction {
    /// Node kept unchanged.
    Kept,
    /// Node content was summarized.
    Summarized {
        /// Token count before summarization.
        original_tokens: u32,
        /// Token count after summarization.
        new_tokens: u32,
        /// Human-readable explanation.
        reason: String,
    },
    /// Node was pruned entirely.
    Pruned {
        /// Why the node was pruned.
        reason: String,
    },
    /// Node was merged with a duplicate.
    Merged {
        /// The node that survived the merge.
        survivor_id: u32,
        /// Similarity score between the merged nodes.
        similarity: f32,
        /// Human-readable explanation.
        reason: String,
    },
    /// Node content was normalized (whitespace, formatting).
    Normalized {
        /// Tokens saved by normalization.
        tokens_saved: u32,
        /// Human-readable explanation.
        reason: String,
    },
}

impl ManifestAction {
    /// Get the human-readable reason for this action.
    pub fn reason(&self) -> &str {
        match self {
            Self::Kept => "kept: passed all quality thresholds",
            Self::Summarized { reason, .. } => reason,
            Self::Pruned { reason } => reason,
            Self::Merged { reason, .. } => reason,
            Self::Normalized { reason, .. } => reason,
        }
    }

    /// Whether this action removed or reduced content.
    pub fn is_lossy(&self) -> bool {
        matches!(self, Self::Summarized { .. } | Self::Pruned { .. } | Self::Merged { .. })
    }

    /// Tokens saved by this action (0 for Kept).
    pub fn tokens_saved(&self) -> u32 {
        match self {
            Self::Kept => 0,
            Self::Summarized { original_tokens, new_tokens, .. } => original_tokens.saturating_sub(*new_tokens),
            Self::Pruned { .. } => 0, // caller knows original size from OriginalContent
            Self::Merged { .. } => 0, // caller knows from OriginalContent
            Self::Normalized { tokens_saved, .. } => *tokens_saved,
        }
    }
}

/// The state of a value across turns/sources — for tracking contradictions.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum ValueState {
    /// Current accepted value.
    Current,
    /// Was true but replaced by a newer value.
    Superseded {
        /// What replaced this value.
        replaced_by: String,
        /// Which turn the replacement happened.
        turn: u32,
    },
    /// Two sources disagree — both recorded.
    Disputed {
        /// The conflicting values and their sources.
        values: Vec<(String, String)>, // (source, value)
    },
    /// Value mentioned but not confirmed.
    Unresolved,
}

/// Original content of a node before modification.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OriginalContent {
    /// The content before any modification.
    pub content: String,
    /// Token count before modification.
    pub token_count: u32,
    /// Source location (file, line).
    pub source_location: Option<String>,
}

/// A record of one optimization action.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ManifestEntry {
    /// Which node was affected.
    pub node_id: u32,
    /// Human-readable identifier (e.g., "auth.py:login()").
    pub node_label: String,
    /// What happened.
    pub action: ManifestAction,
    /// Which pass did it.
    pub pass_name: String,
    /// Relevance score at time of action.
    pub relevance: Option<f32>,
    /// Complexity score from Jev.
    pub complexity: Complexity,
    /// Value state — tracks superseded/disputed values across turns.
    pub value_state: Option<ValueState>,
}

/// Human-readable explanation of a manifest entry for the explainability API.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Explanation {
    /// Node identifier.
    pub node_id: u32,
    /// Human-readable node label.
    pub node_label: String,
    /// Action taken: "kept", "pruned", "merged", "summarized", "normalized".
    pub action: String,
    /// Human-readable reason.
    pub reason: String,
    /// Token count before this action.
    pub tokens_before: u32,
    /// Token count after this action.
    pub tokens_after: u32,
    /// Node's relevance score.
    pub relevance: Option<f32>,
    /// Node's complexity.
    pub complexity: Complexity,
    /// Which pass performed this action.
    pub pass_name: String,
}

impl From<&ManifestEntry> for Explanation {
    fn from(entry: &ManifestEntry) -> Self {
        let (action_str, tokens_before, tokens_after) = match &entry.action {
            ManifestAction::Kept => ("kept", 0, 0),
            ManifestAction::Summarized { original_tokens, new_tokens, .. } => {
                ("summarized", *original_tokens, *new_tokens)
            }
            ManifestAction::Pruned { .. } => ("pruned", 0, 0),
            ManifestAction::Merged { .. } => ("merged", 0, 0),
            ManifestAction::Normalized { tokens_saved, .. } => ("normalized", *tokens_saved, 0),
        };

        Explanation {
            node_id: entry.node_id,
            node_label: entry.node_label.clone(),
            action: action_str.to_string(),
            reason: entry.action.reason().to_string(),
            tokens_before,
            tokens_after,
            relevance: entry.relevance,
            complexity: entry.complexity,
            pass_name: entry.pass_name.clone(),
        }
    }
}
