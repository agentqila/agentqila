//! Parser for documentation and markdown content.

use cc_hir::{estimate_tokens, SemanticNode};
use cc_types::{Classification, Complexity, NodeAnnotation};

/// Parse markdown/plain text into a Document node with Section children.
pub fn parse_document(
    input: &str,
    source: Option<&str>,
    classification: Classification,
) -> SemanticNode {
    let mut sections = Vec::new();
    let mut current_heading = String::new();
    let mut current_depth: u8 = 0;
    let mut current_content = String::new();

    let mut fence: Option<(char, usize)> = None;
    for line in input.lines() {
        let trimmed = line.trim();
        let mut boundary = false;
        if let Some(marker) = trimmed.chars().next().filter(|c| matches!(c, '`' | '~')) {
            let count = trimmed.chars().take_while(|c| *c == marker).count();
            if count >= 3 {
                boundary = true;
                match fence {
                    None => fence = Some((marker, count)),
                    Some((open, size))
                        if open == marker
                            && count >= size
                            && trimmed[count..].trim().is_empty() =>
                    {
                        fence = None
                    }
                    _ => {}
                }
            }
        }
        let hashes = trimmed.chars().take_while(|c| *c == '#').count();
        if fence.is_none()
            && !boundary
            && (1..=6).contains(&hashes)
            && line.len() - line.trim_start().len() < 4
            && trimmed[hashes..]
                .chars()
                .next()
                .is_none_or(char::is_whitespace)
        {
            // Flush previous section
            if !current_content.is_empty() || !current_heading.is_empty() {
                sections.push(make_section(
                    &current_heading,
                    current_depth,
                    &current_content,
                ));
                current_content.clear();
            }
            // Parse heading
            let hashes = trimmed.chars().take_while(|c| *c == '#').count();
            current_depth = hashes as u8;
            current_heading = trimmed[hashes..].trim().to_string();
        } else {
            if !current_content.is_empty() {
                current_content.push('\n');
            }
            current_content.push_str(line);
        }
    }

    // Flush last section
    if !current_content.is_empty() || !current_heading.is_empty() {
        sections.push(make_section(
            &current_heading,
            current_depth,
            &current_content,
        ));
    }

    SemanticNode::Document {
        doc_type: "markdown".to_string(),
        source: source.map(String::from),
        sections,
        annotation: NodeAnnotation {
            token_count: estimate_tokens(input),
            source_location: source.map(String::from),
            complexity_score: classification.complexity,
            relevance: None,
        },
        classification,
    }
}

fn make_section(heading: &str, depth: u8, content: &str) -> SemanticNode {
    SemanticNode::Section {
        heading: heading.to_string(),
        depth,
        content: content.to_string(),
        annotation: NodeAnnotation {
            token_count: estimate_tokens(content) + estimate_tokens(heading),
            source_location: None,
            complexity_score: Complexity::Low,
            relevance: None,
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::Classification;

    #[test]
    fn parse_simple_markdown() {
        let input = "# Title\n\nSome content here.\n";
        let node = parse_document(input, None, Classification::default());
        match node {
            SemanticNode::Document { sections, .. } => {
                assert_eq!(sections.len(), 1);
                match &sections[0] {
                    SemanticNode::Section { heading, depth, .. } => {
                        assert_eq!(heading, "Title");
                        assert_eq!(*depth, 1);
                    }
                    other => panic!("Expected Section, got {:?}", std::mem::discriminant(other)),
                }
            }
            other => panic!(
                "Expected Document, got {:?}",
                std::mem::discriminant(&other)
            ),
        }
    }

    #[test]
    fn parse_multi_section_markdown() {
        let input = "# Intro\n\nIntro text.\n\n## Details\n\nDetail text.\n";
        let node = parse_document(input, None, Classification::default());
        if let SemanticNode::Document { sections, .. } = node {
            assert_eq!(sections.len(), 2);
        } else {
            panic!("Expected Document");
        }
    }

    #[test]
    fn parse_document_with_source() {
        let node = parse_document("# Title\n", Some("README.md"), Classification::default());
        if let SemanticNode::Document {
            annotation, source, ..
        } = node
        {
            assert_eq!(annotation.source_location.as_deref(), Some("README.md"));
            assert_eq!(source.as_deref(), Some("README.md"));
        } else {
            panic!("Expected Document");
        }
    }

    #[test]
    fn parse_plain_text_no_headings() {
        let input = "This is just some plain text.\nWith multiple lines.\n";
        let node = parse_document(input, None, Classification::default());
        if let SemanticNode::Document {
            sections,
            annotation,
            ..
        } = node
        {
            assert_eq!(sections.len(), 1);
            assert!(annotation.token_count > 0);
        } else {
            panic!("Expected Document");
        }
    }
}
