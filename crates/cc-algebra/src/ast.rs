//! Typed AST nodes for the v2 zero-LLM pipeline.
//!
//! Every piece of context is represented as a typed node rather than a raw
//! string chunk. This enables the fold algebra to apply structure-aware
//! operations (project fields, aggregate collections, filter sentences, etc.)
//! without any model inference.

use std::sync::Arc;

// ── Value ──────────────────────────────────────────────────────────────────

/// A typed scalar or compound value.
#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    /// UTF-8 string.
    String(String),
    /// Integer or float (stored as f64 to unify arithmetic).
    Number(f64),
    /// Boolean.
    Boolean(bool),
    /// JSON null / missing.
    Null,
    /// Ordered list of values.
    List(Vec<Value>),
    /// Key-value map.
    Map(Vec<(String, Value)>),
    /// Alias kept for spec compatibility — same as Number but named Float.
    Float(f64),
}

impl Value {
    /// Coerce to f64 if possible (for numeric predicates).
    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Value::Number(n) => Some(*n),
            Value::Float(f) => Some(*f),
            Value::Boolean(b) => Some(if *b { 1.0 } else { 0.0 }),
            _ => None,
        }
    }

    /// Coerce to &str if possible.
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Value::String(s) => Some(s.as_str()),
            _ => None,
        }
    }
}

// ── Schema ─────────────────────────────────────────────────────────────────

/// Describes the shape of structured data.
#[derive(Debug, Clone, PartialEq)]
pub struct Schema {
    /// Logical name for this record type (e.g. "Transaction").
    pub name: String,
    /// Field definitions.
    pub fields: Vec<FieldDef>,
}

impl Schema {
    /// Construct a simple schema from a name and field list.
    pub fn new(name: impl Into<String>, fields: Vec<FieldDef>) -> Self {
        Self { name: name.into(), fields }
    }
}

/// A single field in a schema.
#[derive(Debug, Clone, PartialEq)]
pub struct FieldDef {
    /// Field identifier.
    pub name: String,
    /// Type of this field.
    pub field_type: FieldType,
    /// Whether the field must be present.
    pub required: bool,
}

impl FieldDef {
    /// Convenience constructor.
    pub fn new(name: impl Into<String>, field_type: FieldType, required: bool) -> Self {
        Self { name: name.into(), field_type, required }
    }
}

/// The type of a schema field.
#[derive(Debug, Clone, PartialEq)]
pub enum FieldType {
    /// UTF-8 string.
    String,
    /// Numeric (int or float).
    Number,
    /// Boolean.
    Boolean,
    /// Date / datetime string in ISO 8601.
    Date,
    /// Closed set of string values.
    Enum(Vec<String>),
    /// Nested record (schema-within-schema).
    Nested(Box<Schema>),
}

// ── Entity types ───────────────────────────────────────────────────────────

/// Semantic kind of an entity, e.g. "Transaction", "Customer", "File".
#[derive(Debug, Clone, PartialEq)]
pub struct EntityKind(pub String);

impl EntityKind {
    /// Construct from a string literal.
    pub fn new(kind: impl Into<String>) -> Self {
        Self(kind.into())
    }
}

/// A directed relation between entities.
#[derive(Debug, Clone, PartialEq)]
pub struct Relation {
    /// Relation kind, e.g. "belongs_to", "governed_by".
    pub kind: String,
    /// Target entity ID.
    pub target: String,
}

impl Relation {
    /// Construct a new relation.
    pub fn new(kind: impl Into<String>, target: impl Into<String>) -> Self {
        Self { kind: kind.into(), target: target.into() }
    }
}

// ── Text sub-types ─────────────────────────────────────────────────────────

/// A single sentence extracted from a Text node.
#[derive(Debug, Clone, PartialEq)]
pub struct Sentence {
    /// Raw sentence text.
    pub text: String,
    /// Byte offset of the start of this sentence.
    pub start: usize,
    /// Byte offset of the end of this sentence.
    pub end: usize,
    /// Relevance score against the current query (0.0–1.0, BM25).
    pub relevance: f32,
    /// Entity IDs mentioned in this sentence.
    pub entities: Vec<String>,
}

impl Sentence {
    /// Construct a sentence with known metadata.
    pub fn new(
        text: impl Into<String>,
        start: usize,
        end: usize,
        relevance: f32,
    ) -> Self {
        Self {
            text: text.into(),
            start,
            end,
            relevance,
            entities: vec![],
        }
    }
}

// ── Code sub-types ─────────────────────────────────────────────────────────

/// A function / class / method signature extracted from code.
#[derive(Debug, Clone, PartialEq)]
pub struct Signature {
    /// The signature text (e.g. `fn foo(x: i32) -> bool`).
    pub text: String,
    /// Line number (1-based).
    pub line: u32,
}

// ── Log sub-types ──────────────────────────────────────────────────────────

/// A single log entry.
#[derive(Debug, Clone, PartialEq)]
pub struct LogEntry {
    /// ISO 8601 timestamp.
    pub timestamp: String,
    /// Log level (INFO, WARN, ERROR, …).
    pub level: String,
    /// Message text.
    pub message: String,
}

// ── Policy sub-types ───────────────────────────────────────────────────────

/// A single clause in a policy document.
#[derive(Debug, Clone, PartialEq)]
pub struct Clause {
    /// Clause identifier or label.
    pub id: String,
    /// Clause text.
    pub text: String,
}

// ── AstNode ────────────────────────────────────────────────────────────────

/// A typed node in the context AST.
///
/// Every piece of context becomes one of these variants before entering the
/// fold algebra.  The variant determines which fold operators are applicable
/// and what the default fold rules are.
#[derive(Debug, Clone)]
pub enum AstNode {
    /// Structured data: a single record (JSON object, CSV row, DB row, …).
    Record {
        /// Schema describing the record's fields.
        schema: Schema,
        /// Actual field values in declaration order.
        fields: Vec<(String, Value)>,
    },

    /// A homogeneous collection of records.
    Collection {
        /// Shared schema for all items.
        schema: Schema,
        /// The records.
        items: Vec<AstNode>,
        /// Cached count (= items.len(), kept to avoid recomputing).
        count: u32,
    },

    /// A named entity with properties and outgoing relations.
    Entity {
        /// Unique entity identifier (e.g. "TX101", "user:42").
        id: String,
        /// Semantic kind.
        kind: EntityKind,
        /// Arbitrary properties.
        properties: Vec<(String, Value)>,
        /// Outgoing relations.
        relations: Vec<Relation>,
    },

    /// Natural-language prose.
    Text {
        /// Full raw content.
        content: Arc<str>,
        /// Pre-split sentences with relevance scores.
        sentences: Vec<Sentence>,
        /// Entity IDs mentioned anywhere in the text.
        entities_mentioned: Vec<String>,
    },

    /// Source code.
    Code {
        /// Language identifier (e.g. "rust", "python").
        language: String,
        /// Extracted function/class signatures.
        signatures: Vec<Signature>,
        /// Import / dependency list.
        dependencies: Vec<String>,
        /// Full source text.
        full: Arc<str>,
    },

    /// A group of log entries sharing a common pattern.
    LogGroup {
        /// Log entries.
        entries: Vec<LogEntry>,
        /// Shared pattern string (e.g. grok pattern or message template).
        pattern: String,
        /// Cached count of ERROR-level entries.
        error_count: u32,
    },

    /// Time-series data.
    TimeSeries {
        /// (timestamp_f64, value) pairs ordered by timestamp ascending.
        points: Vec<(f64, Value)>,
        /// Human-readable resolution ("1s", "5m", "1d").
        resolution: String,
    },

    /// A policy / constraint document.
    Policy {
        /// Individual clauses.
        clauses: Vec<Clause>,
        /// IDs of entities this policy applies to.
        applies_to: Vec<String>,
    },

    /// A reference pointer to previously-stored content.
    Pointer {
        /// Reference ID in the segment store.
        ref_id: u32,
        /// Human-readable summary of the referenced content.
        summary: String,
        /// Estimated token cost of the referenced content.
        token_cost: u32,
    },
}

impl AstNode {
    /// Return a short label for this node kind (useful for diagnostics).
    pub fn kind_label(&self) -> &'static str {
        match self {
            AstNode::Record { .. } => "Record",
            AstNode::Collection { .. } => "Collection",
            AstNode::Entity { .. } => "Entity",
            AstNode::Text { .. } => "Text",
            AstNode::Code { .. } => "Code",
            AstNode::LogGroup { .. } => "LogGroup",
            AstNode::TimeSeries { .. } => "TimeSeries",
            AstNode::Policy { .. } => "Policy",
            AstNode::Pointer { .. } => "Pointer",
        }
    }

    /// Construct a Collection from a vec of Record nodes, deriving count.
    pub fn collection(schema: Schema, items: Vec<AstNode>) -> Self {
        let count = items.len() as u32;
        AstNode::Collection { schema, items, count }
    }

    /// Look up a field value in a Record by name.
    pub fn record_field(&self, name: &str) -> Option<&Value> {
        match self {
            AstNode::Record { fields, .. } => {
                fields.iter().find(|(k, _)| k == name).map(|(_, v)| v)
            }
            _ => None,
        }
    }
}

// ── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    fn make_schema() -> Schema {
        Schema::new(
            "Transaction",
            vec![
                FieldDef::new("id", FieldType::String, true),
                FieldDef::new("amount", FieldType::Number, true),
                FieldDef::new("status", FieldType::Enum(vec!["OK".into(), "FAIL".into()]), false),
                FieldDef::new(
                    "meta",
                    FieldType::Nested(Box::new(Schema::new(
                        "Meta",
                        vec![FieldDef::new("note", FieldType::String, false)],
                    ))),
                    false,
                ),
            ],
        )
    }

    #[test]
    fn schema_construction() {
        let s = make_schema();
        assert_eq!(s.name, "Transaction");
        assert_eq!(s.fields.len(), 4);
        // nested field
        match &s.fields[3].field_type {
            FieldType::Nested(inner) => assert_eq!(inner.name, "Meta"),
            _ => panic!("expected Nested"),
        }
    }

    #[test]
    fn record_variant() {
        let schema = make_schema();
        let node = AstNode::Record {
            schema,
            fields: vec![
                ("id".into(), Value::String("TX101".into())),
                ("amount".into(), Value::Number(99.0)),
                ("status".into(), Value::String("OK".into())),
            ],
        };
        assert_eq!(node.kind_label(), "Record");
        assert_eq!(
            node.record_field("id"),
            Some(&Value::String("TX101".into()))
        );
    }

    #[test]
    fn collection_variant() {
        let schema = make_schema();
        let items = vec![
            AstNode::Record {
                schema: schema.clone(),
                fields: vec![("id".into(), Value::String("TX1".into()))],
            },
            AstNode::Record {
                schema: schema.clone(),
                fields: vec![("id".into(), Value::String("TX2".into()))],
            },
        ];
        let coll = AstNode::collection(schema, items);
        match &coll {
            AstNode::Collection { count, .. } => assert_eq!(*count, 2),
            _ => panic!("expected Collection"),
        }
        assert_eq!(coll.kind_label(), "Collection");
    }

    #[test]
    fn entity_variant() {
        let node = AstNode::Entity {
            id: "TX101".into(),
            kind: EntityKind::new("Transaction"),
            properties: vec![("amount".into(), Value::Number(1500.0))],
            relations: vec![Relation::new("belongs_to", "customer:42")],
        };
        assert_eq!(node.kind_label(), "Entity");
    }

    #[test]
    fn text_variant() {
        let content: Arc<str> = Arc::from("The quick brown fox.");
        let sentences = vec![Sentence::new("The quick brown fox.", 0, 20, 0.8)];
        let node = AstNode::Text {
            content,
            sentences,
            entities_mentioned: vec![],
        };
        assert_eq!(node.kind_label(), "Text");
    }

    #[test]
    fn code_variant() {
        let node = AstNode::Code {
            language: "rust".into(),
            signatures: vec![Signature { text: "fn main()".into(), line: 1 }],
            dependencies: vec!["serde".into()],
            full: Arc::from("fn main() {}"),
        };
        assert_eq!(node.kind_label(), "Code");
    }

    #[test]
    fn log_group_variant() {
        let node = AstNode::LogGroup {
            entries: vec![LogEntry {
                timestamp: "2026-09-29T10:00:00Z".into(),
                level: "ERROR".into(),
                message: "payment failed".into(),
            }],
            pattern: "payment *".into(),
            error_count: 1,
        };
        assert_eq!(node.kind_label(), "LogGroup");
    }

    #[test]
    fn time_series_variant() {
        let node = AstNode::TimeSeries {
            points: vec![
                (1_000_000.0, Value::Number(42.0)),
                (1_000_060.0, Value::Number(43.5)),
            ],
            resolution: "1m".into(),
        };
        assert_eq!(node.kind_label(), "TimeSeries");
    }

    #[test]
    fn policy_variant() {
        let node = AstNode::Policy {
            clauses: vec![Clause { id: "P1".into(), text: "No refunds.".into() }],
            applies_to: vec!["customer:*".into()],
        };
        assert_eq!(node.kind_label(), "Policy");
    }

    #[test]
    fn pointer_variant() {
        let node = AstNode::Pointer {
            ref_id: 7,
            summary: "500 transactions (2025-09)".into(),
            token_cost: 1200,
        };
        assert_eq!(node.kind_label(), "Pointer");
    }

    #[test]
    fn value_as_f64() {
        assert_eq!(Value::Number(3.25).as_f64(), Some(3.25));
        assert_eq!(Value::Float(2.5).as_f64(), Some(2.5));
        assert_eq!(Value::Boolean(true).as_f64(), Some(1.0));
        assert_eq!(Value::String("x".into()).as_f64(), None);
        assert_eq!(Value::Null.as_f64(), None);
    }

    #[test]
    fn value_as_str() {
        assert_eq!(Value::String("hello".into()).as_str(), Some("hello"));
        assert_eq!(Value::Number(1.0).as_str(), None);
    }
}
