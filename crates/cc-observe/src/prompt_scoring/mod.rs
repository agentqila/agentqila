//! Prompt scoring: split a request into its system, domain and user prompts
//! and score them with fast rule-based checks. Runs on every proxied request,
//! so everything here must stay cheap.

pub mod extract;
pub mod rules;

pub use extract::{extract_prompts, is_persistent, split_reminders, version, ExtractedPrompts, PromptPart};
pub use rules::{compressibility, cost_cache, duplicate_findings, volatile_items, DimensionScore, Finding};
