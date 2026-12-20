//! Parser for source code content.

use cc_hir::{estimate_tokens, SemanticNode, Visibility};
use cc_types::{Classification, NodeAnnotation};

/// Parse a code string into a CodeBlock node with FunctionDef children.
/// This is a lightweight regex-free parser. Tree-sitter integration comes in Plan 2.
pub fn parse_code(
    input: &str,
    language: &str,
    file: Option<&str>,
    classification: Classification,
) -> SemanticNode {
    let mut functions = Vec::new();

    // Simple line-based function detection for common languages
    let func_patterns: &[&str] = match language {
        "python" => &["def "],
        "rust" => &["fn ", "pub fn ", "pub(crate) fn "],
        "javascript" | "typescript" => &["function ", "const ", "async function "],
        _ => &["def ", "fn ", "function "],
    };

    let lines: Vec<&str> = input.lines().collect();
    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        let trimmed = line.trim();
        let is_func = func_patterns.iter().any(|p| trimmed.starts_with(p));

        if is_func {
            // Collect function body (lines with greater indentation)
            let base_indent = line.len() - trimmed.len();
            let mut body_lines = vec![line];
            let mut j = i + 1;
            while j < lines.len() {
                let next = lines[j];
                let next_trimmed = next.trim();
                if next_trimmed.is_empty() {
                    body_lines.push(next);
                    j += 1;
                    continue;
                }
                let next_indent = next.len() - next_trimmed.len();
                if next_indent > base_indent {
                    body_lines.push(next);
                    j += 1;
                } else {
                    break;
                }
            }

            let full_body = body_lines.join("\n");
            let name = extract_function_name(trimmed);
            let visibility = if trimmed.starts_with("pub ") {
                Visibility::Public
            } else {
                Visibility::Private
            };

            functions.push(SemanticNode::FunctionDef {
                name: name.to_string(),
                visibility,
                signature: trimmed.to_string(),
                body: full_body.clone(),
                docstring: None,
                deps: vec![],
                annotation: NodeAnnotation {
                    token_count: estimate_tokens(&full_body),
                    source_location: file.map(String::from),
                    complexity_score: classification.complexity,
                    relevance: None,
                },
                classification: classification.clone(),
            });

            i = j;
        } else {
            i += 1;
        }
    }

    // Preserve the complete source in lexical order. Parsed functions are analysis
    // metadata; lowering must not emit them a second time.
    let source_text = Some(input.to_string());

    SemanticNode::CodeBlock {
        language: language.to_string(),
        file: file.map(String::from),
        children: functions,
        source_text,
        annotation: NodeAnnotation {
            token_count: estimate_tokens(input),
            source_location: file.map(String::from),
            complexity_score: classification.complexity,
            relevance: None,
        },
        classification,
    }
}

fn extract_function_name(signature_line: &str) -> &str {
    // Try common patterns: "def name(", "fn name(", "function name("
    for prefix in &[
        "def ",
        "fn ",
        "pub fn ",
        "pub(crate) fn ",
        "function ",
        "async function ",
    ] {
        if let Some(rest) = signature_line.strip_prefix(prefix) {
            if let Some(paren) = rest.find('(') {
                return &rest[..paren];
            }
            // No paren — return first word
            return rest.split_whitespace().next().unwrap_or("unknown");
        }
    }
    "unknown"
}

/// Guess language from file extension or content heuristics.
pub fn detect_language(input: &str, file: Option<&str>) -> String {
    if let Some(f) = file {
        if let Some(ext) = f.rsplit('.').next() {
            return match ext {
                "py" => "python",
                "rs" => "rust",
                "js" => "javascript",
                "ts" => "typescript",
                "go" => "go",
                "java" => "java",
                "rb" => "ruby",
                "cpp" | "cc" | "cxx" => "cpp",
                "c" | "h" => "c",
                _ => ext,
            }
            .to_string();
        }
    }

    // Content heuristics
    if input.contains("def ") && input.contains(':') {
        "python".to_string()
    } else if input.contains("fn ") && input.contains("->") {
        "rust".to_string()
    } else if input.contains("function ") || input.contains("const ") {
        "javascript".to_string()
    } else {
        "unknown".to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::Classification;

    #[test]
    fn detect_python_from_extension() {
        assert_eq!(detect_language("", Some("main.py")), "python");
    }

    #[test]
    fn detect_rust_from_extension() {
        assert_eq!(detect_language("", Some("lib.rs")), "rust");
    }

    #[test]
    fn detect_python_from_content() {
        assert_eq!(detect_language("def foo():\n    pass\n", None), "python");
    }

    #[test]
    fn parse_python_function() {
        let input = "def greet(name):\n    return f'Hello {name}'\n";
        let node = parse_code(input, "python", None, Classification::default());
        match node {
            SemanticNode::CodeBlock {
                language, children, ..
            } => {
                assert_eq!(language, "python");
                assert_eq!(children.len(), 1);
                match &children[0] {
                    SemanticNode::FunctionDef { name, .. } => assert_eq!(name, "greet"),
                    other => panic!(
                        "Expected FunctionDef, got {:?}",
                        std::mem::discriminant(other)
                    ),
                }
            }
            other => panic!(
                "Expected CodeBlock, got {:?}",
                std::mem::discriminant(&other)
            ),
        }
    }

    #[test]
    fn parse_code_with_file_label() {
        let input = "def foo():\n    pass\n";
        let node = parse_code(input, "python", Some("test.py"), Classification::default());
        if let SemanticNode::CodeBlock { annotation, .. } = node {
            assert_eq!(annotation.source_location.as_deref(), Some("test.py"));
        } else {
            panic!("Expected CodeBlock");
        }
    }

    #[test]
    fn parse_code_captures_non_function_source() {
        let input = "import os\nimport sys\n\nCONST = 42\n\ndef hello():\n    pass\n";
        let classification = Classification::default();
        let node = parse_code(input, "python", Some("main.py"), classification);
        match &node {
            SemanticNode::CodeBlock { source_text, .. } => {
                let st = source_text
                    .as_ref()
                    .expect("source_text should be populated");
                assert!(st.contains("import os"));
                assert!(st.contains("CONST = 42"));
                assert_eq!(st, input);
            }
            _ => panic!("Expected CodeBlock"),
        }
    }

    #[test]
    fn parse_code_no_functions_captures_all() {
        let input = "X = 1\nY = 2\nZ = 3\n";
        let classification = Classification::default();
        let node = parse_code(input, "python", None, classification);
        match &node {
            SemanticNode::CodeBlock {
                source_text,
                children,
                ..
            } => {
                assert!(children.is_empty());
                let st = source_text
                    .as_ref()
                    .expect("source_text should capture all");
                assert!(st.contains("X = 1"));
            }
            _ => panic!("Expected CodeBlock"),
        }
    }
}
