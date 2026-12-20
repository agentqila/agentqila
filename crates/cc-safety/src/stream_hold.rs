//! How much of a streamed reply text must stay held for the secret guard (C3 R3 CT11).
//!
//! A text stream is released in windows: everything but the held tail is sent once all of the held text has been
//! scanned. The tail must cover every secret that could still be completed by the next chunk:
//!
//! - at least [`SECRET_HOLD_CHARS`] characters, more than the longest bounded secret pattern (`ghp_` + 36, 40 bytes)
//!   and moderation's look-ahead (`MAX_HIT_BYTES`, 160), and the span at which every unbounded pattern first matches;
//! - and everything from the start of a secret prefix that is still open at the end of the text ([`OPEN_SECRET`]: a
//!   `password|secret|token|api_key|apikey` keyword, then `=`/`:` and an unclosed quote; a URL whose userinfo has not
//!   reached its host; `Bearer` and its token; `sk-`, `ghp_`, `AKIA` and JWT `eyJ` runs), so an unbounded secret is never
//!   released before it is scanned whole, wherever the chunks cut it.
//!
//! Held text above [`MAX_HOLD_BYTES`] is withheld as a secret. At the end of the text a quoted `keyword = "…` value
//! that never closed is withheld as a secret ([`unterminated_secret`]). The patterns are those of
//! `crate::patterns::built_in_secret_patterns`; a test there checks every type against [`release_point`].
use regex::Regex;
use std::sync::LazyLock;

/// Characters always held at the end of the text.
pub const SECRET_HOLD_CHARS: usize = 256;
/// Most bytes held behind an open secret prefix; more is withheld as a secret. Held text is rescanned whole on every
/// chunk, so this bound also keeps a long open run linear in the stream (16 KiB per chunk at most).
pub const MAX_HOLD_BYTES: usize = 16 * 1024;

/// A secret prefix still open at the end of the text (see the module documentation).
pub const OPEN_SECRET: &str = concat!(
    r#"(?i:(?:password|secret|token|api_key|apikey)\s*(?:[=:]\s*(?:["'][^"']*)?)?)\z"#,
    r"|\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:/@]*(?::[^\s@/]*)?@?\z",
    r"|\bBearer(?:\s+[a-zA-Z0-9._\-]*)?\z",
    r"|\bsk-[A-Za-z0-9_\-]*\z",
    r"|ghp_[a-zA-Z0-9]*\z",
    r"|\bAKIA[0-9A-Z]*\z",
    r"|\beyJ[A-Za-z0-9_\-.]*\z",
);
/// A quoted secret value that never closed (at the end of the text).
pub const UNTERMINATED_SECRET: &str = r#"(?i:(?:password|secret|token|api_key|apikey)\s*[=:]\s*["'][^"']{4,})\z"#;

static OPEN: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(OPEN_SECRET).ok());
static UNTERMINATED: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(UNTERMINATED_SECRET).ok());

/// Where an open secret prefix starts (fail closed: the whole text when the pattern is unavailable).
pub fn open_secret_start(text: &str) -> Option<usize> {
    match &*OPEN {
        Some(re) => re.find(text).map(|m| m.start()),
        None => Some(0),
    }
}

/// Whether the text ends inside a quoted secret value that never closed (fail closed: true without the pattern).
pub fn unterminated_secret(text: &str) -> bool {
    UNTERMINATED.as_ref().is_none_or(|re| re.is_match(text))
}

/// The release point of a held text that goes on: the byte offset up to which it may be sent once all of it was
/// scanned (`None`: the text held behind an open prefix is above [`MAX_HOLD_BYTES`], so it is withheld as a secret).
/// Always a character boundary, and at most `text.len()` minus the last [`SECRET_HOLD_CHARS`] characters.
pub fn release_point(text: &str) -> Option<usize> {
    let n = text.chars().count();
    if n <= SECRET_HOLD_CHARS {
        return Some(0);
    }
    let tail = text.char_indices().nth(n - SECRET_HOLD_CHARS).map_or(text.len(), |(i, _)| i);
    let open = open_secret_start(text).unwrap_or(text.len());
    if text.len() - open > MAX_HOLD_BYTES {
        return None;
    }
    Some(tail.min(open))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::patterns::built_in_secret_patterns;

    fn secret_found(text: &str) -> bool {
        built_in_secret_patterns().iter().any(|(t, re)| {
            re.find_iter(text).any(|m| crate::patterns::plausible_secret(t, m.as_str()))
        })
    }

    /// Streams `text` in two pieces cut at `k`, releasing up to the release point after scanning everything held
    /// (as the observers do); the released text when no secret was ever found, else None.
    fn stream(text: &str, k: usize) -> Option<String> {
        let mut released = String::new();
        let mut held = String::new();
        for piece in [&text[..k], &text[k..]] {
            held.push_str(piece);
            if secret_found(&held) {
                return None;
            }
            let cut = release_point(&held)?;
            released.push_str(&held[..cut]);
            held = held[cut..].to_string();
        }
        if secret_found(&held) || unterminated_secret(&held) {
            return None;
        }
        released.push_str(&held);
        Some(released)
    }

    fn long(n: usize) -> String {
        (0..n).map(|i| (b'a' + (i * 7 % 26) as u8) as char).collect()
    }

    #[test]
    fn a_long_secret_of_every_unbounded_type_is_never_released_at_any_split() {
        let body = long(300);
        let secrets = [
            format!("token = \"{body}\""),
            format!("sk-{body}9"),
            format!("sk-ant-api03-{body}"),
            format!("https://admin:{body}@db.example.com/x"),
            format!("Bearer {body}"),
            format!("eyJ{body}.eyJ{body}.{body}"),
        ];
        for s in &secrets {
            let text = format!("{} then {s} done", "x ".repeat(200));
            for k in 1..text.len() {
                let sent = stream(&text, k).unwrap_or_default();
                for w in body.as_bytes().windows(4) {
                    let w = std::str::from_utf8(w).unwrap();
                    assert!(!sent.contains(w), "{s:.20}: split {k} released {w}");
                }
            }
        }
    }

    #[test]
    fn benign_text_is_released_whole() {
        let text = "plain words and numbers 12345, nothing secret here. ".repeat(40);
        for k in [1, 17, 300, text.len() - 1] {
            assert_eq!(stream(&text, k).as_deref(), Some(text.as_str()));
        }
    }

    #[test]
    fn an_unterminated_value_is_withheld_and_a_huge_open_prefix_is_withheld() {
        assert!(unterminated_secret(&format!("token = \"{}", "q".repeat(300))));
        assert!(!unterminated_secret("token = \"abcd\" then"));
        assert_eq!(release_point(&format!("x sk-{}", "a".repeat(MAX_HOLD_BYTES + 1))), None);
    }

    #[test]
    fn the_hold_is_at_least_the_last_256_characters() {
        let text = "é".repeat(600);
        let cut = release_point(&text).unwrap();
        assert_eq!(text[cut..].chars().count(), SECRET_HOLD_CHARS);
        assert_eq!(release_point("short"), Some(0));
    }
}
