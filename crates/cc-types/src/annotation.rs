//! Annotation types for semantic tree nodes.
#![deny(missing_docs)]

use serde::{Deserialize, Serialize};

use crate::classification::Complexity;

/// Metadata attached to every node in the Semantic Tree.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct NodeAnnotation {
    /// Estimated token count for this node's content.
    pub token_count: u32,
    /// File path or identifier for the source of this content.
    pub source_location: Option<String>,
    /// Complexity score from Jev classifier.
    pub complexity_score: Complexity,
    /// Relevance to the current task. None until scored by middle-end.
    pub relevance: Option<f32>,
}

impl Default for NodeAnnotation {
    fn default() -> Self {
        Self {
            token_count: 0,
            source_location: None,
            complexity_score: Complexity::Low,
            relevance: None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::classification::Complexity;

    #[test]
    fn annotation_default_has_zero_tokens() {
        let a = NodeAnnotation::default();
        assert_eq!(a.token_count, 0);
        assert!(a.relevance.is_none());
    }

    #[test]
    fn annotation_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<NodeAnnotation>();
    }

    #[test]
    fn annotation_complexity_default_is_low() {
        let a = NodeAnnotation::default();
        assert_eq!(a.complexity_score, Complexity::Low);
    }
}
