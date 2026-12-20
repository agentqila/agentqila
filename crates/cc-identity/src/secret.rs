//! Secret checks: a presented secret against its stored SHA-256 hash, in constant time.
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

fn nibble(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        _ => None,
    }
}

/// The 32 bytes of a lowercase SHA-256 hex digest (`None` unless exactly 64 of `0-9a-f`).
fn decode_hash(hash: &str) -> Option<[u8; 32]> {
    let b = hash.as_bytes();
    if b.len() != 64 {
        return None;
    }
    let mut out = [0u8; 32];
    for (i, pair) in b.chunks_exact(2).enumerate() {
        out[i] = (nibble(pair[0])? << 4) | nibble(pair[1])?;
    }
    Some(out)
}

/// Whether SHA-256(`secret`) equals `hash` (lowercase hex). A malformed hash never matches.
pub fn secret_check(secret: &str, hash: &str) -> bool {
    let Some(want) = decode_hash(hash) else {
        return false;
    };
    let got: [u8; 32] = Sha256::digest(secret.as_bytes()).into();
    bool::from(got.ct_eq(&want))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn known_digest() {
        let empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
        assert!(secret_check("", empty));
        assert!(!secret_check("x", empty));
        assert!(!secret_check("", &empty.to_uppercase()));
    }
}
