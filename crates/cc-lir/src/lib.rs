#![deny(missing_docs)]
//! Low-Level IR (Token Stream) for AgentQila.

/// Token Stream types: chunks, formats, and the stream container.
pub mod stream;
pub use stream::{ChunkFormat, StreamChunk, TokenStream};
