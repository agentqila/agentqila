//! HMAC-SHA256 pseudonyms (RFC 2104 over sha2): a correlation id leaves only as the first 16 hex characters of
//! HMAC-SHA256(key, id). The key never leaves the host.
use sha2::{Digest, Sha256};

/// Hex characters kept from the MAC.
pub const PSEUDONYM_HEX: usize = 16;

/// The only accepted pseudonym key length, in bytes ([`crate::guard::ExportGuard::new`] treats any other as no key).
pub const KEY_LEN: usize = 32;

/// HMAC-SHA256 of `msg` under `key`. Crate-private: hosts reach pseudonyms only through
/// [`crate::guard::ExportGuard`], which enforces [`KEY_LEN`].
pub(crate) fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut block = [0u8; 64];
    if key.len() > 64 {
        block[..32].copy_from_slice(&Sha256::digest(key));
    } else {
        block[..key.len()].copy_from_slice(key);
    }
    let mut inner = Sha256::new();
    inner.update(block.map(|b| b ^ 0x36));
    inner.update(msg);
    let mut outer = Sha256::new();
    outer.update(block.map(|b| b ^ 0x5c));
    outer.update(inner.finalize());
    outer.finalize().into()
}

/// The pseudonym of `value`: 16 lowercase hex characters.
pub(crate) fn pseudonym(key: &[u8], value: &str) -> String {
    hmac_sha256(key, value.as_bytes()).iter().map(|b| format!("{b:02x}")).collect::<String>()[..PSEUDONYM_HEX].to_string()
}

/// HKDF-SHA256 (RFC 5869): extract with `salt`, expand with `info` into `len` bytes. `len` is capped at 255 * 32
/// (the RFC limit); a longer request returns the capped length.
pub(crate) fn hkdf_sha256(salt: &[u8], ikm: &[u8], info: &[u8], len: usize) -> Vec<u8> {
    let len = len.min(255 * 32);
    let prk = hmac_sha256(salt, ikm);
    let mut okm = Vec::with_capacity(len + 32);
    let mut t: Vec<u8> = Vec::new();
    let mut counter = 1u8;
    while okm.len() < len {
        let mut msg = t.clone();
        msg.extend_from_slice(info);
        msg.push(counter);
        t = hmac_sha256(&prk, &msg).to_vec();
        okm.extend_from_slice(&t);
        counter = counter.wrapping_add(1);
    }
    okm.truncate(len);
    okm
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hmac_matches_rfc_4231_case_2() {
        let mac = hmac_sha256(b"Jefe", b"what do ya want for nothing?");
        let hex: String = mac.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(hex, "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
    }

    #[test]
    fn long_keys_are_hashed_first_rfc_4231_case_6() {
        let mac = hmac_sha256(&[0xaa; 131], b"Test Using Larger Than Block-Size Key - Hash Key First");
        let hex: String = mac.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(hex, "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54");
    }

    #[test]
    fn pseudonyms_are_16_lowercase_hex() {
        let p = pseudonym(&[7u8; KEY_LEN], "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e");
        assert_eq!(p, "371259c2d4b701e2");
    }

    #[test]
    fn hkdf_rfc5869_case_1() {
        let ikm = [0x0bu8; 22];
        let salt: Vec<u8> = (0x00..=0x0c).collect();
        let info: Vec<u8> = (0xf0..=0xf9).collect();
        let okm = hkdf_sha256(&salt, &ikm, &info, 42);
        let hex: String = okm.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(hex, "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865");
    }
}
