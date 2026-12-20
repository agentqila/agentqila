//! Context AST — structured representation of meaning.
//!
//! An overlay on the SemanticTree that represents content as goals,
//! decisions, constraints, entities, evidence, and relationships.
//! Built by pattern-matching on the text without LLM inference.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use regex::Regex;
use std::sync::LazyLock;

/// A node in the Context AST — represents a unit of meaning.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum ContextNode {
    /// A goal or objective.
    Goal {
        /// What needs to be achieved.
        description: String,
        /// Sub-goals or related nodes.
        children: Vec<ContextNode>,
    },
    /// A decision that was made.
    Decision {
        /// What was decided.
        description: String,
        /// Current status of this decision.
        status: DecisionStatus,
    },
    /// A constraint or rule.
    Constraint {
        /// The constraint description.
        description: String,
        /// Whether this is a hard constraint (must) or soft (should).
        hard: bool,
    },
    /// A named entity with attributes.
    Entity {
        /// Entity name.
        name: String,
        /// Key-value attributes.
        attributes: HashMap<String, String>,
    },
    /// A piece of evidence or fact.
    Evidence {
        /// The fact.
        fact: String,
        /// Where it came from.
        source: String,
        /// Confidence (0.0–1.0).
        confidence: f32,
    },
    /// A relationship between two entities.
    Relationship {
        /// Source entity.
        from: String,
        /// Target entity.
        to: String,
        /// Relationship type (e.g., "calls", "depends_on", "contains").
        kind: String,
    },
}

/// Status of a decision.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum DecisionStatus {
    /// Currently accepted.
    Current,
    /// Was accepted but replaced.
    Superseded {
        /// What replaced it.
        by: String,
    },
    /// Under dispute — multiple views.
    Disputed,
    /// Not yet resolved.
    Unresolved,
}

/// The complete Context AST for a piece of content.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ContextAst {
    /// Top-level goals.
    pub goals: Vec<ContextNode>,
    /// Decisions made.
    pub decisions: Vec<ContextNode>,
    /// Constraints and rules.
    pub constraints: Vec<ContextNode>,
    /// Named entities.
    pub entities: Vec<ContextNode>,
    /// Evidence and facts.
    pub evidence: Vec<ContextNode>,
    /// Relationships between entities.
    pub relationships: Vec<ContextNode>,
}

impl ContextAst {
    /// Total number of nodes in the AST.
    pub fn node_count(&self) -> usize {
        self.goals.len() + self.decisions.len() + self.constraints.len()
            + self.entities.len() + self.evidence.len() + self.relationships.len()
    }

    /// Whether the AST is empty.
    pub fn is_empty(&self) -> bool {
        self.node_count() == 0
    }
}

// Patterns for extracting semantic structure from text
static GOAL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:goal|objective|aim|target|need to|want to|trying to|plan to)\s*:?\s*(.+)").unwrap()
});
static DECISION_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:we decided|decision|chose|selected|will use|going with|agreed to)\s*:?\s*(.+)").unwrap()
});
static HARD_CONSTRAINT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:must|shall|never|always|required|mandatory|prohibited|cannot|must not)\s+(.+)").unwrap()
});
static SOFT_CONSTRAINT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:should|prefer|recommend|ideally|better to|try to)\s+(.+)").unwrap()
});
static EVIDENCE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:because|since|evidence|shows that|found that|result|confirms|according to)\s+(.+)").unwrap()
});
static ENTITY_KV_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b([A-Z][A-Z0-9_]{2,})\s*=\s*(.+?)(?:\n|$)").unwrap()
});
static RELATIONSHIP_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(\w+)\s+(?:calls|uses|depends on|imports|contains|extends|implements)\s+(\w+)").unwrap()
});
static SUPERSEDED_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:was|previously|used to be|changed from|replaced|no longer)\s+(.+?)(?:\.|$)").unwrap()
});

/// Extract a Context AST from text using pattern matching.
///
/// No LLM needed — uses regex patterns to identify goals, decisions,
/// constraints, entities, evidence, and relationships.
pub fn extract_context_ast(text: &str) -> ContextAst {
    let mut ast = ContextAst::default();

    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        // Goals
        if let Some(cap) = GOAL_RE.captures(trimmed) {
            if let Some(m) = cap.get(1) {
                ast.goals.push(ContextNode::Goal {
                    description: m.as_str().trim().to_string(),
                    children: vec![],
                });
                continue;
            }
        }

        // Decisions
        if let Some(cap) = DECISION_RE.captures(trimmed) {
            if let Some(m) = cap.get(1) {
                let desc = m.as_str().trim().to_string();
                let status = if SUPERSEDED_RE.is_match(trimmed) {
                    DecisionStatus::Superseded { by: "unknown".to_string() }
                } else {
                    DecisionStatus::Current
                };
                ast.decisions.push(ContextNode::Decision {
                    description: desc,
                    status,
                });
                continue;
            }
        }

        // Hard constraints
        if let Some(cap) = HARD_CONSTRAINT_RE.captures(trimmed) {
            if let Some(m) = cap.get(1) {
                ast.constraints.push(ContextNode::Constraint {
                    description: m.as_str().trim().to_string(),
                    hard: true,
                });
                continue;
            }
        }

        // Soft constraints
        if let Some(cap) = SOFT_CONSTRAINT_RE.captures(trimmed) {
            if let Some(m) = cap.get(1) {
                ast.constraints.push(ContextNode::Constraint {
                    description: m.as_str().trim().to_string(),
                    hard: false,
                });
                continue;
            }
        }

        // Evidence
        if let Some(cap) = EVIDENCE_RE.captures(trimmed) {
            if let Some(m) = cap.get(1) {
                ast.evidence.push(ContextNode::Evidence {
                    fact: m.as_str().trim().to_string(),
                    source: "text".to_string(),
                    confidence: 0.7,
                });
                continue;
            }
        }

        // Relationships
        if let Some(cap) = RELATIONSHIP_RE.captures(trimmed) {
            if let (Some(from), Some(to)) = (cap.get(1), cap.get(2)) {
                let kind = trimmed[from.end()..to.start()].trim().to_string();
                ast.relationships.push(ContextNode::Relationship {
                    from: from.as_str().to_string(),
                    to: to.as_str().to_string(),
                    kind,
                });
            }
        }
    }

    // Entity extraction (constants/key-values)
    for cap in ENTITY_KV_RE.captures_iter(text) {
        if let (Some(name), Some(value)) = (cap.get(1), cap.get(2)) {
            let mut attrs = HashMap::new();
            attrs.insert("value".to_string(), value.as_str().trim().to_string());
            ast.entities.push(ContextNode::Entity {
                name: name.as_str().to_string(),
                attributes: attrs,
            });
        }
    }

    ast
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_goals() {
        let text = "Our goal is to deploy the agent platform to production.";
        let ast = extract_context_ast(text);
        assert!(!ast.goals.is_empty(), "should extract a goal");
    }

    #[test]
    fn extracts_decisions() {
        let text = "We decided to use AWS for cloud hosting.";
        let ast = extract_context_ast(text);
        assert!(!ast.decisions.is_empty(), "should extract a decision");
        if let ContextNode::Decision { status, .. } = &ast.decisions[0] {
            assert_eq!(*status, DecisionStatus::Current);
        }
    }

    #[test]
    fn extracts_hard_constraints() {
        let text = "The system must never expose credentials in logs.";
        let ast = extract_context_ast(text);
        assert!(!ast.constraints.is_empty(), "should extract a constraint");
        if let ContextNode::Constraint { hard, .. } = &ast.constraints[0] {
            assert!(*hard, "should be a hard constraint");
        }
    }

    #[test]
    fn extracts_soft_constraints() {
        let text = "We should prefer PostgreSQL over MySQL.";
        let ast = extract_context_ast(text);
        assert!(!ast.constraints.is_empty(), "should extract a constraint");
        if let ContextNode::Constraint { hard, .. } = &ast.constraints[0] {
            assert!(!*hard, "should be a soft constraint");
        }
    }

    #[test]
    fn extracts_entities() {
        let text = "TOKEN_EXPIRY_HOURS = 24\nMAX_RETRIES = 5";
        let ast = extract_context_ast(text);
        assert_eq!(ast.entities.len(), 2);
    }

    #[test]
    fn extracts_evidence() {
        let text = "Because the latency was too high, we switched to caching.";
        let ast = extract_context_ast(text);
        assert!(!ast.evidence.is_empty(), "should extract evidence");
    }

    #[test]
    fn extracts_relationships() {
        let text = "The login function calls verify_password to check credentials.";
        let ast = extract_context_ast(text);
        assert!(!ast.relationships.is_empty(), "should extract a relationship");
    }

    #[test]
    fn empty_text_returns_empty_ast() {
        let ast = extract_context_ast("");
        assert!(ast.is_empty());
    }

    #[test]
    fn complex_text() {
        let text = r#"
Goal: Build a secure authentication system
We decided to use bcrypt for password hashing
The system must never store plaintext passwords
We should prefer session tokens over cookies
TOKEN_EXPIRY_HOURS = 24
MAX_LOGIN_ATTEMPTS = 5
Because SHA256 is too fast for passwords, bcrypt is recommended
The login function calls hash_password for verification
"#;
        let ast = extract_context_ast(text);
        assert!(!ast.goals.is_empty(), "goals: {:?}", ast.goals);
        assert!(!ast.decisions.is_empty(), "decisions: {:?}", ast.decisions);
        assert!(ast.constraints.len() >= 2, "constraints: {:?}", ast.constraints);
        assert!(ast.entities.len() >= 2, "entities: {:?}", ast.entities);
        assert!(!ast.evidence.is_empty(), "evidence: {:?}", ast.evidence);
        assert!(!ast.relationships.is_empty(), "relationships: {:?}", ast.relationships);
    }
}
