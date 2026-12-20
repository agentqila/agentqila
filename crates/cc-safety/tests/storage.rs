//! What may be written to storage (cc_content, debug logs): never a corpus value in clear.
use cc_safety::{protect_for_storage, Protection, SafetyScanner};

const KEY: [u8; 32] = [7u8; 32];

/// Fake values, assembled from pieces so no contiguous credential sits in the source.
fn corpus() -> Vec<String> {
    vec![
        "alice@example.com".to_string(),
        "123-45-6789".to_string(),
        ["AK", "IA", "ABCDEFGHIJKLMNOP"].concat(),
        ["gh", "p_", "a1B2c3D4e5a1B2c3D4e5a1B2c3D4e5a1B2c3"].concat(),
        ["supersecret", "123"].concat(),
    ]
}

fn text() -> String {
    let c = corpus();
    format!("Mail {} ssn {} aws {} gh {} and password = \"{}\" done", c[0], c[1], c[2], c[3], c[4])
}

#[test]
fn the_corpus_is_detected() {
    let scan = SafetyScanner::new().scan(&text());
    let pii: Vec<&str> = scan.pii.iter().map(|m| m.pii_type.as_str()).collect();
    let secrets: Vec<&str> = scan.secrets.iter().map(|m| m.secret_type.as_str()).collect();
    for t in ["email", "ssn"] {
        assert!(pii.contains(&t), "{t} not detected: {pii:?}");
    }
    for t in ["aws_key", "github_token", "generic_secret"] {
        assert!(secrets.contains(&t), "{t} not detected: {secrets:?}");
    }
}

#[test]
fn secrets_only_redaction_keeps_pii_verbatim() {
    let (out, _) = SafetyScanner::new().scan_and_redact_secrets(&text());
    assert!(out.contains("alice@example.com") && out.contains("123-45-6789"));
    for v in &corpus()[2..] {
        assert!(!out.contains(v.as_str()), "{v} survived: {out}");
    }
    assert!(out.contains("[REDACTED_SECRET_1]"));
}

#[test]
fn redacted_mode_removes_every_corpus_value() {
    let s = protect_for_storage(&SafetyScanner::new(), &text(), None);
    assert_eq!(s.protection, Protection::Redacted);
    assert_eq!(s.protection.as_str(), "redacted");
    for v in corpus() {
        assert!(!s.text.contains(&v), "{v} survived: {}", s.text);
    }
    assert!(s.pairs.is_empty());
    assert!(s.secrets_redacted >= 3 && s.pii_found >= 2);
    assert!(!s.restorable());
}

#[test]
fn tokenized_mode_keys_pii_and_still_redacts_secrets_one_way() {
    let s = protect_for_storage(&SafetyScanner::new(), &text(), Some(&KEY));
    assert_eq!(s.protection, Protection::Tokenized);
    assert_eq!(s.protection.as_str(), "tokenized");
    for v in corpus() {
        assert!(!s.text.contains(&v), "{v} survived: {}", s.text);
    }
    let values: Vec<&str> = s.pairs.iter().map(|(_, v)| v.as_str()).collect();
    assert!(values.contains(&"alice@example.com") && values.contains(&"123-45-6789"), "{values:?}");
    for secret in &corpus()[2..] {
        assert!(!values.contains(&secret.as_str()), "a secret went to the vault: {secret}");
    }
    for (token, _) in &s.pairs {
        assert!(s.text.contains(token.as_str()));
    }
    assert!(!s.restorable(), "a redacted secret makes the row not losslessly restorable");
}

#[test]
fn pii_only_text_is_restorable_when_tokenized() {
    let original = "write to alice@example.com today";
    let s = protect_for_storage(&SafetyScanner::new(), original, Some(&KEY));
    assert!(s.restorable());
    assert_eq!(s.pairs.len(), 1);
    let (token, value) = &s.pairs[0];
    assert!(token.starts_with("EMAIL_") && token.len() == "EMAIL_".len() + 12, "{token}");
    assert_eq!(s.text.replace(token.as_str(), value), original);
}

#[test]
fn clean_text_is_stored_unchanged() {
    let s = protect_for_storage(&SafetyScanner::new(), "fn main() { println!(\"hi\"); }", None);
    assert_eq!(s.text, "fn main() { println!(\"hi\"); }");
    assert_eq!((s.secrets_redacted, s.pii_found), (0, 0));
}

#[test]
fn lowercasing_that_changes_byte_length_does_not_panic() {
    // U+0130 lowercases to two chars (3 bytes vs 2): offsets in the lowered text must not be used on the original.
    let t = format!("{} I will kill you", "\u{130}".repeat(5));
    let scan = SafetyScanner::new().scan(&t);
    assert!(!scan.moderation.is_empty());
    for m in &scan.moderation {
        assert!(m.matched.is_empty(), "moderation never keeps the matched text");
        assert!(t[m.start..m.end].to_lowercase().contains("kill you"));
    }
    let s = protect_for_storage(&SafetyScanner::new(), &t, None);
    assert!(s.text.contains("kill"));
}

#[test]
fn url_credentials_are_a_secret_and_never_reach_the_vault() {
    let pw = ["hunter", "2pass"].concat();
    let t = format!("db = postgres://bob:{pw}@db.example.com/app ok");
    let s = protect_for_storage(&SafetyScanner::new(), &t, Some(&KEY));
    assert!(!s.text.contains(&pw), "{}", s.text);
    assert!(s.pairs.iter().all(|(_, v)| !v.contains(&pw)));
    assert!(s.secrets_redacted >= 1 && !s.restorable());
    let r = protect_for_storage(&SafetyScanner::new(), &t, None);
    assert!(!r.text.contains(&pw), "{}", r.text);
}

#[test]
fn a_secret_glued_to_an_email_is_still_redacted() {
    let gh = corpus()[3].clone();
    let t = format!("token=alice@example.com{gh}");
    let s = protect_for_storage(&SafetyScanner::new(), &t, Some(&KEY));
    assert!(!s.text.contains(&gh), "{}", s.text);
    assert!(!s.restorable());
}

#[test]
fn pii_found_counts_raw_matches_in_both_modes() {
    let t = "a@example.com and b@example.com";
    let a = protect_for_storage(&SafetyScanner::new(), t, None);
    let b = protect_for_storage(&SafetyScanner::new(), t, Some(&KEY));
    assert_eq!((a.pii_found, b.pii_found), (2, 2));
}

// --- Known limits: secrets glued to neighbouring word characters are not detected. ---
// known limit — documented in docs/security.md; if this starts failing, the scanner got stricter: update the doc and
// flip the assertion.

fn secret_types(text: &str) -> Vec<String> {
    SafetyScanner::new().scan(text).secrets.iter().map(|m| m.secret_type.clone()).collect()
}

#[test]
fn known_limit_aws_key_glued_to_preceding_word_characters_is_not_detected() {
    // known limit — documented in docs/security.md; if this starts failing, the scanner got stricter: update the doc
    // and flip the assertion.
    let t = ["alice@example.com", "AK", "IA", "ABCDEFGHIJKLMNOP"].concat();
    assert!(!secret_types(&t).contains(&"aws_key".to_string()), "{:?}", secret_types(&t));
}

#[test]
fn known_limit_openai_key_glued_to_preceding_word_characters_is_not_detected() {
    // known limit — documented in docs/security.md; if this starts failing, the scanner got stricter: update the doc
    // and flip the assertion.
    let t = ["foo", "sk", "-", "abcdefghij1234567890abcd"].concat();
    assert!(secret_types(&t).is_empty(), "{:?}", secret_types(&t));
}

#[test]
fn known_limit_bearer_token_glued_to_preceding_word_characters_is_not_detected() {
    // known limit — documented in docs/security.md; if this starts failing, the scanner got stricter: update the doc
    // and flip the assertion.
    let t = ["foo", "Bear", "er ", "abcdefghij1234567890abcd"].concat();
    assert!(secret_types(&t).is_empty(), "{:?}", secret_types(&t));
}

#[test]
fn known_limit_anthropic_key_glued_to_preceding_word_characters_is_not_detected() {
    // known limit — documented in docs/security.md; if this starts failing, the scanner got stricter: update the doc
    // and flip the assertion.
    let t = ["foo", "sk", "-ant-", "api03-", "abcdefghij1234567890abcd"].concat();
    assert!(secret_types(&t).is_empty(), "{:?}", secret_types(&t));
}

#[test]
fn known_limit_github_token_glued_on_the_trailing_side_is_not_detected() {
    // known limit — documented in docs/security.md; if this starts failing, the scanner got stricter: update the doc
    // and flip the assertion.
    let t = ["foo", &corpus()[3], "bar"].concat();
    assert!(secret_types(&t).is_empty(), "{:?}", secret_types(&t));
}
