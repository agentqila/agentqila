//! Governed telemetry: what AgentQila may send outside Postgres, enforced in one place.
//!
//! Spec: docs/superpowers/specs/2026-10-13-otel-export-design.md (v3). The field catalog ([`catalog`]) is the single
//! source of truth; [`guard::ExportGuard`] enforces it (allowlist, level, kind validation, HMAC pseudonyms).
//! [`records`] turns a finished request or a batch of guard firings into guard-filtered span/metric/log records.
//! The data sheet ([`datasheet`]) is rendered from the same catalog. [`classify`] reads the tool decisions in a
//! request's newest user turn, [`tracker`] keeps the per-conversation gap and dedupe state, [`safety`] is the
//! never-suggest policy for allow-rule suggestions.
//!
//! No I/O anywhere: hosts read files and configuration, pass facts in, and hand the returned records to their
//! OpenTelemetry SDK.
#![deny(missing_docs)]

pub mod catalog;
pub mod classify;
pub mod client_event;
pub mod datasheet;
pub mod decision;
pub mod guard;
pub mod hmac;
pub mod keys;
pub mod records;
pub mod rules;
pub mod safety;
pub mod seal;
pub mod tracker;

pub use catalog::{Catalog, Facts, Field, LogEvent, Metric};
pub use guard::ExportGuard;
