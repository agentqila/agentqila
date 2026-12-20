#![deny(missing_docs)]
//! Turn model and file-event extraction for agent handoffs.

pub mod agents;
pub mod analysis;
pub mod events;
pub mod model;
pub mod render;
pub mod transcript;

pub use model::*;
