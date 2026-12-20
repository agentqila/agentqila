//! `cc-algebra` — Zero-LLM Context Folding Algebra.
//!
//! Provides typed AST nodes, a fold algebra of deterministic operators, a
//! budget optimizer, and an IR renderer.  The full pipeline is:
//!
//! ```text
//! JSON input  →  AST  →  fold  →  IrNode  →  optimize  →  render
//! ```
//!
//! No LLM, no network, no model weights.  Same input + same config = same
//! output.

#![deny(missing_docs)]

pub mod ast;
pub mod fold;
pub mod ir;
pub mod ontology;
pub mod optimize;
pub mod query;
pub mod router;

pub use ast::{
    AstNode, Clause, EntityKind, FieldDef, FieldType, LogEntry, Relation, Schema,
    Sentence, Signature, Value,
};
pub use fold::{AggMetric, FoldOp, Predicate, default_fold_rule, fold};
pub use ir::{IrContent, IrNode};
pub use ontology::{EntityKindDef, Ontology, RelationType};
pub use optimize::optimize_budget;
pub use query::{Intent, QueryResult, parse_query};
pub use router::{
    AgentMode, CompileOptions, CompileResult, ContentScore, ContentType, Strategy,
    classify, compile_hybrid,
};

// ── compile() ─────────────────────────────────────────────────────────────

/// Top-level compilation entry point.
///
/// Parses `input` as a JSON array (array of objects), converts each object
/// into an AST `Record`, wraps them in a `Collection`, applies fold rules
/// (ontology-aware when an ontology is auto-detected), runs the budget
/// optimizer, and renders the output.
///
/// The `query` is parsed to extract intent and entities; the detected intent
/// influences which fold strategy is selected:
/// - `FailureReason` + detected entity → Filter to entity then keep context.
/// - `Count` → Aggregate.
/// - Ontology-detected input uses ontology fold rules.
/// - Otherwise falls back to `default_fold_rule`.
///
/// # Panics
///
/// Does not panic.  Returns an empty string if the input cannot be parsed.
pub fn compile(input: &str, query: &str, budget: u32) -> String {
    use query::{Intent, parse_query};
    use ontology::Ontology;

    // 1. Parse query.
    let parsed_query = parse_query(query);

    // 2. Parse JSON → AST.
    let node = match parse_json_to_ast(input) {
        Some(n) => n,
        None => return String::new(),
    };

    // 3. Choose fold rules: ontology-aware or default.
    let rules = if let Some(ont) = Ontology::detect(input) {
        // Use ontology fold rules based on collection size.
        let count = match &node {
            AstNode::Collection { count, .. } => *count,
            _ => 0,
        };

        // If intent is FailureReason and we have entity IDs, add a filter
        // for the specific entity before the ontology rules.
        if parsed_query.intent == Intent::FailureReason && !parsed_query.entities.is_empty() {
            // Build filter predicate matching any extracted entity ID
            let entity_filters: Vec<FoldOp> = parsed_query
                .entities
                .iter()
                .map(|id| {
                    FoldOp::Filter(Predicate::Contains("id".to_string(), id.clone()))
                })
                .collect();
            let mut ops = entity_filters;
            // If nothing matches, fallback to ontology rules (keep context).
            ops.extend_from_slice(ont.fold_rules_for_count(count as usize));
            ops
        } else if parsed_query.intent == Intent::Count {
            vec![FoldOp::Aggregate {
                group_by: vec!["status".to_string()],
                metrics: vec![AggMetric::Count],
            }]
        } else {
            ont.fold_rules_for_count(count as usize).to_vec()
        }
    } else {
        // No ontology detected → default rules.
        let mut base = default_fold_rule(&node);

        // Intent overrides for generic data.
        if parsed_query.intent == Intent::Count {
            base = vec![FoldOp::Aggregate {
                group_by: vec![],
                metrics: vec![AggMetric::Count],
            }];
        }
        base
    };

    let mut ir_node = fold(&node, &rules);

    // 4. Budget optimize.
    let mut nodes = vec![ir_node];
    optimize_budget(&mut nodes, budget);
    ir_node = nodes.remove(0);

    // 5. Render.
    ir_node.render()
}

// ── JSON → AST ────────────────────────────────────────────────────────────

/// Parse a JSON value into a typed AST node.
///
/// Supports:
/// - JSON object  → `Record`
/// - JSON array   → `Collection<Record>` if all items are objects
/// - Scalar       → `Text` (fallback)
pub fn parse_json_to_ast(input: &str) -> Option<AstNode> {
    let v: serde_json::Value = serde_json::from_str(input).ok()?;
    Some(json_value_to_ast(&v, "root"))
}

fn json_value_to_ast(v: &serde_json::Value, schema_name: &str) -> AstNode {
    match v {
        serde_json::Value::Array(arr) => {
            // Determine schema from first object.
            let schema = if let Some(serde_json::Value::Object(first)) = arr.first() {
                Schema::new(
                    schema_name,
                    first
                        .keys()
                        .map(|k| FieldDef::new(k.clone(), infer_field_type(first.get(k).unwrap()), false))
                        .collect(),
                )
            } else {
                Schema::new(schema_name, vec![])
            };

            let items: Vec<AstNode> = arr
                .iter()
                .map(|item| json_value_to_ast(item, schema_name))
                .collect();
            AstNode::collection(schema, items)
        }
        serde_json::Value::Object(map) => {
            let fields: Vec<(String, Value)> = map
                .iter()
                .map(|(k, v)| (k.clone(), json_to_value(v)))
                .collect();
            let schema = Schema::new(
                schema_name,
                fields
                    .iter()
                    .map(|(k, v)| FieldDef::new(k.clone(), infer_field_type_from_value(v), false))
                    .collect(),
            );
            AstNode::Record { schema, fields }
        }
        serde_json::Value::String(s) => AstNode::Text {
            content: std::sync::Arc::from(s.as_str()),
            sentences: vec![],
            entities_mentioned: vec![],
        },
        other => AstNode::Text {
            content: std::sync::Arc::from(other.to_string().as_str()),
            sentences: vec![],
            entities_mentioned: vec![],
        },
    }
}

fn json_to_value(v: &serde_json::Value) -> Value {
    match v {
        serde_json::Value::String(s) => Value::String(s.clone()),
        serde_json::Value::Number(n) => Value::Number(n.as_f64().unwrap_or(0.0)),
        serde_json::Value::Bool(b) => Value::Boolean(*b),
        serde_json::Value::Null => Value::Null,
        serde_json::Value::Array(arr) => {
            Value::List(arr.iter().map(json_to_value).collect())
        }
        serde_json::Value::Object(map) => {
            Value::Map(map.iter().map(|(k, v)| (k.clone(), json_to_value(v))).collect())
        }
    }
}

fn infer_field_type(v: &serde_json::Value) -> FieldType {
    match v {
        serde_json::Value::String(_) => FieldType::String,
        serde_json::Value::Number(_) => FieldType::Number,
        serde_json::Value::Bool(_) => FieldType::Boolean,
        serde_json::Value::Object(m) => FieldType::Nested(Box::new(Schema::new(
            "nested",
            m.keys().map(|k| FieldDef::new(k.clone(), FieldType::String, false)).collect(),
        ))),
        _ => FieldType::String,
    }
}

fn infer_field_type_from_value(v: &Value) -> FieldType {
    match v {
        Value::String(_) => FieldType::String,
        Value::Number(_) | Value::Float(_) => FieldType::Number,
        Value::Boolean(_) => FieldType::Boolean,
        Value::Map(_) => FieldType::Nested(Box::new(Schema::new("nested", vec![]))),
        _ => FieldType::String,
    }
}

// ── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    const TX_JSON: &str = r#"[
        {"id": "TX101", "amount": 1500.00, "status": "OK",   "merchant": "ACME"},
        {"id": "TX118", "amount":  200.00, "status": "FAIL", "merchant": "BETA"},
        {"id": "TX123", "amount": 8750.00, "status": "OK",   "merchant": "ACME"}
    ]"#;

    #[test]
    fn parse_json_array_gives_collection() {
        let node = parse_json_to_ast(TX_JSON).unwrap();
        match &node {
            AstNode::Collection { count, .. } => assert_eq!(*count, 3),
            other => panic!("expected Collection, got {:?}", other.kind_label()),
        }
    }

    #[test]
    fn parse_json_object_gives_record() {
        let input = r#"{"id": "TX101", "amount": 1500.0, "status": "OK"}"#;
        let node = parse_json_to_ast(input).unwrap();
        assert_eq!(node.kind_label(), "Record");
    }

    #[test]
    fn invalid_json_returns_empty() {
        let output = compile("not json", "", 1000);
        assert_eq!(output, "");
    }

    #[test]
    fn transaction_array_aggregated_output() {
        // Build a large collection (>100 items) → default rule → Aggregate.
        let items: Vec<serde_json::Value> = (0..120)
            .map(|i| {
                serde_json::json!({
                    "id": format!("TX{}", i),
                    "amount": (i as f64) * 100.0,
                    "status": if i % 3 == 0 { "FAIL" } else { "OK" }
                })
            })
            .collect();
        let input = serde_json::to_string(&items).unwrap();
        let output = compile(&input, "which transactions failed?", 10_000);
        // Should contain aggregation markers.
        assert!(!output.is_empty(), "output should not be empty");
        assert!(
            output.contains("count") || output.contains("[agg]") || output.contains("sum"),
            "large collection should be aggregated: {}",
            output
        );
    }

    #[test]
    fn spec_example_three_transactions() {
        // The three transactions from the spec: TX101, TX118, TX123.
        let output = compile(TX_JSON, "why did TX118 fail?", 10_000);
        assert!(!output.is_empty(), "should produce some output");
        // 3 items < 10 → Keep (default rule returns Keep for small collections).
        assert!(
            output.contains("TX101") || output.contains("TX118") || output.contains("TX123"),
            "spec transactions should appear in output: {}",
            output
        );
    }

    #[test]
    fn compile_with_tight_budget_reduces_tokens() {
        let items: Vec<serde_json::Value> = (0..50)
            .map(|i| serde_json::json!({"id": format!("TX{}", i), "amount": 1000, "status": "OK"}))
            .collect();
        let input = serde_json::to_string(&items).unwrap();
        let full_output = compile(&input, "", u32::MAX);
        let budget_output = compile(&input, "", 50);
        assert!(
            budget_output.len() <= full_output.len(),
            "tight budget should produce shorter output"
        );
    }

    #[test]
    fn full_pipeline_fold_optimize_render() {
        let node = parse_json_to_ast(TX_JSON).unwrap();
        // Manually run the pipeline.
        let rules = default_fold_rule(&node);
        let ir_node = fold(&node, &rules);
        let mut nodes = vec![ir_node];
        optimize_budget(&mut nodes, 10_000);
        let output = nodes[0].render();
        assert!(!output.is_empty());
    }

    // ── Query + Ontology integration tests ────────────────────────────────

    #[test]
    fn compile_with_query_parser() {
        // "Why did TX123 fail?" → FailureReason intent, entity TX123
        // The output should focus on (or at least include) TX123.
        let output = compile(TX_JSON, "Why did TX123 fail?", 10_000);
        assert!(!output.is_empty(), "should produce output");
        // TX123 entity filter may produce empty if no filter match,
        // so the ontology fallback should still return some content.
        // The transaction ontology is detected (id + status + amount present).
        // For 3 items (<=10), ontology default is Keep → all records visible.
        assert!(
            output.contains("TX123") || output.contains("TX101") || output.contains("TX118"),
            "output should contain transaction data: {}",
            output
        );
    }

    #[test]
    fn compile_code_ontology() {
        let _code_input = r#""#; // Use JSON string with code signals
        // Build a JSON array that looks like code (contains def/class signals in string values)
        let input = r#"[
            {"path": "auth.py", "content": "def login(user): pass\nclass Auth: pass", "language": "python"},
            {"path": "main.py", "content": "def main(): pass", "language": "python"}
        ]"#;
        let output = compile(input, "Show all functions", 10_000);
        // Code ontology detected → Project signatures/dependencies
        // JSON records don't have "signatures" field, so projection falls through to keep
        assert!(!output.is_empty(), "should produce output for code input");
    }

    #[test]
    fn compile_auto_detect_transactions_aggregated() {
        // >100 items with status/amount → auto-detect transactions → Aggregate by status
        let items: Vec<serde_json::Value> = (0..120)
            .map(|i| {
                serde_json::json!({
                    "id": format!("TX{}", i),
                    "amount": (i as f64) * 100.0,
                    "status": if i % 3 == 0 { "FAILED" } else { "SUCCESS" }
                })
            })
            .collect();
        let input = serde_json::to_string(&items).unwrap();
        let output = compile(&input, "Summarize all transactions", 10_000);
        assert!(!output.is_empty(), "should produce output");
        // With >100 items + transaction ontology detected → Aggregate by status
        assert!(
            output.contains("count") || output.contains("[agg]") || output.contains("sum"),
            "large transaction collection should be aggregated: {}",
            output
        );
    }
}
