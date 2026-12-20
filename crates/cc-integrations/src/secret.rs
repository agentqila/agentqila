//! Secret REFERENCES. A connector config never holds a secret value: a secret field is `env:NAME` or `file:/path`
//! (`vault:`, `awssm:`, `azkv:`, `gcpsm:` come with the resolver track and are refused until then). Anything else in a
//! secret field is treated as a pasted secret value and rejected; the rejection never echoes it.
use serde_json::{json, Value};

/// A parsed reference.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SecretRef {
    /// Read an environment variable.
    Env(String),
    /// Read a file (absolute path); trailing whitespace trimmed by the host.
    File(String),
}

/// Why a secret field was refused. The text is generic: the value is never in it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RefError {
    /// The field is empty.
    Empty,
    /// Not a reference at all: looks like a pasted value.
    SecretValue,
    /// A reference scheme that is reserved but not yet available.
    SchemeUnavailable,
    /// A reference of a known scheme with a malformed name or path.
    Malformed,
}

impl RefError {
    /// Stable code.
    pub fn code(self) -> &'static str {
        match self {
            RefError::Empty => "empty",
            RefError::SecretValue => "secret_value",
            RefError::SchemeUnavailable => "scheme_unavailable",
            RefError::Malformed => "bad_reference",
        }
    }

    /// Plain words for the form.
    pub fn message(self) -> &'static str {
        match self {
            RefError::Empty => "give a reference such as env:NAME or file:/path",
            RefError::SecretValue => "this looks like a secret value; give a reference (env:NAME or file:/path), never the value",
            RefError::SchemeUnavailable => "this reference scheme is not available yet; use env:NAME or file:/path",
            RefError::Malformed => "malformed reference: use env:NAME (A-Z, 0-9, _) or file:/absolute/path",
        }
    }
}

const RESERVED: [&str; 4] = ["vault", "awssm", "azkv", "gcpsm"];

fn env_name_ok(n: &str) -> bool {
    let mut c = n.chars();
    matches!(c.next(), Some(f) if f.is_ascii_uppercase())
        && n.len() <= 64
        && n.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_')
}

pub fn path_ok(p: &str) -> bool {
    let b = p.as_bytes();
    let abs = p.starts_with('/') || (b.len() > 2 && b[1] == b':' && b[0].is_ascii_alphabetic() && matches!(b[2], b'/' | b'\\'));
    abs && p.len() <= 512 && !p.chars().any(|c| c.is_control()) && !p.split(['/', '\\']).any(|seg| seg == "..")
}

/// Parse a secret field value.
pub fn parse_ref(text: &str) -> Result<SecretRef, RefError> {
    let t = text.trim();
    if t.is_empty() {
        return Err(RefError::Empty);
    }
    let Some((scheme, rest)) = t.split_once(':') else { return Err(RefError::SecretValue) };
    match scheme {
        "env" => {
            if env_name_ok(rest) {
                Ok(SecretRef::Env(rest.to_string()))
            } else {
                Err(RefError::Malformed)
            }
        }
        "file" => {
            let rest = rest.strip_prefix("//").unwrap_or(rest);
            if path_ok(rest) {
                Ok(SecretRef::File(rest.to_string()))
            } else {
                Err(RefError::Malformed)
            }
        }
        s if RESERVED.contains(&s) => Err(RefError::SchemeUnavailable),
        // `https://...`, `Bearer abc` or `key:value` in a secret field is a value, not a reference
        _ => Err(RefError::SecretValue),
    }
}

/// What a host must do to read a reference: `{"scheme", "name"}` or `{"error", "message"}` (no value is ever involved).
pub fn resolve_plan(reference: &str) -> Value {
    match parse_ref(reference) {
        Ok(SecretRef::Env(n)) => json!({"ok": true, "scheme": "env", "name": n}),
        Ok(SecretRef::File(p)) => json!({"ok": true, "scheme": "file", "name": p}),
        Err(e) => json!({"ok": false, "error": e.code(), "message": e.message()}),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn references_parse() {
        assert_eq!(parse_ref("env:SLACK_URL"), Ok(SecretRef::Env("SLACK_URL".into())));
        assert_eq!(parse_ref("file:/run/secrets/x"), Ok(SecretRef::File("/run/secrets/x".into())));
        assert_eq!(parse_ref("file:C:/secrets/x"), Ok(SecretRef::File("C:/secrets/x".into())));
    }

    #[test]
    fn values_and_bad_references_are_refused() {
        for v in ["xoxb-123", "Bearer abc", "https://hooks.slack.com/services/T/B/X", "sk-ant-api03-zzz", "abc:def"] {
            assert_eq!(parse_ref(v), Err(RefError::SecretValue), "{v}");
        }
        for v in ["env:lower", "env:", "env:A B", "file:relative/x", "file:/a/../etc/passwd", "file:"] {
            assert_eq!(parse_ref(v), Err(RefError::Malformed), "{v}");
        }
        assert_eq!(parse_ref("vault:kv/x"), Err(RefError::SchemeUnavailable));
        assert_eq!(parse_ref("  "), Err(RefError::Empty));
    }
}
