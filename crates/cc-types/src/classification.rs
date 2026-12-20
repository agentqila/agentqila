//! Classification types for content chunks.
#![deny(missing_docs)]

use serde::{Deserialize, Serialize};

/// The type of content in a chunk.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ContentType {
    /// Source code (any programming language).
    SourceCode,
    /// Documentation text (prose, docstrings, README).
    Documentation,
    /// Chat or conversation history.
    Conversation,
    /// Configuration files (TOML, YAML, JSON, etc.).
    Config,
    /// Data schema definitions (SQL, Protobuf, JSON Schema, etc.).
    DataSchema,
    /// Content retrieved from external sources (RAG, search).
    RetrievedDoc,
    /// Web content — news articles, blog posts, web pages.
    /// Headlines and article body are high-priority content.
    WebContent,
    /// Legal documents — contracts, compliance, terms.
    /// Every clause is potentially binding; minimal compression.
    LegalDocument,
    /// Financial data — reports, statements, invoices.
    /// Numbers and values are critical; never prune numeric data.
    FinancialData,
    /// Medical/healthcare records.
    /// High sensitivity; minimal compression, strict safety.
    MedicalRecord,
    /// Business email or memos.
    /// Strip signatures/disclaimers, keep body.
    Email,
    /// API responses — JSON, XML, GraphQL.
    /// Compress verbose structure, preserve values.
    ApiResponse,
    /// Tabular data — CSVs, spreadsheets, database results.
    /// Preserve row/column structure.
    TabularData,
    /// Knowledge base articles, FAQs, reference docs.
    /// High-value reference content; light compression.
    KnowledgeBase,
    /// Log output — server logs, application logs, debug traces.
    /// Structured, repetitive; compress aggressively while preserving errors.
    Log,
    /// Mixed or unclassified content.
    Mixed,
}

impl ContentType {
    /// Returns the string identifier for this content type.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::SourceCode => "source_code",
            Self::Documentation => "documentation",
            Self::Conversation => "conversation",
            Self::Config => "config",
            Self::DataSchema => "data_schema",
            Self::RetrievedDoc => "retrieved_doc",
            Self::WebContent => "web_content",
            Self::LegalDocument => "legal",
            Self::FinancialData => "financial",
            Self::MedicalRecord => "medical",
            Self::Email => "email",
            Self::ApiResponse => "api_response",
            Self::TabularData => "tabular",
            Self::KnowledgeBase => "knowledge_base",
            Self::Log => "log",
            Self::Mixed => "mixed",
        }
    }

    /// Whether this content type requires high-fidelity compression
    /// (minimal information loss).
    pub fn is_high_fidelity(&self) -> bool {
        matches!(self, Self::LegalDocument | Self::MedicalRecord | Self::FinancialData)
    }

    /// Whether this content type should preserve all numeric values.
    pub fn preserves_numbers(&self) -> bool {
        matches!(self, Self::FinancialData | Self::MedicalRecord | Self::TabularData)
    }

    /// Whether this content type should preserve structural layout.
    pub fn preserves_structure(&self) -> bool {
        matches!(self, Self::TabularData | Self::ApiResponse | Self::DataSchema)
    }

    /// Suggested minimum quality for this content type.
    pub fn suggested_min_quality(&self) -> f32 {
        match self {
            Self::LegalDocument | Self::MedicalRecord => 0.999,
            Self::FinancialData | Self::WebContent | Self::KnowledgeBase => 0.99,
            Self::TabularData | Self::ApiResponse => 0.98,
            Self::Email | Self::Conversation => 0.95,
            Self::SourceCode | Self::Documentation => 0.95,
            _ => 0.95,
        }
    }
}

/// The structural role of a chunk within its parent.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum StructuralRole {
    /// A type or function definition.
    Definition,
    /// A function or method implementation body.
    Implementation,
    /// A test case or test module.
    Test,
    /// A comment or doc comment.
    Comment,
    /// Import or use declarations at the top of a file.
    ImportHeader,
    /// Boilerplate or scaffolding with low informational value.
    Boilerplate,
    /// An interface or trait definition.
    Interface,
}

/// How information-dense a chunk is.
///
/// Ordered from least dense to most dense for `PartialOrd`/`Ord` purposes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub enum Density {
    /// No useful information (whitespace, empty lines, etc.).
    Noise,
    /// Low information density.
    Low,
    /// Medium information density.
    Medium,
    /// High information density.
    High,
}

/// How complex a chunk is — drives budget allocation.
///
/// Ordered from least complex to most complex for `PartialOrd`/`Ord` purposes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub enum Complexity {
    /// Low complexity — simple, easy to compress.
    Low,
    /// Medium complexity.
    Medium,
    /// High complexity — may require LLM-assisted processing.
    High,
}

/// The result of classifying a content chunk.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Classification {
    /// The type of content in this chunk.
    pub content_type: ContentType,
    /// The structural role of this chunk.
    pub structural_role: StructuralRole,
    /// How information-dense this chunk is.
    pub density: Density,
    /// How complex this chunk is.
    pub complexity: Complexity,
    /// Confidence score in [0.0, 1.0]. Below threshold triggers neural fallback.
    pub confidence: f32,
}

impl Default for Classification {
    fn default() -> Self {
        Self {
            content_type: ContentType::Mixed,
            structural_role: StructuralRole::Boilerplate,
            density: Density::Low,
            complexity: Complexity::Low,
            confidence: 0.0,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classification_default_has_low_confidence() {
        let c = Classification::default();
        assert_eq!(c.content_type, ContentType::Mixed);
        assert_eq!(c.confidence, 0.0);
    }

    #[test]
    fn content_type_display() {
        assert_eq!(ContentType::SourceCode.as_str(), "source_code");
        assert_eq!(ContentType::Documentation.as_str(), "documentation");
        assert_eq!(ContentType::WebContent.as_str(), "web_content");
        assert_eq!(ContentType::LegalDocument.as_str(), "legal");
        assert_eq!(ContentType::FinancialData.as_str(), "financial");
    }

    #[test]
    fn high_fidelity_types() {
        assert!(ContentType::LegalDocument.is_high_fidelity());
        assert!(ContentType::MedicalRecord.is_high_fidelity());
        assert!(ContentType::FinancialData.is_high_fidelity());
        assert!(!ContentType::SourceCode.is_high_fidelity());
        assert!(!ContentType::WebContent.is_high_fidelity());
    }

    #[test]
    fn suggested_quality() {
        assert!(ContentType::LegalDocument.suggested_min_quality() > 0.99);
        assert!(ContentType::WebContent.suggested_min_quality() > 0.98);
        assert!(ContentType::SourceCode.suggested_min_quality() >= 0.95);
    }

    #[test]
    fn complexity_ordering() {
        assert!(Complexity::High > Complexity::Medium);
        assert!(Complexity::Medium > Complexity::Low);
    }

    #[test]
    fn classification_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<Classification>();
    }
}
