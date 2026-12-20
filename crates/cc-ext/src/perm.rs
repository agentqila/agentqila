//! The permission model: a CLOSED set of strings, risk computed here (never declared by the extension), a plain-words
//! consequence per permission, and the diff of two permission lists (an update that adds a permission is re-reviewed; one
//! that adds a risky permission needs approval again; narrowing needs nothing).
use serde_json::{json, Value};
use std::collections::BTreeSet;

/// Metric groups an extension may read (metadata only, never content).
pub const DATA_GROUPS: &[&str] = &["runs_metadata", "cost", "quality", "latency", "savings", "guard_events", "compression", "tool_decisions"];
/// Connector families an extension may implement.
pub const CONNECTOR_FAMILIES: &[&str] = &["sink", "source", "alert", "audit_stream", "judge", "enrichment"];
/// Prefixes of action ids no extension can ever address (guards, audit, kill switches, security, the feature controls, extensions).
pub const NON_ADDRESSABLE: &[&str] = &["guard", "audit", "kill", "safety", "security", "feature", "extension", "approval", "auth", "role", "privacy"];

/// A parsed permission.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub enum Perm {
    /// Read one metric group (metadata).
    DataRead(String),
    /// Read content: only when capture is on, consented, and granted separately.
    ContentRead,
    /// Call one declared host.
    Egress(String),
    /// Use a named secret reference; the value is never given to the extension.
    SecretRef(String),
    /// Perform one registry action.
    ActionWrite(String),
    /// Run sandboxed code (wasm tier, reserved).
    CodeSandbox,
    /// Provide a widget.
    UiWidget,
    /// Provide a navigation entry.
    UiNav,
    /// Implement a connector family.
    Connector(String),
}

fn env_name_ok(n: &str) -> bool {
    !n.is_empty() && n.len() <= 64 && n.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_') && !n.starts_with(|c: char| c.is_ascii_digit())
}

/// A literal host or address: no scheme, path, port, credentials or wildcard.
pub fn host_ok(h: &str) -> bool {
    let h = h.trim();
    if h.is_empty() || h.len() > 253 || h.contains("://") || h.contains(['/', '@', '*', ' ', '?', '#']) {
        return false;
    }
    if h.starts_with('[') {
        return h.ends_with(']') && h.len() > 2;
    }
    if h.contains(':') {
        return false;
    }
    h.split('.').all(|l| !l.is_empty() && l.len() <= 63 && l.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') && !l.starts_with('-') && !l.ends_with('-'))
}

/// Parse one permission string; the error is a stable code.
pub fn parse(s: &str) -> Result<Perm, &'static str> {
    let s = s.trim();
    match s {
        "content.read" => return Ok(Perm::ContentRead),
        "code.sandbox" => return Ok(Perm::CodeSandbox),
        "ui.widget" => return Ok(Perm::UiWidget),
        "ui.nav" => return Ok(Perm::UiNav),
        _ => {}
    }
    if let Some(f) = s.strip_prefix("connector.") {
        return if CONNECTOR_FAMILIES.contains(&f) { Ok(Perm::Connector(f.to_string())) } else { Err("unknown_connector_family") };
    }
    let Some((head, tail)) = s.split_once(':') else { return Err("unknown_permission") };
    match head {
        "data.read" if DATA_GROUPS.contains(&tail) => Ok(Perm::DataRead(tail.to_string())),
        "data.read" => Err("unknown_data_group"),
        "egress" => if host_ok(tail) { Ok(Perm::Egress(tail.to_ascii_lowercase())) } else { Err("bad_egress_host") },
        "secret.ref" => if env_name_ok(tail) { Ok(Perm::SecretRef(tail.to_string())) } else { Err("bad_secret_name") },
        "action.write" => {
            let ok = !tail.is_empty() && tail.len() <= 80 && tail.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '.' | '-'));
            if !ok {
                return Err("bad_action_id");
            }
            let hit = NON_ADDRESSABLE.iter().any(|p| tail == *p || tail.starts_with(&format!("{p}.")) || tail.starts_with(&format!("{p}_")) || tail.starts_with(&format!("{p}-")));
            if hit { Err("non_addressable") } else { Ok(Perm::ActionWrite(tail.to_string())) }
        }
        _ => Err("unknown_permission"),
    }
}

impl Perm {
    /// The permission as written in a manifest.
    pub fn text(&self) -> String {
        match self {
            Perm::DataRead(g) => format!("data.read:{g}"),
            Perm::ContentRead => "content.read".into(),
            Perm::Egress(h) => format!("egress:{h}"),
            Perm::SecretRef(n) => format!("secret.ref:{n}"),
            Perm::ActionWrite(a) => format!("action.write:{a}"),
            Perm::CodeSandbox => "code.sandbox".into(),
            Perm::UiWidget => "ui.widget".into(),
            Perm::UiNav => "ui.nav".into(),
            Perm::Connector(f) => format!("connector.{f}"),
        }
    }
    /// Risky: content access, egress, writes, code. Computed, never declared.
    pub fn risky(&self) -> bool {
        matches!(self, Perm::ContentRead | Perm::Egress(_) | Perm::ActionWrite(_) | Perm::CodeSandbox)
    }
    /// What it means, in plain words.
    pub fn words(&self) -> String {
        match self {
            Perm::DataRead(g) => format!("Reads {} figures (metadata only, never prompts or replies).", g.replace('_', " ")),
            Perm::ContentRead => "Reads prompt and reply CONTENT. Works only if content capture is on and consented, and you grant it separately.".into(),
            Perm::Egress(h) => format!("Sends data to {h}. It may contact no other host."),
            Perm::SecretRef(n) => format!("Uses the secret reference {n} (the extension never sees the value; the host attaches it)."),
            Perm::ActionWrite(a) => format!("Performs the action {a} on your behalf."),
            Perm::CodeSandbox => "Runs sandboxed code inside this install.".into(),
            Perm::UiWidget => "Adds a widget to dashboards (rendered from a schema; no script runs in the app).".into(),
            Perm::UiNav => "Adds a navigation entry.".into(),
            Perm::Connector(f) => format!("Acts as a {} connector.", f.replace('_', " ")),
        }
    }
}

/// Parse a list; the first bad entry is the error `(index, code)`. Duplicates are refused.
pub fn parse_all(list: &[String]) -> Result<Vec<Perm>, (usize, &'static str)> {
    let mut out: Vec<Perm> = Vec::new();
    for (i, s) in list.iter().enumerate() {
        let p = parse(s).map_err(|c| (i, c))?;
        if out.contains(&p) {
            return Err((i, "duplicate_permission"));
        }
        out.push(p);
    }
    Ok(out)
}

/// `{risky, items: [{permission, risky, words}], egress_hosts}`; an invalid list gives `{error, index}`.
pub fn classify_value(list: &[String]) -> Value {
    match parse_all(list) {
        Err((i, code)) => json!({"error": code, "index": i}),
        Ok(ps) => {
            let hosts: Vec<String> = ps.iter().filter_map(|p| if let Perm::Egress(h) = p { Some(h.clone()) } else { None }).collect();
            json!({"risky": ps.iter().any(Perm::risky), "egress_hosts": hosts,
                   "items": ps.iter().map(|p| json!({"permission": p.text(), "risky": p.risky(), "words": p.words()})).collect::<Vec<_>>()})
        }
    }
}

/// The diff of an update: `{added, removed, widened, needs_review, needs_approval}`. Widened = anything added. Approval = a
/// risky permission added. Removing needs nothing.
pub fn diff_value(old: &[String], new: &[String]) -> Value {
    let o: BTreeSet<&String> = old.iter().collect();
    let n: BTreeSet<&String> = new.iter().collect();
    let added: Vec<&String> = n.difference(&o).copied().collect();
    let removed: Vec<&String> = o.difference(&n).copied().collect();
    let risky_added = added.iter().any(|s| parse(s).map(|p| p.risky()).unwrap_or(true));
    json!({"added": added, "removed": removed, "widened": !added.is_empty(), "needs_review": !added.is_empty(), "needs_approval": risky_added})
}
