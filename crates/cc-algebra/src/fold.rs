//! Fold operators and execution engine.
//!
//! The fold algebra transforms typed AST nodes into IR nodes using a
//! sequence of typed operators.  Every operator is deterministic and
//! stateless: same node + same ops = same IR output.

use crate::ast::{AstNode, Value};
use crate::ir::{IrContent, IrNode};
use cc_hir::estimate_tokens;

// ── Predicate ──────────────────────────────────────────────────────────────

/// A boolean predicate used by `Filter`.
#[derive(Debug, Clone)]
pub enum Predicate {
    /// Field equals value.
    Eq(String, Value),
    /// Field not equal to value.
    Ne(String, Value),
    /// Field (numeric) greater than value.
    Gt(String, Value),
    /// Field (string) contains substring.
    Contains(String, String),
    /// Field (string) matches regex pattern.
    ///
    /// Currently implemented as substring match (no regex crate dependency).
    Matches(String, String),
    /// Both sub-predicates must hold.
    And(Box<Predicate>, Box<Predicate>),
    /// Either sub-predicate must hold.
    Or(Box<Predicate>, Box<Predicate>),
}

impl Predicate {
    /// Evaluate the predicate against an AST Record or Entity node.
    pub fn eval(&self, node: &AstNode) -> bool {
        match self {
            Predicate::Eq(field, expected) => {
                get_field(node, field).is_some_and(|v| values_eq(v, expected))
            }
            Predicate::Ne(field, expected) => {
                get_field(node, field).is_none_or(|v| !values_eq(v, expected))
            }
            Predicate::Gt(field, threshold) => {
                let fv = get_field(node, field).and_then(|v| v.as_f64());
                let tv = threshold.as_f64();
                match (fv, tv) {
                    (Some(f), Some(t)) => f > t,
                    _ => false,
                }
            }
            Predicate::Contains(field, substr) => {
                get_field(node, field)
                    .and_then(|v| v.as_str())
                    .is_some_and(|s| s.contains(substr.as_str()))
            }
            Predicate::Matches(field, pattern) => {
                // Substring match (avoids regex dependency).
                get_field(node, field)
                    .and_then(|v| v.as_str())
                    .is_some_and(|s| s.contains(pattern.as_str()))
            }
            Predicate::And(a, b) => a.eval(node) && b.eval(node),
            Predicate::Or(a, b) => a.eval(node) || b.eval(node),
        }
    }
}

// ── AggMetric ─────────────────────────────────────────────────────────────

/// Aggregation metric applied during an `Aggregate` fold operation.
#[derive(Debug, Clone)]
pub enum AggMetric {
    /// Count of items.
    Count,
    /// Sum of a numeric field.
    Sum(String),
    /// Average of a numeric field.
    Avg(String),
    /// Minimum of a numeric field.
    Min(String),
    /// Maximum of a numeric field.
    Max(String),
    /// Distinct value count for a field.
    Distinct(String),
}

// ── FoldOp ────────────────────────────────────────────────────────────────

/// A single fold operator.
///
/// Operators are applied left-to-right in a `Vec<FoldOp>`.
#[derive(Debug, Clone)]
pub enum FoldOp {
    /// Keep node as-is (identity).
    Keep,
    /// Remove entirely (zero tokens).
    Drop,
    /// Retain only the specified fields.
    Project(Vec<String>),
    /// Filter items in a Collection by predicate.
    Filter(Predicate),
    /// Aggregate a Collection into statistics.
    Aggregate {
        /// Fields to group by.
        group_by: Vec<String>,
        /// Metrics to compute.
        metrics: Vec<AggMetric>,
    },
    /// Collapse to a single-line summary.
    Collapse,
    /// Replace with a pointer to the store.
    Pointer,
    /// Expand a pointer back to content (no-op if no store backing).
    Expand,
    /// Keep items `start..end` of a Collection.
    Slice(usize, usize),
    /// Extract the subgraph N hops from a named entity.
    Subgraph {
        /// Entity ID to start from.
        entity: String,
        /// Number of relation hops.
        hops: u32,
    },
    /// Remove duplicate items.
    Dedup,
    /// Join two collections on a relation (not yet implemented — pass-through).
    Join {
        /// Name of the other collection.
        other: String,
        /// Relation type to join on.
        relation: String,
    },
}

// ── Default fold rules ─────────────────────────────────────────────────────

/// Return the default folding strategy for a given AST node.
///
/// These defaults are conservative: policies are never folded, large
/// collections are aggregated, code retains only signatures, etc.
pub fn default_fold_rule(node: &AstNode) -> Vec<FoldOp> {
    match node {
        AstNode::Collection { count, .. } if *count > 100 => vec![FoldOp::Aggregate {
            group_by: vec!["status".into()],
            metrics: vec![AggMetric::Count, AggMetric::Sum("amount".into())],
        }],
        AstNode::Collection { count, .. } if *count > 10 => vec![
            FoldOp::Project(vec!["id".into(), "status".into(), "amount".into()]),
            FoldOp::Slice(0, 5),
        ],
        AstNode::LogGroup { .. } => vec![
            FoldOp::Filter(Predicate::Contains("level".into(), "ERROR".into())),
            FoldOp::Slice(0, 10),
        ],
        AstNode::Code { .. } => {
            vec![FoldOp::Project(vec!["signatures".into(), "dependencies".into()])]
        }
        AstNode::Text { .. } => {
            vec![FoldOp::Filter(Predicate::Gt(
                "relevance".into(),
                Value::Float(0.3),
            ))]
        }
        AstNode::TimeSeries { points, .. } if points.len() > 100 => {
            vec![FoldOp::Aggregate {
                group_by: vec![],
                metrics: vec![
                    AggMetric::Min("value".into()),
                    AggMetric::Max("value".into()),
                    AggMetric::Avg("value".into()),
                ],
            }]
        }
        AstNode::Policy { .. } => vec![FoldOp::Keep],
        _ => vec![FoldOp::Keep],
    }
}

// ── Fold executor ─────────────────────────────────────────────────────────

/// Apply a sequence of fold operations to an AST node, producing an IR node.
///
/// This is the core of the fold algebra.  Operations are applied in order;
/// each modifies the current `IrNode`.
pub fn fold(node: &AstNode, ops: &[FoldOp]) -> IrNode {
    let mut result = node_to_ir_initial(node);

    for op in ops {
        result = match op {
            FoldOp::Keep => result,
            FoldOp::Drop => IrNode::dropped(),
            FoldOp::Project(fields) => project_ir(result, node, fields),
            FoldOp::Filter(pred) => filter_ir(result, node, pred),
            FoldOp::Aggregate { group_by, metrics } => {
                aggregate_ir(result, node, group_by, metrics)
            }
            FoldOp::Collapse => result.collapse(),
            FoldOp::Pointer => {
                let summary = first_line(&result.render());
                IrNode::pointer(result.source_ref, summary, result.utility)
            }
            FoldOp::Expand => result, // no store in this layer — pass-through
            FoldOp::Slice(start, end) => slice_ir(result, node, *start, *end),
            FoldOp::Dedup => result.dedup(),
            FoldOp::Subgraph { .. } => result, // pass-through (graph ops TBD)
            FoldOp::Join { .. } => result,     // pass-through
        };
    }

    result
}

// ── Internal helpers ───────────────────────────────────────────────────────

/// Build the initial IrNode from an AST node before any ops are applied.
///
/// For collections we build a structured representation rather than a flat
/// string so that subsequent Project / Filter / Aggregate can work on it.
fn node_to_ir_initial(node: &AstNode) -> IrNode {
    match node {
        AstNode::Collection { schema, items, count: _ } => {
            // Represent each item as a projected row.
            let rows: Vec<Vec<(String, String)>> = items
                .iter()
                .map(|item| match item {
                    AstNode::Record { fields, .. } => fields
                        .iter()
                        .map(|(k, v)| (k.clone(), render_value_str(v)))
                        .collect(),
                    AstNode::Entity { id, properties, .. } => {
                        let mut row: Vec<(String, String)> =
                            vec![("id".into(), id.clone())];
                        for (k, v) in properties {
                            row.push((k.clone(), render_value_str(v)));
                        }
                        row
                    }
                    other => vec![("_".into(), crate::ir::render_ast_full(other))],
                })
                .collect();

            // Flat text representation for token estimation.
            let text = rows
                .iter()
                .map(|r| r.iter().map(|(k, v)| format!("{}: {}", k, v)).collect::<Vec<_>>().join(", "))
                .collect::<Vec<_>>()
                .join("\n");

            let token_cost = estimate_tokens(&text).max(1);
            IrNode {
                content: IrContent::Structured {
                    schema_name: schema.name.clone(),
                    data: text,
                },
                token_cost,
                utility: 0.5,
                information_loss: 0.0,
                source_ref: 0,
            }
        }
        AstNode::LogGroup { entries, pattern: _, error_count: _ } => {
            // Represent as structured log text.
            let text = entries
                .iter()
                .map(|e| format!("[{}] {} {}", e.level, e.timestamp, e.message))
                .collect::<Vec<_>>()
                .join("\n");
            let token_cost = estimate_tokens(&text).max(1);
            IrNode {
                content: IrContent::Structured {
                    schema_name: "LogGroup".into(),
                    data: text,
                },
                token_cost,
                utility: 0.5,
                information_loss: 0.0,
                source_ref: 0,
            }
        }
        _ => IrNode::from_ast(node),
    }
}

/// Apply Project to an AST node, keeping only the specified field names.
///
/// Works directly on structured AST data to avoid parsing rendered text.
fn project_ir(ir: IrNode, original: &AstNode, keep_fields: &[String]) -> IrNode {
    match original {
        AstNode::Record { schema: _, fields } => {
            let projected: Vec<(String, String)> = fields
                .iter()
                .filter(|(k, _)| keep_fields.is_empty() || keep_fields.iter().any(|f| f == k))
                .map(|(k, v)| (k.clone(), render_value_str(v)))
                .collect();
            let text = projected
                .iter()
                .map(|(k, v)| format!("{}: {}", k, v))
                .collect::<Vec<_>>()
                .join(", ");
            let token_cost = estimate_tokens(&text).max(1);
            IrNode {
                content: IrContent::Projected { fields: projected },
                token_cost,
                utility: ir.utility,
                information_loss: 0.2_f32.max(ir.information_loss),
                source_ref: ir.source_ref,
            }
        }
        AstNode::Collection { schema, items, .. } => {
            // Project each item in the collection.
            let rows: Vec<String> = items
                .iter()
                .map(|item| {
                    if let AstNode::Record { fields, .. } = item {
                        fields
                            .iter()
                            .filter(|(k, _)| keep_fields.is_empty() || keep_fields.iter().any(|f| f == k))
                            .map(|(k, v)| format!("{}: {}", k, render_value_str(v)))
                            .collect::<Vec<_>>()
                            .join(", ")
                    } else {
                        crate::ir::render_ast_full(item)
                    }
                })
                .collect();
            let data = rows.join("\n");
            let token_cost = estimate_tokens(&data).max(1);
            IrNode {
                content: IrContent::Structured {
                    schema_name: schema.name.clone(),
                    data,
                },
                token_cost,
                utility: ir.utility,
                information_loss: 0.2_f32.max(ir.information_loss),
                source_ref: ir.source_ref,
            }
        }
        AstNode::Code { language, signatures, dependencies, full } => {
            // Code project: keep signatures and/or dependencies.
            let mut parts: Vec<String> = Vec::new();
            if keep_fields.iter().any(|f| f == "signatures") {
                for sig in signatures {
                    parts.push(format!("sig: {}", sig.text));
                }
            }
            if keep_fields.iter().any(|f| f == "dependencies") {
                for dep in dependencies {
                    parts.push(format!("dep: {}", dep));
                }
            }
            let data = if parts.is_empty() { full.to_string() } else { parts.join("\n") };
            let token_cost = estimate_tokens(&data).max(1);
            IrNode {
                content: IrContent::Structured {
                    schema_name: format!("Code<{}>", language),
                    data,
                },
                token_cost,
                utility: ir.utility,
                information_loss: if parts.is_empty() { 0.0 } else { 0.4 },
                source_ref: ir.source_ref,
            }
        }
        _ => ir.project(keep_fields),
    }
}

/// Apply a filter predicate to a Collection-backed IrNode.
///
/// For other content types the filter is a no-op (pass-through).
fn filter_ir(ir: IrNode, original: &AstNode, pred: &Predicate) -> IrNode {
    match original {
        AstNode::Collection { schema, items, .. } => {
            let filtered: Vec<&AstNode> =
                items.iter().filter(|item| pred.eval(item)).collect();

            let rows_text = filtered
                .iter()
                .map(|item| match item {
                    AstNode::Record { fields, .. } => fields
                        .iter()
                        .map(|(k, v)| format!("{}: {}", k, render_value_str(v)))
                        .collect::<Vec<_>>()
                        .join(", "),
                    other => crate::ir::render_ast_full(other),
                })
                .collect::<Vec<_>>()
                .join("\n");

            let token_cost = estimate_tokens(&rows_text).max(1);
            IrNode {
                content: IrContent::Structured {
                    schema_name: schema.name.clone(),
                    data: rows_text,
                },
                token_cost,
                utility: ir.utility,
                information_loss: if filtered.len() < items.len() { 0.2 } else { 0.0 },
                source_ref: ir.source_ref,
            }
        }
        AstNode::LogGroup { entries, .. } => {
            // Filter log entries.
            let filtered: Vec<String> = entries
                .iter()
                .filter(|e| {
                    let fake_node = AstNode::Record {
                        schema: crate::ast::Schema::new("log", vec![]),
                        fields: vec![
                            ("level".into(), Value::String(e.level.clone())),
                            ("message".into(), Value::String(e.message.clone())),
                            ("timestamp".into(), Value::String(e.timestamp.clone())),
                        ],
                    };
                    pred.eval(&fake_node)
                })
                .map(|e| format!("[{}] {} {}", e.level, e.timestamp, e.message))
                .collect();
            let data = filtered.join("\n");
            let token_cost = estimate_tokens(&data).max(1);
            IrNode {
                content: IrContent::Structured {
                    schema_name: "LogGroup".into(),
                    data,
                },
                token_cost,
                utility: ir.utility,
                information_loss: 0.2,
                source_ref: ir.source_ref,
            }
        }
        AstNode::Text { sentences, .. } => {
            // Filter sentences by relevance or other predicate.
            let kept: Vec<String> = sentences
                .iter()
                .filter(|s| {
                    let fake_node = AstNode::Record {
                        schema: crate::ast::Schema::new("sentence", vec![]),
                        fields: vec![
                            ("relevance".into(), Value::Float(s.relevance as f64)),
                            ("text".into(), Value::String(s.text.clone())),
                        ],
                    };
                    pred.eval(&fake_node)
                })
                .map(|s| s.text.clone())
                .collect();
            let data = kept.join(" ");
            let token_cost = estimate_tokens(&data).max(1);
            IrNode {
                content: IrContent::Full(data),
                token_cost,
                utility: ir.utility,
                information_loss: if kept.is_empty() { 1.0 } else { 0.3 },
                source_ref: ir.source_ref,
            }
        }
        _ => ir,
    }
}

/// Apply Aggregate to a Collection node, computing statistics over its items.
fn aggregate_ir(
    ir: IrNode,
    original: &AstNode,
    group_by: &[String],
    metrics: &[AggMetric],
) -> IrNode {
    let items: &Vec<AstNode> = match original {
        AstNode::Collection { items, .. } => items,
        AstNode::TimeSeries { points, .. } => {
            // Time series: compute stats over point values.
            let values: Vec<f64> = points
                .iter()
                .filter_map(|(_, v)| v.as_f64())
                .collect();
            let count = values.len() as f64;
            let sum: f64 = values.iter().sum();
            let min = values.iter().cloned().fold(f64::INFINITY, f64::min);
            let max = values.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
            let avg = if count > 0.0 { sum / count } else { 0.0 };
            let ms: Vec<(String, f64)> = metrics
                .iter()
                .map(|m| match m {
                    AggMetric::Count => ("count".into(), count),
                    AggMetric::Sum(_) => ("sum".into(), sum),
                    AggMetric::Min(_) => ("min".into(), min),
                    AggMetric::Max(_) => ("max".into(), max),
                    AggMetric::Avg(_) => ("avg".into(), avg),
                    AggMetric::Distinct(_) => ("distinct".into(), count),
                })
                .collect();
            return IrNode::aggregated(vec![], ms, ir.utility, ir.source_ref);
        }
        _ => {
            // Not a collection — apply the IrNode-level aggregate.
            return ir.aggregate(group_by, metrics);
        }
    };

    // Group items.
    if group_by.is_empty() {
        // No grouping: produce a single aggregate row.
        let agg_row = compute_aggregate(items, &[], metrics);
        let ms: Vec<(String, f64)> = agg_row;
        return IrNode::aggregated(vec![], ms, ir.utility, ir.source_ref);
    }

    // With grouping: one row per distinct group value.
    let mut groups: std::collections::HashMap<String, Vec<&AstNode>> =
        std::collections::HashMap::new();
    for item in items {
        let key = group_by
            .iter()
            .map(|g| {
                get_field(item, g)
                    .and_then(|v| v.as_str().map(str::to_string).or_else(|| v.as_f64().map(|n| n.to_string())))
                    .unwrap_or_else(|| "?".into())
            })
            .collect::<Vec<_>>()
            .join("|");
        groups.entry(key).or_default().push(item);
    }

    // Sort groups for deterministic output.
    let mut group_keys: Vec<String> = groups.keys().cloned().collect();
    group_keys.sort();

    let mut all_dims: Vec<(String, String)> = Vec::new();
    let mut all_metrics: Vec<(String, f64)> = Vec::new();

    for key in &group_keys {
        let group_items = &groups[key];
        // Convert back to owned Vec for the helper.
        let owned: Vec<AstNode> = group_items.iter().map(|n| (*n).clone()).collect();
        let ms = compute_aggregate(&owned, group_by, metrics);
        // Add group key dimension.
        for (i, g) in group_by.iter().enumerate() {
            let val = key.split('|').nth(i).unwrap_or("?");
            all_dims.push((g.clone(), val.to_string()));
        }
        all_metrics.extend(ms);
    }

    IrNode::aggregated(all_dims, all_metrics, ir.utility, ir.source_ref)
}

/// Compute aggregate metrics over a slice of items.
fn compute_aggregate(items: &[AstNode], _group_by: &[String], metrics: &[AggMetric]) -> Vec<(String, f64)> {
    metrics
        .iter()
        .map(|m| match m {
            AggMetric::Count => ("count".into(), items.len() as f64),
            AggMetric::Sum(field) => {
                let sum: f64 = items
                    .iter()
                    .filter_map(|n| get_field(n, field))
                    .filter_map(|v| v.as_f64())
                    .sum();
                (format!("sum_{}", field), sum)
            }
            AggMetric::Avg(field) => {
                let vals: Vec<f64> = items
                    .iter()
                    .filter_map(|n| get_field(n, field))
                    .filter_map(|v| v.as_f64())
                    .collect();
                let avg = if vals.is_empty() { 0.0 } else { vals.iter().sum::<f64>() / vals.len() as f64 };
                (format!("avg_{}", field), avg)
            }
            AggMetric::Min(field) => {
                let min = items
                    .iter()
                    .filter_map(|n| get_field(n, field))
                    .filter_map(|v| v.as_f64())
                    .fold(f64::INFINITY, f64::min);
                let min = if min.is_infinite() { 0.0 } else { min };
                (format!("min_{}", field), min)
            }
            AggMetric::Max(field) => {
                let max = items
                    .iter()
                    .filter_map(|n| get_field(n, field))
                    .filter_map(|v| v.as_f64())
                    .fold(f64::NEG_INFINITY, f64::max);
                let max = if max.is_infinite() { 0.0 } else { max };
                (format!("max_{}", field), max)
            }
            AggMetric::Distinct(field) => {
                let mut seen = std::collections::HashSet::new();
                for item in items {
                    if let Some(v) = get_field(item, field) {
                        if let Some(s) = v.as_str() {
                            seen.insert(s.to_string());
                        } else if let Some(n) = v.as_f64() {
                            seen.insert(n.to_string());
                        }
                    }
                }
                (format!("distinct_{}", field), seen.len() as f64)
            }
        })
        .collect()
}

/// Apply Slice to a Collection: keep items `start..end`.
fn slice_ir(ir: IrNode, original: &AstNode, start: usize, end: usize) -> IrNode {
    match original {
        AstNode::Collection { schema, items, .. } => {
            let sliced: Vec<&AstNode> = items
                .iter()
                .skip(start)
                .take(end.saturating_sub(start))
                .collect();
            let rows_text = sliced
                .iter()
                .map(|item| match item {
                    AstNode::Record { fields, .. } => fields
                        .iter()
                        .map(|(k, v)| format!("{}: {}", k, render_value_str(v)))
                        .collect::<Vec<_>>()
                        .join(", "),
                    other => crate::ir::render_ast_full(other),
                })
                .collect::<Vec<_>>()
                .join("\n");
            let token_cost = estimate_tokens(&rows_text).max(1);
            let loss = if sliced.len() < items.len() { 0.3 } else { 0.0 };
            IrNode {
                content: IrContent::Structured {
                    schema_name: schema.name.clone(),
                    data: rows_text,
                },
                token_cost,
                utility: ir.utility,
                information_loss: loss,
                source_ref: ir.source_ref,
            }
        }
        _ => ir.slice(start, end),
    }
}

// ── Small utilities ─────────────────────────────────────────────────────────

/// Retrieve a named field value from a Record or Entity node.
pub(crate) fn get_field<'a>(node: &'a AstNode, field: &str) -> Option<&'a Value> {
    match node {
        AstNode::Record { fields, .. } => {
            fields.iter().find(|(k, _)| k == field).map(|(_, v)| v)
        }
        AstNode::Entity { id: _, properties, .. } => {
            if field == "id" {
                // Entity id as a string value — need to return a reference,
                // but we don't store a Value for it. Return None; callers
                // that need entity ids should use Entity::id directly.
                None
            } else {
                properties.iter().find(|(k, _)| k == field).map(|(_, v)| v)
            }
        }
        _ => None,
    }
}

/// Render a `Value` to a compact string.
pub(crate) fn render_value_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if n.fract() == 0.0 { format!("{}", *n as i64) } else { format!("{:.2}", n) }
        }
        Value::Float(f) => {
            if f.fract() == 0.0 { format!("{}", *f as i64) } else { format!("{:.2}", f) }
        }
        Value::Boolean(b) => b.to_string(),
        Value::Null => "null".to_string(),
        Value::List(items) => {
            format!("[{}]", items.iter().map(render_value_str).collect::<Vec<_>>().join(","))
        }
        Value::Map(pairs) => {
            format!(
                "{{{}}}",
                pairs.iter().map(|(k, v)| format!("{}:{}", k, render_value_str(v))).collect::<Vec<_>>().join(",")
            )
        }
    }
}

fn values_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::String(x), Value::String(y)) => x == y,
        (Value::Number(x), Value::Number(y)) => (x - y).abs() < f64::EPSILON,
        (Value::Float(x), Value::Float(y)) => (x - y).abs() < f64::EPSILON,
        (Value::Number(x), Value::Float(y)) | (Value::Float(y), Value::Number(x)) => {
            (x - y).abs() < f64::EPSILON
        }
        (Value::Boolean(x), Value::Boolean(y)) => x == y,
        (Value::Null, Value::Null) => true,
        _ => false,
    }
}

fn first_line(s: &str) -> String {
    s.lines().next().unwrap_or("").chars().take(120).collect()
}

// ── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ast::{
        Clause, FieldDef, FieldType, LogEntry, Schema, Signature,
    };
    use std::sync::Arc;

    fn make_tx(id: &str, amount: f64, status: &str) -> AstNode {
        AstNode::Record {
            schema: Schema::new(
                "Transaction",
                vec![
                    FieldDef::new("id", FieldType::String, true),
                    FieldDef::new("amount", FieldType::Number, true),
                    FieldDef::new("status", FieldType::String, false),
                ],
            ),
            fields: vec![
                ("id".into(), Value::String(id.into())),
                ("amount".into(), Value::Number(amount)),
                ("status".into(), Value::String(status.into())),
            ],
        }
    }

    fn make_collection(items: Vec<AstNode>) -> AstNode {
        let schema = Schema::new(
            "Transaction",
            vec![
                FieldDef::new("id", FieldType::String, true),
                FieldDef::new("amount", FieldType::Number, true),
                FieldDef::new("status", FieldType::String, false),
            ],
        );
        AstNode::collection(schema, items)
    }

    // ── Keep ────────────────────────────────────────────────────────────────

    #[test]
    fn keep_returns_same_node() {
        let node = make_tx("TX101", 1500.0, "OK");
        let ir = fold(&node, &[FoldOp::Keep]);
        // Information loss must be zero for a Keep.
        assert_eq!(ir.information_loss, 0.0);
        assert!(ir.token_cost > 0);
        let rendered = ir.render();
        assert!(rendered.contains("TX101"), "rendered: {}", rendered);
    }

    // ── Drop ─────────────────────────────────────────────────────────────

    #[test]
    fn drop_produces_zero_tokens() {
        let node = make_tx("TX101", 1500.0, "OK");
        let ir = fold(&node, &[FoldOp::Drop]);
        assert_eq!(ir.token_cost, 0);
        assert_eq!(ir.render(), "");
        assert_eq!(ir.information_loss, 1.0);
    }

    // ── Project ───────────────────────────────────────────────────────────

    #[test]
    fn project_keeps_only_named_fields() {
        let node = make_tx("TX101", 1500.0, "OK");
        let ir = fold(&node, &[FoldOp::Project(vec!["id".into(), "amount".into()])]);
        let rendered = ir.render();
        assert!(rendered.contains("id"), "should have id: {}", rendered);
        assert!(rendered.contains("TX101"));
        assert!(!rendered.contains("status"), "status should be projected out: {}", rendered);
    }

    // ── Filter ────────────────────────────────────────────────────────────

    #[test]
    fn filter_on_collection_keeps_matching_items() {
        let items = vec![
            make_tx("TX1", 100.0, "OK"),
            make_tx("TX2", 200.0, "FAIL"),
            make_tx("TX3", 300.0, "OK"),
        ];
        let coll = make_collection(items);
        let pred = Predicate::Eq("status".into(), Value::String("OK".into()));
        let ir = fold(&coll, &[FoldOp::Filter(pred)]);
        let rendered = ir.render();
        assert!(rendered.contains("TX1"), "TX1 (OK) should be kept: {}", rendered);
        assert!(rendered.contains("TX3"), "TX3 (OK) should be kept: {}", rendered);
        assert!(!rendered.contains("TX2"), "TX2 (FAIL) should be filtered out: {}", rendered);
    }

    #[test]
    fn filter_ne_predicate() {
        let items = vec![make_tx("TX1", 100.0, "OK"), make_tx("TX2", 200.0, "FAIL")];
        let coll = make_collection(items);
        let pred = Predicate::Ne("status".into(), Value::String("OK".into()));
        let ir = fold(&coll, &[FoldOp::Filter(pred)]);
        let rendered = ir.render();
        assert!(!rendered.contains("TX1"), "TX1 (OK) should be filtered out");
        assert!(rendered.contains("TX2"), "TX2 (FAIL) should be kept");
    }

    #[test]
    fn filter_gt_predicate() {
        let items = vec![
            make_tx("TX1", 50.0, "OK"),
            make_tx("TX2", 500.0, "OK"),
            make_tx("TX3", 1000.0, "OK"),
        ];
        let coll = make_collection(items);
        let pred = Predicate::Gt("amount".into(), Value::Number(200.0));
        let ir = fold(&coll, &[FoldOp::Filter(pred)]);
        let rendered = ir.render();
        assert!(!rendered.contains("TX1"), "TX1 (amount=50) should be filtered");
        assert!(rendered.contains("TX2"), "TX2 (amount=500) should be kept");
        assert!(rendered.contains("TX3"), "TX3 (amount=1000) should be kept");
    }

    // ── Aggregate ─────────────────────────────────────────────────────────

    #[test]
    fn aggregate_produces_count_and_sum() {
        let items = (0..5)
            .map(|i| make_tx(&format!("TX{}", i), 100.0 * (i + 1) as f64, "OK"))
            .collect();
        let coll = make_collection(items);
        let ir = fold(
            &coll,
            &[FoldOp::Aggregate {
                group_by: vec![],
                metrics: vec![AggMetric::Count, AggMetric::Sum("amount".into())],
            }],
        );
        let rendered = ir.render();
        // count = 5, sum = 100+200+300+400+500 = 1500
        assert!(rendered.contains("count=5.00"), "expected count=5.00 in: {}", rendered);
        assert!(rendered.contains("sum_amount=1500.00"), "expected sum in: {}", rendered);
    }

    #[test]
    fn aggregate_with_group_by() {
        let items = vec![
            make_tx("TX1", 100.0, "OK"),
            make_tx("TX2", 200.0, "FAIL"),
            make_tx("TX3", 300.0, "OK"),
        ];
        let coll = make_collection(items);
        let ir = fold(
            &coll,
            &[FoldOp::Aggregate {
                group_by: vec!["status".into()],
                metrics: vec![AggMetric::Count],
            }],
        );
        let rendered = ir.render();
        // Should have two groups: OK (2), FAIL (1).
        assert!(rendered.contains("count="), "expected count in: {}", rendered);
    }

    // ── Slice ─────────────────────────────────────────────────────────────

    #[test]
    fn slice_keeps_range() {
        let items = (0..10).map(|i| make_tx(&format!("TX{}", i), 100.0, "OK")).collect();
        let coll = make_collection(items);
        let ir = fold(&coll, &[FoldOp::Slice(0, 3)]);
        let rendered = ir.render();
        assert!(rendered.contains("TX0"));
        assert!(rendered.contains("TX2"));
        // TX5 should not be in the slice 0..3
        assert!(!rendered.contains("TX5"), "TX5 should be sliced out: {}", rendered);
    }

    // ── Dedup ─────────────────────────────────────────────────────────────

    #[test]
    fn dedup_removes_duplicate_lines() {
        let text = "line one\nline one\nline two\nline two\nline three";
        let node = AstNode::Text {
            content: Arc::from(text),
            sentences: vec![],
            entities_mentioned: vec![],
        };
        let ir = fold(&node, &[FoldOp::Dedup]);
        let rendered = ir.render();
        // Should not have duplicate lines.
        let line_count = rendered.lines().count();
        assert!(line_count <= 3, "expected deduplication, got {} lines: {}", line_count, rendered);
    }

    // ── default_fold_rule ─────────────────────────────────────────────────

    #[test]
    fn default_rule_large_collection_returns_aggregate() {
        let items: Vec<AstNode> = (0..150)
            .map(|i| make_tx(&format!("TX{}", i), 100.0, "OK"))
            .collect();
        let coll = AstNode::collection(
            Schema::new("Transaction", vec![]),
            items,
        );
        let rules = default_fold_rule(&coll);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Aggregate { .. })),
            "expected Aggregate for >100 items, got: {:?}",
            rules
        );
    }

    #[test]
    fn default_rule_medium_collection_returns_project_slice() {
        let items: Vec<AstNode> = (0..50)
            .map(|i| make_tx(&format!("TX{}", i), 100.0, "OK"))
            .collect();
        let coll = AstNode::collection(
            Schema::new("Transaction", vec![]),
            items,
        );
        let rules = default_fold_rule(&coll);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Project(_))),
            "expected Project for 10-100 items"
        );
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Slice(_, _))),
            "expected Slice for 10-100 items"
        );
    }

    #[test]
    fn default_rule_policy_keeps() {
        let node = AstNode::Policy {
            clauses: vec![Clause { id: "P1".into(), text: "No refunds.".into() }],
            applies_to: vec![],
        };
        let rules = default_fold_rule(&node);
        assert!(rules.iter().any(|op| matches!(op, FoldOp::Keep)));
    }

    #[test]
    fn default_rule_log_group_filters_errors() {
        let node = AstNode::LogGroup {
            entries: vec![],
            pattern: "".into(),
            error_count: 3,
        };
        let rules = default_fold_rule(&node);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Filter(_))),
            "LogGroup should filter to errors"
        );
    }

    #[test]
    fn default_rule_code_projects_signatures() {
        let node = AstNode::Code {
            language: "rust".into(),
            signatures: vec![Signature { text: "fn foo()".into(), line: 1 }],
            dependencies: vec![],
            full: Arc::from("fn foo() {}"),
        };
        let rules = default_fold_rule(&node);
        assert!(rules.iter().any(|op| matches!(op, FoldOp::Project(_))));
    }

    // ── Compose ───────────────────────────────────────────────────────────

    #[test]
    fn compose_project_then_drop() {
        let node = make_tx("TX1", 100.0, "OK");
        let ir = fold(&node, &[FoldOp::Project(vec!["id".into()]), FoldOp::Drop]);
        assert_eq!(ir.token_cost, 0);
        assert_eq!(ir.render(), "");
    }

    // ── Log filtering ─────────────────────────────────────────────────────

    #[test]
    fn log_filter_keeps_errors() {
        let node = AstNode::LogGroup {
            entries: vec![
                LogEntry {
                    timestamp: "2026-09-29T10:00:00Z".into(),
                    level: "INFO".into(),
                    message: "started".into(),
                },
                LogEntry {
                    timestamp: "2026-09-29T10:00:01Z".into(),
                    level: "ERROR".into(),
                    message: "payment failed".into(),
                },
                LogEntry {
                    timestamp: "2026-09-29T10:00:02Z".into(),
                    level: "INFO".into(),
                    message: "retrying".into(),
                },
            ],
            pattern: "*".into(),
            error_count: 1,
        };
        let ir = fold(
            &node,
            &[FoldOp::Filter(Predicate::Contains("level".into(), "ERROR".into()))],
        );
        let rendered = ir.render();
        assert!(rendered.contains("payment failed"), "expected error entry: {}", rendered);
        assert!(!rendered.contains("started"), "INFO entries should be filtered");
        assert!(!rendered.contains("retrying"), "INFO entries should be filtered");
    }

    // ── Time series aggregation ─────────────────────────────────────────

    #[test]
    fn time_series_aggregate() {
        let points: Vec<(f64, Value)> = (0..200)
            .map(|i| (i as f64 * 60.0, Value::Number(i as f64 * 10.0)))
            .collect();
        let node = AstNode::TimeSeries { points, resolution: "1m".into() };
        let rules = default_fold_rule(&node);
        let ir = fold(&node, &rules);
        let rendered = ir.render();
        assert!(rendered.contains("[agg]"), "expected aggregated output: {}", rendered);
    }
}
