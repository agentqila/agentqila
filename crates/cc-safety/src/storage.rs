//! What may be written to storage — stored content (`cc_content`), debug logs — and how.
//!
//! The rule: never the raw text. Secrets are always replaced one-way (`[REDACTED_SECRET_n]`), so a credential is
//! never kept anywhere, not even encrypted. PII is either replaced one-way (`[EMAIL_1]`) or, when the caller has a
//! vault key, by a keyed `TYPE_<12 hex>` token (`vault::scan_and_tokenize`, not format-preserving, so the token is
//! recognisable for restore); the caller encrypts each `(token, value)` pair into the vault and writes the value
//! nowhere else. This is the one storage decision; hosts call it and only do the I/O.

use crate::scanner::SafetyScanner;
use crate::vault::scan_and_tokenize;

/// How a stored text was protected.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Protection {
    /// PII and secrets replaced by one-way placeholders; the original is not recoverable.
    Redacted,
    /// Secrets replaced one-way; PII replaced by keyed tokens the vault can reverse.
    Tokenized,
}

impl Protection {
    /// The value stored in `cc_content.protection`.
    pub fn as_str(&self) -> &'static str {
        match self {
            Protection::Redacted => "redacted",
            Protection::Tokenized => "tokenized",
        }
    }
}

/// A text made safe to store.
#[derive(Debug, Clone)]
pub struct StoredText {
    /// The text to store.
    pub text: String,
    /// How it was protected.
    pub protection: Protection,
    /// `(token, original value)` for every PII token minted (empty when `Redacted`). The caller encrypts the values
    /// into the vault and writes them nowhere else.
    pub pairs: Vec<(String, String)>,
    /// Secrets replaced one-way.
    pub secrets_redacted: usize,
    /// PII values found (redacted or tokenized).
    pub pii_found: usize,
}

impl StoredText {
    /// True when the vault can give back the exact original: tokenized and no secret was redacted.
    pub fn restorable(&self) -> bool {
        self.protection == Protection::Tokenized && self.secrets_redacted == 0
    }
}

/// Make `content` safe to store: secrets one-way; PII tokenized with `vault_key` when given, else one-way.
pub fn protect_for_storage(scanner: &SafetyScanner, content: &str, vault_key: Option<&[u8; 32]>) -> StoredText {
    let (without_secrets, scan) = scanner.scan_and_redact_secrets(content);
    let secrets_redacted = scan.secrets.len();
    match vault_key {
        Some(key) => {
            let (text, pairs) = scan_and_tokenize(scanner, &without_secrets, key, false);
            // Raw PII matches, as in the redacted branch (pairs are merged/deduplicated spans).
            let pii_found = scanner.scan(&without_secrets).pii.len();
            StoredText { text, protection: Protection::Tokenized, pairs, secrets_redacted, pii_found }
        }
        None => {
            let (text, pii_scan) = scanner.scan_and_redact_pii(&without_secrets);
            StoredText {
                text,
                protection: Protection::Redacted,
                pairs: Vec::new(),
                secrets_redacted,
                pii_found: pii_scan.pii.len(),
            }
        }
    }
}
