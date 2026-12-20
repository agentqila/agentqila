//! AgentQila WASM bindings for browsers and edge workers (Cloudflare Workers, Deno, ...).
//!
//! Features: `compress` (default: dictionary/shorthand compression, token and cost estimates) and `rules` (the guard
//! rule engine: validation, descriptions, catalogue, templates, and the `RuleEngine` class). The Guard page builds
//! `--no-default-features --features rules` to keep its download small.
#[cfg(feature = "compress")]
mod compress;
#[cfg(feature = "compress")]
pub use compress::*;
#[cfg(feature = "rules")]
mod rules;
#[cfg(feature = "rules")]
pub use rules::*;
