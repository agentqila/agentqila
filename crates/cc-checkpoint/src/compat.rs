//! The compiler compatibility fingerprint (CR7) and the per-conversation header.
//!
//! Pins are only meaningful for the compiler that made them: any change that can alter an output (crate version,
//! `PIPELINE_REVISION`, the dictionary and shorthand tables, the gain-gate settings) changes the fingerprint, and a
//! book refuses pins recorded under another one. The parts are assembled by `cc-compiler` (Task 3); this module only
//! hashes them. The fingerprint is an unkeyed hash of compiler metadata, never of content.

use crate::digest::{to_hex, Digest};
use crate::Error;

/// The domain string that starts every compat fingerprint.
pub const COMPAT_DOMAIN: &str = "cc-checkpoint/1";

/// A 128-bit compiler compatibility fingerprint.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Compat(pub [u8; 16]);

impl Compat {
    /// `BLAKE3(field("cc-checkpoint/1") ‖ field(part)…)` truncated to 16 bytes, where `field(x)` is `x`'s length as a
    /// little-endian `u64` followed by `x`, so the parts are unambiguous.
    pub fn from_parts(parts: &[&[u8]]) -> Compat {
        let mut h = blake3::Hasher::new();
        let mut field = |x: &[u8]| {
            h.update(&(x.len() as u64).to_le_bytes());
            h.update(x);
        };
        field(COMPAT_DOMAIN.as_bytes());
        for p in parts {
            field(p);
        }
        let mut out = [0u8; 16];
        out.copy_from_slice(&h.finalize().as_bytes()[..16]);
        Compat(out)
    }

    /// Lower-case hex, as shown in `/__cc_status.checkpoint.compat`.
    pub fn to_hex(&self) -> String {
        to_hex(&self.0)
    }

    /// A fingerprint from exactly 32 hex characters, else [`Error::BadDigest`].
    pub fn from_hex(hex: &str) -> Result<Compat, Error> {
        crate::digest::digest_from_hex(hex).map(Compat)
    }
}

/// The longest accepted workspace id, in bytes.
pub const MAX_WORKSPACE: usize = 256;

/// Check a workspace id for a header: at most [`MAX_WORKSPACE`] bytes, no control characters.
pub fn validate_workspace(ws: &str) -> Result<(), Error> {
    if ws.len() > MAX_WORKSPACE || ws.chars().any(char::is_control) {
        return Err(Error::BadWorkspace);
    }
    Ok(())
}

/// What a store keeps per conversation besides its pins (no content: the scope id is a keyed digest, the workspace
/// an id, the times seconds).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScopeHeader {
    /// The conversation's scope id ([`crate::scope_id`]).
    pub scope_id: Digest,
    /// The workspace id (`""` in local mode), for row-level isolation in shared stores.
    pub workspace: String,
    /// The compat fingerprint the pins were made under.
    pub compat: Compat,
    /// The conversation's last request, in seconds.
    pub last_used: u32,
    /// When the conversation's pins expire (`last_used` + TTL), in seconds.
    pub expires: u32,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_part_and_its_framing_counts() {
        let a = Compat::from_parts(&[b"0.2.0", b"1"]);
        assert_eq!(a, Compat::from_parts(&[b"0.2.0", b"1"]));
        assert_ne!(a, Compat::from_parts(&[b"0.2.0", b"2"]));
        assert_ne!(a, Compat::from_parts(&[b"0.2.01"]));
        assert_ne!(a, Compat::from_parts(&[b"0.2.0", b"1", b""]));
        assert_eq!(Compat::from_hex(&a.to_hex()).unwrap(), a);
    }

    #[test]
    fn workspace_ids_are_bounded() {
        assert!(validate_workspace("").is_ok());
        assert!(validate_workspace("ws_123").is_ok());
        assert_eq!(validate_workspace("a\nb"), Err(Error::BadWorkspace));
        assert_eq!(
            validate_workspace(&"w".repeat(MAX_WORKSPACE + 1)),
            Err(Error::BadWorkspace)
        );
    }
}
