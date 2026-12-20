//! Attachment-aware context compilation (spec: docs/superpowers/specs/2026-10-17-attachment-aware-compilation-design.md).
//!
//! Stages 0-2: [`capability`] (the versioned provider capability registry), [`estimate`] (token estimates with
//! provenance, prices applied separately), [`observe`] (content-free descriptors of the attachments in one request
//! body), [`registry`] (bounded process state: descriptors, occurrences, file-reference mappings). No network, no
//! file parsing beyond image headers, no I/O: hosts pass bytes in and store what comes out.
#![deny(missing_docs)]

pub mod capability;
pub mod estimate;
pub mod observe;
pub mod observer;
pub mod registry;
