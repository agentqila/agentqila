//! Identity decisions for the AgentQila (C3 R3): OpenID Connect ID-token validation (RS256 against the
//! provider's JWKS), the subject key a person is matched by, SCIM 2.0 filters and PATCH operations, the workspace
//! memberships and dashboard role that provider groups map to, and constant-time secret checks. Contract 2 adds the
//! Databricks mirror's decisions: Unity Catalog grant translation ([`uc`]) and the mirror diff ([`diff`]). Contract 3
//! adds the LLM gateway decisions ([`gateway`]): outbound header policy, reply header filter, the inbound identity
//! decision, assertion and hop-marker HMACs, and source CIDR checks. Contract 4 adds the embedded SDK's runtime
//! signatures ([`runtime_sign`]): Ed25519 over canonical policy bundles and budget leases. Contract 6 adds MFA (TOTP and recovery codes), SAML 2.0 service-provider validation and cloud workload
//! identity (AWS IAM presigned STS requests, OIDC workload tokens): [`totp`], [`mfa`], [`saml`], [`workload`].
//! Contract 5 adds the A2A
//! gateway's identity artefacts ([`delegation`]): delegation tickets, the signed delegation assertion with pairwise ids,
//! and the signature on the republished agent card.
//!
//! Specs: docs/superpowers/specs/2026-10-20-c3-r3-identity-design.md, 2026-10-21-c3-r3-databricks-mirror-design.md. No I/O. Every decision fails closed: hosts fetch
//! the JWKS, read their rows and carry HTTP; they pass the facts in and act on the returned decision. An invalid
//! request, an unsupported version or anything this crate does not understand is a refusal.
#![deny(missing_docs)]

pub mod api;
pub mod assurance;
pub mod assurance_registry;
pub mod external_replay;
pub mod production;
pub mod profile;
pub mod peer;
pub mod delegation;
pub mod diff;
pub mod dirsync;
pub mod gateway;
pub mod jwt;
pub mod mapping;
pub mod mfa;
pub mod obo;
pub mod runtime_sign;
pub mod saml;
pub mod scim;
pub mod secret;
pub mod totp;
pub mod uc;
pub mod workload;
pub mod x509;
pub mod xml;

pub use api::{handle, CONTRACT_VERSION, SUPPORTED_CONTRACTS};
pub use delegation::{
    assertion, card_sign, card_verify, pairwise, ticket_admit, ticket_hash, ticket_new,
    verify_assertion, Admitted, AssertionIn, CardRefuse, PairwiseKey, TicketFacts, TicketRefuse,
    VerifiedAssertion,
};
pub use diff::{mirror_diff, ChangedGrant, Changes, DiffError, MirrorDiff, MirrorState, Rows};
pub use gateway::{
    assert_sign, assert_verify, hop_sign, hop_verify, inbound, outbound, reply_headers,
    AssertionClaims, InboundAllow, InboundRequest, OutboundPlan, OutboundRequest, Refusal,
    Rejected, Secret,
};
pub use jwt::{subject_key, validate, Claims, Expect, Invalid};
pub use mapping::{mapped_memberships, org_role, Mapped, OrgRole, RoleMapping, WsMapping, WsRole};
pub use runtime_sign::{SignError, SigningKey, Verified, VerifyKey};
pub use scim::{
    parse_filter, patch_group, patch_user, Clause, GroupPatch, GroupView, PatchError, UserView,
};
pub use secret::secret_check;
pub use uc::{
    translate, CcPrivilege, Grant, Label, Securable, Tag, TranslateError, Translation, UcGrant,
    Unmatched,
};
