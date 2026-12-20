//! Contract 4 (C3 R3 embedded SDK): Ed25519 signatures over the control plane's policy bundles and budget leases
//! (plan `docs/superpowers/plans/2026-10-22-c3-r3-embedded-sdk.md`, EM8–EM13). The control plane signs; an embedded
//! host verifies before it uses anything inside. No I/O and no clock: the host passes the server's `now` and keeps
//! expiry on its own monotonic clock (`fetched_at_monotonic + ttl_s`, where `ttl_s` is the clamped, age-reduced value
//! [`verify`] answers).
//!
//! **Token** (ASCII, five `.`-separated parts):
//!
//! ```text
//! ccrt1.<kind>.<kid>.<b64url(canonical payload)>.<b64url(Ed25519 signature)>
//! ```
//!
//! The signed message is the header as it appears in the token, `ccrt1.<kind>.<kid>.`, followed by the canonical
//! payload bytes (decoded, not their base64), so the kind and the key id are signed with the payload. The header's
//! parts cannot contain a `.` (kinds are fixed words, key ids are `[A-Za-z0-9_-]`) and the payload always starts with
//! `{`, so the signed message splits one way only. base64url is unpadded and strict (no padding, no non-zero trailing
//! bits), so one payload and one signature have one spelling in a token.
//!
//! **Canonical payload**: a JSON object; keys sorted by their UTF-8 bytes at every depth; no whitespace; numbers are
//! integers in the signed or unsigned 64-bit range written in shortest decimal form (no fraction, exponent or `-0`);
//! strings written as `serde_json` writes them (`"`, `\` and control characters escaped, everything else as UTF-8);
//! every string and key already in Unicode NFC (refused, never normalised; NFC per the Unicode 9 tables of
//! `unicode-normalization-alignments`). The verifier accepts exactly the bytes [`canonical`] writes (one pass, no
//! tree), so re-ordered keys, whitespace, escapes of printable characters, floats and repeated keys are all refused.
//!
//! **Claims** every payload carries (the rest is the bundle compiler's or the lease grant's): `iss` (non-empty
//! string, the install), `aud` (non-empty array of non-empty strings, the credential ids it is for), `iat` (unix
//! seconds, >= 0, the server's clock), `ttl_s` (integer >= 1); `aud` ids are distinct and must equal the host's
//! expected audience as a set. `kid` and `kind` are not payload keys: they are the
//! signed header.
//!
//! **Keys**: a key is a 32-byte Ed25519 seed; its id is `rk_` + the first 16 lowercase hex digits of SHA-256 over the
//! 32-byte public key, so a key id can never name two keys a host would confuse. A host holds up to [`MAX_KEYS`] live
//! public keys (two during a rotation) and picks the one the token's `kid` names.
//!
//! **Verify order**: size, shape, key id lookup (`unknown_key`), base64 decoding of the payload and signature, the
//! signature (`invalid_bundle`; `ring` Ed25519), then only after the
//! signature holds: kind (`wrong_kind`), payload decoding and canonical form (`invalid_bundle`), issuer
//! (`wrong_issuer`), audience (`wrong_audience`), the `iat` window against `now_server` (`bundle_expired`). Every
//! failure is a refusal code; nothing here panics on any input.
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use base64::Engine;
use ring::signature::{Ed25519KeyPair, KeyPair, UnparsedPublicKey, ED25519};
use serde::Deserialize;
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::fmt::Write as _;

/// The token's first part: the format version of the token itself.
pub const TOKEN_TAG: &str = "ccrt1";
/// The largest canonical payload signed or accepted, in bytes (512 KiB, EM8).
pub const MAX_PAYLOAD_BYTES: usize = 512 * 1024;
/// The longest key id, in bytes.
pub const MAX_KID_BYTES: usize = 64;
/// The longest token a [`MAX_PAYLOAD_BYTES`] payload can make; anything longer is refused without being read.
pub const MAX_TOKEN_BYTES: usize =
    TOKEN_TAG.len() + 1 + 6 + 1 + MAX_KID_BYTES + 1 + (4 * MAX_PAYLOAD_BYTES).div_ceil(3) + 1 + 86;
/// The longest lifetime a token is answered with, in seconds; a larger `ttl_s` is clamped to it (EM10).
pub const MAX_TTL_SECONDS: u64 = 300;
/// How far `iat` may lie from the server's `now` (either way) when the host checks it at fetch, in seconds (EM10).
pub const IAT_WINDOW_SECONDS: u64 = 300;
/// The most public keys a host may hold at once.
pub const MAX_KEYS: usize = 16;
/// The most audience ids a payload or an expectation may carry.
pub const MAX_AUD: usize = 64;
/// The longest `iss` or audience id, in bytes.
pub const MAX_ID_BYTES: usize = 256;

/// What a signature is over. Every kind is part of the signed bytes, so one cannot be presented as another.
///
/// `Bundle` and `Lease` are `ccrt1` tokens (contract 4; the only kinds a contract 4 request may name). `A2aDelegation`
/// and `A2aCard` (contract 5, [`crate::delegation`]) are JWS objects whose protected header carries the kind as its
/// `typ` ([`Kind::jws_typ`]); [`sign`] refuses them and a `ccrt1` token can never carry them.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    /// A principal-scoped policy bundle (EM8).
    Bundle,
    /// A budget lease (EM13).
    Lease,
    /// The A2A gateway's delegation assertion (AG9): a compact JWS, `typ` `cc-a2a-delegation+jwt`.
    #[serde(skip)]
    A2aDelegation,
    /// The signature on a republished agent card (AG16, A2A §8.4): a detached JWS, `typ` `JOSE`.
    #[serde(skip)]
    A2aCard,
}

impl Kind {
    /// The kind as it appears in a `ccrt1` token (the JWS kinds have a name here but never appear in one).
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Bundle => "bundle",
            Kind::Lease => "lease",
            Kind::A2aDelegation => "a2a_delegation",
            Kind::A2aCard => "a2a_card",
        }
    }

    /// The JWS `typ` of a JWS kind; `None` for the `ccrt1` kinds.
    pub fn jws_typ(self) -> Option<&'static str> {
        match self {
            Kind::Bundle | Kind::Lease => None,
            Kind::A2aDelegation => Some(DELEGATION_TYP),
            Kind::A2aCard => Some(CARD_TYP),
        }
    }

    fn parse(s: &str) -> Option<Kind> {
        match s {
            "bundle" => Some(Kind::Bundle),
            "lease" => Some(Kind::Lease),
            _ => None,
        }
    }
}

/// Why a token is refused. Every variant is a refusal; [`Refuse::code`] is what crosses the boundary.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Refuse {
    /// Too large, malformed, a bad signature, or a payload that is not canonical or lacks a typed claim.
    InvalidBundle,
    /// `iat` lies more than [`IAT_WINDOW_SECONDS`] from the server's `now`.
    BundleExpired,
    /// The token's key id is not one the host holds.
    UnknownKey,
    /// `aud` shares no id with the expected audience.
    WrongAudience,
    /// `iss` is not the expected install.
    WrongIssuer,
    /// A lease presented as a bundle, or the reverse.
    WrongKind,
}

impl Refuse {
    /// The refusal code.
    pub fn code(self) -> &'static str {
        match self {
            Refuse::InvalidBundle => "invalid_bundle",
            Refuse::BundleExpired => "bundle_expired",
            Refuse::UnknownKey => "unknown_key",
            Refuse::WrongAudience => "wrong_audience",
            Refuse::WrongIssuer => "wrong_issuer",
            Refuse::WrongKind => "wrong_kind",
        }
    }
}

/// Why signing failed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SignError {
    /// The given key id is not the signing key's own.
    KidMismatch,
    /// Not an object, not canonicalisable (a float, a string or key not in NFC), a missing or mistyped claim, or a
    /// `kid` / `kind` key in the payload.
    InvalidPayload,
    /// The canonical payload exceeds [`MAX_PAYLOAD_BYTES`].
    TooLarge,
}

impl SignError {
    /// The error code.
    pub fn code(self) -> &'static str {
        match self {
            SignError::KidMismatch => "kid_mismatch",
            SignError::InvalidPayload => "invalid_payload",
            SignError::TooLarge => "bundle_too_large",
        }
    }
}

/// Whether `kid` is a well-formed key id: 1 to [`MAX_KID_BYTES`] bytes of `[A-Za-z0-9_-]`.
pub fn kid_shape(kid: &str) -> bool {
    !kid.is_empty()
        && kid.len() <= MAX_KID_BYTES
        && kid
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// The key id of a 32-byte Ed25519 public key: `rk_` + 16 lowercase hex digits of its SHA-256.
pub fn kid_for(public: &[u8; 32]) -> String {
    let digest = Sha256::digest(public);
    let mut kid = String::with_capacity(19);
    kid.push_str("rk_");
    for b in &digest[..8] {
        let _ = write!(kid, "{b:02x}");
    }
    kid
}

/// An Ed25519 signing key (from a 32-byte seed) and its key id. Holds a secret: no `Debug`, never serialised.
pub struct SigningKey {
    pair: Ed25519KeyPair,
    public: [u8; 32],
    kid: String,
}

impl SigningKey {
    /// The key from a 32-byte seed; `None` for any other length.
    pub fn from_seed(seed: &[u8]) -> Option<SigningKey> {
        if seed.len() != 32 {
            return None;
        }
        let pair = Ed25519KeyPair::from_seed_unchecked(seed).ok()?;
        let public: [u8; 32] = pair.public_key().as_ref().try_into().ok()?;
        let kid = kid_for(&public);
        Some(SigningKey { pair, public, kid })
    }

    /// The key from standard (padded) base64 of a 32-byte seed; `None` when it is not exactly that.
    pub fn from_b64(seed_b64: &str) -> Option<SigningKey> {
        SigningKey::from_seed(&STANDARD.decode(seed_b64).ok()?)
    }

    /// The key id ([`kid_for`] of the public key).
    pub fn kid(&self) -> &str {
        &self.kid
    }

    /// The raw 32-byte public key.
    pub fn public(&self) -> &[u8; 32] {
        &self.public
    }
}

/// A public key a host holds: its id and the raw 32-byte Ed25519 key. The id is always [`kid_for`] of the key (checked
/// at load), so a key list cannot file one key under another key's id.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifyKey {
    kid: String,
    public: [u8; 32],
}

impl VerifyKey {
    /// A key from its claimed id and standard (padded) base64 of the 32-byte public key; `None` when the key is not
    /// exactly 32 bytes of base64 or the id is not [`kid_for`] of it.
    pub fn from_b64(kid: &str, public_b64: &str) -> Option<VerifyKey> {
        let public: [u8; 32] = STANDARD.decode(public_b64).ok()?.try_into().ok()?;
        let key = VerifyKey::from_public(public);
        (key.kid == kid).then_some(key)
    }

    /// A key from the raw 32-byte public key, under its own id ([`kid_for`]).
    pub fn from_public(public: [u8; 32]) -> VerifyKey {
        VerifyKey {
            kid: kid_for(&public),
            public,
        }
    }

    /// The key id.
    pub fn kid(&self) -> &str {
        &self.kid
    }

    /// The raw Ed25519 public key.
    pub fn public(&self) -> &[u8; 32] {
        &self.public
    }
}

/// What the host expects of a token.
#[derive(Debug, Clone, Copy)]
pub struct Expect<'a> {
    /// The kind the host asked for.
    pub kind: Kind,
    /// The configured install (`iss` must equal it).
    pub iss: &'a str,
    /// The exact audience the host expects (order aside): the runtime's credential id, plus the person's token id
    /// under `acting_as`. The token's `aud` must hold exactly these ids, no more and no fewer, so a bundle for one
    /// chain is never accepted for another.
    pub aud: &'a [String],
    /// The server's `now` (unix s) from the fetch; when given, `iat` must lie within [`IAT_WINDOW_SECONDS`] of it.
    pub now_server: Option<i64>,
}

/// Spare capacity left in [`Verified::payload`] for a caller that wraps it (the JSON answer's envelope).
const ANSWER_ROOM: usize = 64;

/// The deepest nesting of arrays and objects a payload may have (as `serde_json` reads it).
pub const MAX_DEPTH: usize = 128;

/// A verified token.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Verified {
    /// The signed payload: its canonical JSON text, exactly as signed (a host deserialises it into its own types).
    pub payload: String,
    /// `min(ttl_s, MAX_TTL_SECONDS)` less the age `max(0, now_server - iat)` when `now_server` is given (never 0: that is
    /// `bundle_expired`): the seconds after the host's monotonic fetch time the token may be used.
    pub ttl_s: u64,
}

/// Write `v` canonically (see the module docs) into `out`; `false` when it cannot be: a non-integer number, a string
/// or key that is not NFC, or nesting deeper than [`MAX_DEPTH`].
fn write_canonical(v: &Value, out: &mut String, depth: usize) -> bool {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                let _ = write!(out, "{i}");
            } else if let Some(u) = n.as_u64() {
                let _ = write!(out, "{u}");
            } else {
                return false;
            }
        }
        Value::String(s) => {
            if !write_str(s, out) {
                return false;
            }
        }
        Value::Array(a) => {
            if depth >= MAX_DEPTH {
                return false;
            }
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                if !write_canonical(x, out, depth + 1) {
                    return false;
                }
            }
            out.push(']');
        }
        Value::Object(m) => {
            if depth >= MAX_DEPTH {
                return false;
            }
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort_unstable_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
            out.push('{');
            for (i, k) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                if !write_str(k, out) {
                    return false;
                }
                out.push(':');
                if !m.get(k).is_some_and(|x| write_canonical(x, out, depth + 1)) {
                    return false;
                }
            }
            out.push('}');
        }
    }
    true
}

/// A JSON string as `serde_json` writes it: `"` and `\` escaped, `\b \f \n \r \t` for those controls, `\u00xx`
/// (lowercase hex) for the other controls below U+0020, every other character as itself.
fn write_str(s: &str, out: &mut String) -> bool {
    if !unicode_normalization_alignments::is_nfc(s) {
        return false;
    }
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    true
}

/// The canonical JSON text of `v` (see the module docs); `None` when `v` holds a non-integer number, a string or key
/// that is not NFC, or nesting deeper than [`MAX_DEPTH`].
pub fn canonical(v: &Value) -> Option<String> {
    let mut out = String::new();
    write_canonical(v, &mut out, 0).then_some(out)
}

/// The top-level claim values found while checking a payload (raw canonical JSON slices).
#[derive(Default)]
struct Top<'a> {
    iss: Option<&'a [u8]>,
    aud: Option<&'a [u8]>,
    iat: Option<&'a [u8]>,
    ttl_s: Option<&'a [u8]>,
    reserved: bool,
}

/// The bytes that end a run of plain string bytes: `"`, `\`, controls and every non-ASCII byte.
const STOP: [bool; 256] = {
    let mut t = [false; 256];
    let mut i = 0;
    while i < 256 {
        t[i] = i < 0x20 || i >= 0x80 || i == b'"' as usize || i == b'\\' as usize;
        i += 1;
    }
    t
};

/// One pass over a payload that accepts exactly the bytes [`canonical`] writes: no whitespace, keys strictly
/// increasing by their decoded UTF-8 bytes (so no repeated key), integers in the 64-bit range in shortest form,
/// strings escaped as [`write_str`] escapes them and NFC, nesting at most [`MAX_DEPTH`], nothing after the value.
/// It builds no tree: a 512 KiB bundle is checked without an allocation per value.
struct Checker<'a> {
    b: &'a [u8],
    i: usize,
}

/// A decoded string: borrowed from the input when it has no escapes, else decoded.
enum Text<'a> {
    Raw(&'a [u8]),
    Decoded(String),
}

impl Text<'_> {
    fn bytes(&self) -> &[u8] {
        match self {
            Text::Raw(b) => b,
            Text::Decoded(s) => s.as_bytes(),
        }
    }
}

impl<'a> Checker<'a> {
    #[inline]
    fn peek(&self) -> Option<u8> {
        self.b.get(self.i).copied()
    }

    fn lit(&mut self, word: &[u8]) -> bool {
        let ok = self.b.get(self.i..self.i + word.len()) == Some(word);
        self.i += word.len();
        ok
    }

    fn value(&mut self, depth: usize) -> bool {
        match self.peek() {
            Some(b'{') => self.object(depth, None),
            Some(b'[') => self.array(depth),
            Some(b'"') => self.string().is_some(),
            Some(b't') => self.lit(b"true"),
            Some(b'f') => self.lit(b"false"),
            Some(b'n') => self.lit(b"null"),
            Some(b'-' | b'0'..=b'9') => self.number(),
            _ => false,
        }
    }

    fn array(&mut self, depth: usize) -> bool {
        if depth >= MAX_DEPTH {
            return false;
        }
        self.i += 1;
        if self.peek() == Some(b']') {
            self.i += 1;
            return true;
        }
        loop {
            if !self.value(depth + 1) {
                return false;
            }
            match self.peek() {
                Some(b',') => self.i += 1,
                Some(b']') => {
                    self.i += 1;
                    return true;
                }
                _ => return false,
            }
        }
    }

    fn object(&mut self, depth: usize, mut top: Option<&mut Top<'a>>) -> bool {
        if depth >= MAX_DEPTH {
            return false;
        }
        self.i += 1;
        if self.peek() == Some(b'}') {
            self.i += 1;
            return true;
        }
        let mut prev: Option<Text<'a>> = None;
        loop {
            if self.peek() != Some(b'"') {
                return false;
            }
            let Some(key) = self.string() else {
                return false;
            };
            if prev.as_ref().is_some_and(|p| p.bytes() >= key.bytes()) {
                return false;
            }
            if self.peek() != Some(b':') {
                return false;
            }
            self.i += 1;
            let start = self.i;
            if !self.value(depth + 1) {
                return false;
            }
            if let Some(t) = top.as_deref_mut() {
                let raw = self.b.get(start..self.i);
                match key.bytes() {
                    b"iss" => t.iss = raw,
                    b"aud" => t.aud = raw,
                    b"iat" => t.iat = raw,
                    b"ttl_s" => t.ttl_s = raw,
                    b"kid" | b"kind" => t.reserved = true,
                    _ => {}
                }
            }
            prev = Some(key);
            match self.peek() {
                Some(b',') => self.i += 1,
                Some(b'}') => {
                    self.i += 1;
                    return true;
                }
                _ => return false,
            }
        }
    }

    /// A string at `self.i` (on its opening quote), canonically escaped and NFC; its decoded bytes.
    #[inline]
    fn string(&mut self) -> Option<Text<'a>> {
        // The common case first: plain ASCII up to the closing quote (always NFC, nothing to decode).
        let b = self.b;
        let start = self.i + 1;
        let mut i = start;
        while let Some(&c) = b.get(i) {
            if STOP[usize::from(c)] {
                break;
            }
            i += 1;
        }
        if b.get(i) == Some(&b'"') {
            self.i = i + 1;
            return Some(Text::Raw(b.get(start..i)?));
        }
        self.string_slow()
    }

    /// [`Self::string`] for a string with an escape, a non-ASCII byte or a control (refused).
    #[cold]
    fn string_slow(&mut self) -> Option<Text<'a>> {
        self.i += 1;
        let start = self.i;
        let mut decoded: Option<String> = None;
        let mut run = start;
        // ASCII text is always NFC; only a string with a byte >= 0x80 is checked.
        let mut ascii = true;
        loop {
            // Skip plain bytes in one tight loop (the common case), then look at the byte that stopped it.
            let rest = self.b.get(self.i..)?;
            let n = rest
                .iter()
                .position(|&c| STOP[usize::from(c)])
                .unwrap_or(rest.len());
            self.i += n;
            match self.peek()? {
                b'"' => {
                    let text = match decoded {
                        None => Text::Raw(self.b.get(start..self.i)?),
                        Some(mut s) => {
                            s.push_str(std::str::from_utf8(self.b.get(run..self.i)?).ok()?);
                            Text::Decoded(s)
                        }
                    };
                    self.i += 1;
                    if ascii {
                        return Some(text);
                    }
                    let s = std::str::from_utf8(text.bytes()).ok()?;
                    return unicode_normalization_alignments::is_nfc(s).then_some(text);
                }
                0x80..=0xff => {
                    ascii = false;
                    self.i += 1;
                }
                b'\\' => {
                    let s = decoded.get_or_insert_with(String::new);
                    s.push_str(std::str::from_utf8(self.b.get(run..self.i)?).ok()?);
                    let ch = match *self.b.get(self.i + 1)? {
                        b'"' => '"',
                        b'\\' => '\\',
                        b'b' => '\u{8}',
                        b'f' => '\u{c}',
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'u' => {
                            let hex = self.b.get(self.i + 2..self.i + 6)?;
                            let digit = |h: u8| match h {
                                b'0'..=b'9' => Some(h - b'0'),
                                b'a'..=b'f' => Some(h - b'a' + 10),
                                _ => None,
                            };
                            if hex[..2] != *b"00" {
                                return None;
                            }
                            let v = digit(hex[2])? * 16 + digit(hex[3])?;
                            // Only the controls without a short escape are written as \u00xx.
                            if v >= 0x20 || matches!(v, 0x08 | 0x09 | 0x0a | 0x0c | 0x0d) {
                                return None;
                            }
                            self.i += 4;
                            char::from(v)
                        }
                        _ => return None,
                    };
                    s.push(ch);
                    self.i += 2;
                    run = self.i;
                }
                0x00..=0x1f => return None,
                _ => self.i += 1,
            }
        }
    }

    /// An integer in shortest form (`0`, or no leading zero; no `-0`) within i64 (negative) or u64 (otherwise).
    #[inline]
    fn number(&mut self) -> bool {
        let neg = self.peek() == Some(b'-');
        if neg {
            self.i += 1;
        }
        let start = self.i;
        while self.peek().is_some_and(|c| c.is_ascii_digit()) {
            self.i += 1;
        }
        let Some(digits) = self.b.get(start..self.i) else {
            return false;
        };
        if digits.is_empty() || (digits[0] == b'0' && (digits.len() > 1 || neg)) {
            return false;
        }
        let Some(n) = digits.iter().try_fold(0u64, |n, d| {
            n.checked_mul(10)?.checked_add(u64::from(d - b'0'))
        }) else {
            return false;
        };
        !neg || n <= 1 << 63
    }
}

/// Check that `body` is a canonical payload object; its top-level claim slices.
fn check_canonical(body: &[u8]) -> Option<Top<'_>> {
    std::str::from_utf8(body).ok()?;
    let mut c = Checker { b: body, i: 0 };
    let mut top = Top::default();
    if c.peek() != Some(b'{') || !c.object(0, Some(&mut top)) || c.i != body.len() {
        return None;
    }
    Some(top)
}

/// Whether no item repeats (audiences are at most [`MAX_AUD`] long, so pairwise is fine).
pub fn distinct<T: PartialEq>(items: impl Iterator<Item = T> + Clone) -> bool {
    items
        .clone()
        .enumerate()
        .all(|(i, a)| items.clone().skip(i + 1).all(|b| a != b))
}

fn id_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= MAX_ID_BYTES
}

/// The four claims every payload carries, read from a payload object: `(iss, aud, iat, ttl_s)`; `None` when one is
/// missing or mistyped, or the payload has a `kid` or `kind` key.
fn claims(m: &Map<String, Value>) -> Option<(&str, &[Value], i64, u64)> {
    if m.contains_key("kid") || m.contains_key("kind") {
        return None;
    }
    let iss = m.get("iss")?.as_str().filter(|s| id_ok(s))?;
    let aud = m.get("aud")?.as_array()?;
    let aud_ok = !aud.is_empty()
        && aud.len() <= MAX_AUD
        && aud.iter().all(|a| a.as_str().is_some_and(id_ok))
        && distinct(aud.iter().map(|a| a.as_str()));
    if !aud_ok {
        return None;
    }
    let iat = m.get("iat")?.as_i64().filter(|i| *i >= 0)?;
    let ttl = m.get("ttl_s")?.as_u64().filter(|t| *t >= 1)?;
    Some((iss, aud.as_slice(), iat, ttl))
}

/// The claims of a checked payload, read from their raw slices (small values; the rest is never parsed here).
fn top_claims(top: &Top) -> Option<Map<String, Value>> {
    if top.reserved {
        return None;
    }
    let mut m = Map::new();
    for (k, raw) in [
        ("iss", top.iss),
        ("aud", top.aud),
        ("iat", top.iat),
        ("ttl_s", top.ttl_s),
    ] {
        m.insert(k.to_string(), serde_json::from_slice(raw?).ok()?);
    }
    Some(m)
}

/// Sign `payload` as a `kind` token under `key`, whose id must be `kid`. Deterministic (Ed25519): the same key, kind
/// and payload always give the same token.
pub fn sign(key: &SigningKey, kid: &str, kind: Kind, payload: &Value) -> Result<String, SignError> {
    if kid != key.kid {
        return Err(SignError::KidMismatch);
    }
    if kind.jws_typ().is_some() {
        return Err(SignError::InvalidPayload);
    }
    let m = payload.as_object().ok_or(SignError::InvalidPayload)?;
    claims(m).ok_or(SignError::InvalidPayload)?;
    let body = canonical(payload).ok_or(SignError::InvalidPayload)?;
    if body.len() > MAX_PAYLOAD_BYTES {
        return Err(SignError::TooLarge);
    }
    let prefix = format!("{TOKEN_TAG}.{}.{}.", kind.as_str(), key.kid);
    let mut msg = Vec::with_capacity(prefix.len() + body.len());
    msg.extend_from_slice(prefix.as_bytes());
    msg.extend_from_slice(body.as_bytes());
    let sig = key.pair.sign(&msg);
    Ok(format!(
        "{prefix}{}.{}",
        URL_SAFE_NO_PAD.encode(body.as_bytes()),
        URL_SAFE_NO_PAD.encode(sig.as_ref())
    ))
}

/// Verify `token` against the host's live `keys` and its expectation (order in the module docs).
pub fn verify(token: &str, keys: &[VerifyKey], expect: &Expect) -> Result<Verified, Refuse> {
    use Refuse::InvalidBundle;
    if token.len() > MAX_TOKEN_BYTES {
        return Err(InvalidBundle);
    }
    let mut parts = token.split('.');
    let (Some(TOKEN_TAG), Some(kind), Some(kid), Some(body_b64), Some(sig_b64), None) = (
        parts.next(),
        parts.next(),
        parts.next(),
        parts.next(),
        parts.next(),
        parts.next(),
    ) else {
        return Err(InvalidBundle);
    };
    let kind = Kind::parse(kind).ok_or(InvalidBundle)?;
    if !kid_shape(kid) {
        return Err(InvalidBundle);
    }
    let key = keys
        .iter()
        .find(|k| k.kid == kid)
        .ok_or(Refuse::UnknownKey)?;
    let sig = URL_SAFE_NO_PAD.decode(sig_b64).map_err(|_| InvalidBundle)?;
    if sig.len() != 64 {
        return Err(InvalidBundle);
    }
    // The signed message: the header as it appears in the token (`ccrt1.<kind>.<kid>.`), then the decoded payload.
    let prefix_len = token.len() - body_b64.len() - sig_b64.len() - 1;
    if body_b64.len() / 4 * 3 > MAX_PAYLOAD_BYTES {
        return Err(InvalidBundle);
    }
    // Room for an answer's envelope too ([`Verified::payload`] keeps this buffer), so a host that wraps the payload
    // in its answer does not copy 512 KiB into a fresh allocation.
    let mut msg = Vec::with_capacity(prefix_len + body_b64.len() / 4 * 3 + 3 + ANSWER_ROOM);
    msg.extend_from_slice(token.as_bytes().get(..prefix_len).ok_or(InvalidBundle)?);
    URL_SAFE_NO_PAD
        .decode_vec(body_b64, &mut msg)
        .map_err(|_| InvalidBundle)?;
    if msg.len() - prefix_len > MAX_PAYLOAD_BYTES {
        return Err(InvalidBundle);
    }
    UnparsedPublicKey::new(&ED25519, &key.public)
        .verify(&msg, &sig)
        .map_err(|_| InvalidBundle)?;
    // Authentic from here on.
    if kind != expect.kind {
        return Err(Refuse::WrongKind);
    }
    msg.drain(..prefix_len);
    let body = msg;
    let top = check_canonical(&body).ok_or(InvalidBundle)?;
    let m = top_claims(&top).ok_or(InvalidBundle)?;
    let (iss, aud, iat, ttl) = claims(&m).ok_or(InvalidBundle)?;
    if iss != expect.iss {
        return Err(Refuse::WrongIssuer);
    }
    // Both sides hold distinct ids (checked), so equal sizes and inclusion mean equal sets.
    if aud.len() != expect.aud.len()
        || !aud
            .iter()
            .all(|a| expect.aud.iter().any(|e| a.as_str() == Some(e.as_str())))
    {
        return Err(Refuse::WrongAudience);
    }
    let mut ttl_s = ttl.min(MAX_TTL_SECONDS);
    if let Some(now) = expect.now_server {
        if now.abs_diff(iat) > IAT_WINDOW_SECONDS {
            return Err(Refuse::BundleExpired);
        }
        // The life already spent at the server's clock is not granted again (a future iat has age 0).
        let age = if now > iat { now.abs_diff(iat) } else { 0 };
        ttl_s = ttl_s.saturating_sub(age);
        if ttl_s == 0 {
            return Err(Refuse::BundleExpired);
        }
    }
    // UTF-8 was checked with the canonical form.
    let payload = String::from_utf8(body).map_err(|_| InvalidBundle)?;
    Ok(Verified { payload, ttl_s })
}

/// The JWS `typ` of [`Kind::A2aDelegation`].
pub const DELEGATION_TYP: &str = "cc-a2a-delegation+jwt";
/// The JWS `typ` of [`Kind::A2aCard`] (A2A §8.4).
pub const CARD_TYP: &str = "JOSE";

/// Why a JWS signature is refused (before anything it signs is read).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JwsRefuse {
    /// The protected header is not exactly the one [`jws_protected`] writes for the expected kind, a part is not
    /// strict base64url, or the signature is not 64 bytes.
    Malformed,
    /// The header names a key id the host does not hold.
    UnknownKey,
    /// The Ed25519 signature does not hold.
    BadSignature,
}

/// The protected header of a JWS kind, as signed: `{"alg":"EdDSA","kid":"<kid>","typ":"<typ>"}` (keys sorted, no
/// whitespace; a key id holds no character that needs escaping). `None` for a `ccrt1` kind or a malformed kid.
pub fn jws_protected(kind: Kind, kid: &str) -> Option<String> {
    let typ = kind.jws_typ()?;
    kid_shape(kid).then(|| format!(r#"{{"alg":"EdDSA","kid":"{kid}","typ":"{typ}"}}"#))
}

/// The key id a protected header (base64url, as it appears in the JWS) names, when the header is exactly
/// [`jws_protected`] of `kind` for some well-formed kid. No JSON is parsed: the decoded bytes are matched against
/// the one header this crate writes, so a header with another `alg`, a `crit`, an extra member, whitespace or another
/// key order is [`JwsRefuse::Malformed`].
pub fn jws_kid(protected_b64: &str, kind: Kind) -> Result<String, JwsRefuse> {
    let typ = kind.jws_typ().ok_or(JwsRefuse::Malformed)?;
    if protected_b64.len() > 4 * (MAX_KID_BYTES + 64) {
        return Err(JwsRefuse::Malformed);
    }
    let bytes = URL_SAFE_NO_PAD
        .decode(protected_b64)
        .map_err(|_| JwsRefuse::Malformed)?;
    let text = std::str::from_utf8(&bytes).map_err(|_| JwsRefuse::Malformed)?;
    let suffix = format!(r#"","typ":"{typ}"}}"#);
    let kid = text
        .strip_prefix(r#"{"alg":"EdDSA","kid":""#)
        .and_then(|t| t.strip_suffix(suffix.as_str()))
        .filter(|k| kid_shape(k))
        .ok_or(JwsRefuse::Malformed)?;
    Ok(kid.to_string())
}

/// Sign `payload` as a JWS of `kind` under `key`: `(protected_b64, signature_b64)`, the signature over the JWS signing
/// input `protected_b64 || "." || base64url(payload)` (RFC 7515 §5.1). Deterministic. `None` for a `ccrt1` kind.
pub fn jws_sign(key: &SigningKey, kind: Kind, payload: &[u8]) -> Option<(String, String)> {
    let protected = URL_SAFE_NO_PAD.encode(jws_protected(kind, &key.kid)?);
    let input = format!("{protected}.{}", URL_SAFE_NO_PAD.encode(payload));
    let sig = key.pair.sign(input.as_bytes());
    Some((protected, URL_SAFE_NO_PAD.encode(sig.as_ref())))
}

/// Check a JWS signature of `kind`: the protected header must be exactly [`jws_protected`] (see [`jws_kid`]), its key
/// id one of `keys`, and the Ed25519 signature must hold over `protected_b64 || "." || payload_b64`. Answers the key
/// id. Nothing the JWS signs is parsed here; a caller reads the payload only after this answers `Ok`.
pub fn jws_verify(
    protected_b64: &str,
    payload_b64: &str,
    signature_b64: &str,
    kind: Kind,
    keys: &[VerifyKey],
) -> Result<String, JwsRefuse> {
    let kid = jws_kid(protected_b64, kind)?;
    let key = keys
        .iter()
        .find(|k| k.kid == kid)
        .ok_or(JwsRefuse::UnknownKey)?;
    if signature_b64.len() != 86 {
        return Err(JwsRefuse::Malformed);
    }
    let sig = URL_SAFE_NO_PAD
        .decode(signature_b64)
        .map_err(|_| JwsRefuse::Malformed)?;
    if sig.len() != 64 {
        return Err(JwsRefuse::Malformed);
    }
    let mut input = Vec::with_capacity(protected_b64.len() + 1 + payload_b64.len());
    input.extend_from_slice(protected_b64.as_bytes());
    input.push(b'.');
    input.extend_from_slice(payload_b64.as_bytes());
    UnparsedPublicKey::new(&ED25519, &key.public)
        .verify(&input, &sig)
        .map_err(|_| JwsRefuse::BadSignature)?;
    Ok(kid)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn key() -> SigningKey {
        SigningKey::from_seed(&[1u8; 32]).unwrap()
    }

    fn payload() -> Value {
        json!({"iss": "i", "aud": ["a"], "iat": 100, "ttl_s": 60})
    }

    fn vkey(k: &SigningKey) -> VerifyKey {
        VerifyKey::from_public(*k.public())
    }

    #[test]
    fn a_verify_key_is_filed_only_under_its_own_id() {
        let k = key();
        let b64 = STANDARD.encode(k.public());
        assert_eq!(VerifyKey::from_b64(k.kid(), &b64), Some(vkey(&k)));
        assert_eq!(VerifyKey::from_b64("rk_0000000000000000", &b64), None);
        assert_eq!(
            VerifyKey::from_b64(k.kid(), &STANDARD.encode([0u8; 31])),
            None
        );
    }

    /// A bundle token over `body` exactly as given (no canonical check), signed as [`sign`] signs.
    fn raw_token(k: &SigningKey, kid: &str, body: &[u8]) -> String {
        let prefix = format!("{TOKEN_TAG}.bundle.{kid}.");
        let mut msg = prefix.as_bytes().to_vec();
        msg.extend_from_slice(body);
        format!(
            "{prefix}{}.{}",
            URL_SAFE_NO_PAD.encode(body),
            URL_SAFE_NO_PAD.encode(k.pair.sign(&msg).as_ref())
        )
    }

    #[test]
    fn the_checker_accepts_exactly_what_canonical_writes() {
        let k = key();
        let aud = vec!["a".to_string()];
        let mut p = payload();
        p["x"] = json!({"": [0, -1, 1, i64::MIN, u64::MAX, true, false, null, {}, []],
            "\u{1}\u{8}\t\n\u{b}\u{c}\r\u{1f}\u{7f}\"\\/é中😀": "\u{0}é", "a\u{1}": 1, "a": {"b": {"c": [[[]]]}}});
        let body = canonical(&p).unwrap();
        let t = raw_token(&k, k.kid(), body.as_bytes());
        assert_eq!(sign(&k, k.kid(), Kind::Bundle, &p).unwrap(), t);
        let v = verify(&t, &[vkey(&k)], &expect(&aud)).unwrap();
        assert_eq!(v.payload, body);
        assert_eq!(serde_json::from_str::<Value>(&v.payload).unwrap(), p);
        // The deepest nesting either side accepts is the same.
        let mut deep = json!(1);
        for _ in 0..MAX_DEPTH - 1 {
            deep = json!([deep]);
        }
        p["x"] = deep.clone();
        assert!(sign(&k, k.kid(), Kind::Bundle, &p).is_ok());
        p["x"] = json!([deep]);
        assert_eq!(
            sign(&k, k.kid(), Kind::Bundle, &p),
            Err(SignError::InvalidPayload)
        );
        let body = canonical(&json!({"aud": ["a"], "iat": 100, "iss": "i", "ttl_s": 1})).unwrap();
        let nest = |n: usize| {
            format!(
                "{},\"zz\":{}1{}}}",
                body.strip_suffix('}').unwrap_or_default(),
                "[".repeat(n),
                "]".repeat(n)
            )
        };
        for (n, want) in [(MAX_DEPTH - 1, true), (MAX_DEPTH, false)] {
            let b = nest(n);
            let t = raw_token(&k, k.kid(), b.as_bytes());
            assert_eq!(verify(&t, &[vkey(&k)], &expect(&aud)).is_ok(), want, "{n}");
        }
    }

    fn expect(aud: &[String]) -> Expect<'_> {
        Expect {
            kind: Kind::Bundle,
            iss: "i",
            aud,
            now_server: Some(100),
        }
    }

    #[test]
    fn sign_then_verify() {
        let k = key();
        let t = sign(&k, k.kid(), Kind::Bundle, &payload()).unwrap();
        let aud = vec!["a".to_string()];
        let v = verify(&t, &[vkey(&k)], &expect(&aud)).unwrap();
        assert_eq!(v.payload, canonical(&payload()).unwrap());
        assert_eq!(v.ttl_s, 60);
    }

    #[test]
    fn a_payload_over_512_kib_is_not_signed() {
        let k = key();
        let mut p = payload();
        p["pad"] = Value::String("x".repeat(MAX_PAYLOAD_BYTES));
        assert_eq!(
            sign(&k, k.kid(), Kind::Bundle, &p),
            Err(SignError::TooLarge)
        );
    }

    #[test]
    fn a_signed_payload_over_512_kib_is_refused() {
        // Signed directly (the signer refuses to make one): the verifier must refuse it on its own.
        let k = key();
        let mut p = payload();
        p["pad"] = Value::String("x".repeat(MAX_PAYLOAD_BYTES - 40));
        let body = canonical(&p).unwrap();
        assert!(body.len() > MAX_PAYLOAD_BYTES);
        let t = raw_token(&k, "a", body.as_bytes());
        assert!(t.len() <= MAX_TOKEN_BYTES);
        let vk = VerifyKey {
            kid: "a".into(),
            public: *k.public(),
        };
        let aud = vec!["a".to_string()];
        assert_eq!(verify(&t, &[vk], &expect(&aud)), Err(Refuse::InvalidBundle));
    }

    #[test]
    fn the_largest_payload_fits_the_largest_token() {
        let k = key();
        let mut p = payload();
        let base = canonical(&p).unwrap().len() + r#","pad":"""#.len();
        p["pad"] = Value::String("x".repeat(MAX_PAYLOAD_BYTES - base));
        let t = sign(&k, k.kid(), Kind::Bundle, &p).unwrap();
        assert!(t.len() <= MAX_TOKEN_BYTES);
        let aud = vec!["a".to_string()];
        assert!(verify(&t, &[vkey(&k)], &expect(&aud)).is_ok());
    }

    #[test]
    fn deep_and_odd_input_never_panics() {
        let k = key();
        let aud = vec!["a".to_string()];
        for body in [
            format!("{}{}", "[".repeat(10_000), "]".repeat(10_000)),
            format!(
                r#"{{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":{}{}}}"#,
                "[".repeat(10_000),
                "]".repeat(10_000)
            ),
            format!(
                r#"{{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":{}1{}}}"#,
                "{\"a\":".repeat(200),
                "}".repeat(200)
            ),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":"\u00"}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":"\"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":tru"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":99999999999999999999}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":-9223372036854775809}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":01}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":"\u001F"}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":"\u000a"}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"x":"\/"}"#.to_string(),
            r#"{"aud":["a"],"iat":1,"iss":"i","ttl_s":1,"b":1,"a":2}"#.to_string(),
            "{".to_string(),
            String::new(),
        ] {
            let t = raw_token(&k, k.kid(), body.as_bytes());
            assert_eq!(
                verify(&t, &[vkey(&k)], &expect(&aud)),
                Err(Refuse::InvalidBundle),
                "{body:.80}"
            );
        }
        for t in [
            "....",
            "ccrt1.....",
            "ccrt1.bundle.é.x.y",
            "\u{0}",
            "ccrt1.lease.rk_.x.é",
        ] {
            assert!(verify(t, &[vkey(&k)], &expect(&aud)).is_err());
        }
    }

    #[test]
    fn jws_kinds_are_separated_and_never_ccrt1() {
        let k = key();
        assert_eq!(
            sign(&k, k.kid(), Kind::A2aDelegation, &payload()),
            Err(SignError::InvalidPayload)
        );
        assert_eq!(jws_protected(Kind::Bundle, k.kid()), None);
        let (p, s) = jws_sign(&k, Kind::A2aDelegation, b"{}").unwrap();
        let body = URL_SAFE_NO_PAD.encode(b"{}");
        let keys = [vkey(&k)];
        assert_eq!(
            jws_verify(&p, &body, &s, Kind::A2aDelegation, &keys).as_deref(),
            Ok(k.kid())
        );
        // A delegation signature is not a card signature, and the reverse.
        assert_eq!(
            jws_verify(&p, &body, &s, Kind::A2aCard, &keys),
            Err(JwsRefuse::Malformed)
        );
        let (pc, sc) = jws_sign(&k, Kind::A2aCard, b"{}").unwrap();
        assert_eq!(
            jws_verify(&pc, &body, &sc, Kind::A2aDelegation, &keys),
            Err(JwsRefuse::Malformed)
        );
        let other = URL_SAFE_NO_PAD.encode(b"{ }");
        assert_eq!(
            jws_verify(&p, &other, &s, Kind::A2aDelegation, &keys),
            Err(JwsRefuse::BadSignature)
        );
        assert_eq!(
            jws_verify(&p, &body, &s, Kind::A2aDelegation, &[]),
            Err(JwsRefuse::UnknownKey)
        );
        // A contract 4 request cannot name a JWS kind.
        for name in [r#""a2a_delegation""#, r#""a2adelegation""#, r#""a2acard""#] {
            assert!(serde_json::from_str::<Kind>(name).is_err(), "{name}");
        }
    }

    #[test]
    fn kids_are_derived_and_shaped() {
        let k = key();
        assert!(k.kid().starts_with("rk_") && k.kid().len() == 19 && kid_shape(k.kid()));
        assert!(!kid_shape("") && !kid_shape("a.b") && !kid_shape(&"a".repeat(65)));
        assert_eq!(
            sign(&k, "rk_0000000000000000", Kind::Lease, &payload()),
            Err(SignError::KidMismatch)
        );
    }
}
