//! The per-install checkpoint key (CR5): 32 bytes, given as 64 hex characters.
//!
//! The key never leaves memory: [`Key`] has no `Display`, its `Debug` shows only the [`Key::fingerprint`], and the
//! bytes are overwritten when it is dropped (best effort: copies the allocator or the OS made are out of reach).

use crate::Error;
use std::fmt;

/// The 32-byte BLAKE3 key behind every digest of the checkpoint. Loading and creating the key file is the host's
/// job; this type only parses it and hashes with it.
#[derive(Clone)]
pub struct Key([u8; 32]);

impl Key {
    /// A key from raw bytes.
    pub fn from_bytes(bytes: [u8; 32]) -> Key {
        Key(bytes)
    }

    /// A key from exactly 64 hex characters (either case); surrounding ASCII whitespace, such as a key file's final
    /// newline, is ignored. Anything else is [`Error::BadKey`]; the error never echoes the input.
    pub fn from_hex(hex: &str) -> Result<Key, Error> {
        let hex = hex.trim_matches(|c: char| c.is_ascii_whitespace());
        let b = hex.as_bytes();
        if b.len() != 64 {
            return Err(Error::BadKey);
        }
        let mut out = [0u8; 32];
        for (i, pair) in b.chunks_exact(2).enumerate() {
            let hi = hex_val(pair[0]).ok_or(Error::BadKey)?;
            let lo = hex_val(pair[1]).ok_or(Error::BadKey)?;
            out[i] = (hi << 4) | lo;
        }
        Ok(Key(out))
    }

    /// The 8-hex-character fingerprint shown in status: the first 4 bytes of the keyed digest of the domain `"fp"`.
    /// It identifies which key is loaded (replicas must agree) without revealing it.
    pub fn fingerprint(&self) -> String {
        crate::digest::to_hex(&self.keyed("fp", &[])[..4])
    }

    /// The keyed, domain-separated digest of `parts`: BLAKE3 keyed with this key over `field(domain)` followed by
    /// `field(part)` for each part, where `field(x)` is `x`'s length as a little-endian `u64` and then `x`. The
    /// length prefixes make every sequence of parts unambiguous. Truncated to 16 bytes (CR4).
    pub(crate) fn keyed(&self, domain: &str, parts: &[&[u8]]) -> [u8; 16] {
        let mut h = blake3::Hasher::new_keyed(&self.0);
        let mut field = |x: &[u8]| {
            h.update(&(x.len() as u64).to_le_bytes());
            h.update(x);
        };
        field(domain.as_bytes());
        for p in parts {
            field(p);
        }
        let mut out = [0u8; 16];
        out.copy_from_slice(&h.finalize().as_bytes()[..16]);
        out
    }
}

impl fmt::Debug for Key {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Key(fp={}, redacted)", self.fingerprint())
    }
}

impl Drop for Key {
    fn drop(&mut self) {
        self.0 = [0u8; 32];
        std::hint::black_box(&self.0);
    }
}

fn hex_val(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        b'A'..=b'F' => Some(c - b'A' + 10),
        _ => None,
    }
}

pub(crate) fn parse_hex<const N: usize>(hex: &str) -> Option<[u8; N]> {
    let b = hex.as_bytes();
    if b.len() != 2 * N {
        return None;
    }
    let mut out = [0u8; N];
    for (i, pair) in b.chunks_exact(2).enumerate() {
        out[i] = (hex_val(pair[0])? << 4) | hex_val(pair[1])?;
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEX: &str = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";

    #[test]
    fn parses_64_hex_either_case_and_trims_whitespace() {
        let a = Key::from_hex(HEX).unwrap();
        let b = Key::from_hex(&format!("  {}\n", HEX.to_uppercase())).unwrap();
        assert_eq!(a.fingerprint(), b.fingerprint());
        assert_eq!(a.fingerprint().len(), 8);
    }

    #[test]
    fn refuses_wrong_length_and_non_hex() {
        for bad in [
            "",
            "00",
            &HEX[..63],
            &format!("{HEX}00"),
            &format!("{}zz", &HEX[..62]),
            "é".repeat(32).as_str(),
        ] {
            assert_eq!(Key::from_hex(bad).unwrap_err(), Error::BadKey, "{bad:?}");
        }
    }

    #[test]
    fn debug_never_shows_the_key() {
        let k = Key::from_hex(HEX).unwrap();
        let s = format!("{k:?} {k:#?}");
        assert!(!s.contains(HEX) && !s.contains("0102030405"), "{s}");
        assert!(s.contains(&k.fingerprint()));
    }

    #[test]
    fn different_keys_different_fingerprints() {
        let a = Key::from_bytes([1; 32]);
        let b = Key::from_bytes([2; 32]);
        assert_ne!(a.fingerprint(), b.fingerprint());
    }
}
