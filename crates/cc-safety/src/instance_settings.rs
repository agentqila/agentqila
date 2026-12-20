//! Admin-editable instance settings: the registry of safe settings, validation, and `env > ui > default` resolution.
//!
//! Secrets, paths, the bind address, the DSN, the proxy URL and `CC_DASHBOARD_READ_ONLY` are deliberately absent:
//! a name that is not in the registry is never editable.

/// What a setting holds and which values it accepts.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    /// `on` or `off`.
    Flag,
    /// A whole number in `min..=max`.
    Int {
        /// Lowest allowed value.
        min: i64,
        /// Highest allowed value.
        max: i64,
    },
    /// A comma-separated list of http(s) origins, at most `max`.
    Origins {
        /// Most origins allowed.
        max: usize,
    },
    /// One of a fixed set of words.
    Choice(&'static [&'static str]),
    /// An https URL that is a secret-ish value: never shown in full, no userinfo, no private-network host.
    SecretUrl {
        /// Longest allowed.
        max: usize,
    },
    /// Free text of 1 to `max` characters, no control characters.
    Text {
        /// Longest allowed.
        max: usize,
    },
}

/// When a stored change reaches the running process.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Applies {
    /// On the next call, no restart.
    Live,
    /// After the process restarts.
    Restart,
}

/// What an environment variable means for a setting.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EnvRole {
    /// A set variable decides the value; the UI cannot change it.
    Lock,
    /// A set variable is the default; a stored UI value overrides it.
    Default,
    /// A set variable is the installation ceiling: the UI may only narrow it (flag: cannot turn on when the
    /// variable says off; whole number: cannot go below the variable, a minimum interval).
    Ceiling,
}

/// One editable setting.
#[derive(Debug, Clone, Copy)]
pub struct SettingDef {
    /// Environment variable name, also the key it is stored under.
    pub name: &'static str,
    /// Label shown on the Settings page.
    pub label: &'static str,
    /// Value kind and limits.
    pub kind: Kind,
    /// Value used when neither the environment nor the UI sets one.
    pub default: &'static str,
    /// Whether a change is live or needs a restart.
    pub applies: Applies,
    /// What a set environment variable means.
    pub env: EnvRole,
    /// True when the stored value is a secret: it is encrypted at rest (`seal` / `open`) and shown masked.
    pub secret: bool,
}

static REGISTRY: [SettingDef; 36] = [
    SettingDef { name: "CC_PROXY_DEBUG", label: "Debug mode (holds live requests)", kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_LOCAL_WORKSPACES", label: "Workspaces in local mode (off: one implicit workspace)", kind: Kind::Flag,
                 default: "on", applies: Applies::Restart, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_LOCAL_TOKEN_ENFORCEMENT", label: "Requests without a workspace token (local mode with workspaces)",
                 kind: Kind::Choice(&["attribute_only", "require_token"]), default: "attribute_only", applies: Applies::Live,
                 env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_ANOMALY", label: "Incident detector", kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Ceiling, secret: false },
    SettingDef { name: "CC_TOKEN_EXPIRY_HOURS", label: "Token expiry (hours)", kind: Kind::Int { min: 1, max: 720 },
                 default: "24", applies: Applies::Restart, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_DASHBOARD_CORS_ORIGINS", label: "Dashboard CORS origins", kind: Kind::Origins { max: 20 },
                 default: "", applies: Applies::Restart, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_EVAL_JUDGING_CEILING", label: "Evaluation judging ceiling (no workspace may judge above it)",
                 kind: Kind::Choice(&["off", "metadata", "content"]), default: "content", applies: Applies::Live, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_CLARITY_JUDGE_URL", label: "Prompt clarity judge URL", kind: Kind::Origins { max: 1 },
                 default: "http://localhost:11435", applies: Applies::Restart, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_CLARITY_JUDGE_MODEL", label: "Prompt clarity judge model", kind: Kind::Text { max: 200 },
                 default: "hf.co/apus-ailab/APUS-OpenJev-v1-4B-GGUF:Q8_0", applies: Applies::Restart, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_CLARITY_JUDGE_TIMEOUT_S", label: "Prompt clarity judge time budget per chunk (seconds)",
                 kind: Kind::Int { min: 10, max: 600 }, default: "120", applies: Applies::Restart, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_ANOMALY_INTERVAL_S", label: "Incident detector: seconds between checks",
                 kind: Kind::Int { min: 30, max: 86400 }, default: "300", applies: Applies::Live, env: EnvRole::Ceiling, secret: false },
    SettingDef { name: "CC_ANOMALY_WEBHOOK_URL", label: "Incident detector: notification URL (https)",
                 kind: Kind::SecretUrl { max: 500 }, default: "", applies: Applies::Live, env: EnvRole::Default, secret: true },
    SettingDef { name: "CC_ANOMALY_WEBHOOK_KIND", label: "Incident detector: notification format",
                 kind: Kind::Choice(&["webhook", "slack"]), default: "webhook", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_INCIDENT_ESCALATE_H", label: "Incident detector: hours unacknowledged before escalation (0 = never)",
                 kind: Kind::Int { min: 0, max: 720 }, default: "24", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_WIDGET_DASHBOARDS", label: "Widget dashboards are the default view (off: Classic is the default)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_JUDGES_RULES", label: "Judges, rules and metric collections (runs judge models on live traffic; spends money)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Ceiling, secret: false },
    SettingDef { name: "CC_JUDGES_KILL", label: "Judges kill switch: stop every judge call at once",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_JUDGES_WORKSPACE_CAP_CENTS", label: "Judges: most a workspace may spend on judge calls per day (US cents)",
                 kind: Kind::Int { min: 1, max: 1_000_000 }, default: "500", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_RECONCILE_OK_PCT", label: "Invoice reconciliation: largest difference still reported as ok (percent)",
                 kind: Kind::Int { min: 0, max: 50 }, default: "1", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_RECONCILE_REVIEW_PCT", label: "Invoice reconciliation: largest difference reported as review, above it mismatch (percent)",
                 kind: Kind::Int { min: 1, max: 100 }, default: "5", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_SHADOW_RUNS", label: "Shadow runs: re-send a sampled request uncompressed to measure the real saving (a second provider call; spends money)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Ceiling, secret: false },
    SettingDef { name: "CC_SHADOW_CONSENT", label: "Shadow runs: the owner consents to a sampled request being re-sent to the provider",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Ceiling, secret: false },
    SettingDef { name: "CC_SHADOW_KILL", label: "Shadow runs kill switch: stop every shadow call at once",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Lock, secret: false },
    SettingDef { name: "CC_SHADOW_SAMPLE_PCT", label: "Shadow runs: share of requests that are sampled (percent)",
                 kind: Kind::Int { min: 0, max: 100 }, default: "1", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_SHADOW_CAP_CENTS", label: "Shadow runs: most a workspace may spend on shadow calls per day (US cents)",
                 kind: Kind::Int { min: 1, max: 1_000_000 }, default: "100", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_MODERN_UI", label: "Modern interface as the default (each person can still switch to the Classic UI)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_ROLE_VIEWS", label: "Role-based views: roles carry pages, navigation and landing, and can be previewed (shared mode; access control is unchanged)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_CONNECTORS", label: "Connectors to the tools you already use (auto: on in a local install, off in a shared one; nothing exists until one is configured)",
                 kind: Kind::Choice(&["auto", "on", "off"]), default: "auto", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_ENFORCEMENT_COVERAGE", label: "Enforcement coverage page and routes (read-only; off hides them)",
                 kind: Kind::Flag, default: "on", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_RULE_STATS", label: "Rule statistics graphs on the Safety rules page (counts only; off hides them and the activity route)",
                 kind: Kind::Flag, default: "on", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_EXTENSIONS", label: "Extensions: install declarative packs and review, enable and remove extensions (nothing runs until one is enabled)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_EXTENSIONS_REMOTE", label: "Out-of-process extensions: this install may call an extension's own server (only hosts it declared; signed calls)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_COMPLIANCE_FRAMEWORKS", label: "Compliance frameworks: enable GDPR, SOC 2, HIPAA, ISO 27001 and EU AI Act packs, scan and attest (readiness, not certification)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_EXT_TRUST_BUNDLED_SEED", label: "Trust the bundled community seed: a shared install may install the six unsigned items that ship in this package (and only those, unchanged)",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_DEPLOYMENT_MODE", label: "Deployment mode: how applications are governed (proxy: through the proxy; embedded: in the application's own process; hybrid: both, one application)",
                 kind: Kind::Choice(&crate::onboarding::MODES), default: "proxy", applies: Applies::Restart, env: EnvRole::Default, secret: false },
    SettingDef { name: "CC_PROMPT_SECRET_SCAN_OVERRIDE", label: "Prompt registry: let a prompt save through when the secret scan finds a key (off: blocked with secret_in_prompt). On: the key is STORED in the prompt, returned by resolve to every reader and sent upstream through X-AQ-Prompt; audit rows, events and logs never hold it",
                 kind: Kind::Flag, default: "off", applies: Applies::Live, env: EnvRole::Lock, secret: false },
];

/// The editable settings.
pub fn registry() -> &'static [SettingDef] {
    &REGISTRY
}

/// The definition of an editable setting, or None for any other name.
pub fn find(name: &str) -> Option<&'static SettingDef> {
    REGISTRY.iter().find(|d| d.name == name)
}

/// True when the setting's stored value is a secret (encrypted at rest, masked in the UI).
pub fn is_secret(name: &str) -> bool {
    find(name).map_or(false, |d| d.secret)
}

/// The value to store: a secret setting is encrypted with the installation key (`ccenc1:`, AES-256-GCM); any other
/// value is stored as is. Err `encryption_key_missing` when a secret has no key (nothing is stored in the clear).
pub fn seal(name: &str, value: &str, key: Option<&[u8; 32]>) -> Result<String, String> {
    if !is_secret(name) || value.is_empty() {
        return Ok(value.to_string());
    }
    let k = key.ok_or_else(|| "encryption_key_missing".to_string())?;
    crate::privacy::encrypt_at_rest(value, k).map_err(|_| "cannot_encrypt".to_string())
}

/// A stored value read back: the plaintext, and whether the row should be re-sealed on the next write (a secret that
/// was stored in the clear before encryption at rest existed).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Opened {
    /// The value to use.
    pub value: String,
    /// True for a secret stored as plaintext (legacy).
    pub legacy_plaintext: bool,
}

/// Read a stored value. A secret that is not a `ccenc1:` ciphertext is a legacy plaintext and reads as is. Err
/// `encryption_key_missing` or `cannot_decrypt` when a ciphertext cannot be opened (the caller treats the value as unset).
pub fn open(name: &str, stored: &str, key: Option<&[u8; 32]>) -> Result<Opened, String> {
    if !is_secret(name) {
        return Ok(Opened { value: stored.to_string(), legacy_plaintext: false });
    }
    if !crate::privacy::is_encrypted(stored) {
        return Ok(Opened { value: stored.to_string(), legacy_plaintext: !stored.is_empty() });
    }
    let k = key.ok_or_else(|| "encryption_key_missing".to_string())?;
    crate::privacy::decrypt_at_rest(stored, k)
        .map(|value| Opened { value, legacy_plaintext: false })
        .map_err(|_| "cannot_decrypt".to_string())
}

fn origin_ok(o: &str) -> bool {
    let rest = match o.strip_prefix("https://").or_else(|| o.strip_prefix("http://")) {
        Some(r) => r,
        None => return false,
    };
    !rest.is_empty() && !rest.chars().any(|c| c.is_whitespace() || "/*?#@".contains(c) || c == char::from(92u8))
}

fn private_ip(ip: std::net::IpAddr) -> bool {
    use std::net::IpAddr;
    match ip {
        IpAddr::V4(a) => {
            let o = a.octets();
            a.is_loopback() || a.is_private() || a.is_link_local() || a.is_unspecified() || a.is_broadcast() || a.is_multicast()
                || (o[0] == 100 && (64..=127).contains(&o[1]))
        }
        IpAddr::V6(a) => {
            if let Some(v4) = a.to_ipv4_mapped() {
                return private_ip(IpAddr::V4(v4));
            }
            let seg = a.segments();
            a.is_loopback() || a.is_unspecified() || a.is_multicast() || (seg[0] & 0xfe00) == 0xfc00 || (seg[0] & 0xffc0) == 0xfe80
        }
    }
}

fn secret_url(v: &str, max: usize) -> Result<String, String> {
    let rest = v.strip_prefix("https://").ok_or_else(|| "must start with https://".to_string())?;
    if v.chars().count() > max || v.chars().any(|c| c.is_whitespace() || c.is_control() || c == char::from(92u8)) {
        return Err(format!("must be at most {max} characters with no spaces"));
    }
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err("needs a host and no user name or password".to_string());
    }
    let host = if let Some(r) = authority.strip_prefix('[') {
        r.split(']').next().unwrap_or("")
    } else {
        authority.rsplit_once(':').map(|(h, _)| h).unwrap_or(authority)
    };
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    let refused = || Err("must be a public host (no localhost or private network)".to_string());
    if let Ok(ip) = host.parse::<std::net::IpAddr>() {
        return if private_ip(ip) { refused() } else { Ok(v.to_string()) };
    }
    let last = host.rsplit('.').next().unwrap_or("");
    if host.is_empty()
        || !host.contains('.')
        || last.chars().all(|c| c.is_ascii_digit())
        || ["localhost", "local", "internal", "lan", "home", "corp", "intranet"].contains(&last)
        || !host.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '.')
    {
        return refused();
    }
    Ok(v.to_string())
}

/// The value as the UI may show it: a secret URL is cut to `https://host/...`, anything else is unchanged.
pub fn display(name: &str, value: &str) -> String {
    match find(name).map(|d| d.kind) {
        Some(Kind::SecretUrl { .. }) if !value.is_empty() => {
            let rest = value.strip_prefix("https://").unwrap_or(value);
            let host = rest.split(['/', '?', '#']).next().unwrap_or("");
            format!("https://{host}/...")
        }
        _ => value.to_string(),
    }
}

fn flag_on(s: &str) -> bool {
    matches!(s.trim().to_ascii_lowercase().as_str(), "on" | "1" | "true" | "yes")
}

/// Like `validate`, and also checks the value against the installation's environment variable for the setting's role.
/// Err `locked` when the variable locks the setting.
pub fn validate_with_env(name: &str, raw: &str, env: Option<&str>) -> Result<String, String> {
    let v = validate(name, raw)?;
    let def = find(name).ok_or_else(|| "not_editable".to_string())?;
    let e = env.map(str::trim).filter(|s| !s.is_empty());
    match (def.env, def.kind, e) {
        (EnvRole::Lock, _, Some(_)) => Err("locked".to_string()),
        (EnvRole::Ceiling, Kind::Flag, Some(e)) if !flag_on(e) && v == "on" => {
            Err(format!("the installation sets {name}=off, so it cannot be turned on here"))
        }
        (EnvRole::Ceiling, Kind::Int { .. }, Some(e)) => match e.parse::<i64>() {
            Ok(f) if v.parse::<i64>().unwrap_or(0) < f => Err(format!("the installation sets a minimum of {f}")),
            _ => Ok(v),
        },
        _ => Ok(v),
    }
}

/// Check a raw value for a setting. Ok is the canonical string to store; Err is `not_editable` for an unknown or
/// non-editable name, otherwise the reason the value is refused.
pub fn validate(name: &str, raw: &str) -> Result<String, String> {
    let def = find(name).ok_or_else(|| "not_editable".to_string())?;
    let v = raw.trim();
    match def.kind {
        Kind::Flag => match v {
            "on" | "off" => Ok(v.to_string()),
            _ => Err("must be on or off".to_string()),
        },
        Kind::Int { min, max } => {
            let n: i64 = v.parse().map_err(|_| "must be a whole number".to_string())?;
            if n < min || n > max {
                return Err(format!("must be between {min} and {max}"));
            }
            Ok(n.to_string())
        }
        Kind::Origins { max } => {
            let items: Vec<&str> = v.split(',').map(str::trim).filter(|s| !s.is_empty()).collect();
            if items.len() > max {
                return Err(format!("at most {max} origins"));
            }
            for o in &items {
                if !origin_ok(o) {
                    return Err(format!("not an http(s) origin: {o}"));
                }
            }
            Ok(items.join(","))
        }
        Kind::Choice(opts) => {
            if opts.contains(&v) { Ok(v.to_string()) } else { Err(format!("must be one of: {}", opts.join(", "))) }
        }
        Kind::SecretUrl { max } => secret_url(v, max),
        Kind::Text { max } => {
            if v.is_empty() || v.chars().count() > max || v.chars().any(char::is_control) {
                Err(format!("must be 1 to {max} characters"))
            } else {
                Ok(v.to_string())
            }
        }
    }
}

/// The effective value of a setting and where it came from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Resolved {
    /// The value in force.
    pub value: String,
    /// `env var`, `ui` or `default`.
    pub source: &'static str,
    /// True when an environment variable decides the value, so the UI cannot change it.
    pub locked: bool,
}

/// Resolve one setting: a set environment variable wins (and locks it), then the stored UI value, then the default.
/// Empty strings count as unset. An unknown name resolves to an empty default.
pub fn resolve(name: &str, env: Option<&str>, stored: Option<&str>) -> Resolved {
    let set = |s: Option<&str>| s.map(str::trim).filter(|s| !s.is_empty()).map(str::to_string);
    let (e, st) = (set(env), set(stored));
    let def = find(name);
    let default = Resolved { value: def.map(|d| d.default).unwrap_or("").to_string(), source: "default", locked: false };
    let from_env = |v: String, locked: bool| Resolved { value: v, source: "env var", locked };
    let from_ui = |v: String| Resolved { value: v, source: "ui", locked: false };
    let (role, kind) = match def {
        Some(d) => (d.env, Some(d.kind)),
        None => (EnvRole::Lock, None),
    };
    match (role, kind) {
        (EnvRole::Default, _) => match (st, e) {
            (Some(v), _) => from_ui(v),
            (None, Some(v)) => from_env(v, false),
            _ => default,
        },
        (EnvRole::Ceiling, Some(Kind::Flag)) => {
            if let Some(ev) = &e {
                if !flag_on(ev) {
                    return from_env("off".to_string(), true);
                }
            }
            match (st, e) {
                (Some(v), _) => from_ui(v),
                (None, Some(_)) => from_env("on".to_string(), false),
                _ => default,
            }
        }
        (EnvRole::Ceiling, _) => {
            let floor = e.as_deref().and_then(|v| v.parse::<i64>().ok());
            match st {
                Some(v) if floor.map_or(true, |f| v.parse::<i64>().map_or(false, |n| n >= f)) => from_ui(v),
                _ => match e {
                    Some(v) => from_env(v, false),
                    None => default,
                },
            }
        }
        (EnvRole::Lock, _) => match (e, st) {
            (Some(v), _) => from_env(v, true),
            (None, Some(v)) => from_ui(v),
            _ => default,
        },
    }
}

// ---------------------------------------------------------------- presets (ten-minute setup design 6)

/// Governance modes a preset may set (`legacy` is the pre-governance behaviour and is never a preset).
pub const PRESET_GOVERNANCE: [&str; 2] = ["observe", "enforce"];

/// Egress tripwire settings a preset may set.
pub const PRESET_EGRESS: [&str; 2] = ["record", "strict"];

/// A named bundle of settings: registry values plus the three installation-level choices that are not registry entries
/// (governance mode, egress strictness, audit protection). Every registry value validates against the registry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Preset {
    /// The name `--preset` takes.
    pub id: &'static str,
    /// Other names the same preset answers to (the configuration model's `local-dev`, `single-team`, `shared-production`).
    pub aliases: &'static [&'static str],
    /// One line for a dropdown.
    pub summary: &'static str,
    /// `observe` records what a rule would have blocked and blocks nothing; `enforce` refuses.
    pub governance: &'static str,
    /// The compression level (O0-O3).
    pub level: &'static str,
    /// The `CC_DEPLOYMENT_MODE` the preset sets.
    pub mode: &'static str,
    /// Whether prompt and response content is captured (never, in any preset).
    pub content_capture: bool,
    /// The audit table is protected from UPDATE/DELETE/TRUNCATE by the application roles (`aq db audit-protect`).
    pub audit_protect: bool,
    /// `record` or `strict` (the egress tripwire refuses provider requests that bypassed a governed client).
    pub egress: &'static str,
    /// True when several people use it: needs a shared bind and an external database, never a loopback machine.
    pub shared: bool,
    /// More registry settings, `(name, value)`.
    pub values: &'static [(&'static str, &'static str)],
}

static PRESETS: [Preset; 4] = [
    Preset { id: "solo", aliases: &["local-dev"], summary: "One person on this machine: loopback, observe only, nothing blocked",
             governance: "observe", level: "O1", mode: "proxy", content_capture: false, audit_protect: false, egress: "record",
             shared: false, values: &[("CC_COMPLIANCE_FRAMEWORKS", "off")] },
    Preset { id: "team", aliases: &["single-team"], summary: "One team on a shared install: pilot in observe, both proxy and embedded",
             governance: "observe", level: "O1", mode: "hybrid", content_capture: false, audit_protect: false, egress: "record",
             shared: true, values: &[("CC_COMPLIANCE_FRAMEWORKS", "off")] },
    Preset { id: "org", aliases: &["shared-production"], summary: "A whole organisation: shared install, observe first, every surface visible",
             governance: "observe", level: "O1", mode: "hybrid", content_capture: false, audit_protect: false, egress: "record",
             shared: true, values: &[("CC_COMPLIANCE_FRAMEWORKS", "on")] },
    Preset { id: "regulated", aliases: &[], summary: "Regulated: enforce, protected audit trail, strict egress",
             governance: "enforce", level: "O1", mode: "hybrid", content_capture: false, audit_protect: true, egress: "strict",
             shared: true, values: &[("CC_COMPLIANCE_FRAMEWORKS", "on")] },
];

/// The preset quickstart applies when none is named.
pub const DEFAULT_PRESET: &str = "solo";

/// The presets, in dropdown order.
pub fn presets() -> &'static [Preset] {
    &PRESETS
}

/// Every name `--preset` accepts: each id, then each alias.
pub fn preset_choices() -> Vec<&'static str> {
    let mut v: Vec<&'static str> = PRESETS.iter().map(|p| p.id).collect();
    v.extend(PRESETS.iter().flat_map(|p| p.aliases.iter().copied()));
    v
}

/// A preset by id or alias (case does not matter); anything else is refused with the choice list.
pub fn preset(id: &str) -> Result<Preset, String> {
    let want = id.trim().to_ascii_lowercase();
    PRESETS.iter().copied().find(|p| p.id == want || p.aliases.contains(&want.as_str())).ok_or_else(|| {
        format!("unknown preset {id:?}; choose one of {}", preset_choices().join(", "))
    })
}

/// The registry settings a preset sets: `CC_DEPLOYMENT_MODE` first, then its other values.
pub fn preset_settings(p: &Preset) -> Vec<(&'static str, String)> {
    let mut v = vec![("CC_DEPLOYMENT_MODE", p.mode.to_string())];
    v.extend(p.values.iter().map(|(n, val)| (*n, (*val).to_string())));
    v
}

/// The installation-level environment a preset sets (not registry entries): governance mode and egress strictness.
pub fn preset_env(p: &Preset) -> Vec<(&'static str, String)> {
    vec![("CC_GOVERNANCE_MODE", p.governance.to_string()), ("CC_EGRESS_STRICT", if p.egress == "strict" { "1" } else { "0" }.to_string())]
}

/// One line of the diff a preset shows before it is applied.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PresetChange {
    /// The setting's name.
    pub name: String,
    /// The current effective value; empty when none is known.
    pub from: String,
    /// The value the preset sets.
    pub to: String,
}

/// What applying the preset would change. `current` is the effective value of each setting by name (a name that is absent
/// reads as its registry default, or `""` for the installation-level ones). Only differing rows are returned.
pub fn preset_diff(p: &Preset, current: &[(String, String)]) -> Vec<PresetChange> {
    let now = |name: &str, fallback: &str| -> String {
        current.iter().find(|(n, _)| n == name).map(|(_, v)| v.clone()).unwrap_or_else(|| fallback.to_string())
    };
    let mut out = Vec::new();
    for (name, to) in preset_settings(p) {
        let from = now(name, find(name).map(|d| d.default).unwrap_or(""));
        if from != to {
            out.push(PresetChange { name: name.to_string(), from, to });
        }
    }
    for (name, to) in preset_env(p) {
        let from = now(name, if name == "CC_EGRESS_STRICT" { "0" } else { "" });
        if from != to {
            out.push(PresetChange { name: name.to_string(), from, to });
        }
    }
    out
}

/// A preset that cannot work on this machine: a shared preset (team, org, regulated) on a loopback-only bind or with the
/// embedded database. The answer names the reason and the way out, or None.
pub fn preset_guard(p: &Preset, loopback_only: bool, embedded_db: bool) -> Option<String> {
    if !p.shared {
        return None;
    }
    let mut why = Vec::new();
    if loopback_only {
        why.push("it is bound to loopback only (other people cannot reach it)");
    }
    if embedded_db {
        why.push("it uses the embedded database (one process, not shared or replicated)");
    }
    if why.is_empty() {
        return None;
    }
    Some(format!(
        "preset {} is for several people and cannot run here: {}. Use `--preset solo` for one machine, or run the shared install (Docker or Kubernetes, see docs/deploy) with an external Postgres and choose {} there",
        p.id, why.join(" and "), p.id
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deployment_mode_is_fixed_set() {
        let d = find("CC_DEPLOYMENT_MODE").unwrap();
        assert_eq!(d.default, "proxy");
        assert_eq!(d.kind, Kind::Choice(&crate::onboarding::MODES));
        for m in crate::onboarding::MODES {
            assert_eq!(validate("CC_DEPLOYMENT_MODE", m).unwrap(), m);
        }
        assert!(validate("CC_DEPLOYMENT_MODE", "mesh").is_err());
        assert!(validate("CC_DEPLOYMENT_MODE", "").is_err());
    }


    #[test]
    fn every_preset_validates_against_the_registry() {
        assert_eq!(presets().iter().map(|p| p.id).collect::<Vec<_>>(), ["solo", "team", "org", "regulated"]);
        for p in presets() {
            for (name, value) in preset_settings(p) {
                assert_eq!(validate(name, &value), Ok(value.clone()), "{} sets {name}={value}", p.id);
            }
            assert!(PRESET_GOVERNANCE.contains(&p.governance) && PRESET_EGRESS.contains(&p.egress), "{}", p.id);
            assert!(crate::onboarding::MODES.contains(&p.mode), "{}", p.id);
            assert!(!p.summary.is_empty());
            // the preset never captures content
            assert!(!p.content_capture);
        }
    }

    #[test]
    fn each_preset_sets_a_deployment_mode_and_regulated_is_strict() {
        let mode = |id: &str| preset(id).unwrap().mode;
        assert_eq!((mode("solo"), mode("team"), mode("org"), mode("regulated")), ("proxy", "hybrid", "hybrid", "hybrid"));
        assert_eq!(preset_settings(&preset("team").unwrap())[0], ("CC_DEPLOYMENT_MODE", "hybrid".to_string()));
        let r = preset("regulated").unwrap();
        assert_eq!((r.governance, r.audit_protect, r.egress), ("enforce", true, "strict"));
        assert!(preset_env(&r).contains(&("CC_EGRESS_STRICT", "1".to_string())));
        assert!(preset_env(&r).contains(&("CC_GOVERNANCE_MODE", "enforce".to_string())));
        for id in ["solo", "team", "org"] {
            let p = preset(id).unwrap();
            assert_eq!((p.governance, p.audit_protect, p.egress), ("observe", false, "record"), "{id}");
        }
    }

    #[test]
    fn aliases_resolve_and_unknown_is_refused_with_the_choice_list() {
        assert_eq!(preset("local-dev").unwrap().id, "solo");
        assert_eq!(preset("single-team").unwrap().id, "team");
        assert_eq!(preset("Shared-Production").unwrap().id, "org");
        let e = preset("enterprise").unwrap_err();
        for c in ["solo", "team", "org", "regulated", "local-dev", "single-team", "shared-production"] {
            assert!(e.contains(c), "{e}");
        }
        assert_eq!(preset_choices().len(), 7);
    }

    #[test]
    fn diff_lists_only_what_would_change() {
        let team = preset("team").unwrap();
        let d = preset_diff(&team, &[("CC_DEPLOYMENT_MODE".to_string(), "proxy".to_string())]);
        assert_eq!(d, vec![PresetChange { name: "CC_DEPLOYMENT_MODE".into(), from: "proxy".into(), to: "hybrid".into() },
                           PresetChange { name: "CC_GOVERNANCE_MODE".into(), from: "".into(), to: "observe".into() }]);
        let none = preset_diff(&preset("solo").unwrap(), &[("CC_GOVERNANCE_MODE".to_string(), "observe".to_string())]);
        assert!(none.is_empty(), "{none:?}");
        let reg = preset_diff(&preset("regulated").unwrap(), &[]);
        assert!(reg.iter().any(|c| c.name == "CC_EGRESS_STRICT" && c.from == "0" && c.to == "1"));
    }

    #[test]
    fn shared_presets_refuse_loopback_and_the_embedded_database() {
        let team = preset("team").unwrap();
        let why = preset_guard(&team, true, true).unwrap();
        assert!(why.contains("loopback") && why.contains("embedded database") && why.contains("--preset solo"), "{why}");
        assert!(preset_guard(&team, true, false).unwrap().contains("loopback"));
        assert!(preset_guard(&team, false, true).unwrap().contains("embedded database"));
        assert!(preset_guard(&team, false, false).is_none());
        for id in ["org", "regulated"] {
            assert!(preset_guard(&preset(id).unwrap(), true, true).is_some(), "{id}");
        }
        assert!(preset_guard(&preset("solo").unwrap(), true, true).is_none());
    }
    #[test]
    fn modern_ui_is_a_live_flag_off_by_default() {
        let d = find("CC_MODERN_UI").expect("registered");
        assert!(matches!(d.kind, Kind::Flag) && d.default == "off" && d.applies == Applies::Live && d.env == EnvRole::Default);
        assert_eq!(resolve("CC_MODERN_UI", None, None).value, "off");
        assert_eq!(validate("CC_MODERN_UI", "on"), Ok("on".to_string()));
        assert!(validate("CC_MODERN_UI", "yes").is_err());
        // the environment variable is only the default: a stored value wins
        assert_eq!(resolve("CC_MODERN_UI", Some("off"), Some("on")).value, "on");
        assert_eq!(resolve("CC_MODERN_UI", Some("on"), None).value, "on");
    }

    #[test]
    fn flag_accepts_on_off_only() {
        assert_eq!(validate("CC_ANOMALY", "on"), Ok("on".to_string()));
        assert!(validate("CC_ANOMALY", "yes").is_err());
    }

    #[test]
    fn int_range() {
        for bad in ["0", "721", "1.5", "abc"] {
            assert!(validate("CC_TOKEN_EXPIRY_HOURS", bad).is_err(), "{bad}");
        }
        assert_eq!(validate("CC_TOKEN_EXPIRY_HOURS", "24"), Ok("24".to_string()));
    }

    #[test]
    fn origins_rules() {
        assert!(validate("CC_DASHBOARD_CORS_ORIGINS", "*").is_err());
        assert!(validate("CC_DASHBOARD_CORS_ORIGINS", "example.com").is_err());
        let many = (0..21).map(|i| format!("https://a{i}.example")).collect::<Vec<_>>().join(",");
        assert!(validate("CC_DASHBOARD_CORS_ORIGINS", &many).is_err());
        assert_eq!(validate("CC_DASHBOARD_CORS_ORIGINS", "https://a.example, http://localhost:5173"),
                   Ok("https://a.example,http://localhost:5173".to_string()));
    }

    #[test]
    fn eval_and_clarity_settings() {
        assert!(validate("CC_EVAL_JUDGING_CEILING", "all").is_err());
        assert_eq!(validate("CC_EVAL_JUDGING_CEILING", "metadata"), Ok("metadata".to_string()));
        assert!(validate("CC_CLARITY_JUDGE_TIMEOUT_S", "5").is_err());
        assert_eq!(validate("CC_CLARITY_JUDGE_TIMEOUT_S", "120"), Ok("120".to_string()));
        assert!(validate("CC_CLARITY_JUDGE_MODEL", "").is_err());
        assert!(validate("CC_CLARITY_JUDGE_URL", "http://a,http://b").is_err());
        assert_eq!(resolve("CC_EVAL_JUDGING_CEILING", None, None).value, "content");
    }

    #[test]
    fn secrets_never_editable() {
        for n in ["CC_SECRET_KEY", "CC_DASHBOARD_READ_ONLY", "CC_DASHBOARD_HOST", "CC_PROXY_URL", "CC_METRICS_DSN"] {
            assert_eq!(validate(n, "x"), Err("not_editable".to_string()), "{n}");
        }
    }

    #[test]
    fn resolve_precedence() {
        let r = resolve("CC_PROXY_DEBUG", Some("off"), Some("on"));
        assert_eq!((r.value.as_str(), r.source, r.locked), ("off", "env var", true));
        let r = resolve("CC_PROXY_DEBUG", None, Some("on"));
        assert_eq!((r.value.as_str(), r.source, r.locked), ("on", "ui", false));
        let r = resolve("CC_TOKEN_EXPIRY_HOURS", Some(""), None);
        assert_eq!((r.value.as_str(), r.source, r.locked), ("24", "default", false));
    }

    #[test]
    fn ceiling_flag_off_forbids_on() {
        assert!(validate_with_env("CC_ANOMALY", "on", Some("off")).is_err());
        assert_eq!(validate_with_env("CC_ANOMALY", "off", Some("off")), Ok("off".to_string()));
        assert_eq!(validate_with_env("CC_ANOMALY", "on", Some("on")), Ok("on".to_string()));
        assert_eq!(validate_with_env("CC_ANOMALY", "on", None), Ok("on".to_string()));
        let r = resolve("CC_ANOMALY", Some("off"), Some("on"));
        assert_eq!((r.value.as_str(), r.locked), ("off", true));
        let r = resolve("CC_ANOMALY", Some("on"), Some("off"));
        assert_eq!((r.value.as_str(), r.source, r.locked), ("off", "ui", false));
        assert_eq!(resolve("CC_ANOMALY", Some("on"), None).value, "on");
        assert_eq!(resolve("CC_ANOMALY", None, None).value, "off");
    }

    #[test]
    fn interval_floor() {
        assert!(validate_with_env("CC_ANOMALY_INTERVAL_S", "60", Some("120")).is_err());
        assert_eq!(validate_with_env("CC_ANOMALY_INTERVAL_S", "600", Some("120")), Ok("600".to_string()));
        assert!(validate_with_env("CC_ANOMALY_INTERVAL_S", "29", None).is_err());
        assert!(validate_with_env("CC_ANOMALY_INTERVAL_S", "86401", None).is_err());
        assert_eq!(resolve("CC_ANOMALY_INTERVAL_S", Some("120"), Some("60")).value, "120");
        assert_eq!(resolve("CC_ANOMALY_INTERVAL_S", Some("120"), Some("600")).value, "600");
        assert_eq!(resolve("CC_ANOMALY_INTERVAL_S", None, None).value, "300");
    }

    #[test]
    fn webhook_rules() {
        let n = "CC_ANOMALY_WEBHOOK_URL";
        for bad in ["http://hooks.example.com/x", "https://user:pw@hooks.example.com/x", "https://localhost/x",
                    "https://127.0.0.1/x", "https://10.1.2.3/x", "https://192.168.0.5/x", "https://172.20.0.1/x",
                    "https://169.254.169.254/x", "https://[::1]/x", "https://[fd00::1]/x", "https://intranet/x",
                    "https://svc.internal/x", "https://2130706433/x", "https://a b.example.com/x", "https://"] {
            assert!(validate(n, bad).is_err(), "{bad}");
        }
        assert!(validate(n, "https://hooks.slack.com/services/T/B/x").is_ok());
        assert!(validate(n, "https://8.8.8.8:8443/x").is_ok());
    }

    #[test]
    fn webhook_masked_and_env_default() {
        assert_eq!(display("CC_ANOMALY_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/secret"), "https://hooks.slack.com/...");
        assert_eq!(display("CC_ANOMALY_WEBHOOK_URL", ""), "");
        assert_eq!(display("CC_ANOMALY_INTERVAL_S", "300"), "300");
        let r = resolve("CC_ANOMALY_WEBHOOK_URL", Some("https://a.example/x"), Some("https://b.example/y"));
        assert_eq!((r.value.as_str(), r.source, r.locked), ("https://b.example/y", "ui", false));
        let r = resolve("CC_ANOMALY_WEBHOOK_URL", Some("https://a.example/x"), None);
        assert_eq!((r.source, r.locked), ("env var", false));
    }

    #[test]
    fn escalate_zero_ok_and_lock_role() {
        assert_eq!(validate("CC_INCIDENT_ESCALATE_H", "0"), Ok("0".to_string()));
        assert!(validate("CC_INCIDENT_ESCALATE_H", "721").is_err());
        assert!(validate("CC_ANOMALY_WEBHOOK_KIND", "email").is_err());
        assert_eq!(validate_with_env("CC_TOKEN_EXPIRY_HOURS", "5", Some("24")), Err("locked".to_string()));
    }

    #[test]
    fn only_the_webhook_url_is_secret() {
        let secret: Vec<_> = registry().iter().filter(|d| d.secret).map(|d| d.name).collect();
        assert_eq!(secret, ["CC_ANOMALY_WEBHOOK_URL"]);
        assert!(is_secret("CC_ANOMALY_WEBHOOK_URL") && !is_secret("CC_ANOMALY") && !is_secret("nope"));
    }

    #[test]
    fn secret_seals_and_opens() {
        let (n, url, key) = ("CC_ANOMALY_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/tok", [7u8; 32]);
        let sealed = seal(n, url, Some(&key)).unwrap();
        assert!(sealed.starts_with("ccenc1:") && !sealed.contains("hooks.slack.com") && !sealed.contains("tok"));
        assert_ne!(sealed, seal(n, url, Some(&key)).unwrap(), "fresh nonce");
        assert_eq!(open(n, &sealed, Some(&key)), Ok(Opened { value: url.to_string(), legacy_plaintext: false }));
        assert_eq!(open(n, &sealed, Some(&[8u8; 32])), Err("cannot_decrypt".to_string()));
        assert_eq!(open(n, &sealed, None), Err("encryption_key_missing".to_string()));
    }

    #[test]
    fn secret_without_a_key_is_refused_not_stored_in_clear() {
        assert_eq!(seal("CC_ANOMALY_WEBHOOK_URL", "https://a.example/x", None), Err("encryption_key_missing".to_string()));
    }

    #[test]
    fn legacy_plaintext_reads_and_is_flagged() {
        let o = open("CC_ANOMALY_WEBHOOK_URL", "https://a.example/x", None).unwrap();
        assert_eq!((o.value.as_str(), o.legacy_plaintext), ("https://a.example/x", true));
    }

    #[test]
    fn non_secret_values_are_stored_as_is() {
        assert_eq!(seal("CC_ANOMALY", "on", None), Ok("on".to_string()));
        assert_eq!(open("CC_ANOMALY", "on", None), Ok(Opened { value: "on".to_string(), legacy_plaintext: false }));
    }
}
