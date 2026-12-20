//! Deterministic PII tokenization.
//!
//! `SafetyScanner::scan_and_redact` (see `scanner.rs`) is one-way: the real
//! value is replaced with a placeholder and gone. Some callers need the
//! opposite shape — send a stand-in to the LLM, get a stand-in back in its
//! response, then substitute the real value back in before a human reads
//! it. That requires a token that's the same every time the same value
//! shows up (so the LLM can still reason about identity/coreference) and a
//! reversible mapping kept elsewhere (the vault store — see
//! `python/context_compiler/vault.py`; this module only produces the token).
//!
//! `blake3::keyed_hash` is a proper MAC: the token depends on both the
//! value and a secret key, so it reveals nothing about the original value
//! on its own — reversing it requires looking the token up in the vault
//! store, not inverting the hash.

/// Deterministically tokenize a PII value. `(key, pii_type, value)` always
/// produces the same token; changing any of the three changes it. The
/// token is `{PII_TYPE}_{12 hex chars}` (48 bits of the MAC) — short enough
/// to read in a transcript, long enough that collisions between distinct
/// real-world values are not a practical concern for this use case.
pub fn tokenize_pii(key: &[u8; 32], pii_type: &str, value: &str) -> String {
    let hash = blake3::keyed_hash(key, value.as_bytes());
    let hex = hash.to_hex();
    format!("{}_{}", pii_type.to_uppercase(), &hex.as_str()[..12])
}

/// Format-preserving tokenization: the output has the exact same length
/// and character-class shape as `value` — a digit stays a digit, an
/// uppercase letter stays an uppercase letter, a lowercase letter stays
/// lowercase, and anything else (`@`, `.`, `-`, spaces, parentheses, ...)
/// is copied through verbatim. An SSN tokenizes to something that still
/// looks like `###-##-####`; an email tokenizes to something that still
/// looks like `name@domain.tld`. That matters when the token has to
/// survive a downstream format check (a regex validator, a field with a
/// fixed pattern) that would reject `tokenize_pii`'s `TYPE_hex` shape.
///
/// This does **not** need to be an invertible cipher (unlike classic
/// format-preserving encryption, FF1/FF3): nothing here is ever decoded
/// back into `value` by running this function in reverse. Reversal is the
/// vault's job — it stores `token -> encrypted(value)` and looks it up —
/// so this only needs to be deterministic and shaped, not reversible on
/// its own. Per-position substitutes are drawn from a keyed BLAKE3 XOF
/// keystream seeded by `(key, pii_type, value)`, so the same input always
/// reshuffles to the same output, and changing any one of the three changes
/// every substituted position.
pub fn tokenize_pii_fpt(key: &[u8; 32], pii_type: &str, value: &str) -> String {
    let mut hasher = blake3::Hasher::new_keyed(key);
    hasher.update(pii_type.as_bytes());
    hasher.update(value.as_bytes());
    let mut keystream = hasher.finalize_xof();

    let mut byte = [0u8; 1];
    value
        .chars()
        .map(|ch| {
            if ch.is_ascii_digit() {
                keystream.fill(&mut byte);
                (b'0' + byte[0] % 10) as char
            } else if ch.is_ascii_uppercase() {
                keystream.fill(&mut byte);
                (b'A' + byte[0] % 26) as char
            } else if ch.is_ascii_lowercase() {
                keystream.fill(&mut byte);
                (b'a' + byte[0] % 26) as char
            } else {
                // Punctuation, whitespace, and any non-ASCII-alnum
                // character preserves the original shape (`@`, `.`, `-`,
                // spaces, ...) rather than being substituted.
                ch
            }
        })
        .collect()
}

/// Scan `content` for PII and replace each match with a deterministic
/// token instead of `SafetyScanner::scan_and_redact`'s one-way placeholder.
/// Returns the tokenized text plus `(token, original_value)` for every
/// substitution made — the caller (the vault store) is what makes this
/// reversible by remembering those pairs; this function itself never
/// stores anything.
///
/// Secrets are deliberately left untouched here (unlike PII): the existing
/// `on_secrets="block"` guardrail path needs to see the raw secret to
/// decide to block the whole request, and tokenizing it first would defeat
/// that check.
///
/// Overlap handling is lifted from `SafetyScanner::scan_and_redact`
/// (`scanner.rs`): matches are sorted by start ascending / length
/// descending, and an overlapping match is merged into the one that
/// started first rather than double-counted.
pub fn scan_and_tokenize(
    scanner: &crate::scanner::SafetyScanner,
    content: &str,
    key: &[u8; 32],
    format_preserving: bool,
) -> (String, Vec<(String, String)>) {
    let scan = scanner.scan(content);
    if scan.pii.is_empty() {
        return (content.to_string(), vec![]);
    }
    let raw: Vec<(usize, usize, String)> = scan
        .pii
        .iter()
        .map(|m| (m.start, m.end, m.pii_type.clone()))
        .collect();
    tokenize_spans(content, raw, key, format_preserving)
}

/// [`scan_and_tokenize`] restricted to the PII types `keep` accepts, and never inside a secret: a PII match that
/// overlaps a secret match (the password part of `postgres://user:pass@host`) is left as it is, so the secret guard
/// still sees the whole secret. Used by the request vault (`restore::RequestVault`).
pub fn scan_and_tokenize_filtered(
    scanner: &crate::scanner::SafetyScanner,
    content: &str,
    key: &[u8; 32],
    format_preserving: bool,
    keep: &dyn Fn(&str) -> bool,
) -> (String, Vec<(String, String)>) {
    let scan = scanner.scan_pii_and_secrets(content);
    let secrets: Vec<(usize, usize)> = scan.secrets.iter().map(|s| (s.start, s.end)).collect();
    let raw: Vec<(usize, usize, String)> = scan
        .pii
        .iter()
        .filter(|m| keep(&m.pii_type))
        .filter(|m| !secrets.iter().any(|&(s, e)| m.start < e && s < m.end))
        .map(|m| (m.start, m.end, m.pii_type.clone()))
        .collect();
    if raw.is_empty() {
        return (content.to_string(), vec![]);
    }
    tokenize_spans(content, raw, key, format_preserving)
}

fn tokenize_spans(
    content: &str,
    mut raw: Vec<(usize, usize, String)>,
    key: &[u8; 32],
    format_preserving: bool,
) -> (String, Vec<(String, String)>) {
    raw.sort_by(|a, b| a.0.cmp(&b.0).then(b.1.cmp(&a.1)));

    let mut non_overlapping: Vec<(usize, usize, String)> = Vec::new();
    for rep in raw {
        if let Some(last) = non_overlapping.last_mut() {
            if rep.0 < last.1 {
                last.1 = last.1.max(rep.1);
                continue; // overlaps the previous match — skip, keep the wider one
            }
        }
        non_overlapping.push(rep);
    }

    let mut tokenized = String::with_capacity(content.len());
    let mut pairs = Vec::with_capacity(non_overlapping.len());
    let mut cursor = 0;
    for (start, end, pii_type) in non_overlapping {
        let value = &content[start..end];
        let token = if format_preserving {
            tokenize_pii_fpt(key, &pii_type, value)
        } else {
            tokenize_pii(key, &pii_type, value)
        };
        tokenized.push_str(&content[cursor..start]);
        tokenized.push_str(&token);
        pairs.push((token, value.to_string()));
        cursor = end;
    }
    tokenized.push_str(&content[cursor..]);

    (tokenized, pairs)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(byte: u8) -> [u8; 32] {
        [byte; 32]
    }

    #[test]
    fn same_key_and_value_always_produce_the_same_token() {
        let t1 = tokenize_pii(&key(7), "email", "alice@example.com");
        let t2 = tokenize_pii(&key(7), "email", "alice@example.com");
        assert_eq!(t1, t2);
    }

    #[test]
    fn different_values_produce_different_tokens() {
        let t1 = tokenize_pii(&key(7), "email", "alice@example.com");
        let t2 = tokenize_pii(&key(7), "email", "bob@example.com");
        assert_ne!(t1, t2);
    }

    #[test]
    fn different_keys_produce_different_tokens_for_the_same_value() {
        let t1 = tokenize_pii(&key(7), "email", "alice@example.com");
        let t2 = tokenize_pii(&key(9), "email", "alice@example.com");
        assert_ne!(t1, t2);
    }

    #[test]
    fn token_is_prefixed_with_the_pii_type() {
        let token = tokenize_pii(&key(1), "email", "alice@example.com");
        assert!(token.starts_with("EMAIL_"));
        let token = tokenize_pii(&key(1), "ssn", "123-45-6789");
        assert!(token.starts_with("SSN_"));
    }

    #[test]
    fn fpt_preserves_length_and_character_classes() {
        let value = "alice@example.com";
        let token = tokenize_pii_fpt(&key(3), "email", value);
        assert_eq!(token.len(), value.len());
        for (orig, tok) in value.chars().zip(token.chars()) {
            assert_eq!(orig.is_ascii_digit(), tok.is_ascii_digit());
            assert_eq!(orig.is_ascii_uppercase(), tok.is_ascii_uppercase());
            assert_eq!(orig.is_ascii_lowercase(), tok.is_ascii_lowercase());
            if !orig.is_ascii_alphanumeric() {
                assert_eq!(orig, tok, "punctuation must be preserved verbatim");
            }
        }
    }

    #[test]
    fn fpt_preserves_ssn_shape() {
        let token = tokenize_pii_fpt(&key(3), "ssn", "123-45-6789");
        assert_eq!(token.len(), "123-45-6789".len());
        assert_eq!(&token[3..4], "-");
        assert_eq!(&token[6..7], "-");
        assert!(token.chars().enumerate().all(|(i, c)| {
            if i == 3 || i == 6 { c == '-' } else { c.is_ascii_digit() }
        }));
    }

    #[test]
    fn fpt_is_deterministic() {
        let t1 = tokenize_pii_fpt(&key(3), "email", "alice@example.com");
        let t2 = tokenize_pii_fpt(&key(3), "email", "alice@example.com");
        assert_eq!(t1, t2);
    }

    #[test]
    fn fpt_different_values_produce_different_tokens() {
        let t1 = tokenize_pii_fpt(&key(3), "email", "alice@example.com");
        let t2 = tokenize_pii_fpt(&key(3), "email", "bob@example.com");
        assert_ne!(t1, t2);
    }

    #[test]
    fn fpt_never_equals_the_original_value() {
        // Not a security property (a collision would just mean the vault
        // stores value -> value), but a sanity check that substitution is
        // actually happening for ordinary inputs.
        let token = tokenize_pii_fpt(&key(3), "email", "alice@example.com");
        assert_ne!(token, "alice@example.com");
    }

    #[test]
    fn scan_and_tokenize_replaces_pii_and_returns_pairs() {
        let scanner = crate::scanner::SafetyScanner::new();
        let (tokenized, pairs) = scan_and_tokenize(
            &scanner,
            "Contact alice@example.com about the order.",
            &key(5),
            false,
        );
        assert!(!tokenized.contains("alice@example.com"));
        assert_eq!(pairs.len(), 1);
        assert_eq!(pairs[0].1, "alice@example.com");
        assert!(tokenized.contains(&pairs[0].0));
    }

    #[test]
    fn scan_and_tokenize_is_deterministic_across_calls() {
        let scanner = crate::scanner::SafetyScanner::new();
        let text = "Contact alice@example.com about the order.";
        let (t1, _) = scan_and_tokenize(&scanner, text, &key(5), false);
        let (t2, _) = scan_and_tokenize(&scanner, text, &key(5), false);
        assert_eq!(t1, t2);
    }

    #[test]
    fn scan_and_tokenize_fpt_preserves_shape_in_place() {
        let scanner = crate::scanner::SafetyScanner::new();
        let (tokenized, pairs) = scan_and_tokenize(
            &scanner,
            "Contact alice@example.com about the order.",
            &key(5),
            true,
        );
        assert_eq!(tokenized.len(), "Contact alice@example.com about the order.".len());
        assert_eq!(pairs[0].0.len(), "alice@example.com".len());
    }

    #[test]
    fn scan_and_tokenize_no_pii_is_a_no_op() {
        let scanner = crate::scanner::SafetyScanner::new();
        let (tokenized, pairs) = scan_and_tokenize(&scanner, "nothing sensitive here", &key(5), false);
        assert_eq!(tokenized, "nothing sensitive here");
        assert!(pairs.is_empty());
    }
}
