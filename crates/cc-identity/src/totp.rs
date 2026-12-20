//! Time-based one-time passwords (RFC 6238 over RFC 4226) for the dashboard's password sign-in (F-12).
//!
//! Production use is what every authenticator app implements: HMAC-SHA1, 6 digits, 30 s steps. The other hashes and
//! digit counts exist so the RFC 6238 appendix vectors can be checked. [`verify`] accepts the current step and one
//! step either side, compares every candidate in constant time, and returns the matched step; the host stores it and
//! passes it back as `last_step`, so a code is accepted once.
use ring::hmac;
use ring::rand::{SecureRandom, SystemRandom};
use subtle::ConstantTimeEq;

/// Seconds per step.
pub const STEP_SECONDS: i64 = 30;
/// Steps accepted either side of the current one (clock drift).
pub const WINDOW: i64 = 1;
/// Digits of a production code.
pub const DIGITS: u32 = 6;
/// Bytes of a new secret (160 bits, RFC 4226 section 4).
pub const SECRET_BYTES: usize = 20;

/// The HMAC hash.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Algo {
    /// HMAC-SHA1 (the authenticator-app default).
    Sha1,
    /// HMAC-SHA256.
    Sha256,
    /// HMAC-SHA512.
    Sha512,
}

const B32: &[u8; 32] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

/// RFC 4648 base32, no padding.
pub fn base32_encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(5) * 8);
    let (mut buf, mut bits) = (0u32, 0u32);
    for &b in data {
        buf = ((buf << 8) | u32::from(b)) & 0xffff;
        bits += 8;
        while bits >= 5 {
            out.push(B32[((buf >> (bits - 5)) & 31) as usize] as char);
            bits -= 5;
        }
    }
    if bits > 0 {
        out.push(B32[((buf << (5 - bits)) & 31) as usize] as char);
    }
    out
}

/// Decode base32 (case-insensitive; spaces, hyphens and trailing `=` ignored). `None` for any other character.
pub fn base32_decode(text: &str) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(text.len() * 5 / 8);
    let (mut buf, mut bits) = (0u32, 0u32);
    for c in text.chars() {
        if c == ' ' || c == '-' || c == '=' {
            continue;
        }
        let c = c.to_ascii_uppercase();
        let v = B32.iter().position(|&x| x as char == c)? as u32;
        buf = ((buf << 5) | v) & 0xffff;
        bits += 5;
        if bits >= 8 {
            out.push(((buf >> (bits - 8)) & 0xff) as u8);
            bits -= 8;
        }
    }
    Some(out)
}

/// RFC 4226 HOTP value (`digits` decimal digits).
pub fn hotp(secret: &[u8], counter: u64, algo: Algo, digits: u32) -> u32 {
    let alg = match algo {
        Algo::Sha1 => hmac::HMAC_SHA1_FOR_LEGACY_USE_ONLY,
        Algo::Sha256 => hmac::HMAC_SHA256,
        Algo::Sha512 => hmac::HMAC_SHA512,
    };
    let key = hmac::Key::new(alg, secret);
    let tag = hmac::sign(&key, &counter.to_be_bytes());
    let h = tag.as_ref();
    let o = (h[h.len() - 1] & 0x0f) as usize;
    let bin = (u32::from(h[o] & 0x7f) << 24)
        | (u32::from(h[o + 1]) << 16)
        | (u32::from(h[o + 2]) << 8)
        | u32::from(h[o + 3]);
    bin % 10u32.pow(digits)
}

/// The code text for `time` (unix seconds), zero padded.
pub fn code_at(secret: &[u8], time: i64, algo: Algo, digits: u32) -> String {
    let step = time.div_euclid(STEP_SECONDS).max(0) as u64;
    format!(
        "{:0width$}",
        hotp(secret, step, algo, digits),
        width = digits as usize
    )
}

/// Why a code was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Refuse {
    /// The secret is not base32 of at least 10 bytes.
    BadSecret,
    /// The code is not 6 digits.
    Malformed,
    /// No step in the window matches.
    Mismatch,
    /// It matches a step that was already used (or an older one).
    Replayed,
}

impl Refuse {
    /// The fixed code.
    pub fn code(self) -> &'static str {
        match self {
            Refuse::BadSecret => "bad_secret",
            Refuse::Malformed => "malformed",
            Refuse::Mismatch => "mismatch",
            Refuse::Replayed => "replayed",
        }
    }
}

/// Check `code` against the base32 `secret_b32` at `now`. `last_step` is the step of the last accepted code (a step at
/// or before it is `Replayed`). Returns the matched step.
pub fn verify(secret_b32: &str, code: &str, now: i64, last_step: Option<i64>) -> Result<i64, Refuse> {
    let secret = base32_decode(secret_b32).ok_or(Refuse::BadSecret)?;
    if secret.len() < 10 {
        return Err(Refuse::BadSecret);
    }
    let code = code.trim().replace([' ', '-'], "");
    if code.len() != DIGITS as usize || !code.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Refuse::Malformed);
    }
    let current = now.div_euclid(STEP_SECONDS);
    let mut matched: Option<i64> = None;
    // Every candidate is compared, whatever matched first: no early exit on the secret-dependent comparison.
    for step in (current - WINDOW)..=(current + WINDOW) {
        if step < 0 {
            continue;
        }
        let want = format!(
            "{:0width$}",
            hotp(&secret, step as u64, Algo::Sha1, DIGITS),
            width = DIGITS as usize
        );
        if bool::from(want.as_bytes().ct_eq(code.as_bytes())) {
            matched = Some(step);
        }
    }
    let step = matched.ok_or(Refuse::Mismatch)?;
    if last_step.is_some_and(|l| step <= l) {
        return Err(Refuse::Replayed);
    }
    Ok(step)
}

/// A fresh random secret, base32. `None` when the system has no randomness.
pub fn new_secret() -> Option<String> {
    let mut b = [0u8; SECRET_BYTES];
    SystemRandom::new().fill(&mut b).ok()?;
    Some(base32_encode(&b))
}

fn pct(s: &str) -> String {
    let mut o = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            o.push(b as char);
        } else {
            o.push_str(&format!("%{b:02X}"));
        }
    }
    o
}

/// The `otpauth://` URI an authenticator app (or a QR code of it) enrols from.
pub fn otpauth_uri(issuer: &str, account: &str, secret_b32: &str) -> String {
    format!(
        "otpauth://totp/{}:{}?secret={}&issuer={}&algorithm=SHA1&digits={}&period={}",
        pct(issuer),
        pct(account),
        secret_b32,
        pct(issuer),
        DIGITS,
        STEP_SECONDS
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    const S1: &[u8] = b"12345678901234567890";
    const S256: &[u8] = b"12345678901234567890123456789012";
    const S512: &[u8] = b"1234567890123456789012345678901234567890123456789012345678901234";

    #[test]
    fn rfc6238_appendix_b_sha1() {
        for (t, want) in [
            (59, "94287082"),
            (1111111109, "07081804"),
            (1111111111, "14050471"),
            (1234567890, "89005924"),
            (2000000000, "69279037"),
            (20000000000, "65353130"),
        ] {
            assert_eq!(code_at(S1, t, Algo::Sha1, 8), want, "t={t}");
        }
    }

    #[test]
    fn rfc6238_appendix_b_sha256_and_sha512() {
        assert_eq!(code_at(S256, 59, Algo::Sha256, 8), "46119246");
        assert_eq!(code_at(S256, 1111111109, Algo::Sha256, 8), "68084774");
        assert_eq!(code_at(S512, 59, Algo::Sha512, 8), "90693936");
        assert_eq!(code_at(S512, 1111111109, Algo::Sha512, 8), "25091201");
    }

    #[test]
    fn rfc4226_appendix_d_hotp() {
        let want = [
            755224, 287082, 359152, 969429, 338314, 254676, 287922, 162583, 399871, 520489,
        ];
        for (c, w) in want.iter().enumerate() {
            assert_eq!(hotp(S1, c as u64, Algo::Sha1, 6), *w);
        }
    }

    #[test]
    fn base32_round_trip_and_rfc4648_vectors() {
        assert_eq!(base32_encode(b"foobar"), "MZXW6YTBOI");
        assert_eq!(base32_decode("mzxw 6ytb-oi==").unwrap(), b"foobar");
        assert_eq!(base32_decode("MZXW1"), None);
        assert_eq!(base32_decode(&base32_encode(S1)).unwrap(), S1);
    }

    #[test]
    fn verify_accepts_window_and_returns_step() {
        let secret = base32_encode(S1);
        let now = 1111111109;
        let code = code_at(S1, now, Algo::Sha1, 6);
        assert_eq!(verify(&secret, &code, now, None), Ok(now / 30));
        let old = code_at(S1, now - 30, Algo::Sha1, 6);
        assert_eq!(verify(&secret, &old, now, None), Ok(now / 30 - 1));
        let ahead = code_at(S1, now + 30, Algo::Sha1, 6);
        assert_eq!(verify(&secret, &ahead, now, None), Ok(now / 30 + 1));
        let far = code_at(S1, now - 90, Algo::Sha1, 6);
        assert_eq!(verify(&secret, &far, now, None), Err(Refuse::Mismatch));
    }

    #[test]
    fn verify_refuses_replay_wrong_and_malformed() {
        let secret = base32_encode(S1);
        let now = 1234567890;
        let code = code_at(S1, now, Algo::Sha1, 6);
        let step = verify(&secret, &code, now, None).unwrap();
        assert_eq!(verify(&secret, &code, now, Some(step)), Err(Refuse::Replayed));
        let old = code_at(S1, now - 30, Algo::Sha1, 6);
        assert_eq!(verify(&secret, &old, now, Some(step)), Err(Refuse::Replayed));
        let wrong = if code == "000000" { "000001" } else { "000000" };
        assert_eq!(verify(&secret, wrong, now, None), Err(Refuse::Mismatch));
        assert_eq!(verify(&secret, "12345", now, None), Err(Refuse::Malformed));
        assert_eq!(verify(&secret, "12345a", now, None), Err(Refuse::Malformed));
        assert_eq!(verify("!!!", &code, now, None), Err(Refuse::BadSecret));
        assert_eq!(verify("MZXW6", &code, now, None), Err(Refuse::BadSecret));
        let spaced = format!("{} {}", &code[..3], &code[3..]);
        assert!(verify(&secret, &spaced, now, None).is_ok());
    }

    #[test]
    fn new_secret_is_160_bits_and_uri_is_escaped() {
        let s = new_secret().unwrap();
        assert_eq!(base32_decode(&s).unwrap().len(), SECRET_BYTES);
        assert_ne!(s, new_secret().unwrap());
        let u = otpauth_uri("AgentQila", "a b@x.io", &s);
        assert!(u.starts_with("otpauth://totp/AgentQila:a%20b%40x.io?secret="));
        assert!(u.contains("&issuer=AgentQila&algorithm=SHA1&digits=6&period=30"));
    }
}
