//! The client filter of the analytics endpoints: parsing and validating `clients=a,b`, and the
//! `GET /api/clients` list (labels, ordering, merging calls with no run into the unknown client).
//!
//! No client name appears here: the list is data. The empty client `""` is the unknown client,
//! written `(unknown)` in the query string and shown with that label.

use serde::{Deserialize, Serialize};

/// Most tokens accepted in one `clients=` value.
pub const MAX_TOKENS: usize = 16;
/// Longest token in characters (`cc_runs.client` is VARCHAR(32)).
pub const MAX_TOKEN_CHARS: usize = 32;
/// The query-string token and display label of the empty client.
pub const UNKNOWN_LABEL: &str = "(unknown)";

/// The selected clients.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClientSel {
    /// No filter (absent or empty value).
    All,
    /// Only these clients, names as stored; `""` is the unknown client. Deduped, in first-seen order.
    Only(Vec<String>),
}

/// Why a `clients=` value was rejected.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClientFilterError {
    /// More than [`MAX_TOKENS`] distinct tokens.
    TooMany(usize),
    /// A token longer than [`MAX_TOKEN_CHARS`] characters.
    TooLong(String),
    /// A token holding a control or invisible format character.
    ControlChar,
}

impl std::fmt::Display for ClientFilterError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ClientFilterError::TooMany(n) => write!(f, "too many clients ({n}); at most {MAX_TOKENS}"),
            ClientFilterError::TooLong(_) => write!(f, "a client name is longer than {MAX_TOKEN_CHARS} characters"),
            ClientFilterError::ControlChar => write!(f, "a client name holds a control or invisible format character"),
        }
    }
}

/// Invisible characters a client name never holds: Unicode format characters (category Cf: soft hyphen,
/// zero-width, bidi controls, BOM, tags, ...) and the line / paragraph separators U+2028 / U+2029.
fn is_invisible(c: char) -> bool {
    matches!(c as u32,
        0x00AD | 0x0600..=0x0605 | 0x061C | 0x06DD | 0x070F | 0x0890..=0x0891 | 0x08E2 | 0x180E
        | 0x200B..=0x200F | 0x2028..=0x202E | 0x2060..=0x2064 | 0x2066..=0x206F | 0xFEFF | 0xFFF9..=0xFFFB
        | 0x110BD | 0x110CD | 0x13430..=0x1343F | 0x1BCA0..=0x1BCA3 | 0x1D173..=0x1D17A | 0xE0001 | 0xE0020..=0xE007F)
}

/// Parse a `clients=` value: trim, drop empties, dedupe, map `(unknown)` to `""`, cap the count and length,
/// reject control and invisible format characters. Empty or blank means [`ClientSel::All`]. Matching is exact and
/// case-sensitive (`Abc` is not `abc`; `(Unknown)` is a literal name, only `(unknown)` is the unknown client).
pub fn parse_clients(csv: &str) -> Result<ClientSel, ClientFilterError> {
    let mut out: Vec<String> = Vec::new();
    for raw in csv.split(',') {
        let t = raw.trim();
        if t.is_empty() {
            continue;
        }
        if t.chars().any(|c| c.is_control() || is_invisible(c)) {
            return Err(ClientFilterError::ControlChar);
        }
        if t.chars().count() > MAX_TOKEN_CHARS {
            return Err(ClientFilterError::TooLong(t.to_string()));
        }
        let name = if t == UNKNOWN_LABEL { String::new() } else { t.to_string() };
        if !out.contains(&name) {
            out.push(name);
        }
    }
    if out.len() > MAX_TOKENS {
        return Err(ClientFilterError::TooMany(out.len()));
    }
    Ok(if out.is_empty() { ClientSel::All } else { ClientSel::Only(out) })
}

/// One client's counts in the window, as the host aggregated them from `cc_runs`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClientCount {
    /// Client name as stored (`""` = unknown).
    pub client: String,
    /// Runs started in the window.
    #[serde(default)]
    pub runs: u64,
    /// Model calls of those runs in the window.
    #[serde(default)]
    pub calls: u64,
}

/// One entry of `GET /api/clients`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClientEntry {
    /// Client name as stored (`""` = unknown).
    pub client: String,
    /// Display label: the name, or `(unknown)` for `""`.
    pub label: String,
    /// Runs in the window.
    pub runs: u64,
    /// Model calls in the window.
    pub calls: u64,
}

/// The client list: rows summed by name, `no_run_calls` merged into `""`, labelled, sorted by calls
/// descending then name. A client with runs but no calls is kept; the unknown entry appears only when it
/// has runs or calls.
pub fn client_rows(rows: &[ClientCount], no_run_calls: u64) -> Vec<ClientEntry> {
    let mut by: std::collections::BTreeMap<String, (u64, u64)> = std::collections::BTreeMap::new();
    for r in rows {
        let e = by.entry(r.client.clone()).or_default();
        e.0 += r.runs;
        e.1 += r.calls;
    }
    if no_run_calls > 0 {
        by.entry(String::new()).or_default().1 += no_run_calls;
    }
    let mut out: Vec<ClientEntry> = by
        .into_iter()
        .map(|(client, (runs, calls))| {
            let label = if client.is_empty() { UNKNOWN_LABEL.to_string() } else { client.clone() };
            ClientEntry { client, label, runs, calls }
        })
        .collect();
    out.sort_by(|a, b| b.calls.cmp(&a.calls).then_with(|| a.client.cmp(&b.client)));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cc(client: &str, runs: u64, calls: u64) -> ClientCount {
        ClientCount { client: client.into(), runs, calls }
    }

    #[test]
    fn client_filter_blank_is_all() {
        assert_eq!(parse_clients(""), Ok(ClientSel::All));
        assert_eq!(parse_clients("  , ,"), Ok(ClientSel::All));
    }

    #[test]
    fn client_filter_trims_and_dedupes() {
        assert_eq!(parse_clients("codex,codex, claude_code"), Ok(ClientSel::Only(vec!["codex".into(), "claude_code".into()])));
    }

    #[test]
    fn client_filter_unknown_maps_to_empty() {
        assert_eq!(parse_clients("(unknown)"), Ok(ClientSel::Only(vec![String::new()])));
        assert_eq!(parse_clients("legacy,(unknown)"), Ok(ClientSel::Only(vec!["legacy".into(), String::new()])));
    }

    #[test]
    fn client_filter_caps() {
        let sixteen: Vec<String> = (0..16).map(|i| format!("c{i}")).collect();
        assert!(parse_clients(&sixteen.join(",")).is_ok());
        let seventeen: Vec<String> = (0..17).map(|i| format!("c{i}")).collect();
        assert_eq!(parse_clients(&seventeen.join(",")), Err(ClientFilterError::TooMany(17)));
        assert!(parse_clients(&"a".repeat(32)).is_ok());
        assert!(matches!(parse_clients(&"a".repeat(33)), Err(ClientFilterError::TooLong(_))));
        assert_eq!(parse_clients("a\u{0}b"), Err(ClientFilterError::ControlChar));
        assert_eq!(parse_clients("ok,a\nb"), Err(ClientFilterError::ControlChar));
    }

    #[test]
    fn client_filter_rejects_format_and_separator_chars() {
        for bad in ["co\u{200B}dex", "\u{202E}xedoc", "a\u{2028}b", "a\u{2029}b", "\u{FEFF}codex", "a\u{2066}b", "a\u{00AD}b"] {
            assert_eq!(parse_clients(bad), Err(ClientFilterError::ControlChar), "{bad:?}");
        }
        assert!(parse_clients("caf\u{e9}").is_ok());
    }

    #[test]
    fn client_filter_is_case_sensitive_and_literal() {
        assert_eq!(parse_clients("Codex"), Ok(ClientSel::Only(vec!["Codex".into()])));
        assert_eq!(parse_clients("(Unknown)"), Ok(ClientSel::Only(vec!["(Unknown)".into()])));
        assert_eq!(parse_clients("  (unknown)  "), Ok(ClientSel::Only(vec![String::new()])));
    }

    #[test]
    fn client_filter_rows_merge_label_order() {
        let rows = vec![cc("b", 2, 5), cc("", 1, 1), cc("legacy", 3, 2), cc("a", 1, 5), cc("idle", 4, 0)];
        let out = client_rows(&rows, 3);
        let names: Vec<&str> = out.iter().map(|e| e.client.as_str()).collect();
        assert_eq!(names, vec!["a", "b", "", "legacy", "idle"]);
        let unknown = out.iter().find(|e| e.client.is_empty()).unwrap();
        assert_eq!((unknown.label.as_str(), unknown.runs, unknown.calls), ("(unknown)", 1, 4));
        let legacy = out.iter().find(|e| e.client == "legacy").unwrap();
        assert_eq!(legacy.label, "legacy");
        let idle = out.iter().find(|e| e.client == "idle").unwrap();
        assert_eq!((idle.runs, idle.calls), (4, 0));
    }

    #[test]
    fn client_filter_no_run_calls_alone_make_unknown() {
        let out = client_rows(&[], 2);
        assert_eq!(out, vec![ClientEntry { client: String::new(), label: "(unknown)".into(), runs: 0, calls: 2 }]);
        assert!(client_rows(&[], 0).is_empty());
    }
}
