//! The provider profile registry: one table that says, per model provider, which wire family it speaks, which hosts
//! are it, how it authenticates, where its usage numbers sit and (optionally) what its models cost. Built-in rows ship
//! as data (`data/providers.json`); an operator adds or overrides rows with a file (`CC_PROVIDERS_FILE`, JSON or YAML).
//!
//! A profile says how to *read and price* a provider. It can never weaken a decision: there is no field that turns
//! off scanning, redaction, moderation, the guard, the tool gate or the budget, and a file that tries is refused as a
//! whole. A file that fails validation changes nothing (the previous good table stays in force) and yields a
//! content-free [`Audit`]. A host that matches no profile is [`Detect::Unknown`]: callers refuse it
//! (`unsupported_provider`), they never forward it and never treat it as OpenAI.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, RwLock};

/// The bundled profile table.
pub const BUILTIN: &str = include_str!("../data/providers.json");
/// The file schema this module reads and writes.
pub const SCHEMA: &str = "cc.providers/1";
/// The environment variable naming the operator file.
pub const ENV_FILE: &str = "CC_PROVIDERS_FILE";
/// Largest operator file read, in bytes.
pub const MAX_FILE_BYTES: usize = 1 << 20;
/// Most profiles in one table.
pub const MAX_PROFILES: usize = 256;

/// A request/reply family the core can read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FamilyInfo {
    /// The family name, as `cc_shape::Family::parse` spells it for the implemented ones.
    pub name: &'static str,
    /// Whether the core reads this family today. A reserved family is known to the registry (so rows can be planned)
    /// but a profile that names it is refused until its module exists.
    pub implemented: bool,
    /// The wire API group (`anthropic`, `openai`, `gemini`, `bedrock`, `cohere`): the error shape and key family.
    pub wire_api: &'static str,
    /// The price table the family reads when a profile has no pricing of its own.
    pub pricing_key: &'static str,
    /// The tool-gate shape name (`cc_catalog::tool_gate::Shape::parse`), empty while reserved.
    pub gate_shape: &'static str,
}

/// Every family, implemented or reserved. Adding a family means adding a row here and a module in `cc-shape`.
pub const FAMILIES: &[FamilyInfo] = &[
    FamilyInfo { name: "anthropic", implemented: true, wire_api: "anthropic", pricing_key: "anthropic", gate_shape: "anthropic_messages" },
    FamilyInfo { name: "openai_chat", implemented: true, wire_api: "openai", pricing_key: "openai", gate_shape: "openai_chat" },
    FamilyInfo { name: "openai_responses", implemented: true, wire_api: "openai", pricing_key: "openai", gate_shape: "openai_responses" },
    FamilyInfo { name: "gemini", implemented: true, wire_api: "gemini", pricing_key: "gemini", gate_shape: "gemini_generate" },
    FamilyInfo { name: "bedrock_converse", implemented: true, wire_api: "bedrock", pricing_key: "bedrock", gate_shape: "bedrock_converse" },
    FamilyInfo { name: "cohere_chat", implemented: true, wire_api: "cohere", pricing_key: "cohere", gate_shape: "cohere_chat" },
];

/// The family named `name`, if the registry knows it.
pub fn family_info(name: &str) -> Option<&'static FamilyInfo> {
    FAMILIES.iter().find(|f| f.name == name)
}

/// How the provider is authenticated.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Auth {
    /// `bearer` (`Authorization: Bearer <key>`), `header` (the key alone in `header`), `sdk_signed` (the SDK signs
    /// the request; no header to read) or `passthrough` (an account backend: the client's own sign-in is the only
    /// credential; the proxy holds no key for it, and it is reachable only as a routed upstream row, see
    /// [`check_target`]).
    pub kind: String,
    /// The header name for kind `header`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub header: Option<String>,
}

/// Where the usage numbers sit: dotted paths into the reply's `usage` object, first present one wins.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UsageMap {
    /// Input (prompt) token paths.
    pub input: Vec<String>,
    /// Output (completion) token paths.
    pub output: Vec<String>,
    /// Cache-read token paths (may be empty: the provider reports none).
    #[serde(default)]
    pub cache_read: Vec<String>,
    /// Cache-write token paths (may be empty).
    #[serde(default)]
    pub cache_write: Vec<String>,
    /// True when the input figure already includes the cache-read tokens (OpenAI shape), false when it excludes them
    /// (Anthropic shape).
    #[serde(default)]
    pub input_includes_cache: bool,
}

/// A model price in USD per million tokens.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Price {
    /// Input tokens.
    pub input: f64,
    /// Output tokens.
    pub output: f64,
    /// Cache-read tokens (defaults to the input price when absent).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cache_read: Option<f64>,
    /// Cache-write tokens (defaults to the input price when absent).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cache_write: Option<f64>,
}

/// A model-id prefix and the capability tier it is on.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ModelTier {
    /// Model id prefix.
    pub prefix: String,
    /// Tier name (`[a-z0-9_]`).
    pub tier: String,
}

/// What the provider supports.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Capabilities {
    /// Tool calls.
    #[serde(default = "yes")]
    pub tools: bool,
    /// Streamed replies.
    #[serde(default = "yes")]
    pub streaming: bool,
    /// Where the system prompt sits: `message`, `field` or `instructions`.
    #[serde(default = "message")]
    pub system_prompt: String,
}

fn yes() -> bool { true }
fn message() -> String { "message".to_string() }

impl Default for Capabilities {
    fn default() -> Self { Capabilities { tools: true, streaming: true, system_prompt: message() } }
}

/// Size limits.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    /// Largest request body, bytes (0: the caller's own cap applies).
    #[serde(default)]
    pub max_body_bytes: u64,
    /// Whether a streamed reply is allowed.
    #[serde(default = "yes")]
    pub streaming: bool,
}

impl Default for Limits {
    fn default() -> Self { Limits { max_body_bytes: 0, streaming: true } }
}

/// One provider profile.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    /// Stable id (`[a-z][a-z0-9_]{0,39}`).
    pub id: String,
    /// Display name.
    #[serde(default)]
    pub name: String,
    /// The family the provider speaks (a name in [`FAMILIES`]).
    pub family: String,
    /// Hosts that are this provider: an exact host (`api.groq.com`), a host with a port (`localhost:11434`) or a
    /// wildcard (`*.openai.azure.com`, one or more labels).
    pub hosts: Vec<String>,
    /// The path prefix of the provider's API (informational; routes are matched by suffix).
    #[serde(default)]
    pub base_path: String,
    /// Authentication.
    pub auth: Auth,
    /// The client request paths (exact, query ignored) a routed row of this provider may carry; empty: every path of
    /// the row's family. An account backend lists only the endpoints its client calls.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub paths: Vec<String>,
    /// Usage field mapping.
    pub usage: UsageMap,
    /// Price table key: the built-in table to price from (default: the family's).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pricing_key: Option<String>,
    /// Per-model prices (model id prefix to USD per million tokens). Empty: the model is unpriced, never zero.
    #[serde(default)]
    pub pricing: BTreeMap<String, Price>,
    /// Model prefix to capability tier.
    #[serde(default)]
    pub models: Vec<ModelTier>,
    /// What the provider supports.
    #[serde(default)]
    pub capabilities: Capabilities,
    /// Limits.
    #[serde(default)]
    pub limits: Limits,
    /// False: the provider is switched off; its hosts are refused (`provider_disabled`).
    #[serde(default = "yes")]
    pub enabled: bool,
    /// `verified` (checked against the provider's documentation or a live call, see `checked`) or `claimed`.
    #[serde(default = "claimed")]
    pub verified: String,
    /// What was checked (`base_url`, `auth`, `usage`).
    #[serde(default)]
    pub checked: Vec<String>,
    /// Known deviations from the family's reference provider.
    #[serde(default)]
    pub deviations: Vec<String>,
    /// Documentation URLs.
    #[serde(default)]
    pub docs: Vec<String>,
}

fn claimed() -> String { "claimed".to_string() }

/// Where a profile in the effective table came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Source {
    /// Shipped in the core.
    Builtin,
    /// Added by the operator file.
    Operator,
    /// A built-in id replaced by the operator file.
    Override,
}

impl Source {
    /// `builtin`, `operator` or `override`.
    pub fn as_str(self) -> &'static str {
        match self { Source::Builtin => "builtin", Source::Operator => "operator", Source::Override => "override" }
    }
}

/// A named control that no profile may touch.
pub const CONTROLS: &[&str] = &[
    "scan", "scanning", "secrets", "secret_scan", "redact", "redaction", "pii", "moderation", "guard", "tool_gate",
    "tool_filter", "tools_gate", "budget", "budgets", "compression", "controls", "policy", "policies", "bypass",
    "passthrough", "ungoverned", "skip", "skip_controls", "disable", "disabled", "disable_controls", "verdict",
];

/// One reason a table was refused. Content-free: a code, the row's index and (only when it is a valid id) its id.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Issue {
    /// A fixed code (`unknown_family`, `host_conflict`, `control_disable_attempt`, ...).
    pub code: &'static str,
    /// Index of the profile in the file, when the issue belongs to one.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub index: Option<usize>,
    /// The profile id, when it is a well-formed id.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub profile: Option<String>,
    /// The field, from a fixed list.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub field: Option<&'static str>,
}

/// The result of loading an operator table: what the caller may log or store. No profile text, no values.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Audit {
    /// True when the file was accepted and is now in force.
    pub ok: bool,
    /// Always `operator_file`.
    pub source: &'static str,
    /// Profiles in the effective table after the load (the previous table's count when refused).
    pub profiles: usize,
    /// Ids the file added.
    pub added: Vec<String>,
    /// Built-in ids the file replaced.
    pub overridden: Vec<String>,
    /// Why it was refused (empty when ok).
    pub issues: Vec<Issue>,
}

impl Audit {
    /// The audit as JSON text.
    pub fn to_json(&self) -> String { serde_json::to_string(self).unwrap_or_else(|_| "{}".to_string()) }
}

/// The effective table.
#[derive(Debug, Clone, PartialEq)]
pub struct Registry {
    rows: Vec<(Profile, Source)>,
}

/// What a target (a base URL or a host) is.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Detect<'a> {
    /// A listed provider, enabled.
    Profile(&'a Profile),
    /// A listed provider that is switched off.
    Disabled(&'a Profile),
    /// A host that cannot leave the machine (loopback and the reserved test names) and matches no row. Callers read
    /// the family from the request path, as before profiles existed.
    Local,
    /// Matches no profile: refuse `unsupported_provider`.
    Unknown,
    /// Not a usable URL or host: refuse `unsupported_provider`.
    Invalid,
}

fn well_formed_id(id: &str) -> bool {
    let b = id.as_bytes();
    !b.is_empty() && b.len() <= 40 && b[0].is_ascii_lowercase() && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

fn issue(code: &'static str, index: Option<usize>, id: Option<&str>, field: Option<&'static str>) -> Issue {
    Issue { code, index, profile: id.filter(|i| well_formed_id(i)).map(str::to_string), field }
}

// ---- host patterns ----

/// A host pattern: exact (`h`), with a port (`h:p`) or a wildcard (`*.suffix`).
fn valid_host_pattern(p: &str) -> Result<(), &'static str> {
    let (host, port) = match p.rsplit_once(':') {
        Some((h, port)) if !h.contains(':') => (h, Some(port)),
        _ => (p, None),
    };
    if let Some(port) = port {
        if port.is_empty() || port.len() > 5 || !port.bytes().all(|c| c.is_ascii_digit()) || port.parse::<u32>().map_or(true, |n| n == 0 || n > 65535) {
            return Err("invalid_host");
        }
    }
    // `*.suffix` (any subdomain) or `*-suffix` (one label ending in `-x`, e.g. Vertex's `us-central1-aiplatform.googleapis.com`)
    let (wild, name) = match host.strip_prefix("*.").or_else(|| host.strip_prefix("*-")) {
        Some(rest) => (true, rest),
        None => (false, host),
    };
    if name.is_empty() || name.len() > 253 || name.starts_with('.') || name.ends_with('.') || name.contains("..") {
        return Err("invalid_host");
    }
    let labels: Vec<&str> = name.split('.').collect();
    for l in &labels {
        let b = l.as_bytes();
        if b.is_empty() || b.len() > 63 || b[0] == b'-' || b[b.len() - 1] == b'-'
            || !b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
        {
            return Err("invalid_host");
        }
    }
    if wild && (port.is_some() || labels.len() < 2) {
        return Err("host_too_broad"); // `*.com`, or a wildcard with a port
    }
    Ok(())
}

/// Splits a URL or host into (host, port). Strict: anything odd is refused rather than guessed.
fn split_target(target: &str) -> Option<(String, Option<u16>)> {
    let t = target.trim();
    if t.is_empty() || t.len() > 2048 || !t.is_ascii() || t.bytes().any(|c| c <= b' ' || c == b'\\' || c == 0x7f) {
        return None;
    }
    let rest = match t.find("://") {
        Some(i) => {
            let scheme = &t[..i];
            if !matches!(scheme.to_ascii_lowercase().as_str(), "http" | "https") {
                return None;
            }
            &t[i + 3..]
        }
        None => t,
    };
    let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
    let hostport = auth.rsplit_once('@').map_or(auth, |(_, h)| h); // userinfo is never the host
    let (host, port) = if let Some(v6) = hostport.strip_prefix('[') {
        let (h, after) = v6.split_once(']')?;
        let port = after.strip_prefix(':');
        (format!("[{h}]"), port)
    } else {
        match hostport.rsplit_once(':') {
            Some((h, p)) => (h.to_string(), Some(p)),
            None => (hostport.to_string(), None),
        }
    };
    let port = match port {
        None => None,
        Some("") => None,
        Some(p) => Some(p.parse::<u16>().ok()?),
    };
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    if host.is_empty() || host.contains('*') {
        return None;
    }
    Some((host, port))
}

fn is_local_host(host: &str) -> bool {
    if host == "localhost" || host == "[::1]" {
        return true;
    }
    if let Some(a) = host.strip_suffix(".localhost").or_else(|| host.strip_suffix(".test"))
        .or_else(|| host.strip_suffix(".invalid")).or_else(|| host.strip_suffix(".example")) {
        return !a.is_empty();
    }
    let parts: Vec<&str> = host.split('.').collect();
    parts.len() == 4 && parts[0] == "127" && parts.iter().all(|p| p.parse::<u8>().is_ok())
}

/// How well a pattern matches (higher is more specific); `None` for no match.
fn match_rank(pattern: &str, host: &str, port: Option<u16>) -> Option<u32> {
    if let Some(suffix) = pattern.strip_prefix("*-") {
        // one label (no dot) in front of `-suffix`
        let tail_len = suffix.len() + 1;
        let ok = host.len() > tail_len && host.ends_with(suffix) && host.as_bytes()[host.len() - tail_len] == b'-'
            && !host[..host.len() - tail_len].contains('.');
        return ok.then(|| 90 + suffix.len() as u32);
    }
    if let Some(suffix) = pattern.strip_prefix("*.") {
        let ok = host.len() > suffix.len() + 1 && host.ends_with(suffix) && host.as_bytes()[host.len() - suffix.len() - 1] == b'.';
        return ok.then(|| 100 + suffix.len() as u32);
    }
    match pattern.rsplit_once(':') {
        Some((h, p)) if !h.contains(':') => (h == host && p.parse::<u16>().ok() == port).then_some(1000),
        _ => (pattern == host).then_some(500),
    }
}

// ---- validation ----

fn is_token(s: &str) -> bool {
    !s.is_empty() && s.len() <= 64 && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
}

fn valid_path(p: &str) -> bool {
    p.is_empty() || (p.starts_with('/') && p.len() <= 100 && !p.contains("..") && !p.contains("//")
        && p.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'/' | b'-' | b'_' | b'.' | b'{' | b'}')))
}

fn valid_usage_path(p: &str) -> bool {
    !p.is_empty() && p.len() <= 80 && p.split('.').all(|s| !s.is_empty() && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_'))
}

fn price_ok(v: f64) -> bool { v.is_finite() && (0.0..=100_000.0).contains(&v) }

/// Checks one profile (without the cross-row rules). Returns the codes found.
fn check_profile(p: &Profile) -> Vec<(&'static str, Option<&'static str>)> {
    let mut out = Vec::new();
    if !well_formed_id(&p.id) {
        out.push(("invalid_id", Some("id")));
    }
    match family_info(&p.family) {
        None => out.push(("unknown_family", Some("family"))),
        Some(f) if !f.implemented => out.push(("family_not_available", Some("family"))),
        Some(_) => {}
    }
    if p.hosts.is_empty() || p.hosts.len() > 32 {
        out.push(("host_not_listed", Some("hosts")));
    }
    for h in &p.hosts {
        if let Err(code) = valid_host_pattern(h) {
            out.push((code, Some("hosts")));
        }
    }
    if !valid_path(&p.base_path) {
        out.push(("invalid_base_path", Some("base_path")));
    }
    if p.paths.len() > 16 || p.paths.iter().any(|x| !x.starts_with("/v1/") || !valid_path(x) || x.contains(['{', '}'])) {
        out.push(("invalid_paths", Some("paths")));
    }
    if p.name.len() > 80 {
        out.push(("invalid_name", Some("name")));
    }
    match (p.auth.kind.as_str(), &p.auth.header) {
        ("bearer", None) | ("sdk_signed", None) | ("passthrough", None) => {}
        ("header", Some(h)) if is_token(h) => {}
        _ => out.push(("invalid_auth", Some("auth"))),
    }
    let u = &p.usage;
    let paths_ok = |v: &Vec<String>| v.len() <= 4 && v.iter().all(|s| valid_usage_path(s));
    if u.input.is_empty() || u.output.is_empty() || !paths_ok(&u.input) || !paths_ok(&u.output) || !paths_ok(&u.cache_read) || !paths_ok(&u.cache_write) {
        out.push(("invalid_usage", Some("usage")));
    }
    if p.pricing.len() > 512
        || p.pricing.iter().any(|(k, v)| {
            k.is_empty() || k.len() > 80 || k.bytes().any(|c| c <= b' ' || c > 0x7e)
                || !price_ok(v.input) || !price_ok(v.output)
                || v.cache_read.is_some_and(|x| !price_ok(x)) || v.cache_write.is_some_and(|x| !price_ok(x))
        })
    {
        out.push(("invalid_pricing", Some("pricing")));
    }
    if let Some(k) = &p.pricing_key {
        if !is_token(k) {
            out.push(("invalid_pricing", Some("pricing_key")));
        }
    }
    if p.models.len() > 256 || p.models.iter().any(|m| m.prefix.is_empty() || m.prefix.len() > 80 || m.prefix.bytes().any(|c| c <= b' ' || c > 0x7e)
        || m.tier.is_empty() || m.tier.len() > 20 || !m.tier.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_'))
    {
        out.push(("invalid_models", Some("models")));
    }
    if !matches!(p.capabilities.system_prompt.as_str(), "message" | "field" | "instructions") {
        out.push(("invalid_capabilities", Some("capabilities")));
    }
    if p.limits.max_body_bytes > 256 << 20 {
        out.push(("invalid_limits", Some("limits")));
    }
    if !matches!(p.verified.as_str(), "verified" | "claimed") {
        out.push(("invalid_verified", Some("verified")));
    }
    if p.checked.len() > 8 || p.checked.iter().any(|c| !matches!(c.as_str(), "base_url" | "auth" | "usage")) {
        out.push(("invalid_verified", Some("checked")));
    }
    if p.deviations.len() > 32 || p.deviations.iter().any(|d| d.len() > 400) || p.docs.len() > 8 || p.docs.iter().any(|d| d.len() > 300) {
        out.push(("invalid_notes", Some("deviations")));
    }
    out
}

/// A control name anywhere in a profile object (any depth) is a refusal of the whole file.
fn names_a_control(v: &Value) -> bool {
    match v {
        Value::Object(m) => m.iter().any(|(k, val)| CONTROLS.contains(&k.to_ascii_lowercase().as_str()) || names_a_control(val)),
        Value::Array(a) => a.iter().any(names_a_control),
        _ => false,
    }
}

fn parse_text(text: &str) -> Result<Value, &'static str> {
    if text.len() > MAX_FILE_BYTES {
        return Err("file_too_large");
    }
    if let Ok(v) = serde_json::from_str::<Value>(text) {
        return Ok(v);
    }
    serde_yaml::from_str::<Value>(text).map_err(|_| "unparseable")
}

impl Registry {
    /// The built-in table. Panics only if the bundled data is invalid (a unit test guards that).
    pub fn builtin() -> Registry {
        let v: Value = serde_json::from_str(BUILTIN).expect("bundled providers parse");
        let profiles: Vec<Profile> = serde_json::from_value(v["profiles"].clone()).expect("bundled providers fit the schema");
        let r = Registry { rows: profiles.into_iter().map(|p| (p, Source::Builtin)).collect() };
        debug_assert!(r.conflicts().is_empty());
        r
    }

    /// Every profile with its source, in table order.
    pub fn rows(&self) -> impl Iterator<Item = (&Profile, Source)> {
        self.rows.iter().map(|(p, s)| (p, *s))
    }

    /// The profile with this id.
    pub fn get(&self, id: &str) -> Option<&Profile> {
        self.rows.iter().find(|(p, _)| p.id == id).map(|(p, _)| p)
    }

    /// Number of profiles.
    pub fn len(&self) -> usize { self.rows.len() }

    /// True when the table is empty.
    pub fn is_empty(&self) -> bool { self.rows.is_empty() }

    fn conflicts(&self) -> Vec<(String, String)> {
        let mut seen: BTreeMap<&str, &str> = BTreeMap::new();
        let mut out = Vec::new();
        for (p, _) in &self.rows {
            if !p.enabled {
                continue;
            }
            for h in &p.hosts {
                if let Some(other) = seen.insert(h.as_str(), p.id.as_str()) {
                    out.push((other.to_string(), p.id.clone()));
                }
            }
        }
        out
    }

    /// What `target` (a base URL such as `https://api.groq.com/openai/v1`, or a host) is. Host-based; the path is
    /// ignored, `user@` is never read as the host.
    pub fn detect(&self, target: &str) -> Detect<'_> {
        let Some((host, port)) = split_target(target) else { return Detect::Invalid };
        let mut best: Option<(u32, &Profile)> = None;
        for (p, _) in &self.rows {
            for pat in &p.hosts {
                if let Some(rank) = match_rank(pat, &host, port) {
                    if best.map_or(true, |(r, _)| rank > r) {
                        best = Some((rank, p));
                    }
                }
            }
        }
        match best {
            Some((_, p)) if p.enabled => Detect::Profile(p),
            Some((_, p)) => Detect::Disabled(p),
            None if is_local_host(&host) => Detect::Local,
            None => Detect::Unknown,
        }
    }

    /// Merges an operator table over the built-in one. Nothing is returned on any issue: the caller keeps its table.
    pub fn with_operator(&self, text: &str) -> Result<(Registry, Audit), Audit> {
        let refuse = |issues: Vec<Issue>| Audit { ok: false, source: "operator_file", profiles: self.len(), added: vec![], overridden: vec![], issues };
        let root = parse_text(text).map_err(|code| refuse(vec![issue(code, None, None, None)]))?;
        let (schema, list) = match &root {
            Value::Array(_) => (None, &root),
            Value::Object(m) => (m.get("schema"), m.get("profiles").unwrap_or(&Value::Null)),
            _ => return Err(refuse(vec![issue("bad_shape", None, None, None)])),
        };
        if let Some(s) = schema {
            if s.as_str() != Some(SCHEMA) {
                return Err(refuse(vec![issue("bad_schema", None, None, Some("schema"))]));
            }
        }
        if let Value::Object(m) = &root {
            if m.keys().any(|k| k != "schema" && k != "profiles" && k != "retrieved" && k != "capabilities") {
                let code = if names_a_control(&root) { "control_disable_attempt" } else { "unknown_field" };
                return Err(refuse(vec![issue(code, None, None, None)]));
            }
        }
        let Some(items) = list.as_array() else { return Err(refuse(vec![issue("bad_shape", None, None, Some("profiles"))])) };
        if items.len() > MAX_PROFILES {
            return Err(refuse(vec![issue("too_many_profiles", None, None, None)]));
        }
        let mut issues = Vec::new();
        let mut parsed: Vec<(usize, Profile)> = Vec::new();
        for (i, item) in items.iter().enumerate() {
            let id = item.get("id").and_then(Value::as_str);
            if names_a_control(item) {
                issues.push(issue("control_disable_attempt", Some(i), id, None));
                continue;
            }
            match serde_json::from_value::<Profile>(item.clone()) {
                Ok(p) => parsed.push((i, p)),
                Err(_) => issues.push(issue("invalid_profile", Some(i), id, None)),
            }
        }
        let mut ids: BTreeSet<String> = BTreeSet::new();
        let mut rows = self.rows.clone();
        let (mut added, mut overridden) = (Vec::new(), Vec::new());
        for (i, p) in parsed {
            for (code, field) in check_profile(&p) {
                issues.push(issue(code, Some(i), Some(&p.id), field));
            }
            if !ids.insert(p.id.clone()) {
                issues.push(issue("duplicate_id", Some(i), Some(&p.id), Some("id")));
                continue;
            }
            match rows.iter().position(|(q, _)| q.id == p.id) {
                Some(pos) => {
                    if rows[pos].0.family != p.family && rows[pos].1 == Source::Builtin {
                        issues.push(issue("family_change_refused", Some(i), Some(&p.id), Some("family")));
                        continue;
                    }
                    overridden.push(p.id.clone());
                    rows[pos] = (p, Source::Override);
                }
                None => {
                    added.push(p.id.clone());
                    rows.push((p, Source::Operator));
                }
            }
        }
        let merged = Registry { rows };
        for (a, b) in merged.conflicts() {
            let which = if merged.get(&b).is_some() { b } else { a };
            issues.push(issue("host_conflict", None, Some(&which), Some("hosts")));
        }
        if merged.len() > MAX_PROFILES {
            issues.push(issue("too_many_profiles", None, None, None));
        }
        if !issues.is_empty() {
            return Err(refuse(issues));
        }
        let audit = Audit { ok: true, source: "operator_file", profiles: merged.len(), added, overridden, issues: vec![] };
        Ok((merged, audit))
    }

    /// The effective table as JSON, each row with its source.
    pub fn to_json(&self) -> Value {
        let rows: Vec<Value> = self.rows.iter().map(|(p, s)| {
            let mut v = serde_json::to_value(p).unwrap_or(Value::Null);
            v["source"] = json!(s.as_str());
            v
        }).collect();
        json!({"schema": SCHEMA, "profiles": rows})
    }

    /// The per-model prices of every enabled profile as rows `(model prefix, price)`, for a host that wants to
    /// extend its price table with operator prices. Prefix is the key the operator wrote.
    pub fn price_rows(&self) -> Vec<(String, Price)> {
        self.rows.iter().filter(|(p, _)| p.enabled).flat_map(|(p, _)| p.pricing.iter().map(|(k, v)| (k.clone(), *v))).collect()
    }
}

impl Profile {
    /// The family's info (always present for a registry row).
    pub fn family_info(&self) -> Option<&'static FamilyInfo> { family_info(&self.family) }

    /// An account backend: the client's own sign-in is the only credential (auth kind `passthrough`).
    pub fn is_account_backend(&self) -> bool { self.auth.kind == "passthrough" }

    /// The wire API group (`anthropic`, `openai`, ...).
    pub fn wire_api(&self) -> &'static str { self.family_info().map_or("generic", |f| f.wire_api) }

    /// The price table key: the profile's own, else the family's.
    pub fn pricing_table(&self) -> String {
        self.pricing_key.clone().unwrap_or_else(|| self.family_info().map_or(String::new(), |f| f.pricing_key.to_string()))
    }

    /// The first present integer at one of `paths` in `usage` (dotted); `None` when none is present.
    pub fn read_path(usage: &Value, paths: &[String]) -> Option<i64> {
        paths.iter().find_map(|p| {
            let mut cur = usage;
            for seg in p.split('.') {
                cur = cur.get(seg)?;
            }
            cur.as_i64().or_else(|| cur.as_f64().filter(|f| f.is_finite()).map(|f| f as i64))
        })
    }
}

// ---- the active table ----

struct Active {
    registry: Arc<Registry>,
    audit: Option<Audit>,
}

static ACTIVE: RwLock<Option<Active>> = RwLock::new(None);

fn startup() -> Active {
    let base = Registry::builtin();
    match std::env::var(ENV_FILE).ok().filter(|p| !p.trim().is_empty()) {
        None => Active { registry: Arc::new(base), audit: None },
        Some(path) => match read_file(&path).and_then(|t| base.with_operator(&t)) {
            Ok((r, a)) => Active { registry: Arc::new(r), audit: Some(a) },
            Err(a) => Active { registry: Arc::new(base), audit: Some(a) },
        },
    }
}

fn read_file(path: &str) -> Result<String, Audit> {
    let refuse = |code: &'static str| Audit { ok: false, source: "operator_file", profiles: 0, added: vec![], overridden: vec![], issues: vec![issue(code, None, None, None)] };
    let meta = std::fs::metadata(path).map_err(|_| refuse("file_unreadable"))?;
    if meta.len() as usize > MAX_FILE_BYTES {
        return Err(refuse("file_too_large"));
    }
    std::fs::read_to_string(path).map_err(|_| refuse("file_unreadable"))
}

/// The table in force: the built-in one, plus the operator file named by `CC_PROVIDERS_FILE` when it was valid at
/// first use (an invalid file leaves the built-in table; see [`last_audit`]).
pub fn active() -> Arc<Registry> {
    if let Some(a) = ACTIVE.read().unwrap_or_else(|e| e.into_inner()).as_ref() {
        return a.registry.clone();
    }
    let mut w = ACTIVE.write().unwrap_or_else(|e| e.into_inner());
    w.get_or_insert_with(startup).registry.clone()
}

/// The audit of the last load (the startup file or [`load`]); `None` before any operator table was offered.
pub fn last_audit() -> Option<Audit> {
    let _ = active();
    ACTIVE.read().unwrap_or_else(|e| e.into_inner()).as_ref().and_then(|a| a.audit.clone())
}

/// Offers an operator table (JSON or YAML text) over the built-in rows. Accepted: it becomes the table in force.
/// Refused: the previous table stays in force. Either way the audit is returned and kept for [`last_audit`].
pub fn load(text: &str) -> Audit {
    let base = Registry::builtin();
    let mut w = ACTIVE.write().unwrap_or_else(|e| e.into_inner());
    let cur = w.get_or_insert_with(startup);
    match base.with_operator(text) {
        Ok((r, a)) => {
            cur.registry = Arc::new(r);
            cur.audit = Some(a.clone());
            a
        }
        Err(mut a) => {
            a.profiles = cur.registry.len();
            cur.audit = Some(a.clone());
            a
        }
    }
}

/// [`load`] from a file.
pub fn load_file(path: &str) -> Audit {
    match read_file(path) {
        Ok(t) => load(&t),
        Err(mut a) => {
            let mut w = ACTIVE.write().unwrap_or_else(|e| e.into_inner());
            let cur = w.get_or_insert_with(startup);
            a.profiles = cur.registry.len();
            cur.audit = Some(a.clone());
            a
        }
    }
}

/// Back to the built-in table, ignoring `CC_PROVIDERS_FILE` (tests; an operator removing the file restarts instead).
pub fn reset() {
    *ACTIVE.write().unwrap_or_else(|e| e.into_inner()) = Some(Active { registry: Arc::new(Registry::builtin()), audit: None });
}

/// [`Registry::detect`] on the table in force, as JSON for the bindings:
/// `{"status": "profile"|"local"|"disabled"|"unknown"|"invalid", "profile", "family", "wire_api", "verified", "auth", "base_path"}`.
pub fn detect_json(target: &str) -> String {
    let reg = active();
    let v = match reg.detect(target) {
        Detect::Profile(p) | Detect::Disabled(p) => {
            let status = if p.enabled { "profile" } else { "disabled" };
            json!({"status": status, "profile": p.id, "family": p.family, "wire_api": p.wire_api(), "verified": p.verified,
                   "auth": p.auth, "base_path": p.base_path, "pricing": p.pricing_table(), "streaming": p.limits.streaming,
                   "max_body_bytes": p.limits.max_body_bytes})
        }
        Detect::Local => json!({"status": "local"}),
        Detect::Unknown => json!({"status": "unknown"}),
        Detect::Invalid => json!({"status": "invalid"}),
    };
    v.to_string()
}

/// The refusal code for a [`Detect`] that must not be forwarded, or `None` when the call may go on.
pub fn refusal_code(d: &Detect) -> Option<&'static str> {
    match d {
        Detect::Profile(_) | Detect::Local => None,
        Detect::Disabled(_) => Some("provider_disabled"),
        Detect::Unknown | Detect::Invalid => Some("unsupported_provider"),
    }
}

/// The refusal code (`unsupported_provider` or `provider_disabled`) when a call to `target` must not be forwarded
/// under the table in force, `None` when it may go on. The one decision the proxy and both embedded wrappers carry.
pub fn check_target(target: &str) -> Option<&'static str> {
    match active().detect(target) {
        // an account backend (auth `passthrough`) only as a routed row: as the single CC_UPSTREAM or an embedded
        // client's base it would take the install key or any credential the caller sends (plan 2026-11-08 S8)
        Detect::Profile(p) if p.is_account_backend() => Some("unsupported_provider"),
        d => refusal_code(&d),
    }
}

/// The effective table in force as JSON text.
pub fn effective_json() -> String { active().to_json().to_string() }

#[cfg(test)]
#[path = "providers_tests.rs"]
mod tests;
