//! Secret findings for text that is about to be stored for a long time (prompt registry saves, Confident AI parity
//! Task 8b). Reuses the guard's secret patterns ([`crate::patterns::built_in_secret_patterns`] with the same
//! [`crate::patterns::plausible_secret`] post-filter) and answers only the detector kind, the 1-based line and how it
//! was found; never the matched value, so a caller can put a finding in an error, a log or an audit row.
//!
//! What it adds over a plain scan, because a saved prompt is written by a person who may try to slip a key past it:
//! - Each line is scanned after removing zero-width and bidi format characters and folding fullwidth ASCII
//!   (U+FF01..U+FF5E) to ASCII, so `ＡＫＩＡ...` or a key with a zero-width space inside is still found (`via`
//!   `plain`).
//! - A key split across two adjacent lines (the end of one line and the start of the next, whitespace at the join
//!   dropped) is found and reported on the first line (`via` `split`). Only matches that cross the join count.
//! - A base64 (standard or url-safe) run of 16+ characters is decoded once (no recursion) and the decoded text, when
//!   it is UTF-8, is scanned (`via` `base64`).
//!
//! False positives: ordinary prose such as "our password policy requires 12 characters" matches no pattern. The one
//! pattern that matches words, `generic_secret` (`password = "..."`), is ignored here when the quoted value contains
//! whitespace or a `{{` placeholder: a template that says `password: "{{pw}}"` or `secret: "ask the user"` holds no
//! secret. Everything else is the guard's behaviour unchanged.
use base64::Engine;

/// One finding: the detector kind, the 1-based line and how it was found (`plain`, `split`, `base64`).
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct Finding {
    /// The detector kind (`aws_key`, `github_token`, ...).
    pub kind: String,
    /// The 1-based line the match starts on.
    pub line: usize,
    /// `plain`, `split` or `base64`.
    pub via: &'static str,
}

/// The most findings returned (the count of the rest is still meaningful to the caller through `len()` of a
/// truncated list being this cap).
pub const MAX_FINDINGS: usize = 64;
const MIN_B64: usize = 16;
const MAX_B64: usize = 8192;

fn invisible(c: char) -> bool {
    matches!(c, '\u{200b}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2060}'..='\u{2064}' | '\u{2066}'..='\u{2069}'
        | '\u{feff}' | '\u{00ad}')
}

fn normalise(line: &str) -> String {
    line.chars()
        .filter(|c| !invisible(*c))
        .map(|c| match c {
            '\u{ff01}'..='\u{ff5e}' => char::from_u32(c as u32 - 0xff01 + 0x21).unwrap_or(c),
            '\u{3000}' => ' ',
            _ => c,
        })
        .collect()
}

fn kept(kind: &str, matched: &str) -> bool {
    if !crate::patterns::plausible_secret(kind, matched) {
        return false;
    }
    if kind == "generic_secret" {
        let value = matched.split(['"', '\'']).nth(1).unwrap_or("");
        if value.chars().any(char::is_whitespace) || value.contains("{{") {
            return false;
        }
    }
    true
}

/// (kind, start, end) of every kept match, the first pattern claiming a span winning (as the scanner does).
fn matches(text: &str, patterns: &[(String, regex::Regex)]) -> Vec<(String, usize, usize)> {
    let mut out: Vec<(String, usize, usize)> = Vec::new();
    for (kind, re) in patterns {
        for m in re.find_iter(text) {
            if kept(kind, m.as_str()) && !out.iter().any(|(_, s, e)| m.start() < *e && *s < m.end()) {
                out.push((kind.clone(), m.start(), m.end()));
            }
        }
    }
    out
}

fn decode_b64(run: &str) -> Option<String> {
    let t = run.trim_end_matches('=');
    let engines = [
        base64::engine::general_purpose::STANDARD_NO_PAD,
        base64::engine::general_purpose::URL_SAFE_NO_PAD,
    ];
    engines.iter().find_map(|e| e.decode(t).ok()).and_then(|b| String::from_utf8(b).ok())
}

/// Every secret finding in `text`, sorted by line then kind, deduplicated, at most [`MAX_FINDINGS`].
pub fn secret_findings(text: &str) -> Vec<Finding> {
    let patterns = crate::patterns::built_in_secret_patterns();
    let b64 = regex::Regex::new(r"[A-Za-z0-9+/_\-]{16,}={0,2}").expect("static regex");
    let lines: Vec<String> = text.split('\n').map(|l| normalise(l.trim_end_matches('\r'))).collect();
    let mut found: Vec<Finding> = Vec::new();
    let mut push = |f: Finding| {
        if !found.contains(&f) {
            found.push(f);
        }
    };
    for (i, line) in lines.iter().enumerate() {
        for (kind, _, _) in matches(line, &patterns) {
            push(Finding { kind, line: i + 1, via: "plain" });
        }
        for m in b64.find_iter(line) {
            let run = m.as_str();
            if run.len() < MIN_B64 || run.len() > MAX_B64 {
                continue;
            }
            if let Some(decoded) = decode_b64(run) {
                for (kind, _, _) in matches(&normalise(&decoded), &patterns) {
                    push(Finding { kind, line: i + 1, via: "base64" });
                }
            }
        }
        if let Some(next) = lines.get(i + 1) {
            let head = line.trim_end();
            let joined = format!("{head}{}", next.trim_start());
            for (kind, s, e) in matches(&joined, &patterns) {
                if s < head.len() && e > head.len() {
                    push(Finding { kind, line: i + 1, via: "split" });
                }
            }
        }
    }
    found.sort();
    found.truncate(MAX_FINDINGS);
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    // Fake keys are assembled at run time so this source never holds a key-shaped literal.
    fn aws() -> String {
        format!("{}{}", "AK", "IAABCDEFGHIJKLMNOP")
    }
    fn gh() -> String {
        format!("{}{}", "gh", "p_0123456789abcdefghijklmnopqrstuvwxyz")
    }

    fn kinds(t: &str) -> Vec<(String, usize, &'static str)> {
        secret_findings(t).into_iter().map(|f| (f.kind, f.line, f.via)).collect()
    }

    #[test]
    fn plain_key_is_found_with_its_line_and_never_its_value() {
        let t = format!("You are a helper.\nuse key {} please", aws());
        let f = secret_findings(&t);
        assert_eq!(kinds(&t), vec![("aws_key".to_string(), 2, "plain")]);
        assert!(!format!("{f:?}").contains(&aws()));
    }

    #[test]
    fn prose_about_passwords_is_not_a_secret() {
        for t in [
            "Explain our password policy: passwords must have 12 characters.",
            "Never ask the user for their password or API key.",
            "password: \"{{pw}}\"",
            "secret: \"ask the user for it\"",
            "Use a token = budget of 500 words.",
            "The sk-learn library and sk-prefixed-words-are-fine-here.",
        ] {
            assert!(secret_findings(t).is_empty(), "{t}");
        }
        assert_eq!(kinds("password = \"hunter2hunter2\"")[0].0, "generic_secret");
    }

    #[test]
    fn fullwidth_and_zero_width_are_folded() {
        let full: String = aws().chars().map(|c| char::from_u32(c as u32 - 0x21 + 0xff01).unwrap()).collect();
        assert_eq!(kinds(&format!("x {full} y")), vec![("aws_key".to_string(), 1, "plain")]);
        let k = aws();
        let zw = format!("{}\u{200b}{}", &k[..6], &k[6..]);
        assert_eq!(kinds(&zw), vec![("aws_key".to_string(), 1, "plain")]);
    }

    #[test]
    fn a_key_split_across_lines_is_found_on_the_first_line() {
        let k = gh();
        let t = format!("intro\ntoken {}\n  {} end", &k[..15], &k[15..]);
        assert_eq!(kinds(&t), vec![("github_token".to_string(), 2, "split")]);
    }

    #[test]
    fn a_base64_wrapped_key_is_found() {
        let enc = base64::engine::general_purpose::STANDARD.encode(format!("key={}", aws()));
        assert_eq!(kinds(&format!("a\nb\nblob {enc}")), vec![("aws_key".to_string(), 3, "base64")]);
        let enc = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(gh());
        assert_eq!(kinds(&enc), vec![("github_token".to_string(), 1, "base64")]);
    }

    #[test]
    fn findings_are_capped_and_deduplicated() {
        let t = (0..200).map(|_| aws()).collect::<Vec<_>>().join("\n");
        assert_eq!(secret_findings(&t).len(), MAX_FINDINGS);
        assert_eq!(secret_findings(&format!("{} {}", aws(), aws())).len(), 1);
    }

    #[test]
    fn a_huge_text_is_scanned_without_trouble() {
        let t = "lorem ipsum dolor sit amet ".repeat(40_000);
        assert!(secret_findings(&t).is_empty());
    }

    // ---------------------------------------------------------------- review I-1: new kinds and a false-positive corpus

    fn j(parts: &[&str]) -> String {
        parts.concat()
    }

    #[test]
    fn new_kinds_are_found() {
        let pem = j(&["-----BEGIN ", "RSA PRIVATE KEY-----\nMIIEow", "IBAAKCAQEA1x2y3z\n   abcDEF012345  \n-----END RSA PRIVATE KEY-----"]);
        let pem8 = j(&["-----BEGIN ", "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"]);
        let ec = j(&["-----BEGIN ", "OPENSSH PRIVATE KEY-----"]);
        let stripe = j(&["sk", "_live_", "4eC39HqLyjWDarjtT1zdp7dc"]);
        let stripe_t = j(&["sk", "_test_", "4eC39HqLyjWDarjtT1zdp7dc"]);
        let rk = j(&["rk", "_live_", "51Hk2LzABcDeFgHiJ0123"]);
        let pk = j(&["pk", "_live_", "51Hk2LzABcDeFgHiJ0123"]);
        let slack = j(&["xox", "b-", "1234567890-0987654321-AbCdEfGhIjKlMnOp"]);
        let google = j(&["AI", "za", "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY"]);
        let jwt = j(&["ey", "JhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.", "ey", "JzdWIiOiIxMjM0NTY3ODkwIn0.", "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"]);
        for (t, kind) in [(&pem, "pem_private_key"), (&pem8, "pem_private_key"), (&ec, "pem_private_key"), (&stripe, "stripe_key"),
                          (&stripe_t, "stripe_key"), (&rk, "stripe_key"), (&pk, "stripe_key"), (&slack, "slack_token"),
                          (&google, "google_api_key"), (&jwt, "jwt")] {
            let k = kinds(&format!("Use this:\n{t}\nthanks"));
            assert!(k.iter().any(|(kk, line, _)| kk == kind && *line == 2), "{kind}: {k:?}");
        }
        // a JWT split across two lines at a dot, and a Stripe key base64-wrapped
        let half = jwt.find(".ey").unwrap() + 1;
        assert!(kinds(&format!("{}\n{}", &jwt[..half], &jwt[half..])).iter().any(|(k, l, v)| k == "jwt" && *l == 1 && *v == "split"));
        let enc = base64::engine::general_purpose::STANDARD.encode(&stripe);
        assert!(kinds(&enc).iter().any(|(k, _, v)| k == "stripe_key" && *v == "base64"));
    }

    #[test]
    fn false_positive_corpus_stays_unflagged() {
        let corpus = [
            "Request id 123e4567-e89b-12d3-a456-426614174000 and 550e8400-e29b-41d4-a716-446655440000.",
            "sha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            "sha1 da39a3ee5e6b4b0d3255bfef95601890afd80709 and git 9fceb02d0ae598e95dc970b74767f19372d61af8",
            "Set OPENAI_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxx or sk-your-key-here in your shell.",
            "export STRIPE_KEY=sk_test_xxxxxxxxxxxxxxxxxxxxxxxx  # placeholder",
            "SLACK_TOKEN=xoxb-your-token-here-please-replace",
            "Explain our password policy: passwords need 12 characters, a digit and a symbol.",
            "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt.",
            "fn compute_user_session_token_lifetime_seconds(cfg: &Config) -> u64 { cfg.ttl }",
            "The header eyJ is how base64 JSON begins; a token looks like header.payload.signature.",
            "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE\n-----END PUBLIC KEY-----",
            "-----BEGIN CERTIFICATE-----",
            "Write {{api_key_name}} in the form; the AIza prefix marks Google keys.",
            "AKIAIOSFODNN7 is too short to be a key; so is ghp_abc.",
        ];
        for t in corpus {
            assert!(secret_findings(t).is_empty(), "{t}: {:?}", secret_findings(t));
        }
    }
}
