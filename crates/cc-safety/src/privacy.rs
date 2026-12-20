//! Content privacy modes (decision D9): what is kept of the text a request or reply carried.
//!
//! * `Standard`  - stored as the storage gate already allows (`storage::protect_for_storage`).
//! * `Encrypted` - the gate's output is sealed with AES-256-GCM under the installation key (a fresh 96-bit nonce per
//!   record). Only ciphertext is stored; the key is never logged and is not part of any error text.
//! * `Sealed`    - no text is stored at all, not even encrypted: a view of length and a keyed hash. No vault token is
//!   minted, so restore is impossible by design.
//!
//! Settings: the org sets a floor; a workspace may choose a STRICTER mode, never a looser one (`resolve`,
//! `check_change`). A mode applies to content written from then on; stored content is never re-encrypted here.
//!
//! Honest limit: the proxy holds plaintext in memory while it forwards a request. These modes govern what is stored,
//! not what a hostile host or a memory inspection can read.

use aes_gcm::aead::Aead;
use aes_gcm::{Aes256Gcm, KeyInit, Nonce};
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use rand::rngs::OsRng;
use rand::RngCore;

use crate::scanner::SafetyScanner;
use crate::storage::{protect_for_storage, Protection};

/// Prefix of an at-rest ciphertext, so a reader can tell it from text and from a legacy `encrypt` value.
pub const ENC_PREFIX: &str = "ccenc1:";

/// The three modes, ordered by strictness (Standard < Encrypted < Sealed).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum PrivacyMode {
    /// Stored as the storage gate allows.
    Standard,
    /// Stored only as AES-256-GCM ciphertext.
    Encrypted,
    /// Nothing stored but a length and a keyed hash.
    Sealed,
}

impl PrivacyMode {
    /// The name stored and shown.
    pub fn as_str(&self) -> &'static str {
        match self {
            PrivacyMode::Standard => "standard",
            PrivacyMode::Encrypted => "encrypted",
            PrivacyMode::Sealed => "sealed",
        }
    }
    /// Parse a mode name (case-insensitive). `None` for anything else.
    pub fn parse(s: &str) -> Option<PrivacyMode> {
        match s.trim().to_ascii_lowercase().as_str() {
            "standard" => Some(PrivacyMode::Standard),
            "encrypted" => Some(PrivacyMode::Encrypted),
            "sealed" => Some(PrivacyMode::Sealed),
            _ => None,
        }
    }
}

/// The effective mode: the floor, or the workspace override when it is stricter. A looser override is ignored (it
/// can never lower the floor, even if one was stored before the floor was raised).
pub fn resolve(floor: PrivacyMode, workspace: Option<PrivacyMode>) -> PrivacyMode {
    match workspace {
        Some(w) if w > floor => w,
        _ => floor,
    }
}

/// One setting resolved over its levels (install floor, organization, workspace, ...; top to bottom).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LevelResolution {
    /// The strictest value any level sets (the loosest value when none does).
    pub effective: &'static str,
    /// Index of the highest level that sets the effective value; `None` when no level sets anything.
    pub source: Option<usize>,
    /// The lowest value the last (editable) level may choose: the strictest of the levels above it.
    pub minimum: &'static str,
    /// True when the last level sets a looser value that a level above raised.
    pub raised: bool,
    /// The values the last level may choose (`minimum` and stricter).
    pub allowed: Vec<&'static str>,
}

/// Resolve one setting: `order` lists its values loosest to strictest; `levels` the value each level sets (top to
/// bottom; the last one is the level being edited). The effective value is the strictest set anywhere: a lower
/// level can only tighten. `Err` on an unknown value or no levels.
#[allow(clippy::result_unit_err)]
pub fn resolve_levels(order: &[&'static str], levels: &[Option<&str>]) -> Result<LevelResolution, ()> {
    if levels.is_empty() || order.is_empty() {
        return Err(());
    }
    let rank = |v: &str| order.iter().position(|o| *o == v.trim().to_ascii_lowercase());
    let mut ranks = Vec::with_capacity(levels.len());
    for l in levels {
        ranks.push(match l { Some(v) => Some(rank(v).ok_or(())?), None => None });
    }
    let top = ranks.iter().flatten().copied().max();
    let above = ranks[..ranks.len() - 1].iter().flatten().copied().max().unwrap_or(0);
    let eff = top.unwrap_or(0);
    let source = top.and_then(|t| ranks.iter().position(|r| *r == Some(t)));
    let raised = matches!(ranks[ranks.len() - 1], Some(w) if w < eff);
    Ok(LevelResolution { effective: order[eff], source, minimum: order[above], raised,
                         allowed: order[above..].to_vec() })
}

/// The protection levels, top to bottom. A request's effective protection is the strictest value any of them sets;
/// a lower level can only tighten. The client profile is the last one: it never loosens what is above it.
pub const PROTECTION_LEVELS: [&str; 4] = ["install_floor", "organization", "this_workspace", "client_profile"];

/// The protection settings and their values, loosest to strictest; `None` for an unknown setting.
pub fn protection_order(field: &str) -> Option<&'static [&'static str]> {
    match field {
        "privacy_mode" => Some(&["standard", "encrypted", "sealed"]),
        "content_storage" | "debug_logs" => Some(&["on", "off"]),
        "workflow_capture" => Some(&WORKFLOW_CAPTURE),
        _ => None,
    }
}

/// Workflow capture values, loosest to strictest.
pub const WORKFLOW_CAPTURE: [&str; 3] = ["content", "metadata", "off"];

/// What a request actually captures. `requested` is the client profile's `workflow_capture` (`None`: off, the
/// default: capture is opt-in per profile); `above` the strictest value set by levels above the profile (`None`:
/// nothing set). `privacy_mode` and `content_storage` are the request's effective values. Returns the mode and, when
/// content was asked for but cannot be kept, a fixed refusal code (`capture_content_sealed`,
/// `capture_content_storage_off`); metadata capture then still runs. `Err` on an unknown value.
#[allow(clippy::result_unit_err)]
pub fn workflow_capture_effective(requested: Option<&str>, above: Option<&str>, privacy_mode: &str, content_storage: &str)
    -> Result<(&'static str, Option<&'static str>), ()> {
    let r = resolve_levels(&WORKFLOW_CAPTURE, &[above, Some(requested.unwrap_or("off"))])?;
    let mode = PrivacyMode::parse(privacy_mode).ok_or(())?;
    if !matches!(content_storage, "on" | "off") {
        return Err(());
    }
    if r.effective == "content" {
        if mode == PrivacyMode::Sealed {
            return Ok(("metadata", Some("capture_content_sealed")));
        }
        if content_storage == "off" {
            return Ok(("metadata", Some("capture_content_storage_off")));
        }
    }
    Ok((r.effective, None))
}

/// [`resolve_levels`] for a named protection setting over a prefix of [`PROTECTION_LEVELS`] (3 levels: what a
/// workspace may choose; 4: what a request from a client profile runs under). `Err` on an unknown setting or value, or
/// more levels than exist.
#[allow(clippy::result_unit_err)]
pub fn resolve_protection(field: &str, levels: &[Option<&str>]) -> Result<LevelResolution, ()> {
    if levels.len() > PROTECTION_LEVELS.len() {
        return Err(());
    }
    resolve_levels(protection_order(field).ok_or(())?, levels)
}

/// How a requested change compares with the current setting.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Change {
    /// Same mode: nothing to do.
    Same,
    /// Stricter than now.
    Tighten,
    /// Looser than now (but not below the floor for a workspace): needs the manage privilege and is audit-logged.
    Weaken,
}

/// Refusal of a change, with a fixed code and a clear reason (neither echoes input).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused {
    /// Machine-readable code.
    pub code: &'static str,
    /// Human-readable reason.
    pub reason: &'static str,
}

/// Judge a request to move a setting from `current` to `requested`, given the org `floor`. `is_floor` is true when
/// the setting is the org floor itself, false for a workspace override. A workspace may never go below the floor.
pub fn check_change(floor: PrivacyMode, current: PrivacyMode, requested: PrivacyMode, is_floor: bool) -> Result<Change, Refused> {
    if !is_floor && requested < floor {
        return Err(Refused {
            code: "below_floor",
            reason: "A workspace may only choose a mode as strict as the organization floor or stricter.",
        });
    }
    Ok(if requested == current {
        Change::Same
    } else if requested > current {
        Change::Tighten
    } else {
        Change::Weaken
    })
}

/// Why an at-rest value could not be written or read. Fixed codes only.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CryptError {
    /// No usable key.
    BadKey,
    /// Not a value this module wrote.
    Malformed,
    /// Wrong key or altered data (the two are indistinguishable by design).
    Failed,
}

fn cipher(key: &[u8; 32]) -> Result<Aes256Gcm, CryptError> {
    Aes256Gcm::new_from_slice(key).map_err(|_| CryptError::BadKey)
}

/// Encrypt `plaintext` for storage: `ccenc1:` + base64(nonce || ciphertext+tag). Fresh random nonce per call.
pub fn encrypt_at_rest(plaintext: &str, key: &[u8; 32]) -> Result<String, CryptError> {
    encrypt_at_rest_aad(plaintext, key, b"")
}

/// Like `encrypt_at_rest`, binding `aad` (a label) into the tag: the value opens only with the same `aad`.
pub fn encrypt_at_rest_aad(plaintext: &str, key: &[u8; 32], aad: &[u8]) -> Result<String, CryptError> {
    use aes_gcm::aead::Payload;
    let c = cipher(key)?;
    let mut nonce = [0u8; 12];
    OsRng.fill_bytes(&mut nonce);
    let ct = c.encrypt(Nonce::from_slice(&nonce), Payload { msg: plaintext.as_bytes(), aad }).map_err(|_| CryptError::Failed)?;
    let mut out = Vec::with_capacity(12 + ct.len());
    out.extend_from_slice(&nonce);
    out.extend_from_slice(&ct);
    Ok(format!("{ENC_PREFIX}{}", STANDARD.encode(out)))
}

/// Decrypt a value written by `encrypt_at_rest`.
pub fn decrypt_at_rest(stored: &str, key: &[u8; 32]) -> Result<String, CryptError> {
    decrypt_at_rest_aad(stored, key, b"")
}

/// Like `decrypt_at_rest` for a value written by `encrypt_at_rest_aad` with the same `aad`.
pub fn decrypt_at_rest_aad(stored: &str, key: &[u8; 32], aad: &[u8]) -> Result<String, CryptError> {
    use aes_gcm::aead::Payload;
    let body = stored.strip_prefix(ENC_PREFIX).ok_or(CryptError::Malformed)?;
    let raw = STANDARD.decode(body).map_err(|_| CryptError::Malformed)?;
    if raw.len() < 12 + 16 {
        return Err(CryptError::Malformed);
    }
    let (nonce, ct) = raw.split_at(12);
    let pt = cipher(key)?.decrypt(Nonce::from_slice(nonce), Payload { msg: ct, aad }).map_err(|_| CryptError::Failed)?;
    String::from_utf8(pt).map_err(|_| CryptError::Malformed)
}

/// True when `s` looks like an at-rest ciphertext.
pub fn is_encrypted(s: &str) -> bool {
    s.starts_with(ENC_PREFIX)
}

/// The Sealed view of a text: its length in characters and a keyed hash (BLAKE3 keyed with a key derived from the
/// installation key, 12 hex chars), so equal texts can be matched without the text being kept. Without a key the hash
/// is omitted (a plain hash of a short text could be guessed).
pub fn sealed_view(text: &str, key: Option<&[u8; 32]>) -> String {
    let n = text.chars().count();
    match key {
        Some(k) => {
            let dk = blake3::derive_key("context-compiler sealed view v1", k);
            let h = blake3::keyed_hash(&dk, text.as_bytes()).to_hex();
            format!("[SEALED chars={n} h={}]", &h.as_str()[..12])
        }
        None => format!("[SEALED chars={n}]"),
    }
}

/// A text made storable under a mode.
#[derive(Debug, Clone)]
pub struct ModeStored {
    /// The value to write to the content column.
    pub text: String,
    /// `redacted` / `tokenized` (Standard), `encrypted` or `sealed`.
    pub protection: &'static str,
    /// `(token, value)` PII pairs for the vault. Always empty in Encrypted and Sealed.
    pub pairs: Vec<(String, String)>,
    /// Secrets replaced one-way.
    pub secrets_redacted: usize,
    /// True only when the vault can give back the exact original (Standard, tokenized, no secret redacted).
    pub restorable: bool,
}

/// Make `content` storable under `mode`. Secrets are replaced one-way in Standard and Encrypted (a credential is
/// never kept, not even encrypted). `enc_key` is required for Encrypted (`Err(BadKey)` when absent: fail closed,
/// nothing is stored in the clear). `vault_key` is used in Standard (tokenizing); Sealed keys its hash with `enc_key`
/// or, failing that, `vault_key`.
pub fn protect_for_mode(
    scanner: &SafetyScanner,
    content: &str,
    mode: PrivacyMode,
    enc_key: Option<&[u8; 32]>,
    vault_key: Option<&[u8; 32]>,
) -> Result<ModeStored, CryptError> {
    match mode {
        PrivacyMode::Standard => {
            let s = protect_for_storage(scanner, content, vault_key);
            let restorable = s.restorable();
            Ok(ModeStored {
                protection: match s.protection {
                    Protection::Redacted => "redacted",
                    Protection::Tokenized => "tokenized",
                },
                text: s.text,
                pairs: s.pairs,
                secrets_redacted: s.secrets_redacted,
                restorable,
            })
        }
        PrivacyMode::Encrypted => {
            let key = enc_key.ok_or(CryptError::BadKey)?;
            // No vault tokens: the ciphertext is the only copy, so there is nothing to mint or restore from.
            let s = protect_for_storage(scanner, content, None);
            Ok(ModeStored {
                text: encrypt_at_rest(&s.text, key)?,
                protection: "encrypted",
                pairs: Vec::new(),
                secrets_redacted: s.secrets_redacted,
                restorable: false,
            })
        }
        PrivacyMode::Sealed => Ok(ModeStored {
            text: sealed_view(content, enc_key.or(vault_key)),
            protection: "sealed",
            pairs: Vec::new(),
            secrets_redacted: 0,
            restorable: false,
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CANARY: &str = "ZEBRA-CANARY-7731 quarterly plan for the Falcon account";
    fn key(b: u8) -> [u8; 32] {
        [b; 32]
    }

    // Made independently of this crate with Python `cryptography` AESGCM: key [0x11;32], nonce bytes 1..=12,
    // empty AAD, plaintext "hello", envelope "ccenc1:" + base64(nonce || ciphertext+tag).
    const LEGACY_VEC: &str = "ccenc1:AQIDBAUGBwgJCgsMlZoAwwX1d2CsOehd8yh08FINgfoo";

    #[test]
    fn legacy_ccenc1_vector_still_opens() {
        let k = key(0x11);
        assert_eq!(decrypt_at_rest(LEGACY_VEC, &k).as_deref(), Ok("hello"));
        assert!(decrypt_at_rest_aad(LEGACY_VEC, &k, b"anthropic").is_err());
    }

    #[test]
    fn modes_order_and_parse() {
        assert!(PrivacyMode::Standard < PrivacyMode::Encrypted && PrivacyMode::Encrypted < PrivacyMode::Sealed);
        assert_eq!(PrivacyMode::parse(" Sealed "), Some(PrivacyMode::Sealed));
        assert_eq!(PrivacyMode::parse("loose"), None);
    }

    #[test]
    fn resolve_is_narrow_only() {
        use PrivacyMode::*;
        assert_eq!(resolve(Encrypted, None), Encrypted);
        assert_eq!(resolve(Encrypted, Some(Sealed)), Sealed);
        assert_eq!(resolve(Encrypted, Some(Standard)), Encrypted, "a looser override never lowers the floor");
        assert_eq!(resolve(Standard, Some(Encrypted)), Encrypted);
    }

    #[test]
    fn workspace_cannot_go_below_floor() {
        use PrivacyMode::*;
        let r = check_change(Encrypted, Encrypted, Standard, false).unwrap_err();
        assert_eq!(r.code, "below_floor");
        assert_eq!(check_change(Encrypted, Encrypted, Sealed, false), Ok(Change::Tighten));
        assert_eq!(check_change(Encrypted, Sealed, Encrypted, false), Ok(Change::Weaken));
        assert_eq!(check_change(Encrypted, Sealed, Sealed, false), Ok(Change::Same));
        // the floor itself may be lowered (a weakening); the below-floor rule is for workspaces
        assert_eq!(check_change(Sealed, Sealed, Standard, true), Ok(Change::Weaken));
    }

    #[test]
    fn encrypt_round_trips_and_needs_the_key() {
        let ct = encrypt_at_rest(CANARY, &key(7)).unwrap();
        assert!(ct.starts_with(ENC_PREFIX) && !ct.contains("CANARY") && !ct.contains("Falcon"));
        assert_eq!(decrypt_at_rest(&ct, &key(7)).unwrap(), CANARY);
        assert_eq!(decrypt_at_rest(&ct, &key(8)), Err(CryptError::Failed));
    }

    #[test]
    fn nonce_is_fresh_per_record() {
        let a = encrypt_at_rest(CANARY, &key(1)).unwrap();
        let b = encrypt_at_rest(CANARY, &key(1)).unwrap();
        assert_ne!(a, b);
    }

    #[test]
    fn tampering_and_garbage_are_refused() {
        let ct = encrypt_at_rest("hello", &key(1)).unwrap();
        let mut raw = STANDARD.decode(&ct[ENC_PREFIX.len()..]).unwrap();
        let last = raw.len() - 1;
        raw[last] ^= 1;
        let bad = format!("{ENC_PREFIX}{}", STANDARD.encode(raw));
        assert_eq!(decrypt_at_rest(&bad, &key(1)), Err(CryptError::Failed));
        assert_eq!(decrypt_at_rest("plain text", &key(1)), Err(CryptError::Malformed));
        assert_eq!(decrypt_at_rest(&format!("{ENC_PREFIX}AAAA"), &key(1)), Err(CryptError::Malformed));
    }

    #[test]
    fn sealed_view_keeps_no_text() {
        let v = sealed_view(CANARY, Some(&key(3)));
        assert!(v.starts_with("[SEALED chars=") && !v.contains("CANARY"));
        assert_eq!(v, sealed_view(CANARY, Some(&key(3))), "deterministic: equal texts match");
        assert_ne!(v, sealed_view(CANARY, Some(&key(4))));
        assert_eq!(sealed_view("abc", None), "[SEALED chars=3]");
    }

    #[test]
    fn protect_for_mode_per_mode() {
        let sc = SafetyScanner::new();
        let s = protect_for_mode(&sc, CANARY, PrivacyMode::Standard, Some(&key(1)), None).unwrap();
        assert_eq!((s.protection, s.text.as_str()), ("redacted", CANARY));
        let e = protect_for_mode(&sc, CANARY, PrivacyMode::Encrypted, Some(&key(1)), Some(&key(2))).unwrap();
        assert_eq!(e.protection, "encrypted");
        assert!(!e.text.contains("CANARY") && e.pairs.is_empty() && !e.restorable);
        assert_eq!(decrypt_at_rest(&e.text, &key(1)).unwrap(), CANARY);
        let z = protect_for_mode(&sc, CANARY, PrivacyMode::Sealed, Some(&key(1)), None).unwrap();
        assert_eq!(z.protection, "sealed");
        assert!(!z.text.contains("CANARY") && z.pairs.is_empty() && !z.restorable);
    }

    #[test]
    fn encrypted_without_key_fails_closed() {
        let sc = SafetyScanner::new();
        assert_eq!(protect_for_mode(&sc, CANARY, PrivacyMode::Encrypted, None, None).unwrap_err(), CryptError::BadKey);
    }

    #[test]
    fn sealed_and_encrypted_mint_no_vault_pairs_for_pii() {
        let sc = SafetyScanner::new();
        let t = "mail jane.doe@example.com now";
        for m in [PrivacyMode::Encrypted, PrivacyMode::Sealed] {
            let s = protect_for_mode(&sc, t, m, Some(&key(1)), Some(&key(2))).unwrap();
            assert!(s.pairs.is_empty() && !s.restorable);
            assert!(!s.text.contains("jane.doe"));
        }
    }

    #[test]
    fn encrypted_keeps_secrets_one_way() {
        let sc = SafetyScanner::new();
        let secret = "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH";
        let s = protect_for_mode(&sc, secret, PrivacyMode::Encrypted, Some(&key(1)), None).unwrap();
        let plain = decrypt_at_rest(&s.text, &key(1)).unwrap();
        assert!(!plain.contains("abcdefghijkl"), "a secret is not kept even encrypted");
    }
}

#[cfg(test)]
mod level_tests {
    use super::*;

    const MODES: &[&str] = &["standard", "encrypted", "sealed"];
    const FLAG: &[&str] = &["on", "off"];

    #[test]
    fn nothing_set_is_the_loosest_from_the_install_floor() {
        let r = resolve_levels(MODES, &[None, None, None]).unwrap();
        assert_eq!((r.effective, r.source, r.minimum, r.raised), ("standard", None, "standard", false));
        assert_eq!(r.allowed, vec!["standard", "encrypted", "sealed"]);
    }

    #[test]
    fn the_strictest_level_wins_and_is_named() {
        let r = resolve_levels(MODES, &[Some("encrypted"), None, Some("sealed")]).unwrap();
        assert_eq!((r.effective, r.source, r.minimum, r.raised), ("sealed", Some(2), "encrypted", false));
        assert_eq!(r.allowed, vec!["encrypted", "sealed"]);
    }

    #[test]
    fn a_looser_workspace_value_is_raised_by_the_level_above() {
        let r = resolve_levels(MODES, &[Some("encrypted"), None, Some("standard")]).unwrap();
        assert_eq!((r.effective, r.source, r.raised), ("encrypted", Some(0), true));
        let o = resolve_levels(MODES, &[Some("standard"), Some("sealed"), Some("encrypted")]).unwrap();
        assert_eq!((o.effective, o.source, o.raised), ("sealed", Some(1), true));
    }

    #[test]
    fn an_equal_workspace_value_is_credited_to_the_higher_level() {
        let r = resolve_levels(FLAG, &[Some("off"), None, Some("off")]).unwrap();
        assert_eq!((r.effective, r.source, r.raised), ("off", Some(0), false));
        assert_eq!(r.allowed, vec!["off"]);
    }

    #[test]
    fn a_client_profile_level_only_tightens() {
        let r = resolve_protection("content_storage", &[Some("on"), None, Some("on"), Some("off")]).unwrap();
        assert_eq!((r.effective, r.source), ("off", Some(3)));
        let ws_off = resolve_protection("content_storage", &[None, None, Some("off"), Some("on")]).unwrap();
        assert_eq!((ws_off.effective, ws_off.source, ws_off.raised), ("off", Some(2), true));
        let m = resolve_protection("privacy_mode", &[Some("encrypted"), None, None, Some("standard")]).unwrap();
        assert_eq!((m.effective, m.source, m.raised), ("encrypted", Some(0), true));
        let s = resolve_protection("privacy_mode", &[Some("encrypted"), None, None, Some("sealed")]).unwrap();
        assert_eq!((s.effective, s.source, s.raised), ("sealed", Some(3), false));
        // `allowed` is the floor above it and stricter: the profile may match the floor, never go below it
        assert_eq!((s.minimum, s.allowed), ("encrypted", vec!["encrypted", "sealed"]));
        assert!(!m.allowed.contains(&"standard"));
    }

    #[test]
    fn protection_resolution_refuses_unknowns() {
        assert!(resolve_protection("nope", &[None]).is_err());
        assert!(resolve_protection("debug_logs", &[Some("maybe")]).is_err());
        assert!(resolve_protection("debug_logs", &[None, None, None, None, None]).is_err());
        assert_eq!(PROTECTION_LEVELS[3], "client_profile");
    }

    #[test]
    fn workflow_capture_is_opt_in_and_never_keeps_content_under_sealed() {
        assert_eq!(workflow_capture_effective(None, None, "standard", "on"), Ok(("off", None)));
        assert_eq!(workflow_capture_effective(Some("metadata"), None, "standard", "on"), Ok(("metadata", None)));
        assert_eq!(workflow_capture_effective(Some("content"), None, "encrypted", "on"), Ok(("content", None)));
        assert_eq!(workflow_capture_effective(Some("content"), None, "sealed", "on"), Ok(("metadata", Some("capture_content_sealed"))));
        assert_eq!(workflow_capture_effective(Some("content"), None, "standard", "off"), Ok(("metadata", Some("capture_content_storage_off"))));
        // a level above only lowers it
        assert_eq!(workflow_capture_effective(Some("content"), Some("metadata"), "standard", "on"), Ok(("metadata", None)));
        assert_eq!(workflow_capture_effective(Some("metadata"), Some("off"), "standard", "on"), Ok(("off", None)));
        assert!(workflow_capture_effective(Some("all"), None, "standard", "on").is_err());
        assert!(workflow_capture_effective(Some("content"), None, "loose", "on").is_err());
    }

    #[test]
    fn unknown_values_are_refused() {
        assert!(resolve_levels(FLAG, &[Some("maybe")]).is_err());
        assert!(resolve_levels(FLAG, &[]).is_err());
    }
}
