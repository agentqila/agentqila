#![deny(missing_docs)]
//! Top-level compiler pipeline for AgentQila.

pub mod budget;
pub mod cache;
pub mod config;
pub mod scope;
pub mod shadow;
pub mod content_type;
pub mod lru;
pub mod process;
pub mod pipeline;
pub mod request;

pub use cache::{CacheScope, CompileCache, CachedEntry, CacheStats};
pub use pipeline::{CompileError, CompileResult, CompileStats, ContextCompiler};
