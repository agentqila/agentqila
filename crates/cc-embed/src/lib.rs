//! Embedded SDK decisions for the AgentQila (C3 R3, plan `docs/superpowers/plans/2026-10-22-c3-r3-embedded-sdk.md`).
//!
//! An application that embeds AgentQila holds its own provider key, so tenant isolation is kept by the control
//! plane, and this crate holds the decisions that keep it:
//!
//! - [`bundle`]: the control plane compiles the policy bundle of one principal (or delegation chain) in one workspace
//!   from that workspace's facts. Only the chain's own verdicts leave it: tool verdicts keyed by a workspace-salted
//!   digest of the tool name, the projects the chain may enter, the workspace's merged Guard rules, its settings and
//!   budget facts. Nothing of another principal, workspace or org. The host parses a verified bundle back into typed
//!   facts and decides tools from them exactly as the proxy's snapshot does.
//! - [`ingest`]: the control plane checks every record an embedded host uploads: bound to the credential's org,
//!   workspace, principal and chain; run ids namespaced by workspace; allow-listed fields of bounded, id-shaped values
//!   only (no content); usage as token counts the server prices itself; decision summaries re-canonicalised.
//! - [`signing`]: tamper evidence for usage batches: the client signs each batch (HMAC over the canonical bytes and a
//!   sequence number), the control plane verifies it and flags replayed, out-of-sequence and unsigned batches.
//! - [`runtime`]: the per-call sequence on the embedded host (`pre -> admit -> reply / event / finish -> usage ->
//!   close`): the proxy's order, per-family coverage, codes and client-shaped refusals over the same Rust gates, from
//!   a bundle's facts and a lease, held to the proxy goldens.
//! - [`runtime::Runtime::tool_execute`] and [`runtime::conversation_id`] (C3 R5): the verdict for running one tool from
//!   the bundle held now, and the keyed digest of a framework's thread id.
//! - [`lease`]: the budget lease the control plane grants a host, and the host's verdict while it spends it (the
//!   proxy's `BudgetBook`, so the same spend gives the same verdict).
//! - [`stream_guard`]: the OpenAI chat stream held back for the secret guard, moderation and the vault restore, for a
//!   host that runs its own pipeline (the proxy); the runtime runs the same observer.
//!
//! Signatures over bundles and leases are `cc-identity` contract 4 ([`cc_identity::runtime_sign`]); [`bundle::open`]
//! verifies and parses in one call. One coarse JSON entry point, [`api::handle`], serves the bindings.
//!
//! No I/O, no clock. Every decision fails closed, never panics on any input, and never echoes input in an error.
#![deny(missing_docs)]

pub mod adopters;
pub mod agent_registry;
pub mod agents;
pub mod application;
pub mod autowire;
pub mod bedrock_trace;
pub mod api;
pub mod bundle;
pub mod capture;
pub mod egress;
pub mod ingest;
pub mod json_host;
pub mod lease;
pub mod managed_tool;
pub mod observe_only;
pub mod otlp;
pub mod otlp_pb;
pub mod presence;
pub mod quality;
pub mod rollup;
pub mod runtime;
pub mod signing;
pub mod stream_guard;

pub use api::{handle, CONTRACT_VERSION, SUPPORTED_CONTRACTS};
pub use bundle::{compile, open, parse, BundleDecider, BundleFacts, CompileInput, Refusal};
pub use ingest::{check, Facts as IngestFacts, IngestAnswer};
pub use lease::{size, Grant, Lease, LeaseBook, LeaseVerdict, SizeInput};
pub use runtime::{conversation_id, Call, CallOptions, Config, Runtime, ToolExecute, ToolExecution, Turns};
