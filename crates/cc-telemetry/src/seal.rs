//! The `encrypt` action: a sealed box to a recipient's X25519 public key. A fresh ephemeral key per call, ECDH,
//! HKDF-SHA256 to a ChaCha20-Poly1305 key and nonce; only the holder of the recipient secret can open it.
//!
//! The key id is authenticated as AEAD associated data, so relabelling a token makes it fail to open.
//!
//! Token form: `enc1:<key_id>:<base64url(ephemeral public key (32) || ciphertext || tag (16))>`, at most
//! [`MAX_TOKEN_BYTES`] bytes. [`open`] exists for tests and custodian tooling; the export path only seals.
use crate::hmac::hkdf_sha256;
use crate::rules::Recipient;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use chacha20poly1305::aead::{Aead, KeyInit, Payload};
use chacha20poly1305::{ChaCha20Poly1305, Key, Nonce};
use x25519_dalek::{x25519, X25519_BASEPOINT_BYTES};

/// Longest token, in bytes.
pub const MAX_TOKEN_BYTES: usize = 512;
const PREFIX: &str = "enc1";
const SALT: &[u8] = b"cc-telemetry/seal/v1";

/// Why a seal or open failed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SealError {
    /// The recipient key id is empty, too long, or not a plain slug.
    BadKeyId,
    /// The recipient public key is not 32 bytes of base64url, or is a low-order point.
    BadPublicKey,
    /// The sealed token would exceed [`MAX_TOKEN_BYTES`].
    TooLong,
    /// The system random source failed.
    Random,
    /// The token is not an `enc1` token.
    BadToken,
    /// Authentication failed: wrong key or tampered ciphertext.
    Open,
}

impl std::fmt::Display for SealError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            SealError::BadKeyId => "bad recipient key id",
            SealError::BadPublicKey => "bad recipient public key",
            SealError::TooLong => "sealed value exceeds 512 bytes",
            SealError::Random => "random source failed",
            SealError::BadToken => "not an enc1 token",
            SealError::Open => "cannot open (wrong key or tampered)",
        })
    }
}

impl std::error::Error for SealError {}

fn key_id_ok(id: &str) -> bool {
    !id.is_empty() && id.len() <= 64 && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_' || b == b'.')
}

/// Key and nonce from the shared secret, bound to both public keys.
fn derive(shared: &[u8; 32], epk: &[u8; 32], rpk: &[u8; 32]) -> (ChaCha20Poly1305, [u8; 12]) {
    let mut info = [0u8; 64];
    info[..32].copy_from_slice(epk);
    info[32..].copy_from_slice(rpk);
    let okm = hkdf_sha256(SALT, shared, &info, 44);
    let cipher = ChaCha20Poly1305::new(Key::from_slice(&okm[..32]));
    let mut nonce = [0u8; 12];
    nonce.copy_from_slice(&okm[32..44]);
    (cipher, nonce)
}

/// Seal `value` to `recipient`. Two seals of the same value differ (fresh ephemeral key each time).
pub fn seal(value: &str, recipient: &Recipient) -> Result<String, SealError> {
    if !key_id_ok(&recipient.key_id) {
        return Err(SealError::BadKeyId);
    }
    let rpk: [u8; 32] = URL_SAFE_NO_PAD
        .decode(recipient.public_key.as_bytes())
        .ok()
        .and_then(|v| v.try_into().ok())
        .ok_or(SealError::BadPublicKey)?;
    // Cheap bound before any crypto: base64 of (32 + n + 16) bytes.
    let head = PREFIX.len() + 1 + recipient.key_id.len() + 1;
    if head + (48 + value.len()).div_ceil(3) * 4 > MAX_TOKEN_BYTES + 3 {
        return Err(SealError::TooLong);
    }
    let mut esk = [0u8; 32];
    getrandom::getrandom(&mut esk).map_err(|_| SealError::Random)?;
    let epk = x25519(esk, X25519_BASEPOINT_BYTES);
    let shared = x25519(esk, rpk);
    if shared == [0u8; 32] {
        return Err(SealError::BadPublicKey);
    }
    let (cipher, nonce) = derive(&shared, &epk, &rpk);
    let ct = cipher
        .encrypt(Nonce::from_slice(&nonce), Payload { msg: value.as_bytes(), aad: recipient.key_id.as_bytes() }).map_err(|_| SealError::Open)?;
    let mut boxed = Vec::with_capacity(32 + ct.len());
    boxed.extend_from_slice(&epk);
    boxed.extend_from_slice(&ct);
    let token = format!("{PREFIX}:{}:{}", recipient.key_id, URL_SAFE_NO_PAD.encode(boxed));
    if token.len() > MAX_TOKEN_BYTES {
        return Err(SealError::TooLong);
    }
    Ok(token)
}

/// The X25519 public key (base64url, no padding) of a secret; custodian and test tooling.
pub fn public_key_of(secret: &[u8; 32]) -> String {
    URL_SAFE_NO_PAD.encode(x25519(*secret, X25519_BASEPOINT_BYTES))
}

/// A fresh recipient key pair `(secret, public key base64url)`; custodian and test tooling (the server never keeps
/// a secret).
pub fn generate_secret() -> Result<([u8; 32], String), SealError> {
    let mut sk = [0u8; 32];
    getrandom::getrandom(&mut sk).map_err(|_| SealError::Random)?;
    let pk = public_key_of(&sk);
    Ok((sk, pk))
}

/// The 32-byte secret from its base64url (no padding; standard padding tolerated) text; `BadToken`-free: a bad key
/// is [`SealError::Open`] so the caller cannot tell a bad key from a wrong one.
pub fn secret_from_text(text: &str) -> Result<[u8; 32], SealError> {
    let t = text.trim().trim_end_matches('=');
    let raw = URL_SAFE_NO_PAD.decode(t.as_bytes()).map_err(|_| SealError::Open)?;
    raw.as_slice().try_into().map_err(|_| SealError::Open)
}

/// Open an `enc1` token with the recipient secret. Test and custodian tooling only.
pub fn open(token: &str, secret: &[u8; 32]) -> Result<String, SealError> {
    let mut parts = token.splitn(3, ':');
    let (tag, key_id, body) = (parts.next(), parts.next(), parts.next());
    let (Some(PREFIX), Some(key_id), Some(body)) = (tag, key_id, body) else {
        return Err(SealError::BadToken);
    };
    let raw = URL_SAFE_NO_PAD.decode(body.as_bytes()).map_err(|_| SealError::BadToken)?;
    if raw.len() < 32 + 16 {
        return Err(SealError::BadToken);
    }
    let epk: [u8; 32] = raw[..32].try_into().map_err(|_| SealError::BadToken)?;
    let rpk = x25519(*secret, X25519_BASEPOINT_BYTES);
    let shared = x25519(*secret, epk);
    let (cipher, nonce) = derive(&shared, &epk, &rpk);
    let pt = cipher
        .decrypt(Nonce::from_slice(&nonce), Payload { msg: &raw[32..], aad: key_id.as_bytes() }).map_err(|_| SealError::Open)?;
    String::from_utf8(pt).map_err(|_| SealError::Open)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: [u8; 32] = [7u8; 32];

    fn recipient() -> Recipient {
        Recipient { key_id: "custodian-1".into(), public_key: public_key_of(&SECRET) }
    }

    #[test]
    fn seal_open_roundtrip() {
        let t = seal("alice@example.com", &recipient()).unwrap();
        assert_eq!(open(&t, &SECRET).unwrap(), "alice@example.com");
        assert_eq!(open(&seal("", &recipient()).unwrap(), &SECRET).unwrap(), "");
        assert_eq!(open(&seal("héllo 日本", &recipient()).unwrap(), &SECRET).unwrap(), "héllo 日本");
    }

    #[test]
    fn two_seals_of_same_value_differ() {
        assert_ne!(seal("same", &recipient()).unwrap(), seal("same", &recipient()).unwrap());
    }

    #[test]
    fn generated_secret_round_trips_through_text() {
        let (sk, pk) = generate_secret().unwrap();
        let r = Recipient { key_id: "k".into(), public_key: pk };
        let text = URL_SAFE_NO_PAD.encode(sk);
        assert_eq!(open(&seal("alice", &r).unwrap(), &secret_from_text(&text).unwrap()).unwrap(), "alice");
        assert_eq!(secret_from_text("short"), Err(SealError::Open));
        assert_eq!(secret_from_text("!!!"), Err(SealError::Open));
    }

    #[test]
    fn wrong_key_fails() {
        let t = seal("secret", &recipient()).unwrap();
        assert_eq!(open(&t, &[8u8; 32]), Err(SealError::Open));
    }

    #[test]
    fn oversize_is_error() {
        assert_eq!(seal(&"x".repeat(600), &recipient()), Err(SealError::TooLong));
        // The largest value that still fits seals to a token of at most 512 bytes; one more byte-block does not.
        let mut n = 0;
        while seal(&"x".repeat(n + 1), &recipient()).is_ok() {
            n += 1;
        }
        assert!(n > 300);
        assert!(seal(&"x".repeat(n), &recipient()).unwrap().len() <= MAX_TOKEN_BYTES);
    }

    #[test]
    fn format_is_enc1_key_id_base64url() {
        let t = seal("v", &recipient()).unwrap();
        let mut p = t.splitn(3, ':');
        assert_eq!(p.next(), Some("enc1"));
        assert_eq!(p.next(), Some("custodian-1"));
        let body = p.next().unwrap();
        assert!(body.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_'));
        assert_eq!(URL_SAFE_NO_PAD.decode(body).unwrap().len(), 32 + 1 + 16);
    }

    #[test]
    fn tampered_ciphertext_fails() {
        let t = seal("secret", &recipient()).unwrap();
        let (head, body) = t.rsplit_once(':').unwrap();
        let mut raw = URL_SAFE_NO_PAD.decode(body).unwrap();
        let last = raw.len() - 1;
        raw[last] ^= 1;
        let bad = format!("{head}:{}", URL_SAFE_NO_PAD.encode(raw));
        assert_eq!(open(&bad, &SECRET), Err(SealError::Open));
        assert_eq!(open("enc1:k", &SECRET), Err(SealError::BadToken));
        assert_eq!(open("enc1:k:!!", &SECRET), Err(SealError::BadToken));
    }

    #[test]
    fn bad_recipients_are_errors() {
        let mut r = recipient();
        r.key_id = "a:b".into();
        assert_eq!(seal("v", &r), Err(SealError::BadKeyId));
        let mut r = recipient();
        r.public_key = "short".into();
        assert_eq!(seal("v", &r), Err(SealError::BadPublicKey));
        r.public_key = URL_SAFE_NO_PAD.encode([0u8; 32]);
        assert_eq!(seal("v", &r), Err(SealError::BadPublicKey));
    }

    #[test]
    fn relabelled_key_id_fails_to_open() {
        let t = seal("secret", &recipient()).unwrap();
        assert_eq!(open(&t, &SECRET).unwrap(), "secret");
        let relabelled = t.replacen("custodian-1", "custodian-2", 1);
        assert_ne!(relabelled, t);
        assert_eq!(open(&relabelled, &SECRET), Err(SealError::Open));
    }
}
