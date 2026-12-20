//! The unknown-items policy of the Responses family (plan 2026-11-12-unknown-items-policy, decision W20 in
//! docs/decisions.md): what the walkers do with an input or output item whose `type` they do not know.
//!
//! `refuse` (the default everywhere) is the fail-closed rule of RA7 / RA20: the request is refused 400 and a reply
//! item is replaced by a `withheld: not governed` notice. `scan_and_forward` (only the built-in `codex` profile asks for
//! it) forwards such an item unchanged after every string in it went through the ordinary safety scan as tool-result
//! text (never compressed, never counted). Even then an item that looks like a tool call or result, nests deeper than
//! [`MAX_DEPTH`] or carries a string over [`MAX_LEAF_BYTES`] stays refused / withheld: an unknown item is never a way
//! around the tool gate.
//!
//! The policy reaches the walkers through a per-thread scope the host sets once per request ([`set_scope`]; the proxy
//! handles one request on one thread). The install kill switch `CC_UNKNOWN_ITEMS=refuse` forces `refuse` for every
//! client whatever the scope says. A bounded, content-free table records each unknown type token seen (with client,
//! client version and the action), and the first sighting of each client version; hosts expose it in their status.
use serde_json::{json, Value};
use std::cell::RefCell;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

/// The install-level kill switch: `CC_UNKNOWN_ITEMS=refuse` forces `refuse` for every client.
pub const KILL_SWITCH_ENV: &str = "CC_UNKNOWN_ITEMS";
/// Deepest nesting an unknown item may have and still be forwarded.
pub const MAX_DEPTH: usize = 8;
/// Largest string leaf (bytes) an unknown item may carry and still be forwarded.
pub const MAX_LEAF_BYTES: usize = 256 * 1024;
/// Most rows in the seen-types table and in the client-version table.
pub const MAX_ROWS: usize = 200;
/// Keys that make an unknown item look like a tool call or result (anywhere in it): it is then never forwarded.
pub const TOOL_KEYS: &[&str] = &["call_id", "name", "arguments", "action", "tool", "tools", "tool_calls", "server_label"];

/// The values of the profile field `unknown_items`.
pub const VALUES: &[&str] = &["refuse", "scan_and_forward"];

/// What happens to an item of an unknown type.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub enum Policy {
    /// Refused (request) / withheld (reply): today's rule.
    #[default]
    Refuse,
    /// Scanned and forwarded unchanged (tool-like or oversized items still refused).
    ScanAndForward,
}

impl Policy {
    /// `refuse` or `scan_and_forward`; anything else is `None`.
    pub fn parse(s: &str) -> Option<Policy> {
        match s {
            "refuse" => Some(Policy::Refuse),
            "scan_and_forward" => Some(Policy::ScanAndForward),
            _ => None,
        }
    }
    /// The wire value.
    pub fn as_str(self) -> &'static str {
        match self {
            Policy::Refuse => "refuse",
            Policy::ScanAndForward => "scan_and_forward",
        }
    }
}

/// True when the install forces `refuse` (`CC_UNKNOWN_ITEMS=refuse`, case-insensitive, trimmed).
pub fn kill_switch() -> bool {
    std::env::var(KILL_SWITCH_ENV).is_ok_and(|v| v.trim().eq_ignore_ascii_case("refuse"))
}

#[derive(Clone, Default)]
struct Scope {
    policy: Policy,
    client: String,
    version: String,
}

thread_local! {
    static SCOPE: RefCell<Scope> = RefCell::new(Scope::default());
}

/// Sets this thread's request scope: the client profile's policy, its id and the User-Agent (only a sanitised version
/// is kept). Hosts call it on every request (a reused thread never keeps the previous request's policy). Records the
/// first sighting of the client version.
pub fn set_scope(policy: Policy, client: &str, user_agent: &str) {
    let client = token(client).unwrap_or_default();
    let version = client_version(user_agent);
    if !client.is_empty() && !version.is_empty() {
        note_version(&client, &version);
    }
    SCOPE.with(|s| *s.borrow_mut() = Scope { policy, client, version });
}

/// Back to the default scope (`refuse`, no client).
pub fn clear_scope() {
    SCOPE.with(|s| *s.borrow_mut() = Scope::default());
}

/// Runs `f` under a scope, restoring the previous one after.
pub fn with_scope<R>(policy: Policy, client: &str, user_agent: &str, f: impl FnOnce() -> R) -> R {
    let prev = SCOPE.with(|s| s.borrow().clone());
    set_scope(policy, client, user_agent);
    let out = f();
    SCOPE.with(|s| *s.borrow_mut() = prev);
    out
}

/// The policy in force on this thread: the scope's, unless the kill switch forces `refuse`.
pub fn current() -> Policy {
    if kill_switch() {
        return Policy::Refuse;
    }
    SCOPE.with(|s| s.borrow().policy)
}

fn looks_tool_like(v: &Value) -> bool {
    match v {
        Value::Object(m) => m.iter().any(|(k, x)| TOOL_KEYS.contains(&k.as_str()) || looks_tool_like(x)),
        Value::Array(a) => a.iter().any(looks_tool_like),
        _ => false,
    }
}

fn bounded(v: &Value, depth: usize) -> bool {
    if depth > MAX_DEPTH {
        return false;
    }
    match v {
        Value::String(s) => s.len() <= MAX_LEAF_BYTES,
        Value::Object(m) => m.values().all(|x| bounded(x, depth + 1)),
        Value::Array(a) => a.iter().all(|x| bounded(x, depth + 1)),
        _ => true,
    }
}

/// Why an unknown item is not forwarded even under `scan_and_forward`, or `None` when it may be.
pub fn blocker(item: &Value) -> Option<&'static str> {
    if !item.is_object() {
        return Some("not_object");
    }
    if looks_tool_like(item) {
        return Some("tool_like");
    }
    if !bounded(item, 0) {
        return Some("too_large");
    }
    None
}

/// Whether this unknown item is forwarded (after scanning) under the policy in force on this thread.
pub fn forwardable(item: &Value) -> bool {
    current() == Policy::ScanAndForward && blocker(item).is_none()
}

// ── visibility: content-free tables ─────────────────────────────────────────────────────────────────────────────

/// A type token: `[a-z0-9_]{1,40}` as is; anything else as `h_` + a 16-hex FNV-1a digest (never the raw text).
pub fn token(raw: &str) -> Option<String> {
    if raw.is_empty() {
        return None;
    }
    if raw.len() <= 40 && raw.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_') {
        return Some(raw.to_string());
    }
    let mut h: u64 = 0xcbf29ce484222325;
    for b in raw.bytes() {
        h ^= b as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    Some(format!("h_{h:016x}"))
}

/// The client version a User-Agent carries: the first `/<digits and dots>` run (`codex_cli_rs/0.167.0 (...)` gives
/// `0.167.0`), at most 20 characters; `""` when none.
pub fn client_version(user_agent: &str) -> String {
    let Some(i) = user_agent.find('/') else { return String::new() };
    let v: String = user_agent[i + 1..].chars().take_while(|c| c.is_ascii_digit() || *c == '.').take(20).collect();
    let v = v.trim_matches('.').to_string();
    if v.bytes().any(|b| b.is_ascii_digit()) { v } else { String::new() }
}

#[derive(Clone)]
struct Row {
    token: String,
    direction: &'static str,
    action: &'static str,
    client: String,
    version: String,
    count: u64,
    first_seen: u64,
    last_seen: u64,
}

struct VersionRow {
    client: String,
    version: String,
    first_seen: u64,
}

static SEEN: Mutex<Vec<Row>> = Mutex::new(Vec::new());
static VERSIONS: Mutex<Vec<VersionRow>> = Mutex::new(Vec::new());

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// Records one unknown item: its type (tokenised), `request` / `reply`, and `forwarded` / `refused` / `withheld`, with
/// this thread's client and version. The table keeps at most [`MAX_ROWS`] rows (the least recently seen goes).
pub fn record(kind: &str, direction: &'static str, action: &'static str) {
    let Some(tok) = token(kind) else { return };
    let (client, version) = SCOPE.with(|s| {
        let s = s.borrow();
        (s.client.clone(), s.version.clone())
    });
    let t = now();
    let mut rows = SEEN.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(r) = rows.iter_mut().find(|r| r.token == tok && r.direction == direction && r.action == action && r.client == client && r.version == version) {
        r.count += 1;
        r.last_seen = t;
        return;
    }
    if rows.len() >= MAX_ROWS {
        if let Some(i) = rows.iter().enumerate().min_by_key(|(_, r)| r.last_seen).map(|(i, _)| i) {
            rows.remove(i);
        }
    }
    rows.push(Row { token: tok, direction, action, client, version, count: 1, first_seen: t, last_seen: t });
}

fn note_version(client: &str, version: &str) {
    let mut rows = VERSIONS.lock().unwrap_or_else(|e| e.into_inner());
    if rows.iter().any(|r| r.client == client && r.version == version) {
        return;
    }
    if rows.len() >= MAX_ROWS {
        rows.remove(0);
    }
    rows.push(VersionRow { client: client.to_string(), version: version.to_string(), first_seen: now() });
}

/// The status view: `{"policy_forced_refuse", "items": [...], "versions": [...]}`. Ids, tokens, counts and times only.
pub fn status() -> Value {
    let rows = SEEN.lock().unwrap_or_else(|e| e.into_inner()).clone();
    let items: Vec<Value> = rows
        .iter()
        .map(|r| json!({"type": r.token, "direction": r.direction, "action": r.action, "client": r.client,
                        "client_version": r.version, "count": r.count, "first_seen": r.first_seen, "last_seen": r.last_seen}))
        .collect();
    let versions: Vec<Value> = VERSIONS
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .iter()
        .map(|r| json!({"client": r.client, "client_version": r.version, "first_seen": r.first_seen}))
        .collect();
    json!({"kill_switch": kill_switch(), "items": items, "versions": versions})
}

/// Empties both tables (tests).
pub fn reset() {
    SEEN.lock().unwrap_or_else(|e| e.into_inner()).clear();
    VERSIONS.lock().unwrap_or_else(|e| e.into_inner()).clear();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokens_and_versions() {
        assert_eq!(token("agent_message").as_deref(), Some("agent_message"));
        assert!(token("Bad Type!").unwrap().starts_with("h_"));
        assert_eq!(token(&"a".repeat(41)).unwrap().len(), 18);
        assert_eq!(client_version("codex_cli_rs/0.167.0 (Windows 10.0; x86_64)"), "0.167.0");
        assert_eq!(client_version("codex"), "");
        assert_eq!(client_version("x/abc"), "");
    }

    #[test]
    fn blockers() {
        assert_eq!(blocker(&json!({"type": "agent_message", "text": "hi"})), None);
        assert_eq!(blocker(&json!({"type": "x", "call_id": "c1"})), Some("tool_like"));
        assert_eq!(blocker(&json!({"type": "x", "meta": {"inner": [{"name": "n"}]}})), Some("tool_like"));
        let mut deep = json!("leaf");
        for _ in 0..10 {
            deep = json!({"d": deep});
        }
        assert_eq!(blocker(&json!({"type": "x", "v": deep})), Some("too_large"));
        assert_eq!(blocker(&json!({"type": "x", "v": "a".repeat(MAX_LEAF_BYTES + 1)})), Some("too_large"));
    }

    #[test]
    fn scope_and_table() {
        reset();
        assert_eq!(current(), Policy::Refuse);
        with_scope(Policy::ScanAndForward, "codex", "codex_cli_rs/0.167.0", || {
            assert_eq!(current(), Policy::ScanAndForward);
            record("agent_message", "request", "forwarded");
            record("agent_message", "request", "forwarded");
        });
        assert_eq!(current(), Policy::Refuse);
        let s = status();
        let row = s["items"].as_array().unwrap().iter().find(|r| r["type"] == "agent_message").unwrap();
        assert_eq!(row["count"], 2);
        assert_eq!(row["client"], "codex");
        assert_eq!(row["client_version"], "0.167.0");
        assert!(s["versions"].as_array().unwrap().iter().any(|v| v["client_version"] == "0.167.0"));
        for i in 0..(MAX_ROWS + 20) {
            record(&format!("t{i}"), "reply", "withheld");
        }
        assert!(status()["items"].as_array().unwrap().len() <= MAX_ROWS);
    }
}
