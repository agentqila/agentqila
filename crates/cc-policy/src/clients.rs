//! Client profiles: one entry per agent (client) that says how the proxy treats a request from it: compression level,
//! content storage, prompt scoring, upstream and auth mode, the tools, MCP servers and agents it may reach. Built-in
//! rows reproduce today's behaviour for Claude Code and Codex; an operator adds or overrides rows with a file (JSON or
//! YAML text). An unknown client gets the safe default profile (see [`Table::default_profile`]).
//!
//! A profile can only narrow. There is no field that turns off scanning, the secret guard, moderation, PII redaction,
//! the tool gate or compression as a control, and a file that names one is refused as a whole. Credentials are
//! references only (`ref:...`). A file that fails validation changes nothing (the previous table stays in force) and
//! yields a content-free [`Audit`]: fixed codes, never profile text or values. This mirrors [`crate::providers`].
//!
//! File shape (all keys optional):
//! `{"schema": "cc.clients/1", "clients": {"<id>": {profile}}, "default_client": {profile without match}}`.
//! For a built-in id the file is merged into the built-in profile object by object (match, tools, mcp, agents, peers):
//! any field the file leaves out keeps the built-in value, so an override can only change what it names. For a new id,
//! or the default client, omitted fields take the safe default (the built-in default for the default client).

use serde::Serialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::sync::{Arc, RwLock};

/// The file schema this module reads.
pub const SCHEMA: &str = "cc.clients/1";
/// Largest operator file read, in bytes.
pub const MAX_FILE_BYTES: usize = 1 << 20;
/// Most named profiles in one table.
pub const MAX_CLIENTS: usize = 256;
/// Most agent hops a client may start (the A2A gateway's cap).
pub const MAX_DEPTH_CAP: u8 = 3;
/// Most links in a whole agent chain (the A2A gateway's cap).
pub const MAX_CHAIN_LINKS: u8 = 8;
/// The id of the default profile.
pub const DEFAULT_ID: &str = "default";
/// Compression levels a profile may name.
pub const LEVELS: &[&str] = &["O0", "O1", "O2", "O3"];
/// Prompt scoring values (a boolean is also read: true = on, false = off).
pub const SCORING_VALUES: &[&str] = &["off", "workspace", "on"];
/// Tool modes (`tools.mode`, `tools.additional_tools`).
pub const TOOL_MODES: &[&str] = &["gate", "deny_all"];
/// MCP modes.
pub const MCP_MODES: &[&str] = &["deny", "allow_listed"];
/// Reach values (`agents.reach`, `agents.peers.reach`).
pub const REACH_VALUES: &[&str] = &["none", "listed", "all"];
/// Fixed auth modes; `ref:<name>` is the open form.
pub const AUTH_MODES: &[&str] = &["passthrough", "proxy_key"];
/// Protection values, by field.
pub const PRIVACY_MODES: &[&str] = &["standard", "encrypted", "sealed"];
/// `protection.content_storage` and `protection.debug_logs`.
pub const ON_OFF: &[&str] = &["on", "off"];
/// `protection.workflow_capture`.
pub const WORKFLOW_CAPTURE: &[&str] = &["off", "metadata", "content"];
/// `unknown_items`: what the proxy does with a Responses item of a type it does not know (decision W20). Not a
/// protection field: the install kill switch [`UNKNOWN_ITEMS_ENV`]`=refuse` forces `refuse` for every client.
pub const UNKNOWN_ITEMS: &[&str] = &["refuse", "scan_and_forward"];
/// The install kill switch for `unknown_items` (the same name `cc_shape::unknown_items` reads).
pub const UNKNOWN_ITEMS_ENV: &str = "CC_UNKNOWN_ITEMS";

/// The id of the built-in profile for an application that embeds the runtime through an SDK (`rt.connect`,
/// `/api/runtime/*`). It is chosen only by name (an embedded run's client, an application's `client_profile`): it has
/// no route or User-Agent match, so no proxied request can land on it by accident.
pub const EMBEDDED_SDK: &str = "embedded_sdk";

/// Display names of the built-in profiles, for the dashboard (it reads them through [`field_options`]).
pub const BUILTIN_LABELS: &[(&str, &str)] = &[("claude_code", "Claude Code"), ("codex", "Codex"), (EMBEDDED_SDK, "Embedded SDK")];

/// The display name of a built-in profile id (`None` for any other id).
pub fn builtin_label(id: &str) -> Option<&'static str> {
    BUILTIN_LABELS.iter().find(|(k, _)| *k == id).map(|(_, v)| *v)
}

/// The built-in default of `unknown_items` for a client id: `scan_and_forward` for `codex` (a newer Codex adds item
/// types faster than releases follow), `refuse` for every other id.
pub fn builtin_unknown_items(id: &str) -> &'static str {
    if id == "codex" { "scan_and_forward" } else { "refuse" }
}

/// The closed value lists of every enumerated profile field, for editors (the dashboard reads them through the API
/// instead of copying them). The parser below reads the same constants.
pub fn field_options() -> Value {
    json!({
        "level": LEVELS, "prompt_scoring": SCORING_VALUES, "tools_mode": TOOL_MODES, "tools_additional": TOOL_MODES,
        "mcp_mode": MCP_MODES, "agents_reach": REACH_VALUES, "peers_reach": REACH_VALUES,
        "max_depth": (0..=MAX_DEPTH_CAP).collect::<Vec<u8>>(), "auth": AUTH_MODES, "auth_ref_prefix": "ref:",
        "unknown_items": UNKNOWN_ITEMS,
        "builtin_labels": BUILTIN_LABELS.iter().map(|(k, v)| (k.to_string(), json!(v))).collect::<Map<String, Value>>(),
        "protection": {"privacy_mode": PRIVACY_MODES, "content_storage": ON_OFF, "debug_logs": ON_OFF,
                       "workflow_capture": WORKFLOW_CAPTURE},
    })
}

/// Compression level.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum Level {
    /// No compression.
    O0,
    /// Light.
    O1,
    /// Full semantic.
    O2,
    /// Most aggressive.
    O3,
}

/// Prompt scoring setting.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Scoring {
    /// Off.
    Off,
    /// Follows the workspace setting.
    Workspace,
    /// On.
    On,
}

/// How far a client may reach: nobody, the listed ones, or everyone visible to it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Reach {
    /// No one.
    None,
    /// Only those named.
    Listed,
    /// Everyone registered and visible (still passes every grant and chain check).
    All,
}

/// How a request is matched to a profile.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Match {
    /// Routes the profile applies to. A request route matches an entry when it equals it or ends with it as a path
    /// suffix (the entry starts with `/`, so `/messages` matches `/v1/messages` but not `/v1/xmessages`). Compared
    /// case-sensitively.
    pub routes: Vec<String>,
    /// User-Agent substrings (lowercase only; a non-empty, lowercase token is required by the loader). Empty: any User-Agent on the route. Overlapping substrings across profiles
    /// (`claude` and `claude-cli`) are allowed; the longest matching token decides at resolve time.
    pub user_agent: Vec<String>,
}

/// Tool policy mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolMode {
    /// The workspace tool policy decides each tool.
    Gate,
    /// Refuse every tool not listed.
    DenyAll,
}

/// Tool settings.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Tools {
    /// How tools are treated.
    pub mode: ToolMode,
    /// Tool names this client was listed for.
    pub allow: Vec<String>,
    /// How tool definitions that arrive inside a request are treated.
    pub additional_tools: ToolMode,
}

/// MCP mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum McpMode {
    /// No MCP through the proxy.
    Deny,
    /// Only the listed servers.
    AllowListed,
}

/// MCP settings.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Mcp {
    /// Whether MCP servers may be used.
    pub mode: McpMode,
    /// Servers allowed under `allow_listed`.
    pub servers: Vec<String>,
}

/// Peer-install reach.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Peers {
    /// Who.
    pub reach: Reach,
    /// Peers named under `listed`.
    pub allow: Vec<String>,
}

/// Agent-to-agent settings.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Agents {
    /// Which agents in this install the client may call.
    pub reach: Reach,
    /// Agents named under `listed`.
    pub may_call: Vec<String>,
    /// Agents that may call this client.
    pub may_be_called_by: Vec<String>,
    /// Peer installs.
    pub peers: Peers,
    /// Chain depth for calls this client starts (0 to [`MAX_DEPTH_CAP`]).
    pub max_depth: u8,
}

/// Protection a client profile asks for on top of the levels above it (install floor, organization, workspace).
/// `None`: inherit. A value can only be as strict as or stricter than what is above; the resolver
/// (`cc_safety::privacy::resolve_protection`) never lets it loosen anything.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct Protection {
    /// `standard`, `encrypted` or `sealed`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub privacy_mode: Option<String>,
    /// `on` or `off`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub content_storage: Option<String>,
    /// `on` or `off`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub debug_logs: Option<String>,
    /// Automatic workflow capture: `off`, `metadata` or `content` (`None`: off). Opt-in per profile; a level above can
    /// only lower it, and `content` is refused under Sealed (`cc_safety::privacy::workflow_capture_effective`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub workflow_capture: Option<String>,
}

impl Protection {
    /// True when nothing is set (the field is then left out of the serialised profile, so the table digest of a
    /// profile without protection is unchanged).
    pub fn is_empty(&self) -> bool {
        self.privacy_mode.is_none() && self.content_storage.is_none() && self.debug_logs.is_none() && self.workflow_capture.is_none()
    }
}

/// The protection level a profile contributes to a request: what the resolver takes as the client-profile level.
/// `None` = this profile sets nothing for the field.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct ProtectionLevels {
    /// Privacy mode level.
    pub privacy_mode: Option<String>,
    /// Content storage level (`off` also when the profile's boolean `content_storage` is false).
    pub content_storage: Option<String>,
    /// Debug logs level (`off` also when the profile's boolean `debug_logs` is false).
    pub debug_logs: Option<String>,
    /// Workflow capture the profile asks for (`None`: off, left out of the JSON so existing levels are unchanged).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub workflow_capture: Option<String>,
}

/// One client profile.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ClientProfile {
    /// Stable id (`[a-z][a-z0-9_]{0,39}`); `default` for the default profile.
    pub id: String,
    /// How a request is matched (empty for the default profile).
    #[serde(rename = "match")]
    pub matcher: Match,
    /// Compression level.
    pub level: Level,
    /// Whether (redacted) content may be stored.
    pub content_storage: bool,
    /// Whether debug logs are written.
    pub debug_logs: bool,
    /// Protection levels this profile asks for (tighten only).
    #[serde(skip_serializing_if = "Protection::is_empty")]
    pub protection: Protection,
    /// Prompt scoring.
    pub prompt_scoring: Scoring,
    /// Upstream id in the install's allow-list (`CC_UPSTREAMS_FILE`); `None`: the path family's default upstream.
    pub upstream: Option<String>,
    /// `proxy_key`, `passthrough` or a `ref:` credential reference; `None`: none.
    pub auth: Option<String>,
    /// Tool policy.
    pub tools: Tools,
    /// MCP policy.
    pub mcp: Mcp,
    /// Agent reach.
    pub agents: Agents,
    /// `refuse` or `scan_and_forward`; `None`: the built-in default for this id ([`builtin_unknown_items`]). Left out
    /// of the JSON when unset, so the digest of a table that sets none is unchanged.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub unknown_items: Option<String>,
}

impl ClientProfile {
    /// The level this profile adds to a request's protection. The boolean `content_storage` / `debug_logs` (false =
    /// off) and the `protection` object both tighten: the stricter wins, so `off` if either says off.
    pub fn protection_levels(&self) -> ProtectionLevels {
        let flag = |allowed: bool, set: &Option<String>| match (allowed, set.as_deref()) {
            (false, _) | (_, Some("off")) => Some("off".to_string()),
            (true, Some(v)) => Some(v.to_string()),
            (true, None) => None,
        };
        ProtectionLevels {
            privacy_mode: self.protection.privacy_mode.clone(),
            content_storage: flag(self.content_storage, &self.protection.content_storage),
            debug_logs: flag(self.debug_logs, &self.protection.debug_logs),
            workflow_capture: self.protection.workflow_capture.clone().filter(|v| v != "off"),
        }
    }

    /// The `unknown_items` value in force for this profile: its own, else the built-in default for its id; always
    /// `refuse` when the install kill switch ([`UNKNOWN_ITEMS_ENV`]`=refuse`) is set.
    pub fn unknown_items_effective(&self) -> &'static str {
        if std::env::var(UNKNOWN_ITEMS_ENV).is_ok_and(|v| v.trim().eq_ignore_ascii_case("refuse")) {
            return "refuse";
        }
        match self.unknown_items.as_deref() {
            Some("scan_and_forward") => "scan_and_forward",
            Some(_) => "refuse",
            None => builtin_unknown_items(&self.id),
        }
    }

    fn safe_default() -> ClientProfile {
        ClientProfile {
            id: DEFAULT_ID.to_string(),
            matcher: Match { routes: vec![], user_agent: vec![] },
            level: Level::O1, // O1: the tool-output cut without folds, what O0 meant before revision 9
            content_storage: false,
            debug_logs: false,
            protection: Protection::default(),
            prompt_scoring: Scoring::Off,
            upstream: None,
            auth: None,
            tools: Tools { mode: ToolMode::DenyAll, allow: vec![], additional_tools: ToolMode::Gate },
            mcp: Mcp { mode: McpMode::Deny, servers: vec![] },
            agents: Agents { reach: Reach::None, may_call: vec![], may_be_called_by: vec![], peers: Peers { reach: Reach::None, allow: vec![] }, max_depth: 0 },
            unknown_items: None,
        }
    }

    fn builtin(id: &str, route: &str, ua: &str, level: Level, upstream: &str, auth: &str, scoring: Scoring) -> ClientProfile {
        let mut p = ClientProfile::safe_default();
        p.id = id.to_string();
        p.matcher = Match { routes: vec![route.to_string()], user_agent: vec![ua.to_string()] };
        p.level = level;
        p.prompt_scoring = scoring;
        // Built-ins allow storage and debug logs: enforcement ANDs them with the install's own settings, so with no
        // CC_CLIENTS_FILE the install alone decides (no config = unchanged). Only the safe default turns them off.
        p.content_storage = true;
        p.debug_logs = true;
        p.upstream = Some(upstream.to_string());
        p.auth = Some(auth.to_string());
        p.tools = Tools { mode: ToolMode::Gate, allow: vec![], additional_tools: ToolMode::Gate };
        p
    }

    /// The built-in profile of an embedded SDK application: client-neutral. No match (chosen by name only), no
    /// compression (O0, as the default), no upstream or auth of its own (the application calls its provider itself),
    /// the workspace tool policy decides every tool (no client-specific tool rules), MCP denied, no agent reach.
    /// Storage and debug logs follow the install, as the other built-ins; every guard of the default applies.
    fn embedded_sdk() -> ClientProfile {
        let mut p = ClientProfile::safe_default();
        p.id = EMBEDDED_SDK.to_string();
        p.prompt_scoring = Scoring::Workspace;
        p.content_storage = true;
        p.debug_logs = true;
        p.tools = Tools { mode: ToolMode::Gate, allow: vec![], additional_tools: ToolMode::Gate };
        p
    }
}

/// A named control that no profile may touch: the provider list, plus the compression switch.
const EXTRA_CONTROLS: &[&str] = &["compression_off", "scan_off", "tool_gate_off", "guard_off", "moderation_off", "redact_off"];
const OFF_SUFFIXES: &[&str] = &["_off", "_disabled", "_disable", "_skip", "_bypass"];
const OFF_PREFIXES: &[&str] = &["no_", "disable_", "skip_", "bypass_"];
const SECRET_WORDS: &[&str] = &["api_key", "apikey", "secret", "password", "passwd", "token", "credential", "authorization", "bearer", "private_key", "access_key"];

fn is_control(key: &str) -> bool {
    let k = key.to_ascii_lowercase();
    if crate::providers::CONTROLS.contains(&k.as_str()) || EXTRA_CONTROLS.contains(&k.as_str()) {
        return true;
    }
    OFF_SUFFIXES.iter().filter_map(|s| k.strip_suffix(s)).chain(OFF_PREFIXES.iter().filter_map(|p| k.strip_prefix(p)))
        .any(|stem| crate::providers::CONTROLS.contains(&stem))
}

fn is_secret_key(key: &str) -> bool {
    let k = key.to_ascii_lowercase();
    SECRET_WORDS.iter().any(|w| k.contains(w))
}

/// The code for a key the schema does not have.
fn unknown_key_code(key: &str) -> &'static str {
    if is_control(key) { "control_disable_attempt" } else if is_secret_key(key) { "secret_in_profile" } else { "unknown_field" }
}

/// One reason a table was refused. Content-free: a fixed code, the client id (only when a valid id) and a field name
/// from a fixed list.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Issue {
    /// A fixed code (`unknown_field`, `bad_level`, `control_disable_attempt`, ...).
    pub code: &'static str,
    /// The client id, when it is a well-formed id.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client: Option<String>,
    /// The field, from a fixed list.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub field: Option<&'static str>,
}

/// The result of loading an operator file: what the caller may log or store. No profile text, no values.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Audit {
    /// True when the file was accepted and is now in force.
    pub ok: bool,
    /// Named profiles in the effective table after the load (the previous table's count when refused).
    pub profiles: usize,
    /// Ids the file added.
    pub added: Vec<String>,
    /// Ids the file replaced.
    pub overridden: Vec<String>,
    /// True when the file replaced the default profile.
    pub default_overridden: bool,
    /// Why it was refused (empty when ok).
    pub issues: Vec<Issue>,
    /// Digest of the table in force after the load (the previous table's when refused).
    pub digest: String,
}

impl Audit {
    /// The audit as JSON text.
    pub fn to_json(&self) -> String { serde_json::to_string(self).unwrap_or_else(|_| "{}".to_string()) }
}

fn well_formed_id(id: &str) -> bool {
    let b = id.as_bytes();
    !b.is_empty() && b.len() <= 40 && b[0].is_ascii_lowercase() && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

const FIELD_NAMES: &[&str] = &[
    "schema", "clients", "default_client", "match", "routes", "user_agent", "level", "content_storage", "debug_logs",
    "prompt_scoring", "upstream", "auth", "tools", "mode", "allow", "additional_tools", "mcp", "servers", "unlisted",
    "agents", "reach", "may_call", "may_be_called_by", "peers", "max_depth", "id", "protection", "privacy_mode",
    "workflow_capture", "unknown_items",
];

fn field_name(f: &str) -> Option<&'static str> { FIELD_NAMES.iter().copied().find(|n| *n == f) }

struct Ctx<'a> {
    client: Option<&'a str>,
    out: &'a mut Vec<Issue>,
}

impl Ctx<'_> {
    fn add(&mut self, code: &'static str, field: &str) {
        self.out.push(Issue { code, client: self.client.filter(|c| well_formed_id(c)).map(str::to_string), field: field_name(field) });
    }

    /// Reports every key of `m` not in `allowed`.
    fn keys(&mut self, m: &Map<String, Value>, allowed: &[&str]) {
        for k in m.keys() {
            if !allowed.contains(&k.as_str()) {
                self.out.push(Issue { code: unknown_key_code(k), client: self.client.filter(|c| well_formed_id(c)).map(str::to_string), field: None });
            }
        }
    }
}

fn token_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= 64 && s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.'))
}

fn route_ok(s: &str) -> bool {
    s.starts_with('/') && s.len() <= 100 && !s.contains("..") && !s.contains("//")
        && s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'/' | b'-' | b'_' | b'.' | b'{' | b'}'))
}

fn ua_ok(s: &str) -> bool { !s.trim().is_empty() && s.len() <= 64 && !s.bytes().any(|c| c.is_ascii_uppercase()) && s.bytes().all(|c| (0x20..0x7f).contains(&c)) }

fn looks_secret(s: &str) -> bool {
    let l = s.to_ascii_lowercase();
    l.starts_with("sk-") || l.starts_with("sk_") || l.starts_with("ghp_") || l.starts_with("gho_") || l.starts_with("xox")
        || l.starts_with("akia") || l.starts_with("eyj") || l.starts_with("bearer ") || l.contains("-----begin")
        || (s.len() >= 32 && s.bytes().all(|c| c.is_ascii_alphanumeric()))
}

fn get_obj<'a>(m: &'a Map<String, Value>, key: &str, cx: &mut Ctx) -> Option<&'a Map<String, Value>> {
    match m.get(key) {
        None | Some(Value::Null) => None,
        Some(Value::Object(o)) => Some(o),
        Some(_) => { cx.add("bad_type", key); None }
    }
}

fn get_list(m: &Map<String, Value>, key: &'static str, kind: fn(&str) -> bool, cx: &mut Ctx, lower: bool) -> Option<Vec<String>> {
    let v = m.get(key)?;
    let Value::Array(a) = v else { cx.add("bad_type", key); return None };
    if a.len() > 64 {
        cx.add("bad_value", key);
        return None;
    }
    let mut out = BTreeSet::new();
    for x in a {
        if x.as_str().is_some_and(looks_secret) {
            cx.add("secret_in_profile", key);
            return None;
        }
        match x.as_str() {
            Some(s) if kind(s) => { out.insert(if lower { s.trim().to_ascii_lowercase() } else { s.to_string() }); }
            _ => { cx.add(if key == "routes" || key == "user_agent" { "bad_match" } else { "bad_value" }, key); return None; }
        }
    }
    Some(out.into_iter().collect())
}

fn get_reach(m: &Map<String, Value>, cx: &mut Ctx, into: &mut Reach) {
    match m.get("reach") {
        None => {}
        Some(Value::String(s)) => match s.as_str() {
            "none" => *into = Reach::None,
            "listed" => *into = Reach::Listed,
            "all" => *into = Reach::All,
            _ => cx.add("bad_reach", "reach"),
        },
        Some(_) => cx.add("bad_reach", "reach"),
    }
}

fn get_tool_mode(m: &Map<String, Value>, key: &'static str, cx: &mut Ctx, into: &mut ToolMode) {
    match m.get(key) {
        None => {}
        Some(Value::String(s)) => match s.as_str() {
            "gate" => *into = ToolMode::Gate,
            "deny_all" => *into = ToolMode::DenyAll,
            _ => cx.add("bad_enum", key),
        },
        Some(_) => cx.add("bad_enum", key),
    }
}

/// A protection value from a closed list; null or absent is "inherit". Anything else is `bad_protection`.
fn get_protection(m: &Map<String, Value>, key: &'static str, allowed: &[&str], cx: &mut Ctx) -> Option<String> {
    match m.get(key) {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if allowed.contains(&s.as_str()) => Some(s.clone()),
        Some(_) => { cx.add("bad_protection", key); None }
    }
}

fn get_bool(m: &Map<String, Value>, key: &'static str, cx: &mut Ctx, into: &mut bool) {
    match m.get(key) {
        None => {}
        Some(Value::Bool(b)) => *into = *b,
        Some(_) => cx.add("bad_type", key),
    }
}

/// Parses one profile object (already merged over its base). Every problem is recorded; the result is only usable when
/// nothing was recorded.
fn parse_profile(id: &str, m: &Map<String, Value>, is_default: bool, cx: &mut Ctx) -> ClientProfile {
    let mut p = ClientProfile::safe_default();
    p.id = id.to_string();
    let top: &[&str] = if is_default {
        &["level", "content_storage", "debug_logs", "protection", "prompt_scoring", "upstream", "auth", "tools", "mcp", "agents", "unknown_items"]
    } else {
        &["match", "level", "content_storage", "debug_logs", "protection", "prompt_scoring", "upstream", "auth", "tools", "mcp", "agents", "unknown_items"]
    };
    cx.keys(m, top);
    if !is_default {
        if let Some(mm) = get_obj(m, "match", cx) {
            cx.keys(mm, &["routes", "user_agent"]);
            if let Some(r) = get_list(mm, "routes", route_ok, cx, false) { p.matcher.routes = r; }
            if let Some(u) = get_list(mm, "user_agent", ua_ok, cx, true) { p.matcher.user_agent = u; }
        }
    }
    match m.get("level") {
        None => {}
        Some(Value::String(s)) => match s.as_str() {
            "O0" => p.level = Level::O0,
            "O1" => p.level = Level::O1,
            "O2" => p.level = Level::O2,
            "O3" => p.level = Level::O3,
            _ => cx.add("bad_level", "level"),
        },
        Some(_) => cx.add("bad_level", "level"),
    }
    get_bool(m, "content_storage", cx, &mut p.content_storage);
    get_bool(m, "debug_logs", cx, &mut p.debug_logs);
    if let Some(pr) = get_obj(m, "protection", cx) {
        cx.keys(pr, &["privacy_mode", "content_storage", "debug_logs", "workflow_capture"]);
        p.protection.privacy_mode = get_protection(pr, "privacy_mode", PRIVACY_MODES, cx);
        p.protection.content_storage = get_protection(pr, "content_storage", ON_OFF, cx);
        p.protection.debug_logs = get_protection(pr, "debug_logs", ON_OFF, cx);
        p.protection.workflow_capture = get_protection(pr, "workflow_capture", WORKFLOW_CAPTURE, cx);
        // A profile that seals its own requests cannot also ask for their content to be kept.
        if p.protection.workflow_capture.as_deref() == Some("content") && p.protection.privacy_mode.as_deref() == Some("sealed") {
            cx.add("capture_content_sealed", "workflow_capture");
        }
    }
    match m.get("prompt_scoring") {
        None => {}
        Some(Value::Bool(b)) => p.prompt_scoring = if *b { Scoring::On } else { Scoring::Off },
        Some(Value::String(s)) => match s.as_str() {
            "off" => p.prompt_scoring = Scoring::Off,
            "workspace" => p.prompt_scoring = Scoring::Workspace,
            "on" => p.prompt_scoring = Scoring::On,
            _ => cx.add("bad_scoring", "prompt_scoring"),
        },
        Some(_) => cx.add("bad_scoring", "prompt_scoring"),
    }
    match m.get("upstream") {
        None | Some(Value::Null) => p.upstream = None,
        Some(Value::String(s)) if well_formed_id(s) => p.upstream = Some(s.clone()),
        Some(Value::String(s)) if looks_secret(s) => cx.add("secret_in_profile", "upstream"),
        Some(_) => cx.add("bad_upstream", "upstream"),
    }
    match m.get("auth") {
        None | Some(Value::Null) => p.auth = None,
        Some(Value::String(s)) => {
            let reference = s.strip_prefix("ref:").is_some_and(|r| {
                !r.is_empty() && r.len() <= 120 && r.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'/' | b'_' | b'-' | b'.' | b':'))
            });
            if s == "proxy_key" || s == "passthrough" || reference {
                p.auth = Some(s.clone());
            } else if looks_secret(s) {
                cx.add("secret_in_profile", "auth");
            } else {
                cx.add("bad_auth", "auth");
            }
        }
        Some(_) => cx.add("bad_auth", "auth"),
    }
    match m.get("unknown_items") {
        None | Some(Value::Null) => p.unknown_items = None,
        Some(Value::String(s)) if UNKNOWN_ITEMS.contains(&s.as_str()) => p.unknown_items = Some(s.clone()),
        Some(_) => cx.add("bad_enum", "unknown_items"),
    }
    if let Some(t) = get_obj(m, "tools", cx) {
        cx.keys(t, &["mode", "allow", "additional_tools"]);
        get_tool_mode(t, "mode", cx, &mut p.tools.mode);
        get_tool_mode(t, "additional_tools", cx, &mut p.tools.additional_tools);
        if let Some(a) = get_list(t, "allow", token_ok, cx, false) { p.tools.allow = a; }
    }
    if let Some(mc) = get_obj(m, "mcp", cx) {
        cx.keys(mc, &["mode", "servers", "unlisted"]);
        match mc.get("mode") {
            None => {}
            Some(Value::String(s)) if s == "deny" => p.mcp.mode = McpMode::Deny,
            Some(Value::String(s)) if s == "allow_listed" => p.mcp.mode = McpMode::AllowListed,
            Some(_) => cx.add("bad_mcp_mode", "mode"),
        }
        if mc.get("unlisted").is_some_and(|u| u.as_str() != Some("deny")) {
            cx.add("bad_mcp_mode", "unlisted");
        }
        if let Some(s) = get_list(mc, "servers", token_ok, cx, false) { p.mcp.servers = s; }
    }
    if let Some(a) = get_obj(m, "agents", cx) {
        cx.keys(a, &["reach", "may_call", "may_be_called_by", "peers", "max_depth"]);
        get_reach(a, cx, &mut p.agents.reach);
        if let Some(l) = get_list(a, "may_call", token_ok, cx, false) { p.agents.may_call = l; }
        if let Some(l) = get_list(a, "may_be_called_by", token_ok, cx, false) { p.agents.may_be_called_by = l; }
        match a.get("max_depth") {
            None => {}
            Some(v) => match v.as_u64() {
                Some(n) if n <= MAX_DEPTH_CAP as u64 => p.agents.max_depth = n as u8,
                Some(_) => cx.add("depth_over_cap", "max_depth"),
                None if v.as_i64().is_some() => cx.add("bad_value", "max_depth"),
                None => cx.add("bad_type", "max_depth"),
            },
        }
        if let Some(pe) = get_obj(a, "peers", cx) {
            cx.keys(pe, &["reach", "allow"]);
            get_reach(pe, cx, &mut p.agents.peers.reach);
            if let Some(l) = get_list(pe, "allow", token_ok, cx, false) { p.agents.peers.allow = l; }
        }
    }
    p
}

/// Two profiles conflict only when they share a route EXACTLY and a User-Agent token EXACTLY (an empty UA list is a
/// wildcard and shares with any). Overlapping substrings (`claude` / `claude-cli`) or route suffixes (`/messages` /
/// `/v1/messages`) are not conflicts: Task 2's resolver picks the longest matching token.
fn matches_overlap(a: &Match, b: &Match) -> bool {
    a.routes.iter().any(|r| b.routes.contains(r))
        && (a.user_agent.is_empty() || b.user_agent.is_empty() || a.user_agent.iter().any(|u| b.user_agent.contains(u)))
}

fn canon(v: &Value, out: &mut String) {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            out.push('{');
            for (i, k) in keys.into_iter().enumerate() {
                if i > 0 { out.push(','); }
                out.push_str(&Value::String(k.clone()).to_string());
                out.push(':');
                canon(&m[k], out);
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 { out.push(','); }
                canon(x, out);
            }
            out.push(']');
        }
        other => out.push_str(&other.to_string()),
    }
}

fn parse_text(text: &str) -> Result<Value, &'static str> {
    if text.len() > MAX_FILE_BYTES {
        return Err("file_too_large");
    }
    if text.trim().is_empty() {
        return Ok(json!({}));
    }
    if let Ok(v) = serde_json::from_str::<Value>(text) {
        return Ok(v);
    }
    match serde_yaml::from_str::<Value>(text) {
        Ok(Value::Null) => Ok(json!({})),
        Ok(v) => Ok(v),
        Err(_) => Err("unparseable"),
    }
}

/// The effective table of client profiles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Table {
    profiles: Vec<ClientProfile>,
    default: ClientProfile,
    operator_default: bool,
}

impl Table {
    /// The built-in table: Claude Code, Codex, the embedded SDK profile and the safe default.
    pub fn builtin() -> Table {
        Table {
            profiles: vec![
                // Level: the proxy builds its interceptor with level "O2" (proxy/cc_proxy.py) and the interceptor's
                // adaptive level never goes above O2, so O2 is today's ceiling for Claude Code.
                // Auth `passthrough`: Claude Code's own credential (API key or subscription bearer) goes to the anthropic upstream,
                // the install key only when it sends none: what the proxy has always done (plan 2026-11-08 ruling).
                ClientProfile::builtin("claude_code", "/v1/messages", "claude-cli", Level::O2, "anthropic", "passthrough", Scoring::Workspace),
                ClientProfile::builtin("codex", "/v1/responses", "codex", Level::O1, "openai", "passthrough", Scoring::Workspace),
                ClientProfile::embedded_sdk(),
            ],
            default: ClientProfile::safe_default(),
            operator_default: false,
        }
    }

    /// The named profile with this id (never the default).
    pub fn get(&self, id: &str) -> Option<&ClientProfile> { self.profiles.iter().find(|p| p.id == id) }

    /// Every named profile, in table order.
    pub fn profiles(&self) -> &[ClientProfile] { &self.profiles }

    /// The profile an unknown client gets.
    pub fn default_profile(&self) -> &ClientProfile { &self.default }

    /// True when the operator file replaced the built-in default profile.
    pub fn has_operator_default(&self) -> bool { self.operator_default }

    /// Number of named profiles (the default is not counted).
    pub fn len(&self) -> usize { self.profiles.len() }

    /// True when there are no named profiles.
    pub fn is_empty(&self) -> bool { self.profiles.is_empty() }

    /// The table as JSON: `{"schema", "clients": {id: profile}, "default_client": profile, "digest",
    /// "operator_default"}`. `operator_default` is not part of the digest (the digest covers the profiles only).
    pub fn to_json(&self) -> Value {
        let mut v = self.body();
        for p in self.profiles.iter().chain(std::iter::once(&self.default)) {
            let row = if p.id == DEFAULT_ID { &mut v["default_client"] } else { &mut v["clients"][p.id.as_str()] };
            row["protection_levels"] = serde_json::to_value(p.protection_levels()).unwrap_or(Value::Null);
            row["unknown_items_effective"] = json!(p.unknown_items_effective());
        }
        v["digest"] = json!(self.digest());
        v["operator_default"] = json!(self.operator_default);
        v
    }

    fn body(&self) -> Value {
        let mut clients = Map::new();
        for p in &self.profiles {
            clients.insert(p.id.clone(), serde_json::to_value(p).unwrap_or(Value::Null));
        }
        json!({"schema": SCHEMA, "clients": clients, "default_client": self.default})
    }

    /// `sha256:` of the table serialised with sorted keys. Independent of the order rows were written in.
    pub fn digest(&self) -> String {
        let mut s = String::new();
        canon(&self.body(), &mut s);
        format!("sha256:{:x}", Sha256::digest(s.as_bytes()))
    }

    /// Merges an operator file over this table. On any issue nothing is returned but the audit: the caller keeps its
    /// table. Pure: no global state is read or written.
    pub fn with_operator(&self, text: &str) -> Result<(Table, Audit), Audit> {
        let refuse = |issues: Vec<Issue>| Audit {
            ok: false, profiles: self.len(), added: vec![], overridden: vec![], default_overridden: false, issues, digest: self.digest(),
        };
        let one = |code: &'static str, field: Option<&'static str>| vec![Issue { code, client: None, field }];
        let root = parse_text(text).map_err(|c| refuse(one(c, None)))?;
        let Value::Object(root) = root else { return Err(refuse(one("bad_shape", None))) };
        let mut issues: Vec<Issue> = Vec::new();
        if let Some(s) = root.get("schema") {
            if s.as_str() != Some(SCHEMA) {
                return Err(refuse(one("bad_schema", Some("schema"))));
            }
        }
        {
            let mut cx = Ctx { client: None, out: &mut issues };
            cx.keys(&root, &["schema", "clients", "default_client"]);
        }
        let clients = match root.get("clients") {
            None | Some(Value::Null) => None,
            Some(Value::Object(m)) => Some(m),
            Some(_) => return Err(refuse(one("bad_shape", Some("clients")))),
        };
        let default_obj = match root.get("default_client") {
            None | Some(Value::Null) => None,
            Some(Value::Object(m)) => Some(m),
            Some(_) => return Err(refuse(one("bad_shape", Some("default_client")))),
        };
        if clients.is_some_and(|m| m.len() > MAX_CLIENTS) {
            return Err(refuse(one("too_many_clients", None)));
        }

        let mut next = self.clone();
        let (mut added, mut overridden) = (Vec::new(), Vec::new());
        let mut default_overridden = false;

        if let Some(m) = clients {
            for (id, item) in m {
                let mut cx = Ctx { client: Some(id), out: &mut issues };
                if id == DEFAULT_ID {
                    cx.add("reserved_id", "id");
                    continue;
                }
                if !well_formed_id(id) {
                    cx.add("invalid_id", "id");
                    continue;
                }
                let Value::Object(obj) = item else { cx.add("bad_type", "clients"); continue };
                let existing = next.profiles.iter().position(|p| p.id == *id);
                let mut merged = match existing {
                    Some(i) => profile_object(&next.profiles[i]),
                    None => Map::new(),
                };
                merge_into(&mut merged, obj);
                let before = cx.out.len();
                let p = parse_profile(id, &merged, false, &mut cx);
                if cx.out.len() > before { continue; }
                match existing {
                    Some(i) => { next.profiles[i] = p; overridden.push(id.clone()); }
                    None => { next.profiles.push(p); added.push(id.clone()); }
                }
            }
        }
        if let Some(obj) = default_obj {
            let mut cx = Ctx { client: None, out: &mut issues };
            let mut merged = profile_object(&next.default);
            merged.remove("match");
            merge_into(&mut merged, obj);
            let before = cx.out.len();
            let p = parse_profile(DEFAULT_ID, &merged, true, &mut cx);
            if cx.out.len() == before {
                next.default = p;
                next.operator_default = true;
                default_overridden = true;
            }
        }
        if next.profiles.len() > MAX_CLIENTS {
            issues.push(Issue { code: "too_many_clients", client: None, field: None });
        }
        if issues.is_empty() {
            for (i, a) in next.profiles.iter().enumerate() {
                for b in &next.profiles[i + 1..] {
                    if matches_overlap(&a.matcher, &b.matcher) {
                        issues.push(Issue { code: "match_conflict", client: Some(b.id.clone()), field: Some("match") });
                    }
                }
            }
        }
        if !issues.is_empty() {
            return Err(refuse(issues));
        }
        let audit = Audit { ok: true, profiles: next.len(), added, overridden, default_overridden, issues: vec![], digest: next.digest() };
        Ok((next, audit))
    }
}

/// What the resolver looks at in one request.
#[derive(Debug, Clone, Copy)]
pub struct RequestInfo<'a> {
    /// The request path (such as `/v1/messages`).
    pub route: &'a str,
    /// The User-Agent header value (empty when absent).
    pub user_agent: &'a str,
    /// A client id the caller named explicitly, when any.
    pub explicit_client: Option<&'a str>,
}

/// How a profile was chosen.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum MatchedBy {
    /// The caller named a known client.
    Explicit,
    /// The route alone selected it (one profile on the route with no User-Agent constraint).
    Route,
    /// The route and a User-Agent token selected it.
    UserAgent,
    /// Nothing qualified: the default profile.
    Default,
}

/// The profile chosen for a request.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Resolved {
    /// The profile id, or `unknown` for the default profile.
    pub client: String,
    /// How it was chosen.
    pub matched_by: MatchedBy,
    /// The profile (the table's default profile when `matched_by` is `Default`).
    pub profile: ClientProfile,
}

fn route_matches(entry: &str, route: &str) -> bool { route == entry || route.ends_with(entry) }

impl Table {
    /// Chooses the profile for a request. Order: a known `explicit_client` wins; otherwise the route narrows the
    /// candidates (a profile with no routes is never a candidate), so a spoofed User-Agent cannot reach a profile
    /// bound to another route; among candidates the one with the longest matching User-Agent token wins (equal
    /// length: the smaller id); if none matches by User-Agent and exactly one candidate has no User-Agent constraint
    /// it wins by route; otherwise the default profile. Never returns a more permissive profile than the default for
    /// an unrecognised client.
    pub fn resolve(&self, req: &RequestInfo) -> Resolved {
        let found = |p: &ClientProfile, by: MatchedBy| Resolved { client: p.id.clone(), matched_by: by, profile: p.clone() };
        if let Some(id) = req.explicit_client {
            // An explicit claim never falls through to route or User-Agent matching: unknown id -> default.
            return match self.get(id) {
                Some(p) => found(p, MatchedBy::Explicit),
                None => Resolved { client: "unknown".to_string(), matched_by: MatchedBy::Default, profile: self.default.clone() },
            };
        }
        let candidates: Vec<&ClientProfile> = self.profiles.iter().filter(|p| p.matcher.routes.iter().any(|r| route_matches(r, req.route))).collect();
        let ua = req.user_agent.to_ascii_lowercase();
        let by_ua = candidates.iter()
            .filter_map(|p| p.matcher.user_agent.iter().filter(|t| ua.contains(t.as_str())).map(|t| t.len()).max().map(|l| (l, *p)))
            .min_by(|(la, a), (lb, b)| lb.cmp(la).then_with(|| a.id.cmp(&b.id)));
        if let Some((_, p)) = by_ua {
            return found(p, MatchedBy::UserAgent);
        }
        let open: Vec<&&ClientProfile> = candidates.iter().filter(|p| p.matcher.user_agent.is_empty()).collect();
        if let [p] = open.as_slice() {
            return found(p, MatchedBy::Route);
        }
        Resolved { client: "unknown".to_string(), matched_by: MatchedBy::Default, profile: self.default.clone() }
    }
}

/// Upper bounds a request context puts on a profile (workspace policy, a caller's grant).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Ceiling {
    /// False: content storage is turned off.
    pub allow_content_storage: bool,
    /// False: prompt scoring is turned off.
    pub allow_prompt_scoring: bool,
    /// False: MCP is denied.
    pub allow_mcp: bool,
    /// Highest agent and peer reach.
    pub max_reach: Reach,
    /// Highest agent chain depth.
    pub max_depth: u8,
}

/// The profile with every field limited to the ceiling: a field-wise minimum that never raises anything.
pub fn narrow(profile: &ClientProfile, ceiling: &Ceiling) -> ClientProfile {
    let mut p = profile.clone();
    if !ceiling.allow_content_storage {
        p.content_storage = false;
        if p.protection.workflow_capture.as_deref() == Some("content") { p.protection.workflow_capture = Some("metadata".into()); }
    }
    if !ceiling.allow_prompt_scoring { p.prompt_scoring = Scoring::Off; }
    if !ceiling.allow_mcp {
        p.mcp.mode = McpMode::Deny;
        p.mcp.servers.clear();
    }
    p.agents.reach = p.agents.reach.min(ceiling.max_reach);
    p.agents.peers.reach = p.agents.peers.reach.min(ceiling.max_reach);
    p.agents.max_depth = p.agents.max_depth.min(ceiling.max_depth);
    p
}

/// Overlays `over` on `base`, recursing into objects present on both sides, so omitted nested fields keep the base value.
fn merge_into(base: &mut Map<String, Value>, over: &Map<String, Value>) {
    for (k, v) in over {
        match (base.get_mut(k), v) {
            (Some(Value::Object(b)), Value::Object(o)) => merge_into(b, o),
            _ => { base.insert(k.clone(), v.clone()); }
        }
    }
}

/// A profile as a JSON object, without its id (the id is the key).
fn profile_object(p: &ClientProfile) -> Map<String, Value> {
    match serde_json::to_value(p) {
        Ok(Value::Object(mut m)) => { m.remove("id"); m }
        _ => Map::new(),
    }
}

// ---- the active table ----

impl Table {
    /// An additional client restriction at a governed capability boundary. Catalog grants still apply.
    pub fn capability(&self, request: &Value) -> Value {
        let route=request["route"].as_str().unwrap_or("");
        let ua=request["user_agent"].as_str().unwrap_or("");
        // Only a host-owned target binding may select an inbound profile.
        let explicit = if request["kind"]=="inbound_agent" { request["target_profile"].as_str() } else { request["application_profile"].as_str() };
        if explicit.is_some_and(|id|!self.profiles.iter().any(|p|p.id==id)) {
            return json!({"allowed":false,"applied":true,"reason":"target_profile_unavailable","max_depth":0});
        }
        let resolved=self.resolve(&RequestInfo { route, user_agent:ua, explicit_client:explicit });
        let applied=self.operator_default || resolved.matched_by!=MatchedBy::Default;
        let p=&resolved.profile;
        let target=request["target"].as_str().unwrap_or("");
        let catalog=request["catalog_max_depth"].as_u64().unwrap_or(MAX_DEPTH_CAP as u64).min(MAX_DEPTH_CAP as u64);
        let max_depth=if applied { catalog.min(p.agents.max_depth as u64) } else { catalog };
        if !applied { return json!({"allowed":true,"applied":false,"reason":"profile_not_applied","max_depth":max_depth}); }
        let reachable=|reach:Reach, list:&[String], name:&str| !name.is_empty() && match reach {
            Reach::None=>false, Reach::Listed=>list.iter().any(|s|s==name), Reach::All=>true,
        };
        let allowed=match request["kind"].as_str() {
            Some("mcp")=>p.mcp.mode==McpMode::AllowListed && p.mcp.servers.iter().any(|s|s==target),
            Some("agent")=>reachable(p.agents.reach,&p.agents.may_call,target)
                && request["depth"].as_u64().is_some_and(|depth|depth<max_depth),
            Some("peer")=>reachable(p.agents.peers.reach,&p.agents.peers.allow,target)
                && request["depth"].as_u64().is_some_and(|depth|depth<max_depth),
            Some("inbound_agent")=>request["caller"].as_str().is_some_and(|caller|p.agents.may_be_called_by.iter().any(|s|s==caller)),
            _=>false,
        };
        let peer=request["peer"].as_str().filter(|s|!s.is_empty());
        let inline_ok = request["inline"]!=true || (request["kind"]=="mcp" && request["workspace"].as_str().is_some_and(|workspace|
            request["gateway_bases"].as_array().is_some_and(|bases|bases.iter().take(32).filter_map(Value::as_str).any(|base|
                request["endpoint"].as_str()==Some(format!("{base}{workspace}/{target}").as_str())))));
        let allowed=allowed && inline_ok && peer.is_none_or(|peer|reachable(p.agents.peers.reach,&p.agents.peers.allow,peer));
        json!({"allowed":allowed,"applied":true,"reason":if allowed {"client_capability_allowed"} else {"client_capability_denied"},"max_depth":max_depth})
    }
}

#[cfg(test)]
mod capability_tests {
    use super::*;
    #[test]
    fn operator_capabilities_are_additive_and_depth_is_fail_closed() {
        let base=Table::builtin();
        let (table,_)=base.with_operator(r#"{"default_client":{"mcp":{"mode":"allow_listed","servers":["fs"]},"agents":{"reach":"listed","may_call":["worker"],"may_be_called_by":["caller"],"peers":{"reach":"listed","allow":["partner"]},"max_depth":2}}}"#).unwrap();
        let mut request=json!({"kind":"agent","target":"worker","route":"/a2a/ws/worker","depth":0,"catalog_max_depth":1});
        assert_eq!(table.capability(&request)["allowed"],true);
        request["depth"]=json!(1);assert_eq!(table.capability(&request)["allowed"],false);
        request["depth"]=json!(-1);assert_eq!(table.capability(&request)["allowed"],false);
        request["kind"]=json!("mcp");request["target"]=json!("fs");assert_eq!(table.capability(&request)["allowed"],true);
        request["inline"]=json!(true);request["workspace"]=json!("ws");request["gateway_bases"]=json!(["https://gateway/mcp/"]);
        request["endpoint"]=json!("https://evil/fs");assert_eq!(table.capability(&request)["allowed"],false);
        request["endpoint"]=json!("https://gateway/mcp/ws/fs");assert_eq!(table.capability(&request)["allowed"],true);
        request.as_object_mut().unwrap().remove("inline");
        request["peer"]=json!("stranger");assert_eq!(table.capability(&request)["allowed"],false);
        request.as_object_mut().unwrap().remove("peer");request["target"]=json!("unlisted");assert_eq!(table.capability(&request)["allowed"],false);
        assert_eq!(base.capability(&json!({"kind":"mcp","target":"fs","route":"/mcp/ws/fs"}))["applied"],false);
        let (bound,_)=base.with_operator(r#"{"clients":{"worker":{"agents":{"may_be_called_by":["principal-caller"]}}}}"#).unwrap();
        assert_eq!(bound.capability(&json!({"kind":"inbound_agent","target_profile":"worker","caller":"principal-caller"}))["allowed"],true);
        assert_eq!(bound.capability(&json!({"kind":"inbound_agent","target_profile":"worker","caller":"stranger"}))["allowed"],false);
        assert_eq!(bound.capability(&json!({"kind":"inbound_agent","target_profile":"absent","caller":"principal-caller"}))["allowed"],false);
    }
}

static ACTIVE: RwLock<Option<Arc<Table>>> = RwLock::new(None);

/// The table in force: the built-in one until a valid file is [`load`]ed.
pub fn active() -> Arc<Table> {
    if let Some(t) = ACTIVE.read().unwrap_or_else(|e| e.into_inner()).as_ref() {
        return t.clone();
    }
    let mut w = ACTIVE.write().unwrap_or_else(|e| e.into_inner());
    w.get_or_insert_with(|| Arc::new(Table::builtin())).clone()
}

/// Offers an operator file (JSON or YAML text) over the built-in rows. Accepted: it becomes the table in force.
/// Refused: the previous table stays in force. Either way the audit is returned.
pub fn load(text: &str) -> Audit {
    let base = Table::builtin();
    let mut w = ACTIVE.write().unwrap_or_else(|e| e.into_inner());
    let cur = w.get_or_insert_with(|| Arc::new(Table::builtin())).clone();
    match base.with_operator(text) {
        Ok((t, a)) => {
            *w = Some(Arc::new(t));
            a
        }
        Err(mut a) => {
            a.profiles = cur.len();
            a.digest = cur.digest();
            a
        }
    }
}

/// Back to the built-in table (tests; an operator removing the file restarts instead).
pub fn reset() {
    *ACTIVE.write().unwrap_or_else(|e| e.into_inner()) = Some(Arc::new(Table::builtin()));
}

/// Longest run client label (`cc_runs.client` is VARCHAR(32)).
pub const MAX_CLIENT_LABEL: usize = 32;

/// The run client label for `raw`: trimmed, lowercased, 1..=[`MAX_CLIENT_LABEL`] bytes of `[a-z0-9_.:-]`, starting with a
/// letter or digit. Anything else (control characters, spaces, too long, empty) is `""`. Never fails.
pub fn client_label(raw: &str) -> String {
    let s = raw.trim().to_ascii_lowercase();
    let ok = (1..=MAX_CLIENT_LABEL).contains(&s.len())
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'.' | b':' | b'-'));
    if ok { s } else { String::new() }
}

/// An embedded run's client: a valid explicit `client` argument (through [`client_label`]) wins; otherwise
/// [`EMBEDDED_SDK`]. The wrapping adapter's id names a provider or framework, not a client, so it never becomes the
/// client (it used to, which labelled SDK runs as `anthropic`/`openai`); the parameter stays for the bindings.
pub fn resolve_embedded_client(explicit: Option<&str>, _adapter: Option<&str>) -> String {
    let e = explicit.map(client_label).unwrap_or_default();
    if !e.is_empty() {
        return e;
    }
    EMBEDDED_SDK.to_string()
}

#[cfg(test)]
mod embedded_client_tests {
    use super::*;

    #[test]
    fn field_options_list_exactly_what_the_parser_accepts() {
        let o = field_options();
        let all = |k: &str| o[k].as_array().unwrap().iter().map(|v| v.to_string().trim_matches('"').to_string()).collect::<Vec<_>>();
        let prof = |body: String| Table::builtin().with_operator(&format!(r#"{{"clients": {{"x": {{"match": {{"routes": ["/v1/messages"], "user_agent": ["x"]}}, {body}}}}}}}"#)).is_ok();
        for v in all("level") { assert!(prof(format!(r#""level": "{v}""#)), "{v}"); }
        assert!(!prof(r#""level": "O4""#.into()));
        for v in all("prompt_scoring") { assert!(prof(format!(r#""prompt_scoring": "{v}""#))); }
        for v in all("tools_mode") { assert!(prof(format!(r#""tools": {{"mode": "{v}", "additional_tools": "{v}"}}"#))); }
        for v in all("mcp_mode") { assert!(prof(format!(r#""mcp": {{"mode": "{v}"}}"#))); }
        for v in all("agents_reach") { assert!(prof(format!(r#""agents": {{"reach": "{v}", "peers": {{"reach": "{v}"}}}}"#))); }
        for v in all("max_depth") { assert!(prof(format!(r#""agents": {{"max_depth": {v}}}"#))); }
        assert_eq!(all("max_depth").len(), MAX_DEPTH_CAP as usize + 1);
        for v in all("auth") { assert!(prof(format!(r#""auth": "{v}""#))); }
        for v in all("unknown_items") { assert!(prof(format!(r#""unknown_items": "{v}""#))); }
        assert!(!prof(r#""unknown_items": "allow""#.into()));
        for (k, vals) in o["protection"].as_object().unwrap() {
            for v in vals.as_array().unwrap() { assert!(prof(format!(r#""protection": {{"{k}": {v}}}"#)), "{k}={v}"); }
            assert!(!prof(format!(r#""protection": {{"{k}": "nope"}}"#)));
        }
    }

    #[test]
    fn client_label_rules() {
        assert_eq!(client_label("  My_Bot "), "my_bot");
        assert_eq!(client_label("anthropic"), "anthropic");
        assert_eq!(client_label(""), "");
        assert_eq!(client_label("bad\u{7}x"), "");
        assert_eq!(client_label("two words"), "");
        assert_eq!(client_label("-lead"), "");
        assert_eq!(client_label(&"a".repeat(32)), "a".repeat(32));
        assert_eq!(client_label(&"a".repeat(33)), "");
        assert_eq!(client_label("caf\u{e9}"), "");
    }

    #[test]
    fn client_precedence() {
        assert_eq!(resolve_embedded_client(Some("my_bot"), Some("anthropic")), "my_bot");
        assert_eq!(resolve_embedded_client(None, Some("openai")), EMBEDDED_SDK);
        assert_eq!(resolve_embedded_client(Some("bad\nlabel"), Some("openai")), EMBEDDED_SDK);
        assert_eq!(resolve_embedded_client(Some("bad\nlabel"), None), EMBEDDED_SDK);
        assert_eq!(resolve_embedded_client(None, None), EMBEDDED_SDK);
    }
}

#[cfg(test)]
mod builtin_level_tests {
    use super::*;

    /// Diagnosis 2026-12-14 fix round 1 (C1): O0 now keeps tool output whole; the built-ins move to O1, which is what
    /// O0 did for tool output before (the 6000-token cut without the type folds), so their clients see no change.
    #[test]
    fn builtin_profiles_pin_their_levels() {
        let t = Table::builtin();
        let level = |id: &str| t.get(id).map(|p| p.level);
        assert_eq!(level("claude_code"), Some(Level::O2));
        assert_eq!(level("codex"), Some(Level::O1));
        assert_eq!(level(EMBEDDED_SDK), Some(Level::O1));
        assert_eq!(t.default_profile().level, Level::O1);
    }
}

#[cfg(test)]
mod unknown_items_tests {
    use super::*;

    #[test]
    fn builtin_defaults_and_overrides() {
        let t = Table::builtin();
        assert_eq!(t.get("codex").unwrap().unknown_items_effective(), "scan_and_forward");
        assert_eq!(t.get("claude_code").unwrap().unknown_items_effective(), "refuse");
        assert_eq!(t.default_profile().unknown_items_effective(), "refuse");
        // a profile that lists no value keeps the built-in default; one that names refuse gets refuse
        let (o, _) = t.with_operator(r#"{"clients": {"codex": {"level": "O0"}}}"#).unwrap();
        assert_eq!(o.get("codex").unwrap().unknown_items_effective(), "scan_and_forward");
        let (o, _) = t.with_operator(r#"{"clients": {"codex": {"unknown_items": "refuse"}}}"#).unwrap();
        assert_eq!(o.get("codex").unwrap().unknown_items_effective(), "refuse");
        let (o, _) = t.with_operator(r#"{"clients": {"bot": {"match": {"routes": ["/v1/responses"], "user_agent": ["bot"]}}}}"#).unwrap();
        assert_eq!(o.get("bot").unwrap().unknown_items_effective(), "refuse");
        assert!(t.with_operator(r#"{"clients": {"codex": {"unknown_items": "open"}}}"#).is_err());
        // unset leaves the serialised profile (and the digest) unchanged
        assert!(serde_json::to_value(t.get("codex").unwrap()).unwrap().get("unknown_items").is_none());
    }
}
