//! Proxy hardening core (plan 2026-11-07, D2/D3): Rust decides *what* timeout to set and *what* the client is told;
//! Python performs the socket I/O. No I/O and no clock reads in this crate.
pub mod circuit;
pub mod completion;
pub mod deadline;
pub mod errors;
pub mod outbox;
