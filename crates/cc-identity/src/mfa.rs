//! Recovery codes for MFA and the "the identity provider proved MFA" policy (`require_mfa_claim`).
//!
//! A recovery code is ten letters and digits from a 32-character alphabet (50 bits), shown as `XXXXX-XXXXX`. Only
//! `SHA-256("cc-mfa-recovery-v1:" + normalised code)` is stored; a code is normalised by upper-casing and dropping
//! spaces and hyphens. [`check`] compares against every stored hash in constant time and names the one that matched,
//! so the host can delete it (single use).
use ring::rand::{SecureRandom, SystemRandom};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

const ALPHABET: &[u8; 32] = b"ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
/// Codes issued at enrolment.
pub const RECOVERY_CODES: usize = 10;
const CODE_LEN: usize = 10;

fn normalise(code: &str) -> String {
    code.chars()
        .filter(|c| !c.is_whitespace() && *c != '-')
        .map(|c| c.to_ascii_uppercase())
        .collect()
}

/// The stored form of a code (lowercase hex).
pub fn hash(code: &str) -> String {
    let mut h = Sha256::new();
    h.update(b"cc-mfa-recovery-v1:");
    h.update(normalise(code).as_bytes());
    h.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// A new set of `(codes as shown, hashes as stored)`. `None` when the system has no randomness.
pub fn new_set() -> Option<(Vec<String>, Vec<String>)> {
    let rng = SystemRandom::new();
    let mut codes = Vec::with_capacity(RECOVERY_CODES);
    for _ in 0..RECOVERY_CODES {
        let mut b = [0u8; CODE_LEN];
        rng.fill(&mut b).ok()?;
        // 256 is a multiple of 32: masking is unbiased
        let s: String = b.iter().map(|x| ALPHABET[(x & 31) as usize] as char).collect();
        codes.push(format!("{}-{}", &s[..5], &s[5..]));
    }
    let hashes = codes.iter().map(|c| hash(c)).collect();
    Some((codes, hashes))
}

/// The index in `hashes` of the stored hash `code` matches (all compared, constant time per comparison).
pub fn check(code: &str, hashes: &[String]) -> Option<usize> {
    let n = normalise(code);
    if n.len() != CODE_LEN || !n.bytes().all(|b| ALPHABET.contains(&b)) {
        return None;
    }
    let got = hash(&n);
    let mut hit = None;
    for (i, h) in hashes.iter().enumerate() {
        if h.len() == got.len() && bool::from(h.as_bytes().ct_eq(got.as_bytes())) {
            hit = Some(i);
        }
    }
    hit
}

/// `amr` values (RFC 8176 and Entra's) that name a multi-factor sign-in.
const MFA_AMR: [&str; 3] = ["mfa", "ngcmfa", "mca"];
/// `acr` / SAML `AuthnContextClassRef` values that name one.
const MFA_ACR: [&str; 9] = [
    "mfa",
    "http://schemas.microsoft.com/claims/multipleauthn",
    "http://schemas.openid.net/pape/policies/2007/06/multi-factor",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorUnregistered",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:TimeSyncToken",
    "urn:okta:loa:2fa:any",
    "urn:okta:loa:2fa:phr",
    "phr",
];

/// Whether the identity provider asserted MFA: an `amr` entry, or an `acr` / context class, from the known lists.
pub fn mfa_asserted(amr: &[String], acr: &[String]) -> bool {
    amr.iter().any(|a| MFA_AMR.contains(&a.as_str())) || acr.iter().any(|a| MFA_ACR.contains(&a.as_str()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn set_is_ten_distinct_codes_whose_hashes_check() {
        let (codes, hashes) = new_set().unwrap();
        assert_eq!(codes.len(), 10);
        let mut d = codes.clone();
        d.sort();
        d.dedup();
        assert_eq!(d.len(), 10);
        for (i, c) in codes.iter().enumerate() {
            assert_eq!(c.len(), 11);
            assert_eq!(check(c, &hashes), Some(i));
        }
    }

    #[test]
    fn check_normalises_and_refuses_others() {
        let (codes, hashes) = new_set().unwrap();
        let loose = format!(" {} ", codes[3].to_lowercase().replace('-', " "));
        assert_eq!(check(&loose, &hashes), Some(3));
        assert_eq!(check("AAAAA-AAAAA", &hashes), None);
        assert_eq!(check("short", &hashes), None);
        assert_eq!(check(&codes[0], &[]), None);
        let bare: String = Sha256::digest(b"ABCDEFGHJK").iter().map(|b| format!("{b:02x}")).collect();
        assert_ne!(hash("ABCDE-FGHJK"), bare);
    }

    #[test]
    fn mfa_claim_policy() {
        let s = |v: &[&str]| v.iter().map(|x| x.to_string()).collect::<Vec<_>>();
        assert!(mfa_asserted(&s(&["pwd", "mfa"]), &[]));
        assert!(mfa_asserted(&s(&["ngcmfa"]), &[]));
        assert!(mfa_asserted(&[], &s(&["http://schemas.microsoft.com/claims/multipleauthn"])));
        assert!(!mfa_asserted(&s(&["pwd"]), &[]));
        assert!(!mfa_asserted(
            &s(&["pwd", "otp"]),
            &s(&["urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"])
        ));
        assert!(!mfa_asserted(&[], &[]));
    }
}
