#![deny(missing_docs)]
//! Compilation manifest for restore/inspect of optimized context.

pub mod context_units;
pub mod correlation;
pub mod flight;
pub mod manifest;
pub mod recorder;
pub mod types;
pub mod workbench;
pub mod workflow;

pub use manifest::{CompilationManifest, ManifestSummary};
pub use recorder::ManifestRecorder;
pub use types::{ManifestAction, ManifestEntry, OriginalContent};
