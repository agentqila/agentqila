#![deny(missing_docs)]
//! Core types for AgentQila.

pub mod annotation;
pub mod audit;
pub mod classification;
pub mod config;
pub mod constraints;
pub mod source;

pub use annotation::NodeAnnotation;
pub use audit::{AcceptedEdit, ProposedEdit};
pub use classification::{Classification, Complexity, ContentType, Density, StructuralRole};
pub use config::{CompilerConfig, OptLevel};
pub use constraints::{ConstraintError, OptimizationConstraints};
pub use source::{SourceId, SourceInput, SourceRef};
