//! Knowledge Graph builder — converts clauses and entities into a graph.
//!
//! Takes extracted clauses, semantic triples, and Context AST nodes,
//! and populates a knowledge graph where:
//! - Entities are nodes (functions, constants, concepts)
//! - Relationships are typed edges (calls, checks, creates, etc.)
//! - Duplicate entities are merged into single nodes
//! - Contradictions are detected via conflicting edges
//!
//! The graph can be rendered as compact output that's more informative
//! and less redundant than the original text.

use std::collections::{BTreeMap, HashMap};
use crate::clause::Clause;
use crate::triples::Triple;
use cc_hir::context_ast::{ContextNode, ContextAst, DecisionStatus};

/// A node in the knowledge graph — represents an entity or concept.
#[derive(Debug, Clone)]
pub struct KnowledgeNode {
    /// Canonical name (deduplicated).
    pub name: String,
    /// Node type.
    pub node_type: KnowledgeNodeType,
    /// Attributes (key-value properties).
    pub attributes: HashMap<String, String>,
    /// Number of times this entity was mentioned.
    pub mention_count: u32,
}

/// Type of knowledge node.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KnowledgeNodeType {
    /// A named entity (function, class, variable).
    Entity,
    /// A constant with a value.
    Constant,
    /// A concept or topic.
    Concept,
    /// A decision.
    Decision,
    /// A constraint or rule.
    Constraint,
    /// A goal or objective.
    Goal,
}

/// A typed edge in the knowledge graph.
#[derive(Debug, Clone)]
pub struct KnowledgeEdge {
    /// Source entity name.
    pub from: String,
    /// Relationship type.
    pub relation: String,
    /// Target entity name.
    pub to: String,
    /// How the relationship was derived.
    pub source: EdgeSource,
}

/// Where an edge came from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EdgeSource {
    /// From clause extraction.
    Clause,
    /// From semantic triple extraction.
    Triple,
    /// From Context AST.
    Ast,
}

/// A knowledge graph built from text analysis.
#[derive(Debug, Clone, Default)]
pub struct KnowledgeGraph {
    /// Entity nodes, keyed by canonical name. Ordered: the renderings iterate it, and a `HashMap`'s order differs
    /// per map and per process.
    pub nodes: BTreeMap<String, KnowledgeNode>,
    /// Relationship edges.
    pub edges: Vec<KnowledgeEdge>,
}

impl KnowledgeGraph {
    /// Create an empty knowledge graph.
    pub fn new() -> Self {
        Self::default()
    }

    /// Add or merge an entity node.
    fn add_node(&mut self, name: &str, node_type: KnowledgeNodeType) {
        let canonical = canonicalize(name);
        if canonical.is_empty() {
            return;
        }
        let entry = self.nodes.entry(canonical.clone()).or_insert_with(|| KnowledgeNode {
            name: canonical,
            node_type,
            attributes: HashMap::new(),
            mention_count: 0,
        });
        entry.mention_count += 1;
    }

    /// Add an attribute to a node.
    fn set_attribute(&mut self, name: &str, key: &str, value: &str) {
        let canonical = canonicalize(name);
        if let Some(node) = self.nodes.get_mut(&canonical) {
            node.attributes.insert(key.to_string(), value.to_string());
        }
    }

    /// Add a relationship edge.
    fn add_edge(&mut self, from: &str, relation: &str, to: &str, source: EdgeSource) {
        let from_c = canonicalize(from);
        let to_c = canonicalize(to);
        if from_c.is_empty() || to_c.is_empty() {
            return;
        }

        // Ensure both nodes exist
        self.add_node(&from_c, KnowledgeNodeType::Entity);
        self.add_node(&to_c, KnowledgeNodeType::Entity);

        // Check for duplicate edges
        let exists = self.edges.iter().any(|e| {
            canonicalize(&e.from) == from_c
                && canonicalize(&e.to) == to_c
                && e.relation == relation
        });

        if !exists {
            self.edges.push(KnowledgeEdge {
                from: from_c,
                relation: relation.to_string(),
                to: to_c,
                source,
            });
        }
    }

    /// Build from clauses.
    pub fn from_clauses(clauses: &[Clause]) -> Self {
        let mut graph = Self::new();
        for clause in clauses {
            graph.add_edge(&clause.subject, &clause.verb, &clause.object, EdgeSource::Clause);
        }
        graph
    }

    /// Build from semantic triples.
    pub fn from_triples(triples: &[Triple]) -> Self {
        let mut graph = Self::new();
        for triple in triples {
            graph.add_edge(&triple.subject, &triple.predicate, &triple.object, EdgeSource::Triple);
        }
        graph
    }

    /// Build from Context AST.
    pub fn from_ast(ast: &ContextAst) -> Self {
        let mut graph = Self::new();

        for node in &ast.goals {
            if let ContextNode::Goal { description, .. } = node {
                graph.add_node(description, KnowledgeNodeType::Goal);
            }
        }
        for node in &ast.decisions {
            if let ContextNode::Decision { description, status } = node {
                graph.add_node(description, KnowledgeNodeType::Decision);
                if let DecisionStatus::Superseded { by } = status {
                    graph.add_edge(description, "superseded_by", by, EdgeSource::Ast);
                }
            }
        }
        for node in &ast.constraints {
            if let ContextNode::Constraint { description, hard } = node {
                graph.add_node(description, KnowledgeNodeType::Constraint);
                if *hard {
                    graph.set_attribute(description, "priority", "hard");
                }
            }
        }
        for node in &ast.entities {
            if let ContextNode::Entity { name, attributes } = node {
                graph.add_node(name, KnowledgeNodeType::Constant);
                if let Some(val) = attributes.get("value") {
                    graph.set_attribute(name, "value", val);
                }
            }
        }
        for node in &ast.relationships {
            if let ContextNode::Relationship { from, to, kind } = node {
                graph.add_edge(from, kind, to, EdgeSource::Ast);
            }
        }

        graph
    }

    /// Build from ALL extractors combined.
    pub fn from_all(clauses: &[Clause], triples: &[Triple], ast: &ContextAst) -> Self {
        let mut graph = Self::new();

        // Add AST first (highest confidence)
        let ast_graph = Self::from_ast(ast);
        for (name, node) in ast_graph.nodes {
            graph.nodes.insert(name, node);
        }
        for edge in ast_graph.edges {
            graph.add_edge(&edge.from, &edge.relation, &edge.to, edge.source);
        }

        // Add triples
        for triple in triples {
            graph.add_edge(&triple.subject, &triple.predicate, &triple.object, EdgeSource::Triple);
        }

        // Add clauses (may overlap with triples)
        for clause in clauses {
            graph.add_edge(&clause.subject, &clause.verb, &clause.object, EdgeSource::Clause);
        }

        graph
    }

    /// Render the graph as compact tagged output for LLM consumption.
    pub fn to_compact(&self) -> String {
        if self.nodes.is_empty() && self.edges.is_empty() {
            return String::new();
        }

        let mut lines = Vec::new();

        // Constants and their values
        let constants: Vec<_> = self.nodes.values()
            .filter(|n| n.node_type == KnowledgeNodeType::Constant)
            .collect();
        if !constants.is_empty() {
            for c in &constants {
                let val = c.attributes.get("value").map(|v| v.as_str()).unwrap_or("?");
                lines.push(format!("[const] {} = {}", c.name, val));
            }
        }

        // Goals
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Goal {
                lines.push(format!("[goal] {}", node.name));
            }
        }

        // Decisions
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Decision {
                lines.push(format!("[decision] {}", node.name));
            }
        }

        // Constraints
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Constraint {
                let priority = node.attributes.get("priority").map(|v| v.as_str()).unwrap_or("soft");
                lines.push(format!("[constraint:{}] {}", priority, node.name));
            }
        }

        // Relationships as compact edges
        if !self.edges.is_empty() {
            for edge in &self.edges {
                lines.push(format!("{} → {} → {}", edge.from, edge.relation, edge.to));
            }
        }

        lines.join("\n")
    }

    /// Render as ultra-compact terse notation: subject: pred(obj) pred(obj) ...
    ///
    /// Groups all predicates by subject to avoid repetition, shortens common
    /// predicates, and drops copula verbs. Produces genuinely shorter output
    /// than the original prose for knowledge-dense text.
    pub fn to_terse(&self) -> String {
        if self.nodes.is_empty() && self.edges.is_empty() {
            return String::new();
        }

        // Group edges by source entity
        let mut by_subject: BTreeMap<String, Vec<(String, String)>> = BTreeMap::new();
        for edge in &self.edges {
            by_subject.entry(edge.from.clone())
                .or_default()
                .push((edge.relation.clone(), edge.to.clone()));
        }

        let mut lines = Vec::new();
        for (subject, preds) in &by_subject {
            let parts: Vec<String> = preds.iter()
                .map(|(rel, obj)| {
                    let short_rel = shorten_predicate(rel);
                    if short_rel.is_empty() {
                        obj.clone() // For copula predicates, just show the object
                    } else {
                        format!("{}({})", short_rel, obj)
                    }
                })
                .collect();
            lines.push(format!("{}: {}", subject, parts.join(" ")));
        }

        // Append constants inline
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Constant {
                let val = node.attributes.get("value").map(|v| v.as_str()).unwrap_or("?");
                lines.push(format!("[{}={}]", node.name, val));
            }
        }

        // Append goals inline
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Goal {
                lines.push(format!("!{}", node.name));
            }
        }

        // Append decisions inline
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Decision {
                lines.push(format!(">{}", node.name));
            }
        }

        // Append constraints inline
        for node in self.nodes.values() {
            if node.node_type == KnowledgeNodeType::Constraint {
                let marker = if node.attributes.get("priority").map(|v| v.as_str()) == Some("hard") {
                    "!!"
                } else {
                    "~"
                };
                lines.push(format!("{}{}", marker, node.name));
            }
        }

        lines.join("\n")
    }

    /// Number of unique entities.
    pub fn entity_count(&self) -> usize {
        self.nodes.len()
    }

    /// Number of relationships.
    pub fn edge_count(&self) -> usize {
        self.edges.len()
    }

    /// Detect contradictions — same entity with different values.
    pub fn contradictions(&self) -> Vec<(String, String, String)> {
        let mut value_map: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for edge in &self.edges {
            if edge.relation == "has_value" || edge.relation == "equals" || edge.relation == "is" {
                value_map.entry(edge.from.clone())
                    .or_default()
                    .push(edge.to.clone());
            }
        }
        let mut contradictions = Vec::new();
        for (entity, values) in &value_map {
            if values.len() > 1 {
                for i in 0..values.len() - 1 {
                    contradictions.push((entity.clone(), values[i].clone(), values[i + 1].clone()));
                }
            }
        }
        contradictions
    }
}

/// Shorten common predicates for terse rendering.
fn shorten_predicate(pred: &str) -> &str {
    match pred.to_lowercase().as_str() {
        "is" | "is a" | "are" | "was" | "were" => "",      // drop copula
        "has" | "have" | "has a" => "has",
        "supports" => "supports",
        "created by" | "was created by" => "by",
        "released" | "was released" => "v",
        "written in" | "is written in" => "lang",
        "competes with" | "vs" => "vs",
        "depends on" | "relies on" => "needs",
        "contains" | "includes" => "has",
        "calls" | "invokes" => "calls",
        "checks" | "validates" | "verifies" => "checks",
        "creates" | "generates" | "produces" => "creates",
        "uses" | "utilizes" | "employs" => "uses",
        "returns" | "yields" => "returns",
        "superseded_by" => "=>",
        "has_value" | "equals" => "=",
        _ => pred,
    }
}

/// Canonicalize an entity name for deduplication.
fn canonicalize(name: &str) -> String {
    name.trim()
        .trim_start_matches(['(', '[', '"'])
        .trim_end_matches([')', ']', '"', '.', ','])
        .trim()
        .to_string()
}

/// Build a knowledge graph from text and render as compact output.
pub fn text_to_knowledge_graph(text: &str) -> String {
    let clauses = crate::clause::extract_all_clauses(text);
    let triples = crate::triples::extract_triples(text);
    let ast = cc_hir::context_ast::extract_context_ast(text);

    let graph = KnowledgeGraph::from_all(&clauses, &triples, &ast);

    if graph.entity_count() == 0 && graph.edge_count() == 0 {
        return text.to_string(); // no structure found, return original
    }

    let terse = graph.to_terse();

    let contradictions = graph.contradictions();
    let mut result = terse;
    if !contradictions.is_empty() {
        for (entity, v1, v2) in &contradictions {
            result.push_str(&format!("\n{}:{} vs {}", entity, v1, v2));
        }
    }

    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clause::ClauseType;

    #[test]
    fn rendering_does_not_depend_on_hash_order() {
        let text = "MAX_RETRIES = 3
TIMEOUT_SECS = 30
POOL_SIZE = 8
CACHE_TTL = 600
BATCH = 50
RATE = 7
                    We decided to use Postgres. We decided to drop Redis. We decided to keep the proxy.
                    The goal is to ship the cache. The goal is to cut cost. The goal is to stay fast.
                    The service must never log keys. The service must always verify tokens.
                    Retry is 3. Retry is 5. Limit is 10. Limit is 20. Depth is 1. Depth is 2.";
        let first = text_to_knowledge_graph(text);
        let clauses = crate::clause::extract_all_clauses(text);
        let triples = crate::triples::extract_triples(text);
        let ast = cc_hir::context_ast::extract_context_ast(text);
        let graph = KnowledgeGraph::from_all(&clauses, &triples, &ast);
        assert!(graph.entity_count() >= 6, "the text must yield many nodes: {first}");
        for _ in 0..16 {
            assert_eq!(text_to_knowledge_graph(text), first);
            let g = KnowledgeGraph::from_all(&clauses, &triples, &ast);
            assert_eq!(g.to_compact(), graph.to_compact());
            assert_eq!(g.contradictions(), graph.contradictions());
        }
    }

    #[test]
    fn builds_from_clauses() {
        let clauses = vec![
            Clause { subject: "system".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "system".into(), verb: "creates".into(), object: "token".into(), clause_type: ClauseType::Coordinated },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        assert_eq!(graph.entity_count(), 3); // system, password, token
        assert_eq!(graph.edge_count(), 2);
    }

    #[test]
    fn deduplicates_entities() {
        let clauses = vec![
            Clause { subject: "system".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "system".into(), verb: "validates".into(), object: "password".into(), clause_type: ClauseType::Main },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        // "system" mentioned twice → 1 node. "password" mentioned twice → 1 node.
        assert_eq!(graph.entity_count(), 2, "should deduplicate entities");
        assert_eq!(graph.edge_count(), 2);
        assert_eq!(graph.nodes.get("system").unwrap().mention_count, 2);
    }

    #[test]
    fn deduplicates_edges() {
        let clauses = vec![
            Clause { subject: "system".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "system".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        assert_eq!(graph.edge_count(), 1, "duplicate edge should be merged");
    }

    #[test]
    fn compact_output() {
        let clauses = vec![
            Clause { subject: "login".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "login".into(), verb: "creates".into(), object: "token".into(), clause_type: ClauseType::Coordinated },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        let output = graph.to_compact();
        assert!(output.contains("login"), "output: {}", output);
        assert!(output.contains("checks"), "output: {}", output);
        assert!(output.contains("creates"), "output: {}", output);
    }

    #[test]
    fn from_ast_extracts_structure() {
        let text = "Goal: Deploy to production.\nWe decided to use Kubernetes.\nThe system must support 99.9% uptime.\nMAX_PODS = 100";
        let ast = cc_hir::context_ast::extract_context_ast(text);
        let graph = KnowledgeGraph::from_ast(&ast);
        assert!(graph.entity_count() > 0, "should extract entities from AST");
    }

    #[test]
    fn detects_contradictions() {
        let mut graph = KnowledgeGraph::new();
        graph.add_edge("timeout", "has_value", "24", EdgeSource::Clause);
        graph.add_edge("timeout", "has_value", "48", EdgeSource::Clause);
        let contradictions = graph.contradictions();
        assert_eq!(contradictions.len(), 1, "should detect value contradiction");
        assert_eq!(contradictions[0].0, "timeout");
    }

    #[test]
    fn terse_output() {
        let clauses = vec![
            Clause { subject: "login".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "login".into(), verb: "creates".into(), object: "token".into(), clause_type: ClauseType::Coordinated },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        let output = graph.to_terse();
        // Terse groups by subject: "login: checks(password) creates(token)"
        assert!(output.contains("login:"), "output: {}", output);
        assert!(output.contains("checks(password)"), "output: {}", output);
        assert!(output.contains("creates(token)"), "output: {}", output);
        // Should NOT repeat subject
        assert_eq!(output.matches("login:").count(), 1, "subject should appear once: {}", output);
    }

    #[test]
    fn terse_shortens_predicates() {
        let clauses = vec![
            Clause { subject: "system".into(), verb: "is".into(), object: "fast".into(), clause_type: ClauseType::Main },
            Clause { subject: "system".into(), verb: "uses".into(), object: "cache".into(), clause_type: ClauseType::Main },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        let output = graph.to_terse();
        // "is" copula should be dropped, just show the object
        assert!(output.contains("fast"), "output: {}", output);
        assert!(!output.contains("is(fast)"), "copula should be dropped: {}", output);
        assert!(output.contains("uses(cache)"), "output: {}", output);
    }

    #[test]
    fn terse_shorter_than_compact() {
        let clauses = vec![
            Clause { subject: "system".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "system".into(), verb: "creates".into(), object: "token".into(), clause_type: ClauseType::Coordinated },
            Clause { subject: "system".into(), verb: "validates".into(), object: "input".into(), clause_type: ClauseType::Main },
        ];
        let graph = KnowledgeGraph::from_clauses(&clauses);
        let terse = graph.to_terse();
        let compact = graph.to_compact();
        assert!(terse.len() <= compact.len(),
            "terse ({}) should be <= compact ({})\nterse: {}\ncompact: {}",
            terse.len(), compact.len(), terse, compact);
    }

    #[test]
    fn text_to_graph_integration() {
        let text = "The login function checks the password and creates a session token.\nMAX_RETRIES = 5\nTIMEOUT = 30";
        let result = text_to_knowledge_graph(text);
        // Now uses terse format — should contain subject:pred(obj) notation
        assert!(!result.is_empty(), "result should not be empty");
        assert!(result.contains("login") || result.contains("checks") || result.contains("password"),
            "result: {}", result);
    }

    #[test]
    fn empty_text() {
        let result = text_to_knowledge_graph("");
        assert!(result.is_empty());
    }

    #[test]
    fn full_pipeline_prose() {
        let text = "We decided to use AWS for cloud hosting.\nThe system must never expose credentials.\nTOKEN_EXPIRY = 24\nMAX_RETRIES = 3\nThe auth module calls verify_password for checking credentials.";
        let result = text_to_knowledge_graph(text);
        // Terse format: should have decisions (>), constants ([key=val]), relationships
        assert!(!result.is_empty(), "result should not be empty");
        assert!(result.contains(">") || result.contains("[") || result.contains("calls("),
            "result: {}", result);
    }
}
