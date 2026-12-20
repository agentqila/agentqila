//! Entity extraction from text using regex patterns.
//!
//! Extracts named entities (functions, classes, variables, file paths, etc.)
//! without NLP models — uses structural patterns the compiler already understands.

use regex::Regex;
use std::sync::LazyLock;

/// The type of extracted entity.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EntityType {
    /// `def foo()`, `function bar()`, `fn baz()`
    FunctionName,
    /// `class Foo`, `struct Bar`
    ClassName,
    /// `CONSTANT = 42`, `let x = ...`
    VariableName,
    /// `src/auth.py`, `./config.json`
    FilePath,
    /// `import os`, `from auth import login`
    ModuleName,
    /// `24`, `3.14`, `0xFF`
    NumericValue,
    /// `"hello"`, `'world'`
    StringLiteral,
    /// `HTTP`, `API`, `OAuth`, `JWT`
    TechnicalTerm,
}

/// An extracted entity with its position in the source text.
#[derive(Debug, Clone)]
pub struct Entity {
    /// The entity text.
    pub text: String,
    /// What kind of entity.
    pub entity_type: EntityType,
    /// Byte offset of start in source.
    pub start: usize,
    /// Byte offset of end in source.
    pub end: usize,
}

// Compiled regexes (compiled once, reused)
static FN_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:def|function|fn|func)\s+([\w]+)\s*\(").unwrap()
});
static CLASS_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:class|struct|enum|interface|trait)\s+([\w]+)").unwrap()
});
static CONST_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b([A-Z][A-Z0-9_]{2,})\s*=").unwrap()
});
static FILEPATH_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?:^|[\s"'`(,])((?:\./|\.\./|/)[\w\-]+(?:/[\w\-]+)*\.[\w]+|[\w\-]+(?:/[\w\-]+)+\.[\w]+)"#).unwrap()
});
static IMPORT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?:import|from|use|require)\s+["']?([\w.:]+)"#).unwrap()
});
static NUMBER_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b(\d+(?:\.\d+)?)\b").unwrap()
});
static STRING_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?:"([^"]{2,50})"|'([^']{2,50})')"#).unwrap()
});
static TECH_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b(HTTP|HTTPS|API|REST|GraphQL|OAuth|JWT|SQL|JSON|YAML|XML|HTML|CSS|TCP|UDP|DNS|SSH|TLS|SSL|CORS|CSRF|XSS|RBAC|SAML|OIDC|TOTP|MFA|PII|GDPR|HIPAA)\b").unwrap()
});

/// Extract named entities from text.
///
/// Uses regex patterns to find function names, class names, constants,
/// file paths, imports, numbers, string literals, and technical terms.
pub fn extract_entities(text: &str) -> Vec<Entity> {
    let mut entities = Vec::new();

    // Function definitions
    for cap in FN_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::FunctionName,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    // Class/struct definitions
    for cap in CLASS_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::ClassName,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    // Constants (UPPER_CASE = value)
    for cap in CONST_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::VariableName,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    // File paths
    for cap in FILEPATH_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::FilePath,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    // Imports/modules
    for cap in IMPORT_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::ModuleName,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    // Numeric values (only standalone, skip small numbers)
    for cap in NUMBER_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            let val = m.as_str();
            // Skip single-digit numbers and line numbers
            if val.len() >= 2 || val.parse::<f64>().is_ok_and(|v| v >= 10.0) {
                entities.push(Entity {
                    text: val.to_string(),
                    entity_type: EntityType::NumericValue,
                    start: m.start(),
                    end: m.end(),
                });
            }
        }
    }

    // String literals (2-50 chars, skip trivial ones)
    for cap in STRING_RE.captures_iter(text) {
        let m_text = cap.get(1).or_else(|| cap.get(2));
        if let Some(m) = m_text {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::StringLiteral,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    // Technical terms (acronyms)
    for cap in TECH_RE.captures_iter(text) {
        if let Some(m) = cap.get(1) {
            entities.push(Entity {
                text: m.as_str().to_string(),
                entity_type: EntityType::TechnicalTerm,
                start: m.start(),
                end: m.end(),
            });
        }
    }

    entities
}

/// Extract keywords from a task description for relevancy scoring.
///
/// Returns significant words (>3 chars, not stop words) from the input.
pub fn extract_keywords(text: &str) -> Vec<String> {
    static STOP_WORDS: &[&str] = &[
        "the", "and", "for", "are", "but", "not", "you", "all", "can",
        "has", "have", "had", "her", "was", "one", "our", "out", "this",
        "that", "with", "what", "when", "where", "which", "who", "will",
        "from", "they", "been", "said", "each", "how", "their", "them",
        "then", "would", "make", "like", "just", "should", "could", "into",
        "than", "other", "some", "there", "about", "does", "also",
    ];

    text.split(|c: char| !c.is_alphanumeric() && c != '_')
        .filter(|w| w.len() > 3)
        .map(|w| w.to_lowercase())
        .filter(|w| !STOP_WORDS.contains(&w.as_str()))
        .collect::<Vec<_>>()
        .into_iter()
        .collect::<std::collections::HashSet<_>>()
        .into_iter()
        .collect()
}

/// Check if an entity is a common term that shouldn't count as ungrounded.
///
/// Common programming terms, built-in types, and standard library names
/// are not hallucinations even if they don't appear in the context.
pub fn is_common_term(entity: &str) -> bool {
    static COMMON: &[&str] = &[
        "str", "int", "float", "bool", "None", "True", "False",
        "string", "number", "boolean", "null", "undefined",
        "self", "this", "super", "return", "if", "else", "for", "while",
        "try", "catch", "except", "finally", "async", "await",
        "print", "len", "range", "list", "dict", "set", "tuple",
        "console", "log", "error", "warning", "debug",
        "Ok", "Err", "Some", "Vec", "HashMap", "String", "Result", "Option",
    ];
    COMMON.contains(&entity)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_function_names() {
        let text = "def hash_password(password: str) -> str:\n    pass";
        let entities = extract_entities(text);
        let fns: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::FunctionName)
            .collect();
        assert_eq!(fns.len(), 1);
        assert_eq!(fns[0].text, "hash_password");
    }

    #[test]
    fn extracts_rust_functions() {
        let text = "fn compile_auto(&self, input: &str) -> Result<CompileResult> {";
        let entities = extract_entities(text);
        let fns: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::FunctionName)
            .collect();
        assert_eq!(fns.len(), 1);
        assert_eq!(fns[0].text, "compile_auto");
    }

    #[test]
    fn extracts_class_names() {
        let text = "class User:\n    id: int\nstruct CompileResult {";
        let entities = extract_entities(text);
        let classes: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::ClassName)
            .collect();
        assert_eq!(classes.len(), 2);
        assert!(classes.iter().any(|e| e.text == "User"));
        assert!(classes.iter().any(|e| e.text == "CompileResult"));
    }

    #[test]
    fn extracts_constants() {
        let text = "TOKEN_EXPIRY_HOURS = 24\nMAX_LOGIN_ATTEMPTS = 5";
        let entities = extract_entities(text);
        let consts: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::VariableName)
            .collect();
        assert_eq!(consts.len(), 2);
        assert!(consts.iter().any(|e| e.text == "TOKEN_EXPIRY_HOURS"));
        assert!(consts.iter().any(|e| e.text == "MAX_LOGIN_ATTEMPTS"));
    }

    #[test]
    fn extracts_file_paths() {
        let text = "Check src/auth.py and ./config.json for details";
        let entities = extract_entities(text);
        let paths: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::FilePath)
            .collect();
        assert!(paths.iter().any(|e| e.text == "src/auth.py"));
        assert!(paths.iter().any(|e| e.text == "./config.json"));
    }

    #[test]
    fn extracts_imports() {
        let text = "import hashlib\nfrom dataclasses import dataclass";
        let entities = extract_entities(text);
        let imports: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::ModuleName)
            .collect();
        assert!(imports.iter().any(|e| e.text == "hashlib"));
        assert!(imports.iter().any(|e| e.text == "dataclasses"));
    }

    #[test]
    fn extracts_technical_terms() {
        let text = "The API uses JWT tokens over HTTPS with OAuth";
        let entities = extract_entities(text);
        let terms: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::TechnicalTerm)
            .collect();
        assert!(terms.iter().any(|e| e.text == "API"));
        assert!(terms.iter().any(|e| e.text == "JWT"));
        assert!(terms.iter().any(|e| e.text == "HTTPS"));
        assert!(terms.iter().any(|e| e.text == "OAuth"));
    }

    #[test]
    fn extract_keywords_filters_stop_words() {
        let kws = extract_keywords("Fix the login timeout bug in auth module");
        assert!(kws.contains(&"login".to_string()));
        assert!(kws.contains(&"timeout".to_string()));
        assert!(!kws.contains(&"the".to_string()));
        assert!(!kws.contains(&"fix".to_string())); // 3 chars, filtered
    }

    #[test]
    fn handles_unicode_function_names() {
        let text = "def café_handler(request):\n    pass";
        let entities = extract_entities(text);
        let fns: Vec<_> = entities.iter()
            .filter(|e| e.entity_type == EntityType::FunctionName)
            .collect();
        assert_eq!(fns.len(), 1);
        assert_eq!(fns[0].text, "café_handler");
    }

    #[test]
    fn empty_input_returns_no_entities() {
        assert!(extract_entities("").is_empty());
    }

    #[test]
    fn common_terms_recognized() {
        assert!(is_common_term("str"));
        assert!(is_common_term("None"));
        assert!(is_common_term("Vec"));
        assert!(!is_common_term("UserManager"));
    }
}
