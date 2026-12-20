//! Semantic Tree node types and the SemanticTree container.

use cc_types::{Classification, NodeAnnotation};
use serde::{Deserialize, Serialize};

/// Visibility of a code definition.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum Visibility {
    /// Publicly accessible.
    Public,
    /// Private to the enclosing module.
    Private,
    /// Internal to the crate or package.
    Internal,
}

/// A node in the Semantic Tree (High-Level IR).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum SemanticNode {
    /// Root node containing top-level children.
    Root {
        /// Top-level children of the tree.
        children: Vec<SemanticNode>,
    },

    /// A block of source code from a single file.
    CodeBlock {
        /// Programming language of the block.
        language: String,
        /// Optional source file path.
        file: Option<String>,
        /// Child nodes (e.g., function definitions).
        children: Vec<SemanticNode>,
        /// Complete original source; child functions are analysis metadata when present.
        source_text: Option<String>,
        /// Annotation metadata.
        annotation: NodeAnnotation,
        /// Classification of this block.
        classification: Classification,
    },

    /// A function or method definition.
    FunctionDef {
        /// Name of the function.
        name: String,
        /// Visibility of the function.
        visibility: Visibility,
        /// Full function signature.
        signature: String,
        /// Function body source text.
        body: String,
        /// Optional documentation string.
        docstring: Option<String>,
        /// Names of dependencies referenced.
        deps: Vec<String>,
        /// Annotation metadata.
        annotation: NodeAnnotation,
        /// Classification of this function.
        classification: Classification,
    },

    /// A document (markdown, plain text, etc.).
    Document {
        /// Document type (e.g., "markdown", "text").
        doc_type: String,
        /// Optional source path or URL.
        source: Option<String>,
        /// Sections within the document.
        sections: Vec<SemanticNode>,
        /// Annotation metadata.
        annotation: NodeAnnotation,
        /// Classification of this document.
        classification: Classification,
    },

    /// A section within a document.
    Section {
        /// Section heading text.
        heading: String,
        /// Nesting depth (1 = top-level).
        depth: u8,
        /// Text content of the section.
        content: String,
        /// Annotation metadata.
        annotation: NodeAnnotation,
    },

    /// A conversation (sequence of messages).
    Conversation {
        /// Messages in the conversation.
        messages: Vec<SemanticNode>,
        /// Annotation metadata.
        annotation: NodeAnnotation,
        /// Classification of this conversation.
        classification: Classification,
    },

    /// A single message in a conversation.
    Message {
        /// Role of the message author (e.g., "user", "assistant").
        role: String,
        /// Text content of the message.
        content: String,
        /// Turn index within the conversation.
        turn: u32,
        /// Annotation metadata.
        annotation: NodeAnnotation,
    },

    /// A chunk retrieved from a vector database or search.
    RetrievedChunk {
        /// Source identifier for this chunk.
        source: String,
        /// Relevance score from retrieval.
        score: f32,
        /// Text content of the chunk.
        content: String,
        /// Annotation metadata.
        annotation: NodeAnnotation,
        /// Classification of this chunk.
        classification: Classification,
    },
}

impl SemanticNode {
    /// Returns the direct children of this node.
    pub fn children(&self) -> &[SemanticNode] {
        match self {
            Self::Root { children } => children,
            Self::CodeBlock { children, .. } => children,
            Self::Document { sections, .. } => sections,
            Self::Conversation { messages, .. } => messages,
            _ => &[],
        }
    }

    /// Returns the annotation for this node, if it has one.
    pub fn annotation(&self) -> Option<&NodeAnnotation> {
        match self {
            Self::Root { .. } => None,
            Self::CodeBlock { annotation, .. }
            | Self::FunctionDef { annotation, .. }
            | Self::Document { annotation, .. }
            | Self::Section { annotation, .. }
            | Self::Conversation { annotation, .. }
            | Self::Message { annotation, .. }
            | Self::RetrievedChunk { annotation, .. } => Some(annotation),
        }
    }

    /// Recursively compute total token count for this node and its children.
    pub fn total_tokens(&self) -> u32 {
        let own = self.annotation().map_or(0, |a| a.token_count);
        let children_total: u32 = self.children().iter().map(|c| c.total_tokens()).sum();
        own + children_total
    }
}

/// The High-Level IR: a tree of semantically typed content nodes.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SemanticTree {
    /// The root node of the tree.
    pub root: SemanticNode,
}

impl SemanticTree {
    /// Create an empty semantic tree.
    pub fn new() -> Self {
        Self {
            root: SemanticNode::Root { children: vec![] },
        }
    }

    /// Add a child node to the root.
    pub fn add_child(&mut self, node: SemanticNode) {
        if let SemanticNode::Root { children } = &mut self.root {
            children.push(node);
        }
    }

    /// Total tokens across all nodes in the tree.
    pub fn total_tokens(&self) -> u32 {
        self.root.total_tokens()
    }
}

impl Default for SemanticTree {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::{Classification, NodeAnnotation};

    #[test]
    fn empty_tree_has_zero_tokens() {
        let tree = SemanticTree::new();
        assert_eq!(tree.total_tokens(), 0);
        assert_eq!(tree.root.children().len(), 0);
    }

    #[test]
    fn tree_with_one_code_block() {
        let mut tree = SemanticTree::new();
        let node = SemanticNode::CodeBlock {
            language: "python".to_string(),
            file: Some("main.py".to_string()),
            children: vec![],
            source_text: None,
            annotation: NodeAnnotation {
                token_count: 100,
                ..Default::default()
            },
            classification: Classification::default(),
        };
        tree.add_child(node);
        assert_eq!(tree.root.children().len(), 1);
        assert_eq!(tree.total_tokens(), 100);
    }

    #[test]
    fn tree_total_tokens_sums_recursively() {
        let mut tree = SemanticTree::new();
        let func = SemanticNode::FunctionDef {
            name: "hello".to_string(),
            visibility: Visibility::Public,
            signature: "def hello() -> None".to_string(),
            body: "print('hi')".to_string(),
            docstring: None,
            deps: vec![],
            annotation: NodeAnnotation {
                token_count: 50,
                ..Default::default()
            },
            classification: Classification::default(),
        };
        let block = SemanticNode::CodeBlock {
            language: "python".to_string(),
            file: Some("main.py".to_string()),
            children: vec![func],
            source_text: None,
            annotation: NodeAnnotation {
                token_count: 10,
                ..Default::default()
            },
            classification: Classification::default(),
        };
        tree.add_child(block);
        assert_eq!(tree.total_tokens(), 60);
    }

    #[test]
    fn semantic_tree_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<SemanticTree>();
    }
}
