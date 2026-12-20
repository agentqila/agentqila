//! The install's upstream allow-list and the route rule (plan 2026-11-08 "one proxy, many providers").
//!
//! The upstream of a request is a pure function of the request path's family and the client profile its route and
//! User-Agent select: `route(path_family, profile) -> upstream id`. Nothing else the client sends (Host, an
//! absolute-URI request line, a header naming an upstream, the query string, the body's `model`) is read. The chosen
//! row must serve the path's family: a `/v1/messages` call never reaches an OpenAI row, whatever a profile says.
//!
//! The table comes from `CC_UPSTREAMS_FILE` (install config, never client-provided). Without it the proxy keeps its
//! single `CC_UPSTREAM` exactly as before and never calls into this module. A file that fails validation fails closed:
//! every route answers `upstreams_file_invalid` (never a silent fall back to one upstream for every family).
//! Rows hold credential *references* (`{"env": NAME}` / `{"file": PATH}`), never a credential.
use crate::clients::{self, MatchedBy, RequestInfo};
use crate::providers::{self, Detect};
use serde::Serialize;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::RwLock;

/// The environment variable naming the table file.
pub const ENV_FILE: &str = "CC_UPSTREAMS_FILE";
/// Most rows in one table.
pub const MAX_ROWS: usize = 32;
/// Largest table file read, in bytes.
pub const MAX_FILE_BYTES: usize = 1 << 16;
/// The path families an upstream row can serve (the proxy has a request path for each).
pub const PATH_FAMILIES: &[&str] = &["anthropic", "openai_responses", "openai_chat"];
/// The refusal every route answers while a table file was offered but refused.
pub const FILE_INVALID: &str = "upstreams_file_invalid";
const TIMEOUT_KEYS: &[&str] = &["connect", "header", "idle", "overall"];
const ROW_KEYS: &[&str] = &["id", "base", "family", "default_for", "enabled", "key", "refs", "timeouts", "provider", "paths", "prompt"];
/// The client paths an account-backend row (ChatGPT) may be set to carry: the endpoints Codex calls. A row's `paths`
/// picks a non-empty subset; nothing outside this list can be forwarded to an account backend.
pub const ACCOUNT_PATHS: &[&str] = &["/v1/responses", "/v1/responses/compact", "/v1/alpha/search"];
/// The header an account backend's client sends beside its sign-in bearer (Codex on a ChatGPT account): it names the
/// account, so it goes to an account-backend row only (plan 2026-11-08 S8).
pub const ACCOUNT_HEADER: &str = "chatgpt-account-id";
const SECRET_WORDS: &[&str] = &["api_key", "apikey", "secret", "password", "passwd", "token", "credential", "authorization", "bearer", "private_key", "access_key"];

/// A credential reference: where the proxy reads an install key. Never the key.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum KeyRef {
    /// An environment variable name (`[A-Z_][A-Z0-9_]*`).
    Env(String),
    /// A file path whose content is the key.
    File(String),
}

/// One allow-listed upstream.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Upstream {
    /// Stable id (`[a-z][a-z0-9_]{0,39}`); client profiles name it in `upstream`.
    pub id: String,
    /// `https`, or `http` for a loopback host under the sandbox.
    pub scheme: String,
    /// `host[:port]` as sent in the Host header.
    pub host: String,
    /// The base URL's path without a trailing slash (`""` for none). When set it replaces the client's `/v1` prefix.
    pub base_path: String,
    /// The row's own path family.
    pub family: String,
    /// Path families this row is the default for (each of the same wire API as `family`).
    pub default_for: Vec<String>,
    /// A disabled row is listed but refused `provider_disabled`.
    pub enabled: bool,
    /// The install key for this upstream (proxy_key auth, and passthrough when the client sent no credential).
    pub key: Option<KeyRef>,
    /// Named credential references a profile's `auth: "ref:<name>"` may use, scoped to this row.
    pub refs: BTreeMap<String, KeyRef>,
    /// Per-row timeouts in seconds (`connect`, `header`, `idle`, `overall`); absent ones fall back to `CC_UPSTREAM_*`.
    pub timeouts: BTreeMap<String, f64>,
    /// Why the row is refused although well-formed (`unsupported_provider`, `provider_disabled`), else none.
    pub refusal: Option<&'static str>,
    /// The registry provider the row is (detected from the base host, or the row's `provider` for a sandbox fake).
    pub provider: Option<String>,
    /// The client paths the row may carry (the provider's `paths`); empty: every path of its family.
    pub paths: Vec<String>,
    /// An account backend (provider auth `passthrough`, e.g. ChatGPT): the client's own sign-in is the only credential;
    /// the row holds no key or reference and the proxy never injects one.
    pub account_backend: bool,
    /// The registry prompt every request routed to this row opts in to (`name@label` or `name:vN`, the `X-AQ-Prompt`
    /// grammar), else none. The proxy treats it exactly like the header.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompt: Option<String>,
}

/// Whether `v` is one registry prompt reference: `name@label` or `name:vN` (ASCII, at most 100 bytes). The name is
/// `[a-z][a-z0-9_-]{0,63}` and not the reserved `schema`; a label `[a-z][a-z0-9_-]{0,31}`; a version `[1-9][0-9]{0,8}`.
pub fn prompt_ref_ok(v: &str) -> bool {
    let ident = |s: &str, max: usize| {
        let b = s.as_bytes();
        !b.is_empty() && b.len() <= max && b[0].is_ascii_lowercase()
            && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-'))
    };
    if v.len() > 100 || !v.is_ascii() { return false; }
    let (name, rest) = match v.find(['@', ':']) { Some(i) => (&v[..i], &v[i..]), None => return false };
    if !ident(name, 64) || name == "schema" { return false; }
    match rest.as_bytes()[0] {
        b'@' => ident(&rest[1..], 32),
        _ => rest.strip_prefix(":v").is_some_and(|n| {
            let b = n.as_bytes();
            !b.is_empty() && b.len() <= 9 && b[0] != b'0' && b.iter().all(u8::is_ascii_digit)
        }),
    }
}

impl Upstream {
    /// Whether this row may carry a request of path family `family`.
    pub fn serves(&self, family: &str) -> bool {
        self.family == family || self.default_for.iter().any(|f| f == family)
    }

    /// The request target sent upstream for the client's path: unchanged without a base path; with one (the ChatGPT
    /// account backend `/backend-api/codex`) the client's leading `/v1` is replaced by it.
    pub fn target(&self, path: &str) -> String {
        if self.base_path.is_empty() {
            return path.to_string();
        }
        let rest = path.strip_prefix("/v1").filter(|r| r.is_empty() || r.starts_with(['/', '?'])).unwrap_or(path);
        format!("{}{}", self.base_path, rest)
    }
}

/// One reason a table was refused: a fixed code and the row index. Content-free.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Issue {
    /// A fixed code (`bad_base`, `insecure_base`, `secret_in_config`, ...).
    pub code: &'static str,
    /// The row index, when the issue is in a row.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub index: Option<usize>,
}

/// The outcome of offering a table: content-free.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Audit {
    /// Whether the table is in force.
    pub ok: bool,
    /// Why not.
    pub issues: Vec<Issue>,
}

impl Audit {
    /// As JSON text.
    pub fn to_json(&self) -> String { serde_json::to_string(self).unwrap_or_else(|_| "{}".to_string()) }
}

/// A validated allow-list.
#[derive(Debug, Clone, PartialEq)]
pub struct Table {
    rows: Vec<Upstream>,
}

/// The route decision for one request.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Route {
    /// The upstream id; `None` when refused.
    pub upstream: Option<String>,
    /// The path family the request is carried as.
    pub family: Option<&'static str>,
    /// The client profile id that selected it (`unknown` for the default profile).
    pub client: String,
    /// The profile's auth mode (`passthrough`, `proxy_key`, `ref:<name>`; `None`: passthrough).
    pub auth: Option<String>,
    /// The refusal code, when the request must not be forwarded.
    pub refusal: Option<&'static str>,
}

/// The path family a request path names on its own (`None`: a path both families have, such as `/v1/models`).
/// Only the path is read; a scheme and host in an absolute-URI request line are skipped, never read.
pub fn path_family(path: &str) -> Option<&'static str> {
    let mut p = path.split(['?', '#']).next().unwrap_or("");
    if let Some(i) = p.find("://") {
        p = p[i + 3..].find('/').map_or("", |j| &p[i + 3 + j..]);
    }
    let p = p.trim_end_matches('/');
    // anchored at the start of the path: `/v1/<name>` exactly or followed by `/`
    let seg = |names: &[&str]| names.iter().any(|n| {
        let pre = format!("/v1/{n}");
        p == pre || p.strip_prefix(pre.as_str()).is_some_and(|r| r.starts_with('/'))
    });
    if seg(&["messages", "complete"]) {
        return Some("anthropic");
    }
    if seg(&["responses", "conversations"]) {
        return Some("openai_responses");
    }
    if seg(&["chat/completions", "completions", "embeddings", "moderations", "images", "audio"]) {
        return Some("openai_chat");
    }
    None
}

/// Whether a request path may be routed at all: it starts with `/v1/` (case-sensitive), and has no `//`, no
/// backslash, no dot segment and no percent-encoded dot, slash or backslash in its path part (the query is not read).
/// Anything else is refused `unsupported_path` before any route, so a base path can never be escaped.
pub fn path_ok(path: &str) -> bool {
    // the whole target (query included): never a fragment, a double encoding, an encoded control or non-ASCII
    if !path.is_ascii() || path.bytes().any(|c| c < 0x21 || c == 0x7f || c == b'#') {
        return false;
    }
    let whole = path.to_ascii_lowercase();
    if ["%23", "%25", "%00", "%0d", "%0a"].iter().any(|e| whole.contains(e)) {
        return false;
    }
    let p = path.split('?').next().unwrap_or("");
    if !p.starts_with("/v1/") || p.contains("//") || p.contains('\\') {
        return false;
    }
    let low = p.to_ascii_lowercase();
    if ["%2e", "%2f", "%5c"].iter().any(|e| low.contains(e)) {
        return false;
    }
    !p.split('/').any(|seg| seg == "." || seg == "..")
}

fn private_v4(a: std::net::Ipv4Addr) -> bool {
    let o = a.octets();
    a.is_private() || a.is_loopback() || a.is_link_local() || a.is_unspecified() || a.is_broadcast() || o[0] == 0
        || (o[0] == 100 && (o[1] & 0xc0) == 64)
}

/// A host that must never be an upstream: a private, loopback, link-local (cloud metadata), unspecified or CGNAT
/// address literal, or a loopback / metadata name.
fn private_host(host: &str) -> bool {
    let h = host.to_ascii_lowercase();
    let h = h.trim_end_matches('.').to_string();
    if h == "localhost" || h.ends_with(".localhost") || h == "metadata" || h == "metadata.google.internal" {
        return true;
    }
    if let Some(v6) = h.strip_prefix('[').and_then(|r| r.strip_suffix(']')) {
        return match v6.parse::<std::net::Ipv6Addr>() {
            Ok(a) => {
                let seg = a.segments();
                let s0 = seg[0];
                // NAT64 (64:ff9b::/96), 6to4 (2002::/16) and Teredo (2001:0::/32) carry an IPv4 address inside:
                // never an upstream literal
                let embeds_v4 = (s0 == 0x64 && seg[1] == 0xff9b) || s0 == 0x2002 || (s0 == 0x2001 && seg[1] == 0);
                a.is_loopback() || a.is_unspecified() || (s0 & 0xfe00) == 0xfc00 || (s0 & 0xffc0) == 0xfe80
                    || embeds_v4 || a.to_ipv4_mapped().is_some_and(private_v4)
            }
            Err(_) => true,
        };
    }
    if h.parse::<std::net::Ipv4Addr>().is_ok_and(private_v4) {
        return true;
    }
    // a numeric last label (2130706433, 127.1, 10.1, 0177.0.0.1) or a hex label (0x7f000001) is an address in
    // disguise to some resolvers: never a provider host
    let last = h.rsplit('.').next().unwrap_or("");
    (!last.is_empty() && last.bytes().all(|c| c.is_ascii_digit()))
        || h.split('.').any(|l| l.len() > 2 && l.starts_with("0x") && l[2..].bytes().all(|c| c.is_ascii_hexdigit()))
}

fn well_formed_id(id: &str) -> bool {
    let b = id.as_bytes();
    !b.is_empty() && b.len() <= 40 && b[0].is_ascii_lowercase() && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

fn is_secret_key(key: &str) -> bool {
    let k = key.to_ascii_lowercase();
    SECRET_WORDS.iter().any(|w| k.contains(w))
}

fn wire(family: &str) -> &'static str { providers::family_info(family).map_or("", |f| f.wire_api) }

/// The install key variable the proxy reads for a wire API when a row names none (docs/providers.md).
const DEFAULT_KEY_ENV: &[(&str, &str)] = &[("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY")];

/// The closed value lists of an upstream row, for editors (the dashboard reads them through the API instead of
/// copying them): the path families with their wire API (`default_for` must share the row family's), the timeout keys
/// and their ceiling, and suggestions for the open fields (built-in provider bases per family, default key names).
pub fn field_options() -> Value {
    let reg = providers::Registry::builtin();
    let mut bases: Vec<Value> = vec![];
    for (p, _) in reg.rows() {
        if !PATH_FAMILIES.contains(&p.family.as_str()) { continue; }
        for h in &p.hosts {
            if h.contains('*') { continue; }
            let base = format!("https://{h}{}", p.base_path);
            if !bases.iter().any(|b| b["base"] == base.as_str()) {
                bases.push(serde_json::json!({"base": base, "family": p.family, "provider": p.id}));
            }
        }
    }
    serde_json::json!({
        "family": PATH_FAMILIES, "default_for": PATH_FAMILIES, "paths": ACCOUNT_PATHS,
        "wire": PATH_FAMILIES.iter().map(|f| (f.to_string(), Value::from(wire(f)))).collect::<serde_json::Map<String, Value>>(),
        "timeouts": TIMEOUT_KEYS, "timeout_max": 86_400,
        "key_env": PATH_FAMILIES.iter().filter_map(|f| DEFAULT_KEY_ENV.iter().find(|(w, _)| *w == wire(f)).map(|(_, k)| (f.to_string(), Value::from(*k))))
            .collect::<serde_json::Map<String, Value>>(),
        "bases": bases,
    })
}

fn is_loopback(host: &str) -> bool {
    let h = match host.strip_prefix('[') {
        Some(v6) => return v6.split(']').next() == Some("::1"),
        None => host.rsplit_once(':').map_or(host, |(h, p)| if p.bytes().all(|c| c.is_ascii_digit()) { h } else { host }),
    };
    h == "localhost" || h == "127.0.0.1"
}

/// (scheme, host[:port], base path) of a base URL, or the issue code.
fn split_base(base: &str, sandbox: bool) -> Result<(String, String, String), &'static str> {
    if base.is_empty() || base.len() > 512 || !base.is_ascii() || base.bytes().any(|c| c <= b' ' || c == 0x7f || c == b'\\') {
        return Err("bad_base");
    }
    let (scheme, rest) = base.split_once("://").ok_or("bad_base")?;
    let scheme = scheme.to_ascii_lowercase();
    if !matches!(scheme.as_str(), "https" | "http") || rest.contains(['?', '#']) {
        return Err("bad_base");
    }
    let (host, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, ""),
    };
    if host.is_empty() || host.contains('@') || host.bytes().any(|c| !(c.is_ascii_alphanumeric() || matches!(c, b'.' | b'-' | b':' | b'[' | b']'))) {
        return Err("bad_base");
    }
    // one optional numeric port (1-65535) after the host name or the bracketed IPv6 literal
    let (name, port) = match host.strip_prefix('[') {
        Some(r) => match r.split_once(']') {
            Some((v6, rest)) => (format!("[{v6}]"), rest.strip_prefix(':').map(str::to_string).or(if rest.is_empty() { None } else { Some(String::new()) })),
            None => return Err("bad_base"),
        },
        None => match host.split_once(':') {
            Some((n, p)) => (n.to_string(), Some(p.to_string())),
            None => (host.to_string(), None),
        },
    };
    if name.is_empty() || name.ends_with('.') || (!name.starts_with('[') && name.contains(['[', ']'])) {
        return Err("bad_base");
    }
    if let Some(p) = port {
        if p.is_empty() || p.len() > 5 || !p.bytes().all(|c| c.is_ascii_digit()) || !(1..=65535).contains(&p.parse::<u32>().unwrap_or(0)) {
            return Err("bad_base");
        }
    }
    let path = path.trim_end_matches('/');
    if path.split('/').any(|s| s == "." || s == "..") || path.bytes().any(|c| !(c.is_ascii_alphanumeric() || matches!(c, b'/' | b'-' | b'_' | b'.'))) {
        return Err("bad_base");
    }
    let sandbox_loopback = sandbox && is_loopback(&host.to_ascii_lowercase());
    if scheme == "http" && !sandbox_loopback {
        return Err("insecure_base");
    }
    if private_host(&name) && !sandbox_loopback {
        return Err("private_host");
    }
    Ok((scheme, host.to_ascii_lowercase(), path.to_string()))
}

fn key_ref(v: &Value) -> Result<KeyRef, &'static str> {
    match v {
        Value::Object(m) if m.len() == 1 => {
            let (k, val) = m.iter().next().unwrap();
            let Some(s) = val.as_str() else { return Err("bad_key") };
            match k.as_str() {
                "env" => {
                    let ok = !s.is_empty() && s.len() <= 120 && !s.as_bytes()[0].is_ascii_digit()
                        && s.bytes().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == b'_');
                    if ok { Ok(KeyRef::Env(s.to_string())) } else { Err("bad_key") }
                }
                "file" if !s.is_empty() && s.len() <= 512 && !s.bytes().any(|c| c < b' ') => Ok(KeyRef::File(s.to_string())),
                _ => Err("bad_key"),
            }
        }
        Value::String(_) => Err("secret_in_config"), // a literal value where a reference belongs: never kept
        _ => Err("bad_key"),
    }
}

fn row(i: usize, v: &Value, sandbox: bool, issues: &mut Vec<Issue>) -> Option<Upstream> {
    let mut bad = |code: &'static str| issues.push(Issue { code, index: Some(i) });
    let Value::Object(m) = v else { bad("bad_row"); return None };
    let before = issues.len();
    for k in m.keys() {
        if !ROW_KEYS.contains(&k.as_str()) {
            issues.push(Issue { code: if is_secret_key(k) { "secret_in_config" } else { "unknown_field" }, index: Some(i) });
        }
    }
    let mut bad = |code: &'static str| issues.push(Issue { code, index: Some(i) });
    let id = m.get("id").and_then(Value::as_str).filter(|s| well_formed_id(s)).map(str::to_string);
    if id.is_none() { bad("bad_id"); }
    // `default` names the proxy's single legacy upstream (status, usage rows): never a table row
    let id = match id { Some(i) if i == "default" => { bad("reserved_id"); None } other => other };
    let family = m.get("family").and_then(Value::as_str).filter(|f| PATH_FAMILIES.contains(f)).map(str::to_string);
    if family.is_none() { bad("bad_family"); }
    let base = match m.get("base").and_then(Value::as_str).map(|b| split_base(b, sandbox)) {
        Some(Ok(b)) => Some(b),
        Some(Err(c)) => { bad(c); None }
        None => { bad("bad_base"); None }
    };
    let mut default_for = vec![];
    match m.get("default_for") {
        None | Some(Value::Null) => {}
        Some(Value::Array(a)) => {
            for f in a {
                match f.as_str() {
                    Some(f) if PATH_FAMILIES.contains(&f) && family.as_deref().is_none_or(|fam| wire(fam) == wire(f))
                        && !default_for.iter().any(|d: &String| d == f) => default_for.push(f.to_string()),
                    _ => { bad("bad_default_for"); break; }
                }
            }
        }
        Some(_) => bad("bad_default_for"),
    }
    let enabled = match m.get("enabled") {
        None => true,
        Some(Value::Bool(b)) => *b,
        Some(_) => { bad("bad_enabled"); true }
    };
    let key = match m.get("key") {
        None | Some(Value::Null) => None,
        Some(v) => match key_ref(v) { Ok(k) => Some(k), Err(c) => { bad(c); None } },
    };
    let mut refs = BTreeMap::new();
    match m.get("refs") {
        None | Some(Value::Null) => {}
        Some(Value::Object(r)) => {
            for (name, v) in r {
                let name_ok = !name.is_empty() && name.len() <= 120
                    && name.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'/' | b'_' | b'-' | b'.' | b':'));
                match key_ref(v) {
                    Ok(k) if name_ok => { refs.insert(name.clone(), k); }
                    Ok(_) => { bad("bad_ref"); }
                    Err(c) => { bad(c); }
                }
            }
        }
        Some(_) => bad("bad_ref"),
    }
    let mut timeouts = BTreeMap::new();
    match m.get("timeouts") {
        None | Some(Value::Null) => {}
        Some(Value::Object(t)) => {
            for (k, v) in t {
                match v.as_f64() {
                    Some(s) if TIMEOUT_KEYS.contains(&k.as_str()) && s.is_finite() && s > 0.0 && s <= 86_400.0 => { timeouts.insert(k.clone(), s); }
                    _ => { bad("bad_timeouts"); break; }
                }
            }
        }
        Some(_) => bad("bad_timeouts"),
    }
    let mut row_paths: Option<Vec<String>> = None;
    match m.get("paths") {
        None | Some(Value::Null) => {}
        Some(Value::Array(a)) if !a.is_empty() => {
            let mut v: Vec<String> = vec![];
            for p in a {
                match p.as_str() {
                    Some(p) if ACCOUNT_PATHS.contains(&p) && !v.iter().any(|x| x == p) => v.push(p.to_string()),
                    _ => { bad("bad_paths"); break; }
                }
            }
            row_paths = Some(v);
        }
        Some(_) => bad("bad_paths"),
    }
    let named = match m.get("provider") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if well_formed_id(s) => Some(s.clone()),
        Some(_) => { bad("bad_provider"); None }
    };
    let prompt = match m.get("prompt") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if prompt_ref_ok(s) => Some(s.clone()),
        Some(_) => { bad("bad_prompt"); None }
    };
    if issues.len() != before {
        return None;
    }
    let mut bad = |code: &'static str| issues.push(Issue { code, index: Some(i) });
    let (scheme, host, base_path) = base?;
    let family = family?;
    // The provider registry decides whether the base may be contacted at all, and the base's provider must speak the
    // row's wire API (an `anthropic` row on api.openai.com is refused, never forwarded).
    let target = format!("{scheme}://{host}");
    let reg = providers::active();
    let detected = reg.detect(&target);
    // `provider` never overrides the host: it must name the host's own provider, or (sandbox only) a loopback fake's
    let profile = match (&named, &detected) {
        (None, Detect::Profile(p)) => Some((*p).clone()),
        (Some(n), Detect::Profile(p)) if &p.id == n => Some((*p).clone()),
        (Some(n), Detect::Local) if sandbox && is_loopback(&host) => match reg.get(n) {
            Some(p) => Some(p.clone()),
            None => { bad("bad_provider"); return None; }
        },
        (Some(_), _) => { bad("provider_mismatch"); return None; }
        (None, _) => None,
    };
    let refusal = match (&profile, &detected) {
        (Some(p), _) if p.wire_api() != wire(&family) => Some("unsupported_provider"),
        (Some(p), _) if !p.enabled => Some("provider_disabled"),
        (Some(_), _) => None,
        (None, d) => providers::refusal_code(d),
    };
    let account_backend = profile.as_ref().is_some_and(|p| p.is_account_backend());
    if account_backend && !matches!(detected, Detect::Local)
        && profile.as_ref().is_some_and(|p| base_path != p.base_path) {
        bad("account_base_path");
        return None;
    }
    if account_backend && (key.is_some() || !refs.is_empty()) {
        bad("key_not_allowed"); // an account backend takes the client's own sign-in only: never an install key
        return None;
    }
    if account_backend && prompt.is_some() {
        bad("bad_prompt"); // the prompt step refuses the passthrough paths (compact, search) the account backend serves
        return None;
    }
    if row_paths.is_some() && !account_backend {
        bad("paths_not_allowed"); // only an account backend carries a path allow-list
        return None;
    }
    let paths = row_paths.unwrap_or_else(|| profile.as_ref().map(|p| p.paths.clone()).unwrap_or_default());
    let provider = profile.map(|p| p.id);
    Some(Upstream { id: id?, scheme, host, base_path, family, default_for, enabled, key, refs, timeouts, refusal, provider, paths, account_backend, prompt })
}

impl Table {
    /// Validates a table (JSON or YAML text). `sandbox`: `http://` is accepted for a loopback host (the sandbox fakes).
    pub fn parse(text: &str, sandbox: bool) -> Result<Table, Audit> {
        let refuse = |issues: Vec<Issue>| Audit { ok: false, issues };
        if text.len() > MAX_FILE_BYTES {
            return Err(refuse(vec![Issue { code: "file_too_large", index: None }]));
        }
        let v: Value = match serde_json::from_str(text) {
            Ok(v) => v,
            Err(_) => match serde_yaml::from_str::<Value>(text) {
                Ok(v) if v.is_object() => v,
                _ => return Err(refuse(vec![Issue { code: "unparseable", index: None }])),
            },
        };
        let Value::Object(top) = v else { return Err(refuse(vec![Issue { code: "unparseable", index: None }])) };
        let mut issues = vec![];
        for k in top.keys() {
            if k != "upstreams" && k != "schema" {
                issues.push(Issue { code: if is_secret_key(k) { "secret_in_config" } else { "unknown_field" }, index: None });
            }
        }
        let list = match top.get("upstreams") {
            Some(Value::Array(a)) if !a.is_empty() && a.len() <= MAX_ROWS => a.clone(),
            Some(Value::Array(a)) if a.len() > MAX_ROWS => { issues.push(Issue { code: "too_many_upstreams", index: None }); vec![] }
            _ => { issues.push(Issue { code: "no_upstreams", index: None }); vec![] }
        };
        let mut rows: Vec<Upstream> = vec![];
        for (i, v) in list.iter().enumerate() {
            if let Some(r) = row(i, v, sandbox, &mut issues) {
                if rows.iter().any(|o| o.id == r.id) {
                    issues.push(Issue { code: "duplicate_id", index: Some(i) });
                } else if r.default_for.iter().any(|f| rows.iter().any(|o| o.default_for.contains(f))) {
                    issues.push(Issue { code: "duplicate_default", index: Some(i) });
                } else {
                    rows.push(r);
                }
            }
        }
        if !issues.is_empty() {
            return Err(refuse(issues));
        }
        Ok(Table { rows })
    }

    /// The row with this id.
    pub fn get(&self, id: &str) -> Option<&Upstream> { self.rows.iter().find(|r| r.id == id) }

    /// Every row, in file order.
    pub fn rows(&self) -> &[Upstream] { &self.rows }

    /// The enabled, unrefused account-backend row serving `family`, if the table lists one.
    fn account_row(&self, family: &str) -> Option<&Upstream> {
        self.rows.iter().find(|r| r.account_backend && r.enabled && r.refusal.is_none() && r.serves(family))
    }

    /// The default row for a path family.
    fn default_for(&self, family: &str) -> Option<&Upstream> { self.rows.iter().find(|r| r.default_for.iter().any(|f| f == family)) }

    /// The route of a request: its path family from the path, its profile from the route and User-Agent (the
    /// `clients` table), the profile's `upstream` (or the family default), which must serve the path family.
    /// A path both families have (`/v1/models`, `/v1/files`) takes the family of the profile its User-Agent names on
    /// a family's own route, if exactly one does; otherwise the anthropic default (the proxy's fallback before
    /// tables), else the only defaulted family.
    pub fn route(&self, path: &str, user_agent: &str, clients: &clients::Table) -> Route {
        self.route_for_client(path, user_agent, clients, None)
    }

    /// Route with an optional profile bound by the host to an authenticated application.
    pub fn route_for_client(&self, path: &str, user_agent: &str, clients: &clients::Table, explicit_client: Option<&str>) -> Route {
        if !path_ok(path) {
            return Route { upstream: None, family: None, client: "unknown".into(), auth: None, refusal: Some("unsupported_path") };
        }
        let route_path = path.split(['?', '#']).next().unwrap_or("");
        // S8: Responses compaction is the Responses client's own call: it routes with the profile `/v1/responses`
        // selects (client profiles themselves still do not match it), so Codex's compaction reaches the same row
        let profile_path = if route_path == "/v1/responses/compact" { "/v1/responses" } else { route_path };
        let (family, resolved) = match path_family(path) {
            Some(f) => (f, clients.resolve(&RequestInfo { route: profile_path, user_agent, explicit_client })),
            None => {
                let by_ua: Vec<(&'static str, clients::Resolved)> = [("anthropic", "/v1/messages"), ("openai_responses", "/v1/responses")]
                    .into_iter()
                    .map(|(f, r)| (f, clients.resolve(&RequestInfo { route: r, user_agent, explicit_client })))
                    .filter(|(_, r)| r.matched_by == MatchedBy::UserAgent)
                    .collect();
                match <[_; 1]>::try_from(by_ua) {
                    Ok([(f, r)]) => (f, r),
                    _ => {
                        let f = if self.default_for("anthropic").is_some() { "anthropic" } else {
                            PATH_FAMILIES.iter().copied().find(|f| self.default_for(f).is_some()).unwrap_or("anthropic")
                        };
                        (f, clients.resolve(&RequestInfo { route: route_path, user_agent, explicit_client }))
                    }
                }
            }
        };
        let auth = resolved.profile.auth.clone();
        let client = resolved.client.clone();
        let refused = |code: &'static str| Route { upstream: None, family: Some(family), client: client.clone(), auth: auth.clone(), refusal: Some(code) };
        if explicit_client.is_some_and(|id| id != client) {
            return refused("application_profile_unavailable");
        }
        let row = match resolved.profile.upstream.as_deref() {
            // S8: Codex (the built-in profile names `openai`) goes to an enabled account-backend row serving its family
            // when the table lists one (a ChatGPT sign-in); without such a row nothing changes
            Some("openai") if client == "codex" && self.account_row(family).is_some() => self.account_row(family).unwrap(),
            Some(id) => match self.get(id) { Some(r) => r, None => return refused("unsupported_provider") },
            None => match self.default_for(family) { Some(r) => r, None => return refused("unsupported_provider") },
        };
        if !row.serves(family) {
            return refused("unsupported_provider"); // no cross-family forwarding
        }
        if !row.enabled {
            return refused("provider_disabled");
        }
        if let Some(code) = row.refusal {
            return refused(code);
        }
        if !row.paths.is_empty() && !row.paths.iter().any(|p| p == route_path) {
            return refused("unsupported_path"); // an account backend carries only the endpoints its client calls
        }
        if row.account_backend && auth.as_deref().is_some_and(|a| a != "passthrough") {
            return refused("auth_not_supported"); // no install key or reference exists for an account backend
        }
        Route { upstream: Some(row.id.clone()), family: Some(family), client, auth, refusal: None }
    }

    /// The table as JSON (references by name, never a value).
    pub fn to_json(&self) -> Value {
        json!({"upstreams": self.rows.iter().map(|r| serde_json::to_value(r).unwrap_or(Value::Null)).collect::<Vec<_>>()})
    }
}

enum Active {
    Off,
    Loaded(Table),
    Refused(Audit),
}

static ACTIVE: RwLock<Active> = RwLock::new(Active::Off);

/// Offers a table: accepted, it is in force; refused, every route answers [`FILE_INVALID`] until a valid one loads.
pub fn load(text: &str, sandbox: bool) -> Audit {
    let mut w = ACTIVE.write().unwrap_or_else(|e| e.into_inner());
    match Table::parse(text, sandbox) {
        Ok(t) => { *w = Active::Loaded(t); Audit { ok: true, issues: vec![] } }
        Err(a) => { *w = Active::Refused(a.clone()); a }
    }
}

/// [`load`] from a file.
pub fn load_file(path: &str, sandbox: bool) -> Audit {
    let text = match std::fs::metadata(path) {
        Ok(m) if m.len() as usize > MAX_FILE_BYTES => Err("file_too_large"),
        Ok(_) => std::fs::read_to_string(path).map_err(|_| "file_unreadable"),
        Err(_) => Err("file_unreadable"),
    };
    match text {
        Ok(t) => load(&t, sandbox),
        Err(code) => {
            let a = Audit { ok: false, issues: vec![Issue { code, index: None }] };
            *ACTIVE.write().unwrap_or_else(|e| e.into_inner()) = Active::Refused(a.clone());
            a
        }
    }
}

/// Whether a table was offered (accepted or refused).
pub fn is_loaded() -> bool { !matches!(*ACTIVE.read().unwrap_or_else(|e| e.into_inner()), Active::Off) }

/// [`Table::route`] on the table in force and the client profiles in force, as JSON:
/// `{"upstream", "family", "client", "auth", "refusal"}`.
pub fn route_json(path: &str, user_agent: &str) -> String {
    route_json_for_client(path, user_agent, None)
}

/// Active-table route with a profile selected by authenticated application identity.
pub fn route_json_for_client(path: &str, user_agent: &str, explicit_client: Option<&str>) -> String {
    let r = match &*ACTIVE.read().unwrap_or_else(|e| e.into_inner()) {
        Active::Loaded(t) => t.route_for_client(path, user_agent, &clients::active(), explicit_client),
        Active::Off | Active::Refused(_) => Route { upstream: None, family: path_family(path), client: "unknown".into(), auth: None, refusal: Some(FILE_INVALID) },
    };
    serde_json::to_string(&r).unwrap_or_else(|_| "{}".to_string())
}

/// The table in force as JSON: `{"upstreams": [...]}`, or `{"refused": audit}`, or `null` when none was offered.
pub fn effective_json() -> String {
    match &*ACTIVE.read().unwrap_or_else(|e| e.into_inner()) {
        Active::Off => "null".to_string(),
        Active::Loaded(t) => t.to_json().to_string(),
        Active::Refused(a) => {
            let mut m = Map::new();
            m.insert("refused".into(), serde_json::to_value(a).unwrap_or(Value::Null));
            Value::Object(m).to_string()
        }
    }
}

/// [`Upstream::target`] of the row `id` in the table in force (the one rule the proxy uses), `None` for no such row.
pub fn target_of(id: &str, path: &str) -> Option<String> {
    match &*ACTIVE.read().unwrap_or_else(|e| e.into_inner()) {
        Active::Loaded(t) => t.get(id).map(|u| u.target(path)),
        _ => None,
    }
}

/// The prefix a per-conversation state key (compile checkpoint, caches) takes for a request routed to `upstream_id` as
/// `family` (plan 2026-11-08 S5): empty for the anthropic family on the built-in `anthropic` row or the single
/// legacy upstream (`default`), so every key written before tables existed stays valid; `<family>.<id>` otherwise, so
/// two families or two upstreams never share state.
pub fn state_scope(family: &str, upstream_id: &str, host: &str) -> String {
    // the empty prefix (pre-table keys) only for the single legacy upstream and the built-in Anthropic API row
    let h = host.trim().to_ascii_lowercase();
    let h = h.strip_suffix(":443").unwrap_or(&h).trim_end_matches('.');
    if (family.is_empty() || family == "anthropic") && upstream_id == "anthropic" && h == "api.anthropic.com" {
        return String::new();
    }
    format!("{family}.{upstream_id}")
}

/// No table (tests).
pub fn reset() { *ACTIVE.write().unwrap_or_else(|e| e.into_inner()) = Active::Off; }

/// The provider a client credential (an `x-api-key` value or an `Authorization` value) unmistakably belongs to by its
/// shape, else `None`: `sk-ant-` keys and tokens are Anthropic's; `sk-proj-`, `sk-svcacct-`, `sk-admin-`, `sk-None-`
/// and `sk-` keys carrying OpenAI's `T3BlbkFJ` marker are OpenAI's. Anything else (gateway keys, JWTs such as a
/// ChatGPT sign-in token) is not judged. Never logged; only the verdict leaves.
pub fn credential_provider(value: &str) -> Option<&'static str> {
    let v = value.trim();
    let v = if v.get(..7).is_some_and(|s| s.eq_ignore_ascii_case("bearer ")) { v[7..].trim_start() } else { v };
    if v.starts_with("sk-ant-") {
        return Some("anthropic");
    }
    if ["sk-proj-", "sk-svcacct-", "sk-admin-", "sk-None-"].iter().any(|p| v.starts_with(p))
        || (v.starts_with("sk-") && v.contains("T3BlbkFJ")) {
        return Some("openai");
    }
    None
}

/// Whether a bearer value is a ChatGPT sign-in token: a JWT whose claims name OpenAI's auth issuer or its
/// `https://api.openai.com/auth` claim. Only the verdict leaves; the token is never logged or kept.
pub fn chatgpt_token(value: &str) -> bool {
    let v = value.trim();
    let v = if v.get(..7).is_some_and(|s| s.eq_ignore_ascii_case("bearer ")) { v[7..].trim_start() } else { v };
    let mut parts = v.split('.');
    let (Some(h), Some(payload), Some(_), None) = (parts.next(), parts.next(), parts.next(), parts.next()) else { return false };
    if !h.starts_with("eyJ") || payload.len() > 16_384 {
        return false;
    }
    let Some(claims) = b64url(payload) else { return false };
    let Ok(Value::Object(claims)) = serde_json::from_slice::<Value>(&claims) else { return false };
    claims.contains_key("https://api.openai.com/auth")
        || claims.get("iss").and_then(Value::as_str).is_some_and(|s| s == "https://auth.openai.com")
}

fn b64url(s: &str) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(s.len() * 3 / 4);
    let (mut acc, mut bits) = (0u32, 0u32);
    for c in s.bytes().take_while(|c| *c != b'=') {
        let v = match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'-' | b'+' => 62,
            b'_' | b'/' => 63,
            _ => return None,
        } as u32;
        acc = (acc << 6) | v;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((acc >> bits) as u8);
            acc &= (1 << bits) - 1;
        }
    }
    Some(out)
}

/// The routed-mode credential rule for one client header (plan 2026-11-08 S3/S8): true when `header: value` must not
/// be forwarded to a request routed to `upstream_id` as path family `family`, in the table in force:
/// - `chatgpt-account-id` goes to an account-backend row only;
/// - an account-backend row takes the client's own sign-in only: never an `x-api-key`, never a key shaped as an
///   Anthropic or OpenAI API key;
/// - a ChatGPT sign-in token goes to an account-backend row only (never to api.openai.com or Anthropic);
/// - otherwise [`credential_mismatch`]. Only the verdict leaves.
pub fn client_credential_refused(upstream_id: &str, family: &str, header: &str, value: &str) -> bool {
    let account = match &*ACTIVE.read().unwrap_or_else(|e| e.into_inner()) {
        Active::Loaded(t) => t.get(upstream_id).is_some_and(|u| u.account_backend),
        _ => false,
    };
    credential_refused(account, family, header, value)
}

/// [`client_credential_refused`] for a row whose account-backend flag is known.
pub fn credential_refused(account_backend: bool, family: &str, header: &str, value: &str) -> bool {
    let h = header.to_ascii_lowercase();
    if h == ACCOUNT_HEADER {
        return !account_backend;
    }
    if !matches!(h.as_str(), "authorization" | "x-api-key") {
        return false;
    }
    if account_backend {
        return h == "x-api-key" || credential_provider(value).is_some();
    }
    chatgpt_token(value) || credential_mismatch(family, value)
}

/// True when a client credential is shaped for another provider than the wire API of path family `family`: such a
/// credential is never forwarded (a Codex bearer on `/v1/messages`, an Anthropic key on `/v1/responses`).
pub fn credential_mismatch(family: &str, value: &str) -> bool {
    credential_provider(value).is_some_and(|p| p != wire(family))
}

#[cfg(test)]
#[path = "upstreams_tests.rs"]
mod tests;
