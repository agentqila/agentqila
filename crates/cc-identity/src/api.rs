//! One coarse JSON entry point for every binding: `handle(request) -> response`.
//!
//! Request, contract version 1: `{"v": 1, "op": <op>, ...fields}`. Ops and their fields:
//!
//! - `jwt_validate`: `token`, `jwks` (`{"keys": [JWK]}`), `issuer`, `audience`, `nonce` (optional; absent means not
//!   requested, an explicit `null` is `invalid_request`), `now` (unix s) ->
//!   `{"valid": true, "claims": {sub, oid?, email?, name?, preferred_username?, groups?}}` or
//!   `{"valid": false, "reason"}` ([`crate::jwt::validate`]).
//! - `subject_key`: `claims` -> `{"external_id"}` (`oid` when non-empty, else `sub`; neither is `missing_subject`).
//! - `scim_filter`: `filter` -> `{"clauses": [{attr, value}]}` or the error `invalid_filter`.
//! - `scim_patch`: `resource` (`"User"` | `"Group"`), `current` (the stored view), `operations` (RFC 7644
//!   `Operations`) -> `{"next", "added_members", "removed_members"}` or the error `invalid_patch` / `unsupported_path`.
//! - `mapped_memberships`: `groups`, `mappings` ([{group, workspace, ws_role}]) -> `{"memberships": [{workspace,
//!   ws_role, via}]}`.
//! - `org_role`: `groups`, `role_mappings` ([{group, role}]) -> `{"role"}`.
//! - `secret_check`: `secret`, `hash` (lowercase SHA-256 hex) -> `{"matches"}`.
//!
//! Request, contract version 2 (C3 R3 Databricks mirror): version 1's ops, answered exactly as version 1 answers
//! them, plus (each `unknown_op` at version 1):
//!
//! - `uc_translate_grants`: `securables` ([{full_name, type, owner?, grants?: [{principal, privileges}],
//!   tags?: [{key, value?}]}]), `principals` ({databricks principal name: CC principal id}) ->
//!   `{"grants": [{principal, full_name, privilege}], "labels": [{full_name, label}], "unmatched": [{principal,
//!   grant_count}]}` ([`crate::uc::translate`]); `privilege` is `browse` or `read`, never more;
//!   grants and labels land only on 2- and 3-part full names (a catalog's on its schemas), and `read` only on 3-part
//!   ones (schemas get at most browse). Grants are sorted by
//!   (full_name, principal), labels by (full_name, label), unmatched by principal. A duplicate full name is
//!   `invalid_request`.
//! - `mirror_diff`: `current`, `desired` (each `{nodes: [{source_full_name, ...}], grants: [{principal, full_name,
//!   privilege}], labels: [{full_name, label}]}`) -> `{"add", "change", "remove"` (each `{nodes, grants, labels}`),
//!   `"withdraw"}` ([`crate::diff::mirror_diff`]); nodes sorted by source_full_name, grants by (full_name, principal),
//!   labels by (full_name, label). A duplicate key or a node without `source_full_name` is `invalid_request`.
//!
//! Request, contract version 3 (C3 R3 gateways, [`crate::gateway`]): versions 1 and 2's ops, answered exactly as those
//! versions answer them, plus (each `unknown_op` at versions 1 and 2):
//!
//! - `gateway_outbound`: `kind` (`litellm` | `portkey`), `mode` (`managed` | `client`), `family` (`anthropic` |
//!   `openai`), `headers` ([[name, value]]), `injected` (managed: `{key, virtual_key?, config_id?,
//!   allowed_config_ids?}`), `request_id`,
//!   `hop?` -> `{"headers": [[name, value]], "dropped": [lowercased names], "merged_metadata"}`
//!   ([`crate::gateway::outbound`]).
//! - `gateway_reply_headers`: `kind`, `mode`, `headers` -> `{"headers", "dropped"}` ([`crate::gateway::reply_headers`]).
//! - `gateway_inbound`: `gateway` (`null` | `{id, inbound, mode, source_cidrs, kind}`), `key` (`{kind, principal,
//!   workspace, member_of?}`), `presented` (`{user_token, assertion}` header counts), `user` (`null` | `{principal,
//!   workspace, member_of}` | `{refuse, status}`), `assertion` (`null` | text), `secret` (`null` | base64), `now`,
//!   `source_ip`, `seen_nonce` -> `{"chain", "workspace", "attributed", "nonce"?}` ([`crate::gateway::inbound`]).
//! - `gateway_assert_sign`: `secret` (base64, >= 32 bytes), `gw`, `sub`, `ws`, `iat`, `nonce?` (absent: random) ->
//!   `{"assertion"}`; `gateway_assert_verify`: `assertion`, `secret`, `gw`, `ws?`, `now` -> `{"valid": true,
//!   "claims": {gw, sub, ws, iat, nonce}}` or `{"valid": false, "reason"}`.
//! - `gateway_hop_sign`: `key` (base64, >= 32 bytes), `request_id`, `iat` -> `{"hop"}`; `gateway_hop_verify`: `key`,
//!   `hop`, `now` -> `{"valid": true, "relay_of", "iat"}` or `{"valid": false, "reason"}`.
//!
//! Request, contract version 4 (C3 R3 embedded SDK, [`crate::runtime_sign`]): versions 1 to 3's ops, answered exactly
//! as those versions answer them, plus (each `unknown_op` at versions 1 to 3):
//!
//! - `runtime_keygen`: `seed` (standard base64 of exactly 32 bytes) -> `{"kid", "public_b64"}` (`kid` is `rk_` + 16 hex
//!   digits of SHA-256 over the public key; `public_b64` the raw 32-byte Ed25519 public key, standard base64).
//! - `runtime_sign`: `seed`, `kid` (must be the seed's own, else `kid_mismatch`), `kind` (`bundle` | `lease`),
//!   `payload` (a JSON object with the claims `iss`, `aud`, `iat`, `ttl_s`; integers only; NFC strings) ->
//!   `{"token"}` (`ccrt1.<kind>.<kid>.<b64url(canonical payload)>.<b64url(signature)>`); errors `invalid_payload`,
//!   `bundle_too_large` (canonical payload over 512 KiB).
//! - `runtime_verify`: `token`, `keys` ([{kid, public}], 1 to 16, distinct kids), `expect` (`{kind, iss, aud:
//!   [distinct ids, equal to the token's aud as a set], now_server?}`; an explicit `null` `now_server` is `invalid_request`) -> `{"payload", "ttl_s"}` (`ttl_s`
//!   clamped to 300, less the age `now_server - iat` when given; 0 is `bundle_expired`; the host adds it to its monotonic fetch time) or the refusal `{"ok": false, "refuse":
//!   "invalid_bundle" | "bundle_expired" | "unknown_key" | "wrong_audience" | "wrong_issuer" | "wrong_kind"}`.
//!
//! A seed or public key that is not standard base64 of exactly 32 bytes is the error `invalid_key`.
//!
//! Request, contract version 5 (C3 R4 A2A gateway, [`crate::delegation`]): versions 1 to 4's ops, answered exactly
//! as those versions answer them, plus (each `unknown_op` at versions 1 to 4):
//!
//! - `ticket_new`: no fields -> `{"ticket", "hash"}` (`cca2a_` + 43 base64url of 32 random bytes; `hash` the SHA-256
//!   hex of the ticket text, the only form stored).
//! - `ticket_hash`: `ticket` -> `{"hash"}`, or the error `invalid_ticket` when it is not a ticket's shape.
//! - `ticket_admit`: `presented`, `credential` (`{principal, workspace}`), `row` (`null` | `{ticket_hash, task_id,
//!   workspace_id, chain, depth, audience, expires_at, ended_at, epoch, lineage?}`), `epoch` (current auth epoch),
//!   `now`, `ancestors?` (`[{ticket_hash, expires_at, ended_at, task_open}]`, the rows of the lineage) ->
//!   `{"chain", "depth", "task", "workspace"}` or the refusal `{"ok": false, "reason", "status"}` with reasons
//!   `ticket_malformed`, `ticket_unknown`, `ticket_invalid`, `ticket_audience_mismatch`, `ticket_workspace_mismatch`
//!   (403), `ticket_ended`, `ticket_expired`, `ticket_revoked` (all others 401). `ticket_ended` also answers a row
//!   whose lineage holds a ticket that is ended, expired, of a closed task, or missing from `ancestors`.
//! - `pairwise`: `key` (the install's `CC_A2A_PAIRWISE_KEY`, standard base64 of 32 bytes, a secret of its own: not
//!   the signing seed, so ids survive a signing-key rotation), `agent`, `principal` -> `{"id"}` (`ccp_` + 26 base32);
//!   empty or overlong ids are `invalid_request`, a key that is not 32 bytes `invalid_key`.
//! - `assertion`: `seed` (signing), `pairwise_key`, `iss`, `agent`, `task`, `chain` (origin first, the caller last,
//!   1 to 8 distinct ids),
//!   `subject` (`pairwise` | `principal_id`), `iat`, `ttl_s` (1 to 60), `jti?` (absent: random) -> `{"assertion",
//!   "jti", "exp", "kid"}`; error `invalid_claims`.
//! - `verify_assertion`: `assertion`, `keys` ([{kid, public}], as `runtime_verify`), `expect` (`{iss, aud, now}`) ->
//!   `{"claims", "chain", "ttl_s", "kid"}` or the refusal `{"ok": false, "refuse": "invalid_assertion" |
//!   "unknown_key" | "wrong_issuer" | "wrong_audience" | "assertion_expired" | "assertion_not_yet_valid"}`.
//! - `card_sign`: `seed`, `kid`, `card` -> `{"card"}` (signatures replaced by one detached JWS over the JCS form of
//!   the card without them); errors `kid_mismatch`, `invalid_card`, `card_too_large`.
//! - `card_verify`: `card`, `keys` -> `{"kid"}` or the refusal `{"ok": false, "refuse": "invalid_card" |
//!   "card_too_large" | "unsigned" | "unknown_key" | "invalid_signature"}`.
//! - `a2a_jwk`: `seed` -> `{"jwk"}` (the RFC 8037 public JWK for the install's `cc-a2a-jwks.json`).
//!
//! Request, contract version 6 (identity hardening: [`crate::totp`], [`crate::mfa`], [`crate::saml`],
//! [`crate::workload`]): versions 1 to 5's ops, answered exactly as those versions answer them, plus (each
//! `unknown_op` at versions 1 to 5):
//! //!
//! - `totp_new`: `issuer`, `account` -> `{"secret"` (base32), `"uri"` (otpauth)`}`.
//! - `totp_verify`: `secret`, `code`, `now`, `last_step?` -> `{"valid": true, "step"}` or `{"valid": false, "reason"}`
//! (`bad_secret`, `malformed`, `mismatch`, `replayed`).
//! - `recovery_new`: no fields -> `{"codes", "hashes"}`; `recovery_check`: `code`, `hashes` -> `{"index"}` (null: no match).
//! - `mfa_asserted`: `amr?`, `acr?` (lists) -> `{"asserted"}`.
//! - `saml_id` -> `{"id"}`; `saml_request`: `id`, `sp_entity_id`, `acs_url`, `destination`, `now` -> `{"saml_request"}`
//! (deflate+base64, for the HTTP-Redirect query); `saml_sp_metadata`: `sp_entity_id`, `acs_url` -> `{"xml"}`;
//! `saml_idp_metadata`: `xml` -> `{"valid": true, entity_id, sso_url, certs, wants_signed_requests}` or
//! `{"valid": false, "reason"}`.
//! - `saml_validate`: `response`, `certs`, `sp_entity_id`, `acs_url`, `idp_entity_id`, `in_response_to`, `now` ->
//! `{"valid": true, name_id, name_id_format?, session_index?, authn_context, attributes, assertion_id,
//! not_on_or_after}` or `{"valid": false, "reason"}`.
//! - `saml_check_certs`: `certs` -> `{"usable"}` (how many read as RSA keys of 2048 bits or more).
//! - `aws_check`: `method`, `url`, `body`, `headers` ([[name, value]]), `audience`, `now` -> `{"valid": true, "replay":
//! {url, headers, body, region, request_id}}` or `{"valid": false, "reason"}`; `aws_identity`: `xml` -> `{"valid":
//! true, "identity"}` or `{"valid": false, "reason"}`.
//! - `workload_check_mapping`: `mapping` -> `{"valid"}` (+ `reason`); `workload_resolve`: `identity`, `mappings` ->
//! `{"valid": true, mapping_id, principal_id, workspace_id}` or `{"valid": false, "reason"}`.
//! //!
//! Request, contract version 7 (automatic identity, [`crate::dirsync`]): versions 1 to 6's ops, answered exactly as those
//! versions answer them, plus (each `unknown_op` at versions 1 to 6):
//!
//! - `dirsync_plan`: `snapshot` (`{users, groups, service_principals}` of the directory), `local` (`{identities, groups,
//!   grants}` sync may own), `mappings` ([{group, level, target, role}]), `settings` -> the plan (see the module).
//! - `dirsync_graph`: `what` (`users` | `groups` | `service_principals` | `members`), `value` (a Graph page's `value`) ->
//!   the normalised items.
//! - `dirsync_url`: `provider` (`entra`), `url` -> `{"allowed"}`: https on the provider's two hosts only.
//!
//! A gateway decision that refuses answers `{"ok": false, "refuse": "<code>", "status": <http status>}` (plus
//! `"reason"` for `invalid_assertion`, for the host's count only, never for the response body), so a host that only
//! reads `ok` fails closed. A secret or key that is not base64 or is shorter than 32 bytes is the error `weak_secret`.
//!
//! Size: a request is at most [`MAX_REQUEST_BYTES`] (1 MiB), except a version 2 request for one of the two version 2
//! ops, which may be up to [`MAX_V2_REQUEST_BYTES`] (16 MiB: a workspace's securables and grants). Anything larger is
//! `too_large`, whatever else is wrong with it (as in version 1).
//!
//! Response: `{"ok": true, ...}` or `{"ok": false, "error": "<code>"}` with the codes `too_large`, `invalid_request`
//! (not JSON, a missing or mistyped field, an unknown field), `unsupported_version`, `unknown_op`, `internal` (an
//! answer that could not be serialised: a bug, never expected, a refusal like every other error) and the per-op codes
//! above. Never panics on any input, and never echoes it: the serde message (which can quote a token or a secret) is
//! never returned.
use crate::delegation::{self, AssertionIn, ExpectAssertion, PairwiseKey, Subject, TicketFacts};
use crate::diff::{mirror_diff, MirrorState};
use crate::gateway::{
    self, AssertionClaims, Fail, InboundRequest, Kind, Mode, OutboundRequest, Secret,
};
use crate::jwt::{self, Expect};
use crate::mapping::{mapped_memberships, org_role, RoleMapping, WsMapping};
use crate::runtime_sign::{
    self, Expect as RuntimeExpect, Kind as RuntimeKind, SigningKey, VerifyKey,
};
use crate::scim::{self, GroupView, UserView};
use crate::secret::secret_check;
use crate::uc::{translate, Securable};
use crate::{mfa, saml, totp, workload};
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use serde::de::{DeserializeOwned, IgnoredAny};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// The newest contract version this crate speaks.
pub const CONTRACT_VERSION: u16 = 7;
/// Every contract version this crate answers.
pub const SUPPORTED_CONTRACTS: [u16; 7] = [1, 2, 3, 4, 5, 6, 7];
/// The ops version 7 adds (directory sync, [`crate::dirsync`]).
pub const V7_OPS: [&str; 3] = ["dirsync_plan", "dirsync_graph", "dirsync_url"];
/// The largest request accepted, in bytes (every version 1 op, at any version).
pub const MAX_REQUEST_BYTES: usize = 1024 * 1024;
/// The largest version 2 request for a version 2 op ([`V2_OPS`]), in bytes.
pub const MAX_V2_REQUEST_BYTES: usize = 16 * 1024 * 1024;
/// The ops version 2 adds.
pub const V2_OPS: [&str; 2] = ["uc_translate_grants", "mirror_diff"];
/// The ops version 3 adds.
pub const V3_OPS: [&str; 7] = [
    "gateway_outbound",
    "gateway_reply_headers",
    "gateway_inbound",
    "gateway_assert_sign",
    "gateway_assert_verify",
    "gateway_hop_sign",
    "gateway_hop_verify",
];
/// The ops version 4 adds.
pub const V4_OPS: [&str; 3] = ["runtime_keygen", "runtime_sign", "runtime_verify"];
/// The ops version 6 adds.
pub const V6_OPS: [&str; 15] = [
    "totp_new",
    "totp_verify",
    "recovery_new",
    "recovery_check",
    "mfa_asserted",
    "saml_id",
    "saml_request",
    "saml_sp_metadata",
    "saml_idp_metadata",
    "saml_validate",
    "saml_check_certs",
    "aws_check",
    "aws_identity",
    "workload_check_mapping",
    "workload_resolve",
];
/// The ops version 5 adds.
pub const V5_OPS: [&str; 9] = [
    "ticket_new",
    "ticket_hash",
    "ticket_admit",
    "pairwise",
    "assertion",
    "verify_assertion",
    "card_sign",
    "card_verify",
    "a2a_jwk",
];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TotpNew {
    issuer: String,
    account: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TotpVerify {
    secret: String,
    code: String,
    now: i64,
    #[serde(default)]
    last_step: Option<i64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RecoveryCheck {
    code: String,
    hashes: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MfaAsserted {
    #[serde(default)]
    amr: Vec<String>,
    #[serde(default)]
    acr: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SamlRequest {
    id: String,
    sp_entity_id: String,
    acs_url: String,
    destination: String,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SamlSpMetadata {
    sp_entity_id: String,
    acs_url: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SamlIdpMetadata {
    xml: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SamlValidate {
    response: String,
    certs: Vec<String>,
    sp_entity_id: String,
    acs_url: String,
    idp_entity_id: String,
    in_response_to: String,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SamlCheckCerts {
    certs: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AwsCheck {
    method: String,
    url: String,
    body: String,
    headers: Vec<(String, String)>,
    audience: String,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AwsIdentityReq {
    xml: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WorkloadCheckMapping {
    mapping: workload::Mapping,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WorkloadResolve {
    identity: workload::Identity,
    mappings: Vec<workload::Mapping>,
}

fn refused(reason: &str) -> Value {
    json!({"valid": false, "reason": reason})
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct JwtValidate {
    token: String,
    jwks: Value,
    issuer: String,
    audience: String,
    #[serde(default)]
    nonce: Option<String>,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SubjectKey {
    claims: Map<String, Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ScimFilter {
    filter: String,
}

#[derive(Deserialize)]
enum Resource {
    User,
    Group,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ScimPatch {
    resource: Resource,
    current: Value,
    operations: Vec<Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MappedMemberships {
    groups: Vec<String>,
    mappings: Vec<WsMapping>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OrgRoleReq {
    groups: Vec<String>,
    role_mappings: Vec<RoleMapping>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SecretCheck {
    secret: String,
    hash: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct UcTranslateGrants {
    securables: Vec<Securable>,
    principals: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MirrorDiffReq {
    current: MirrorState,
    desired: MirrorState,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReplyHeaders {
    kind: Kind,
    mode: Mode,
    headers: Vec<gateway::Header>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AssertSign {
    secret: String,
    gw: String,
    sub: String,
    ws: String,
    iat: i64,
    #[serde(default)]
    nonce: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AssertVerify {
    assertion: String,
    secret: String,
    gw: String,
    #[serde(default)]
    ws: Option<String>,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HopSign {
    key: String,
    request_id: String,
    iat: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HopVerify {
    key: String,
    hop: String,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuntimeKeygen {
    seed: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuntimeSign {
    seed: String,
    kid: String,
    kind: RuntimeKind,
    payload: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuntimeKeyIn {
    kid: String,
    public: String,
}

/// `Some(n)` from a present integer; a present `null` fails (with `default`, an absent field is `None`).
fn present_i64<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<i64>, D::Error> {
    i64::deserialize(d).map(Some)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuntimeExpectIn {
    kind: RuntimeKind,
    iss: String,
    aud: Vec<String>,
    #[serde(default, deserialize_with = "present_i64")]
    now_server: Option<i64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuntimeVerify {
    token: String,
    keys: Vec<RuntimeKeyIn>,
    expect: RuntimeExpectIn,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NoFields {}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DirsyncGraph {
    what: String,
    value: Vec<Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DirsyncUrl {
    provider: String,
    url: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TicketHashReq {
    ticket: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PairwiseReq {
    key: String,
    agent: String,
    principal: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AssertionReq {
    seed: String,
    pairwise_key: String,
    iss: String,
    agent: String,
    task: String,
    chain: Vec<String>,
    subject: Subject,
    iat: i64,
    ttl_s: u64,
    #[serde(default)]
    jti: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExpectAssertionIn {
    iss: String,
    aud: String,
    now: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct VerifyAssertionReq {
    assertion: String,
    keys: Vec<RuntimeKeyIn>,
    expect: ExpectAssertionIn,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CardSignReq {
    seed: String,
    kid: String,
    card: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CardVerifyReq {
    card: Value,
    keys: Vec<RuntimeKeyIn>,
}

fn runtime_id(s: &str) -> bool {
    !s.is_empty() && s.len() <= runtime_sign::MAX_ID_BYTES
}

/// The host's live keys: 1 to [`runtime_sign::MAX_KEYS`], well-formed distinct kids (`invalid_request`), each public
/// key exactly 32 bytes of base64 whose own id ([`runtime_sign::kid_for`]) is the kid given (`invalid_key`).
fn runtime_keys(keys: &[RuntimeKeyIn]) -> Result<Vec<VerifyKey>, &'static str> {
    if keys.is_empty() || keys.len() > runtime_sign::MAX_KEYS {
        return Err("invalid_request");
    }
    let mut out: Vec<VerifyKey> = Vec::with_capacity(keys.len());
    for k in keys {
        if !runtime_sign::kid_shape(&k.kid) || out.iter().any(|o| o.kid() == k.kid) {
            return Err("invalid_request");
        }
        out.push(VerifyKey::from_b64(&k.kid, &k.public).ok_or("invalid_key")?);
    }
    Ok(out)
}

/// `runtime_verify` once its fields are read, as answer text: `{"ok":true,"payload":<the canonical payload, as
/// signed>,"ttl_s":n}`, `{"ok":false,"refuse":code}` or an error. The payload is spliced in as signed (it is canonical
/// JSON, exactly what serialising it again would write), so a 512 KiB bundle is not rebuilt as a tree to answer.
fn runtime_verify_text(token: &str, keys: &[RuntimeKeyIn], e: &RuntimeExpectIn) -> String {
    let keys = match runtime_keys(keys) {
        Ok(k) => k,
        Err(code) => return err(code),
    };
    let aud_ok = !e.aud.is_empty()
        && e.aud.len() <= runtime_sign::MAX_AUD
        && e.aud.iter().all(|a| runtime_id(a))
        && runtime_sign::distinct(e.aud.iter());
    if !runtime_id(&e.iss) || !aud_ok {
        return err("invalid_request");
    }
    let expect = RuntimeExpect {
        kind: e.kind,
        iss: &e.iss,
        aud: &e.aud,
        now_server: e.now_server,
    };
    match runtime_sign::verify(token, &keys, &expect) {
        Ok(v) => {
            // Wrapped in place: the payload's buffer has room for the envelope.
            let mut out = v.payload;
            out.insert_str(0, r#"{"ok":true,"payload":"#);
            out.push_str(r#","ttl_s":"#);
            out.push_str(&v.ttl_s.to_string());
            out.push('}');
            out
        }
        Err(refuse) => json!({"ok": false, "refuse": refuse.code()}).to_string(),
    }
}

fn secret(b64: &str) -> Result<Secret, &'static str> {
    Secret::from_b64(b64).ok_or("weak_secret")
}

/// A gateway failure: a refusal answers `{"ok": false, "refuse", "status", "reason"?}`; anything else is its code.
fn gateway_fail(f: Fail) -> Result<Value, &'static str> {
    match f {
        Fail::Invalid => Err("invalid_request"),
        Fail::WeakSecret => Err("weak_secret"),
        Fail::Refuse(r) => {
            let mut m = Map::new();
            m.insert("ok".into(), Value::Bool(false));
            m.insert("refuse".into(), Value::String(r.code));
            m.insert("status".into(), r.status.into());
            if let Some(reason) = r.reason {
                m.insert("reason".into(), reason.into());
            }
            Ok(Value::Object(m))
        }
    }
}

/// The version 3 per-request ops a proxy calls on every gateway request (and `runtime_verify` at version 4, whose
/// request carries up to 700 KB of token), read straight into their typed fields (no
/// intermediate JSON tree) and answered without one. A request whose `v` / `op` cannot be read this way (not an
/// object, a mistyped or repeated `v` / `op`, another op or version) takes the general path; once on this path the
/// answers are those of the general path, except that a repeated field is `invalid_request` (the general path keeps
/// the last one).
/// Above this many bytes the fast path first tries the request as `runtime_verify`.
const LARGE_REQUEST_BYTES: usize = 64 * 1024;

fn fast_path(request: &str) -> Option<String> {
    #[derive(Deserialize)]
    struct Head<'a> {
        v: u64,
        #[serde(borrow)]
        op: std::borrow::Cow<'a, str>,
    }
    // A large request is most likely `runtime_verify` (a token of up to 700 KB): read it in one pass instead of
    // scanning it once for the head and again for the fields. Anything else continues as before.
    if request.len() > LARGE_REQUEST_BYTES {
        if let Ok(e) = serde_json::from_str::<VerifyEnvelope>(request) {
            if (4..=7).contains(&e.v) && e.op == "runtime_verify" {
                return Some(runtime_verify_text(&e.token, &e.keys, &e.expect));
            }
        }
    }
    let head: Head = serde_json::from_str(request).ok()?;
    // Contracts 4 and 5 answer these ops as contract 3 does, so all three take this path.
    if !(3..=7).contains(&head.v) {
        return None;
    }
    match head.op.as_ref() {
        "gateway_outbound" => {
            let Ok(e) = serde_json::from_str::<OutboundEnvelope>(request) else {
                return Some(err("invalid_request"));
            };
            let r = e.into_request();
            Some(match gateway::outbound(r) {
                Ok(p) => text(&OutboundAnswer {
                    dropped: &p.dropped,
                    headers: &p.headers,
                    merged_metadata: p.merged_metadata,
                    ok: true,
                }),
                Err(f) => fail_text(f),
            })
        }
        "gateway_inbound" => {
            let Ok(e) = serde_json::from_str::<InboundEnvelope>(request) else {
                return Some(err("invalid_request"));
            };
            let r = e.into_request();
            Some(match gateway::inbound(&r) {
                Ok(a) => text(&InboundAnswer {
                    attributed: a.attributed,
                    chain: &a.chain,
                    nonce: a.nonce.as_deref(),
                    ok: true,
                    workspace: &a.workspace,
                }),
                Err(f) => fail_text(f),
            })
        }
        "runtime_verify" if head.v >= 4 => {
            let Ok(e) = serde_json::from_str::<VerifyEnvelope>(request) else {
                return Some(err("invalid_request"));
            };
            Some(runtime_verify_text(&e.token, &e.keys, &e.expect))
        }
        _ => None,
    }
}

/// `runtime_verify` with the envelope (`v`, `op`) read in the same pass; the token is borrowed, not copied.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct VerifyEnvelope<'a> {
    v: u64,
    #[serde(borrow)]
    op: std::borrow::Cow<'a, str>,
    #[serde(borrow)]
    token: std::borrow::Cow<'a, str>,
    keys: Vec<RuntimeKeyIn>,
    expect: RuntimeExpectIn,
}

fn text<T: Serialize>(answer: &T) -> String {
    serde_json::to_string(answer).unwrap_or_else(|_| err("internal"))
}

fn fail_text(f: Fail) -> String {
    match gateway_fail(f) {
        Ok(v) => v.to_string(),
        Err(code) => err(code),
    }
}

/// `gateway_outbound` with the envelope (`v`, `op`) read in the same pass.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OutboundEnvelope {
    #[serde(rename = "v")]
    _v: IgnoredAny,
    #[serde(rename = "op")]
    _op: IgnoredAny,
    kind: Kind,
    mode: Mode,
    family: gateway::Family,
    headers: Vec<gateway::Header>,
    #[serde(default)]
    injected: Option<gateway::Injected>,
    request_id: String,
    #[serde(default)]
    hop: Option<String>,
}

impl OutboundEnvelope {
    fn into_request(self) -> OutboundRequest {
        OutboundRequest {
            kind: self.kind,
            mode: self.mode,
            family: self.family,
            headers: self.headers,
            injected: self.injected,
            request_id: self.request_id,
            hop: self.hop,
        }
    }
}

/// `gateway_inbound` with the envelope (`v`, `op`) read in the same pass.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct InboundEnvelope {
    #[serde(rename = "v")]
    _v: IgnoredAny,
    #[serde(rename = "op")]
    _op: IgnoredAny,
    gateway: Option<gateway::InboundGateway>,
    key: gateway::InboundKey,
    presented: gateway::Presented,
    #[serde(default)]
    user: Option<gateway::InboundUser>,
    #[serde(default)]
    assertion: Option<String>,
    #[serde(default)]
    secret: Option<String>,
    now: i64,
    source_ip: String,
    seen_nonce: bool,
}

impl InboundEnvelope {
    fn into_request(self) -> InboundRequest {
        InboundRequest {
            gateway: self.gateway,
            key: self.key,
            presented: self.presented,
            user: self.user,
            assertion: self.assertion,
            secret: self.secret,
            now: self.now,
            source_ip: self.source_ip,
            seen_nonce: self.seen_nonce,
        }
    }
}

/// Keys in sorted order, as every other answer (a JSON object with sorted keys).
#[derive(Serialize)]
struct OutboundAnswer<'a> {
    dropped: &'a [String],
    headers: &'a [gateway::Header],
    merged_metadata: bool,
    ok: bool,
}

#[derive(Serialize)]
struct InboundAnswer<'a> {
    attributed: gateway::Attributed,
    chain: &'a [String],
    #[serde(skip_serializing_if = "Option::is_none")]
    nonce: Option<&'a str>,
    ok: bool,
    workspace: &'a str,
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn respond(out: Result<Value, &str>) -> String {
    match out {
        Ok(Value::Object(mut m)) => {
            // A gateway refusal carries its own `"ok": false`; every other answer is `"ok": true`.
            m.entry("ok").or_insert(Value::Bool(true));
            Value::Object(m).to_string()
        }
        Ok(_) => err("internal"),
        Err(code) => err(code),
    }
}

fn fields<T: DeserializeOwned>(rest: Map<String, Value>) -> Result<T, &'static str> {
    serde_json::from_value(Value::Object(rest)).map_err(|_| "invalid_request")
}

fn view<T: DeserializeOwned>(v: Value) -> Result<T, &'static str> {
    serde_json::from_value(v).map_err(|_| "invalid_request")
}

/// Handle one request. See the module docs for the shapes.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_V2_REQUEST_BYTES {
        return err("too_large");
    }
    // Above 1 MiB only a well-formed version 2 request for a version 2 op is read on; every other answer is
    // `too_large`, exactly as version 1 answered any request above 1 MiB.
    let big = request.len() > MAX_REQUEST_BYTES;
    if !big {
        if let Some(answer) = fast_path(request) {
            return answer;
        }
    }
    let refuse = |code: &str| err(if big { "too_large" } else { code });
    let Ok(Value::Object(mut rest)) = serde_json::from_str::<Value>(request) else {
        return refuse("invalid_request");
    };
    let Some(v) = rest.remove("v").and_then(|v| v.as_u64()) else {
        return refuse("invalid_request");
    };
    let Some(v) = u16::try_from(v)
        .ok()
        .filter(|v| SUPPORTED_CONTRACTS.contains(v))
    else {
        return refuse("unsupported_version");
    };
    let Some(Value::String(op)) = rest.remove("op") else {
        return refuse("invalid_request");
    };
    if big && !(v >= 2 && V2_OPS.contains(&op.as_str())) {
        return err("too_large");
    }
    respond(dispatch(v, &op, rest))
}

fn dispatch(v: u16, op: &str, rest: Map<String, Value>) -> Result<Value, &'static str> {
    match op {
        "jwt_validate" => {
            // An absent nonce is "not requested"; an explicit null is a host bug, refused rather than skipped.
            if rest.get("nonce").is_some_and(Value::is_null) {
                return Err("invalid_request");
            }
            let r: JwtValidate = fields(rest)?;
            let expect = Expect {
                issuer: &r.issuer,
                audience: &r.audience,
                nonce: r.nonce.as_deref(),
                now: r.now,
            };
            Ok(match jwt::validate(&r.token, &r.jwks, &expect) {
                Ok(claims) => json!({"valid": true, "claims": claims}),
                Err(reason) => json!({"valid": false, "reason": reason}),
            })
        }
        "subject_key" => {
            let r: SubjectKey = fields(rest)?;
            jwt::subject_key(&Value::Object(r.claims))
                .map(|id| json!({"external_id": id}))
                .ok_or("missing_subject")
        }
        "scim_filter" => {
            let r: ScimFilter = fields(rest)?;
            scim::parse_filter(&r.filter)
                .map(|clauses| json!({"clauses": clauses}))
                .ok_or("invalid_filter")
        }
        "scim_patch" => {
            let r: ScimPatch = fields(rest)?;
            match r.resource {
                Resource::User => {
                    let current: UserView = view(r.current)?;
                    let next = scim::patch_user(&current, &r.operations).map_err(|e| e.code())?;
                    Ok(json!({"next": next, "added_members": [], "removed_members": []}))
                }
                Resource::Group => {
                    let current: GroupView = view(r.current)?;
                    let out = scim::patch_group(&current, &r.operations).map_err(|e| e.code())?;
                    Ok(json!({"next": out.next, "added_members": out.added,
                              "removed_members": out.removed}))
                }
            }
        }
        "mapped_memberships" => {
            let r: MappedMemberships = fields(rest)?;
            Ok(json!({"memberships": mapped_memberships(&r.groups, &r.mappings)}))
        }
        "org_role" => {
            let r: OrgRoleReq = fields(rest)?;
            Ok(json!({"role": org_role(&r.groups, &r.role_mappings)}))
        }
        "secret_check" => {
            let r: SecretCheck = fields(rest)?;
            Ok(json!({"matches": secret_check(&r.secret, &r.hash)}))
        }
        "uc_translate_grants" if v >= 2 => {
            let r: UcTranslateGrants = fields(rest)?;
            let t = translate(&r.securables, &r.principals).map_err(|_| "invalid_request")?;
            serde_json::to_value(t).map_err(|_| "internal")
        }
        "mirror_diff" if v >= 2 => {
            let r: MirrorDiffReq = fields(rest)?;
            let d = mirror_diff(&r.current, &r.desired).map_err(|_| "invalid_request")?;
            serde_json::to_value(d).map_err(|_| "internal")
        }
        "gateway_outbound" if v >= 3 => {
            let r: OutboundRequest = fields(rest)?;
            match gateway::outbound(r) {
                Ok(p) => Ok(json!({"headers": p.headers, "dropped": p.dropped,
                                   "merged_metadata": p.merged_metadata})),
                Err(f) => gateway_fail(f),
            }
        }
        "gateway_reply_headers" if v >= 3 => {
            let r: ReplyHeaders = fields(rest)?;
            match gateway::reply_headers(r.kind, r.mode, &r.headers) {
                Ok((headers, dropped)) => Ok(json!({"headers": headers, "dropped": dropped})),
                Err(f) => gateway_fail(f),
            }
        }
        "gateway_inbound" if v >= 3 => {
            let r: InboundRequest = fields(rest)?;
            match gateway::inbound(&r) {
                Ok(a) => {
                    let mut out = json!({"chain": a.chain, "workspace": a.workspace,
                                         "attributed": a.attributed});
                    if let Some(n) = a.nonce {
                        out["nonce"] = Value::String(n);
                    }
                    Ok(out)
                }
                Err(f) => gateway_fail(f),
            }
        }
        "gateway_assert_sign" if v >= 3 => {
            let r: AssertSign = fields(rest)?;
            let key = secret(&r.secret)?;
            let nonce = match r.nonce {
                Some(n) => n,
                None => gateway::new_nonce().ok_or("internal")?,
            };
            let claims = AssertionClaims {
                gw: r.gw,
                sub: r.sub,
                ws: r.ws,
                iat: r.iat,
                nonce,
            };
            match gateway::assert_sign(&key, &claims) {
                Ok(a) => Ok(json!({"assertion": a})),
                Err(f) => gateway_fail(f),
            }
        }
        "gateway_assert_verify" if v >= 3 => {
            let r: AssertVerify = fields(rest)?;
            let key = secret(&r.secret)?;
            Ok(
                match gateway::assert_verify(&r.assertion, &key, &r.gw, r.ws.as_deref(), r.now) {
                    Ok(claims) => json!({"valid": true, "claims": claims}),
                    Err(reason) => json!({"valid": false, "reason": reason}),
                },
            )
        }
        "gateway_hop_sign" if v >= 3 => {
            let r: HopSign = fields(rest)?;
            let key = secret(&r.key)?;
            match gateway::hop_sign(&key, &r.request_id, r.iat) {
                Ok(hop) => Ok(json!({"hop": hop})),
                Err(f) => gateway_fail(f),
            }
        }
        "gateway_hop_verify" if v >= 3 => {
            let r: HopVerify = fields(rest)?;
            let key = secret(&r.key)?;
            Ok(match gateway::hop_verify(&key, &r.hop, r.now) {
                Ok((relay_of, iat)) => json!({"valid": true, "relay_of": relay_of, "iat": iat}),
                Err(reason) => json!({"valid": false, "reason": reason}),
            })
        }
        "runtime_keygen" if v >= 4 => {
            let r: RuntimeKeygen = fields(rest)?;
            let key = SigningKey::from_b64(&r.seed).ok_or("invalid_key")?;
            Ok(json!({"kid": key.kid(), "public_b64": STANDARD.encode(key.public())}))
        }
        "runtime_sign" if v >= 4 => {
            let r: RuntimeSign = fields(rest)?;
            let key = SigningKey::from_b64(&r.seed).ok_or("invalid_key")?;
            runtime_sign::sign(&key, &r.kid, r.kind, &r.payload)
                .map(|token| json!({"token": token}))
                .map_err(|e| e.code())
        }
        "runtime_verify" if v >= 4 => {
            let r: RuntimeVerify = fields(rest)?;
            // The answer text is the contract (the payload goes out as signed); this path re-reads it to respond.
            serde_json::from_str(&runtime_verify_text(&r.token, &r.keys, &r.expect))
                .map_err(|_| "internal")
        }
        "ticket_new" if v >= 5 => {
            let _: NoFields = fields(rest)?;
            let (ticket, hash) = delegation::ticket_new().ok_or("internal")?;
            Ok(json!({"ticket": ticket, "hash": hash}))
        }
        "ticket_hash" if v >= 5 => {
            let r: TicketHashReq = fields(rest)?;
            delegation::ticket_hash(&r.ticket)
                .map(|hash| json!({"hash": hash}))
                .ok_or("invalid_ticket")
        }
        "ticket_admit" if v >= 5 => {
            let r: TicketFacts = fields(rest)?;
            Ok(match delegation::ticket_admit(&r) {
                Ok(a) => json!({"chain": a.chain, "depth": a.depth, "task": a.task,
                                "workspace": a.workspace}),
                Err(refuse) => {
                    json!({"ok": false, "reason": refuse.code(), "status": refuse.status()})
                }
            })
        }
        "pairwise" if v >= 5 => {
            let r: PairwiseReq = fields(rest)?;
            let pk = PairwiseKey::from_b64(&r.key).ok_or("invalid_key")?;
            delegation::pairwise(&pk, &r.agent, &r.principal)
                .map(|id| json!({"id": id}))
                .ok_or("invalid_request")
        }
        "assertion" if v >= 5 => {
            let r: AssertionReq = fields(rest)?;
            let key = SigningKey::from_b64(&r.seed).ok_or("invalid_key")?;
            let pk = PairwiseKey::from_b64(&r.pairwise_key).ok_or("invalid_key")?;
            let jti = match r.jti {
                Some(j) => j,
                None => gateway::new_nonce().ok_or("internal")?,
            };
            let c = AssertionIn {
                iss: &r.iss,
                agent: &r.agent,
                task: &r.task,
                chain: &r.chain,
                subject: r.subject,
                iat: r.iat,
                ttl_s: r.ttl_s,
                jti: &jti,
            };
            let a = delegation::assertion(&key, &pk, &c).map_err(|e| e.code())?;
            Ok(json!({"assertion": a.jws, "jti": jti, "exp": a.exp, "kid": key.kid()}))
        }
        "verify_assertion" if v >= 5 => {
            let r: VerifyAssertionReq = fields(rest)?;
            let keys = runtime_keys(&r.keys)?;
            let e = ExpectAssertion {
                iss: &r.expect.iss,
                aud: &r.expect.aud,
                now: r.expect.now,
            };
            Ok(
                match delegation::verify_assertion(&r.assertion, &keys, &e) {
                    Ok(a) => {
                        json!({"claims": a.claims, "chain": a.chain, "ttl_s": a.ttl_s, "kid": a.kid})
                    }
                    Err(refuse) => json!({"ok": false, "refuse": refuse.code()}),
                },
            )
        }
        "card_sign" if v >= 5 => {
            let r: CardSignReq = fields(rest)?;
            let key = SigningKey::from_b64(&r.seed).ok_or("invalid_key")?;
            delegation::card_sign(&key, &r.kid, &r.card)
                .map(|card| json!({"card": card}))
                .map_err(|e| e.code())
        }
        "card_verify" if v >= 5 => {
            let r: CardVerifyReq = fields(rest)?;
            let keys = runtime_keys(&r.keys)?;
            Ok(match delegation::card_verify(&r.card, &keys) {
                Ok(kid) => json!({"kid": kid}),
                Err(refuse) => json!({"ok": false, "refuse": refuse.code()}),
            })
        }
        "a2a_jwk" if v >= 5 => {
            let r: RuntimeKeygen = fields(rest)?;
            let key = SigningKey::from_b64(&r.seed).ok_or("invalid_key")?;
            Ok(json!({"jwk": delegation::jwk(&key)}))
        }
        "dirsync_plan" if v >= 7 => {
            let r: crate::dirsync::PlanRequest = fields(rest)?;
            serde_json::to_value(crate::dirsync::plan(&r)).map_err(|_| "internal")
        }
        "dirsync_graph" if v >= 7 => {
            let r: DirsyncGraph = fields(rest)?;
            crate::dirsync::graph_page(&r.what, &r.value).ok_or("invalid_request")
        }
        "dirsync_url" if v >= 7 => {
            let r: DirsyncUrl = fields(rest)?;
            Ok(json!({"allowed": crate::dirsync::url_allowed(&r.provider, &r.url)}))
        }
        "totp_new" if v >= 6 => {
            let r: TotpNew = fields(rest)?;
            let secret = totp::new_secret().ok_or("internal")?;
            let uri = totp::otpauth_uri(&r.issuer, &r.account, &secret);
            Ok(json!({"secret": secret, "uri": uri}))
        }
        "totp_verify" if v >= 6 => {
            let r: TotpVerify = fields(rest)?;
            Ok(match totp::verify(&r.secret, &r.code, r.now, r.last_step) {
                Ok(step) => json!({"valid": true, "step": step}),
                Err(e) => refused(e.code()),
            })
        }
        "recovery_new" if v >= 6 => {
            if !rest.is_empty() {
                return Err("invalid_request");
            }
            let (codes, hashes) = mfa::new_set().ok_or("internal")?;
            Ok(json!({"codes": codes, "hashes": hashes}))
        }
        "recovery_check" if v >= 6 => {
            let r: RecoveryCheck = fields(rest)?;
            Ok(json!({"index": mfa::check(&r.code, &r.hashes)}))
        }
        "mfa_asserted" if v >= 6 => {
            let r: MfaAsserted = fields(rest)?;
            Ok(json!({"asserted": mfa::mfa_asserted(&r.amr, &r.acr)}))
        }
        "saml_id" if v >= 6 => {
            if !rest.is_empty() {
                return Err("invalid_request");
            }
            Ok(json!({"id": saml::new_id().ok_or("internal")?}))
        }
        "saml_request" if v >= 6 => {
            let r: SamlRequest = fields(rest)?;
            let xml = saml::authn_request(&r.id, &r.sp_entity_id, &r.acs_url, &r.destination, r.now);
            Ok(json!({"saml_request": saml::redirect_encode(&xml)}))
        }
        "saml_sp_metadata" if v >= 6 => {
            let r: SamlSpMetadata = fields(rest)?;
            Ok(json!({"xml": saml::sp_metadata(&r.sp_entity_id, &r.acs_url)}))
        }
        "saml_idp_metadata" if v >= 6 => {
            let r: SamlIdpMetadata = fields(rest)?;
            Ok(match saml::parse_metadata(&r.xml) {
                Ok(m) => json!({"valid": true, "entity_id": m.entity_id, "sso_url": m.sso_url,
                                "certs": m.certs, "wants_signed_requests": m.wants_signed_requests}),
                Err(e) => refused(e),
            })
        }
        "saml_validate" if v >= 6 => {
            let r: SamlValidate = fields(rest)?;
            let input = saml::Input {
                response_b64: &r.response,
                certs: &r.certs,
                sp_entity_id: &r.sp_entity_id,
                acs_url: &r.acs_url,
                idp_entity_id: &r.idp_entity_id,
                in_response_to: &r.in_response_to,
                now: r.now,
            };
            Ok(match saml::validate(&input) {
                Ok(a) => {
                    let mut out = json!({"valid": true, "name_id": a.name_id,
                                         "authn_context": a.authn_context, "attributes": a.attributes,
                                         "assertion_id": a.assertion_id,
                                         "not_on_or_after": a.not_on_or_after});
                    if let Some(f) = a.name_id_format {
                        out["name_id_format"] = Value::String(f);
                    }
                    if let Some(i) = a.session_index {
                        out["session_index"] = Value::String(i);
                    }
                    out
                }
                Err(e) => refused(e),
            })
        }
        "saml_check_certs" if v >= 6 => {
            let r: SamlCheckCerts = fields(rest)?;
            Ok(json!({"usable": saml::usable_certs(&r.certs)}))
        }
        "aws_check" if v >= 6 => {
            let r: AwsCheck = fields(rest)?;
            Ok(
                match workload::aws_check_request(&r.method, &r.url, &r.body, &r.headers, &r.audience, r.now) {
                    Ok(replay) => json!({"valid": true, "replay": replay}),
                    Err(e) => refused(e),
                },
            )
        }
        "aws_identity" if v >= 6 => {
            let r: AwsIdentityReq = fields(rest)?;
            Ok(match workload::aws_identity(&r.xml) {
                Ok(id) => json!({"valid": true, "identity": id}),
                Err(e) => refused(e),
            })
        }
        "workload_check_mapping" if v >= 6 => {
            let r: WorkloadCheckMapping = fields(rest)?;
            Ok(match workload::check_mapping(&r.mapping) {
                Ok(()) => json!({"valid": true}),
                Err(e) => refused(e),
            })
        }
        "workload_resolve" if v >= 6 => {
            let r: WorkloadResolve = fields(rest)?;
            Ok(match workload::resolve(&r.identity, &r.mappings) {
                Ok(m) => json!({"valid": true, "mapping_id": m.mapping_id, "principal_id": m.principal_id,
                                "workspace_id": m.workspace_id}),
                Err(e) => refused(e),
            })
        }
        _ => Err("unknown_op"),

    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn op_names_are_case_sensitive() {
        let a = handle(r#"{"v":1,"op":"Secret_Check","secret":"s","hash":"h"}"#);
        assert_eq!(a, err("unknown_op"));
    }

    #[test]
    fn errors_never_echo_the_input() {
        let secret = "s3cr3t-do-not-echo";
        for req in [
            format!(r#"{{"v":1,"op":"secret_check","secret":"{secret}","hash":5}}"#),
            format!(r#"{{"v":1,"op":"jwt_validate","token":"{secret}"}}"#),
            format!(r#"{{"v":1,"op":"scim_filter","filter":"{secret}"}}"#),
            format!(r#"{{"v":1,"op":"{secret}"}}"#),
            format!(r#"{{"v":1,"op":"secret_check","{secret}":1}}"#),
            format!("not json {secret}"),
        ] {
            let a = handle(&req);
            assert!(!a.contains(secret), "{a}");
            assert!(a.contains("\"ok\":false"), "{a}");
        }
    }

    #[test]
    fn oversized_requests_are_refused() {
        let big = format!(
            r#"{{"v":1,"op":"scim_filter","filter":"{}"}}"#,
            "a".repeat(MAX_REQUEST_BYTES)
        );
        assert_eq!(handle(&big), err("too_large"));
    }

    #[test]
    fn unknown_claims_and_fields_are_not_returned() {
        // A token carrying `tid` and `ver`: the answer holds only the kept claims.
        let case: Value =
            serde_json::from_str(include_str!("../tests/conformance/01-valid-token.json")).unwrap();
        let got: Value = serde_json::from_str(&handle(&case["request"].to_string())).unwrap();
        let claims = got["claims"].as_object().unwrap();
        let mut keys: Vec<_> = claims.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            [
                "email",
                "groups",
                "name",
                "oid",
                "preferred_username",
                "sub"
            ]
        );
    }

    #[test]
    fn contracts_are_one_to_seven() {
        assert_eq!(SUPPORTED_CONTRACTS, [1, 2, 3, 4, 5, 6, 7]);
        assert_eq!(CONTRACT_VERSION, 7);
    }

    fn padded(v: u16, op: &str, fields: &str, len: usize) -> String {
        let head = format!(r#"{{"v":{v},"op":"{op}",{fields},"pad":""#);
        let n = len.saturating_sub(head.len() + 2);
        format!("{head}{}\"}}", "a".repeat(n))
    }

    #[test]
    fn v2_ops_may_be_up_to_16_mib_and_nothing_else_above_1_mib() {
        let two_mib = 2 * 1024 * 1024;
        // A 2 MiB v2 op is read (the pad field is unknown: invalid_request proves it got past the size check).
        let r = padded(
            2,
            "mirror_diff",
            r#""current":{"nodes":[],"grants":[],"labels":[]},"desired":{"nodes":[],"grants":[],"labels":[]}"#,
            two_mib,
        );
        assert!(r.len() > MAX_REQUEST_BYTES);
        assert_eq!(handle(&r), err("invalid_request"));
        let r = padded(
            2,
            "uc_translate_grants",
            r#""securables":[],"principals":{}"#,
            two_mib,
        );
        assert_eq!(handle(&r), err("invalid_request"));
        // A real 2 MiB translation answers.
        let tags: Vec<String> = (0..100_000)
            .map(|i| format!(r#"{{"key":"k{i}"}}"#))
            .collect();
        let r = format!(
            r#"{{"v":2,"op":"uc_translate_grants","principals":{{}},"securables":[{{"full_name":"c.s","type":"schema","tags":[{}]}}]}}"#,
            tags.join(",")
        );
        assert!(r.len() > MAX_REQUEST_BYTES && r.len() < MAX_V2_REQUEST_BYTES);
        let got: Value = serde_json::from_str(&handle(&r)).unwrap();
        assert_eq!(got["ok"], true);
        assert_eq!(got["labels"].as_array().unwrap().len(), 100_000);
        // Every other request above 1 MiB is too_large, as in v1: v1 ops at v2, v2 ops at v1, bad JSON, bad versions.
        for r in [
            padded(2, "secret_check", r#""secret":"s","hash":"h""#, two_mib),
            padded(1, "mirror_diff", r#""current":{},"desired":{}"#, two_mib),
            padded(99, "mirror_diff", r#""current":{},"desired":{}"#, two_mib),
            padded(3, "gateway_outbound", r#""kind":"litellm""#, two_mib),
            padded(2, "Mirror_Diff", r#""x":1"#, two_mib),
            format!("not json {}", "a".repeat(two_mib)),
            format!(r#"{{"op":"mirror_diff","pad":"{}"}}"#, "a".repeat(two_mib)),
        ] {
            assert_eq!(handle(&r), err("too_large"));
        }
        // Above 16 MiB everything is too_large.
        let r = padded(
            2,
            "mirror_diff",
            r#""current":{},"desired":{}"#,
            MAX_V2_REQUEST_BYTES + 1,
        );
        assert_eq!(handle(&r), err("too_large"));
    }

    #[test]
    fn v2_ops_at_v1_are_unknown_and_errors_never_echo() {
        let secret = "dbx-secret-do-not-echo";
        for req in [
            format!(r#"{{"v":1,"op":"mirror_diff","current":"{secret}"}}"#),
            format!(r#"{{"v":2,"op":"mirror_diff","current":"{secret}","desired":{{}}}}"#),
            format!(
                r#"{{"v":2,"op":"uc_translate_grants","securables":[{{"full_name":"{secret}"}}],"principals":{{}}}}"#
            ),
            format!(
                r#"{{"v":2,"op":"uc_translate_grants","securables":[],"principals":{{"a":"{secret}","{secret}":1}}}}"#
            ),
        ] {
            let a = handle(&req);
            assert!(!a.contains(secret), "{a}");
            assert!(a.contains("\"ok\":false"), "{a}");
        }
        assert_eq!(
            handle(r#"{"v":1,"op":"uc_translate_grants","securables":[],"principals":{}}"#),
            err("unknown_op")
        );
    }

    #[test]
    fn v2_ops_never_panic_on_odd_input() {
        for req in [
            r#"{"v":2,"op":"uc_translate_grants","securables":[{"full_name":"é.ß.ü","type":"t","owner":"","grants":[{"principal":"","privileges":["SELECT"]}],"tags":[{"key":"é"}]}],"principals":{"":"x"}}"#,
            r#"{"v":2,"op":"uc_translate_grants","securables":[{"full_name":"...","type":"","owner":null}],"principals":{}}"#,
            r#"{"v":2,"op":"mirror_diff","current":{"nodes":[{"source_full_name":""}],"grants":[],"labels":[]},"desired":{"nodes":[{"source_full_name":"","x":[1,{"y":null}]}],"grants":[],"labels":[]}}"#,
            r#"{"v":2,"op":"mirror_diff","current":null,"desired":[]}"#,
        ] {
            let got: Value = serde_json::from_str(&handle(req)).unwrap();
            assert!(got["ok"].is_boolean(), "{got}");
        }
    }

    #[test]
    fn bad_views_and_roles_are_invalid_requests() {
        let a = handle(
            r#"{"v":1,"op":"scim_patch","resource":"User","current":{"active":true,"x":1},"operations":[]}"#,
        );
        assert_eq!(a, err("invalid_request"));
        let a = handle(
            r#"{"v":1,"op":"org_role","groups":[],"role_mappings":[{"group":"g","role":"root"}]}"#,
        );
        assert_eq!(a, err("invalid_request"));
        let a = handle(r#"{"v":1,"op":"subject_key","claims":{}}"#);
        assert_eq!(a, err("missing_subject"));
    }

    #[test]
    fn v3_ops_never_panic_and_never_echo() {
        let secret = "gw-secret-do-not-echo";
        let odd = [
            format!(
                r#"{{"v":3,"op":"gateway_outbound","kind":"litellm","mode":"client","family":"openai","headers":[["x-é","{secret}"]],"request_id":"r"}}"#
            ),
            r#"{{"v":3,"op":"gateway_outbound","kind":"portkey","mode":"client","family":"openai","headers":[["x-portkey-metadata","{{\"a\":[[[[[[[[[[1]]]]]]]]]],\"b\":1e999}}"]],"request_id":"r"}}"#.to_string(),
            format!(
                r#"{{"v":3,"op":"gateway_outbound","kind":"portkey","mode":"managed","family":"openai","headers":[],"request_id":"r","injected":{{"key":"{secret}é"}}}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_reply_headers","kind":"portkey","mode":"managed","headers":[["{secret} x","é"]]}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_inbound","gateway":{{"id":"g","inbound":true,"mode":"asserted","source_cidrs":["{secret}"],"kind":"litellm"}},"key":{{"kind":"gateway_key","principal":"p","workspace":"w"}},"presented":{{"user_token":4294967295,"assertion":4294967295}},"now":0,"source_ip":"x","seen_nonce":false}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_inbound","gateway":{{"id":"g","inbound":true,"mode":"user_token","source_cidrs":[],"kind":"litellm"}},"key":{{"kind":"gateway_key","principal":"p","workspace":"w","member_of":["w"]}},"presented":{{"user_token":1,"assertion":0}},"user":{{"refuse":"{secret}-X","status":401}},"now":0,"source_ip":"","seen_nonce":false}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_assert_verify","assertion":"v1.{secret}.é","secret":"{secret}","gw":"g","now":-9223372036854775808}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_assert_sign","secret":"AAAA","gw":"{secret}","sub":"s","ws":"w","iat":0}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_hop_verify","key":"{secret}","hop":"v1.{secret}.1.x","now":9223372036854775807}}"#
            ),
            format!(
                r#"{{"v":3,"op":"gateway_hop_sign","key":"AAAA","request_id":"{secret}","iat":0}}"#
            ),
        ];
        for req in odd {
            let a = handle(&req);
            assert!(!a.contains(secret), "{a}");
            let got: Value = serde_json::from_str(&a).unwrap();
            assert!(got["ok"].is_boolean(), "{got}");
        }
    }

    #[test]
    fn gateway_refusals_are_not_ok() {
        let a = handle(
            r#"{"v":3,"op":"gateway_outbound","kind":"litellm","mode":"managed","family":"openai","headers":[],"request_id":"r"}"#,
        );
        assert_eq!(
            a,
            r#"{"ok":false,"refuse":"gateway_key_missing","status":503}"#
        );
    }

    #[test]
    fn assert_sign_without_a_nonce_draws_one() {
        let s = r#"{"v":3,"op":"gateway_assert_sign","secret":"BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc=","gw":"g","sub":"s","ws":"w","iat":5}"#;
        let (a, b) = (handle(s), handle(s));
        assert!(a.contains(r#""ok":true"#) && a != b, "{a}");
    }

    #[test]
    fn the_fast_path_answers_as_the_general_path() {
        let dir =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/gateway");
        let mut n = 0;
        for e in std::fs::read_dir(dir).unwrap() {
            let case: Value =
                serde_json::from_str(&std::fs::read_to_string(e.unwrap().path()).unwrap()).unwrap();
            let mut pairs = vec![(case["op"].clone(), case["in"].clone())];
            for a in case["also"].as_array().into_iter().flatten() {
                pairs.push((
                    a.get("op").cloned().unwrap_or(case["op"].clone()),
                    a["in"].clone(),
                ));
            }
            for (op, input) in pairs {
                let op = op.as_str().unwrap().to_string();
                if !matches!(op.as_str(), "gateway_outbound" | "gateway_inbound")
                    || input.get("v").is_some()
                {
                    continue;
                }
                let mut req = input.as_object().unwrap().clone();
                req.insert("v".into(), 3.into());
                req.insert("op".into(), op.clone().into());
                let fast: Value =
                    serde_json::from_str(&handle(&Value::Object(req).to_string())).unwrap();
                let general: Value = serde_json::from_str(&respond(dispatch(
                    3,
                    &op,
                    input.as_object().unwrap().clone(),
                )))
                .unwrap();
                assert_eq!(fast, general, "{op} {input}");
                n += 1;
            }
        }
        assert!(n > 50, "{n}");
        // A repeated `v` cannot be read by the fast path: the general path answers (the last `v` wins there).
        let r = r#"{"v":1,"v":3,"op":"gateway_outbound","kind":"litellm","mode":"managed","family":"openai","headers":[],"request_id":"r"}"#;
        assert_eq!(
            handle(r),
            r#"{"ok":false,"refuse":"gateway_key_missing","status":503}"#
        );
    }

    #[test]
    fn v4_ops_never_panic_and_never_echo() {
        let secret = "runtime-seed-do-not-echo";
        let seed = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=";
        for req in [
            format!(r#"{{"v":4,"op":"runtime_keygen","seed":"{secret}"}}"#),
            format!(r#"{{"v":4,"op":"runtime_keygen","seed":"{seed}","{secret}":1}}"#),
            format!(
                r#"{{"v":4,"op":"runtime_sign","seed":"{seed}","kid":"{secret}","kind":"bundle","payload":{{}}}}"#
            ),
            format!(
                r#"{{"v":4,"op":"runtime_sign","seed":"{seed}","kid":"rk_56475aa75463474c","kind":"bundle","payload":{{"iss":"{secret}","aud":["a"],"iat":0,"ttl_s":1,"x":1e999}}}}"#
            ),
            format!(
                r#"{{"v":4,"op":"runtime_sign","seed":"{seed}","kid":"rk_56475aa75463474c","kind":"lease","payload":{{"iss":"i","aud":["a"],"iat":0,"ttl_s":1,"x":"{secret}\u0301"}}}}"#
            ),
            format!(
                r#"{{"v":4,"op":"runtime_verify","token":"ccrt1.bundle.rk_56475aa75463474c.{secret}.{secret}","keys":[{{"kid":"rk_56475aa75463474c","public":"{seed}"}}],"expect":{{"kind":"bundle","iss":"i","aud":["a"],"now_server":-9223372036854775808}}}}"#
            ),
            format!(
                r#"{{"v":4,"op":"runtime_verify","token":"{secret}","keys":[{{"kid":"k","public":"{secret}"}}],"expect":{{"kind":"bundle","iss":"i","aud":["a"]}}}}"#
            ),
            format!(
                r#"{{"v":4,"op":"runtime_verify","token":"t","keys":[{{"kid":"k","public":"{seed}"}}],"expect":{{"kind":"{secret}","iss":"i","aud":["a"]}}}}"#
            ),
        ] {
            let a = handle(&req);
            assert!(!a.contains(secret), "{a}");
            let v: Value = serde_json::from_str(&a).unwrap();
            assert_eq!(v["ok"], false, "{a}");
        }
    }

    #[test]
    fn v5_ops_never_panic_and_never_echo() {
        let secret = "delegation-secret-do-not-echo";
        let seed = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=";
        let key = r#"[{"kid":"rk_56475aa75463474c","public":"A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="}]"#;
        for req in [
            format!(r#"{{"v":5,"op":"ticket_new","{secret}":1}}"#),
            format!(r#"{{"v":5,"op":"ticket_hash","ticket":"cca2a_{secret}"}}"#),
            format!(
                r#"{{"v":5,"op":"ticket_admit","presented":"{secret}","credential":{{"principal":"p","workspace":"w"}},"row":null,"epoch":0,"now":0}}"#
            ),
            format!(
                r#"{{"v":5,"op":"ticket_admit","presented":"x","credential":{{"principal":"{secret}"}},"row":null,"epoch":0,"now":0}}"#
            ),
            format!(r#"{{"v":5,"op":"pairwise","key":"{secret}","agent":"a","principal":"p"}}"#),
            format!(
                r#"{{"v":5,"op":"assertion","seed":"{seed}","pairwise_key":"{seed}","iss":"{secret}","agent":"a","task":"t","chain":["p","p"],"subject":"pairwise","iat":0,"ttl_s":1}}"#
            ),
            format!(
                r#"{{"v":5,"op":"assertion","seed":"{seed}","pairwise_key":"{seed}","iss":"i","agent":"a","task":"t","chain":["p"],"subject":"{secret}","iat":0,"ttl_s":1}}"#
            ),
            format!(
                r#"{{"v":5,"op":"verify_assertion","assertion":"{secret}.{secret}.{secret}","keys":{key},"expect":{{"iss":"i","aud":"a","now":-9223372036854775808}}}}"#
            ),
            format!(
                r#"{{"v":5,"op":"verify_assertion","assertion":"eyJhbGciOiJFZERTQSJ9.{secret}.x","keys":{key},"expect":{{"iss":"i","aud":"a","now":9223372036854775807}}}}"#
            ),
            format!(
                r#"{{"v":5,"op":"card_sign","seed":"{seed}","kid":"{secret}","card":{{"name":"{secret}"}}}}"#
            ),
            format!(
                r#"{{"v":5,"op":"card_verify","card":{{"name":"{secret}","signatures":[{{"protected":"{secret}","signature":"{secret}"}}]}},"keys":{key}}}"#
            ),
            format!(r#"{{"v":5,"op":"a2a_jwk","seed":"{secret}"}}"#),
        ] {
            let a = handle(&req);
            assert!(!a.contains(secret), "{a}");
            let v: Value = serde_json::from_str(&a).unwrap();
            assert_eq!(v["ok"], false, "{a}");
        }
    }

    #[test]
    fn runtime_verify_answers_the_same_on_every_path() {
        let seed = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=";
        let keygen: Value = serde_json::from_str(&handle(&format!(
            r#"{{"v":4,"op":"runtime_keygen","seed":"{seed}"}}"#
        )))
        .unwrap();
        for pad in [10, 100_000] {
            let payload =
                json!({"iss": "i", "aud": ["a"], "iat": 5, "ttl_s": 900, "pad": "é".repeat(pad)});
            let signed: Value = serde_json::from_str(&handle(
                &json!({"v": 4, "op": "runtime_sign", "seed": seed, "kid": keygen["kid"], "kind": "lease",
                        "payload": payload})
                .to_string(),
            ))
            .unwrap();
            for kind in ["lease", "bundle"] {
                let fields = json!({"token": signed["token"],
                    "keys": [{"kid": keygen["kid"], "public": keygen["public_b64"]}],
                    "expect": {"kind": kind, "iss": "i", "aud": ["a"], "now_server": 6}});
                let mut req = fields.clone();
                req["v"] = 4.into();
                req["op"] = "runtime_verify".into();
                let fast = handle(&req.to_string());
                let general = respond(dispatch(
                    4,
                    "runtime_verify",
                    fields.as_object().unwrap().clone(),
                ));
                assert_eq!(fast, general);
                let v: Value = serde_json::from_str(&fast).unwrap();
                if kind == "lease" {
                    assert_eq!(v["payload"], payload);
                    assert_eq!(v["ttl_s"], 299, "ttl 900 counts as 300, less 1 s of age");
                } else {
                    assert_eq!(v, json!({"ok": false, "refuse": "wrong_kind"}));
                }
            }
        }
    }
}
