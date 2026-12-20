//! Observability and evaluation for AgentQila.
//!
//! Provides entity extraction, inline evaluation (groundedness, relevancy,
//! hallucination detection), online span tracking, ROUGE-L scoring,
//! an eval store for persistence, and Compression-Based Evaluation (CBE).

#![deny(missing_docs)]

pub mod entities;
pub mod inline;
pub mod online;
pub mod rouge;
pub mod store;
pub mod types;
pub mod cbe;
pub mod prompt_scoring;
pub mod overview_tiles;
pub mod metric_defs;
pub mod widgets;
pub mod quality_ab;
pub mod matrix;
pub mod eval;
pub mod coverage;
pub mod capability_coverage;
pub mod spans;

pub use entities::{extract_entities, extract_keywords, is_common_term, Entity, EntityType};
pub use inline::{groundedness, relevancy, detect_hallucinations, validate_tool_calls};
pub use online::{aggregate_span, detect_task_completion, detect_error_patterns};
pub use rouge::rouge_l;
pub use store::{EvalStore, InMemoryStore, StoreError};
pub use types::*;

// CBE re-exports
pub use cbe::{
    ContextSource, TraceContext, RollingManifest, ManifestLayer,
    ProvenanceResult, ProvenanceStatus,
    CbeGroundedness, CbeHallucination, CbeRelevancy, CbeEvaluation,
    cbe_groundedness, cbe_hallucination, cbe_relevancy, evaluate_cbe,
};
