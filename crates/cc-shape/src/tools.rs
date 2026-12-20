//! Tool events (CT18): the tool calls a request's history starts and the results it carries, for the runaway
//! guard's facts in either family.
use crate::{anthropic, bedrock_converse, cohere_chat, gemini, openai_chat, responses, Family};
use serde::Serialize;
use serde_json::Value;

/// One tool call start or result, in message order.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ToolEvent {
    /// A tool call the assistant made: Anthropic `tool_use`, OpenAI `tool_calls` entry.
    Start {
        /// Index of the message in `messages`.
        message: usize,
        /// The call id (`""` when missing).
        id: String,
        /// The tool name (`""` when missing).
        name: String,
        /// The input: Anthropic's `input` as sent; OpenAI's parsed `arguments` (the raw string when they do not
        /// parse).
        input: Value,
    },
    /// A tool result: Anthropic `tool_result` in a user message, OpenAI `tool` message.
    Result {
        /// Index of the message in `messages`.
        message: usize,
        /// The id of the call it answers (`""` when missing).
        id: String,
        /// The result says it failed (Anthropic: a literal `is_error: true`; OpenAI: never).
        is_error: bool,
    },
}

/// The request's tool events, in message order (see [`ToolEvent`]).
pub fn tool_events(family: Family, body: &Value) -> Vec<ToolEvent> {
    match family {
        Family::Anthropic => anthropic::tool_events(body),
        Family::OpenaiChat => openai_chat::tool_events(body),
        Family::OpenaiResponses => responses::tool_events(body),
        Family::CohereChat => cohere_chat::tool_events(body),
        Family::BedrockConverse => bedrock_converse::tool_events(body),
        Family::Gemini => gemini::tool_events(body),
    }
}
