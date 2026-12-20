#![deny(missing_docs)]
//! Mid-Level IR (Token Graph) for AgentQila.
//!
//! Provides the [`TokenGraph`] data structure and the [`lower`] function
//! that converts a [`cc_hir::SemanticTree`] into a `TokenGraph`.

pub mod graph;
pub mod lowering;

pub use graph::{Edge, EdgeKind, GraphNode, GraphNodeId, TokenGraph};
pub use lowering::lower;
