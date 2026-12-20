//! The policy bundle (plan EM6–EM9): compiled on the control plane for one principal or delegation chain in one
//! workspace ([`compile`]), signed there with `cc-identity` contract 4, verified and parsed on the embedded host
//! ([`open`], [`parse`]), and decided from ([`BundleDecider`]).
//!
//! **Tenant isolation by construction.** [`compile`] reads the install's facts (the catalog snapshot parts, rule rows,
//! budget rows, settings rows; other workspaces' rows included, as the control plane holds them), but writes only:
//!
//! - the chain's own verdicts for every registered tool name and MCP server, keyed by [`tool_digest`] (a SHA-256
//!   salted with the workspace id, so no tool name, and no other workspace's name, appears in a bundle); a verdict's
//!   `asset_id` is kept only when the registration lives in a catalog bound to this workspace;
//! - the projects of this workspace the chain's origin may enter (ids and status only), and its personal project;
//! - the Guard rules of the install, the org and this workspace (merged by id, later level wins), as rule-set text;
//! - this workspace's budget facts and settings, and the install's proxy URLs.
//!
//! Grants, memberships, names and ids of other principals, workspaces and orgs are never written. Before anything is
//! compiled every link of the chain must be a member of an active workspace (`workspace_not_permitted`, 403) and the
//! workspace must allow embedded runtimes (`embedded_not_permitted`, 403). The signed payload (canonical, as
//! `cc-identity` writes it) is at most [`MAX_BUNDLE_BYTES`] (`bundle_too_large`, 413).
//!
//! **Payload** (`v` is this crate's bundle contract, [`BUNDLE_CONTRACT`]; `kid` and `kind` are the signed token header,
//! never payload keys):
//!
//! ```text
//! {v, iss, aud, sub, chain: [ids], org, workspace, credential_id, policy_version, auth_epoch, iat, ttl_s,
//!  body: {role, projects: {personal, enter: [{id, status}]},
//!         tools: {in_force, policy, exact: {digest: V}, servers: {digest: V}, whole: {digest: V}},
//!         guard: {rules: <rule-set JSON text>, fail}, moderation: {fail}, vault: {enabled, types},
//!         provider: {redact_pii, on_secrets}, budget: {has_budget, enforce?, warn_pct?},
//!         compression_level, context_budgets?, responses?, proxy_urls, decision_summary_stored}}
//! V = {allowed?, reason, asset_id?, chain_failed?, unregistered?}   (absent: false / null)
//! context_budgets = {v: 1, tool?: {"*" | name: n | null}, code?, document?, table?}   (CT25; n in 200..=200000)
//! responses = {v: 1, server_history?: "allow" | "refuse", store?: "allow" | "no_store"}   (C3 R4 RA12 / RA15)
//! use_list = {v: 1, application, mode: "observe" | "enforce", version, grants_version, config_version,
//!             facts_unavailable, granted: [digest], agents: {agent_id: [digest]}}   (body key, optional)
//! ```
//!
//! `use_list` is the application's use list ([`cc_catalog::use_list`]) when the credential is an application's: the
//! counted grant ids (`tool:<name>`, `mcp_server:<name>`, `skill:<name>`) as [`tool_digest`]s, and per narrowed agent
//! its effective (already intersected) set. The host decides it with the same rule as the proxy
//! ([`cc_catalog::use_list::decide_facts`]) after the tool verdicts, for the agent the SDK names. In `enforce` the
//! tool gate is in force even without a registry.
//!
//! `exact` holds the verdict of each registered exact tool name, `servers` the verdict of each registered MCP
//! server's tools (a server shadowed by a shorter registered one governs nothing and is left out), and `whole` the
//! verdict of an MCP server attached whole for every server name whose answer is not implied by the other two maps
//! (see [`BundleDecider`]). Rule text is carried as a string because rules hold decimal numbers and the canonical
//! form allows integers only.
use cc_catalog::tool_gate::{SnapshotDecider, ToolDecider, ToolVerdict};
use cc_catalog::use_list::{self, GrantLookup, UseFacts, UseKind, UseList, UseMode};
use cc_catalog::{
    prj_enter, server_name_valid, tool_key_valid, validate_chain, InstallMode, Principal2, Project,
    ProjectKind, Snapshot, ToolKind, ToolReg, Unregistered, WsStatus,
};
use cc_identity::runtime_sign::{self, Expect, Kind, VerifyKey};
use cc_rules::budget::{usd_to_micros, Enforce};
use crate::ingest::is_principal;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Arc;

/// The bundle payload's contract version (`v`).
pub const BUNDLE_CONTRACT: u64 = 1;
/// The largest canonical payload: `cc-identity`'s signing limit, 512 KiB.
pub const MAX_BUNDLE_BYTES: usize = runtime_sign::MAX_PAYLOAD_BYTES;
/// A workspace's bundle lifetime when its settings name none.
pub const DEFAULT_TTL_S: u64 = 120;
/// The shortest bundle lifetime a workspace may set.
pub const MIN_TTL_S: u64 = 30;
/// The longest lifetime of a bundle compiled under a delegation ticket (C3 R4 AG8, AG34): the runtime fetches it
/// again under the ticket this often, and every fetch admits the ticket again, so a ticket that has ended (its task,
/// or any task of its lineage) stops reaching an embedded agent within this bound, as it stops reaching the proxy.
pub const DELEGATED_TTL_S: u64 = 5;
/// The longest bundle lifetime (and the host's clamp).
pub const MAX_TTL_S: u64 = runtime_sign::MAX_TTL_SECONDS;
/// The highest compression level (O3).
pub const MAX_COMPRESSION_LEVEL: u8 = 3;
/// The most proxy URLs an install lists.
pub const MAX_PROXY_URLS: usize = 16;
/// The longest workspace display name, in bytes.
pub const MAX_NAME_BYTES: usize = 512;
/// The longest proxy URL, in bytes.
pub const MAX_URL_BYTES: usize = 512;
/// The most vault types a workspace names.
pub const MAX_VAULT_TYPES: usize = 32;
/// The version of the `context_budgets` field (the bundle contract is unchanged: the field is optional).
pub const CONTEXT_BUDGETS_VERSION: u64 = 1;
/// The version of the `responses` policy field (optional like `context_budgets`; absent: both switches allow).
pub const RESPONSES_POLICY_VERSION: u64 = 1;
/// The version of the `use_list` field (optional; absent: the credential is not an application's).
pub const USE_LIST_VERSION: u64 = 1;
/// The most tool names a workspace's context budgets name.
pub const MAX_BUDGET_TOOLS: usize = 100;
/// The longest tool name in the context budgets, in characters.
pub const MAX_BUDGET_TOOL_CHARS: usize = 128;
/// Hex digits of a [`tool_digest`].
pub const DIGEST_HEX: usize = 32;
/// The longest id (org, workspace, principal, credential, project), in bytes.
const MAX_ID_BYTES: usize = 128;

/// A refusal of [`compile`] (the control plane answers it with this HTTP status) or an error.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Refusal {
    /// A link of the chain is not a member of the workspace, or the workspace is unknown or archived (403).
    WorkspaceNotPermitted,
    /// The workspace's runtime placement is `proxy_only` (403).
    EmbeddedNotPermitted,
    /// The canonical payload is over the cap (413).
    BundleTooLarge,
    /// The chain is empty, too long or holds a group.
    InvalidChain,
    /// The facts do not build (catalog, rules, budgets or settings out of shape): the control plane's own data is
    /// wrong, so nothing is issued.
    InvalidFacts,
    /// The issue fields are out of shape.
    InvalidRequest,
}

impl Refusal {
    /// The code.
    pub fn code(self) -> &'static str {
        match self {
            Refusal::WorkspaceNotPermitted => "workspace_not_permitted",
            Refusal::EmbeddedNotPermitted => "embedded_not_permitted",
            Refusal::BundleTooLarge => "bundle_too_large",
            Refusal::InvalidChain => "invalid_chain",
            Refusal::InvalidFacts => "invalid_facts",
            Refusal::InvalidRequest => "invalid_request",
        }
    }

    /// The HTTP status of a refusal the client sees; `None` for an error (the control plane answers 500 / 400).
    pub fn status(self) -> Option<u16> {
        match self {
            Refusal::WorkspaceNotPermitted | Refusal::EmbeddedNotPermitted => Some(403),
            Refusal::BundleTooLarge => Some(413),
            _ => None,
        }
    }
}

/// The signed-envelope facts the control plane issues the bundle with.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Issue {
    /// The install id.
    pub iss: String,
    /// The credential ids the bundle is for (the runtime's, plus the person's token under `acting_as`).
    pub aud: Vec<String>,
    /// The runtime's credential id (one of `aud`).
    pub credential_id: String,
    /// The server's now, unix s.
    pub iat: i64,
    /// The workspace's policy version.
    pub policy_version: u64,
    /// The install's auth epoch.
    pub auth_epoch: u64,
    /// Under a delegation ticket: the ticket's expiry (unix s). The bundle then lives at most [`DELEGATED_TTL_S`] and
    /// never past it; a ticket already expired at `iat` is `invalid_request` (nothing is issued).
    #[serde(default)]
    pub not_after: Option<i64>,
}

/// The catalog snapshot parts, exactly as `cc-catalog`'s `Snapshot::from_parts_v5` takes them.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogFacts {
    /// The hierarchy nodes (a JSON array).
    pub nodes: Box<RawValue>,
    /// `{"workspaces": [...], "bindings": [...]}`.
    pub workspaces: Box<RawValue>,
    /// `{"registry": [ToolReg], "unregistered": "allow" | "withhold"}`.
    #[serde(default)]
    pub tools: Option<Box<RawValue>>,
    /// `{"projects": [Project]}`.
    #[serde(default)]
    pub projects: Option<Box<RawValue>>,
    /// `{"assets": [{id, namespace}]}`.
    #[serde(default)]
    pub assets: Option<Box<RawValue>>,
}

/// Where a Guard rule row is set.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Level {
    /// The whole install (built-ins, `cc.config.json`, rows without a scope).
    Install,
    /// One org (`scope` is its id).
    Org,
    /// One workspace (`scope` is its id).
    Workspace,
}

/// One Guard rule row.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RuleRow {
    /// Its level.
    pub level: Level,
    /// The org or workspace id (none for the install).
    #[serde(default)]
    pub scope: Option<String>,
    /// The rule (a `cc-rules` rule object with an `id`).
    pub rule: Value,
}

/// One budget row (as `cc-rules` budget books take it).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BudgetRow {
    /// The workspace id.
    pub workspace: String,
    /// The limit in dollars (`"500.00"`).
    pub limit_usd: String,
    /// The warning threshold (% of the limit).
    #[serde(default = "default_warn_pct")]
    pub warn_pct: i64,
    /// What reaching the limit does.
    #[serde(default)]
    pub enforce: Enforce,
}

fn default_warn_pct() -> i64 {
    i64::from(cc_rules::budget::DEFAULT_WARN_PCT)
}

/// Open or closed failure.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Fail {
    /// Forward when the step fails (the proxy's default).
    #[default]
    Open,
    /// Refuse when the step fails.
    Closed,
}

/// Where a workspace's calls may be governed (EM3).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Placement {
    /// Through the proxy only (the default): no bundle is issued.
    #[default]
    ProxyOnly,
    /// Through the proxy or an embedded runtime.
    ProxyOrEmbedded,
}

/// What the provider policy does on a secret (the proxy's guardrail action, in requests and in replies).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OnSecrets {
    /// Not expressible beyond the proxy: compiles (and runs) as `Warn`.
    Pass,
    /// Let it through and flag it (the proxy's relaxed policy for Claude Code).
    Warn,
    /// Not something the proxy does to a secret: compiles (and runs) as `Block`.
    Redact,
    /// Replace the text holding it with the guardrail's block marker, in requests and replies (the proxy's default:
    /// its interceptor is built with `on_secrets="block"` and `_check_response_text` blocks secrets in replies).
    #[default]
    Block,
}

impl OnSecrets {
    /// The action the proxy can take for this setting: `pass` -> `warn`, `redact` -> `block`.
    pub fn capped(self) -> OnSecrets {
        match self {
            OnSecrets::Pass | OnSecrets::Warn => OnSecrets::Warn,
            OnSecrets::Redact | OnSecrets::Block => OnSecrets::Block,
        }
    }
}

/// The PII vault of a workspace.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Vault {
    /// Whether requests are tokenised.
    #[serde(default = "yes")]
    pub enabled: bool,
    /// The PII types tokenised (`[a-z0-9_]`, 1..=32 bytes each).
    #[serde(default)]
    pub types: Vec<String>,
}

fn yes() -> bool {
    true
}

impl Default for Vault {
    fn default() -> Self {
        Vault { enabled: true, types: Vec::new() }
    }
}

/// The install-wide settings a bundle carries.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstallSettings {
    /// The install's proxy base URLs (a wrapped client pointing at one is refused `embedded_behind_proxy`).
    #[serde(default)]
    pub proxy_urls: Vec<String>,
}

/// One workspace's settings row.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WorkspaceSettings {
    /// The workspace id.
    pub workspace: String,
    /// Runtime placement.
    #[serde(default)]
    pub placement: Placement,
    /// Bundle lifetime, 30..=300 s.
    #[serde(default = "default_ttl")]
    pub ttl_s: u64,
    /// Compression level 0..=3.
    #[serde(default)]
    pub compression_level: u8,
    /// Guard rule failure mode.
    #[serde(default)]
    pub guard_fail: Fail,
    /// Moderation failure mode.
    #[serde(default)]
    pub moderation_fail: Fail,
    /// The PII vault.
    #[serde(default)]
    pub vault: Vault,
    /// Redact PII before the provider. Absent: the proxy's effective policy, which redacts unless the vault is on
    /// (its interceptor is built with `redact_pii = not VAULT_ENABLED`); `false` is an explicit relaxation.
    #[serde(default)]
    pub redact_pii: Option<bool>,
    /// What a secret does, in requests and replies. Absent: `block`, the proxy's effective policy.
    #[serde(default)]
    pub on_secrets: Option<OnSecrets>,
    /// Whether decision summaries are stored.
    #[serde(default)]
    pub decision_summary_stored: bool,
    /// The workspace's display name (the budget refusal names it as the proxy does); absent: the host shows the id.
    #[serde(default)]
    pub name: Option<String>,
    /// The workspace's context budgets (CT25), `{v: 1, tool?, code?, document?, table?}`; absent: the defaults.
    #[serde(default)]
    pub context_budgets: Option<Value>,
    /// The workspace's Responses API policy (RA12, RA15), `{v: 1, server_history?, store?}`; absent: both allow.
    #[serde(default)]
    pub responses: Option<Value>,
    /// The workspace's content policy (embedded content capture), `{v: 1, store, mode}`; absent: off.
    #[serde(default)]
    pub content: Option<Value>,
}

/// What the content of a call may become (the privacy mode, `cc_safety::privacy`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ContentMode {
    /// Redacted text.
    #[default]
    Standard,
    /// Redacted text, encrypted by the control plane after upload.
    Encrypted,
    /// No text at all.
    Sealed,
}

/// Whether, and in which mode, a host may upload the content of its calls. Off unless the signed bundle says on.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize)]
pub struct ContentPolicy {
    /// Content storage is on for this workspace (every layer allows it).
    pub store: bool,
    /// The privacy mode.
    pub mode: ContentMode,
}

impl ContentPolicy {
    /// May a host upload text under this policy: storage on and not Sealed.
    pub fn uploads(&self) -> bool {
        self.store && self.mode != ContentMode::Sealed
    }
}

/// The `content` field strictly: `{v: 1, store: bool, mode: "standard" | "encrypted" | "sealed"}`, no other key.
pub fn parse_content_policy(v: &Value) -> Option<ContentPolicy> {
    let o = v.as_object()?;
    if o.len() != 3 || o.get("v").and_then(Value::as_u64) != Some(1) {
        return None;
    }
    let mode = match o.get("mode")?.as_str()? {
        "standard" => ContentMode::Standard,
        "encrypted" => ContentMode::Encrypted,
        "sealed" => ContentMode::Sealed,
        _ => return None,
    };
    Some(ContentPolicy { store: o.get("store")?.as_bool()?, mode })
}

/// The `responses` policy of a bundle field, strictly: `{v: 1, server_history?: "allow" | "refuse", store?: "allow" |
/// "no_store"}` and no other key. Answers the policy without `v` (what `cc_shape::responses::Policy::from_value`
/// reads), or `None` for anything else: a bundle holding such a field is refused, never run on allow.
pub fn parse_responses_policy(v: &Value) -> Option<Value> {
    let o = v.as_object()?;
    if o.get("v").and_then(Value::as_u64) != Some(RESPONSES_POLICY_VERSION) {
        return None;
    }
    let mut out = o.clone();
    out.remove("v");
    let out = Value::Object(out);
    cc_shape::responses::Policy::from_value(&out)?;
    Some(out)
}

/// The context budgets of a bundle field, strictly: `{v: 1, tool?: {"*" | name: n | null}, code?, document?, table?}`
/// with `n` a whole number in `MIN_TOKENS..=MAX_TOKENS` and no other key. Answers the budgets without `v` (the shape
/// `cc_compiler::budget::Budgets::from_value` reads), or `None` for anything else: a bundle holding such a field is
/// refused, never run on the defaults.
pub fn parse_context_budgets(v: &Value) -> Option<Value> {
    use cc_compiler::budget::{MAX_TOKENS, MIN_TOKENS};
    let o = v.as_object()?;
    if o.get("v").and_then(Value::as_u64) != Some(CONTEXT_BUDGETS_VERSION) {
        return None;
    }
    let limit = |x: &Value| -> Option<Value> {
        match x {
            Value::Null => Some(Value::Null),
            Value::Number(n) => n
                .as_u64()
                .filter(|n| (u64::from(MIN_TOKENS)..=u64::from(MAX_TOKENS)).contains(n))
                .map(|n| json!(n)),
            _ => None,
        }
    };
    let mut out = Map::new();
    for (k, x) in o {
        match k.as_str() {
            "v" => {}
            "code" | "document" | "table" => {
                out.insert(k.clone(), limit(x)?);
            }
            "tool" => {
                let tools = x.as_object().filter(|t| t.len() <= MAX_BUDGET_TOOLS)?;
                let mut m = Map::new();
                for (name, n) in tools {
                    let n_chars = name.chars().count();
                    if n_chars == 0 || n_chars > MAX_BUDGET_TOOL_CHARS || name.chars().any(char::is_control) {
                        return None;
                    }
                    m.insert(name.clone(), limit(n)?);
                }
                out.insert(k.clone(), Value::Object(m));
            }
            _ => return None,
        }
    }
    Some(Value::Object(out))
}

/// Whether `s` may be a workspace display name in a bundle: 1..=[`MAX_NAME_BYTES`] bytes, no control character.
pub fn valid_name(s: &str) -> bool {
    (1..=MAX_NAME_BYTES).contains(&s.len()) && !s.chars().any(char::is_control)
}

impl WorkspaceSettings {
    /// The effective PII redaction (see `redact_pii`), capped at what the proxy reaches: never while the vault
    /// tokenizes (the proxy never runs both; redaction would destroy the tokens).
    pub fn effective_redact_pii(&self) -> bool {
        !self.vault.enabled && self.redact_pii.unwrap_or(true)
    }

    /// The effective secret action (see `on_secrets`), capped at what the proxy reaches: its relaxation stops at
    /// `warn` (a workspace `pass` is not expressible), and it never redacts a secret (`redact` blocks).
    pub fn effective_on_secrets(&self) -> OnSecrets {
        self.on_secrets.unwrap_or(OnSecrets::Block).capped()
    }
}

fn default_ttl() -> u64 {
    DEFAULT_TTL_S
}

/// Settings rows.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    /// Install-wide.
    #[serde(default)]
    pub install: InstallSettings,
    /// Per workspace (rows of other workspaces are ignored).
    #[serde(default)]
    pub workspaces: Vec<WorkspaceSettings>,
}

/// Every fact the compiler may read.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WorkspaceFacts {
    /// The catalog snapshot parts (the chain's grants are in the chain's principals).
    pub catalog: CatalogFacts,
    /// Guard rule rows by level.
    #[serde(default)]
    pub rules: Vec<RuleRow>,
    /// Budget rows.
    #[serde(default)]
    pub budgets: Vec<BudgetRow>,
    /// Settings rows.
    #[serde(default)]
    pub settings: Settings,
}

/// The input of [`compile`].
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CompileInput {
    /// The workspace the credential resolved to.
    pub workspace: String,
    /// The workspace's org.
    pub org: String,
    /// The chain the credentials proved, origin first (each link with its groups, grants and memberships).
    pub chain: Vec<Principal2>,
    /// The envelope facts.
    pub issue: Issue,
    /// The facts.
    pub workspace_facts: WorkspaceFacts,
    /// A lower cap than [`MAX_BUNDLE_BYTES`] (tests and small installs); never higher.
    #[serde(default)]
    pub max_bundle_bytes: Option<usize>,
    /// The application's use list when the credential is an application's (its workspace and org must be this
    /// bundle's: `invalid_facts` otherwise).
    #[serde(default)]
    pub use_list: Option<UseList>,
    /// The application's configuration generation (heartbeats compare it to report drift); with `use_list`.
    #[serde(default)]
    pub config_version: Option<u64>,
}

/// The salted digest a tool name or MCP server name is keyed by in a bundle: the first [`DIGEST_HEX`] lowercase hex
/// digits of SHA-256 over `"cc-embed/tool/v1" 0x00 workspace 0x00 name`.
pub fn tool_digest(workspace: &str, name: &str) -> String {
    let mut h = Sha256::new();
    h.update(b"cc-embed/tool/v1\0");
    h.update(workspace.as_bytes());
    h.update(b"\0");
    h.update(name.as_bytes());
    let d = h.finalize();
    let mut out = String::with_capacity(DIGEST_HEX);
    for b in d.iter().take(DIGEST_HEX / 2) {
        out.push(char::from(b"0123456789abcdef"[usize::from(b >> 4)]));
        out.push(char::from(b"0123456789abcdef"[usize::from(b & 15)]));
    }
    out
}

/// Every way to read `key` as `mcp__<server>__<tool>`, shortest server first (as `cc-catalog` reads it).
fn server_candidates(key: &str) -> impl Iterator<Item = &str> {
    let rest = key.strip_prefix("mcp__").unwrap_or("");
    (1..rest.len()).filter_map(move |i| {
        if !rest.as_bytes()[i..].starts_with(b"__") {
            return None;
        }
        let (server, tool) = (rest.get(..i)?, rest.get(i + 2..)?);
        (!tool.is_empty()).then_some(server)
    })
}

fn is_id(s: &str) -> bool {
    (1..=MAX_ID_BYTES).contains(&s.len())
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

fn valid_url(u: &str) -> bool {
    u.len() <= MAX_URL_BYTES
        && (u.starts_with("https://") || u.starts_with("http://"))
        && !u.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn valid_vault_type(t: &str) -> bool {
    (1..=32).contains(&t.len()) && t.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

#[derive(Deserialize)]
struct ToolsMirror {
    #[serde(default)]
    registry: Vec<ToolReg>,
}

#[derive(Deserialize)]
struct ProjectsMirror {
    #[serde(default)]
    projects: Vec<Project>,
}

/// A verdict as a bundle writes it.
fn verdict_value(v: &ToolVerdict, keep_asset: &dyn Fn(&str) -> bool) -> Value {
    let mut m = Map::new();
    if v.allowed {
        m.insert("allowed".into(), Value::Bool(true));
    }
    m.insert("reason".into(), Value::String(v.reason.into()));
    if let Some(a) = v.asset_id.as_deref().filter(|a| keep_asset(a)) {
        m.insert("asset_id".into(), Value::String(a.into()));
    }
    if let Some(i) = v.chain_failed {
        m.insert("chain_failed".into(), json!(i));
    }
    if v.unregistered {
        m.insert("unregistered".into(), Value::Bool(true));
    }
    Value::Object(m)
}

/// The tool part of the body.
fn compile_tools(snap: &Snapshot, raw: Option<&RawValue>, ws: &str, chain: &[Principal2]) -> Result<Value, Refusal> {
    let regs = match raw {
        None => Vec::new(),
        Some(r) => serde_json::from_str::<ToolsMirror>(r.get()).map_err(|_| Refusal::InvalidFacts)?.registry,
    };
    let reg = snap.tools();
    let decider = SnapshotDecider::new(snap, ws, chain.to_vec());
    // an asset's id is kept only when it lives in a catalog bound to this workspace
    let home: HashMap<&str, &str> = regs.iter().map(|r| (r.asset_id.as_str(), r.namespace.as_str())).collect();
    let keep = |asset: &str| {
        home.get(asset)
            .and_then(|ns| snap.hierarchy().parent(ns))
            .is_some_and(|cat| snap.workspaces().binding(ws, cat).is_some())
    };
    let exact_names: BTreeSet<&str> =
        regs.iter().filter(|r| r.kind == ToolKind::Tool && tool_key_valid(&r.name)).map(|r| r.name.as_str()).collect();
    let server_names: BTreeSet<&str> = regs
        .iter()
        .filter(|r| r.kind == ToolKind::McpServer && server_name_valid(&r.name))
        .map(|r| r.name.as_str())
        .collect();
    let mut exact = BTreeMap::new();
    for name in &exact_names {
        exact.insert(tool_digest(ws, name), verdict_value(&decider.decide(name), &keep));
    }
    let mut servers = BTreeMap::new();
    for server in &server_names {
        // a key this server governs: no exact registration, no shorter registered server among its splits
        let probe = (0..=exact_names.len()).map(|i| {
            if i == 0 { format!("mcp__{server}__x") } else { format!("mcp__{server}__x{i}") }
        });
        let key = probe.into_iter().find(|k| {
            reg.governing(k).first().is_some_and(|g| g.kind == ToolKind::McpServer && g.name == *server)
        });
        if let Some(k) = key {
            servers.insert(tool_digest(ws, server), verdict_value(&decider.decide(&k), &keep));
        }
    }
    // whole-server answers not implied by `servers` and the policy (see BundleDecider::decide_server)
    let mut whole_names: BTreeSet<&str> = BTreeSet::new();
    for n in &server_names {
        whole_names.insert(n);
        if let Some(s) = n.strip_suffix('_') {
            whole_names.insert(s);
        }
        for i in 1..n.len() {
            if n.as_bytes()[i..].starts_with(b"__") {
                if let Some(s) = n.get(..i) {
                    whole_names.insert(s);
                }
            }
        }
    }
    for k in &exact_names {
        whole_names.extend(server_candidates(k));
    }
    let mut whole = BTreeMap::new();
    for s in whole_names.into_iter().filter(|s| server_name_valid(s)) {
        whole.insert(tool_digest(ws, s), verdict_value(&decider.decide_server(s), &keep));
    }
    let policy = reg.policy();
    Ok(json!({
        "in_force": !reg.is_empty() || policy == Unregistered::Withhold,
        "policy": policy,
        "exact": exact,
        "servers": servers,
        "whole": whole,
    }))
}

/// The project part of the body: the projects of this workspace the chain's origin may enter (prj_enter within the
/// workspace, as the proxy decides it), and its personal project there.
fn compile_use_list(l: &UseList, ws: &str, org: &str, config_version: u64) -> Result<Value, Refusal> {
    if l.validate().is_err() || l.workspace != ws || l.org != org {
        return Err(Refusal::InvalidFacts);
    }
    let digests = |ids: &BTreeSet<String>| ids.iter().map(|id| tool_digest(ws, id)).collect::<BTreeSet<_>>();
    let (app, _) = l.effective(None);
    let mut agents = BTreeMap::new();
    for a in l.agents.keys() {
        agents.insert(a.clone(), digests(&l.effective(Some(a)).0));
    }
    Ok(json!({"v": USE_LIST_VERSION, "application": l.application,
              "mode": if l.mode == UseMode::Enforce { "enforce" } else { "observe" },
              "version": l.version, "grants_version": l.grants_version, "config_version": config_version,
              "facts_unavailable": l.facts_unavailable, "require_agent": l.require_agent,
              "granted": digests(&app), "agents": agents}))
}

fn compile_projects(snap: &Snapshot, raw: Option<&RawValue>, ws: &str, origin: &Principal2) -> Result<Value, Refusal> {
    let list = match raw {
        None => Vec::new(),
        Some(r) => serde_json::from_str::<ProjectsMirror>(r.get()).map_err(|_| Refusal::InvalidFacts)?.projects,
    };
    let one = std::slice::from_ref(origin);
    let mut enter = BTreeMap::new();
    let mut personal = None;
    for p in list.iter().filter(|p| p.workspace == ws) {
        let d = prj_enter(InstallMode::Shared, snap.workspaces(), snap.projects(), &p.id, Some(ws), one);
        let status = match (d.allowed, d.reason) {
            (true, _) => "active",
            (false, "project_archived") => "archived",
            _ => continue,
        };
        if p.kind == ProjectKind::Personal && p.owner.as_deref() == Some(origin.sub.as_str()) {
            personal = Some(p.id.clone());
        }
        enter.insert(p.id.clone(), status);
    }
    let enter: Vec<Value> = enter.into_iter().map(|(id, status)| json!({"id": id, "status": status})).collect();
    Ok(json!({"personal": personal, "enter": enter}))
}

/// The Guard rules of the install, the org and the workspace, merged by id (a later level replaces an earlier rule in
/// its place), as rule-set text that `cc-rules` loads.
/// `v` with every string and key in Unicode NFC (the signer refuses any other: one rule written with decomposed text
/// must not stop every bundle of the install from being signed).
fn nfc(v: &Value) -> Value {
    use unicode_normalization_alignments::UnicodeNormalization;
    let s = |t: &str| -> String {
        if unicode_normalization_alignments::is_nfc(t) {
            t.to_string()
        } else {
            t.nfc().map(|(c, _)| c).collect()
        }
    };
    match v {
        Value::String(t) => Value::String(s(t)),
        Value::Array(a) => Value::Array(a.iter().map(nfc).collect()),
        Value::Object(o) => Value::Object(o.iter().map(|(k, x)| (s(k), nfc(x))).collect()),
        other => other.clone(),
    }
}

fn compile_rules(rows: &[RuleRow], org: &str, ws: &str) -> Result<String, Refusal> {
    let mut mine: Vec<&RuleRow> = rows
        .iter()
        .filter(|r| match r.level {
            Level::Install => r.scope.is_none(),
            Level::Org => r.scope.as_deref() == Some(org),
            Level::Workspace => r.scope.as_deref() == Some(ws),
        })
        .collect();
    mine.sort_by_key(|r| r.level); // stable: input order within a level
    let mut merged: Vec<Value> = Vec::new();
    let mut at: HashMap<String, usize> = HashMap::new();
    for r in mine {
        let rule = nfc(&r.rule);
        let id = rule.get("id").and_then(Value::as_str).ok_or(Refusal::InvalidFacts)?.to_string();
        match at.get(&id) {
            Some(&i) => merged[i] = rule,
            None => {
                at.insert(id, merged.len());
                merged.push(rule);
            }
        }
    }
    let text = serde_json::to_string(&merged).map_err(|_| Refusal::InvalidFacts)?;
    if !cc_rules::api::validate(&text).ok {
        return Err(Refusal::InvalidFacts);
    }
    Ok(text)
}

fn compile_budget(rows: &[BudgetRow], ws: &str) -> Result<Value, Refusal> {
    let mut mine = rows.iter().filter(|b| b.workspace == ws);
    let Some(b) = mine.next() else {
        return Ok(json!({"has_budget": false}));
    };
    if mine.next().is_some() || usd_to_micros(&b.limit_usd).is_err() || !(1..=100).contains(&b.warn_pct) {
        return Err(Refusal::InvalidFacts);
    }
    Ok(json!({"has_budget": true, "enforce": b.enforce, "warn_pct": b.warn_pct}))
}

/// Compile the bundle payload (see the module docs): the JSON object to sign with `runtime_sign` (kind `bundle`).
pub fn compile(input: &CompileInput) -> Result<Value, Refusal> {
    let ws = input.workspace.as_str();
    let issue = &input.issue;
    let aud_ok = (1..=runtime_sign::MAX_AUD).contains(&issue.aud.len())
        && issue.aud.iter().all(|a| is_id(a))
        && runtime_sign::distinct(issue.aud.iter())
        && issue.aud.contains(&issue.credential_id);
    if !is_id(ws) || !is_id(&input.org) || !is_id(&issue.iss) || !aud_ok || issue.iat < 0 {
        return Err(Refusal::InvalidRequest);
    }
    validate_chain(&input.chain).map_err(|_| Refusal::InvalidChain)?;
    if input.chain.iter().any(|p| !is_principal(&p.sub)) {
        return Err(Refusal::InvalidChain);
    }
    let facts = &input.workspace_facts;
    let cat = &facts.catalog;
    let snap = Snapshot::from_parts_v5(
        "shared",
        cat.nodes.get(),
        cat.workspaces.get(),
        0,
        cat.tools.as_deref().map(RawValue::get),
        cat.projects.as_deref().map(RawValue::get),
        cat.assets.as_deref().map(RawValue::get),
    )
    .map_err(|_| Refusal::InvalidFacts)?;
    let active = snap.workspaces().get(ws).is_some_and(|w| w.status == WsStatus::Active);
    if !active || input.chain.iter().any(|p| !p.is_member(ws)) {
        return Err(Refusal::WorkspaceNotPermitted);
    }
    let mut rows = facts.settings.workspaces.iter().filter(|s| s.workspace == ws);
    let settings = rows.next();
    if rows.next().is_some() {
        return Err(Refusal::InvalidFacts);
    }
    let Some(settings) = settings.filter(|s| s.placement == Placement::ProxyOrEmbedded) else {
        return Err(Refusal::EmbeddedNotPermitted);
    };
    let urls = &facts.settings.install.proxy_urls;
    let settings_ok = (MIN_TTL_S..=MAX_TTL_S).contains(&settings.ttl_s)
        && settings.compression_level <= MAX_COMPRESSION_LEVEL
        && settings.vault.types.len() <= MAX_VAULT_TYPES
        && settings.vault.types.iter().all(|t| valid_vault_type(t))
        && urls.len() <= MAX_PROXY_URLS
        && urls.iter().all(|u| valid_url(u))
        && settings.name.as_deref().is_none_or(valid_name)
        && settings.context_budgets.as_ref().is_none_or(|b| parse_context_budgets(b).is_some())
        && settings.responses.as_ref().is_none_or(|b| parse_responses_policy(b).is_some())
        && settings.content.as_ref().is_none_or(|b| parse_content_policy(b).is_some());
    if !settings_ok {
        return Err(Refusal::InvalidFacts);
    }
    let ttl_s = match issue.not_after {
        None => settings.ttl_s,
        Some(t) if t > issue.iat => {
            let left = u64::try_from(t - issue.iat).unwrap_or(0);
            settings.ttl_s.min(DELEGATED_TTL_S).min(left)
        }
        Some(_) => return Err(Refusal::InvalidRequest),
    };
    let origin = &input.chain[0];
    let mut body = json!({
        "role": origin.role,
        "projects": compile_projects(&snap, cat.projects.as_deref(), ws, origin)?,
        "tools": compile_tools(&snap, cat.tools.as_deref(), ws, &input.chain)?,
        "guard": {"rules": compile_rules(&facts.rules, &input.org, ws)?, "fail": settings.guard_fail},
        "moderation": {"fail": settings.moderation_fail},
        "vault": settings.vault,
        // the proxy's effective secret / PII policy: block secrets (requests and replies), redact PII unless the
        // vault is on; only an explicit workspace setting relaxes it
        "provider": {"redact_pii": settings.effective_redact_pii(), "on_secrets": settings.effective_on_secrets()},
        "budget": compile_budget(&facts.budgets, ws)?,
        "compression_level": settings.compression_level,
        "proxy_urls": urls,
        "decision_summary_stored": settings.decision_summary_stored,
    });
    if let Some(name) = &settings.name {
        body["workspace_name"] = json!(name);
    }
    if let Some(budgets) = &settings.context_budgets {
        body["context_budgets"] = budgets.clone();
    }
    if let Some(policy) = &settings.responses {
        body["responses"] = policy.clone();
    }
    if let Some(policy) = &settings.content {
        body["content"] = policy.clone();
    }
    if let Some(l) = &input.use_list {
        body["use_list"] = compile_use_list(l, ws, &input.org, input.config_version.unwrap_or(0))?;
        if l.mode == UseMode::Enforce {
            // the list narrows every key: the gate is in force even without a registry
            body["tools"]["in_force"] = json!(true);
        }
    }
    let payload = json!({
        "v": BUNDLE_CONTRACT,
        "iss": issue.iss,
        "aud": issue.aud,
        "sub": origin.sub,
        "chain": input.chain.iter().map(|p| p.sub.as_str()).collect::<Vec<_>>(),
        "org": input.org,
        "workspace": ws,
        "credential_id": issue.credential_id,
        "policy_version": issue.policy_version,
        "auth_epoch": issue.auth_epoch,
        "iat": issue.iat,
        "ttl_s": ttl_s,
        "body": body,
    });
    let cap = input.max_bundle_bytes.unwrap_or(MAX_BUNDLE_BYTES).min(MAX_BUNDLE_BYTES);
    let text = runtime_sign::canonical(&payload).ok_or(Refusal::InvalidFacts)?;
    if text.len() > cap {
        return Err(Refusal::BundleTooLarge);
    }
    Ok(payload)
}

// ---------------------------------------------------------------------------------------------------------------
// Host side
// ---------------------------------------------------------------------------------------------------------------

/// Reason codes a bundle verdict may carry (`cc-catalog`'s tool gate reasons).
const REASONS: &[&str] = &[
    "grant",
    "org_admin",
    "local_mode",
    "allowed",
    "unregistered",
    "no_grant",
    "not_bound",
    "not_member",
    "capped",
    "browse_only",
    "insufficient",
    "unknown_scope",
    "unknown_workspace",
    "workspace_archived",
    "invalid_chain",
    "no_principal",
    "invalid_tool",
    "invalid_registry",
    "gate_error",
    "denied",
];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct VerdictIn {
    #[serde(default)]
    allowed: bool,
    reason: String,
    #[serde(default)]
    asset_id: Option<String>,
    #[serde(default)]
    chain_failed: Option<usize>,
    #[serde(default)]
    unregistered: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolsIn {
    in_force: bool,
    policy: Unregistered,
    exact: BTreeMap<String, VerdictIn>,
    servers: BTreeMap<String, VerdictIn>,
    whole: BTreeMap<String, VerdictIn>,
}

/// One project the chain may enter.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectEntry {
    /// The project id.
    pub id: String,
    /// `active` or `archived` (entering it answers `project_archived`).
    pub status: ProjectState,
}

/// A project's state as a bundle carries it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProjectState {
    /// The chain may work in it.
    Active,
    /// Archived: refused `project_archived`.
    Archived,
}

/// The chain's projects.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectFacts {
    /// The origin's personal project in the workspace, when it has one.
    pub personal: Option<String>,
    /// The projects it may enter (sorted by id).
    pub enter: Vec<ProjectEntry>,
}

impl ProjectFacts {
    /// The state of `project` for the chain; `None`: not enterable (the host refuses `project_not_permitted`).
    pub fn state(&self, project: &str) -> Option<ProjectState> {
        self.enter.iter().find(|p| p.id == project).map(|p| p.status)
    }
}

/// Guard settings.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GuardFacts {
    /// The merged rule set (JSON text `cc-rules` loads).
    pub rules: String,
    /// Failure mode.
    pub fail: Fail,
}

/// Moderation settings.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ModerationFacts {
    /// Failure mode.
    pub fail: Fail,
}

/// The provider policy: the proxy's effective secret and PII policy for the workspace.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProviderFacts {
    /// Redact PII before the provider (each request piece).
    pub redact_pii: bool,
    /// What a secret does: in each request piece, and in the reply's text (the proxy's response scan).
    pub on_secrets: OnSecrets,
}

impl ProviderFacts {
    /// What the runtime applies, capped as the compiler caps it (a bundle signed beyond the cap is not trusted
    /// further): (redact PII in each request piece, the call's secret action for `cc_safety::secret_guard`: `None` is
    /// the guard engine's own `block`, `Some("warn")` the proxy's relaxation).
    pub fn effective(&self, vault_enabled: bool) -> (bool, Option<&'static str>) {
        let action = match self.on_secrets.capped() {
            OnSecrets::Warn => Some("warn"),
            _ => None,
        };
        (self.redact_pii && !vault_enabled, action)
    }
}

/// Budget facts (the numbers come with a lease).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BudgetFacts {
    /// The workspace has a budget: calls need a valid lease (EM14).
    pub has_budget: bool,
    /// What reaching the limit does (with a budget).
    #[serde(default)]
    pub enforce: Option<Enforce>,
    /// Warning threshold (with a budget).
    #[serde(default)]
    pub warn_pct: Option<u8>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct BodyIn {
    role: String,
    projects: ProjectFacts,
    tools: ToolsIn,
    guard: GuardFacts,
    moderation: ModerationFacts,
    vault: Vault,
    provider: ProviderFacts,
    budget: BudgetFacts,
    compression_level: u8,
    proxy_urls: Vec<String>,
    decision_summary_stored: bool,
    #[serde(default)]
    workspace_name: Option<String>,
    #[serde(default)]
    context_budgets: Option<Value>,
    #[serde(default)]
    responses: Option<Value>,
    #[serde(default)]
    content: Option<Value>,
    #[serde(default)]
    use_list: Option<UseListIn>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct UseListIn {
    v: u64,
    application: String,
    mode: UseMode,
    version: u64,
    grants_version: u64,
    config_version: u64,
    facts_unavailable: bool,
    #[serde(default)]
    require_agent: bool,
    granted: BTreeSet<String>,
    agents: BTreeMap<String, BTreeSet<String>>,
}

/// A set of grant-id digests (a bundle's `use_list`): `has(id)` digests the id with the bundle's workspace.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DigestSet {
    workspace: String,
    set: BTreeSet<String>,
}

impl GrantLookup for DigestSet {
    fn has(&self, id: &str) -> bool {
        self.set.contains(&tool_digest(&self.workspace, id))
    }
    fn is_empty(&self) -> bool {
        self.set.is_empty()
    }
}

/// The application use list a bundle carries (see the module doc).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BundleUseList {
    /// The application id.
    pub application: String,
    /// observe | enforce.
    pub mode: UseMode,
    /// The use-list version.
    pub version: u64,
    /// The catalog version the grants were read at.
    pub grants_version: u64,
    /// The application's configuration generation.
    pub config_version: u64,
    /// The control plane could not read the list's facts.
    pub facts_unavailable: bool,
    /// A tool check must name its agent (the application has several registered agents).
    pub require_agent: bool,
    workspace: String,
    org: String,
    granted: DigestSet,
    agents: BTreeMap<String, DigestSet>,
}

impl BundleUseList {
    fn parse(u: UseListIn, workspace: &str, org: &str) -> Option<BundleUseList> {
        let digests_ok = |s: &BTreeSet<String>| s.len() <= use_list::MAX_GRANTS && s.iter().all(|d| digest_shape(d));
        let ok = u.v == USE_LIST_VERSION
            && is_id(&u.application)
            && digests_ok(&u.granted)
            && u.agents.len() <= use_list::MAX_AGENTS
            && u.agents.iter().all(|(a, s)| is_id(a) && digests_ok(s) && s.is_subset(&u.granted));
        if !ok {
            return None;
        }
        let set = |s: BTreeSet<String>| DigestSet { workspace: workspace.to_string(), set: s };
        Some(BundleUseList {
            application: u.application,
            mode: u.mode,
            version: u.version,
            grants_version: u.grants_version,
            config_version: u.config_version,
            facts_unavailable: u.facts_unavailable,
            require_agent: u.require_agent,
            workspace: workspace.to_string(),
            org: org.to_string(),
            granted: set(u.granted),
            agents: u.agents.into_iter().map(|(a, s)| (a, set(s))).collect(),
        })
    }

    /// The use-list decision for `key` (of `kind`; `None`: a tool key) requested by `agent` (its narrowing applies
    /// when it has one; otherwise the application's list): [`cc_catalog::use_list::decide_facts`].
    pub fn decide(&self, agent: Option<&str>, kind: Option<UseKind>, key: &str) -> use_list::UseDecision {
        self.decide_as(agent, kind, key, true)
    }

    /// [`Self::decide`]; `tool_check`: an explicit tool check (where `require_agent` applies; the model-call gate
    /// decides with the application's list).
    pub fn decide_as(&self, agent: Option<&str>, kind: Option<UseKind>, key: &str, tool_check: bool) -> use_list::UseDecision {
        let f = UseFacts {
            workspace: &self.workspace,
            org: &self.org,
            mode: self.mode,
            facts_unavailable: self.facts_unavailable,
            app: &self.granted,
            agent_keep: agent.and_then(|a| self.agents.get(a)).map(|k| k as &dyn GrantLookup),
            agent_missing: tool_check && self.require_agent && agent.is_none(),
            // CapMesh facts are not carried in the bundle yet (phase 2: `body.use_list.capabilities`)
            capabilities: None,
        };
        use_list::decide_facts(&f, &self.workspace, &self.org, kind, key)
    }

    /// The JSON summary (counts, no digests).
    pub fn summary(&self) -> Value {
        let agents: Map<String, Value> = self.agents.iter().map(|(a, s)| (a.clone(), json!(s.set.len()))).collect();
        json!({"application": self.application, "mode": if self.mode == UseMode::Enforce { "enforce" } else { "observe" },
               "version": self.version, "grants_version": self.grants_version, "config_version": self.config_version,
               "facts_unavailable": self.facts_unavailable, "require_agent": self.require_agent,
               "granted": self.granted.set.len(), "agents": agents})
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PayloadIn {
    v: u64,
    iss: String,
    aud: Vec<String>,
    sub: String,
    chain: Vec<String>,
    org: String,
    workspace: String,
    credential_id: String,
    policy_version: u64,
    auth_epoch: u64,
    iat: i64,
    ttl_s: u64,
    body: BodyIn,
}

/// The tool verdicts of a bundle (see [`BundleDecider`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolFacts {
    /// Some tool is registered or unregistered tools are withheld: a path the gate cannot filter is refused.
    pub in_force: bool,
    /// The policy for unregistered tools.
    pub policy: Unregistered,
    exact: HashMap<String, ToolVerdict>,
    servers: HashMap<String, ToolVerdict>,
    whole: HashMap<String, ToolVerdict>,
}

/// A parsed bundle: every fact the embedded runtime decides from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BundleFacts {
    /// The install that issued it.
    pub iss: String,
    /// The credential ids it is for.
    pub aud: Vec<String>,
    /// The acting origin.
    pub sub: String,
    /// The chain (ids, origin first).
    pub chain: Vec<String>,
    /// The org.
    pub org: String,
    /// The workspace.
    pub workspace: String,
    /// The runtime's credential id.
    pub credential_id: String,
    /// The workspace's policy version (a host refuses a bundle older than its last epoch poll).
    pub policy_version: u64,
    /// The install's auth epoch (likewise).
    pub auth_epoch: u64,
    /// Issued at (server unix s).
    pub iat: i64,
    /// Lifetime as signed (the host uses `cc-identity`'s clamped, age-reduced figure).
    pub ttl_s: u64,
    /// The origin's dashboard role.
    pub role: String,
    /// Projects.
    pub projects: ProjectFacts,
    /// Tool verdicts.
    pub tools: Arc<ToolFacts>,
    /// Guard.
    pub guard: GuardFacts,
    /// Moderation.
    pub moderation: ModerationFacts,
    /// The PII vault.
    pub vault: Vault,
    /// The provider policy.
    pub provider: ProviderFacts,
    /// Budget facts.
    pub budget: BudgetFacts,
    /// Compression level 0..=3.
    pub compression_level: u8,
    /// The install's proxy base URLs.
    pub proxy_urls: Vec<String>,
    /// Whether decision summaries are stored.
    pub decision_summary_stored: bool,
    /// The workspace's display name, when the control plane sent one.
    pub workspace_name: Option<String>,
    /// The workspace's context budgets (`{tool?, code?, document?, table?}`, CT25); `None`: the defaults (an old
    /// bundle without the field).
    pub context_budgets: Option<Value>,
    /// The workspace's Responses API policy (`{server_history?, store?}`, RA12 / RA15); `None`: both allow.
    pub responses: Option<Value>,
    /// The content policy; off when the bundle has none or one this host cannot read (fail closed).
    pub content: ContentPolicy,
    /// The application's use list (absent: not an application's credential).
    pub use_list: Option<Arc<BundleUseList>>,
}

fn digest_shape(d: &str) -> bool {
    d.len() == DIGEST_HEX && d.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn verdicts(m: BTreeMap<String, VerdictIn>) -> Option<HashMap<String, ToolVerdict>> {
    let mut out = HashMap::with_capacity(m.len());
    for (k, v) in m {
        let reason = REASONS.iter().find(|r| **r == v.reason).copied()?;
        let asset_ok = v.asset_id.as_deref().is_none_or(cc_catalog::is_asset_id);
        let link_ok = v.chain_failed.is_none_or(|i| i < cc_catalog::MAX_CHAIN);
        if !digest_shape(&k) || !asset_ok || !link_ok {
            return None;
        }
        out.insert(
            k,
            ToolVerdict { allowed: v.allowed, reason, asset_id: v.asset_id, chain_failed: v.chain_failed, unregistered: v.unregistered, would_deny: None },
        );
    }
    Some(out)
}

/// Parse a verified payload (`cc-identity`'s `Verified::payload`). Errors: `unsupported_contract` (`v` is not
/// [`BUNDLE_CONTRACT`]), `invalid_bundle` (an unknown or missing field, a value out of shape, rules that do not load).
pub fn parse(payload: &str) -> Result<BundleFacts, &'static str> {
    const BAD: &str = "invalid_bundle";
    let v: Value = serde_json::from_str(payload).map_err(|_| BAD)?;
    match v.get("v").and_then(Value::as_u64) {
        Some(BUNDLE_CONTRACT) => {}
        Some(_) => return Err("unsupported_contract"),
        None => return Err(BAD),
    }
    let p: PayloadIn = serde_json::from_value(v).map_err(|_| BAD)?;
    let b = p.body;
    let context_budgets = b.context_budgets.as_ref().and_then(parse_context_budgets);
    let responses = b.responses.as_ref().and_then(parse_responses_policy);
    let ids_ok = p.v == BUNDLE_CONTRACT
        && [&p.iss, &p.org, &p.workspace, &p.credential_id].iter().all(|s| is_id(s))
        && is_principal(&p.sub)
        && !p.aud.is_empty()
        && p.aud.iter().all(|a| is_id(a))
        && (1..=cc_catalog::MAX_CHAIN).contains(&p.chain.len())
        && p.chain.iter().all(|c| is_principal(c))
        && p.chain.first() == Some(&p.sub)
        && p.aud.contains(&p.credential_id);
    let body_ok = b.compression_level <= MAX_COMPRESSION_LEVEL
        && b.proxy_urls.len() <= MAX_PROXY_URLS
        && b.proxy_urls.iter().all(|u| valid_url(u))
        && b.workspace_name.as_deref().is_none_or(valid_name)
        && (b.context_budgets.is_none() || context_budgets.is_some())
        && (b.responses.is_none() || responses.is_some())
        && b.vault.types.len() <= MAX_VAULT_TYPES
        && b.vault.types.iter().all(|t| valid_vault_type(t))
        && b.projects.enter.iter().all(|e| cc_catalog::is_project_id(&e.id))
        && b.projects.personal.as_deref().is_none_or(|id| b.projects.state(id).is_some())
        && (b.budget.has_budget == b.budget.enforce.is_some())
        && (b.budget.has_budget == b.budget.warn_pct.is_some())
        && b.budget.warn_pct.is_none_or(|w| (1..=100).contains(&w))
        && p.ttl_s >= 1
        && p.iat >= 0
        && cc_rules::api::validate(&b.guard.rules).ok;
    if !ids_ok || !body_ok {
        return Err(BAD);
    }
    let use_list = match b.use_list {
        None => None,
        Some(u) => Some(Arc::new(BundleUseList::parse(u, &p.workspace, &p.org).ok_or(BAD)?)),
    };
    let tools = ToolFacts {
        in_force: b.tools.in_force,
        policy: b.tools.policy,
        exact: verdicts(b.tools.exact).ok_or(BAD)?,
        servers: verdicts(b.tools.servers).ok_or(BAD)?,
        whole: verdicts(b.tools.whole).ok_or(BAD)?,
    };
    Ok(BundleFacts {
        iss: p.iss,
        aud: p.aud,
        sub: p.sub,
        chain: p.chain,
        org: p.org,
        workspace: p.workspace,
        credential_id: p.credential_id,
        policy_version: p.policy_version,
        auth_epoch: p.auth_epoch,
        iat: p.iat,
        ttl_s: p.ttl_s,
        role: b.role,
        projects: b.projects,
        tools: Arc::new(tools),
        guard: b.guard,
        moderation: b.moderation,
        vault: b.vault,
        provider: b.provider,
        budget: b.budget,
        compression_level: b.compression_level,
        proxy_urls: b.proxy_urls,
        decision_summary_stored: b.decision_summary_stored,
        workspace_name: b.workspace_name,
        context_budgets,
        responses,
        content: b.content.as_ref().and_then(parse_content_policy).unwrap_or_default(),
        use_list,
    })
}

/// Verify a bundle token (`cc-identity` contract 4, kind `bundle`) and parse it. Answers the facts and the seconds
/// after the host's monotonic fetch time the bundle may be used. Errors: `cc-identity`'s refusal codes
/// (`invalid_bundle`, `bundle_expired`, `unknown_key`, `wrong_audience`, `wrong_issuer`, `wrong_kind`), then
/// [`parse`]'s.
pub fn open(
    token: &str,
    keys: &[VerifyKey],
    iss: &str,
    aud: &[String],
    now_server: Option<i64>,
) -> Result<(BundleFacts, u64), &'static str> {
    let expect = Expect { kind: Kind::Bundle, iss, aud, now_server };
    let v = runtime_sign::verify(token, keys, &expect).map_err(|r| r.code())?;
    Ok((parse(&v.payload)?, v.ttl_s))
}

/// Decides tools from a bundle exactly as the proxy's snapshot decides them for the same chain (asset ids of
/// registrations outside the workspace's bound catalogs aside, which a bundle never carries).
///
/// A key: invalid -> `invalid_tool`; its digest in `exact` -> that verdict; else the first of its MCP server
/// readings (shortest first) whose digest is in `servers` -> that verdict; else the unregistered policy. A whole
/// server: invalid name -> `invalid_tool`; its digest in `whole` -> that verdict; else the first registered server
/// that is a strictly shorter `__` reading of it -> that verdict; else the policy (unregistered).
#[derive(Debug, Clone)]
pub struct BundleDecider {
    tools: Arc<ToolFacts>,
    workspace: String,
    use_list: Option<Arc<BundleUseList>>,
    agent: Option<String>,
    tool_check: bool,
}

impl BundleDecider {
    /// A decider over `facts`' tool verdicts.
    pub fn new(facts: &BundleFacts) -> Self {
        BundleDecider {
            tools: Arc::clone(&facts.tools),
            workspace: facts.workspace.clone(),
            use_list: facts.use_list.clone(),
            agent: None,
            tool_check: false,
        }
    }

    /// The same decider for one registered agent: its use-list narrowing applies (an agent without one keeps the
    /// application's list).
    pub fn for_agent(&self, agent: Option<&str>) -> BundleDecider {
        BundleDecider { agent: agent.map(str::to_string), tool_check: true, ..self.clone() }
    }

    fn narrow(&self, v: ToolVerdict, kind: Option<UseKind>, key: &str) -> ToolVerdict {
        match &self.use_list {
            None => v,
            Some(u) => use_list::apply_use(v, &u.decide_as(self.agent.as_deref(), kind, key, self.tool_check)),
        }
    }

    fn policy(&self) -> ToolVerdict {
        let mut v = match self.tools.policy {
            Unregistered::Allow => ToolVerdict::allow("unregistered"),
            Unregistered::Withhold => ToolVerdict::withhold("unregistered"),
        };
        v.unregistered = true;
        v
    }
}

impl ToolDecider for BundleDecider {
    fn decide(&self, key: &str) -> ToolVerdict {
        let v = self.decide_tools(key);
        self.narrow(v, None, key)
    }

    fn decide_server(&self, server: &str) -> ToolVerdict {
        let v = self.decide_server_tools(server);
        self.narrow(v, Some(UseKind::McpServer), server)
    }
}

impl BundleDecider {
    fn decide_tools(&self, key: &str) -> ToolVerdict {
        if !tool_key_valid(key) {
            return ToolVerdict::withhold("invalid_tool");
        }
        if let Some(v) = self.tools.exact.get(&tool_digest(&self.workspace, key)) {
            return v.clone();
        }
        for c in server_candidates(key) {
            if let Some(v) = self.tools.servers.get(&tool_digest(&self.workspace, c)) {
                return v.clone();
            }
        }
        self.policy()
    }

    fn decide_server_tools(&self, server: &str) -> ToolVerdict {
        if !server_name_valid(server) {
            return ToolVerdict::withhold("invalid_tool");
        }
        if let Some(v) = self.tools.whole.get(&tool_digest(&self.workspace, server)) {
            return v.clone();
        }
        let probe = format!("mcp__{server}__x");
        for c in server_candidates(&probe).take_while(|c| c.len() < server.len()) {
            if let Some(v) = self.tools.servers.get(&tool_digest(&self.workspace, c)) {
                return v.clone();
            }
        }
        self.policy()
    }
}
