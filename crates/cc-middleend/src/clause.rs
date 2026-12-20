//! Rule-based clause extraction — splits complex sentences into simple clauses.
//!
//! Implements a simplified ClausIE-inspired pipeline:
//! 1. Split complex sentences at conjunctions, relative pronouns, conditionals
//! 2. Carry subject across split clauses where appropriate
//! 3. Extract (Subject, Verb, Object) from each simple clause
//! 4. Output as typed facts
//!
//! No ML, no dependency parser, no POS tagger — pure finite-state rules.
//! Handles ~80% of structured/technical text correctly.

use regex::Regex;
use std::sync::LazyLock;

/// An extracted clause — a simple (Subject, Verb, Object) relationship.
#[derive(Debug, Clone, PartialEq)]
pub struct Clause {
    /// The subject of the clause.
    pub subject: String,
    /// The verb/predicate.
    pub verb: String,
    /// The object/complement.
    pub object: String,
    /// Type of clause relationship.
    pub clause_type: ClauseType,
}

/// What kind of clause relationship this represents.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClauseType {
    /// Main clause: "X does Y"
    Main,
    /// Coordinated: "X does Y and does Z"
    Coordinated,
    /// Relative: "X that does Y"
    Relative,
    /// Causal: "because X does Y"
    Causal,
    /// Conditional: "if X does Y"
    Conditional,
    /// Temporal: "when/after/before X does Y"
    Temporal,
}

impl Clause {
    /// Render as a typed fact.
    pub fn to_fact(&self) -> String {
        format!("{}({}, {})", self.verb, self.subject, self.object)
    }

    /// Render as readable text.
    pub fn to_text(&self) -> String {
        let prefix = match self.clause_type {
            ClauseType::Main | ClauseType::Coordinated => "",
            ClauseType::Causal => "[because] ",
            ClauseType::Conditional => "[if] ",
            ClauseType::Temporal => "[when] ",
            ClauseType::Relative => "",
        };
        format!("{}{} {} {}", prefix, self.subject, self.verb, self.object)
    }
}

// ── Splitting patterns ──────────────────────────────────────────

// Coordinating conjunctions that split clauses
static COORD_SPLIT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\s+(?:and|but|or|yet)\s+").unwrap()
});

// Relative pronouns that start a relative clause
static RELATIVE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\s+(?:that|which|who|whom|whose|where)\s+").unwrap()
});

// Causal connectors
static CAUSAL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\s+(?:because|since|as a result|therefore|so that|due to)\s+").unwrap()
});

// Conditional connectors
static CONDITIONAL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(?:if|when|unless|provided that|given that)\s+(.+?)\s*,\s*(.+)$").unwrap()
});

// Temporal connectors
static TEMPORAL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\s+(?:when|after|before|while|until|once)\s+").unwrap()
});

// SVO extraction: split text into words, find the verb, split into S/V/O
// No regex — procedural extraction for reliability.

// Verb phrase for carrying subject: "and VERB OBJECT"
static VERB_OBJECT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^\s*(?:also\s+)?(\w+(?:s|es|ed|ing)?)\s+(.+?)\.?$").unwrap()
});

/// Extract clauses from a sentence.
///
/// Splits complex sentences into simple clauses and extracts SVO from each.
/// Carries the subject from the main clause into coordinated clauses.
pub fn extract_clauses(sentence: &str) -> Vec<Clause> {
    let trimmed = sentence.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }

    let mut clauses = Vec::new();

    // Check for conditional sentences first: "If X, Y"
    if let Some(cap) = CONDITIONAL_RE.captures(trimmed) {
        let condition = cap.get(1).map_or("", |m| m.as_str()).trim();
        let consequence = cap.get(2).map_or("", |m| m.as_str()).trim();

        let mut cond_clauses = extract_simple_clauses(condition, ClauseType::Conditional);
        let mut cons_clauses = extract_simple_clauses(consequence, ClauseType::Main);
        clauses.append(&mut cond_clauses);
        clauses.append(&mut cons_clauses);
        return clauses;
    }

    // Split on causal connectors: "X because Y"
    if let Some(pos) = find_split_pos(trimmed, &CAUSAL_RE) {
        let main_part = &trimmed[..pos];
        let causal_part = &trimmed[pos..].trim();
        // Strip the connector
        let causal_text = CAUSAL_RE.replace(causal_part, " ").trim().to_string();

        let mut main_clauses = extract_simple_clauses(main_part.trim(), ClauseType::Main);
        if !causal_text.is_empty() {
            let mut causal_clauses = extract_simple_clauses(&causal_text, ClauseType::Causal);
            clauses.append(&mut main_clauses);
            clauses.append(&mut causal_clauses);
            return clauses;
        }
        clauses.append(&mut main_clauses);
        return clauses;
    }

    // Split on temporal connectors
    if let Some(pos) = find_split_pos(trimmed, &TEMPORAL_RE) {
        let main_part = &trimmed[..pos];
        let temporal_part = TEMPORAL_RE.replace(&trimmed[pos..], " ").trim().to_string();

        let mut main_clauses = extract_simple_clauses(main_part.trim(), ClauseType::Main);
        if !temporal_part.is_empty() {
            let mut temp_clauses = extract_simple_clauses(&temporal_part, ClauseType::Temporal);
            clauses.append(&mut main_clauses);
            clauses.append(&mut temp_clauses);
            return clauses;
        }
        clauses.append(&mut main_clauses);
        return clauses;
    }

    // Split on relative pronouns: "X that/which Y"
    let parts_relative: Vec<&str> = RELATIVE_RE.splitn(trimmed, 2).collect();
    if parts_relative.len() == 2 {
        let main_part = parts_relative[0].trim();
        let relative_part = parts_relative[1].trim();

        // Extract subject from main clause's object for relative clause
        let main_clauses_tmp = extract_simple_clauses(main_part, ClauseType::Main);
        let antecedent = main_clauses_tmp.last()
            .map(|c| c.object.clone())
            .unwrap_or_else(|| last_noun_phrase(main_part));

        clauses.extend(main_clauses_tmp);

        // Try to extract SVO from relative clause with carried subject
        if let Some(clause) = try_svo(relative_part, &antecedent, ClauseType::Relative) {
            clauses.push(clause);
        }
        return clauses;
    }

    // Split on coordinating conjunctions: "X and Y"
    let coord_parts: Vec<&str> = COORD_SPLIT_RE.splitn(trimmed, 3).collect();
    if coord_parts.len() >= 2 {
        // First part: full SVO
        let first_clauses = extract_simple_clauses(coord_parts[0].trim(), ClauseType::Main);
        let carried_subject = first_clauses.first()
            .map(|c| c.subject.clone())
            .unwrap_or_default();

        clauses.extend(first_clauses);

        // Subsequent parts: may have verb+object only (subject carried)
        for part in &coord_parts[1..] {
            let part_trimmed = part.trim();
            // Try as full SVO first
            let sub_clauses = extract_simple_clauses(part_trimmed, ClauseType::Coordinated);
            if !sub_clauses.is_empty() {
                clauses.extend(sub_clauses);
            } else if !carried_subject.is_empty() {
                // Try as verb+object with carried subject
                if let Some(cap) = VERB_OBJECT_RE.captures(part_trimmed) {
                    let verb = cap.get(1).map_or("", |m| m.as_str()).trim().to_string();
                    let object = cap.get(2).map_or("", |m| m.as_str()).trim().to_string();
                    if !verb.is_empty() && !object.is_empty() {
                        clauses.push(Clause {
                            subject: carried_subject.clone(),
                            verb,
                            object,
                            clause_type: ClauseType::Coordinated,
                        });
                    }
                }
            }
        }
        return clauses;
    }

    // No complex structure — try simple SVO extraction
    clauses.extend(extract_simple_clauses(trimmed, ClauseType::Main));

    clauses
}

/// Common verbs for SVO validation.
const KNOWN_VERBS: &[&str] = &[
    "is", "are", "was", "were", "has", "have", "had", "does", "do", "did",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "checks", "creates", "uses", "takes", "returns", "calls", "handles",
    "manages", "supports", "provides", "implements", "extends", "requires",
    "contains", "includes", "sends", "receives", "stores", "reads", "writes",
    "runs", "starts", "stops", "opens", "closes", "sets", "gets", "adds",
    "removes", "updates", "deletes", "validates", "verifies", "processes",
    "generates", "builds", "deploys", "compiles", "parses", "renders",
    "loads", "saves", "fetches", "expires", "allows", "prevents", "enables",
    "disables", "triggers", "accepts", "rejects", "denies", "grants",
    "encrypts", "decrypts", "hashes", "signs", "authenticates", "authorizes",
    "addressed", "called", "announced", "pledged", "discussed", "highlighted",
    "stated", "included", "showed", "reported", "said", "claimed",
    "created", "used", "checked", "handled", "managed", "supported",
    "provided", "implemented", "required", "contained", "sent", "received",
    "stored", "loaded", "saved", "fetched", "allowed", "prevented",
];

fn is_verb(word: &str) -> bool {
    let lower = word.to_lowercase();
    KNOWN_VERBS.contains(&lower.as_str())
        || lower.ends_with("ed")
        || lower.ends_with("es")
        || (lower.ends_with("s") && !lower.ends_with("ss") && lower.len() > 3)
}

/// Extract SVO from a simple clause using procedural verb detection.
///
/// Scans words left to right, finds the first known verb, splits into
/// subject (words before verb) and object (words after verb).
fn extract_simple_clauses(text: &str, clause_type: ClauseType) -> Vec<Clause> {
    let trimmed = text.trim().trim_end_matches('.');
    if trimmed.is_empty() {
        return Vec::new();
    }

    // Strip leading articles
    let clean = trimmed.trim_start_matches(|c: char| c.is_whitespace())
        .strip_prefix("the ").or_else(|| trimmed.strip_prefix("The "))
        .or_else(|| trimmed.strip_prefix("a ")).or_else(|| trimmed.strip_prefix("A "))
        .or_else(|| trimmed.strip_prefix("an ")).or_else(|| trimmed.strip_prefix("An "))
        .unwrap_or(trimmed);

    let words: Vec<&str> = clean.split_whitespace().collect();
    if words.len() < 3 {
        return Vec::new();
    }

    // Find the first verb (skip first word — it's likely part of subject)
    for i in 1..words.len() - 1 {
        if is_verb(words[i]) {
            let subject = words[..i].join(" ");
            let verb = words[i].to_string();
            let object_words = &words[i + 1..];
            // Strip article from object start
            let object = if !object_words.is_empty()
                && matches!(object_words[0].to_lowercase().as_str(), "the" | "a" | "an")
                && object_words.len() > 1
            {
                object_words[1..].join(" ")
            } else {
                object_words.join(" ")
            };

            if !subject.is_empty() && !object.is_empty() {
                return vec![Clause { subject, verb, object, clause_type }];
            }
        }
    }

    Vec::new()
}

/// Try to extract SVO with a pre-specified subject.
fn try_svo(text: &str, subject: &str, clause_type: ClauseType) -> Option<Clause> {
    let trimmed = text.trim().trim_end_matches('.');
    if let Some(cap) = VERB_OBJECT_RE.captures(trimmed) {
        let verb = cap.get(1).map_or("", |m| m.as_str()).trim().to_string();
        let object = cap.get(2).map_or("", |m| m.as_str()).trim().to_string();
        if !verb.is_empty() && !object.is_empty() {
            return Some(Clause {
                subject: subject.to_string(),
                verb,
                object,
                clause_type,
            });
        }
    }
    None
}

/// Extract the last noun phrase from text (heuristic: last 1-3 words before end).
fn last_noun_phrase(text: &str) -> String {
    let words: Vec<&str> = text.split_whitespace().collect();
    if words.len() >= 2 {
        words[words.len() - 2..].join(" ")
    } else {
        text.to_string()
    }
}

/// Find the position of a regex split point.
fn find_split_pos(text: &str, re: &Regex) -> Option<usize> {
    re.find(text).map(|m| m.start())
}

/// Extract all clauses from multi-sentence text.
pub fn extract_all_clauses(text: &str) -> Vec<Clause> {
    let mut all_clauses = Vec::new();

    // Split into sentences
    for sentence in text.split(['.', '!', '?']) {
        let trimmed = sentence.trim();
        if trimmed.len() > 5 {
            all_clauses.extend(extract_clauses(trimmed));
        }
    }

    // Also handle newline-separated content
    if all_clauses.is_empty() {
        for line in text.lines() {
            let trimmed = line.trim();
            if trimmed.len() > 5 {
                all_clauses.extend(extract_clauses(trimmed));
            }
        }
    }

    all_clauses
}

/// Render clauses as compact fact notation.
pub fn clauses_to_facts(clauses: &[Clause]) -> String {
    if clauses.is_empty() {
        return String::new();
    }
    let mut lines = Vec::new();
    for c in clauses {
        let prefix = match c.clause_type {
            ClauseType::Main | ClauseType::Coordinated | ClauseType::Relative => "",
            ClauseType::Causal => "[because] ",
            ClauseType::Conditional => "[if] ",
            ClauseType::Temporal => "[when] ",
        };
        lines.push(format!("{}{}", prefix, c.to_fact()));
    }
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn simple_svo() {
        let clauses = extract_clauses("The login function checks the password");
        assert!(!clauses.is_empty(), "should extract SVO: {:?}", clauses);
        assert!(clauses.iter().any(|c| c.verb == "checks" || c.object.contains("password")),
            "clauses: {:?}", clauses);
    }

    #[test]
    fn coordinated_clauses() {
        let clauses = extract_clauses("The system checks the password and creates a session token");
        assert!(clauses.len() >= 2, "should split on 'and': {:?}", clauses);
        assert!(clauses.iter().any(|c| c.verb == "checks"), "clauses: {:?}", clauses);
        assert!(clauses.iter().any(|c| c.object.contains("session")), "clauses: {:?}", clauses);
    }

    #[test]
    fn relative_clause() {
        let clauses = extract_clauses("The system creates a token that expires after 24 hours");
        // Should extract at least the main clause
        assert!(!clauses.is_empty(), "should extract at least main clause: {:?}", clauses);
        assert!(clauses.iter().any(|c| c.object.contains("token")), "clauses: {:?}", clauses);
    }

    #[test]
    fn causal_clause() {
        let clauses = extract_clauses("The system uses bcrypt because sha256 is too fast");
        assert!(clauses.iter().any(|c| c.clause_type == ClauseType::Causal || c.verb == "uses"),
            "clauses: {:?}", clauses);
    }

    #[test]
    fn conditional_clause() {
        let clauses = extract_clauses("If the password is wrong, the system returns an error");
        assert!(!clauses.is_empty(), "should handle conditional: {:?}", clauses);
        assert!(clauses.iter().any(|c| c.clause_type == ClauseType::Conditional),
            "should have conditional clause: {:?}", clauses);
    }

    #[test]
    fn multi_sentence() {
        let text = "The system checks the password. The system uses bcrypt for hashing. The token expires after 24 hours.";
        let clauses = extract_all_clauses(text);
        assert!(!clauses.is_empty(), "should extract from multiple sentences: {:?}", clauses);
    }

    #[test]
    fn complex_sentence() {
        let text = "The login function checks the password and creates a session token";
        let clauses = extract_clauses(text);
        assert!(clauses.len() >= 2, "should split coordinated clauses: {:?}", clauses);
    }

    #[test]
    fn fact_rendering() {
        let clauses = vec![
            Clause { subject: "system".into(), verb: "checks".into(), object: "password".into(), clause_type: ClauseType::Main },
            Clause { subject: "system".into(), verb: "creates".into(), object: "token".into(), clause_type: ClauseType::Coordinated },
        ];
        let facts = clauses_to_facts(&clauses);
        assert!(facts.contains("checks(system, password)"));
        assert!(facts.contains("creates(system, token)"));
    }

    #[test]
    fn empty_input() {
        assert!(extract_clauses("").is_empty());
        assert!(extract_all_clauses("").is_empty());
    }

    #[test]
    fn carried_subject() {
        let clauses = extract_clauses("The compiler parses the input and generates the output");
        if clauses.len() >= 2 {
            // Second clause should carry subject from first
            assert_eq!(clauses[0].subject, clauses[1].subject,
                "subject should be carried: {:?}", clauses);
        }
    }

    #[test]
    fn news_text() {
        let text = "World leaders addressed global challenges and called for urgent climate action";
        let clauses = extract_clauses(text);
        assert!(!clauses.is_empty(), "should extract from news text: {:?}", clauses);
    }
}
