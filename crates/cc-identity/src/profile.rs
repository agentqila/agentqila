//! The signed-in person's own profile: which values the profile page may hold and which password may be set.
//! Pure decisions, no I/O. The dashboard (Python) stores and serves; this module decides what is valid, so the page
//! and the API cannot disagree. Option lists are the single source for every dropdown on the Profile page.

/// A choice shown in a dropdown: the stored value, its label, and (landing pages only) the route it opens.
pub struct Choice {
    /// Stored value.
    pub value: &'static str,
    /// Text shown to the person.
    pub label: &'static str,
    /// Route a landing page opens ("" for other lists).
    pub path: &'static str,
}

const fn c(value: &'static str, label: &'static str, path: &'static str) -> Choice {
    Choice { value, label, path }
}

/// Theme: `system` follows the browser.
pub const THEMES: &[Choice] = &[c("system", "Follow my system", ""), c("light", "Light", ""), c("dark", "Dark", "")];
/// Interface: `default` follows the installation's default.
pub const UI_MODES: &[Choice] =
    &[c("default", "Installation default", ""), c("modern", "Modern", ""), c("classic", "Classic", "")];
/// Where `/` opens after sign-in.
pub const LANDING_PAGES: &[Choice] = &[
    c("overview", "Overview", "/"),
    c("runs", "Runs", "/runs"),
    c("cost", "Cost and savings", "/cost"),
    c("guard", "Safety", "/guard"),
    c("quality", "Quality", "/quality"),
    c("incidents", "Incidents", "/incidents"),
    c("connect", "Connect", "/connect"),
];
/// Time zones: `browser` uses the browser's own.
pub const TIME_ZONES: &[Choice] = &[
    c("browser", "Browser time zone", ""),
    c("UTC", "UTC", ""),
    c("America/Los_Angeles", "Pacific (Los Angeles)", ""),
    c("America/Denver", "Mountain (Denver)", ""),
    c("America/Chicago", "Central (Chicago)", ""),
    c("America/New_York", "Eastern (New York)", ""),
    c("America/Sao_Paulo", "Sao Paulo", ""),
    c("Europe/London", "London", ""),
    c("Europe/Berlin", "Central Europe (Berlin)", ""),
    c("Europe/Helsinki", "Eastern Europe (Helsinki)", ""),
    c("Asia/Dubai", "Dubai", ""),
    c("Asia/Kolkata", "India (Kolkata)", ""),
    c("Asia/Singapore", "Singapore", ""),
    c("Asia/Tokyo", "Tokyo", ""),
    c("Australia/Sydney", "Sydney", ""),
];
/// Date formats: `browser` uses the browser's locale.
pub const DATE_FORMATS: &[Choice] = &[
    c("browser", "Browser locale", ""),
    c("iso", "2026-11-21 (year-month-day)", ""),
    c("dmy", "21/11/2026 (day/month/year)", ""),
    c("mdy", "11/21/2026 (month/day/year)", ""),
];

/// The preference fields, in display order, with their option lists and defaults.
pub const PREFERENCES: &[(&str, &[Choice], &str)] = &[
    ("theme", THEMES, "system"),
    ("ui_mode", UI_MODES, "default"),
    ("landing_page", LANDING_PAGES, "overview"),
    ("time_zone", TIME_ZONES, "browser"),
    ("date_format", DATE_FORMATS, "browser"),
];

/// Longest display name, in characters.
pub const DISPLAY_NAME_MAX: usize = 64;
/// Longest e-mail address, in characters.
pub const EMAIL_MAX: usize = 254;

/// Validate one profile field. `Ok` is the canonical value to store (an empty display name or e-mail clears it);
/// `Err` is a reason the person can read. Unknown field names are `not_editable`.
pub fn validate_field(name: &str, raw: &str) -> Result<String, String> {
    match name {
        "display_name" => {
            let v = raw.trim();
            if v.chars().count() > DISPLAY_NAME_MAX {
                return Err(format!("display name: at most {DISPLAY_NAME_MAX} characters"));
            }
            if v.chars().any(|ch| ch.is_control()) {
                return Err("display name: no control characters".into());
            }
            Ok(v.to_string())
        }
        "email" => {
            let v = raw.trim();
            if v.is_empty() {
                return Ok(String::new());
            }
            if v.chars().count() > EMAIL_MAX || v.chars().any(|ch| ch.is_whitespace() || ch.is_control()) {
                return Err("email: not a valid address".into());
            }
            let mut parts = v.split('@');
            let (local, domain, rest) = (parts.next().unwrap_or(""), parts.next().unwrap_or(""), parts.next());
            let ok = rest.is_none()
                && !local.is_empty()
                && domain.contains('.')
                && !domain.starts_with('.')
                && !domain.ends_with('.')
                && !domain.contains("..");
            if ok {
                Ok(v.to_string())
            } else {
                Err("email: not a valid address".into())
            }
        }
        other => match PREFERENCES.iter().find(|(n, _, _)| *n == other) {
            Some((_, options, _)) => {
                if options.iter().any(|o| o.value == raw) {
                    Ok(raw.to_string())
                } else {
                    Err(format!("{other}: not one of the offered options"))
                }
            }
            None => Err("not_editable".into()),
        },
    }
}

/// One password rule shown beside the field: a stable id and the sentence.
pub struct Rule {
    /// Stable id (also the failure id returned by [`check_password`]).
    pub id: &'static str,
    /// Sentence shown to the person.
    pub label: String,
}

/// The rules a new password must meet, in display order.
pub fn password_rules(min_len: usize) -> Vec<Rule> {
    vec![
        Rule { id: "too_short", label: format!("At least {min_len} characters") },
        Rule { id: "one_kind", label: "Mixes at least two kinds of character (letters, digits, symbols)".into() },
        Rule { id: "repeated", label: "Not one character repeated".into() },
        Rule { id: "default_password", label: "Not a common or default password".into() },
        Rule { id: "equals_username", label: "Not your username".into() },
        Rule { id: "same_as_current", label: "Different from the current password".into() },
    ]
}

const COMMON: &[&str] = &[
    "admin", "administrator", "password", "passw0rd", "changeme", "change-me", "secret", "123456", "12345678",
    "admin123", "cc", "root", "default", "letmein", "dashboard",
];

/// Ids of the rules the new password breaks (empty: it may be set). Length counts characters, not bytes.
pub fn check_password(username: &str, current: &str, new: &str, min_len: usize) -> Vec<&'static str> {
    let mut bad = Vec::new();
    if new.chars().count() < min_len {
        bad.push("too_short");
    }
    let kinds = [
        new.chars().any(|c| c.is_alphabetic()),
        new.chars().any(|c| c.is_ascii_digit()),
        new.chars().any(|c| !c.is_alphanumeric()),
    ]
    .iter()
    .filter(|k| **k)
    .count();
    if kinds < 2 {
        bad.push("one_kind");
    }
    if let Some(first) = new.chars().next() {
        if new.chars().all(|c| c == first) {
            bad.push("repeated");
        }
    }
    let lower = new.trim().to_lowercase();
    if lower.is_empty() || COMMON.contains(&lower.as_str()) {
        bad.push("default_password");
    }
    if lower == username.trim().to_lowercase() {
        bad.push("equals_username");
    }
    if !current.is_empty() && new == current {
        bad.push("same_as_current");
    }
    bad
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fields_validate_against_their_lists() {
        assert_eq!(validate_field("theme", "light"), Ok("light".into()));
        assert!(validate_field("theme", "neon").is_err());
        assert_eq!(validate_field("landing_page", "runs"), Ok("runs".into()));
        assert!(validate_field("time_zone", "Mars/Base").is_err());
        assert_eq!(validate_field("nope", "x"), Err("not_editable".into()));
    }

    #[test]
    fn display_name_and_email() {
        assert_eq!(validate_field("display_name", "  Ada L  "), Ok("Ada L".into()));
        assert!(validate_field("display_name", &"x".repeat(65)).is_err());
        assert!(validate_field("display_name", "a\u{7}b").is_err());
        assert_eq!(validate_field("email", ""), Ok(String::new()));
        assert_eq!(validate_field("email", "ada@example.com"), Ok("ada@example.com".into()));
        for bad in ["a@b", "@b.io", "a@@b.io", "a k@a.io", "a@.io", "a@b..io"] {
            assert!(validate_field("email", bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn password_rules_hold() {
        assert!(check_password("ada", "old-pass-1234", "correct horse 42!", 12).is_empty());
        assert!(check_password("ada", "", "short1!", 12).contains(&"too_short"));
        assert!(check_password("ada", "", "aaaaaaaaaaaaaaaa", 12).contains(&"repeated"));
        assert!(check_password("ada", "", "abcdefghijklmnop", 12).contains(&"one_kind"));
        assert!(check_password("ada", "", "Password", 4).contains(&"default_password"));
        assert!(check_password("Ada-L", "", "ada-l", 4).contains(&"equals_username"));
        assert!(check_password("ada", "same-pass-1234", "same-pass-1234", 12).contains(&"same_as_current"));
        assert!(!check_password("ada", "", "\u{e9}\u{e9}\u{e9}\u{e9}\u{e9}\u{e9}\u{e9}-1234", 12).contains(&"too_short"));
    }

    #[test]
    fn every_preference_default_is_offered() {
        for (name, options, default) in PREFERENCES {
            assert!(options.iter().any(|o| o.value == *default), "{name}");
        }
    }
}
