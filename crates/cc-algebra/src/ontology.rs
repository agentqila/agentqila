//! Pre-built domain ontologies for transactions, code, and logs.
//!
//! Ontologies describe the structure of a domain: entity kinds, relation
//! types, fold rules, and status vocabularies.  They are constructed
//! statically — no ML, no network.

use std::collections::HashMap;
use crate::fold::FoldOp;
use crate::fold::{AggMetric, Predicate};

// ── EntityKindDef ─────────────────────────────────────────────────────────

/// Definition of an entity kind within an ontology.
#[derive(Debug, Clone)]
pub struct EntityKindDef {
    /// Human-readable name (e.g. "Transaction").
    pub name: String,
    /// Regex-like id pattern used to detect instances (e.g. `TX\d+`).
    pub id_pattern: String,
    /// Relevant field names for this entity kind.
    pub fields: Vec<String>,
}

impl EntityKindDef {
    /// Create a new entity kind definition.
    pub fn new(name: &str, id_pattern: &str, fields: Vec<&str>) -> Self {
        Self {
            name: name.to_string(),
            id_pattern: id_pattern.to_string(),
            fields: fields.into_iter().map(str::to_string).collect(),
        }
    }
}

// ── RelationType ──────────────────────────────────────────────────────────

/// A typed relation between two entity kinds.
#[derive(Debug, Clone)]
pub struct RelationType {
    /// Relation name (e.g. "belongs_to").
    pub name: String,
    /// Source entity kind name.
    pub from: String,
    /// Target entity kind name.
    pub to: String,
}

impl RelationType {
    /// Create a new relation type.
    pub fn new(name: &str, from: &str, to: &str) -> Self {
        Self {
            name: name.to_string(),
            from: from.to_string(),
            to: to.to_string(),
        }
    }
}

// ── Ontology ──────────────────────────────────────────────────────────────

/// A domain ontology: entity kinds, relations, fold rules, and status vocab.
#[derive(Debug, Clone)]
pub struct Ontology {
    /// Ontology name (e.g. "transactions").
    pub name: String,
    /// Known entity kinds.
    pub entity_kinds: Vec<EntityKindDef>,
    /// Known relation types between entity kinds.
    pub relation_types: Vec<RelationType>,
    /// Fold rules keyed by trigger condition name.
    ///
    /// Keys are heuristic labels such as `">100"`, `">10"`, `"default"`.
    pub fold_rules: HashMap<String, Vec<FoldOp>>,
    /// Allowed status values for entity kinds.
    ///
    /// Keys are entity kind names (e.g. `"Transaction"`).
    pub status_values: HashMap<String, Vec<String>>,
}

impl Ontology {
    // ── Built-in ontologies ────────────────────────────────────────────

    /// Transactions ontology (payments, orders, invoices).
    ///
    /// Entity kinds: Transaction, Customer, Account, Policy.
    /// Relations: belongs_to, has_status, has_reason, governed_by.
    /// Status: SUCCESS, FAILED, REFUNDED, PENDING, CANCELLED.
    pub fn transactions() -> Self {
        let entity_kinds = vec![
            EntityKindDef::new("Transaction", r"TX\d+", vec!["id", "amount", "status", "merchant", "reason"]),
            EntityKindDef::new("Customer", r"CUST\d+", vec!["id", "name", "tier"]),
            EntityKindDef::new("Account", r"ACC\d+", vec!["id", "balance", "currency"]),
            EntityKindDef::new("Policy", r"POL\d+", vec!["id", "rule", "applies_to"]),
        ];

        let relation_types = vec![
            RelationType::new("belongs_to", "Transaction", "Customer"),
            RelationType::new("has_status", "Transaction", "Status"),
            RelationType::new("has_reason", "Transaction", "FailureReason"),
            RelationType::new("governed_by", "Transaction", "Policy"),
        ];

        let mut status_values = HashMap::new();
        status_values.insert(
            "Transaction".to_string(),
            vec![
                "SUCCESS".to_string(),
                "FAILED".to_string(),
                "REFUNDED".to_string(),
                "PENDING".to_string(),
                "CANCELLED".to_string(),
            ],
        );

        let mut fold_rules = HashMap::new();
        // >100 items: aggregate by status
        fold_rules.insert(
            ">100".to_string(),
            vec![FoldOp::Aggregate {
                group_by: vec!["status".to_string()],
                metrics: vec![AggMetric::Count, AggMetric::Sum("amount".to_string())],
            }],
        );
        // >10 items: project + slice
        fold_rules.insert(
            ">10".to_string(),
            vec![
                FoldOp::Project(vec!["id".to_string(), "status".to_string(), "amount".to_string()]),
                FoldOp::Slice(0, 10),
            ],
        );
        // default: keep
        fold_rules.insert("default".to_string(), vec![FoldOp::Keep]);

        Ontology {
            name: "transactions".to_string(),
            entity_kinds,
            relation_types,
            fold_rules,
            status_values,
        }
    }

    /// Code ontology (files, functions, classes, dependencies).
    ///
    /// Entity kinds: File, Function, Class.
    /// Relations: imports, calls, extends, contains.
    pub fn code() -> Self {
        let entity_kinds = vec![
            EntityKindDef::new("File", r"\.(rs|py|js|ts|go|java|cpp|c|h)$", vec!["path", "language", "lines"]),
            EntityKindDef::new("Function", r"fn |def |function ", vec!["name", "signature", "file"]),
            EntityKindDef::new("Class", r"class |struct ", vec!["name", "file", "methods"]),
        ];

        let relation_types = vec![
            RelationType::new("imports", "File", "File"),
            RelationType::new("calls", "Function", "Function"),
            RelationType::new("extends", "Class", "Class"),
            RelationType::new("contains", "File", "Function"),
        ];

        let status_values = HashMap::new();

        let mut fold_rules = HashMap::new();
        fold_rules.insert(
            "default".to_string(),
            vec![FoldOp::Project(vec!["signatures".to_string(), "dependencies".to_string()])],
        );

        Ontology {
            name: "code".to_string(),
            entity_kinds,
            relation_types,
            fold_rules,
            status_values,
        }
    }

    /// Logs ontology (entries, error patterns, services).
    ///
    /// Entity kinds: LogEntry, ErrorPattern, Service.
    /// Relations: caused_by, follows, emitted_by.
    pub fn logs() -> Self {
        let entity_kinds = vec![
            EntityKindDef::new("LogEntry", r"\d{4}-\d{2}-\d{2}", vec!["timestamp", "level", "message", "service"]),
            EntityKindDef::new("ErrorPattern", r"ERROR|WARN|FATAL", vec!["pattern", "count", "first_seen"]),
            EntityKindDef::new("Service", r"[a-z]+-service", vec!["name", "host", "port"]),
        ];

        let relation_types = vec![
            RelationType::new("caused_by", "LogEntry", "ErrorPattern"),
            RelationType::new("follows", "LogEntry", "LogEntry"),
            RelationType::new("emitted_by", "LogEntry", "Service"),
        ];

        let status_values = HashMap::new();

        let mut fold_rules = HashMap::new();
        fold_rules.insert(
            "default".to_string(),
            vec![
                FoldOp::Filter(Predicate::Contains("level".to_string(), "ERROR".to_string())),
                FoldOp::Slice(0, 10),
            ],
        );

        Ontology {
            name: "logs".to_string(),
            entity_kinds,
            relation_types,
            fold_rules,
            status_values,
        }
    }

    // ── Auto-detection ────────────────────────────────────────────────

    /// Auto-detect the best matching ontology from input content.
    ///
    /// Returns `None` if no ontology matches confidently.
    ///
    /// Detection heuristics:
    /// - **transactions**: JSON with "id", "status", "amount" fields.
    /// - **code**: content with "def ", "class ", "fn ", "function ".
    /// - **logs**: content with timestamps (YYYY-MM-DD) and log levels.
    pub fn detect(input: &str) -> Option<Self> {
        let lower = input.to_lowercase();

        // Score each ontology
        let mut tx_score: u32 = 0;
        let mut code_score: u32 = 0;
        let mut log_score: u32 = 0;

        // Transaction signals
        if lower.contains("\"status\"") || lower.contains("'status'") { tx_score += 2; }
        if lower.contains("\"amount\"") || lower.contains("'amount'") { tx_score += 2; }
        if lower.contains("\"id\"") && lower.contains("\"status\"") { tx_score += 3; }
        if lower.contains("\"merchant\"") || lower.contains("\"transaction\"") { tx_score += 2; }
        if lower.contains("failed") || lower.contains("success") || lower.contains("pending") { tx_score += 1; }
        // TX id pattern
        if input.contains("TX") && input.chars().skip_while(|c| *c != 'X').nth(1).map(|c| c.is_ascii_digit()).unwrap_or(false) {
            tx_score += 2;
        }

        // Code signals
        if input.contains("def ") { code_score += 3; }
        if input.contains("class ") { code_score += 3; }
        if input.contains("fn ") || input.contains("func ") { code_score += 2; }
        if input.contains("function ") { code_score += 2; }
        if input.contains("import ") || input.contains("require(") { code_score += 1; }
        if input.contains(".py") || input.contains(".rs") || input.contains(".js") { code_score += 1; }

        // Log signals
        // Timestamp pattern YYYY-MM-DD
        let has_timestamp = input.len() >= 10 && {
            let bytes = input.as_bytes();
            let mut found = false;
            for i in 0..input.len().saturating_sub(10) {
                if bytes[i].is_ascii_digit()
                    && bytes[i + 1].is_ascii_digit()
                    && bytes[i + 2].is_ascii_digit()
                    && bytes[i + 3].is_ascii_digit()
                    && bytes[i + 4] == b'-'
                    && bytes[i + 5].is_ascii_digit()
                    && bytes[i + 6].is_ascii_digit()
                    && bytes[i + 7] == b'-'
                    && bytes[i + 8].is_ascii_digit()
                    && bytes[i + 9].is_ascii_digit()
                {
                    found = true;
                    break;
                }
            }
            found
        };
        if has_timestamp { log_score += 3; }
        if input.contains("ERROR") || input.contains("WARN") || input.contains("INFO") { log_score += 2; }
        if input.contains("FATAL") || input.contains("DEBUG") { log_score += 1; }

        let max_score = tx_score.max(code_score).max(log_score);
        if max_score == 0 {
            return None;
        }

        if tx_score >= code_score && tx_score >= log_score && tx_score >= 2 {
            Some(Self::transactions())
        } else if code_score >= tx_score && code_score >= log_score && code_score >= 2 {
            Some(Self::code())
        } else if log_score >= tx_score && log_score >= code_score && log_score >= 2 {
            Some(Self::logs())
        } else {
            None
        }
    }

    /// Return the fold rules appropriate for a collection of the given size.
    pub fn fold_rules_for_count(&self, count: usize) -> &[FoldOp] {
        if count > 100 {
            if let Some(rules) = self.fold_rules.get(">100") {
                return rules;
            }
        }
        if count > 10 {
            if let Some(rules) = self.fold_rules.get(">10") {
                return rules;
            }
        }
        self.fold_rules.get("default").map(|v| v.as_slice()).unwrap_or(&[])
    }
}

// ── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detect_transactions() {
        let input = r#"[
            {"id": "TX001", "status": "SUCCESS", "amount": 100.0},
            {"id": "TX002", "status": "FAILED", "amount": 200.0}
        ]"#;
        let ontology = Ontology::detect(input);
        assert!(ontology.is_some(), "should detect transactions ontology");
        assert_eq!(ontology.unwrap().name, "transactions");
    }

    #[test]
    fn detect_code() {
        let input = r#"
def calculate_interest(principal, rate):
    return principal * rate

class Account:
    def __init__(self, balance):
        self.balance = balance
"#;
        let ontology = Ontology::detect(input);
        assert!(ontology.is_some(), "should detect code ontology");
        assert_eq!(ontology.unwrap().name, "code");
    }

    #[test]
    fn detect_logs() {
        let input = r#"
2026-09-27T10:00:00Z ERROR payment-service Failed to process payment
2026-09-27T10:00:01Z INFO  payment-service Retrying...
2026-09-27T10:00:02Z ERROR payment-service Timeout after 30s
"#;
        let ontology = Ontology::detect(input);
        assert!(ontology.is_some(), "should detect logs ontology");
        assert_eq!(ontology.unwrap().name, "logs");
    }

    #[test]
    fn detect_none_for_plain_text() {
        let input = "Hello world, this is a plain sentence with no signals.";
        let ontology = Ontology::detect(input);
        assert!(ontology.is_none(), "should not detect ontology for plain text");
    }

    #[test]
    fn transaction_fold_rules_large() {
        let ont = Ontology::transactions();
        let rules = ont.fold_rules_for_count(101);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Aggregate { .. })),
            ">100 items should use Aggregate rule, got: {:?}",
            rules
        );
    }

    #[test]
    fn transaction_fold_rules_medium() {
        let ont = Ontology::transactions();
        let rules = ont.fold_rules_for_count(50);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Project(_))),
            ">10 items should use Project rule"
        );
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Slice(_, _))),
            ">10 items should use Slice rule"
        );
    }

    #[test]
    fn transaction_fold_rules_small() {
        let ont = Ontology::transactions();
        let rules = ont.fold_rules_for_count(3);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Keep)),
            "<=10 items should use Keep rule"
        );
    }

    #[test]
    fn transaction_entity_kinds() {
        let ont = Ontology::transactions();
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Transaction"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Customer"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Account"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Policy"));
    }

    #[test]
    fn transaction_status_values() {
        let ont = Ontology::transactions();
        let statuses = ont.status_values.get("Transaction").expect("should have Transaction status values");
        assert!(statuses.contains(&"SUCCESS".to_string()));
        assert!(statuses.contains(&"FAILED".to_string()));
        assert!(statuses.contains(&"PENDING".to_string()));
    }

    #[test]
    fn code_entity_kinds() {
        let ont = Ontology::code();
        assert!(ont.entity_kinds.iter().any(|e| e.name == "File"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Function"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Class"));
    }

    #[test]
    fn logs_entity_kinds() {
        let ont = Ontology::logs();
        assert!(ont.entity_kinds.iter().any(|e| e.name == "LogEntry"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "ErrorPattern"));
        assert!(ont.entity_kinds.iter().any(|e| e.name == "Service"));
    }

    #[test]
    fn logs_fold_rules_filter_errors() {
        let ont = Ontology::logs();
        let rules = ont.fold_rules_for_count(5);
        assert!(
            rules.iter().any(|op| matches!(op, FoldOp::Filter(_))),
            "logs default rule should filter errors, got: {:?}",
            rules
        );
    }
}
