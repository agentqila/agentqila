//! The durable compile checkpoint (spec and plan: docs/superpowers/plans/2026-10-23-c3-r3-cache-recovery.md).
//!
//! A restarted proxy must send the same bytes for resent history as before the restart, so the provider's prompt
//! cache still hits. The bytes depend on the parameters each item was first compiled with (its level and, for
//! oversized tool output, the kept sentence positions). This crate records those **decisions**, never content:
//! - [`key`]: the per-install 32-byte checkpoint key (never printed; only its fingerprint);
//! - [`digest`]: the scope string and keyed, domain-separated 128-bit digests (scope, item, output, seen piece, MAC);
//! - [`pin`]: the per-item record and its compact binary encoding (decoding refuses anything malformed);
//! - [`compat`]: the compiler compatibility fingerprint and the per-conversation [`compat::ScopeHeader`];
//! - [`book`]: the bounded, thread-safe in-memory [`book::PinBook`] (TTL, caps, LRU eviction, dirty set);
//! - [`seen`]: the record-once [`seen::SeenBook`] (which resent pieces were already recorded) and its payload;
//! - [`rows`]: column values for a database store and the verification of a read (no I/O);
//! - [`mod@file`]: the local [`file::FileStore`] (snapshot + journal, per-record MAC, lock, torn-tail and corruption
//!   handling, size cap, user-only permissions) — the only module here that touches the file system.
//!
//! No I/O happens outside [`mod@file`]: hosts load records in and flush drained records out. Every fault is an
//! [`Error`] or [`file::StoreError`] code or a counted skip, never a panic, and the worst outcome of any checkpoint
//! fault is a cold compile (a cache miss).
#![deny(missing_docs)]
#![forbid(unsafe_code)]

pub mod book;
pub mod compat;
pub mod digest;
pub mod file;
pub mod key;
pub mod pin;
pub mod rows;
pub mod seen;

pub use book::{BookConfig, BookStats, DrainedPin, InsertOutcome, LoadReport, PinBook};
pub use compat::{Compat, ScopeHeader};
pub use digest::{
    digest_eq, item_digest, out_digest, record_mac, scope, scope_id, seen_digest, seen_digest_bytes, Digest,
    ItemFields,
};
pub use file::{FileStore, FileStoreConfig, Loaded, StoreError, StoredConversation};
pub use key::Key;
pub use pin::Pin;
pub use seen::{ConvMeta, SeenBook, SeenConfig, SeenDrained, SeenRequest};

use std::fmt;

/// Every refusal in this crate, as a stable code (see [`Error::code`]). Messages never echo input.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Error {
    /// A key that is not exactly 64 hex characters.
    BadKey,
    /// A scope part that is empty where required, too long, or contains the unit separator.
    BadScope,
    /// A workspace id that is too long or contains a control character.
    BadWorkspace,
    /// A hex digest that is not exactly 32 hex characters.
    BadDigest,
    /// The encoded record ends early.
    Truncated,
    /// An encoded record with an unknown version.
    BadVersion,
    /// An encoded record with unknown flag bits.
    BadFlags,
    /// A level above 3 (O3).
    BadLevel,
    /// A mask that is not strictly increasing, or overflows `u32`.
    BadMask,
    /// A mask with more than [`pin::MAX_MASK_LEN`] positions.
    MaskTooLong,
    /// An overlong or non-canonical varint.
    BadVarint,
    /// Bytes left after a complete record.
    TrailingBytes,
    /// A database row value out of range (a time that is not a `u32` of seconds).
    BadRow,
    /// A database row that is not the conversation (scope id and workspace) the host asked for.
    RowMismatch,
    /// A `seen` payload or row that is malformed or over its bounds.
    BadSeen,
}

impl Error {
    /// The stable code counted in `/__cc_status.checkpoint` and used by the conformance fixtures.
    pub fn code(&self) -> &'static str {
        match self {
            Error::BadKey => "bad_key",
            Error::BadScope => "bad_scope",
            Error::BadWorkspace => "bad_workspace",
            Error::BadDigest => "bad_digest",
            Error::Truncated => "truncated",
            Error::BadVersion => "bad_version",
            Error::BadFlags => "bad_flags",
            Error::BadLevel => "bad_level",
            Error::BadMask => "bad_mask",
            Error::MaskTooLong => "mask_too_long",
            Error::BadVarint => "bad_varint",
            Error::TrailingBytes => "trailing_bytes",
            Error::BadRow => "bad_row",
            Error::RowMismatch => "row_mismatch",
            Error::BadSeen => "bad_seen",
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl std::error::Error for Error {}
