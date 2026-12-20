//! A2A 1.0 gateway decisions for the AgentQila (C3 R4, decisions AG3, AG10, AG13-AG18, AG23, AG24, AG30):
//! pure functions over JSON, no I/O, never panics on any input, fails closed. Python carries HTTP, SSE, SQL and DNS
//! and asks this crate through [`api::handle`] (contract 1).
//!
//! - [`card`]: agent card snapshots (RFC 8785 canonical JSON, SHA-256 digest), diffs and the republished card.
//! - [`methods`]: the `A2A-Version` check, the method allow-list and the JSON-RPC refusal shape.
//! - [`ids`]: gateway task / context ids and the binding check.
//! - [`parts`]: message part classification and CC metadata stripping.
//! - [`push`]: the push URL rule and the public-address rule.
//! - [`gate`]: [`gate::A2aGate`], the per-request gate (client and server sides), over [`content`] (secret guard and
//!   moderation of parts) and [`stream`] (carry windows of chunked artifacts).
pub mod api;
pub mod card;
pub mod content;
pub mod gate;
pub mod ids;
pub mod json;
pub mod methods;
pub mod parts;
pub mod push;
pub mod stream;

pub use api::handle;
pub use gate::A2aGate;
