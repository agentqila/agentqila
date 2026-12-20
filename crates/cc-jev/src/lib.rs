#![deny(missing_docs)]
//! Jev state machine classifier for AgentQila.
//!
//! Two-tier classification:
//! 1. Rule-based Jev (0.1ms) — regex patterns, always available
//! 2. Neural fallback (1-5ms) — keyword scoring or Candle transformer
//!
//! Enable `neural` feature for Candle-based transformer classification.

pub mod classifier;
pub mod hybrid;
pub mod neural;
pub mod rules;

pub use classifier::{Classifier, JevClassifier};
pub use hybrid::HybridClassifier;
pub use neural::{NeuralClassifier, NeuralConfig};
