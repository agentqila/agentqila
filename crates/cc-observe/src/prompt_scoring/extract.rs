//! Split an Anthropic Messages request into its three prompts.
//!
//! Claude Code has no separate field for project instructions: CLAUDE.md,
//! memory, skills and git context arrive as `<system-reminder>` blocks inside
//! user messages. Persistent reminders form the domain prompt; transient ones
//! (notifications, environment updates) are dropped; the rest of the user
//! message is what the person typed.

use std::collections::HashSet;

use serde::Serialize;
use serde_json::Value;

const OPEN: &str = "<system-reminder>";
const CLOSE: &str = "</system-reminder>";
const PREV_ASSISTANT_CHARS: usize = 8000;

/// Markers of reminders that carry standing context. Anything unmatched is
/// treated as transient so it never pollutes the domain prompt.
const PERSISTENT: &[&str] = &[
    "Contents of ",
    "# claudeMd",
    "# gitStatus",
    "# userEmail",
    "# currentDate",
    "skills are available",
    "As you answer the user's questions, you can use the following context",
];

/// One prompt with its version hash and token estimate.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct PromptPart {
    /// The prompt text.
    pub text: String,
    /// Stable 16-hex-char hash of kind and text.
    pub hash: String,
    /// Estimated token count.
    pub tokens: u32,
}

/// The three prompts found in one request.
#[derive(Debug, Clone, Serialize)]
pub struct ExtractedPrompts {
    /// The system prompt.
    pub system: Option<PromptPart>,
    /// Persistent system-reminder context (CLAUDE.md, memory, git status).
    pub domain: Option<PromptPart>,
    /// The latest message a person typed.
    pub user: Option<PromptPart>,
    /// Index in `messages` of the message `user` came from (the readiness instruction key, task readiness B2).
    pub user_index: Option<usize>,
    /// The request ends with a message a person typed (not tool results).
    pub human_turn: bool,
    /// Text of the assistant reply before the latest typed message (last 8000 chars).
    pub prev_assistant: String,
}

/// Hash (kind-specific) and token count for a prompt.
pub fn version(kind: &str, text: &str) -> PromptPart {
    let mut h = blake3::Hasher::new();
    h.update(kind.as_bytes());
    h.update(&[0]);
    h.update(text.as_bytes());
    PromptPart {
        text: text.to_string(),
        hash: h.finalize().to_hex()[..16].to_string(),
        tokens: cc_hir::estimate_tokens(text),
    }
}

/// (reminder bodies, remaining text), both trimmed.
pub fn split_reminders(text: &str) -> (Vec<String>, String) {
    let mut reminders = Vec::new();
    let mut rest = String::new();
    let mut i = 0;
    while let Some(s) = text[i..].find(OPEN) {
        let start = i + s;
        rest.push_str(&text[i..start]);
        let body = start + OPEN.len();
        match text[body..].find(CLOSE) {
            Some(e) => {
                reminders.push(text[body..body + e].trim().to_string());
                i = body + e + CLOSE.len();
            }
            None => {
                reminders.push(text[body..].trim().to_string());
                i = text.len();
            }
        }
    }
    rest.push_str(&text[i..]);
    (reminders, rest.trim().to_string())
}

/// Whether a reminder carries standing context rather than a transient notice.
pub fn is_persistent(reminder: &str) -> bool {
    PERSISTENT.iter().any(|m| reminder.contains(m))
}

/// (text pieces, has a tool_result block) of one message.
fn message_texts(msg: &Value) -> (Vec<String>, bool) {
    match msg.get("content") {
        Some(Value::String(s)) => (vec![s.clone()], false),
        Some(Value::Array(blocks)) => {
            let mut texts = Vec::new();
            let mut tool = false;
            for b in blocks {
                match b.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        if let Some(t) = b.get("text").and_then(Value::as_str) {
                            texts.push(t.to_string());
                        }
                    }
                    Some("tool_result") => tool = true,
                    _ => {}
                }
            }
            (texts, tool)
        }
        _ => (Vec::new(), false),
    }
}

fn system_text(v: &Value) -> String {
    match v.get("system") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(blocks)) => blocks
            .iter()
            .filter_map(|b| b.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n\n"),
        _ => String::new(),
    }
}

fn last_chars(s: &str, n: usize) -> String {
    let count = s.chars().count();
    s.chars().skip(count.saturating_sub(n)).collect()
}

/// Split a raw Messages request body into system, domain and user prompts.
pub fn extract_prompts(body: &[u8]) -> Result<ExtractedPrompts, String> {
    let v: Value = serde_json::from_slice(body).map_err(|e| e.to_string())?;
    let messages: &[Value] = v.get("messages").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]);

    let mut domain_parts: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    // (message index, typed text) for user messages a person typed: text, no tool_result, and a `human` prompt kind
    // (cc_runs::text::classify_prompt). Task notifications, command output, hooks, nudges, continued summaries and
    // cross-session agent messages are not typed text, so they are never scored or judged as the user prompt.
    let mut typed: Vec<(usize, String)> = Vec::new();
    for (i, m) in messages.iter().enumerate() {
        if m.get("role").and_then(Value::as_str) != Some("user") {
            continue;
        }
        let (texts, has_tool) = message_texts(m);
        let mut human = Vec::new();
        for t in &texts {
            let (reminders, rest) = split_reminders(t);
            for r in reminders {
                if is_persistent(&r) && seen.insert(r.clone()) {
                    domain_parts.push(r);
                }
            }
            if !rest.is_empty() {
                human.push(rest);
            }
        }
        if !has_tool && !human.is_empty() && cc_runs::text::classify_prompt(&texts).0 == "human" {
            typed.push((i, human.join("\n")));
        }
    }

    // Last user/assistant message: Claude Code 2.1.x ends `messages` with a role "system" message.
    let last_index = messages
        .iter()
        .rposition(|m| matches!(m.get("role").and_then(Value::as_str), Some("user") | Some("assistant")));
    let human_turn = matches!((typed.last(), last_index), (Some((i, _)), Some(l)) if *i == l);
    let prev_assistant = typed
        .last()
        .and_then(|(i, _)| messages[..*i].iter().rev().find(|m| m.get("role").and_then(Value::as_str) == Some("assistant")))
        .map(|m| last_chars(&message_texts(m).0.join("\n"), PREV_ASSISTANT_CHARS))
        .unwrap_or_default();

    let sys = system_text(&v);
    Ok(ExtractedPrompts {
        system: (!sys.is_empty()).then(|| version("system", &sys)),
        domain: (!domain_parts.is_empty()).then(|| version("domain", &domain_parts.join("\n\n"))),
        user: typed.last().map(|(_, t)| version("user", t)),
        user_index: typed.last().map(|(i, _)| *i),
        human_turn,
        prev_assistant,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body(v: serde_json::Value) -> Vec<u8> { serde_json::to_vec(&v).unwrap() }

    #[test]
    fn version_hash_is_stable_and_kind_specific() {
        let a = version("system", "hello");
        assert_eq!(a, version("system", "hello"));
        assert_eq!(a.hash.len(), 16);
        assert_ne!(a.hash, version("domain", "hello").hash);
    }

    #[test]
    fn splits_reminders_from_typed_text() {
        let (r, rest) = split_reminders("<system-reminder>\nContents of CLAUDE.md\n</system-reminder>\nfix the bug");
        assert_eq!(r, vec!["Contents of CLAUDE.md".to_string()]);
        assert_eq!(rest, "fix the bug");
    }

    #[test]
    fn unterminated_reminder_takes_rest_of_text() {
        let (r, rest) = split_reminders("hi <system-reminder>Contents of x");
        assert_eq!(r, vec!["Contents of x".to_string()]);
        assert_eq!(rest, "hi");
    }

    #[test]
    fn classifies_persistent_and_transient_reminders() {
        assert!(is_persistent("Contents of C:\\repo\\CLAUDE.md (project instructions)"));
        assert!(is_persistent("# gitStatus\nCurrent branch: main"));
        assert!(!is_persistent("[SYSTEM NOTIFICATION - NOT USER INPUT] task done"));
        assert!(!is_persistent("# Environment update\n - Primary working directory"));
        assert!(!is_persistent("something unknown"));
    }

    #[test]
    fn extracts_system_domain_user_from_claude_code_request() {
        let b = body(serde_json::json!({
            "system": [{"type": "text", "text": "You are Claude Code."}, {"type": "text", "text": "Be concise."}],
            "messages": [
                {"role": "user", "content": [
                    {"type": "text", "text": "<system-reminder>Contents of CLAUDE.md: use tabs</system-reminder>"},
                    {"type": "text", "text": "<system-reminder>[SYSTEM NOTIFICATION - NOT USER INPUT] x</system-reminder>add a test"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Which module?"}]},
                {"role": "user", "content": "the parser"}
            ]
        }));
        let p = extract_prompts(&b).unwrap();
        assert_eq!(p.system.unwrap().text, "You are Claude Code.\n\nBe concise.");
        assert_eq!(p.domain.unwrap().text, "Contents of CLAUDE.md: use tabs");
        assert_eq!(p.user.unwrap().text, "the parser");
        assert!(p.human_turn);
        assert_eq!(p.prev_assistant, "Which module?");
    }

    #[test]
    fn user_index_is_the_message_index_of_the_typed_prompt() {
        // The readiness instruction key (task readiness B2) is (conversation, this index): an edit of the same turn
        // keeps the index and changes the user hash; a later turn gets a new index.
        let b = body(serde_json::json!({
            "messages": [
                {"role": "user", "content": "add a retry"},
                {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
                {"role": "user", "content": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                                             {"type": "text", "text": "now a test"}]},
                {"role": "system", "content": "s"}
            ]
        }));
        assert_eq!(extract_prompts(&b).unwrap().user_index, Some(2));
        let tool = body(serde_json::json!({
            "messages": [
                {"role": "user", "content": "run it"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}
            ]
        }));
        assert_eq!(extract_prompts(&tool).unwrap().user_index, Some(0)); // the last typed text, not a human turn
        assert_eq!(extract_prompts(&body(serde_json::json!({"messages": []}))).unwrap().user_index, None);
    }

    #[test]
    fn trailing_system_message_still_counts_as_a_human_turn() {
        // Claude Code 2.1.x ends `messages` with a role "system" message.
        let b = body(serde_json::json!({
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                                             {"type": "text", "text": "fix the bug"}]},
                {"role": "system", "content": [{"type": "text", "text": "big", "cache_control": {"type": "ephemeral"}}]}
            ]
        }));
        let p = extract_prompts(&b).unwrap();
        assert!(p.human_turn);
        assert_eq!(p.user.unwrap().text, "fix the bug");
        let mid = body(serde_json::json!({
            "messages": [
                {"role": "user", "content": "run it"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
                {"role": "system", "content": "s"}
            ]
        }));
        assert!(!extract_prompts(&mid).unwrap().human_turn);
    }

    #[test]
    fn tool_result_turn_is_not_human_and_user_is_last_typed_text() {
        let b = body(serde_json::json!({
            "system": "sys",
            "messages": [
                {"role": "user", "content": "run the tests"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                                             {"type": "text", "text": "<system-reminder>Contents of CLAUDE.md</system-reminder>"}]}
            ]
        }));
        let p = extract_prompts(&b).unwrap();
        assert!(!p.human_turn);
        assert_eq!(p.user.unwrap().text, "run the tests");
        assert_eq!(p.system.unwrap().text, "sys");
    }

    #[test]
    fn machine_prompts_are_not_a_human_turn() {
        for machine in [
            "<task-notification>build finished</task-notification>",
            "<local-command-stdout>ok</local-command-stdout>",
            "<user-prompt-submit-hook>blocked</user-prompt-submit-hook>",
            "The user hasn't heard from you in a while",
            "This session is being continued from a previous conversation. Summary: x",
            "Another Claude session sent a message: <cross-session-message from=\"p\">go</cross-session-message>",
        ] {
            let b = body(serde_json::json!({"messages": [
                {"role": "user", "content": "run the build"},
                {"role": "assistant", "content": "started"},
                {"role": "user", "content": machine}
            ]}));
            let p = extract_prompts(&b).unwrap();
            assert!(!p.human_turn, "{machine}");
            assert_eq!(p.user.unwrap().text, "run the build", "{machine}");
        }
    }

    #[test]
    fn domain_deduplicates_repeated_reminders_in_order() {
        let r = "<system-reminder>Contents of A</system-reminder>";
        let b = body(serde_json::json!({"messages": [
            {"role": "user", "content": format!("{r}one")},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": format!("{r}<system-reminder># gitStatus\nmain</system-reminder>two")}
        ]}));
        let p = extract_prompts(&b).unwrap();
        assert_eq!(p.domain.unwrap().text, "Contents of A\n\n# gitStatus\nmain");
        assert!(p.system.is_none());
    }

    #[test]
    fn prev_assistant_is_truncated_to_last_8000_chars() {
        let long = "x".repeat(9000) + "END";
        let b = body(serde_json::json!({"messages": [
            {"role": "user", "content": "a"}, {"role": "assistant", "content": long}, {"role": "user", "content": "b"}]}));
        let p = extract_prompts(&b).unwrap();
        assert_eq!(p.prev_assistant.chars().count(), 8000);
        assert!(p.prev_assistant.ends_with("END"));
    }

    #[test]
    fn invalid_json_is_an_error() {
        assert!(extract_prompts(b"not json").is_err());
    }
}
