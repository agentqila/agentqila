//! Single-use values across replicas (SO15): gateway nonces, hop markers and governed handoff package ids (C3 R4
//! AG25).
//!
//! The host checks its local set first (a local replay never reaches the database), then inserts the value's keyed
//! digest into the shared table (`INSERT … ON CONFLICT DO NOTHING RETURNING 1`, 250 ms statement timeout) and maps
//! the outcome with [`decide`]: only a row this replica inserted admits; a conflict is a replay; an error or a
//! timeout is `unavailable` (503 `attribution_unavailable`, never admit). The stored value is [`digest`]: BLAKE3
//! keyed with the install single-use key over the domain `"single-use"`, the kind and the value, length-framed and
//! truncated to 16 bytes, so no raw nonce is at rest.
use crate::Error;
use serde::{Deserialize, Serialize};

/// What the shared insert did.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Shared {
    /// The row was inserted by this call.
    Inserted,
    /// A row with this digest already existed (another replica, or an earlier request, used the value).
    Conflict,
    /// The insert failed.
    Error,
    /// The insert did not finish within its deadline.
    Timeout,
    /// No shared store is configured (local mode, one process): the local set is the only authority. A host with a
    /// shared store never passes this.
    Skipped,
}

/// The admission outcome.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Outcome {
    /// First use: admit.
    Admit,
    /// Seen before: refuse as a replay.
    Replay,
    /// The shared store could not say: refuse (503 `attribution_unavailable`), never admit.
    Unavailable,
}

/// The single-use rule: a local hit is a replay whatever the store said; otherwise the shared outcome decides.
pub fn decide(local_hit: bool, shared: Shared) -> Outcome {
    if local_hit {
        return Outcome::Replay;
    }
    match shared {
        Shared::Inserted | Shared::Skipped => Outcome::Admit,
        Shared::Conflict => Outcome::Replay,
        Shared::Error | Shared::Timeout => Outcome::Unavailable,
    }
}

/// The kinds of single-use values.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    /// A gateway assertion nonce.
    Nonce,
    /// A hop marker.
    Hop,
    /// A governed handoff package id imported at the A2A gateway (C3 R4 AG25): a package is imported once.
    Handoff,
}

impl Kind {
    /// The kind's name (the table's `kind` column).
    pub fn as_str(&self) -> &'static str {
        match self {
            Kind::Nonce => "nonce",
            Kind::Hop => "hop",
            Kind::Handoff => "handoff",
        }
    }

    /// The kind named `s`, else [`Error::BadKind`].
    pub fn parse(s: &str) -> Result<Kind, Error> {
        match s {
            "nonce" => Ok(Kind::Nonce),
            "hop" => Ok(Kind::Hop),
            "handoff" => Ok(Kind::Handoff),
            _ => Err(Error::BadKind),
        }
    }
}

/// A 32-byte single-use key from exactly 64 hex characters (either case; surrounding ASCII whitespace ignored), else
/// [`Error::BadSecret`] (the error never echoes the input).
pub fn key_from_hex(hex: &str) -> Result<[u8; 32], Error> {
    let b = hex.trim_matches(|c: char| c.is_ascii_whitespace()).as_bytes();
    if b.len() != 64 {
        return Err(Error::BadSecret);
    }
    let mut out = [0u8; 32];
    for (i, pair) in b.chunks_exact(2).enumerate() {
        let hi = hex_val(pair[0]).ok_or(Error::BadSecret)?;
        let lo = hex_val(pair[1]).ok_or(Error::BadSecret)?;
        out[i] = (hi << 4) | lo;
    }
    Ok(out)
}

fn hex_val(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        b'A'..=b'F' => Some(c - b'A' + 10),
        _ => None,
    }
}

/// Lower-case hex of `bytes`.
pub fn to_hex(bytes: &[u8]) -> String {
    const H: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push(H[usize::from(b >> 4)] as char);
        s.push(H[usize::from(b & 15)] as char);
    }
    s
}

/// BLAKE3 keyed with `key` over `field(x)` for each part, where `field(x)` is `x`'s length as a little-endian `u64`
/// and then `x` (the framing of `cc-checkpoint`): every sequence of parts is unambiguous.
fn keyed(key: &[u8; 32], parts: &[&[u8]]) -> [u8; 32] {
    let mut h = blake3::Hasher::new_keyed(key);
    for p in parts {
        h.update(&(p.len() as u64).to_le_bytes());
        h.update(p);
    }
    *h.finalize().as_bytes()
}

/// The stored digest of a single-use value: `keyed(key, "single-use", kind, value)` truncated to 16 bytes.
pub fn digest(key: &[u8; 32], kind: Kind, value: &[u8]) -> [u8; 16] {
    let full = keyed(key, &[b"single-use", kind.as_str().as_bytes(), value]);
    let mut out = [0u8; 16];
    out.copy_from_slice(&full[..16]);
    out
}

/// The single-use key derived from the checkpoint key when `CC_SINGLE_USE_KEY` is not set: the full 32 bytes of
/// `keyed(checkpoint_key, "single-use-key")` (a domain no checkpoint digest uses), the same on every replica that
/// shares the checkpoint key.
pub fn derive_key(checkpoint_key: &[u8; 32]) -> [u8; 32] {
    keyed(checkpoint_key, &[b"single-use-key"])
}

/// The key's 8-hex-character fingerprint for replica state (SO27): the first 4 bytes of `keyed(key, "fp")`. It
/// tells whether replicas agree without revealing the key.
pub fn fingerprint(key: &[u8; 32]) -> String {
    to_hex(&keyed(key, &[b"fp"])[..4])
}

/// The conversation id a trace row carries in shared mode (C3 R3 SO24): 16 hex characters of
/// `keyed(key, "trace-conversation", workspace, conversation)`. The conversation key is an unkeyed digest of the
/// first message, so it is never stored as is; keyed by the workspace, two workspaces with the same first message
/// get different ids, and every replica sharing the key gives one conversation the same id.
pub fn conversation_digest(key: &[u8; 32], workspace: &str, conversation: &str) -> String {
    to_hex(&keyed(key, &[b"trace-conversation", workspace.as_bytes(), conversation.as_bytes()])[..8])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn conversation_digest_is_keyed_by_key_and_workspace() {
        let (k1, k2) = ([1u8; 32], [2u8; 32]);
        let a = conversation_digest(&k1, "ws_a", "0123456789abcdef");
        assert_eq!(a.len(), 16);
        assert!(a.bytes().all(|c| c.is_ascii_hexdigit()));
        assert_eq!(a, conversation_digest(&k1, "ws_a", "0123456789abcdef"));
        assert_ne!(a, conversation_digest(&k1, "ws_b", "0123456789abcdef"));
        assert_ne!(a, conversation_digest(&k2, "ws_a", "0123456789abcdef"));
        assert_ne!(a, "0123456789abcdef");
        // framed parts: moving bytes between workspace and conversation changes the id
        assert_ne!(conversation_digest(&k1, "ab", "c"), conversation_digest(&k1, "a", "bc"));
    }

    #[test]
    fn the_handoff_kind_has_its_own_digests() {
        let k = [3u8; 32];
        assert_eq!(Kind::parse("handoff").unwrap(), Kind::Handoff);
        assert_eq!(Kind::Handoff.as_str(), "handoff");
        assert!(Kind::Handoff.as_str().len() <= 8, "cc_single_use.kind is VARCHAR(8)");
        assert_ne!(digest(&k, Kind::Handoff, b"pkg-1"), digest(&k, Kind::Nonce, b"pkg-1"));
        assert!(Kind::parse("Handoff").is_err());
    }
}
