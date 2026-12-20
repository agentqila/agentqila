//! Opt-in content capture of an embedded call (spec 2026-11-21-embedded-content-capture, D2): the text of the newest
//! message of the request and of the reply, redacted before it leaves the process. Pure: the runtime decides WHETHER
//! (the signed bundle's policy, [`crate::bundle::ContentPolicy::uploads`]) and calls this only then.
//!
//! A slot is captured only if the secret guard finds no secret in it (a slot with one is never captured, redacted or
//! not: `on_secrets: warn` lets such a request through, and its text is not ours to keep), it is not the guard's block
//! marker, and its PII is replaced one way. Text longer than [`crate::ingest::MAX_CONTENT_BYTES`] is cut at a character
//! boundary and says so. At most [`MAX_RECORDS`] texts per call.
use crate::ingest::MAX_CONTENT_BYTES;
use cc_safety::secret_guard::{self, BLOCK_PREFIX};
use cc_safety::SafetyScanner;
use cc_shape::path::PathPart;
use cc_shape::{Family, Slot, Source};
use serde_json::Value;

/// The most texts one call captures.
pub const MAX_RECORDS: usize = 32;

/// One captured text.
#[derive(Debug, Clone, PartialEq)]
pub struct Captured {
    /// `system`, `user`, `assistant` or `tool`.
    pub role: &'static str,
    /// The context kind of the slot (its guard source).
    pub slot: &'static str,
    /// The redacted text.
    pub text: String,
    /// Cut at the size bound.
    pub truncated: bool,
}

fn role_of(s: &Slot) -> &'static str {
    match (s.role.as_str(), s.source) {
        (_, Source::Tool | Source::Agent | Source::Rag | Source::Mcp) => "tool",
        ("system" | "developer", _) | (_, Source::System) => "system",
        ("assistant" | "model", _) => "assistant",
        _ => "user",
    }
}

fn message_index(s: &Slot) -> Option<usize> {
    match s.path.get(1) {
        Some(PathPart::Index(n)) => Some(*n),
        _ => None,
    }
}

fn redact(scanner: &SafetyScanner, text: &str) -> Option<(String, bool)> {
    let (cut, truncated) = if text.len() > MAX_CONTENT_BYTES {
        let mut n = MAX_CONTENT_BYTES;
        while !text.is_char_boundary(n) {
            n -= 1;
        }
        (&text[..n], true)
    } else {
        (text, false)
    };
    if cut.trim().is_empty() || cut.starts_with(BLOCK_PREFIX) {
        return None;
    }
    let d = secret_guard::detect(scanner, cut, true);
    if !d.scanned || d.secrets_count > 0 {
        return None;
    }
    Some((d.text, truncated))
}

fn push(out: &mut Vec<Captured>, scanner: &SafetyScanner, role: &'static str, slot: &'static str, text: Option<String>) {
    if out.len() >= MAX_RECORDS {
        return;
    }
    if let Some((text, truncated)) = text.and_then(|t| redact(scanner, &t)) {
        out.push(Captured { role, slot, text, truncated });
    }
}

/// The texts to capture: the slots of the request's newest message (the system prompt and older history are not
/// captured again on every call), then the reply's text slots.
pub fn texts(
    scanner: &SafetyScanner,
    family: Family,
    request: Option<&Value>,
    reply: Option<&Value>,
) -> Vec<Captured> {
    let mut out = Vec::new();
    if let Some(body) = request {
        let slots = cc_shape::slots(family, body);
        let newest = slots.iter().filter_map(message_index).max();
        let picked: Vec<Slot> = slots
            .into_iter()
            .filter(|s| !s.tool_input && newest.is_some() && message_index(s) == newest)
            .collect();
        let texts = cc_shape::slot_texts(body, &picked);
        for (s, t) in picked.iter().zip(texts) {
            push(&mut out, scanner, role_of(s), s.source.as_str(), t);
        }
    }
    if let Some(body) = reply {
        let slots: Vec<Slot> = cc_shape::reply_slots(family, body).into_iter().filter(|s| !s.tool_input).collect();
        let texts = cc_shape::slot_texts(body, &slots);
        for (s, t) in slots.iter().zip(texts) {
            push(&mut out, scanner, "assistant", s.source.as_str(), t);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn sc() -> SafetyScanner {
        SafetyScanner::new()
    }

    #[test]
    fn newest_message_and_reply_are_captured_with_pii_replaced() {
        let body = json!({"system": "be brief", "messages": [
            {"role": "user", "content": "OLD_HISTORY_CANARY"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "please mail canary.person@example.com the report"}]});
        let reply = json!({"role": "assistant", "content": [{"type": "text", "text": "sent it"}]});
        let got = texts(&sc(), Family::Anthropic, Some(&body), Some(&reply));
        let all: Vec<&str> = got.iter().map(|c| c.text.as_str()).collect();
        assert_eq!(got.len(), 2, "{all:?}");
        assert_eq!(got[0].role, "user");
        assert!(got[0].text.contains("please mail") && !got[0].text.contains("canary.person@example.com"));
        assert!(!all.iter().any(|t| t.contains("OLD_HISTORY_CANARY") || t.contains("be brief")));
        assert_eq!((got[1].role, got[1].text.as_str()), ("assistant", "sent it"));
    }

    #[test]
    fn a_slot_with_a_secret_is_never_captured() {
        let key = format!("{}{}", "AKIA", "IOSFODNN7EXAMPLE");
        let body = json!({"messages": [{"role": "user", "content": format!("deploy with {key} now")}]});
        let reply = json!({"role": "assistant", "content": [{"type": "text", "text": format!("the key {key} works")}]});
        assert!(texts(&sc(), Family::Anthropic, Some(&body), Some(&reply)).is_empty());
    }

    #[test]
    fn the_guards_block_marker_and_empty_text_are_not_captured_and_long_text_is_cut() {
        let body = json!({"messages": [{"role": "user", "content": [
            {"type": "text", "text": "[BLOCKED by guardrail]"}, {"type": "text", "text": "  "}]}]});
        assert!(texts(&sc(), Family::Anthropic, Some(&body), None).is_empty());
        let long = "é".repeat(MAX_CONTENT_BYTES);
        let body = json!({"messages": [{"role": "user", "content": long}]});
        let got = texts(&sc(), Family::Anthropic, Some(&body), None);
        assert_eq!(got.len(), 1);
        assert!(got[0].truncated && got[0].text.len() <= MAX_CONTENT_BYTES);
    }
}
