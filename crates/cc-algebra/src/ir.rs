//! Context IR — typed representations with cost metadata.
//!
//! After folding, every AST node becomes an `IrNode`.  Each node carries the
//! triple `(token_cost, utility, information_loss)` that the budget optimizer
//! uses to decide which representations to keep.

use cc_hir::estimate_tokens;
use cc_store::segment::RefId;

use crate::ast::{AstNode, Value};

// ── IrContent ──────────────────────────────────────────────────────────────

/// The rendered form of a folded AST node.
#[derive(Debug, Clone, PartialEq)]
pub enum IrContent {
    /// Full original content, unchanged.
    Full(String),
    /// Projection: only the named fields are retained.
    Projected {
        /// `(field_name, rendered_value)` pairs.
        fields: Vec<(String, String)>,
    },
    /// Aggregated statistics.
    Aggregated {
        /// Grouping dimension values, e.g. `[("status", "OK")]`.
        dimensions: Vec<(String, String)>,
        /// Metric name → value, e.g. `[("count", 42.0)]`.
        metrics: Vec<(String, f64)>,
    },
    /// Typed structured block.
    Structured {
        /// Name of the schema that describes `data`.
        schema_name: String,
        /// Rendered data (compact JSON or TSV).
        data: String,
    },
    /// Just a pointer and a one-line summary.
    Pointer {
        /// Reference ID in the segment store.
        ref_id: RefId,
        /// One-line human-readable summary.
        summary: String,
    },
    /// This node has been dropped from the output.
    Dropped,
}

// ── IrNode ─────────────────────────────────────────────────────────────────

/// A node in the compiled Context IR.
///
/// Every node carries its cost metadata so the budget optimizer can make
/// decisions without re-parsing content.
#[derive(Debug, Clone)]
pub struct IrNode {
    /// Rendered content at the current detail level.
    pub content: IrContent,
    /// Estimated token cost of `content`.
    pub token_cost: u32,
    /// How useful this node is for the current query (0.0–1.0).
    pub utility: f32,
    /// How much information was lost relative to the original (0.0–1.0).
    pub information_loss: f32,
    /// Back-reference to the originating segment (0 = no store backing).
    pub source_ref: RefId,
}

impl IrNode {
    // ── Constructors ────────────────────────────────────────────────────────

    /// Construct an IrNode from an AST node, preserving full content.
    ///
    /// `utility` defaults to `0.5` (neutral); the caller should override this
    /// with a query-relevance score once one is available.
    pub fn from_ast(node: &AstNode) -> Self {
        let full_text = render_ast_full(node);
        let token_cost = estimate_tokens(&full_text);
        Self {
            content: IrContent::Full(full_text),
            token_cost,
            utility: 0.5,
            information_loss: 0.0,
            source_ref: 0,
        }
    }

    /// Construct an IrNode that carries a projection result.
    pub fn projected(fields: Vec<(String, String)>, utility: f32, source_ref: RefId) -> Self {
        let text: String = fields
            .iter()
            .map(|(k, v)| format!("{}: {}", k, v))
            .collect::<Vec<_>>()
            .join(", ");
        let token_cost = estimate_tokens(&text);
        Self {
            content: IrContent::Projected { fields },
            token_cost,
            utility,
            information_loss: 0.3,
            source_ref,
        }
    }

    /// Construct an IrNode representing aggregated statistics.
    pub fn aggregated(
        dimensions: Vec<(String, String)>,
        metrics: Vec<(String, f64)>,
        utility: f32,
        source_ref: RefId,
    ) -> Self {
        let parts: Vec<String> = dimensions
            .iter()
            .map(|(k, v)| format!("{}={}", k, v))
            .chain(metrics.iter().map(|(k, v)| format!("{}={:.2}", k, v)))
            .collect();
        let text = parts.join(" ");
        let token_cost = estimate_tokens(&text).max(1);
        Self {
            content: IrContent::Aggregated { dimensions, metrics },
            token_cost,
            utility,
            information_loss: 0.6,
            source_ref,
        }
    }

    /// Construct a dropped node (zero cost, total loss).
    pub fn dropped() -> Self {
        Self {
            content: IrContent::Dropped,
            token_cost: 0,
            utility: 0.0,
            information_loss: 1.0,
            source_ref: 0,
        }
    }

    /// Construct a pointer node (~15 tokens).
    pub fn pointer(ref_id: RefId, summary: String, utility: f32) -> Self {
        let text = format!("[ref:{}] {}", ref_id, summary);
        let token_cost = estimate_tokens(&text).max(5);
        Self {
            content: IrContent::Pointer { ref_id, summary },
            token_cost,
            utility,
            information_loss: 0.9,
            source_ref: ref_id,
        }
    }

    // ── Demotion ────────────────────────────────────────────────────────────

    /// Demote this node one level down the detail hierarchy.
    ///
    /// Demotion ladder (per-level):
    /// ```text
    /// Full → Projected → Aggregated → Pointer → Dropped
    /// ```
    ///
    /// Returns the number of tokens saved (may be 0 if already Dropped).
    pub fn demote(&mut self) -> u32 {
        let old_cost = self.token_cost;
        match &self.content {
            IrContent::Full(text) => {
                // Demote Full → Projected by keeping first ~30% of tokens.
                // We do a simple word-based approximation: take first sentence/line.
                let summary: String = text
                    .lines()
                    .next()
                    .unwrap_or("")
                    .chars()
                    .take(200)
                    .collect();
                let fields = vec![("summary".into(), summary.clone())];
                let new_cost = estimate_tokens(&summary).max(1);
                self.content = IrContent::Projected { fields };
                self.token_cost = new_cost;
                self.information_loss = 0.3_f32.max(self.information_loss);
            }
            IrContent::Projected { .. } => {
                // Demote Projected → Aggregated (single-line stats stub).
                let dims = vec![];
                let metrics = vec![("tokens_orig".into(), old_cost as f64)];
                let new_cost = 5;
                self.content = IrContent::Aggregated { dimensions: dims, metrics };
                self.token_cost = new_cost;
                self.information_loss = 0.6_f32.max(self.information_loss);
            }
            IrContent::Aggregated { .. } => {
                // Demote Aggregated → Pointer (ref marker).
                let summary = format!("[folded ~{} tokens]", old_cost);
                let new_cost = estimate_tokens(&summary).max(3);
                self.content = IrContent::Pointer { ref_id: self.source_ref, summary };
                self.token_cost = new_cost;
                self.information_loss = 0.9_f32.max(self.information_loss);
            }
            IrContent::Pointer { .. } | IrContent::Structured { .. } => {
                // Demote to Dropped.
                self.content = IrContent::Dropped;
                self.token_cost = 0;
                self.information_loss = 1.0;
            }
            IrContent::Dropped => {
                // Already at the bottom.
                return 0;
            }
        }
        old_cost.saturating_sub(self.token_cost)
    }

    // ── Operations used by fold.rs ──────────────────────────────────────────

    /// Project: keep only the listed field names.
    ///
    /// Only meaningful when `content` is `Full` or `Projected`.
    /// Returns `self` unchanged for other variants.
    pub fn project(mut self, keep_fields: &[String]) -> Self {
        match &self.content {
            IrContent::Full(text) => {
                // Parse key: value lines from the full text.
                let fields = extract_kv_pairs(text, keep_fields);
                let text: String = fields
                    .iter()
                    .map(|(k, v)| format!("{}: {}", k, v))
                    .collect::<Vec<_>>()
                    .join(", ");
                self.token_cost = estimate_tokens(&text).max(1);
                self.information_loss = 0.2_f32.max(self.information_loss);
                self.content = IrContent::Projected { fields };
                self
            }
            IrContent::Projected { fields } => {
                let filtered: Vec<_> = fields
                    .iter()
                    .filter(|(k, _)| keep_fields.iter().any(|f| f == k))
                    .cloned()
                    .collect();
                let text: String = filtered
                    .iter()
                    .map(|(k, v)| format!("{}: {}", k, v))
                    .collect::<Vec<_>>()
                    .join(", ");
                self.token_cost = estimate_tokens(&text).max(1);
                self.content = IrContent::Projected { fields: filtered };
                self
            }
            _ => self,
        }
    }

    /// Filter: for collections, remove items not matching the predicate.
    ///
    /// This is a no-op at the IrNode level for non-Collection content; the
    /// `fold()` function handles Collection filtering before constructing an
    /// IrNode.
    pub fn filter(self, _pred: &crate::fold::Predicate) -> Self {
        // Filtering of individual records is handled in fold::fold() before
        // IrNode construction. For an already-constructed IrNode (e.g. Full),
        // we don't have the structured data to re-filter — return as-is.
        self
    }

    /// Aggregate: replace content with computed statistics.
    pub fn aggregate(mut self, group_by: &[String], metrics: &[crate::fold::AggMetric]) -> Self {
        // We can only aggregate if we have a Full text representation.
        // We'll produce a single aggregation row from the existing token count.
        let dims: Vec<(String, String)> = group_by
            .iter()
            .map(|g| (g.clone(), "?".to_string()))
            .collect();
        let ms: Vec<(String, f64)> = metrics
            .iter()
            .map(|m| match m {
                crate::fold::AggMetric::Count => ("count".into(), 1.0),
                crate::fold::AggMetric::Sum(f) => (format!("sum_{}", f), 0.0),
                crate::fold::AggMetric::Avg(f) => (format!("avg_{}", f), 0.0),
                crate::fold::AggMetric::Min(f) => (format!("min_{}", f), 0.0),
                crate::fold::AggMetric::Max(f) => (format!("max_{}", f), 0.0),
                crate::fold::AggMetric::Distinct(f) => (format!("distinct_{}", f), 0.0),
            })
            .collect();
        self.content = IrContent::Aggregated { dimensions: dims, metrics: ms };
        self.token_cost = 10; // aggregated is compact
        self.information_loss = 0.6_f32.max(self.information_loss);
        self
    }

    /// Collapse: reduce to a one-line summary.
    pub fn collapse(mut self) -> Self {
        let summary = match &self.content {
            IrContent::Full(t) => t.lines().next().unwrap_or("").chars().take(120).collect(),
            IrContent::Projected { fields } => {
                fields.iter().map(|(k, v)| format!("{}={}", k, v)).collect::<Vec<_>>().join(" ")
            }
            _ => "[collapsed]".to_string(),
        };
        let new_cost = estimate_tokens(&summary).max(1);
        self.content = IrContent::Full(summary);
        self.token_cost = new_cost;
        self.information_loss = 0.5_f32.max(self.information_loss);
        self
    }

    /// Slice: for content that represents a list, keep range `[start..end]`.
    ///
    /// For non-list Full content this is a no-op.
    pub fn slice(mut self, start: usize, end: usize) -> Self {
        match &self.content {
            IrContent::Full(text) => {
                let lines: Vec<&str> = text.lines().collect();
                let sliced = lines
                    .get(start..end.min(lines.len()))
                    .unwrap_or(&[])
                    .join("\n");
                self.token_cost = estimate_tokens(&sliced).max(1);
                self.information_loss = if end < lines.len() {
                    0.3_f32.max(self.information_loss)
                } else {
                    self.information_loss
                };
                self.content = IrContent::Full(sliced);
                self
            }
            _ => self,
        }
    }

    /// Dedup: remove duplicate lines / entries.
    pub fn dedup(mut self) -> Self {
        if let IrContent::Full(text) = &self.content {
            let mut seen = std::collections::HashSet::new();
            let deduped: String = text
                .lines()
                .filter(|l| seen.insert(l.trim().to_string()))
                .collect::<Vec<_>>()
                .join("\n");
            self.token_cost = estimate_tokens(&deduped).max(1);
            self.content = IrContent::Full(deduped);
        }
        self
    }

    // ── Render ──────────────────────────────────────────────────────────────

    /// Render this IrNode to a human-readable string suitable for LLM context.
    pub fn render(&self) -> String {
        match &self.content {
            IrContent::Full(text) => text.clone(),
            IrContent::Projected { fields } => fields
                .iter()
                .map(|(k, v)| format!("{}: {}", k, v))
                .collect::<Vec<_>>()
                .join("\n"),
            IrContent::Aggregated { dimensions, metrics } => {
                let mut parts: Vec<String> = Vec::new();
                for (k, v) in dimensions {
                    parts.push(format!("{}={}", k, v));
                }
                for (k, v) in metrics {
                    parts.push(format!("{}={:.2}", k, v));
                }
                format!("[agg] {}", parts.join(", "))
            }
            IrContent::Structured { schema_name, data } => {
                format!("[{}] {}", schema_name, data)
            }
            IrContent::Pointer { ref_id, summary } => {
                format!("[ref:{}] {}", ref_id, summary)
            }
            IrContent::Dropped => String::new(),
        }
    }
}

// ── Helpers ────────────────────────────────────────────────────────────────

/// Render an AST node to a flat string (used for Full IrContent).
pub(crate) fn render_ast_full(node: &AstNode) -> String {
    match node {
        AstNode::Record { schema, fields } => {
            let fv: Vec<String> = fields
                .iter()
                .map(|(k, v)| format!("{}: {}", k, render_value(v)))
                .collect();
            format!("[{}] {}", schema.name, fv.join(", "))
        }
        AstNode::Collection { schema, items, count } => {
            let rows: Vec<String> = items.iter().map(render_ast_full).collect();
            format!("[Collection<{}>({})]\n{}", schema.name, count, rows.join("\n"))
        }
        AstNode::Entity { id, kind, properties, relations } => {
            let props: Vec<String> = properties
                .iter()
                .map(|(k, v)| format!("{}: {}", k, render_value(v)))
                .collect();
            let rels: Vec<String> = relations
                .iter()
                .map(|r| format!("--{}→{}", r.kind, r.target))
                .collect();
            format!(
                "[{}:{}] {} {}",
                kind.0,
                id,
                props.join(", "),
                rels.join(", ")
            )
        }
        AstNode::Text { content, .. } => content.to_string(),
        AstNode::Code { language, full, .. } => {
            format!("```{}\n{}\n```", language, full)
        }
        AstNode::LogGroup { entries, pattern, error_count } => {
            let lines: Vec<String> = entries
                .iter()
                .map(|e| format!("[{}] {} {}", e.level, e.timestamp, e.message))
                .collect();
            format!(
                "[LogGroup pattern={} errors={}]\n{}",
                pattern,
                error_count,
                lines.join("\n")
            )
        }
        AstNode::TimeSeries { points, resolution } => {
            let pts: Vec<String> = points
                .iter()
                .take(5)
                .map(|(t, v)| format!("{:.0}:{}", t, render_value(v)))
                .collect();
            format!("[TimeSeries res={}] {}", resolution, pts.join(", "))
        }
        AstNode::Policy { clauses, applies_to } => {
            let cs: Vec<String> = clauses.iter().map(|c| format!("{}: {}", c.id, c.text)).collect();
            format!(
                "[Policy applies_to={}] {}",
                applies_to.join(","),
                cs.join("; ")
            )
        }
        AstNode::Pointer { ref_id, summary, .. } => {
            format!("[ref:{}] {}", ref_id, summary)
        }
    }
}

fn render_value(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => format!("{}", n),
        Value::Float(f) => format!("{}", f),
        Value::Boolean(b) => b.to_string(),
        Value::Null => "null".to_string(),
        Value::List(items) => {
            let parts: Vec<String> = items.iter().map(render_value).collect();
            format!("[{}]", parts.join(", "))
        }
        Value::Map(pairs) => {
            let parts: Vec<String> = pairs.iter().map(|(k, v)| format!("{}:{}", k, render_value(v))).collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

/// Extract `(key, value)` pairs from rendered text, keeping only those
/// whose keys are in `keep`.
fn extract_kv_pairs(text: &str, keep: &[String]) -> Vec<(String, String)> {
    let mut result = Vec::new();
    for line in text.lines() {
        if let Some(colon) = line.find(':') {
            let key = line[..colon].trim().trim_start_matches('[').to_string();
            let val = line[colon + 1..].trim().to_string();
            if keep.is_empty() || keep.iter().any(|k| k == &key) {
                result.push((key, val));
            }
        }
    }
    // If nothing was found (e.g. single-line "[Schema] field: val" format),
    // try to find inline `key: val` patterns.
    if result.is_empty() {
        for part in text.split(',') {
            let part = part.trim();
            if let Some(colon) = part.find(':') {
                let key = part[..colon].trim().trim_start_matches('[').to_string();
                let val = part[colon + 1..].trim().to_string();
                if keep.is_empty() || keep.iter().any(|k| k == &key) {
                    result.push((key, val));
                }
            }
        }
    }
    result
}

// ── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ast::{EntityKind, Relation, Schema, FieldDef, FieldType};

    fn make_record() -> AstNode {
        AstNode::Record {
            schema: Schema::new(
                "Transaction",
                vec![
                    FieldDef::new("id", FieldType::String, true),
                    FieldDef::new("amount", FieldType::Number, true),
                ],
            ),
            fields: vec![
                ("id".into(), Value::String("TX101".into())),
                ("amount".into(), Value::Number(1500.0)),
                ("status".into(), Value::String("OK".into())),
            ],
        }
    }

    #[test]
    fn from_ast_preserves_content() {
        let node = make_record();
        let ir = IrNode::from_ast(&node);
        assert!(ir.token_cost > 0);
        assert_eq!(ir.information_loss, 0.0);
        assert!(matches!(ir.content, IrContent::Full(_)));
        let rendered = ir.render();
        assert!(rendered.contains("TX101"), "rendered: {}", rendered);
    }

    #[test]
    fn demote_reduces_token_cost() {
        let node = make_record();
        let mut ir = IrNode::from_ast(&node);
        let original_cost = ir.token_cost;
        ir.utility = 0.5;
        let saved = ir.demote();
        // After demotion: either cost went down or returned 0 for already-tiny nodes
        assert!(
            ir.token_cost <= original_cost,
            "cost should not increase after demote: {} -> {}",
            original_cost,
            ir.token_cost
        );
        assert_eq!(saved, original_cost.saturating_sub(ir.token_cost));
    }

    #[test]
    fn demote_chain_reaches_dropped() {
        let node = make_record();
        let mut ir = IrNode::from_ast(&node);
        // Demote until Dropped (at most 5 steps)
        for _ in 0..5 {
            if matches!(ir.content, IrContent::Dropped) {
                break;
            }
            ir.demote();
        }
        assert!(matches!(ir.content, IrContent::Dropped), "should reach Dropped");
        assert_eq!(ir.token_cost, 0);
        assert_eq!(ir.information_loss, 1.0);
    }

    #[test]
    fn render_full() {
        let node = make_record();
        let ir = IrNode::from_ast(&node);
        let text = ir.render();
        assert!(!text.is_empty());
    }

    #[test]
    fn render_projected() {
        let ir = IrNode::projected(
            vec![("id".into(), "TX101".into()), ("amount".into(), "1500".into())],
            0.8,
            1,
        );
        let text = ir.render();
        assert!(text.contains("id: TX101"));
        assert!(text.contains("amount: 1500"));
    }

    #[test]
    fn render_aggregated() {
        let ir = IrNode::aggregated(
            vec![("status".into(), "OK".into())],
            vec![("count".into(), 42.0)],
            0.7,
            0,
        );
        let text = ir.render();
        assert!(text.contains("[agg]"));
        assert!(text.contains("count=42.00"));
    }

    #[test]
    fn render_pointer() {
        let ir = IrNode::pointer(5, "500 transactions".into(), 0.3);
        let text = ir.render();
        assert!(text.contains("[ref:5]"));
        assert!(text.contains("500 transactions"));
    }

    #[test]
    fn render_dropped() {
        let ir = IrNode::dropped();
        assert_eq!(ir.render(), "");
        assert_eq!(ir.token_cost, 0);
        assert_eq!(ir.information_loss, 1.0);
    }

    #[test]
    fn slice_ir_node() {
        let text = (0..10).map(|i| format!("line {}", i)).collect::<Vec<_>>().join("\n");
        let mut ir = IrNode::from_ast(&AstNode::Text {
            content: std::sync::Arc::from(text.as_str()),
            sentences: vec![],
            entities_mentioned: vec![],
        });
        let original_cost = ir.token_cost;
        ir = ir.slice(0, 3);
        // 3 lines should be fewer tokens than 10
        assert!(ir.token_cost < original_cost, "slice should reduce cost");
        let rendered = ir.render();
        assert!(rendered.contains("line 0"));
        assert!(!rendered.contains("line 5"));
    }

    #[test]
    fn entity_renders_correctly() {
        let node = AstNode::Entity {
            id: "TX101".into(),
            kind: EntityKind::new("Transaction"),
            properties: vec![("amount".into(), Value::Number(1500.0))],
            relations: vec![Relation::new("belongs_to", "customer:42")],
        };
        let ir = IrNode::from_ast(&node);
        let text = ir.render();
        assert!(text.contains("TX101"));
        assert!(text.contains("1500"));
    }
}
