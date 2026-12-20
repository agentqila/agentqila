//! Parser for conversation content.

use cc_hir::{estimate_tokens, SemanticNode};
use cc_types::{Classification, Complexity, NodeAnnotation};

/// Parse conversation text (role: content format) into a Conversation node.
pub fn parse_conversation(input: &str, classification: Classification) -> SemanticNode {
    let mut messages = Vec::new();
    let mut current_role = String::new();
    let mut current_content = String::new();
    let mut turn: u32 = 0;

    for line in input.lines() {
        // Try to detect "role: content" pattern
        if let Some(colon_pos) = line.find(':') {
            let potential_role = line[..colon_pos].trim().to_lowercase();
            if matches!(
                potential_role.as_str(),
                "user" | "assistant" | "system" | "human" | "ai" | "bot"
            ) {
                // Preserve unlabelled preamble rather than overwriting it.
                if current_role.is_empty() && !current_content.is_empty() {
                    messages.push(make_message("context", &current_content, turn));
                    turn += 1;
                    current_content.clear();
                }
                // Flush previous message
                if !current_role.is_empty() {
                    messages.push(make_message(&current_role, &current_content, turn));
                    turn += 1;
                    current_content.clear();
                }
                current_role = potential_role;
                current_content = line[colon_pos + 1..].trim().to_string();
                continue;
            }
        }
        // Continuation of current message
        if !current_content.is_empty() {
            current_content.push('\n');
        }
        current_content.push_str(line);
    }

    // Flush last message
    if !current_role.is_empty() {
        messages.push(make_message(&current_role, &current_content, turn));
    } else if !current_content.is_empty() {
        messages.push(make_message("context", &current_content, turn));
    }

    SemanticNode::Conversation {
        messages,
        annotation: NodeAnnotation {
            token_count: estimate_tokens(input),
            source_location: None,
            complexity_score: classification.complexity,
            relevance: None,
        },
        classification,
    }
}

fn make_message(role: &str, content: &str, turn: u32) -> SemanticNode {
    SemanticNode::Message {
        role: role.to_string(),
        content: content.to_string(),
        turn,
        annotation: NodeAnnotation {
            token_count: estimate_tokens(content),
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
    fn parse_simple_conversation() {
        let input = "user: What is Rust?\nassistant: Rust is a systems programming language.\n";
        let node = parse_conversation(input, Classification::default());
        match node {
            SemanticNode::Conversation { messages, .. } => {
                assert_eq!(messages.len(), 2);
                match &messages[0] {
                    SemanticNode::Message { role, turn, .. } => {
                        assert_eq!(role, "user");
                        assert_eq!(*turn, 0);
                    }
                    other => panic!("Expected Message, got {:?}", std::mem::discriminant(other)),
                }
                match &messages[1] {
                    SemanticNode::Message { role, turn, .. } => {
                        assert_eq!(role, "assistant");
                        assert_eq!(*turn, 1);
                    }
                    other => panic!("Expected Message, got {:?}", std::mem::discriminant(other)),
                }
            }
            other => panic!(
                "Expected Conversation, got {:?}",
                std::mem::discriminant(&other)
            ),
        }
    }

    #[test]
    fn parse_multiline_message() {
        let input = "user: Hello\nThis continues.\nassistant: Hi!\n";
        let node = parse_conversation(input, Classification::default());
        if let SemanticNode::Conversation { messages, .. } = node {
            assert_eq!(messages.len(), 2);
            if let SemanticNode::Message { content, .. } = &messages[0] {
                assert!(content.contains("Hello"));
                assert!(content.contains("This continues."));
            }
        } else {
            panic!("Expected Conversation");
        }
    }

    #[test]
    fn parse_empty_conversation_returns_conversation_node() {
        let node = parse_conversation("", Classification::default());
        match node {
            SemanticNode::Conversation { messages, .. } => {
                assert_eq!(messages.len(), 0);
            }
            other => panic!(
                "Expected Conversation, got {:?}",
                std::mem::discriminant(&other)
            ),
        }
    }

    #[test]
    fn parse_system_role() {
        let input = "system: You are a helpful assistant.\nuser: Hello.\n";
        let node = parse_conversation(input, Classification::default());
        if let SemanticNode::Conversation { messages, .. } = node {
            assert_eq!(messages.len(), 2);
            if let SemanticNode::Message { role, .. } = &messages[0] {
                assert_eq!(role, "system");
            }
        }
    }
}
