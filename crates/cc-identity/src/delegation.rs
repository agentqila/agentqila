//! Contract 5 (C3 R4 A2A gateway, plan `docs/superpowers/plans/2026-10-23-c3-r4-a2a-gateway.md`, AG8 / AG9 / AG16):
//! delegation tickets, the signed delegation assertion with pairwise ids, and the signature on the republished agent
//! card. No I/O and no clock: hosts read the rows, pass `now` and act on the answer. Every refusal is a code; nothing
//! here panics on any input.
//!
//! **Tickets** (AG8): `cca2a_` + 43 base64url characters (32 random bytes). Only the SHA-256 of the ticket text
//! (lowercase hex) is stored. [`ticket_admit`] admits a presented ticket only with the row it hashes to, presented by
//! the row's audience, in the row's workspace, before `expires_at`, not ended, and under the auth epoch the ticket was
//! issued in (any withdrawal bumps the epoch and so revokes every ticket). The admitted chain is the row's chain (its
//! last link is the audience). A ticket issued to an agent that itself called under a ticket records its **lineage**:
//! the hashes of the tickets it descends from (root first, the issuing parent ticket last). It is live only while every
//! ticket of its own lineage is live (the host reads each one as an [`Ancestor`]): ending any ancestor's task ends
//! every ticket issued under it, and nothing else.
//!
//! **Pairwise ids** (AG9): `ccp_` + 26 base32 characters (130 bits) of
//! `BLAKE3-keyed(K, u64le(len(agent)) || agent || principal)`, where `K = BLAKE3-derive_key(PAIRWISE_CONTEXT, seed)`
//! and `seed` is the install's own pairwise secret (`CC_A2A_PAIRWISE_KEY`, not the signing seed: ids stay
//! stable across a signing-key rotation). The agent id is in the input, so one principal has unrelated ids at
//! two remote agents; the key is the install's, so no agent can compute or reverse one. The length prefix makes the
//! input split one way only.
//!
//! **Delegation assertion** (AG9): a compact JWS (RFC 7515), EdDSA (Ed25519), protected header exactly
//! `{"alg":"EdDSA","kid":"<kid>","typ":"cc-a2a-delegation+jwt"}`, payload the canonical JSON
//! ([`crate::runtime_sign::canonical`]) of `{iss, aud, iat, exp, jti, task, sub, act?}`: `aud` the agent id, `exp`
//! at most [`MAX_ASSERTION_TTL`] after `iat`, `sub` the origin and `act` the rest of the chain as nested RFC 8693 actor
//! claims, the immediate caller outermost (`chain [o, a, b]` → `sub o, act {sub b, act {sub a}}`). Ids are pairwise
//! unless the agent is configured with `subject: principal_id`. [`verify_assertion`] checks the signature before it
//! reads the payload, then the canonical form, issuer, exact audience and the time window; its `ttl_s` is the life left
//! at the verifier's `now`.
//!
//! **Card signature** (AG16, A2A §8.4): a detached JWS over the RFC 8785 (JCS) form of the card without
//! `signatures`, protected header exactly `{"alg":"EdDSA","kid":"<kid>","typ":"JOSE"}`; the card carries
//! `signatures: [{"protected", "signature"}]`. [`card_verify`] needs every signature that names a held key to hold and
//! at least one to exist.
//!
//! The two JWS kinds carry different `typ` values in their signed headers ([`Kind::A2aDelegation`],
//! [`Kind::A2aCard`]), so a card signature is never an assertion and the reverse; neither is a `ccrt1` token.
use crate::runtime_sign::{self, jws_sign, jws_verify, JwsRefuse, Kind, SigningKey, VerifyKey};
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use base64::Engine;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

/// The prefix of a delegation ticket.
pub const TICKET_PREFIX: &str = "cca2a_";
/// The random bytes in a ticket.
pub const TICKET_BYTES: usize = 32;
/// The length of a ticket's text: the prefix and 43 base64url characters.
pub const TICKET_LEN: usize = TICKET_PREFIX.len() + 43;
/// The most links a chain may hold (AG7 `MAX_CHAIN`).
pub const MAX_CHAIN: usize = 8;
/// The longest principal, agent, task or workspace id, in bytes.
pub const MAX_ID_BYTES: usize = 256;
/// The longest life of a delegation assertion, in seconds (AG9).
pub const MAX_ASSERTION_TTL: u64 = 60;
/// How far in the future an assertion's `iat` may lie at the verifier's `now`, in seconds (clock skew).
pub const ASSERTION_SKEW: u64 = 60;
/// The longest assertion read, in bytes; anything longer is refused unread.
pub const MAX_ASSERTION_BYTES: usize = 16 * 1024;
/// The largest canonical card signed or verified, in bytes (AG13's bound).
pub const MAX_CARD_BYTES: usize = 1024 * 1024;
/// The most signatures a card may carry.
pub const MAX_SIGNATURES: usize = 16;
/// The prefix of a pairwise id.
pub const PAIRWISE_PREFIX: &str = "ccp_";
/// The base32 characters of a pairwise id after its prefix.
pub const PAIRWISE_CHARS: usize = 26;
/// The BLAKE3 key-derivation context of the pairwise key.
pub const PAIRWISE_CONTEXT: &str = "contextcompiler.dev 2026-10-23 a2a pairwise id v1";

fn id_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= MAX_ID_BYTES
}

fn hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push(char::from(HEX[usize::from(b >> 4)]));
        s.push(char::from(HEX[usize::from(b & 15)]));
    }
    s
}

// ---- tickets ------------------------------------------------------------------------------------------------------

/// Whether `t` has a ticket's shape: [`TICKET_PREFIX`] and 43 characters of strict base64url (32 bytes).
pub fn ticket_shape(t: &str) -> bool {
    t.len() == TICKET_LEN
        && t.strip_prefix(TICKET_PREFIX).is_some_and(|b| {
            URL_SAFE_NO_PAD
                .decode(b)
                .is_ok_and(|raw| raw.len() == TICKET_BYTES)
        })
}

/// The stored form of a ticket: the SHA-256 of its text, lowercase hex; `None` when it is not a ticket's shape.
pub fn ticket_hash(t: &str) -> Option<String> {
    ticket_shape(t).then(|| hex(&Sha256::digest(t.as_bytes())))
}

/// A fresh ticket and its hash, from the operating system's random source; `None` when that source fails.
pub fn ticket_new() -> Option<(String, String)> {
    use ring::rand::{SecureRandom, SystemRandom};
    let mut b = [0u8; TICKET_BYTES];
    SystemRandom::new().fill(&mut b).ok()?;
    let t = format!("{TICKET_PREFIX}{}", URL_SAFE_NO_PAD.encode(b));
    let h = ticket_hash(&t)?;
    Some((t, h))
}

/// A field that must be present, even as `null` (with `deserialize_with` and no `default`, an absent field is an
/// error rather than `None`).
fn nullable<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> Result<Option<T>, D::Error> {
    Option::<T>::deserialize(d)
}

/// A ticket row as the host read it (`cc_a2a_tickets`, AG8), keyed by the presented ticket's hash.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TicketRow {
    /// The SHA-256 hex of the ticket (the row's key).
    pub ticket_hash: String,
    /// The gateway task the ticket belongs to.
    pub task_id: String,
    /// The workspace of the task.
    pub workspace_id: String,
    /// The chain of principal ids, origin first, the audience last.
    pub chain: Vec<String>,
    /// The number of agent links in the chain (AG7).
    pub depth: u64,
    /// The principal the ticket was issued to (the target agent).
    pub audience: String,
    /// When the ticket stops being admitted (unix s; the task deadline).
    pub expires_at: i64,
    /// When the ticket was ended (unix s), or `null` while it is live (required, even as `null`).
    #[serde(deserialize_with = "nullable")]
    pub ended_at: Option<i64>,
    /// The auth epoch the ticket was issued under.
    pub epoch: u64,
    /// The ticket's lineage: the SHA-256 hex of every ticket it descends from, root first, the ticket presented when
    /// it was issued last (empty for a ticket issued to a caller acting without one). At most [`MAX_CHAIN`] - 2,
    /// fewer than the chain's links after the origin, distinct, never the row's own hash.
    #[serde(default)]
    pub lineage: Vec<String>,
}

/// One ancestor ticket of a row's lineage as the host read it: its hash, its expiry, its end, and whether its task is
/// still open (exists, not ended, deadline not passed).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Ancestor {
    /// The SHA-256 hex of the ancestor ticket.
    pub ticket_hash: String,
    /// When it stops being admitted (unix s).
    pub expires_at: i64,
    /// When it was ended (unix s), or `null` (required, even as `null`).
    #[serde(deserialize_with = "nullable")]
    pub ended_at: Option<i64>,
    /// Whether the ancestor's task is still open.
    pub task_open: bool,
}

/// The credential a ticket is presented with (already resolved by the host).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Credential {
    /// The credential's principal (an agent principal).
    pub principal: String,
    /// The credential's workspace.
    pub workspace: String,
}

/// Everything [`ticket_admit`] decides from.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TicketFacts {
    /// The `X-CC-Delegation` value as presented.
    pub presented: String,
    /// The credential it came with.
    pub credential: Credential,
    /// The row found under the presented ticket's hash, or `null` when there is none (required, even as `null`).
    #[serde(deserialize_with = "nullable")]
    pub row: Option<TicketRow>,
    /// The current auth epoch.
    pub epoch: u64,
    /// The host's `now` (unix s).
    pub now: i64,
    /// The rows the host found for the row's lineage (any order; a lineage hash with no row here ends the ticket).
    #[serde(default)]
    pub ancestors: Vec<Ancestor>,
}

/// An admitted ticket: the delegated chain the request acts under.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Admitted {
    /// The ticket's chain (origin first, the presenting agent last).
    pub chain: Vec<String>,
    /// The chain's agent depth.
    pub depth: u64,
    /// The gateway task the request belongs to.
    pub task: String,
    /// The task's workspace.
    pub workspace: String,
}

/// Why a ticket is not admitted. Every variant is a refusal; [`TicketRefuse::code`] and [`TicketRefuse::status`] are
/// what crosses the boundary.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TicketRefuse {
    /// The presented value is not a ticket's shape.
    Malformed,
    /// No row, or a row that is not the presented ticket's.
    Unknown,
    /// The row breaks its own invariants (chain, depth, audience): refused, never repaired.
    Invalid,
    /// Presented with another principal's credential.
    AudienceMismatch,
    /// Presented with a credential of another workspace.
    WorkspaceMismatch,
    /// The task ended (terminal state, cancelled, budget).
    Ended,
    /// The task's deadline passed.
    Expired,
    /// A withdrawal since issue (auth epoch moved).
    Revoked,
}

impl TicketRefuse {
    /// The refusal code.
    pub fn code(self) -> &'static str {
        match self {
            TicketRefuse::Malformed => "ticket_malformed",
            TicketRefuse::Unknown => "ticket_unknown",
            TicketRefuse::Invalid => "ticket_invalid",
            TicketRefuse::AudienceMismatch => "ticket_audience_mismatch",
            TicketRefuse::WorkspaceMismatch => "ticket_workspace_mismatch",
            TicketRefuse::Ended => "ticket_ended",
            TicketRefuse::Expired => "ticket_expired",
            TicketRefuse::Revoked => "ticket_revoked",
        }
    }

    /// The HTTP status the host answers with.
    pub fn status(self) -> u16 {
        match self {
            TicketRefuse::WorkspaceMismatch => 403,
            _ => 401,
        }
    }
}

fn chain_ok(chain: &[String], min: usize) -> bool {
    chain.len() >= min
        && chain.len() <= MAX_CHAIN
        && chain.iter().all(|c| id_ok(c))
        && runtime_sign::distinct(chain.iter())
}

fn hash_ok(h: &str) -> bool {
    h.len() == 64 && h.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Whether every ticket of `row`'s lineage is live at `now`: present among `ancestors`, not ended, not expired, and
/// its task open. An ancestor the host did not find ends the ticket (fail closed).
fn lineage_live(row: &TicketRow, ancestors: &[Ancestor], now: i64) -> bool {
    row.lineage.iter().all(|h| {
        ancestors
            .iter()
            .find(|a| &a.ticket_hash == h)
            .is_some_and(|a| a.ended_at.is_none() && now < a.expires_at && a.task_open)
    })
}

/// Admit a presented ticket (AG8). Order: shape, row present and hashing to the presented ticket (constant time),
/// row invariants (its lineage included), audience, workspace, ended (the row, or any ticket of its lineage), expired,
/// epoch.
pub fn ticket_admit(f: &TicketFacts) -> Result<Admitted, TicketRefuse> {
    let hash = ticket_hash(&f.presented).ok_or(TicketRefuse::Malformed)?;
    let row = f.row.as_ref().ok_or(TicketRefuse::Unknown)?;
    if !bool::from(hash.as_bytes().ct_eq(row.ticket_hash.as_bytes())) {
        return Err(TicketRefuse::Unknown);
    }
    let len = row.chain.len() as u64;
    let invariants = chain_ok(&row.chain, 2)
        && row.chain.last() == Some(&row.audience)
        && (1..=len).contains(&row.depth)
        && id_ok(&row.task_id)
        && id_ok(&row.workspace_id)
        && row.lineage.len() + 2 <= row.chain.len()
        && row
            .lineage
            .iter()
            .all(|h| hash_ok(h) && h != &row.ticket_hash)
        && runtime_sign::distinct(row.lineage.iter());
    if !invariants {
        return Err(TicketRefuse::Invalid);
    }
    if f.credential.principal != row.audience {
        return Err(TicketRefuse::AudienceMismatch);
    }
    if f.credential.workspace != row.workspace_id {
        return Err(TicketRefuse::WorkspaceMismatch);
    }
    // Any end time ends it, a future one too: an end is never scheduled.
    if row.ended_at.is_some() || !lineage_live(row, &f.ancestors, f.now) {
        return Err(TicketRefuse::Ended);
    }
    if f.now >= row.expires_at {
        return Err(TicketRefuse::Expired);
    }
    if f.epoch != row.epoch {
        return Err(TicketRefuse::Revoked);
    }
    Ok(Admitted {
        chain: row.chain.clone(),
        depth: row.depth,
        task: row.task_id.clone(),
        workspace: row.workspace_id.clone(),
    })
}

// ---- pairwise ids -------------------------------------------------------------------------------------------------

/// The install's pairwise-id key, derived from its pairwise secret (`CC_A2A_PAIRWISE_KEY`). Holds a secret: no `Debug`, never serialised.
pub struct PairwiseKey([u8; 32]);

impl PairwiseKey {
    /// The key from a 32-byte seed; `None` for any other length.
    pub fn from_seed(seed: &[u8]) -> Option<PairwiseKey> {
        (seed.len() == 32).then(|| PairwiseKey(blake3::derive_key(PAIRWISE_CONTEXT, seed)))
    }

    /// The key from standard (padded) base64 of a 32-byte seed.
    pub fn from_b64(seed_b64: &str) -> Option<PairwiseKey> {
        PairwiseKey::from_seed(&STANDARD.decode(seed_b64).ok()?)
    }
}

const BASE32: &[u8; 32] = b"abcdefghijklmnopqrstuvwxyz234567";

/// The pairwise id of `principal` at `agent`; `None` when either id is empty or longer than [`MAX_ID_BYTES`].
pub fn pairwise(key: &PairwiseKey, agent: &str, principal: &str) -> Option<String> {
    if !id_ok(agent) || !id_ok(principal) {
        return None;
    }
    let mut h = blake3::Hasher::new_keyed(&key.0);
    h.update(&(agent.len() as u64).to_le_bytes());
    h.update(agent.as_bytes());
    h.update(principal.as_bytes());
    let digest = h.finalize();
    let bytes = digest.as_bytes();
    let mut out = String::with_capacity(PAIRWISE_PREFIX.len() + PAIRWISE_CHARS);
    out.push_str(PAIRWISE_PREFIX);
    // 26 characters of 5 bits each, read big-endian from the digest's first 17 bytes.
    let (mut acc, mut bits, mut i) = (0u32, 0u32, 0usize);
    while out.len() < PAIRWISE_PREFIX.len() + PAIRWISE_CHARS {
        if bits < 5 {
            acc = (acc << 8) | u32::from(*bytes.get(i)?);
            bits += 8;
            i += 1;
        }
        bits -= 5;
        out.push(char::from(BASE32[((acc >> bits) & 31) as usize]));
    }
    Some(out)
}

// ---- the delegation assertion -------------------------------------------------------------------------------------

/// How the assertion names the chain's principals (per agent, AG9).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Subject {
    /// Pairwise ids (the default).
    Pairwise,
    /// The real principal ids.
    PrincipalId,
}

/// What the gateway asserts to an agent.
#[derive(Debug, Clone)]
pub struct AssertionIn<'a> {
    /// The install's A2A issuer URL.
    pub iss: &'a str,
    /// The target agent's id (`aud`, and the pairwise scope).
    pub agent: &'a str,
    /// The gateway task id.
    pub task: &'a str,
    /// The chain before the target, origin first, the immediate caller last (1 to [`MAX_CHAIN`] distinct ids).
    pub chain: &'a [String],
    /// How the chain is named.
    pub subject: Subject,
    /// Issued at (unix s, >= 0).
    pub iat: i64,
    /// Lifetime, 1 to [`MAX_ASSERTION_TTL`] s.
    pub ttl_s: u64,
    /// The JWT id (1 to 64 base64url characters).
    pub jti: &'a str,
}

/// Why an assertion was not made.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AssertionError {
    /// A claim out of range: an empty or overlong id, a chain empty, too long or repeating a link, a ttl outside 1 to
    /// 60 s, a negative `iat`, a malformed `jti`, or a string that is not NFC.
    InvalidClaims,
}

impl AssertionError {
    /// The error code.
    pub fn code(self) -> &'static str {
        match self {
            AssertionError::InvalidClaims => "invalid_claims",
        }
    }
}

/// A signed assertion.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Assertion {
    /// The compact JWS.
    pub jws: String,
    /// Its `exp`.
    pub exp: i64,
}

/// Whether `jti` is 1 to 64 characters of `[A-Za-z0-9_-]`.
pub fn jti_shape(jti: &str) -> bool {
    runtime_sign::kid_shape(jti)
}

/// The nested actor claim of `links` (the immediate caller last, so outermost).
fn act_of(links: &[String]) -> Option<Value> {
    let mut act: Option<Value> = None;
    for l in links {
        let mut m = Map::new();
        m.insert("sub".into(), Value::String(l.clone()));
        if let Some(inner) = act.take() {
            m.insert("act".into(), inner);
        }
        act = Some(Value::Object(m));
    }
    act
}

/// Sign a delegation assertion under `key` (its own kid), naming ids through `pk` unless `subject` is
/// [`Subject::PrincipalId`]. Deterministic for the same input.
pub fn assertion(
    key: &SigningKey,
    pk: &PairwiseKey,
    c: &AssertionIn,
) -> Result<Assertion, AssertionError> {
    use AssertionError::InvalidClaims;
    let ok = id_ok(c.iss)
        && id_ok(c.agent)
        && id_ok(c.task)
        && chain_ok(c.chain, 1)
        && c.iat >= 0
        && (1..=MAX_ASSERTION_TTL).contains(&c.ttl_s)
        && jti_shape(c.jti);
    if !ok {
        return Err(InvalidClaims);
    }
    let exp = c.iat.checked_add(c.ttl_s as i64).ok_or(InvalidClaims)?;
    let named: Vec<String> = match c.subject {
        Subject::PrincipalId => c.chain.to_vec(),
        Subject::Pairwise => c
            .chain
            .iter()
            .map(|p| pairwise(pk, c.agent, p))
            .collect::<Option<_>>()
            .ok_or(InvalidClaims)?,
    };
    let (origin, rest) = named.split_first().ok_or(InvalidClaims)?;
    let mut m = Map::new();
    m.insert("iss".into(), c.iss.into());
    m.insert("aud".into(), c.agent.into());
    m.insert("iat".into(), c.iat.into());
    m.insert("exp".into(), exp.into());
    m.insert("jti".into(), c.jti.into());
    m.insert("task".into(), c.task.into());
    m.insert("sub".into(), origin.clone().into());
    if let Some(act) = act_of(rest) {
        m.insert("act".into(), act);
    }
    let body = runtime_sign::canonical(&Value::Object(m)).ok_or(InvalidClaims)?;
    let (protected, sig) =
        jws_sign(key, Kind::A2aDelegation, body.as_bytes()).ok_or(InvalidClaims)?;
    Ok(Assertion {
        jws: format!(
            "{protected}.{}.{sig}",
            URL_SAFE_NO_PAD.encode(body.as_bytes())
        ),
        exp,
    })
}

/// What a verifier expects of an assertion.
#[derive(Debug, Clone, Copy)]
pub struct ExpectAssertion<'a> {
    /// The issuer (`iss` must equal it).
    pub iss: &'a str,
    /// The verifier's own agent id (`aud` must equal it).
    pub aud: &'a str,
    /// The verifier's `now` (unix s).
    pub now: i64,
}

/// Why an assertion is refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AssertionRefuse {
    /// Too long, malformed, a bad signature, or a payload that is not the canonical claim set.
    Invalid,
    /// The header names a key the verifier does not hold.
    UnknownKey,
    /// `iss` is not the expected issuer.
    WrongIssuer,
    /// `aud` is not the verifier.
    WrongAudience,
    /// `now` is at or after `exp`.
    Expired,
    /// `iat` lies more than [`ASSERTION_SKEW`] after `now`.
    NotYetValid,
}

impl AssertionRefuse {
    /// The refusal code.
    pub fn code(self) -> &'static str {
        match self {
            AssertionRefuse::Invalid => "invalid_assertion",
            AssertionRefuse::UnknownKey => "unknown_key",
            AssertionRefuse::WrongIssuer => "wrong_issuer",
            AssertionRefuse::WrongAudience => "wrong_audience",
            AssertionRefuse::Expired => "assertion_expired",
            AssertionRefuse::NotYetValid => "assertion_not_yet_valid",
        }
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Act {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    act: Option<Box<Act>>,
    sub: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Payload {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    act: Option<Act>,
    aud: String,
    exp: i64,
    iat: i64,
    iss: String,
    jti: String,
    sub: String,
    task: String,
}

/// A verified assertion.
#[derive(Debug, Clone, PartialEq)]
pub struct VerifiedAssertion {
    /// The signed claims, as signed.
    pub claims: Value,
    /// The chain the claims name, origin first, the immediate caller last.
    pub chain: Vec<String>,
    /// The seconds left at the verifier's `now`: `exp - max(now, iat)`, at least 1.
    pub ttl_s: u64,
    /// The key id it was signed with.
    pub kid: String,
}

/// Verify an assertion against the verifier's live `keys`. Order: size, three parts, the protected header (exactly
/// [`runtime_sign::jws_protected`] of [`Kind::A2aDelegation`]), the key id (`unknown_key`), the signature, then only
/// after the signature holds: the payload's canonical claim set, the chain, issuer, audience and time window.
pub fn verify_assertion(
    jws: &str,
    keys: &[VerifyKey],
    expect: &ExpectAssertion,
) -> Result<VerifiedAssertion, AssertionRefuse> {
    use AssertionRefuse::Invalid;
    if jws.len() > MAX_ASSERTION_BYTES {
        return Err(Invalid);
    }
    let mut parts = jws.split('.');
    let (Some(protected), Some(body_b64), Some(sig), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(Invalid);
    };
    let kid =
        jws_verify(protected, body_b64, sig, Kind::A2aDelegation, keys).map_err(|r| match r {
            JwsRefuse::UnknownKey => AssertionRefuse::UnknownKey,
            _ => Invalid,
        })?;
    // Authentic from here on.
    let body = URL_SAFE_NO_PAD.decode(body_b64).map_err(|_| Invalid)?;
    let payload: Payload = serde_json::from_slice(&body).map_err(|_| Invalid)?;
    let claims = serde_json::to_value(&payload).map_err(|_| Invalid)?;
    if runtime_sign::canonical(&claims)
        .as_deref()
        .map(str::as_bytes)
        != Some(body.as_slice())
    {
        return Err(Invalid);
    }
    let mut chain = Vec::new();
    let mut act = payload.act.as_ref();
    while let Some(a) = act {
        if chain.len() >= MAX_CHAIN {
            return Err(Invalid);
        }
        chain.push(a.sub.clone());
        act = a.act.as_deref();
    }
    chain.push(payload.sub.clone());
    chain.reverse();
    let life = payload.exp.checked_sub(payload.iat).ok_or(Invalid)?;
    let shape = chain_ok(&chain, 1)
        && payload.iat >= 0
        && (1..=MAX_ASSERTION_TTL as i64).contains(&life)
        && id_ok(&payload.iss)
        && id_ok(&payload.aud)
        && id_ok(&payload.task)
        && jti_shape(&payload.jti);
    if !shape {
        return Err(Invalid);
    }
    if payload.iss != expect.iss {
        return Err(AssertionRefuse::WrongIssuer);
    }
    if payload.aud != expect.aud {
        return Err(AssertionRefuse::WrongAudience);
    }
    if expect.now >= payload.exp {
        return Err(AssertionRefuse::Expired);
    }
    if payload.iat.saturating_sub(expect.now) > ASSERTION_SKEW as i64 {
        return Err(AssertionRefuse::NotYetValid);
    }
    // exp > now and exp > iat, so this is at least 1.
    let ttl_s = payload.exp.abs_diff(expect.now.max(payload.iat));
    Ok(VerifiedAssertion {
        claims,
        chain,
        ttl_s,
        kid,
    })
}

// ---- the card signature -------------------------------------------------------------------------------------------

/// Why a card was not signed or is refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CardRefuse {
    /// Not a JSON object, or `signatures` is not a list of `{protected, signature, header?}` objects.
    InvalidCard,
    /// The canonical card exceeds [`MAX_CARD_BYTES`], or it has more than [`MAX_SIGNATURES`] signatures.
    TooLarge,
    /// The signing key id is not the key's own.
    KidMismatch,
    /// No signature in this crate's form.
    Unsigned,
    /// Every signature in this crate's form names a key the verifier does not hold.
    UnknownKey,
    /// A signature that names a held key does not hold (a changed card, or another key's signature under that id).
    InvalidSignature,
}

impl CardRefuse {
    /// The code.
    pub fn code(self) -> &'static str {
        match self {
            CardRefuse::InvalidCard => "invalid_card",
            CardRefuse::TooLarge => "card_too_large",
            CardRefuse::KidMismatch => "kid_mismatch",
            CardRefuse::Unsigned => "unsigned",
            CardRefuse::UnknownKey => "unknown_key",
            CardRefuse::InvalidSignature => "invalid_signature",
        }
    }
}

/// The JCS form of `card` without `signatures`: the detached JWS payload.
fn card_jcs(card: &Map<String, Value>) -> Result<String, CardRefuse> {
    let mut out = String::with_capacity(1024);
    write_jcs_object(
        card.iter().filter(|(k, _)| k.as_str() != "signatures"),
        &mut out,
    );
    if out.len() > MAX_CARD_BYTES {
        return Err(CardRefuse::TooLarge);
    }
    Ok(out)
}

/// The card with `signatures` replaced by one signature of `key`, whose id must be `kid` (A2A §8.4, AG16).
pub fn card_sign(key: &SigningKey, kid: &str, card: &Value) -> Result<Value, CardRefuse> {
    if kid != key.kid() {
        return Err(CardRefuse::KidMismatch);
    }
    let m = card.as_object().ok_or(CardRefuse::InvalidCard)?;
    let body = card_jcs(m)?;
    let (protected, sig) =
        jws_sign(key, Kind::A2aCard, body.as_bytes()).ok_or(CardRefuse::KidMismatch)?;
    let mut out = m.clone();
    let mut s = Map::new();
    s.insert("protected".into(), Value::String(protected));
    s.insert("signature".into(), Value::String(sig));
    out.insert("signatures".into(), Value::Array(vec![Value::Object(s)]));
    Ok(Value::Object(out))
}

/// Verify a card's signatures against `keys`: the key id of the signature that holds. Every signature in this crate's
/// form ([`runtime_sign::jws_protected`] of [`Kind::A2aCard`]) that names a held key must hold, and at least one must
/// name one; signatures in any other form (another issuer's, another `alg`) are not read.
pub fn card_verify(card: &Value, keys: &[VerifyKey]) -> Result<String, CardRefuse> {
    let m = card.as_object().ok_or(CardRefuse::InvalidCard)?;
    let sigs = match m.get("signatures") {
        None => return Err(CardRefuse::Unsigned),
        Some(Value::Array(a)) => a,
        Some(_) => return Err(CardRefuse::InvalidCard),
    };
    if sigs.len() > MAX_SIGNATURES {
        return Err(CardRefuse::TooLarge);
    }
    let mut entries = Vec::with_capacity(sigs.len());
    for s in sigs {
        let e = s.as_object().ok_or(CardRefuse::InvalidCard)?;
        if e.keys()
            .any(|k| !matches!(k.as_str(), "protected" | "signature" | "header"))
            || e.get("header").is_some_and(|h| !h.is_object())
        {
            return Err(CardRefuse::InvalidCard);
        }
        let (Some(Value::String(p)), Some(Value::String(sig))) =
            (e.get("protected"), e.get("signature"))
        else {
            return Err(CardRefuse::InvalidCard);
        };
        entries.push((p.as_str(), sig.as_str()));
    }
    // The payload is computed once, and only when some signature is in this crate's form.
    let ours: Vec<(&str, &str)> = entries
        .into_iter()
        .filter(|(p, _)| runtime_sign::jws_kid(p, Kind::A2aCard).is_ok())
        .collect();
    if ours.is_empty() {
        return Err(CardRefuse::Unsigned);
    }
    let payload = URL_SAFE_NO_PAD.encode(card_jcs(m)?.as_bytes());
    let mut good: Option<String> = None;
    for (p, sig) in ours {
        match jws_verify(p, &payload, sig, Kind::A2aCard, keys) {
            Ok(kid) => {
                good.get_or_insert(kid);
            }
            Err(JwsRefuse::UnknownKey) => {}
            Err(_) => return Err(CardRefuse::InvalidSignature),
        }
    }
    good.ok_or(CardRefuse::UnknownKey)
}

/// The public JWK of `key` (RFC 8037): `{"alg":"EdDSA","crv":"Ed25519","kid","kty":"OKP","use":"sig","x"}`, for the
/// install's `cc-a2a-jwks.json`.
pub fn jwk(key: &SigningKey) -> Value {
    let mut m = Map::new();
    m.insert("alg".into(), "EdDSA".into());
    m.insert("crv".into(), "Ed25519".into());
    m.insert("kid".into(), key.kid().into());
    m.insert("kty".into(), "OKP".into());
    m.insert("use".into(), "sig".into());
    m.insert("x".into(), URL_SAFE_NO_PAD.encode(key.public()).into());
    Value::Object(m)
}

// ---- RFC 8785 (JCS) -----------------------------------------------------------------------------------------------

/// RFC 8785 canonical JSON text of `v`: members sorted by the UTF-16 code units of their names, no whitespace, strings
/// escaped as ECMAScript `JSON.stringify` does, numbers as ECMAScript writes a double. The same rule as the A2A
/// crate's card digest (`cc_a2a::json::jcs`).
pub fn jcs(v: &Value) -> String {
    let mut out = String::with_capacity(256);
    write_jcs(v, &mut out);
    out
}

fn write_jcs(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => write_number(n.as_f64().unwrap_or(0.0), out),
        Value::String(s) => write_string(s, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_jcs(x, out);
            }
            out.push(']');
        }
        Value::Object(o) => write_jcs_object(o.iter(), out),
    }
}

fn write_jcs_object<'a>(members: impl Iterator<Item = (&'a String, &'a Value)>, out: &mut String) {
    let mut members: Vec<(&String, &Value)> = members.collect();
    members.sort_by(|a, b| a.0.encode_utf16().cmp(b.0.encode_utf16()));
    out.push('{');
    for (i, (k, x)) in members.into_iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        write_string(k, out);
        out.push(':');
        write_jcs(x, out);
    }
    out.push('}');
}

fn write_string(s: &str, out: &mut String) {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{8}' => out.push_str("\\b"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\u{c}' => out.push_str("\\f"),
            '\r' => out.push_str("\\r"),
            c if (c as u32) < 0x20 => {
                let b = c as u32 as usize;
                out.push_str("\\u00");
                out.push(char::from(HEX[b >> 4]));
                out.push(char::from(HEX[b & 15]));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// A finite double as ECMAScript's Number::toString writes it (ECMA-262 §6.1.6.1.20).
fn write_number(f: f64, out: &mut String) {
    if f == 0.0 || !f.is_finite() {
        out.push('0');
        return;
    }
    if f < 0.0 {
        out.push('-');
    }
    let sci = format!("{:e}", f.abs());
    let (mantissa, exp) = sci.split_once('e').unwrap_or((sci.as_str(), "0"));
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    let e: i32 = exp.parse().unwrap_or(0);
    let k = digits.len() as i32;
    let n = e + 1;
    let at = |i: i32| digits.get(..i.max(0) as usize).unwrap_or("");
    let from = |i: i32| digits.get(i.max(0) as usize..).unwrap_or("");
    if k <= n && n <= 21 {
        out.push_str(&digits);
        out.extend(std::iter::repeat_n('0', (n - k) as usize));
    } else if 0 < n && n <= 21 {
        out.push_str(at(n));
        out.push('.');
        out.push_str(from(n));
    } else if -6 < n && n <= 0 {
        out.push_str("0.");
        out.extend(std::iter::repeat_n('0', (-n) as usize));
        out.push_str(&digits);
    } else {
        out.push_str(at(1));
        if k > 1 {
            out.push('.');
            out.push_str(from(1));
        }
        out.push('e');
        out.push(if n >= 1 { '+' } else { '-' });
        out.push_str(&(n - 1).abs().to_string());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn seed() -> [u8; 32] {
        [3u8; 32]
    }

    fn keys() -> (SigningKey, PairwiseKey, VerifyKey) {
        let k = SigningKey::from_seed(&seed()).unwrap();
        let v = VerifyKey::from_public(*k.public());
        (k, PairwiseKey::from_seed(&seed()).unwrap(), v)
    }

    #[test]
    fn tickets_have_their_shape_and_hash() {
        let (t, h) = ticket_new().unwrap();
        assert!(ticket_shape(&t) && t.len() == TICKET_LEN, "{t}");
        assert_eq!(ticket_hash(&t).as_deref(), Some(h.as_str()));
        assert_eq!(h.len(), 64);
        assert_ne!(ticket_new().unwrap().0, t);
        assert!(!ticket_shape("cca2a_") && !ticket_shape(&format!("{t}A")));
        assert!(!ticket_shape(&t.replace("cca2a_", "ccb2a_")));
    }

    #[test]
    fn pairwise_ids_are_per_agent_and_keyed() {
        let (_, pk, _) = keys();
        let a = pairwise(&pk, "a2a_1", "usr_alice").unwrap();
        assert!(a.starts_with("ccp_") && a.len() == 30, "{a}");
        assert_ne!(a, pairwise(&pk, "a2a_2", "usr_alice").unwrap());
        assert_eq!(a, pairwise(&pk, "a2a_1", "usr_alice").unwrap());
        let other = PairwiseKey::from_seed(&[4u8; 32]).unwrap();
        assert_ne!(a, pairwise(&other, "a2a_1", "usr_alice").unwrap());
        // The length prefix: moving a byte from the agent to the principal changes the id.
        assert_ne!(
            pairwise(&pk, "ab", "c").unwrap(),
            pairwise(&pk, "a", "bc").unwrap()
        );
        assert_eq!(pairwise(&pk, "", "x"), None);
    }

    fn claims<'a>(chain: &'a [String]) -> AssertionIn<'a> {
        AssertionIn {
            iss: "https://cc.example/a2a",
            agent: "a2a_b",
            task: "a2at_x",
            chain,
            subject: Subject::Pairwise,
            iat: 100,
            ttl_s: 60,
            jti: "j1",
        }
    }

    #[test]
    fn an_assertion_round_trips_with_its_chain_in_order() {
        let (k, pk, v) = keys();
        let chain: Vec<String> = ["usr_a", "asset_x", "asset_y"].map(String::from).to_vec();
        let a = assertion(&k, &pk, &claims(&chain)).unwrap();
        let e = ExpectAssertion {
            iss: "https://cc.example/a2a",
            aud: "a2a_b",
            now: 110,
        };
        let got = verify_assertion(&a.jws, std::slice::from_ref(&v), &e).unwrap();
        let named: Vec<String> = chain
            .iter()
            .map(|c| pairwise(&pk, "a2a_b", c).unwrap())
            .collect();
        assert_eq!(got.chain, named);
        assert_eq!(got.ttl_s, 50);
        assert_eq!(got.claims["act"]["sub"], json!(named[2]));
        assert_eq!(got.claims["act"]["act"]["sub"], json!(named[1]));
        let mut c = claims(&chain);
        c.subject = Subject::PrincipalId;
        let a = assertion(&k, &pk, &c).unwrap();
        assert_eq!(verify_assertion(&a.jws, &[v], &e).unwrap().chain, chain);
    }

    #[test]
    fn bad_claims_are_not_signed() {
        let (k, pk, _) = keys();
        let long: Vec<String> = (0..9).map(|i| format!("p{i}")).collect();
        let dup: Vec<String> = vec!["a".into(), "a".into()];
        for chain in [vec![], long, dup] {
            assert!(assertion(&k, &pk, &claims(&chain)).is_err());
        }
        let chain = vec!["a".to_string()];
        let mut c = claims(&chain);
        c.ttl_s = 61;
        assert!(assertion(&k, &pk, &c).is_err());
        c.ttl_s = 0;
        assert!(assertion(&k, &pk, &c).is_err());
    }

    #[test]
    fn odd_assertions_never_panic() {
        let (_, _, v) = keys();
        let e = ExpectAssertion {
            iss: "i",
            aud: "a",
            now: 0,
        };
        for t in [
            "",
            ".",
            "..",
            "...",
            "a.b.c",
            "é.é.é",
            &"a".repeat(MAX_ASSERTION_BYTES + 1),
        ] {
            assert!(verify_assertion(t, std::slice::from_ref(&v), &e).is_err());
        }
    }

    #[test]
    fn a_card_signature_holds_until_the_card_changes() {
        let (k, _, v) = keys();
        let card = json!({"name": "B", "skills": [{"id": "s"}], "signatures": [{"protected": "x", "signature": "y"}]});
        let signed = card_sign(&k, k.kid(), &card).unwrap();
        assert_eq!(signed["signatures"].as_array().unwrap().len(), 1);
        assert_eq!(
            card_verify(&signed, std::slice::from_ref(&v)).as_deref(),
            Ok(k.kid())
        );
        let mut t = signed.clone();
        t["name"] = json!("C");
        assert_eq!(
            card_verify(&t, std::slice::from_ref(&v)),
            Err(CardRefuse::InvalidSignature)
        );
        assert_eq!(
            card_verify(&card, std::slice::from_ref(&v)),
            Err(CardRefuse::Unsigned)
        );
        assert_eq!(card_verify(&signed, &[]), Err(CardRefuse::UnknownKey));
        assert_eq!(
            card_sign(&k, "rk_0000000000000000", &card),
            Err(CardRefuse::KidMismatch)
        );
    }

    #[test]
    fn jcs_numbers_are_ecmascript() {
        for (v, want) in [
            (json!(1.0), "1"),
            (json!(1e21), "1e+21"),
            (json!(1e-7), "1e-7"),
            (json!(0.000001), "0.000001"),
            (json!(-12.5), "-12.5"),
            (json!(123456789012345680000.0), "123456789012345680000"),
        ] {
            assert_eq!(jcs(&v), want);
        }
        assert_eq!(
            jcs(&json!({"b": 1, "a": [true, null], "\u{e9}": "\u{1}"})),
            "{\"a\":[true,null],\"b\":1,\"\u{e9}\":\"\\u0001\"}"
        );
    }
}
