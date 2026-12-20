//! Reply slots (CT9): every text a whole (non-streamed) reply carries back to the client, so whole-reply scanning
//! reads all of it.
//!
//! - Anthropic: each `content[k]` text block's `text`, and the string values of each `tool_use` block's `input`.
//! - OpenAI chat: per `choices[k].message`, `content` (a string, or the text of its text parts), `refusal`, and the
//!   string values of each `tool_calls[j].function.arguments` (one opaque slot when they do not parse) and of a
//!   legacy `function_call.arguments`.
//!
//! - Gemini: see [`crate::gemini::reply_slots`] (`candidates[k].content.parts[j]`).
//! - OpenAI Responses: see [`crate::responses::reply_slots`] (`output[]` items; the echoed `instructions`).
//!
//! Every reply slot is role `assistant`, source `llm_call`, not typed and `scan_only` (replies are never
//! compressed). Empty strings are skipped.
use crate::anthropic::is_type;
use crate::openai_chat::message_slots;
use crate::path::{at, string_slots, PathPart};
use crate::{Family, Mode, Slot, Source};
use serde_json::Value;

fn slot(path: Vec<PathPart>, tool_input: bool) -> Slot {
    Slot { path, inner: None, role: "assistant".into(), source: Source::LlmCall, typed: false, tool_input, mode: Mode::ScanOnly }
}

fn anthropic(reply: &Value) -> Vec<Slot> {
    let mut out = Vec::new();
    for (k, b) in reply.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let base = [PathPart::Key("content"), PathPart::Index(k)];
        if is_type(b, "text") && b.get("text").and_then(Value::as_str).is_some_and(|s| !s.is_empty()) {
            let mut p = base.to_vec();
            p.push(PathPart::Key("text"));
            out.push(slot(p, false));
        } else if is_type(b, "tool_use") && b.get("input").is_some_and(|x| x.is_object() || x.is_array()) {
            let mut p = base.to_vec();
            p.push(PathPart::Key("input"));
            let mut paths = Vec::new();
            string_slots(b.get("input").unwrap_or(&Value::Null), &p, &mut paths);
            out.extend(
                paths
                    .into_iter()
                    .filter(|s| at(reply, s).and_then(Value::as_str).is_some_and(|t| !t.is_empty()))
                    .map(|s| slot(s, true)),
            );
        }
    }
    out
}

fn openai_chat(reply: &Value) -> Vec<Slot> {
    let mut out = Vec::new();
    for (k, c) in reply.get("choices").and_then(Value::as_array).into_iter().flatten().enumerate() {
        let Some(m) = c.get("message").filter(|m| m.is_object()) else { continue };
        let base = [PathPart::Key("choices"), PathPart::Index(k), PathPart::Key("message")];
        let mut found = Vec::new();
        message_slots(m, &base, Source::LlmCall, false, &mut found);
        out.extend(found.into_iter().map(|s| Slot { role: "assistant".into(), mode: Mode::ScanOnly, ..s }));
    }
    out
}

/// The text slots of a whole reply (see the module docs).
pub fn reply_slots(family: Family, reply: &Value) -> Vec<Slot> {
    match family {
        Family::Anthropic => anthropic(reply),
        Family::OpenaiChat => openai_chat(reply),
        Family::OpenaiResponses => crate::responses::reply_slots(reply),
        Family::CohereChat => crate::cohere_chat::reply_slots(reply),
        Family::BedrockConverse => crate::bedrock_converse::reply_slots(reply),
        Family::Gemini => crate::gemini::reply_slots(reply),
    }
}
