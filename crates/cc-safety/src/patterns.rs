//! Built-in PII and secret detection patterns.

use regex::Regex;

/// Validate a credit card number using the Luhn algorithm.
/// Returns true only for sequences that pass the checksum.
pub fn luhn_check(number: &str) -> bool {
    let digits: Vec<u32> = number
        .chars()
        .filter(|c| c.is_ascii_digit())
        .map(|c| c.to_digit(10).unwrap())
        .collect();

    if digits.len() < 13 || digits.len() > 19 {
        return false;
    }

    // Must start with valid card prefix: 3(Amex), 4(Visa), 5(MC), 6(Discover)
    let first = digits[0];
    if first != 3 && first != 4 && first != 5 && first != 6 {
        return false;
    }

    let mut sum = 0u32;
    let mut double = false;
    for &d in digits.iter().rev() {
        let mut val = d;
        if double {
            val *= 2;
            if val > 9 {
                val -= 9;
            }
        }
        sum += val;
        double = !double;
    }
    sum.is_multiple_of(10)
}

/// Validate an SSN string (format: AAA-GG-SSSS).
/// Rejects invalid area numbers: 000, 666, and 900-999.
/// Rejects group number 00 and serial number 0000.
/// Not used by the scanner since content protection slice 2 (every SSN shape is PII there, ITINs included): kept
/// as a public validator for a caller that needs "issued range" (none in this workspace today).
pub fn ssn_check(ssn: &str) -> bool {
    let parts: Vec<&str> = ssn.split('-').collect();
    if parts.len() != 3 {
        return false;
    }
    let area: u16 = match parts[0].parse() {
        Ok(n) => n,
        Err(_) => return false,
    };
    let group: u16 = match parts[1].parse() {
        Ok(n) => n,
        Err(_) => return false,
    };
    let serial: u16 = match parts[2].parse() {
        Ok(n) => n,
        Err(_) => return false,
    };
    // Reject invalid area numbers
    if area == 0 || area == 666 || area >= 900 {
        return false;
    }
    // Reject invalid group and serial
    if group == 0 || serial == 0 {
        return false;
    }
    true
}

/// Built-in PII patterns. Returns (type_name, compiled_regex) pairs.
pub fn built_in_pii_patterns() -> Vec<(String, Regex)> {
    vec![
        ("email".to_string(),
         Regex::new(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b").unwrap()),
        ("phone_us".to_string(),
         Regex::new(r"\b(?:\+?1[-.\s]?)?\(?[2-9]\d{2}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b").unwrap()),
        ("phone_intl".to_string(),
         Regex::new(r"\b\+[1-9]\d{6,14}\b").unwrap()),
        ("ssn".to_string(),
         Regex::new(r"\b\d{3}-\d{2}-\d{4}\b").unwrap()),
        ("credit_card".to_string(),
         Regex::new(r"\b[3-6]\d{3}[- ]?\d{4}[- ]?\d{4}[- ]?\d{1,7}\b").unwrap()),
        ("ipv4".to_string(),
         Regex::new(r"\b(?:25[0-5]|2[0-4]\d|[01]?\d\d?)(?:\.(?:25[0-5]|2[0-4]\d|[01]?\d\d?)){3}\b").unwrap()),
    ]
}

/// Built-in secret/credential patterns. Returns (type_name, compiled_regex) pairs.
pub fn built_in_secret_patterns() -> Vec<(String, Regex)> {
    vec![
        ("aws_key".to_string(),
         Regex::new(r"\bAKIA[0-9A-Z]{16}\b").unwrap()),
        ("github_token".to_string(),
         Regex::new(r"ghp_[a-zA-Z0-9]{36}\b").unwrap()),
        // Before openai_key: an Anthropic key also starts with "sk-", and the scanner
        // keeps only the first pattern that claims a span.
        ("anthropic_key".to_string(),
         Regex::new(r"\bsk-ant-[A-Za-z0-9]+-[A-Za-z0-9_\-]{20,}").unwrap()),
        // Legacy keys and sk-proj-/sk-svcacct- style keys (dashes and underscores in the
        // body). Hyphenated words match this too; `plausible_secret` filters them out.
        ("openai_key".to_string(),
         Regex::new(r"\bsk-[A-Za-z0-9_\-]{20,}").unwrap()),
        // Other model-provider keys. Each is a fixed prefix plus a long alphanumeric run;
        // `plausible_secret` requires a digit so an identifier that merely starts with the
        // prefix (for example a `fw_` function name) is not flagged.
        ("xai_key".to_string(),
         Regex::new(r"\bxai-[A-Za-z0-9]{20,}\b").unwrap()),
        ("groq_key".to_string(),
         Regex::new(r"\bgsk_[A-Za-z0-9]{40,}\b").unwrap()),
        ("perplexity_key".to_string(),
         Regex::new(r"\bpplx-[A-Za-z0-9]{32,}\b").unwrap()),
        ("fireworks_key".to_string(),
         Regex::new(r"\bfw_[A-Za-z0-9]{20,}\b").unwrap()),
        ("generic_secret".to_string(),
         Regex::new(r#"(?i)(?:password|secret|token|api_key|apikey)\s*[=:]\s*["'][^"']{4,}["']"#).unwrap()),
        // scheme://user:password@host — the whole URL is the secret (the password is never kept anywhere).
        ("url_credentials".to_string(),
         Regex::new(r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:/@]+:[^\s@/]+@[^\s/]+").unwrap()),
        ("bearer_token".to_string(),
         Regex::new(r"\bBearer\s+[a-zA-Z0-9._\-]{20,}\b").unwrap()),
        // Task 8b (review I-1). Each is bounded below the stream hold (256 chars) except the JWT, which
        // `stream_hold::OPEN_SECRET` holds from its `eyJ` start. The header of a PEM private key is the secret's
        // marker: the body (base64, often wrapped) need not be matched.
        ("pem_private_key".to_string(),
         Regex::new(r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY-----").unwrap()),
        ("stripe_key".to_string(),
         Regex::new(r"\b(?:sk|rk|pk)_live_[A-Za-z0-9]{16,200}\b|\b(?:sk|rk)_test_[A-Za-z0-9]{16,200}\b").unwrap()),
        ("slack_token".to_string(),
         Regex::new(r"\bxox[abprs]-[A-Za-z0-9-]{10,200}\b").unwrap()),
        ("google_api_key".to_string(),
         Regex::new(r"\bAIza[0-9A-Za-z_\-]{35}").unwrap()),
        // Header and payload are base64url JSON objects, so both start with `eyJ` ("{\"").
        ("jwt".to_string(),
         Regex::new(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}").unwrap()),
    ]
}

/// Post-filter for regex secret matches (like Luhn for card numbers): false for a
/// match that has the shape of a pattern but not of a real credential.
///
/// `openai_key` must contain a random-looking run: one dash/underscore-separated
/// segment of 20+ ASCII alphanumerics with at least one digit. Real keys always
/// have one (legacy keys are 48 random alphanumerics; project keys are long
/// base64url runs), while slugs such as a file named after a "sk-" library
/// tutorial are short words.
pub fn plausible_secret(secret_type: &str, matched: &str) -> bool {
    match secret_type {
        "openai_key" => matched
            .get(3..)
            .unwrap_or("")
            .split(['-', '_'])
            .any(|seg| seg.len() >= 20 && seg.bytes().all(|b| b.is_ascii_alphanumeric())
                 && seg.bytes().any(|b| b.is_ascii_digit())),
        "xai_key" | "groq_key" | "perplexity_key" | "fireworks_key" => {
            matched.bytes().any(|b| b.is_ascii_digit())
        }
        // A random key body has a digit and is not a placeholder made of one repeated character
        // (`sk_test_xxxxxxxxxxxxxxxx`, `xoxb-your-token-here`).
        "stripe_key" | "slack_token" => {
            let body = matched.splitn(3, ['_', '-']).last().unwrap_or("");
            body.bytes().any(|b| b.is_ascii_digit())
                && body.bytes().filter(|b| b.is_ascii_alphanumeric()).collect::<std::collections::BTreeSet<_>>().len() >= 6
        }
        _ => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_email() {
        let patterns = built_in_pii_patterns();
        let (_, re) = patterns.iter().find(|(t, _)| t == "email").unwrap();
        assert!(re.is_match("contact alice@example.com today"));
        assert!(!re.is_match("no email here"));
    }

    #[test]
    fn detects_ssn() {
        let patterns = built_in_pii_patterns();
        let (_, re) = patterns.iter().find(|(t, _)| t == "ssn").unwrap();
        assert!(re.is_match("SSN: 123-45-6789"));
        assert!(!re.is_match("not-a-ssn 12-345-6789"));
    }

    #[test]
    fn detects_aws_key() {
        let patterns = built_in_secret_patterns();
        let (_, re) = patterns.iter().find(|(t, _)| t == "aws_key").unwrap();
        assert!(re.is_match("key: AKIAIOSFODNN7EXAMPLE"));
    }

    #[test]
    fn detects_generic_secret() {
        let patterns = built_in_secret_patterns();
        let (_, re) = patterns.iter().find(|(t, _)| t == "generic_secret").unwrap();
        assert!(re.is_match(r#"password = "mysecretpass""#));
        assert!(re.is_match(r#"API_KEY: 'sk-abc123def456'"#));
    }

    fn secret_re(name: &str) -> Regex {
        built_in_secret_patterns().into_iter().find(|(t, _)| t == name).unwrap().1
    }

    // Fake keys are assembled at run time so this source never contains a key-shaped literal.
    fn fake(prefix: &[&str], body: &str) -> String { format!("{}{}", prefix.concat(), body) }

    #[test]
    fn detects_anthropic_key() {
        let re = secret_re("anthropic_key");
        let body = format!("{}-{}_{}", "B".repeat(30), "c".repeat(10), "D9".repeat(10));
        let key = fake(&["sk", "-ant-", "api03-"], &body);
        let hay = format!("export ANTHROPIC_API_KEY={key} # x");
        let m = re.find(&hay).expect("anthropic key matched");
        assert_eq!(m.as_str(), key);
        assert!(re.is_match(&fake(&["sk", "-ant-", "admin01-"], &"x".repeat(24))));
        // Negatives: too short a body, no word segment, and plain prose.
        assert!(!re.is_match(&fake(&["sk", "-ant-", "api03-"], "short")));
        assert!(!re.is_match(&fake(&["sk", "-ant-"], &"B".repeat(30))));
        assert!(!re.is_match("the sk-ant prefix is documented here"));
    }

    /// Regex match that passes the post-filter, as the scanner applies them.
    fn openai_match(text: &str) -> Option<String> {
        let re = secret_re("openai_key");
        let found = re.find_iter(text).map(|m| m.as_str().to_string()).find(|m| plausible_secret("openai_key", m));
        found
    }

    #[test]
    fn openai_key_accepts_project_keys_and_dashes() {
        let legacy = fake(&["sk", "-"], &"A1b2C3d4E5".repeat(5));
        let project = fake(&["sk", "-proj-"],
                           &format!("{}-{}_{}", "aB3dE6gH9jK2mN5pQ8sT1vW4", "xY7z", "Q0rS".repeat(10)));
        let svc = fake(&["sk", "-svcacct-"], &format!("{}_{}", "Z9".repeat(16), "u-v"));
        assert_eq!(openai_match(&format!("key={legacy}")).as_deref(), Some(legacy.as_str()));
        assert_eq!(openai_match(&format!("key={project} end")).as_deref(), Some(project.as_str()));
        assert_eq!(openai_match(&format!("OPENAI_API_KEY={svc}")).as_deref(), Some(svc.as_str()));
        assert!(openai_match(&fake(&["sk", "-"], "abc123")).is_none());
        assert!(openai_match("task-runner-disk-cleanup-scheduler-job").is_none()); // "sk-" inside a word
    }

    #[test]
    fn openai_key_ignores_hyphenated_words() {
        for slug in [
            fake(&["sk", "-"], "learn-pipeline-tutorial"),
            fake(&["sk", "-"], "learn-pipeline-tutorial-2"),
            fake(&["sk", "-"], "some-long-hyphenated-file-name-here"),
            fake(&["sk", "-"], "learn_model_selection_cross_validation_v2"),
            fake(&["sk", "-"], &"a".repeat(40)), // long, but no digit
        ] {
            assert!(openai_match(&format!("see {slug}.ipynb")).is_none(), "{slug}");
        }
    }

    #[test]
    fn anthropic_key_is_counted_once() {
        use crate::scanner::SafetyScanner;
        let key = fake(&["sk", "-ant-", "api03-"], &"Q".repeat(40));
        let scan = SafetyScanner::new().scan(&format!("token {key} here"));
        assert_eq!(scan.secrets.len(), 1, "{:?}", scan.secrets.iter().map(|m| &m.secret_type).collect::<Vec<_>>());
        assert_eq!(scan.secrets[0].secret_type, "anthropic_key");
    }

    #[test]
    fn scanner_skips_slugs_but_finds_keys() {
        use crate::scanner::SafetyScanner;
        let scanner = SafetyScanner::new();
        let slug = fake(&["sk", "-"], "learn-pipeline-tutorial");
        assert!(scanner.scan(&format!("open {slug}.md")).secrets.is_empty());
        let key = fake(&["sk", "-"], &"A1b2C3d4E5".repeat(5));
        assert_eq!(scanner.scan(&format!("key {key}")).secrets.len(), 1);
    }

    fn scan_types(text: &str) -> Vec<String> {
        use crate::scanner::SafetyScanner;
        SafetyScanner::new().scan(text).secrets.iter().map(|m| m.secret_type.clone()).collect()
    }

    #[test]
    fn detects_xai_groq_perplexity_fireworks_keys() {
        let cases = [
            ("xai_key", fake(&["xai", "-"], &"Ab3dE6gH9j".repeat(8))),
            ("groq_key", fake(&["gsk", "_"], &"Zy8xW5vU2t".repeat(5))),
            ("perplexity_key", fake(&["pplx", "-"], &"Qr7sT4uV1w".repeat(4))),
            ("fireworks_key", fake(&["fw", "_"], &"Mn6bV3cX0z".repeat(3))),
        ];
        for (kind, key) in cases {
            let found = scan_types(&format!("export KEY={key} # x"));
            assert_eq!(found, vec![kind.to_string()], "{kind}");
        }
    }

    #[test]
    fn new_provider_keys_ignore_short_and_word_lookalikes() {
        for text in [
            fake(&["xai", "-"], "short1"),
            fake(&["gsk", "_"], "abc123"),
            fake(&["pplx", "-"], "tooshort123"),
            fake(&["fw", "_"], "initializeNetworkConfigurationHandler"), // no digit: an identifier
            fake(&["pplx", "-"], &"a".repeat(40)),                         // no digit
            "the xai- and gsk_ prefixes are documented".to_string(),
            "prefixfw_Mn6bV3cX0zMn6bV3cX0zMn6b".to_string(), // inside a longer word
        ] {
            assert!(scan_types(&format!("see {text} here")).is_empty(), "{text}");
        }
    }

    #[test]
    fn luhn_validates_real_cards() {
        // Standard test numbers
        assert!(luhn_check("4532015112830366"));  // Visa
        assert!(luhn_check("5425233430109903"));  // Mastercard
        assert!(luhn_check("4111111111111111"));  // Visa test
        assert!(!luhn_check("4532-1234-5678-9012")); // Not Luhn-valid
    }

    #[test]
    fn luhn_rejects_random_numbers() {
        assert!(!luhn_check("1234567890123456"));  // Random
        assert!(!luhn_check("0000000000000000"));  // All zeros (starts with 0)
        assert!(!luhn_check("4000440044004401"));  // Invalid checksum
        assert!(!luhn_check("123"));               // Too short
        assert!(!luhn_check("9876543210987654"));  // Starts with 9, invalid prefix
    }

    #[test]
    fn credit_card_regex_matches_real_format() {
        let patterns = built_in_pii_patterns();
        let (_, re) = patterns.iter().find(|(t, _)| t == "credit_card").unwrap();
        assert!(re.is_match("card: 4532015112830366"));       // Continuous
        assert!(re.is_match("card: 4532-0151-1283-0366"));    // Dashed
        assert!(!re.is_match("timestamp: 2026-09-30 10:00")); // Not a card
        assert!(!re.is_match("id: 4 0 0 0-4 4 4 4"));        // Spaced digits
    }

    #[test]
    fn ssn_rejects_invalid_area() {
        // The regex matches the format; ssn_check validates area/group/serial.
        assert!(ssn_check("123-45-6789"));     // valid
        assert!(!ssn_check("000-45-6789"));    // invalid area 000
        assert!(!ssn_check("666-45-6789"));    // invalid area 666
        assert!(!ssn_check("900-45-6789"));    // invalid area 900+
        assert!(!ssn_check("123-00-6789"));    // invalid group 00
        assert!(!ssn_check("123-45-0000"));    // invalid serial 0000
    }

    #[test]
    fn no_redos_on_adversarial_email() {
        let patterns = built_in_pii_patterns();
        let (_, re) = patterns.iter().find(|(t, _)| t == "email").unwrap();
        let adversarial = "a".repeat(10_000) + "@" + &"a".repeat(10_000);
        // Must complete quickly (regex crate guarantees linear time)
        let _ = re.is_match(&adversarial);
    }
}
