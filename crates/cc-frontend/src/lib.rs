#![deny(missing_docs)]
//! Front-end parsers for AgentQila.
//! Classifies input via Jev, then routes to the appropriate parser
//! to produce a SemanticTree (High-Level IR).

pub mod code_parser;
pub mod conversation_parser;
pub mod csv_extract;
pub mod doc_parser;
pub mod html_extract;
pub mod json_extract;
pub mod log_extract;

use cc_hir::SemanticTree;
use cc_jev::classifier::Classifier;
use cc_types::ContentType;

/// The front-end stage of AgentQila.
/// Takes raw input, classifies it, and produces a SemanticTree.
pub struct FrontEnd {
    classifier: Box<dyn Classifier>,
}

impl FrontEnd {
    /// Create a new front-end with the given classifier.
    pub fn new(classifier: Box<dyn Classifier>) -> Self {
        Self { classifier }
    }

    /// Parse raw input into a SemanticTree.
    pub fn parse(&self, input: &str) -> SemanticTree {
        self.parse_labeled(input, "")
    }

    /// Parse raw input into a SemanticTree with a source label.
    pub fn parse_labeled(&self, input: &str, label: &str) -> SemanticTree {
        let mut tree = SemanticTree::new();

        if input.is_empty() {
            return tree;
        }

        // Check for raw HTML BEFORE classification — HTML detection is unambiguous
        let is_raw_html = html_extract::looks_like_html(input);
        if is_raw_html {
            let config = html_extract::HtmlExtractConfig {
                source_url: if label.is_empty() {
                    None
                } else {
                    Some(label.to_string())
                },
                ..Default::default()
            };
            let extracted = html_extract::extract_html(input, &config);
            let classification = cc_types::Classification {
                content_type: ContentType::WebContent,
                structural_role: cc_types::StructuralRole::Implementation,
                density: cc_types::Density::High,
                complexity: cc_types::Complexity::Low,
                confidence: 0.99,
            };
            // Keep extracted HTML as one ordered, already-rendered document. Splitting
            // it as generic prose lets later passes reorder rows or rewrite code.
            let node = cc_hir::SemanticNode::RetrievedChunk {
                source: label.to_string(),
                score: 1.0,
                annotation: cc_types::NodeAnnotation {
                    token_count: cc_hir::estimate_tokens(&extracted),
                    source_location: Some(label.to_string()),
                    complexity_score: classification.complexity,
                    relevance: None,
                },
                content: extracted,
                classification,
            };
            tree.add_child(node);
            return tree;
        }

        let classification = self.classifier.classify(input.as_bytes());
        let file = if label.is_empty() { None } else { Some(label) };

        let node = match classification.content_type {
            ContentType::SourceCode => {
                let lang = code_parser::detect_language(input, file);
                code_parser::parse_code(input, &lang, file, classification)
            }
            ContentType::Documentation => doc_parser::parse_document(input, file, classification),
            ContentType::Conversation => {
                conversation_parser::parse_conversation(input, classification)
            }
            ContentType::Config | ContentType::DataSchema => {
                // Treat config/schema as a document for now
                doc_parser::parse_document(input, file, classification)
            }
            ContentType::RetrievedDoc => cc_hir::SemanticNode::RetrievedChunk {
                source: file.unwrap_or("unknown").to_string(),
                score: 0.0,
                content: input.to_string(),
                annotation: cc_types::NodeAnnotation {
                    token_count: cc_hir::estimate_tokens(input),
                    source_location: file.map(String::from),
                    complexity_score: classification.complexity,
                    relevance: None,
                },
                classification,
            },
            ContentType::Mixed => {
                // Default: treat as document
                doc_parser::parse_document(input, file, classification)
            }
            // New content types — route to the most appropriate parser
            ContentType::WebContent => {
                // Check if input is raw HTML (contains tags)
                if input.contains("<html")
                    || input.contains("<!DOCTYPE")
                    || input.contains("<!doctype")
                {
                    // Extract structured content from raw HTML using Rust extractor
                    let config = html_extract::HtmlExtractConfig {
                        source_url: file.map(String::from),
                        ..Default::default()
                    };
                    let extracted = html_extract::extract_html(input, &config);
                    // Parse the extracted markdown as a document
                    let mut extracted_classification = classification;
                    extracted_classification.confidence = 0.95;
                    doc_parser::parse_document(&extracted, file, extracted_classification)
                } else {
                    doc_parser::parse_document(input, file, classification)
                }
            }
            ContentType::KnowledgeBase | ContentType::Email => {
                doc_parser::parse_document(input, file, classification)
            }
            ContentType::LegalDocument
            | ContentType::MedicalRecord
            | ContentType::FinancialData => {
                // High-fidelity content: parse as document (pruning strategy handles the rest)
                doc_parser::parse_document(input, file, classification)
            }
            ContentType::ApiResponse | ContentType::TabularData => {
                // Structured data: treat like config/schema
                doc_parser::parse_document(input, file, classification)
            }
            ContentType::Log => {
                // Log output: structured, repetitive — parse as document
                doc_parser::parse_document(input, file, classification)
            }
        };

        tree.add_child(node);
        tree
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_jev::JevClassifier;

    #[test]
    fn parse_empty_input() {
        let fe = FrontEnd::new(Box::new(JevClassifier::new()));
        let tree = fe.parse("");
        assert_eq!(tree.total_tokens(), 0);
    }

    #[test]
    fn parse_python_code() {
        let fe = FrontEnd::new(Box::new(JevClassifier::new()));
        let input = "def greet(name):\n    return f'Hello {name}'\n";
        let tree = fe.parse(input);
        assert!(tree.total_tokens() > 0);
        let children = tree.root.children();
        assert_eq!(children.len(), 1);
        // Should be classified as a CodeBlock
        match &children[0] {
            cc_hir::SemanticNode::CodeBlock { language, .. } => {
                // Language detection is best-effort at this stage
                assert!(!language.is_empty());
            }
            other => panic!(
                "Expected CodeBlock, got {:?}",
                std::mem::discriminant(other)
            ),
        }
    }

    #[test]
    fn parse_markdown() {
        let fe = FrontEnd::new(Box::new(JevClassifier::new()));
        let input = "# Getting Started\n\nInstall with pip:\n\n```bash\npip install foo\n```\n";
        let tree = fe.parse(input);
        assert!(tree.total_tokens() > 0);
    }

    #[test]
    fn parse_conversation() {
        let fe = FrontEnd::new(Box::new(JevClassifier::new()));
        let input = "user: What is Rust?\nassistant: Rust is a systems programming language.\n";
        let tree = fe.parse(input);
        assert!(tree.total_tokens() > 0);
    }

    #[test]
    fn parse_labeled_preserves_source() {
        let fe = FrontEnd::new(Box::new(JevClassifier::new()));
        let tree = fe.parse_labeled("x = 1", "config.py");
        let children = tree.root.children();
        assert_eq!(children.len(), 1);
        if let Some(ann) = children[0].annotation() {
            assert_eq!(ann.source_location.as_deref(), Some("config.py"));
        }
    }

    #[test]
    fn frontend_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<FrontEnd>();
    }

    #[test]
    fn parse_labeled_empty_label_gives_no_source() {
        let fe = FrontEnd::new(Box::new(JevClassifier::new()));
        let tree = fe.parse_labeled("def foo():\n    pass\n", "");
        let children = tree.root.children();
        assert_eq!(children.len(), 1);
        if let Some(ann) = children[0].annotation() {
            assert_eq!(ann.source_location, None);
        }
    }
}
