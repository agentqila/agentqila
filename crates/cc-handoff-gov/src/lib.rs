//! Governed context handoffs: what one agent may pass to another, decided in one place.
//!
//! Spec: docs/superpowers/specs/2026-10-16-governed-handoff-m1-design.md. A sender seals a [`package::GovernedPackage`]
//! (a keyed MAC over its canonical form, [`canonical`]); the recipient's `governor::Governor` verifies it, runs the
//! built-in checks (integrity, expiry, project, recipient, replay, blocked set), resolves each control through the
//! precedence rule (org mandatory, then project, then client default) from the versioned policy (conditions
//! evaluated by `cc-rules`), redacts with `cc-safety`, and returns the released items and a decision record that
//! never holds content. Derived copies inherit their parents' restrictions.
//!
//! No I/O anywhere: hosts pass keys, configuration, time and package JSON in, and store the returned record.
//!
//! Bounded state, per governor: the replay set holds at most `governor::MAX_REPLAY_ENTRIES` (100,000) entries and
//! the blocked set at most `governor::MAX_BLOCKED_ENTRIES` (1,000,000). A full replay set (after expired entries are
//! dropped) blocks the import that needs a slot with `engine_error`; live entries are never evicted. A full blocked
//! set blocks every import with `engine_error` until the host restores a smaller set or clears it, so blocked
//! content never comes back because the set ran out of room. Only verified packages enter either set.
#![deny(missing_docs)]

pub mod canonical;
pub mod derive;
pub mod governor;
pub mod package;
pub mod policy;
pub mod precedence;
pub mod record;

pub use derive::{compress_item, derive_item, DeriveError};
pub use governor::{BlockedEntry, BlockedKind, Decision, Governor, GovernorConfig, ReplayEntry, RestoreSummary};
pub use package::{Form, GovernedPackage, Item, PackageDraft, Restrictions, SealError};
pub use policy::HandoffPolicy;
pub use precedence::{Deployment, Effect, Tier};
pub use record::{DecisionRecord, Verdict};
