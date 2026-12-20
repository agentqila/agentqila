//! The one run-state machine (operations-control-plane plan, section 3.3).
//!
//! Slice O0: the stall rules that stuck alerts used to evaluate inline ([`rules_stuck`]).
//! Slice O1: the reducer ([`state`]: `Fact`, `reduce`, `fold`, `assess`), whose stall thresholds are those rules.

pub mod rules_stuck;
pub mod controls;
pub mod ops;
pub mod proxy_facts;
pub mod state;

pub use state::{assess, fold, reduce, Assessment, Fact, RunState, StateName};
