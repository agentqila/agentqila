//! LLM gateway decisions (contract 3, C3 R3 gateways: Portkey and LiteLLM in both directions). No I/O.
//!
//! - **Outbound** ([`outbound`]): CC in front of a gateway. Which client headers go to the gateway, which credentials
//!   CC injects, the correlation id merged into the gateway's metadata header, and the hop marker. `X-CC-*` never
//!   leaves; a `ccwt_` value in a forwarded header refuses `invalid_credential`; any `x-portkey-*` / `x-litellm-*`
//!   outside the kind's allow-list is dropped and listed (decisions G4–G7).
//! - **Reply** ([`reply_headers`]): in `managed` mode only the gateway's id / cache headers reach the client (G8).
//! - **Inbound** ([`inbound`]): CC behind a gateway. Mode, source CIDR, forwarded identity (a user token or an HMAC
//!   assertion), replay and membership decide the chain `[person, gateway SP]` or a fixed refusal (G9–G13).
//! - **Assertions** ([`assert_sign`], [`assert_verify`]): `v1.<b64url(json{gw,sub,ws,iat,nonce})>.<b64url(HMAC-SHA256)>`
//!   (G11). **Hop markers** ([`hop_sign`], [`hop_verify`]): `v1.<request_id>.<iat>.<b64url(HMAC-SHA256)>` (G15).
//!
//! Every MAC is HMAC-SHA256 (ring), compared in constant time (`subtle`). Keys are at least [`MIN_SECRET_BYTES`].
//! Nothing here panics on any input, and refusals are fixed codes that never echo input.
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use base64::Engine;
use ring::hmac;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use std::collections::BTreeMap;
use std::net::IpAddr;
use subtle::ConstantTimeEq;

/// The least length of an assertion secret or a hop key, in bytes.
pub const MIN_SECRET_BYTES: usize = 32;
/// The largest assertion or hop marker read, in bytes; anything longer is [`Rejected::TooLarge`].
pub const MAX_MARK_BYTES: usize = 1024;
/// How far `iat` of an assertion or a hop marker may be from `now`, in seconds (either way).
pub const WINDOW_SECONDS: u64 = 60;
/// The largest merged correlation metadata header, in bytes; a larger merge forwards the client's value unchanged.
pub const MAX_METADATA_BYTES: usize = 2048;
/// The length of an assertion nonce, in bytes.
pub const NONCE_BYTES: usize = 16;

const MAX_HEADERS: usize = 512;
const MAX_HEADER_NAME: usize = 256;
const MAX_HEADER_VALUE: usize = 16 * 1024;
const MAX_ID: usize = 128;
const MAX_INJECTED: usize = 4096;
const MAX_CIDRS: usize = 256;
const TOKEN_MARK: &[u8] = b"ccwt_";
/// A delegation ticket's prefix (C3 R4 AG8): a ticket goes no further than CC, like a token.
const TICKET_MARK: &[u8] = b"cca2a_";

/// A header as it travels: `(name, value)`, the name in the case the client sent.
pub type Header = (String, String);

/// The gateway product.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// A LiteLLM proxy.
    Litellm,
    /// Portkey (hosted or self-hosted).
    Portkey,
}

/// Whose gateway credential an outbound request carries (G4).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// CC removes every client gateway credential and injects the gateway key from a secret reference.
    Managed,
    /// The client's own gateway credential passes; its CC token travels in `X-CC-Token`.
    Client,
}

/// The client API family of the request. Validated so an unknown family fails closed; the v3 header rules are the
/// same for both families.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Family {
    /// Anthropic Messages.
    Anthropic,
    /// OpenAI Chat Completions / Responses.
    Openai,
}

/// How an inbound gateway proves the person behind a call (G10).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum InboundMode {
    /// The gateway service principal only: chain `[gateway SP]`.
    GatewayOnly,
    /// The person's own CC token in `X-CC-User-Token`.
    UserToken,
    /// An `X-CC-Assertion` signed by CC's LiteLLM hook (LiteLLM only).
    Asserted,
}

/// A decided refusal: the fixed code and the HTTP status the host answers with. `reason` (only for
/// `invalid_assertion`) is for the host's per-reason count, never for the response body (G13).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refusal {
    /// The refusal code (`invalid_credential`, `gateway_not_inbound`, ...).
    pub code: String,
    /// The HTTP status.
    pub status: u16,
    /// Why an assertion was refused (a [`Rejected`] code, `replayed`, `unknown_subject` or `subject_mismatch`).
    pub reason: Option<&'static str>,
}

impl Refusal {
    fn new(code: &str, status: u16) -> Self {
        Refusal {
            code: code.to_string(),
            status,
            reason: None,
        }
    }
}

/// Why a call produced no decision or a refusal.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Fail {
    /// The request facts are malformed or inconsistent (`invalid_request`; a host bug, refused).
    Invalid,
    /// A secret or key that is not base64 or shorter than [`MIN_SECRET_BYTES`] (`weak_secret`).
    WeakSecret,
    /// The decision: refuse.
    Refuse(Refusal),
}

impl Fail {
    /// The error code of [`Fail::Invalid`] and [`Fail::WeakSecret`] (a refusal has its own code).
    pub fn code(&self) -> &str {
        match self {
            Fail::Invalid => "invalid_request",
            Fail::WeakSecret => "weak_secret",
            Fail::Refuse(r) => &r.code,
        }
    }
}

fn refuse<T>(code: &str, status: u16) -> Result<T, Fail> {
    Err(Fail::Refuse(Refusal::new(code, status)))
}

// --- validation helpers ---------------------------------------------------------------------------------------------

fn is_tchar(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)
}

fn valid_header(h: &Header) -> bool {
    let (n, v) = (h.0.as_bytes(), h.1.as_bytes());
    !n.is_empty()
        && n.len() <= MAX_HEADER_NAME
        && n.iter().all(|&b| is_tchar(b))
        && v.len() <= MAX_HEADER_VALUE
        && !v.iter().any(|&b| b == b'\r' || b == b'\n' || b == 0)
}

fn valid_headers(headers: &[Header]) -> bool {
    headers.len() <= MAX_HEADERS && headers.iter().all(valid_header)
}

/// 1..=128 of `[A-Za-z0-9_-]` (a request id; also safe inside a hop marker).
fn valid_request_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= MAX_ID
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// Visible ASCII only (no space, no control), 1..=max bytes.
fn visible(s: &str, max: usize) -> bool {
    !s.is_empty() && s.len() <= max && s.bytes().all(|b| (0x21..=0x7e).contains(&b))
}

/// A literal `ccwt_` or `cca2a_` (ASCII case-insensitive). Documented limit: a percent-, base64- or JSON-escaped copy of a token
/// is not detected (conformance case `outbound-encoded-own-token-not-detected`). Only the token's holder can encode
/// it, so forwarding it is the holder's own disclosure, never a CC leak; the check exists to catch accidental
/// placement of a raw token.
fn has_token_mark(v: &str) -> bool {
    [TOKEN_MARK, TICKET_MARK].iter().any(|m| {
        v.as_bytes()
            .windows(m.len())
            .any(|w| w.eq_ignore_ascii_case(m))
    })
}

fn valid_id(s: &str) -> bool {
    !s.is_empty() && s.len() <= MAX_ID
}

// --- secrets and MACs -----------------------------------------------------------------------------------------------

/// An HMAC key of at least [`MIN_SECRET_BYTES`].
pub struct Secret(hmac::Key);

impl Secret {
    /// The key from standard base64 (padded); `None` when it is not base64 or shorter than [`MIN_SECRET_BYTES`].
    pub fn from_b64(b64: &str) -> Option<Secret> {
        let raw = STANDARD.decode(b64).ok()?;
        Secret::from_bytes(&raw)
    }

    /// The key from raw bytes; `None` when shorter than [`MIN_SECRET_BYTES`].
    pub fn from_bytes(raw: &[u8]) -> Option<Secret> {
        (raw.len() >= MIN_SECRET_BYTES).then(|| Secret(hmac::Key::new(hmac::HMAC_SHA256, raw)))
    }

    fn tag(&self, msg: &[u8]) -> [u8; 32] {
        let mut out = [0u8; 32];
        out.copy_from_slice(hmac::sign(&self.0, msg).as_ref());
        out
    }

    fn check(&self, msg: &[u8], tag: &[u8]) -> bool {
        bool::from(self.tag(msg).as_slice().ct_eq(tag))
    }
}

/// Why an assertion or a hop marker is not valid.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Rejected {
    /// Longer than [`MAX_MARK_BYTES`] (not read).
    TooLarge,
    /// Not the format: wrong version, part count, base64, signature length, JSON, field or non-canonical encoding.
    Malformed,
    /// The MAC does not verify under the key.
    BadSignature,
    /// `iat` more than [`WINDOW_SECONDS`] from `now`.
    Expired,
    /// An assertion for another gateway.
    WrongGateway,
    /// An assertion for another workspace than the expected one.
    WrongWorkspace,
}

impl Rejected {
    /// The reason code.
    pub fn code(self) -> &'static str {
        match self {
            Rejected::TooLarge => "too_large",
            Rejected::Malformed => "malformed",
            Rejected::BadSignature => "bad_signature",
            Rejected::Expired => "expired",
            Rejected::WrongGateway => "wrong_gateway",
            Rejected::WrongWorkspace => "wrong_workspace",
        }
    }
}

/// The claims of a gateway assertion, serialised in this field order (the canonical form that is signed).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AssertionClaims {
    /// The gateway id (`gw_…`) whose key presents the assertion.
    pub gw: String,
    /// The CC principal id of the person.
    pub sub: String,
    /// The workspace the call acts in.
    pub ws: String,
    /// Issued at, unix seconds.
    pub iat: i64,
    /// 16 random bytes, base64url without padding; single use per replica.
    pub nonce: String,
}

fn valid_nonce(n: &str) -> bool {
    n.len() == 22
        && URL_SAFE_NO_PAD
            .decode(n)
            .is_ok_and(|b| b.len() == NONCE_BYTES)
}

impl AssertionClaims {
    fn valid(&self) -> bool {
        valid_id(&self.gw) && valid_id(&self.sub) && valid_id(&self.ws) && valid_nonce(&self.nonce)
    }
}

/// A fresh nonce (16 random bytes, base64url); `None` if the system RNG fails.
pub fn new_nonce() -> Option<String> {
    use ring::rand::{SecureRandom, SystemRandom};
    let mut b = [0u8; NONCE_BYTES];
    SystemRandom::new().fill(&mut b).ok()?;
    Some(URL_SAFE_NO_PAD.encode(b))
}

/// Sign an assertion. [`Fail::Invalid`] when a claim is empty, longer than 128 bytes, the nonce is not 16 bytes of
/// base64url, or the result would exceed [`MAX_MARK_BYTES`].
pub fn assert_sign(secret: &Secret, claims: &AssertionClaims) -> Result<String, Fail> {
    if !claims.valid() {
        return Err(Fail::Invalid);
    }
    let json = serde_json::to_vec(claims).map_err(|_| Fail::Invalid)?;
    let head = format!("v1.{}", URL_SAFE_NO_PAD.encode(json));
    let out = format!(
        "{head}.{}",
        URL_SAFE_NO_PAD.encode(secret.tag(head.as_bytes()))
    );
    if out.len() > MAX_MARK_BYTES {
        return Err(Fail::Invalid);
    }
    Ok(out)
}

/// Verify an assertion for gateway `gw` (and, when given, workspace `ws`) at `now`. Order: size, format, MAC
/// (constant time), canonical JSON, gateway, workspace, then the ±60 s window.
pub fn assert_verify(
    assertion: &str,
    secret: &Secret,
    gw: &str,
    ws: Option<&str>,
    now: i64,
) -> Result<AssertionClaims, Rejected> {
    if assertion.len() > MAX_MARK_BYTES {
        return Err(Rejected::TooLarge);
    }
    let mut parts = assertion.split('.');
    let (Some("v1"), Some(p), Some(s), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(Rejected::Malformed);
    };
    let payload = URL_SAFE_NO_PAD.decode(p).map_err(|_| Rejected::Malformed)?;
    let sig = URL_SAFE_NO_PAD.decode(s).map_err(|_| Rejected::Malformed)?;
    if sig.len() != 32 {
        return Err(Rejected::Malformed);
    }
    let head_len = 3 + p.len();
    if !secret.check(&assertion.as_bytes()[..head_len], &sig) {
        return Err(Rejected::BadSignature);
    }
    let claims: AssertionClaims =
        serde_json::from_slice(&payload).map_err(|_| Rejected::Malformed)?;
    if !claims.valid() || serde_json::to_vec(&claims).ok().as_deref() != Some(payload.as_slice()) {
        return Err(Rejected::Malformed);
    }
    if claims.gw != gw {
        return Err(Rejected::WrongGateway);
    }
    if ws.is_some_and(|ws| ws != claims.ws) {
        return Err(Rejected::WrongWorkspace);
    }
    if now.abs_diff(claims.iat) > WINDOW_SECONDS {
        return Err(Rejected::Expired);
    }
    Ok(claims)
}

/// Sign a hop marker for `request_id` (1..=128 of `[A-Za-z0-9_-]`) at `iat` (≥ 0); [`Fail::Invalid`] otherwise.
pub fn hop_sign(key: &Secret, request_id: &str, iat: i64) -> Result<String, Fail> {
    if !valid_request_id(request_id) || iat < 0 {
        return Err(Fail::Invalid);
    }
    let head = format!("v1.{request_id}.{iat}");
    Ok(format!(
        "{head}.{}",
        URL_SAFE_NO_PAD.encode(key.tag(head.as_bytes()))
    ))
}

fn parse_iat(s: &str) -> Option<i64> {
    let ok = !s.is_empty()
        && s.len() <= 19
        && s.bytes().all(|b| b.is_ascii_digit())
        && (s == "0" || !s.starts_with('0'));
    ok.then(|| s.parse().ok()).flatten()
}

/// Verify a hop marker at `now`: the outer request id and `iat` when valid (the inner proxy then does not charge).
/// An absent, forged or stale marker is the caller's cue to charge (over-count, never under-count).
pub fn hop_verify(key: &Secret, hop: &str, now: i64) -> Result<(String, i64), Rejected> {
    if hop.len() > MAX_MARK_BYTES {
        return Err(Rejected::TooLarge);
    }
    let parts: Vec<&str> = hop.split('.').collect();
    let [v, rid, iat, sig] = parts.as_slice() else {
        return Err(Rejected::Malformed);
    };
    if *v != "v1" || !valid_request_id(rid) {
        return Err(Rejected::Malformed);
    }
    let iat_n = parse_iat(iat).ok_or(Rejected::Malformed)?;
    let sig = URL_SAFE_NO_PAD
        .decode(sig)
        .map_err(|_| Rejected::Malformed)?;
    if sig.len() != 32 {
        return Err(Rejected::Malformed);
    }
    let head = format!("v1.{rid}.{iat}");
    if !key.check(head.as_bytes(), &sig) {
        return Err(Rejected::BadSignature);
    }
    if now.abs_diff(iat_n) > WINDOW_SECONDS {
        return Err(Rejected::Expired);
    }
    Ok(((*rid).to_string(), iat_n))
}

// --- outbound -------------------------------------------------------------------------------------------------------

/// The credentials CC injects in `managed` mode (values resolved by the host from secret references).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Injected {
    /// The gateway key (LiteLLM: sent as `Authorization: Bearer`; Portkey: `x-portkey-api-key`).
    pub key: String,
    /// Portkey only: the virtual key (`x-portkey-virtual-key`).
    #[serde(default)]
    pub virtual_key: Option<String>,
    /// Portkey only: a config id (`x-portkey-config`), replacing the client's.
    #[serde(default)]
    pub config_id: Option<String>,
    /// Portkey only: the config ids a client may name in `x-portkey-config` (absent: any config id slug). Without an
    /// injected `config_id` a managed client's config must be one config id slug ([`config_slug`]), never inline
    /// JSON (an inline config names its own provider keys and hosts, around the managed key).
    #[serde(default)]
    pub allowed_config_ids: Option<Vec<String>>,
}

/// The most config ids an `allowed_config_ids` list holds.
pub const MAX_ALLOWED_CONFIGS: usize = 256;

/// A Portkey config id: 1-128 of `A-Z a-z 0-9 _ . : -` (what a registration's `portkey_config_id` takes). Inline
/// JSON is never one.
pub fn config_slug(v: &str) -> bool {
    (1..=128).contains(&v.len())
        && v.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(&b))
}

/// The facts of one outbound request.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OutboundRequest {
    /// The gateway product.
    pub kind: Kind,
    /// Whose gateway credential is used.
    pub mode: Mode,
    /// The client API family.
    pub family: Family,
    /// The client's headers, in order (the host has already removed hop-by-hop headers).
    pub headers: Vec<Header>,
    /// `managed` mode: the credentials to inject (absent / null: none resolvable). Must be absent in `client` mode.
    #[serde(default)]
    pub injected: Option<Injected>,
    /// CC's request id, merged as `cc_request_id` into the gateway's metadata header.
    pub request_id: String,
    /// A hop marker from [`hop_sign`] to send as `X-CC-Hop` (only when CC is also behind this gateway).
    #[serde(default)]
    pub hop: Option<String>,
}

/// The headers to send to the gateway.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OutboundPlan {
    /// Every header to send, in order: the kept client headers, then an added metadata header, the injected
    /// credentials and the hop marker.
    pub headers: Vec<Header>,
    /// The lowercased names of client headers dropped by the allow-list (sorted, distinct); `X-CC-*` and replaced
    /// credentials are not listed.
    pub dropped: Vec<String>,
    /// Whether `cc_request_id` reached the gateway's metadata header.
    pub merged_metadata: bool,
}

const PORTKEY_ALLOWED: [&str; 8] = [
    "x-portkey-config",
    "x-portkey-provider",
    "x-portkey-trace-id",
    "x-portkey-metadata",
    "x-portkey-cache-force-refresh",
    "x-portkey-cache-namespace",
    "x-portkey-retry-count",
    "x-portkey-forward-headers",
];
const LITELLM_ALLOWED: [&str; 5] = [
    "x-litellm-tags",
    "x-litellm-timeout",
    "x-litellm-num-retries",
    "x-litellm-spend-logs-metadata",
    "x-litellm-enable-message-redaction",
];
/// Every header LiteLLM authenticates a caller from (LiteLLM `SpecialHeaders.litellm_credential_header_names`,
/// litellm/types/proxy/auth/special_headers.py: `Authorization`, `x-api-key`, `x-litellm-api-key`, `API-Key` (Azure),
/// `x-goog-api-key` (Google AI Studio), `Ocp-Apim-Subscription-Key` (Azure APIM)), lowercased. A deployment-specific
/// `litellm_key_header_name` is not known here: the host adds it to the client's headers it strips.
pub const LITELLM_CREDENTIAL_HEADERS: [&str; 6] = [
    "authorization",
    "x-api-key",
    "x-litellm-api-key",
    "api-key",
    "x-goog-api-key",
    "ocp-apim-subscription-key",
];
/// Portkey's credential headers.
pub const PORTKEY_CREDENTIAL_HEADERS: [&str; 2] = ["x-portkey-api-key", "x-portkey-virtual-key"];

/// In `managed` mode every client credential header either gateway authenticates from is removed (both kinds: a
/// credential for the other product is never the client's business to forward through a managed key).
fn managed_replaced(name: &str) -> bool {
    LITELLM_CREDENTIAL_HEADERS.contains(&name) || PORTKEY_CREDENTIAL_HEADERS.contains(&name)
}

fn metadata_header(kind: Kind) -> &'static str {
    match kind {
        Kind::Litellm => "x-litellm-spend-logs-metadata",
        Kind::Portkey => "x-portkey-metadata",
    }
}

enum Disp {
    Keep,
    Strip,
    Drop,
}

fn outbound_disp(kind: Kind, mode: Mode, name: &str, replaced_config: bool) -> Disp {
    if name.starts_with("x-cc-") {
        return Disp::Strip;
    }
    match mode {
        Mode::Managed => {
            if managed_replaced(name) || (replaced_config && name == "x-portkey-config") {
                return Disp::Strip;
            }
        }
        // Client mode: the client's own credentials pass (a CC token among them was already refused). LiteLLM: every
        // header it authenticates from (x-api-key carries the key on Anthropic-family /v1/messages). Portkey: its
        // api / virtual key, and Authorization / x-api-key, which carry the provider key in provider-slug mode.
        Mode::Client => {
            let own = match kind {
                Kind::Litellm => LITELLM_CREDENTIAL_HEADERS.contains(&name),
                Kind::Portkey => {
                    PORTKEY_CREDENTIAL_HEADERS.contains(&name)
                        || name == "authorization"
                        || name == "x-api-key"
                }
            };
            if own {
                return Disp::Keep;
            }
        }
    }
    if name.starts_with("x-portkey-") {
        let ok = kind == Kind::Portkey
            && (PORTKEY_ALLOWED.contains(&name)
                || (mode == Mode::Client && name == "x-portkey-custom-host")
                || name
                    .strip_prefix("x-portkey-span-")
                    .is_some_and(|r| !r.is_empty()));
        return if ok { Disp::Keep } else { Disp::Drop };
    }
    if name.starts_with("x-litellm-") {
        let ok = kind == Kind::Litellm && LITELLM_ALLOWED.contains(&name);
        return if ok { Disp::Keep } else { Disp::Drop };
    }
    Disp::Keep
}

/// The client's JSON-object metadata with `cc_request_id` set (only that key changes; every other value keeps its
/// bytes), or `None` when the value is not a JSON object or the result exceeds [`MAX_METADATA_BYTES`].
fn merge_metadata(value: &str, request_id: &str) -> Option<String> {
    let mut map: BTreeMap<String, Box<RawValue>> = serde_json::from_str(value).ok()?;
    let id = RawValue::from_string(serde_json::to_string(request_id).ok()?).ok()?;
    map.insert("cc_request_id".into(), id);
    let out = serde_json::to_string(&map).ok()?;
    (out.len() <= MAX_METADATA_BYTES).then_some(out)
}

fn valid_injected(kind: Kind, inj: &Injected) -> bool {
    let opt_ok = |o: &Option<String>| {
        o.as_deref()
            .is_none_or(|v| visible(v, MAX_INJECTED) && !has_token_mark(v))
    };
    (kind == Kind::Portkey
        || (inj.virtual_key.is_none() && inj.config_id.is_none() && inj.allowed_config_ids.is_none()))
        && inj.allowed_config_ids.as_ref().is_none_or(|a| {
            a.len() <= MAX_ALLOWED_CONFIGS && a.iter().all(|c| config_slug(c))
        })
        && opt_ok(&inj.virtual_key)
        && opt_ok(&inj.config_id)
        && (inj.key.is_empty() || (visible(&inj.key, MAX_INJECTED) && !has_token_mark(&inj.key)))
}

/// Decide the headers of one outbound request (G4–G7, G15). Order: request facts (`invalid_request`), a `ccwt_`
/// name or value in any header that would be forwarded (`invalid_credential`, 401; the CC token may sit only in `X-CC-*` and,
/// in `managed` mode, in `Authorization` / `x-api-key`, which are replaced), then a missing managed key
/// (`gateway_key_missing`, 503), then, managed Portkey without an injected config id, a client `x-portkey-config` that
/// is not one config id slug or not in `allowed_config_ids` (`gateway_config_not_allowed`, 400).
pub fn outbound(r: OutboundRequest) -> Result<OutboundPlan, Fail> {
    if !valid_request_id(&r.request_id) || !valid_headers(&r.headers) {
        return Err(Fail::Invalid);
    }
    if r.hop
        .as_deref()
        .is_some_and(|h| !h.starts_with("v1.") || !visible(h, MAX_MARK_BYTES))
    {
        return Err(Fail::Invalid);
    }
    match (r.mode, &r.injected) {
        (Mode::Client, Some(_)) => return Err(Fail::Invalid),
        (Mode::Managed, Some(inj)) if !valid_injected(r.kind, inj) => return Err(Fail::Invalid),
        _ => {}
    }
    for (name, value) in &r.headers {
        let exempt = starts_with_ci(name, "x-cc-")
            || (r.mode == Mode::Managed
                && (name.eq_ignore_ascii_case("authorization")
                    || name.eq_ignore_ascii_case("x-api-key")));
        if !exempt && (has_token_mark(name) || has_token_mark(value)) {
            return refuse("invalid_credential", 401);
        }
    }
    let injected = match (r.mode, r.injected) {
        (Mode::Managed, Some(inj)) if !inj.key.is_empty() => Some(inj),
        (Mode::Managed, _) => return refuse("gateway_key_missing", 503),
        (Mode::Client, _) => None,
    };
    let replaced_config = injected.as_ref().is_some_and(|i| i.config_id.is_some());
    if r.kind == Kind::Portkey && r.mode == Mode::Managed && !replaced_config {
        // The client's config passes only as one config id slug (and, with a list, a listed one): an inline JSON
        // config would route around the managed key (its own provider keys, custom hosts).
        let allowed = injected.as_ref().and_then(|i| i.allowed_config_ids.as_ref());
        let mut configs = r.headers.iter().filter(|h| h.0.eq_ignore_ascii_case("x-portkey-config"));
        if let Some(c) = configs.next() {
            let ok = configs.next().is_none()
                && config_slug(&c.1)
                && allowed.is_none_or(|a| a.contains(&c.1));
            if !ok {
                return refuse("gateway_config_not_allowed", 400);
            }
        }
    }
    let meta = metadata_header(r.kind);
    let mut headers = Vec::with_capacity(r.headers.len() + 4);
    let mut dropped = Vec::new();
    let mut meta_at = Vec::with_capacity(1);
    let mut lower = String::with_capacity(64);
    for h in r.headers {
        lower.clear();
        lower.extend(h.0.chars().map(|c| c.to_ascii_lowercase()));
        match outbound_disp(r.kind, r.mode, &lower, replaced_config) {
            Disp::Keep => {
                if lower == meta {
                    meta_at.push(headers.len());
                }
                headers.push(h);
            }
            Disp::Strip => {}
            Disp::Drop => dropped.push(lower.clone()),
        }
    }
    dropped.sort_unstable();
    dropped.dedup();
    let merged_metadata = match meta_at.as_slice() {
        [] => {
            let v = merge_metadata("{}", &r.request_id).ok_or(Fail::Invalid)?;
            headers.push((meta.to_string(), v));
            true
        }
        [i] => match merge_metadata(&headers[*i].1, &r.request_id) {
            Some(v) => {
                headers[*i].1 = v;
                true
            }
            None => false,
        },
        _ => false,
    };
    if let Some(inj) = injected {
        match r.kind {
            Kind::Litellm => headers.push(("Authorization".into(), format!("Bearer {}", inj.key))),
            Kind::Portkey => {
                headers.push(("x-portkey-api-key".into(), inj.key));
                if let Some(vk) = inj.virtual_key {
                    headers.push(("x-portkey-virtual-key".into(), vk));
                }
                if let Some(c) = inj.config_id {
                    headers.push(("x-portkey-config".into(), c));
                }
            }
        }
    }
    if let Some(hop) = r.hop {
        headers.push(("X-CC-Hop".into(), hop));
    }
    Ok(OutboundPlan {
        headers,
        dropped,
        merged_metadata,
    })
}

fn starts_with_ci(s: &str, prefix: &str) -> bool {
    s.as_bytes()
        .get(..prefix.len())
        .is_some_and(|p| p.eq_ignore_ascii_case(prefix.as_bytes()))
}

// --- reply ----------------------------------------------------------------------------------------------------------

const LITELLM_REPLY: [&str; 2] = ["x-litellm-call-id", "x-litellm-model-id"];
const PORTKEY_REPLY: [&str; 3] = [
    "x-portkey-trace-id",
    "x-portkey-cache-status",
    "x-portkey-retry-attempt-count",
];

/// Whether a (lowercased) `x-ratelimit-*` header describes the caller's gateway key or its tenant rather than the
/// provider: LiteLLM's limiter names its descriptor in the header (`x-ratelimit-api_key-remaining-requests`,
/// `-model_per_key-`, `-team-`, `-user-`, `-end_user-`, `-organization-`). Genuine provider headers
/// (`x-ratelimit-limit-requests`, `-remaining-tokens`, `-reset-*`) name none of these. In `managed` mode such a header
/// would reveal the shared managed key's limits, so it is dropped like `x-litellm-key-*`.
fn key_scoped_rate_limit(name: &str) -> bool {
    name.strip_prefix("x-ratelimit-").is_some_and(|rest| {
        ["key", "team", "user", "org"]
            .iter()
            .any(|w| rest.contains(w))
    })
}

/// Filter a gateway reply's headers before they reach the client (G8): in `managed` mode only the kind's id / cache
/// headers of the `x-litellm-*` / `x-portkey-*` namespaces pass, and key- or tenant-scoped `x-ratelimit-*` headers are
/// dropped too ([`key_scoped_rate_limit`]; every dropped one is listed, lowercased, sorted, distinct); in `client` mode every header passes. [`Fail::Invalid`] on a malformed header.
pub fn reply_headers(
    kind: Kind,
    mode: Mode,
    headers: &[Header],
) -> Result<(Vec<Header>, Vec<String>), Fail> {
    if !valid_headers(headers) {
        return Err(Fail::Invalid);
    }
    if mode == Mode::Client {
        return Ok((headers.to_vec(), Vec::new()));
    }
    let keep: &[&str] = match kind {
        Kind::Litellm => &LITELLM_REPLY,
        Kind::Portkey => &PORTKEY_REPLY,
    };
    let (mut out, mut dropped) = (Vec::with_capacity(headers.len()), Vec::new());
    for h in headers {
        let name = h.0.to_ascii_lowercase();
        let gated = name.starts_with("x-litellm-") || name.starts_with("x-portkey-");
        if (gated && !keep.contains(&name.as_str())) || key_scoped_rate_limit(&name) {
            dropped.push(name);
        } else {
            out.push(h.clone());
        }
    }
    dropped.sort_unstable();
    dropped.dedup();
    Ok((out, dropped))
}

// --- inbound --------------------------------------------------------------------------------------------------------

/// A registered gateway, as the inbound decision sees it.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboundGateway {
    /// The gateway id (`gw_…`); an assertion must name it.
    pub id: String,
    /// Whether the gateway may call CC as a provider.
    pub inbound: bool,
    /// How the person is proven.
    pub mode: InboundMode,
    /// Allowed source networks (CIDR or a bare address); empty allows any source.
    pub source_cidrs: Vec<String>,
    /// The gateway product.
    pub kind: Kind,
}

/// The credential the call presented, as the resolver found it.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboundKey {
    /// The token kind (`gateway_key` for a gateway; anything else is another credential).
    pub kind: String,
    /// The credential's principal (for a `gateway_key`, the gateway service principal).
    pub principal: String,
    /// The credential's workspace.
    pub workspace: String,
    /// The workspaces the credential's principal is a member of.
    #[serde(default)]
    pub member_of: Vec<String>,
}

/// How many forwarded identity headers the call carried.
#[derive(Debug, Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Presented {
    /// `X-CC-User-Token` occurrences.
    pub user_token: u32,
    /// `X-CC-Assertion` occurrences.
    pub assertion: u32,
}

/// The person behind the call as the host resolved them (from the user token, or the assertion's subject).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Person {
    /// The person's principal id.
    pub principal: String,
    /// The user token's workspace (`user_token` mode; `null` for an asserted subject).
    pub workspace: Option<String>,
    /// The workspaces the person is a member of.
    pub member_of: Vec<String>,
}

/// The resolver's refusal of a user token (or of the subject lookup), answered as it is.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ResolverRefusal {
    /// The refusal code (`[a-z_]`, 1..=64).
    pub refuse: String,
    /// Its HTTP status (400..=599).
    pub status: u16,
}

/// The resolved person, or the resolver's refusal.
#[derive(Debug, Clone, Deserialize)]
#[serde(untagged)]
pub enum InboundUser {
    /// The person.
    Person(Person),
    /// The resolver refused.
    Refused(ResolverRefusal),
}

/// The facts of one inbound call presenting a gateway key or a forwarded identity.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboundRequest {
    /// The gateway of the presented `gateway_key` (`null` for any other credential).
    pub gateway: Option<InboundGateway>,
    /// The presented credential.
    pub key: InboundKey,
    /// Forwarded identity header counts.
    pub presented: Presented,
    /// The person (see [`InboundUser`]); `null` when none was resolved.
    #[serde(default)]
    pub user: Option<InboundUser>,
    /// The single `X-CC-Assertion` value.
    #[serde(default)]
    pub assertion: Option<String>,
    /// The gateway's assertion secret, standard base64 (`null`: unavailable).
    #[serde(default)]
    pub secret: Option<String>,
    /// Unix seconds.
    pub now: i64,
    /// The socket's peer address (never `X-Forwarded-For`).
    pub source_ip: String,
    /// Whether this replica has already seen the assertion's nonce.
    pub seen_nonce: bool,
}

/// How the person was attributed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Attributed {
    /// The gateway service principal only.
    Gateway,
    /// The person's own CC token.
    UserToken,
    /// A verified assertion.
    Asserted,
}

/// An allowed inbound call.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InboundAllow {
    /// The delegation chain, origin first: `[person, gateway SP]` or `[gateway SP]`.
    pub chain: Vec<String>,
    /// The workspace the call acts in.
    pub workspace: String,
    /// How it was attributed.
    pub attributed: Attributed,
    /// The assertion nonce for the host to record (asserted only).
    pub nonce: Option<String>,
}

fn parse_cidr(s: &str) -> Option<(IpAddr, u8)> {
    let (addr, len) = match s.split_once('/') {
        Some((a, l)) => {
            if l.is_empty() || l.len() > 3 || !l.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            (a, Some(l.parse::<u8>().ok()?))
        }
        None => (s, None),
    };
    let ip: IpAddr = addr.parse().ok()?;
    let max = if ip.is_ipv4() { 32 } else { 128 };
    let len = len.unwrap_or(max);
    if len > max {
        return None;
    }
    // An IPv4-mapped IPv6 network (`::ffff:a.b.c.d/96..=128`) is the IPv4 network it maps, as a mapped source is the
    // IPv4 address it maps ([`normalise`]); a shorter prefix stays an IPv6 network.
    if let IpAddr::V6(v6) = ip {
        if let (Some(v4), true) = (v6.to_ipv4_mapped(), len >= 96) {
            return Some((IpAddr::V4(v4), len - 96));
        }
    }
    Some((ip, len))
}

fn normalise(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(ip, IpAddr::V4),
        v4 => v4,
    }
}

fn cidr_contains((net, len): (IpAddr, u8), ip: IpAddr) -> bool {
    match (net, normalise(ip)) {
        (IpAddr::V4(n), IpAddr::V4(a)) => {
            let mask = u32::MAX.checked_shl(32 - u32::from(len)).unwrap_or(0);
            (u32::from(n) & mask) == (u32::from(a) & mask)
        }
        (IpAddr::V6(n), IpAddr::V6(a)) => {
            let mask = u128::MAX.checked_shl(128 - u32::from(len)).unwrap_or(0);
            (u128::from(n) & mask) == (u128::from(a) & mask)
        }
        _ => false,
    }
}

/// Whether `source_ip` is in any of `cidrs` (an IPv4-mapped IPv6 source counts as IPv4). `None` when a CIDR is
/// malformed (the host refuses); an unparsable source is in none.
pub fn source_allowed(cidrs: &[String], source_ip: &str) -> Option<bool> {
    let nets: Vec<_> = cidrs.iter().map(|c| parse_cidr(c)).collect::<Option<_>>()?;
    let Ok(ip) = source_ip.parse::<IpAddr>() else {
        return Some(false);
    };
    Some(nets.into_iter().any(|n| cidr_contains(n, ip)))
}

fn valid_refusal_code(s: &str) -> bool {
    !s.is_empty() && s.len() <= 64 && s.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
}

fn invalid_assertion(reason: &'static str) -> Fail {
    Fail::Refuse(Refusal {
        code: "invalid_assertion".into(),
        status: 401,
        reason: Some(reason),
    })
}

fn passthrough(r: &ResolverRefusal) -> Fail {
    Fail::Refuse(Refusal::new(&r.refuse, r.status))
}

/// Decide one inbound call (G9–G13). Refusal order: a forwarded identity with a credential that is not a
/// `gateway_key` (`forwarded_identity_not_permitted`, 403); `gateway_not_inbound` (403); `gateway_source_not_allowed`
/// (403); two identities or one repeated (`ambiguous_forwarded_identity`, 400); a forwarded identity the mode does not
/// take (`forwarded_identity_not_permitted`, 403); the mode's header missing (`forwarded_identity_required`, 401);
/// then per mode: the resolver's own refusal; the secret unusable (`attribution_unavailable`, 503); an invalid,
/// expired, replayed, other-gateway or other-workspace assertion, or an unknown subject (`invalid_assertion`, 401,
/// with `reason`); the gateway SP not a member of the workspace (`workspace_not_permitted`, 403).
/// Inconsistent facts are [`Fail::Invalid`].
pub fn inbound(r: &InboundRequest) -> Result<InboundAllow, Fail> {
    let p = r.presented;
    let forwarded = u64::from(p.user_token) + u64::from(p.assertion);
    if r.key.kind != "gateway_key" {
        return if forwarded > 0 {
            refuse("forwarded_identity_not_permitted", 403)
        } else {
            Err(Fail::Invalid)
        };
    }
    let Some(gw) = &r.gateway else {
        return Err(Fail::Invalid);
    };
    if !valid_id(&r.key.principal)
        || !valid_id(&r.key.workspace)
        || gw.source_cidrs.len() > MAX_CIDRS
    {
        return Err(Fail::Invalid);
    }
    let in_cidrs = source_allowed(&gw.source_cidrs, &r.source_ip).ok_or(Fail::Invalid)?;
    if let Some(InboundUser::Refused(x)) = &r.user {
        if !valid_refusal_code(&x.refuse) || !(400..=599).contains(&x.status) {
            return Err(Fail::Invalid);
        }
    }
    if !gw.inbound {
        return refuse("gateway_not_inbound", 403);
    }
    if !gw.source_cidrs.is_empty() && !in_cidrs {
        return refuse("gateway_source_not_allowed", 403);
    }
    if p.user_token > 1 || p.assertion > 1 || (p.user_token > 0 && p.assertion > 0) {
        return refuse("ambiguous_forwarded_identity", 400);
    }
    if (p.assertion == 1) != r.assertion.is_some()
        || (p.user_token == 1 && r.user.is_none())
        || (r.user.is_some() && forwarded == 0)
    {
        return Err(Fail::Invalid);
    }
    let not_permitted = || refuse("forwarded_identity_not_permitted", 403);
    match gw.mode {
        InboundMode::GatewayOnly => {
            if forwarded > 0 {
                return not_permitted();
            }
            Ok(InboundAllow {
                chain: vec![r.key.principal.clone()],
                workspace: r.key.workspace.clone(),
                attributed: Attributed::Gateway,
                nonce: None,
            })
        }
        InboundMode::UserToken => {
            if p.assertion > 0 {
                return not_permitted();
            }
            let person = match &r.user {
                None => return refuse("forwarded_identity_required", 401),
                Some(InboundUser::Refused(x)) => return Err(passthrough(x)),
                Some(InboundUser::Person(person)) => person,
            };
            let Some(ws) = person.workspace.as_deref().filter(|w| valid_id(w)) else {
                return Err(Fail::Invalid);
            };
            if !valid_id(&person.principal) {
                return Err(Fail::Invalid);
            }
            if person.principal == r.key.principal {
                return not_permitted();
            }
            if !r.key.member_of.iter().any(|m| m == ws) {
                return refuse("workspace_not_permitted", 403);
            }
            Ok(InboundAllow {
                chain: vec![person.principal.clone(), r.key.principal.clone()],
                workspace: ws.to_string(),
                attributed: Attributed::UserToken,
                nonce: None,
            })
        }
        InboundMode::Asserted => {
            if gw.kind == Kind::Portkey || p.user_token > 0 {
                return not_permitted();
            }
            let Some(assertion) = &r.assertion else {
                return refuse("forwarded_identity_required", 401);
            };
            let Some(secret) = r.secret.as_deref().and_then(Secret::from_b64) else {
                return refuse("attribution_unavailable", 503);
            };
            let claims = assert_verify(assertion, &secret, &gw.id, None, r.now)
                .map_err(|e| invalid_assertion(e.code()))?;
            if r.seen_nonce {
                return Err(invalid_assertion("replayed"));
            }
            let person = match &r.user {
                None => return Err(invalid_assertion("unknown_subject")),
                Some(InboundUser::Refused(x)) => return Err(passthrough(x)),
                Some(InboundUser::Person(person)) => person,
            };
            if person.principal != claims.sub {
                return Err(invalid_assertion("subject_mismatch"));
            }
            if !person.member_of.contains(&claims.ws) {
                return Err(invalid_assertion("wrong_workspace"));
            }
            if claims.sub == r.key.principal {
                return not_permitted();
            }
            if !r.key.member_of.contains(&claims.ws) {
                return refuse("workspace_not_permitted", 403);
            }
            Ok(InboundAllow {
                chain: vec![claims.sub, r.key.principal.clone()],
                workspace: claims.ws,
                attributed: Attributed::Asserted,
                nonce: Some(claims.nonce),
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn secret() -> Secret {
        Secret::from_bytes(&[7u8; 32]).unwrap()
    }

    #[test]
    fn a_ticket_is_marked_like_a_token() {
        assert!(has_token_mark("Bearer CCA2A_abc"));
        assert!(has_token_mark("x cca2a_"));
        assert!(has_token_mark("ccwt_x"));
        assert!(!has_token_mark("cca2_x ccw_t"));
    }

    #[test]
    fn short_or_bad_secrets_are_refused() {
        assert!(Secret::from_bytes(&[1u8; 31]).is_none());
        assert!(Secret::from_b64("%%").is_none());
        assert!(Secret::from_b64(&STANDARD.encode([1u8; 32])).is_some());
    }

    #[test]
    fn assertions_round_trip_with_a_fresh_nonce() {
        let c = AssertionClaims {
            gw: "gw_1".into(),
            sub: "pr_a".into(),
            ws: "ws_a".into(),
            iat: 100,
            nonce: new_nonce().unwrap(),
        };
        let a = assert_sign(&secret(), &c).unwrap();
        assert_eq!(
            assert_verify(&a, &secret(), "gw_1", Some("ws_a"), 160),
            Ok(c)
        );
    }

    #[test]
    fn hop_never_panics_on_odd_input() {
        for h in [
            "",
            ".",
            "v1....",
            "v1.é.1.x",
            "v1.a.99999999999999999999.x",
            "v1.a.-1.x",
        ] {
            assert!(hop_verify(&secret(), h, 0).is_err());
        }
    }

    #[test]
    fn multibyte_assertions_never_panic() {
        for a in ["v1.é.é", "é", "v1.\u{0}.x", "v1.ab.cd.ef"] {
            assert!(assert_verify(a, &secret(), "gw", None, 0).is_err());
        }
    }

    #[test]
    fn cidr_edges() {
        let c = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert_eq!(source_allowed(&c(&["0.0.0.0/0"]), "1.2.3.4"), Some(true));
        assert_eq!(source_allowed(&c(&["::/0"]), "::2"), Some(true));
        assert_eq!(source_allowed(&c(&["::/0"]), "1.2.3.4"), Some(false));
        assert_eq!(source_allowed(&c(&["10.0.0.0/+8"]), "10.0.0.1"), None);
        assert_eq!(source_allowed(&c(&["10.0.0.0/"]), "10.0.0.1"), None);
        assert_eq!(source_allowed(&c(&[]), "10.0.0.1"), Some(false));
    }
}
