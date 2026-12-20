//! Credential redaction (port of `secret_redact.py`).

use regex::Regex;
use std::sync::LazyLock;

struct Pattern {
    kind: &'static str,
    rx: Regex,
    literals: &'static [&'static str],
}

static PATTERNS: LazyLock<Vec<Pattern>> = LazyLock::new(|| {
    let mk = |kind, re: &str, literals| Pattern { kind, rx: Regex::new(re).expect("static regex"), literals };
    vec![
        mk("anthropic", r"sk-ant-[a-z]+[0-9]*-[A-Za-z0-9_\-]{20,}", &["sk-ant-"]),
        mk("openai", r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}", &["sk-"]),
        mk("aws", r"\bAKIA[0-9A-Z]{16}\b", &["AKIA"]),
        mk("github", r"\bgh[pousr]_[A-Za-z0-9]{36,}\b", &["ghp_", "gho_", "ghu_", "ghs_", "ghr_"]),
    ]
});

// Python's `\s` also matches U+001C..U+001F, which Rust's does not; they are added explicitly.
static HEADER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"(?i)(\b(?:authorization|x-api-key|proxy-authorization)['"]?[\s\x1c-\x1f]*[:=][\s\x1c-\x1f]*['"]?)(?:bearer[\s\x1c-\x1f]+|basic[\s\x1c-\x1f]+)?[^\s\x1c-\x1f'",}]+"#,
    )
    .expect("static regex")
});

#[cfg(test)]
thread_local! {
    /// Test-only: chars of the text most recently passed to `redact_secrets` on this thread.
    pub(crate) static LAST_REDACT_CHARS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// Replace API keys, tokens and auth header values with `[REDACTED:<kind>]` / `[REDACTED:auth]`.
pub fn redact_secrets(text: &str) -> String {
    #[cfg(test)]
    LAST_REDACT_CHARS.with(|c| c.set(text.chars().count()));
    if text.is_empty() {
        return String::new();
    }
    let mut cur = text.to_string();
    for p in PATTERNS.iter() {
        if p.literals.iter().any(|l| cur.contains(l)) {
            cur = p.rx.replace_all(&cur, regex::NoExpand(&format!("[REDACTED:{}]", p.kind))).into_owned();
        }
    }
    if cur.is_ascii() {
        let low = cur.to_ascii_lowercase();
        if !low.contains("authorization") && !low.contains("x-api-key") {
            return cur;
        }
    }
    HEADER
        .replace_all(&cur, |c: &regex::Captures| format!("{}[REDACTED:auth]", &c[1]))
        .into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_aws_and_header() {
        let k = format!("{}{}{}", "AK", "IA", "ABCDEFGHIJKLMNOP");
        assert_eq!(redact_secrets(&format!("a {k} b")), "a [REDACTED:aws] b");
        assert_eq!(redact_secrets("Authorization: Bearer abc.def"), "Authorization: [REDACTED:auth]");
        assert_eq!(redact_secrets("plain"), "plain");
    }
}
