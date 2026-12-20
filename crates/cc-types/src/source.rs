//! Source provenance types for multi-source compilation.

use serde::{Deserialize, Serialize};

/// Stable numeric identifier for a compilation source.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SourceId(pub u32);

/// A named input source for multi-source compilation.
#[derive(Debug, Clone)]
pub struct SourceInput {
    /// Stable identifier for this source.
    pub id: SourceId,
    /// Human-readable label (e.g. filename or document title).
    pub label: String,
    /// Raw content of this source.
    pub content: String,
    /// Optional URL where this content was retrieved from.
    pub url: Option<String>,
    /// Optional ISO-8601 timestamp when this content was retrieved.
    pub retrieved_at: Option<String>,
}

/// A reference back to the original source node that contributed content.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SourceRef {
    /// The source this node came from.
    pub source_id: SourceId,
    /// The node ID within that source's sub-graph before merging.
    pub original_node_id: u32,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn source_id_equality() {
        let a = SourceId(1);
        let b = SourceId(1);
        let c = SourceId(2);
        assert_eq!(a, b);
        assert_ne!(a, c);
    }

    #[test]
    fn source_ref_tracks_origin() {
        let src_ref = SourceRef {
            source_id: SourceId(42),
            original_node_id: 7,
        };
        assert_eq!(src_ref.source_id, SourceId(42));
        assert_eq!(src_ref.original_node_id, 7);
    }

    #[test]
    fn source_input_with_optional_fields() {
        let full = SourceInput {
            id: SourceId(1),
            label: "doc.md".to_string(),
            content: "# Hello".to_string(),
            url: Some("https://example.com/doc".to_string()),
            retrieved_at: Some("2026-09-27T00:00:00Z".to_string()),
        };
        assert_eq!(full.url.as_deref(), Some("https://example.com/doc"));
        assert!(full.retrieved_at.is_some());

        let minimal = SourceInput {
            id: SourceId(2),
            label: "inline".to_string(),
            content: "some text".to_string(),
            url: None,
            retrieved_at: None,
        };
        assert!(minimal.url.is_none());
        assert!(minimal.retrieved_at.is_none());
    }
}
