//! Provider families, key rules and key-source precedence for "connect your first agent". Pure rules, no storage.

/// A provider family the console can hold a key for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Family {
    /// Stable id (also the seal label).
    pub id: &'static str,
    /// Name shown to people.
    pub label: &'static str,
    /// The environment variable that may carry the key.
    pub env_var: &'static str,
    /// The provider's public API host.
    pub public_host: &'static str,
    /// What a key looks like, as a placeholder.
    pub key_hint: &'static str,
}

static FAMILIES: [Family; 2] = [
    Family { id: "anthropic", label: "Anthropic", env_var: "ANTHROPIC_API_KEY", public_host: "api.anthropic.com", key_hint: "sk-ant-..." },
    Family { id: "openai", label: "OpenAI", env_var: "OPENAI_API_KEY", public_host: "api.openai.com", key_hint: "sk-..." },
];

/// The supported families.
pub fn families() -> &'static [Family] {
    &FAMILIES
}

/// The key to keep: trimmed; refused when the family is unknown or the key is empty, has inner whitespace or control
/// characters, or is longer than 400 characters.
pub fn normalize_key(family: &str, raw: &str) -> Result<String, String> {
    if !FAMILIES.iter().any(|f| f.id == family) {
        return Err("Unknown provider family.".to_string());
    }
    let k = raw.trim();
    if k.is_empty() {
        return Err("The key is empty.".to_string());
    }
    if k.chars().count() > 400 {
        return Err("The key is too long (at most 400 characters).".to_string());
    }
    if k.chars().any(|c| c.is_whitespace()) {
        return Err("The key must not contain spaces or line breaks.".to_string());
    }
    if k.chars().any(|c| c.is_control()) {
        return Err("The key must not contain control characters.".to_string());
    }
    Ok(k.to_string())
}

/// What may be shown of a key: its last 4 characters; a key shorter than 12 characters shows nothing.
pub fn hint(key: &str) -> String {
    let n = key.chars().count();
    if n < 12 {
        return "\u{2026}".to_string();
    }
    let tail: String = key.chars().skip(n - 4).collect();
    format!("\u{2026}{tail}")
}

/// Where a family's key comes from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Source {
    /// The row's own credential.
    Row,
    /// The key stored in the console.
    Stored,
    /// The environment variable.
    Env,
    /// No key anywhere.
    None,
}

/// Precedence: a row's own credential, then the key stored in the console, then the environment variable.
pub fn pick_source(row_credential: bool, stored: bool, env: bool) -> Source {
    if row_credential {
        Source::Row
    } else if stored {
        Source::Stored
    } else if env {
        Source::Env
    } else {
        Source::None
    }
}

/// How a proxy uses console-stored keys (`CC_PROXY_STORED_KEYS`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// The stored key only fills a gap: used when the proxy has no environment/config key for that provider.
    Auto,
    /// The stored key beats the environment/config key.
    On,
    /// Stored keys are never read.
    Off,
}

impl Mode {
    /// The mode's word: `auto`, `on` or `off`.
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Auto => "auto",
            Mode::On => "on",
            Mode::Off => "off",
        }
    }
}

/// The mode a setting names (surrounding blanks and case ignored); anything else, empty included, is `Auto`.
pub fn parse_mode(raw: &str) -> Mode {
    match raw.trim().to_ascii_lowercase().as_str() {
        "on" => Mode::On,
        "off" => Mode::Off,
        _ => Mode::Auto,
    }
}

/// Precedence under a mode: the row's own credential first; `Off` never picks the stored key; `On` prefers the
/// stored key over the environment key; `Auto` prefers the environment key and uses the stored one only without it.
pub fn pick_source_mode(mode: Mode, row_credential: bool, stored: bool, env: bool) -> Source {
    if row_credential {
        return Source::Row;
    }
    match mode {
        Mode::On => pick_source(false, stored, env),
        Mode::Auto if env => Source::Env,
        Mode::Auto if stored => Source::Stored,
        Mode::Off if env => Source::Env,
        _ => Source::None,
    }
}

/// Seal a secret for storage, bound to `label` (the family): a value sealed for one label does not open as another.
/// Same cipher and envelope as `instance_settings::seal` (`ccenc1:`, AES-256-GCM). Err `encryption_key_missing`.
pub fn seal_secret(label: &str, value: &str, key: Option<&[u8; 32]>) -> Result<String, String> {
    let k = key.ok_or_else(|| "encryption_key_missing".to_string())?;
    crate::privacy::encrypt_at_rest_aad(value, k, label.as_bytes()).map_err(|_| "cannot_encrypt".to_string())
}

/// Open a value sealed by `seal_secret` with the same label. Err `encryption_key_missing` or `cannot_decrypt`.
pub fn open_secret(label: &str, stored: &str, key: Option<&[u8; 32]>) -> Result<String, String> {
    let k = key.ok_or_else(|| "encryption_key_missing".to_string())?;
    crate::privacy::decrypt_at_rest_aad(stored, k, label.as_bytes()).map_err(|_| "cannot_decrypt".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn families_are_anthropic_and_openai() {
        let ids: Vec<&str> = families().iter().map(|f| f.id).collect();
        assert_eq!(ids, vec!["anthropic", "openai"]);
    }

    #[test]
    fn normalize_trims_and_refuses_inner_whitespace_newline_empty_long_unknown() {
        assert_eq!(normalize_key("openai", "  sk-abc  \n").unwrap(), "sk-abc");
        assert!(normalize_key("openai", "sk abc").is_err());
        assert!(normalize_key("openai", "sk-a\nbc").is_err());
        assert!(normalize_key("openai", "sk-a\u{7}bc").is_err());
        assert!(normalize_key("openai", "   ").is_err());
        assert!(normalize_key("openai", &"a".repeat(401)).is_err());
        assert!(normalize_key("openai", &"a".repeat(400)).is_ok());
        assert!(normalize_key("gemini", "sk-abc").is_err());
    }

    #[test]
    fn hint_shows_only_last_four() {
        assert_eq!(hint("sk-ant-abcdefgh12ab"), "\u{2026}12ab");
        assert_eq!(hint("short"), "\u{2026}");
        assert_eq!(hint("123456789012"), "\u{2026}9012");
        assert_eq!(hint("12345678901"), "\u{2026}");
    }

    #[test]
    fn pick_source_orders_row_stored_env_none() {
        for bits in 0..8u8 {
            let (r, s, e) = (bits & 4 != 0, bits & 2 != 0, bits & 1 != 0);
            let want = if r { Source::Row } else if s { Source::Stored } else if e { Source::Env } else { Source::None };
            assert_eq!(pick_source(r, s, e), want, "{r} {s} {e}");
        }
    }

    #[test]
    fn parse_mode_defaults_to_auto() {
        assert_eq!(parse_mode(""), Mode::Auto);
        assert_eq!(parse_mode("auto"), Mode::Auto);
        assert_eq!(parse_mode(" ON "), Mode::On);
        assert_eq!(parse_mode("off"), Mode::Off);
        assert_eq!(parse_mode("yes"), Mode::Auto);
        assert_eq!(parse_mode("1"), Mode::Auto);
        assert_eq!(Mode::Off.as_str(), "off");
    }

    #[test]
    fn pick_source_mode_all_combinations() {
        for mode in [Mode::Auto, Mode::On, Mode::Off] {
            for bits in 0..8u8 {
                let (r, s, e) = (bits & 4 != 0, bits & 2 != 0, bits & 1 != 0);
                let want = if r {
                    Source::Row
                } else {
                    match mode {
                        Mode::On => if s { Source::Stored } else if e { Source::Env } else { Source::None },
                        Mode::Auto => if e { Source::Env } else if s { Source::Stored } else { Source::None },
                        Mode::Off => if e { Source::Env } else { Source::None },
                    }
                };
                assert_eq!(pick_source_mode(mode, r, s, e), want, "{mode:?} {r} {s} {e}");
            }
        }
    }

    const K: [u8; 32] = [7u8; 32];

    #[test]
    fn seal_roundtrips() {
        let sealed = seal_secret("anthropic", "sk-ant-secret", Some(&K)).unwrap();
        assert!(sealed.starts_with("ccenc1:"));
        assert!(!sealed.contains("secret"));
        assert_eq!(open_secret("anthropic", &sealed, Some(&K)).unwrap(), "sk-ant-secret");
    }

    // Made independently with Python `cryptography` AESGCM: key [7;32], nonce bytes 1..=12, AAD "anthropic",
    // plaintext "sk-ant-secret".
    const ANTHROPIC_VEC: &str = "ccenc1:AQIDBAUGBwgJCgsMyBfF/wSez1+AXXB74Rhruw/u8duZ3HQnKcBLl78=";

    #[test]
    fn fixed_vector_opens_for_its_family_only() {
        assert_eq!(open_secret("anthropic", ANTHROPIC_VEC, Some(&K)).unwrap(), "sk-ant-secret");
        assert_eq!(open_secret("openai", ANTHROPIC_VEC, Some(&K)), Err("cannot_decrypt".to_string()));
    }

    #[test]
    fn seal_wrong_label_fails() {
        let sealed = seal_secret("anthropic", "sk-ant-secret", Some(&K)).unwrap();
        assert_eq!(open_secret("openai", &sealed, Some(&K)), Err("cannot_decrypt".to_string()));
    }

    #[test]
    fn seal_missing_key_fails() {
        assert_eq!(seal_secret("anthropic", "x", None), Err("encryption_key_missing".to_string()));
        let sealed = seal_secret("anthropic", "x", Some(&K)).unwrap();
        assert_eq!(open_secret("anthropic", &sealed, None), Err("encryption_key_missing".to_string()));
    }

    #[test]
    fn seal_tampered_value_fails() {
        let sealed = seal_secret("anthropic", "sk-ant-secret", Some(&K)).unwrap();
        let mut t = sealed.clone();
        let last = t.pop().unwrap();
        t.push(if last == 'A' { 'B' } else { 'A' });
        assert!(open_secret("anthropic", &t, Some(&K)).is_err());
        assert!(open_secret("anthropic", "ccenc1:!!!", Some(&K)).is_err());
    }
}
