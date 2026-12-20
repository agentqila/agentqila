#![deny(missing_docs)]
//! Content safety scanning: PII detection, redaction, and hot list enforcement.

pub mod command_head;
pub mod debug_switch;
pub mod envelope; pub mod guardrails;
pub mod eval_coverage;
pub mod eval_judging;
pub mod eval_trace_view;
pub mod hotlist;
pub mod injection_report;
pub mod features;
pub mod instance_settings;
pub mod provider_keys;
pub mod settings_story;
pub mod moderation;
pub mod doctor;
pub mod onboarding;
mod moderation_lexicon;
pub mod monitor;
pub mod patterns;
pub mod policy;
pub mod privacy;
pub mod redteam;
pub mod restore;
pub mod scanner;
pub mod secret_findings;
pub mod secret_guard;
pub mod secret_ref;
pub mod storage;
pub mod stream_hold;
pub mod types;
pub mod vault;

pub use guardrails::GuardrailEngine;
pub use moderation::{Category, Hit, Moderator, ReplyCheck, ReplyModerator, Severity as ModerationSeverity, Tally};
pub use hotlist::HotList;
pub use monitor::MonitorConfig;
pub use policy::{PolicyCheck, PolicyConfigYaml, PolicyEngine, PolicyRuleConfig, PolicyViolation};
pub use scanner::SafetyScanner;
pub use storage::{protect_for_storage, Protection, StoredText};
pub use restore::{RequestVault, RestoreStats, Restorer, StreamRestorer, DEFAULT_VAULT_TYPES};
pub use vault::{scan_and_tokenize, scan_and_tokenize_filtered, tokenize_pii, tokenize_pii_fpt};
pub use types::{
    BlockMatch, FlagMatch, GuardrailAction, GuardrailResult, GuardrailTrigger,
    ModerationMatch, PIIMatch, SafetyError, ScanResult, SecretMatch, Severity,
};
