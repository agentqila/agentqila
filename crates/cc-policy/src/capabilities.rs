//! The capabilities switchboard: everything optional in the product is a **capability** with a namespaced id
//! (`<kind>:<name>`), and one small section turns capabilities on or off.
//!
//! ```yaml
//! capabilities:
//!   preset: standard            # minimal | standard | full ; omit for today's behaviour (everything on)
//!   include: [provider:*, framework:langchain]
//!   exclude: [provider:deepseek, gateway:a2a, ui:topology]
//!   only: [provider:anthropic]  # shortcut: include these, exclude every other id of that kind
//! ```
//!
//! Rules (plan section 6): zero config changes nothing; `exclude` beats `include`; levels (install, org, workspace)
//! can only narrow, a lower level never re-adds what a higher one removed; safety controls (scan, redact, moderation,
//! guard, tool gate, budget, the audit record) are never addressable and a pattern naming one is refused at load
//! (`control_not_configurable`); a table that fails validation is refused whole, the previous good set stays in force
//! and the result is a content-free [`Audit`]. An excluded provider, framework or gateway is refused, never routed
//! around. A plugin is itself a capability (`plugin:<name>`) and can neither register a control nor change a verdict.
//!
//! The evaluator takes the three levels as inputs ([`Levels`]); where org and workspace settings come from is the
//! caller's business (shared mode, a later task).

use crate::providers;
use serde::Serialize;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::RwLock;

/// The schema name of a capabilities file (optional in a file).
pub const SCHEMA: &str = "cc.capabilities/1";
/// The environment variable naming the install-level file.
pub const ENV_FILE: &str = "CC_CAPABILITIES_FILE";
/// The key under which `CC_PROVIDERS_FILE` may carry the same section.
pub const PROVIDERS_FILE_KEY: &str = "capabilities";
/// Largest file read, bytes.
pub const MAX_FILE_BYTES: usize = 1 << 20;
/// Most patterns in one list.
pub const MAX_PATTERNS: usize = 256;
/// Most capability ids one plugin may declare.
pub const MAX_PLUGIN_IDS: usize = 64;

/// The capability kinds.
pub const KINDS: &[&str] = &["provider", "framework", "protocol", "gateway", "pass", "ui", "connector", "feature", "plugin"];
/// The levels, highest first. A lower level can only narrow what the ones before it allow.
pub const LEVELS: &[&str] = &["install", "org", "workspace"];

/// Names that are safety controls: never addressable by a capability id (any kind) and never declarable by a plugin.
/// The list is the profile registry's control list plus the audit record.
pub fn is_control_name(name: &str) -> bool {
    let n: String = name.to_ascii_lowercase().replace('-', "_");
    providers::CONTROLS.contains(&n.as_str()) || matches!(n.as_str(), "audit" | "audit_record" | "audit_log" | "control" | "controls")
}

/// Every control name, for tests and docs.
pub fn control_names() -> Vec<&'static str> {
    let mut v: Vec<&'static str> = providers::CONTROLS.to_vec();
    v.extend(["audit", "audit_record", "audit_log", "control"]);
    v
}

// ---- the registry of ids ----

/// How much of the product a preset keeps: `minimal` the core, `standard` the usual set, `full` everything.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Tier {
    /// In every preset.
    Minimal,
    /// In `standard` and `full`.
    Standard,
    /// In `full` only (experimental, developer tools, optional protocols).
    Full,
}

impl Tier {
    fn as_str(self) -> &'static str {
        match self { Tier::Minimal => "minimal", Tier::Standard => "standard", Tier::Full => "full" }
    }
}

/// One capability the code knows.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Entry {
    /// `<kind>:<name>`.
    pub id: String,
    /// The kind.
    pub kind: &'static str,
    /// The name part.
    pub name: String,
    /// A short label.
    pub title: String,
    /// The smallest preset that includes it.
    pub tier: Tier,
    /// Where the exclusion is enforced today (`proxy+embedded`, `attach`, ...), empty when it is only registered.
    pub enforced_at: String,
    /// Where the id comes from: `builtin`, `provider_table` or `plugin:<name>`.
    pub source: String,
}

const FRAMEWORKS: &[(&str, &str, &str)] = &[
    ("langchain", "LangChain / LangGraph", "attach (python, node)"),
    ("openai-agents", "OpenAI Agents SDK", "attach (python, node)"),
    ("claude-agent", "Claude Agent SDK", "attach (python, node)"),
    ("ai-sdk", "Vercel AI SDK", "attach (node)"),
    ("strands", "Strands Agents", "attach (python, node)"),
    ("crewai", "CrewAI", "attach (python)"),
    ("autogen", "AutoGen", "attach (python)"),
    ("adk", "Google ADK", "attach (python)"),
    ("semantic-kernel", "Semantic Kernel", "attach (python)"),
];
const PROTOCOLS: &[(&str, &str, &str)] = &[
    ("mcp", "Model Context Protocol", "gateway route"),
    ("a2a", "Agent2Agent protocol", "gateway route"),
];
const GATEWAYS: &[(&str, &str, &str)] = &[
    ("mcp", "MCP gateway", "proxy route"),
    ("a2a", "A2A gateway", "proxy route"),
    ("portkey", "Portkey gateway config", "dashboard api"),
    ("litellm", "LiteLLM gateway config", "dashboard api"),
];
/// Compression and analysis passes of the default schedule (`cc-middleend`), with the tier they sit on.
const PASSES: &[(&str, Tier)] = &[
    ("whitespace_norm", Tier::Minimal), ("structured_compact", Tier::Standard), ("exact_dedup", Tier::Minimal),
    ("cross_source_dedup", Tier::Standard), ("log_collapse", Tier::Standard), ("code_dedup", Tier::Standard),
    ("repetition_collapse", Tier::Standard), ("near_dedup", Tier::Standard), ("relevance_scorer", Tier::Standard),
    ("locality_reorder", Tier::Standard), ("slot_frame", Tier::Standard), ("prose_compact", Tier::Standard),
    ("textrank", Tier::Full), ("semantic", Tier::Full), ("structural_summary", Tier::Full), ("url_shortener", Tier::Full),
];
/// Dashboard pages (the first path segment of the app's page routes in `dashboard/src/App.jsx`; a test keeps the
/// two in step), with the tier they sit on.
const UI_PAGES: &[(&str, Tier)] = &[
    ("runs", Tier::Minimal), ("guard", Tier::Minimal), ("budget", Tier::Minimal), ("security", Tier::Minimal),
    ("traces", Tier::Minimal), ("alerts", Tier::Minimal), ("compliance", Tier::Standard), ("quality", Tier::Standard),
    ("topology", Tier::Standard), ("incidents", Tier::Standard), ("dictionary", Tier::Standard),
    ("lineage", Tier::Standard), ("changes", Tier::Standard), ("analytics", Tier::Standard),
    ("finsecops", Tier::Standard), ("compression", Tier::Standard), ("reliability", Tier::Standard),
    ("anomalies", Tier::Standard), ("insights", Tier::Standard), ("ab-tests", Tier::Full), ("ab-compare", Tier::Full),
    ("playground", Tier::Full), ("datasets", Tier::Full), ("debugger", Tier::Full), ("debug", Tier::Full),
    ("evaluation", Tier::Full), ("rogue", Tier::Full),
    ("connect", Tier::Standard), ("tool-decisions", Tier::Standard), ("attachments", Tier::Standard),
    ("approvals", Tier::Standard),
    // added when the coverage page (governance/coverage) and the system map reached the app without a row here;
    // the page-vs-route test caught the gap
    ("governance", Tier::Standard), ("system-map", Tier::Standard),   // system-map: the page is gone, its URL stays a redirect route to the Overview
];
/// Optional product features, each switchable on its own (`feature:<name>`): name, title, where it is enforced.
/// Safety controls are never features (D7): none of these changes a scan, redaction, moderation, guard, tool gate, budget
/// or audit verdict.
const FEATURES: &[(&str, &str, &str)] = &[
    ("compression-shadow", "Compression shadow recorder", "proxy (recorder lands with build-shadow)"),
    ("stale-truncate", "Stale tool-output truncation", "proxy request path"),
    ("cache-guard", "Cache guard", "proxy request path"),
    ("quality-monitor", "Quality monitor", "proxy background thread"),
    ("anomaly-detector", "Anomaly detector", "proxy background thread, dashboard api"),
    ("run-eta", "Run ETA", "dashboard api"),
    ("data-sources", "Data sources panel", "dashboard api"),
    ("path-label", "Path label and split", "dashboard api"),
];
/// Dashboard parts that are not pages of their own (a section or a panel): name, title. The page ids stay in
/// [`UI_PAGES`], which a test keeps in step with the app's routes.
const UI_PARTS: &[(&str, &str)] = &[
    ("sources", "Sources panel"), ("debug-setup", "Debug setup panel"), ("compression-reach", "What compression could touch"),
];
const CONNECTORS: &[(&str, &str)] = &[("databricks", "Databricks connector")];

/// The ids of the dashboard pages (kept in step with the app's routes by a test).
pub fn ui_pages() -> Vec<&'static str> { UI_PAGES.iter().map(|(n, _)| *n).collect() }

/// The ids a dashboard check may name: the pages and the parts.
pub fn ui_ids() -> Vec<&'static str> { UI_PAGES.iter().map(|(n, _)| *n).chain(UI_PARTS.iter().map(|(n, _)| *n)).collect() }

/// The names of the optional features.
pub fn feature_names() -> Vec<&'static str> { FEATURES.iter().map(|(n, _, _)| *n).collect() }

/// The names of the compression passes the registry knows.
pub fn pass_names() -> Vec<&'static str> { PASSES.iter().map(|(n, _)| *n).collect() }

fn builtin_tier(kind: &str, name: &str) -> Tier {
    match kind {
        "provider" => if matches!(name, "anthropic" | "openai" | "local") { Tier::Minimal } else { Tier::Standard },
        "pass" => PASSES.iter().find(|(n, _)| *n == name).map_or(Tier::Standard, |(_, t)| *t),
        "ui" => UI_PAGES.iter().find(|(n, _)| *n == name).map_or(Tier::Standard, |(_, t)| *t),
        "framework" | "feature" => Tier::Standard,
        "protocol" => if name == "mcp" { Tier::Standard } else { Tier::Full },
        "gateway" => if matches!(name, "mcp" | "litellm" | "portkey") { Tier::Standard } else { Tier::Full },
        _ => Tier::Full, // connector, plugin, anything a plugin declares
    }
}

fn entry(kind: &'static str, name: &str, title: &str, enforced_at: &str, source: &str) -> Entry {
    Entry { id: format!("{kind}:{name}"), kind, name: name.to_string(), title: title.to_string(), tier: builtin_tier(kind, name),
            enforced_at: enforced_at.to_string(), source: source.to_string() }
}

/// The ids the code itself defines (no providers: those come from the table in force, see [`all_entries`]).
pub fn builtin_entries() -> Vec<Entry> {
    let mut v = Vec::new();
    for (n, t, at) in FRAMEWORKS { v.push(entry("framework", n, t, at, "builtin")); }
    for (n, t, at) in PROTOCOLS { v.push(entry("protocol", n, t, at, "builtin")); }
    for (n, t, at) in GATEWAYS { v.push(entry("gateway", n, t, at, "builtin")); }
    for (n, _) in PASSES { v.push(entry("pass", n, n, "compile pipeline", "builtin")); }
    for (n, _) in UI_PAGES { v.push(entry("ui", n, n, "ui route", "builtin")); }
    for (n, t) in UI_PARTS { v.push(entry("ui", n, t, "ui route", "builtin")); }
    for (n, t, at) in FEATURES { v.push(entry("feature", n, t, at, "builtin")); }
    for (n, t) in CONNECTORS { v.push(entry("connector", n, t, "", "builtin")); }
    v
}

/// Every id: the code's own, one per provider profile in the table in force (so a new profile appears by itself),
/// `provider:local` (a host that cannot leave the machine and matches no profile) and the declared plugins.
pub fn all_entries() -> Vec<Entry> {
    let mut v: Vec<Entry> = providers::active().rows().map(|(p, s)| {
        let src = if s == providers::Source::Builtin { "builtin" } else { "provider_table" };
        entry("provider", &p.id, if p.name.is_empty() { &p.id } else { &p.name }, "proxy+embedded", src)
    }).collect();
    v.push(entry("provider", "local", "Hosts that cannot leave this machine and match no profile", "proxy+embedded", "builtin"));
    v.extend(builtin_entries());
    v.extend(plugin_entries());
    v
}

// ---- patterns, configs ----

/// One validated pattern: an exact kind and a name that may contain `*`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Pattern {
    raw: String,
    kind: String,
    name: String,
}

impl Pattern {
    /// True when the pattern has no `*`.
    pub fn is_exact(&self) -> bool { !self.name.contains('*') }
    /// True when `id` (`<kind>:<name>`) matches.
    pub fn matches(&self, id: &str) -> bool {
        match id.split_once(':') {
            Some((k, n)) => k == self.kind && glob(&self.name, n),
            None => false,
        }
    }
    /// The pattern text.
    pub fn as_str(&self) -> &str { &self.raw }
}

fn glob(p: &str, t: &str) -> bool {
    let (p, t) = (p.as_bytes(), t.as_bytes());
    let (mut pi, mut ti, mut star, mut mark) = (0, 0, None::<usize>, 0);
    while ti < t.len() {
        if pi < p.len() && p[pi] == b'*' {
            star = Some(pi);
            mark = ti;
            pi += 1;
        } else if pi < p.len() && p[pi] == t[ti] {
            pi += 1;
            ti += 1;
        } else if let Some(s) = star {
            pi = s + 1;
            mark += 1;
            ti = mark;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == b'*' { pi += 1; }
    pi == p.len()
}

fn parse_pattern(raw: &str) -> Result<Pattern, &'static str> {
    let lower = raw.trim().to_ascii_lowercase();
    if lower.is_empty() || lower.len() > 100 || !lower.is_ascii() {
        return Err("invalid_pattern");
    }
    let Some((kind, name)) = lower.split_once(':') else {
        return Err(if is_control_name(&lower) { "control_not_configurable" } else { "invalid_pattern" });
    };
    // dashboard pages share two names with controls (`guard`, `budget`): hiding a page governs nothing, so for `ui`
    // the name is checked against the page list, not the control list
    if kind == "control" || kind == "controls" || is_control_name(kind) || (kind != "ui" && is_control_name(name)) {
        return Err("control_not_configurable");
    }
    let kind_ok = KINDS.contains(&kind);
    let name_ok = !name.is_empty() && name.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-' | b'.' | b'*'));
    if !kind_ok {
        return Err("unknown_kind");
    }
    if !name_ok || raw.trim() != lower {
        return Err("invalid_pattern");
    }
    Ok(Pattern { raw: lower.clone(), kind: kind.to_string(), name: name.to_string() })
}

/// The presets.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Preset {
    /// The core only.
    Minimal,
    /// The usual set.
    Standard,
    /// Everything.
    Full,
}

impl Preset {
    fn parse(s: &str) -> Option<Preset> {
        match s { "minimal" => Some(Preset::Minimal), "standard" => Some(Preset::Standard), "full" => Some(Preset::Full), _ => None }
    }
    fn includes(self, t: Tier) -> bool {
        match self { Preset::Minimal => t == Tier::Minimal, Preset::Standard => t <= Tier::Standard, Preset::Full => true }
    }
}

/// One level's section.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Config {
    preset: Option<Preset>,
    include: Vec<Pattern>,
    exclude: Vec<Pattern>,
    only: Vec<Pattern>,
}

/// The three levels. `None`: the level sets nothing.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Levels {
    /// The install file (`CC_CAPABILITIES_FILE`, the `capabilities:` key of `CC_PROVIDERS_FILE`).
    pub install: Option<Config>,
    /// The organisation (shared mode).
    pub org: Option<Config>,
    /// The workspace (shared mode).
    pub workspace: Option<Config>,
}

impl Levels {
    fn get(&self, level: &str) -> Option<&Config> {
        match level { "install" => self.install.as_ref(), "org" => self.org.as_ref(), "workspace" => self.workspace.as_ref(), _ => None }
    }
    fn set(&mut self, level: &str, c: Option<Config>) {
        match level { "install" => self.install = c, "org" => self.org = c, "workspace" => self.workspace = c, _ => {} }
    }
    fn is_empty(&self) -> bool { self.install.is_none() && self.org.is_none() && self.workspace.is_none() }
}

/// One reason a section was refused. Content-free: a fixed code, a fixed level and list name, an index.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Issue {
    /// `control_not_configurable`, `unknown_kind`, `invalid_pattern`, `duplicate_entry`, `readd_refused`, `bad_preset`,
    /// `unknown_field`, `bad_shape`, `unparseable`, `file_unreadable`, `file_too_large`, `too_many_patterns`,
    /// `bad_schema`, `bad_level`.
    pub code: &'static str,
    /// `install`, `org` or `workspace`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub level: Option<&'static str>,
    /// `preset`, `include`, `exclude` or `only`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub list: Option<&'static str>,
    /// Index of the pattern in its list.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub index: Option<usize>,
}

/// The result of an offer: what the caller may log. No pattern text, no values.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Audit {
    /// True when the section was accepted and is in force.
    pub ok: bool,
    /// `capabilities` or `plugin`.
    pub source: &'static str,
    /// Levels in force after the offer (those that set anything).
    pub levels: Vec<&'static str>,
    /// Why it was refused.
    pub issues: Vec<Issue>,
}

impl Audit {
    /// The audit as JSON text.
    pub fn to_json(&self) -> String { serde_json::to_string(self).unwrap_or_else(|_| "{}".to_string()) }
}

fn level_name(l: &str) -> Option<&'static str> { LEVELS.iter().copied().find(|x| *x == l) }

fn issue(code: &'static str, level: Option<&str>, list: Option<&'static str>, index: Option<usize>) -> Issue {
    Issue { code, level: level.and_then(level_name), list, index }
}

/// Parses one level's section from JSON. Any issue refuses the whole section.
pub fn parse_config(level: &str, v: &Value) -> Result<Config, Vec<Issue>> {
    let Some(m) = v.as_object() else { return Err(vec![issue("bad_shape", Some(level), None, None)]) };
    let mut issues = Vec::new();
    let mut cfg = Config::default();
    for (k, val) in m {
        match k.as_str() {
            "schema" if val.as_str() == Some(SCHEMA) => {}
            "schema" => issues.push(issue("bad_schema", Some(level), None, None)),
            "preset" => match val.as_str().and_then(Preset::parse) {
                Some(p) => cfg.preset = Some(p),
                None => issues.push(issue("bad_preset", Some(level), Some("preset"), None)),
            },
            "include" | "exclude" | "only" => {
                let list: &'static str = match k.as_str() { "include" => "include", "exclude" => "exclude", _ => "only" };
                let Some(arr) = val.as_array() else {
                    issues.push(issue("bad_shape", Some(level), Some(list), None));
                    continue;
                };
                if arr.len() > MAX_PATTERNS {
                    issues.push(issue("too_many_patterns", Some(level), Some(list), None));
                    continue;
                }
                let mut seen = BTreeSet::new();
                let mut out = Vec::new();
                for (i, item) in arr.iter().enumerate() {
                    match item.as_str().map(parse_pattern) {
                        Some(Ok(p)) => {
                            if !seen.insert(p.raw.clone()) {
                                issues.push(issue("duplicate_entry", Some(level), Some(list), Some(i)));
                            }
                            out.push(p);
                        }
                        Some(Err(code)) => issues.push(issue(code, Some(level), Some(list), Some(i))),
                        None => issues.push(issue("invalid_pattern", Some(level), Some(list), Some(i))),
                    }
                }
                match list { "include" => cfg.include = out, "exclude" => cfg.exclude = out, _ => cfg.only = out }
            }
            other => {
                let code = if is_control_name(other) { "control_not_configurable" } else { "unknown_field" };
                issues.push(issue(code, Some(level), None, None));
            }
        }
    }
    if issues.is_empty() { Ok(cfg) } else { Err(issues) }
}

// ---- evaluation ----

/// The decision for one id.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Decision {
    /// The id asked about.
    pub id: String,
    /// On or off.
    pub enabled: bool,
    /// The level that decided: `install`, `org`, `workspace`, or `default` when no level said anything.
    pub level: &'static str,
    /// The rule: `default`, `preset`, `only`, `include`, `exclude` or `plugin` (the plugin that declares the id is off).
    pub rule: &'static str,
    /// The pattern that matched (a rule that is a list), or the plugin id for rule `plugin`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pattern: Option<String>,
}

fn tier_of(id: &str) -> Tier {
    match id.split_once(':') { Some((k, n)) => builtin_tier(k, n), None => Tier::Full }
}

fn level_verdict(cfg: &Config, id: &str) -> (bool, &'static str, Option<String>) {
    let mut state: (bool, &'static str, Option<String>) = (true, "default", None);
    if let Some(p) = cfg.preset {
        state = (p.includes(tier_of(id)), "preset", None);
    }
    let kind = id.split_once(':').map_or("", |(k, _)| k);
    if cfg.only.iter().any(|p| p.kind == kind) {
        state = match cfg.only.iter().find(|p| p.matches(id)) {
            Some(p) => (true, "only", Some(p.raw.clone())),
            None => (false, "only", None),
        };
    }
    if let Some(p) = cfg.include.iter().find(|p| p.matches(id)) {
        state = (true, "include", Some(p.raw.clone()));
    }
    if let Some(p) = cfg.exclude.iter().find(|p| p.matches(id)) {
        state = (false, "exclude", Some(p.raw.clone()));
    }
    state
}

fn decide_levels(levels: &Levels, id: &str) -> Decision {
    let mut decided: (&'static str, &'static str, Option<String>) = ("default", "default", None);
    for l in LEVELS {
        let Some(cfg) = levels.get(l) else { continue };
        let (on, rule, pat) = level_verdict(cfg, id);
        if !on {
            return Decision { id: id.to_string(), enabled: false, level: l, rule, pattern: pat };
        }
        if rule != "default" {
            decided = (l, rule, pat);
        }
    }
    Decision { id: id.to_string(), enabled: true, level: decided.0, rule: decided.1, pattern: decided.2 }
}

pub(crate) fn decide_with(levels: &Levels, plugins: &BTreeMap<String, Vec<String>>, id: &str) -> Decision {
    let d = decide_levels(levels, id);
    if !d.enabled {
        return d;
    }
    // an id a plugin declares is off when the plugin is off
    if let Some(owner) = plugins.iter().find(|(_, ids)| ids.iter().any(|i| i == id)).map(|(n, _)| n) {
        let pid = format!("plugin:{owner}");
        let pd = decide_levels(levels, &pid);
        if !pd.enabled {
            return Decision { id: id.to_string(), enabled: false, level: pd.level, rule: "plugin", pattern: Some(pid) };
        }
    }
    d
}

/// Checks the levels together: each section is valid (done at parse) and no lower level re-adds, by an exact id in
/// `include` or `only`, what a higher level turned off.
pub fn validate_levels(levels: &Levels) -> Vec<Issue> {
    let mut issues = Vec::new();
    for (i, l) in LEVELS.iter().enumerate().skip(1) {
        let Some(cfg) = levels.get(l) else { continue };
        let mut above = Levels::default();
        for h in &LEVELS[..i] {
            above.set(h, levels.get(h).cloned());
        }
        for (list, pats) in [("include", &cfg.include), ("only", &cfg.only)] {
            for (idx, p) in pats.iter().enumerate() {
                if p.is_exact() && !above.is_empty() && !decide_levels(&above, p.as_str()).enabled {
                    issues.push(issue("readd_refused", Some(l), Some(if list == "include" { "include" } else { "only" }), Some(idx)));
                }
            }
        }
    }
    issues
}

fn audit_of(levels: &Levels, source: &'static str, issues: Vec<Issue>) -> Audit {
    Audit { ok: issues.is_empty(), source, levels: LEVELS.iter().copied().filter(|l| levels.get(l).is_some()).collect(), issues }
}

/// Parses `{"install": {...}, "org": {...}, "workspace": {...}}` (each optional) into [`Levels`] and validates it.
pub fn levels_from_json(v: &Value) -> Result<Levels, Vec<Issue>> {
    let Some(m) = v.as_object() else { return Err(vec![issue("bad_shape", None, None, None)]) };
    let mut levels = Levels::default();
    let mut issues = Vec::new();
    for (k, val) in m {
        let Some(l) = level_name(k) else {
            issues.push(issue("bad_level", None, None, None));
            continue;
        };
        if val.is_null() {
            continue;
        }
        match parse_config(l, val) {
            Ok(c) => levels.set(l, Some(c)),
            Err(mut is) => issues.append(&mut is),
        }
    }
    if issues.is_empty() {
        issues = validate_levels(&levels);
    }
    if issues.is_empty() { Ok(levels) } else { Err(issues) }
}

/// Stateless: the decisions for `ids` under `levels` (JSON as [`levels_from_json`]), no plugins. The shape the
/// conformance fixture is written in: `{"ok", "audit", "decisions": {id: {enabled, level, rule, pattern?}}}`.
pub fn evaluate_json(levels_json: &str, ids_json: &str) -> String {
    let v: Value = match serde_json::from_str(levels_json) {
        Ok(v) => v,
        Err(_) => return json!({"ok": false, "audit": Audit { ok: false, source: "capabilities", levels: vec![], issues: vec![issue("unparseable", None, None, None)] }, "decisions": {}}).to_string(),
    };
    match levels_from_json(&v) {
        Err(issues) => json!({"ok": false, "audit": Audit { ok: false, source: "capabilities", levels: vec![], issues }, "decisions": {}}).to_string(),
        Ok(levels) => {
            let ids: Vec<String> = serde_json::from_str(ids_json).unwrap_or_default();
            let mut out = Map::new();
            for id in ids {
                let d = decide_with(&levels, &BTreeMap::new(), &id);
                out.insert(id, serde_json::to_value(&d).unwrap_or(Value::Null));
            }
            json!({"ok": true, "audit": audit_of(&levels, "capabilities", vec![]), "decisions": out}).to_string()
        }
    }
}

// ---- text and files ----

fn parse_text(text: &str) -> Result<Value, Issue> {
    if text.len() > MAX_FILE_BYTES {
        return Err(issue("file_too_large", None, None, None));
    }
    if let Ok(v) = serde_json::from_str::<Value>(text) {
        return Ok(v);
    }
    serde_yaml::from_str::<Value>(text).map_err(|_| issue("unparseable", None, None, None))
}

/// The section inside a document: the `capabilities:` key when the document has one (a provider file, a whole
/// settings file), else the document itself (a file that is the section).
fn section_of(doc: Value) -> Option<Value> {
    match doc {
        Value::Object(mut m) if m.contains_key(PROVIDERS_FILE_KEY) => m.remove(PROVIDERS_FILE_KEY),
        Value::Object(m) if m.contains_key("schema") && m.get("schema").and_then(Value::as_str) == Some(providers::SCHEMA) => None,
        other => Some(other),
    }
}

fn read_file(path: &str) -> Result<String, Issue> {
    let meta = std::fs::metadata(path).map_err(|_| issue("file_unreadable", None, None, None))?;
    if meta.len() as usize > MAX_FILE_BYTES {
        return Err(issue("file_too_large", None, None, None));
    }
    std::fs::read_to_string(path).map_err(|_| issue("file_unreadable", None, None, None))
}

fn merge(a: Config, b: Config) -> Config {
    Config {
        preset: a.preset.or(b.preset),
        include: a.include.into_iter().chain(b.include).collect(),
        exclude: a.exclude.into_iter().chain(b.exclude).collect(),
        only: a.only.into_iter().chain(b.only).collect(),
    }
}

// ---- the active state ----

struct State {
    levels: Levels,
    plugins: BTreeMap<String, Vec<String>>,
    plugin_titles: BTreeMap<String, Vec<(String, String)>>,
    audit: Option<Audit>,
}

static STATE: RwLock<Option<State>> = RwLock::new(None);

fn startup() -> State {
    let mut install: Option<Config> = None;
    let mut audit: Option<Audit> = None;
    let mut sources: Vec<(String, bool)> = Vec::new();
    if let Some(p) = std::env::var(providers::ENV_FILE).ok().filter(|p| !p.trim().is_empty()) {
        sources.push((p, true));
    }
    if let Some(p) = std::env::var(ENV_FILE).ok().filter(|p| !p.trim().is_empty()) {
        sources.push((p, false));
    }
    for (path, from_providers) in sources {
        let r = read_file(&path).and_then(|t| parse_text(&t)).and_then(|doc| {
            let sec = if from_providers { match doc { Value::Object(mut m) => m.remove(PROVIDERS_FILE_KEY), _ => None } } else { section_of(doc) };
            match sec {
                None => Ok(None),
                Some(v) => parse_config("install", &v).map(Some).map_err(|mut is| is.remove(0)),
            }
        });
        match r {
            Ok(None) => {}
            Ok(Some(c)) => install = Some(match install.take() { Some(prev) => merge(c, prev), None => c }),
            Err(i) => {
                // a bad file: nothing from it is in force (fail closed to zero config would widen; keep what parsed)
                audit = Some(Audit { ok: false, source: "capabilities", levels: vec![], issues: vec![i] });
            }
        }
    }
    let levels = Levels { install, org: None, workspace: None };
    if audit.is_none() && !levels.is_empty() {
        audit = Some(audit_of(&levels, "capabilities", vec![]));
    }
    State { levels, plugins: BTreeMap::new(), plugin_titles: BTreeMap::new(), audit }
}

fn with_state<R>(f: impl FnOnce(&mut State) -> R) -> R {
    let mut w = STATE.write().unwrap_or_else(|e| e.into_inner());
    f(w.get_or_insert_with(startup))
}

fn read_state<R>(f: impl FnOnce(&State) -> R) -> R {
    {
        let r = STATE.read().unwrap_or_else(|e| e.into_inner());
        if let Some(s) = r.as_ref() {
            return f(s);
        }
    }
    with_state(|s| f(s))
}

/// Offers one level's section as JSON or YAML text (a section, or a document with a `capabilities:` key). Accepted:
/// it replaces that level and everything else stays. Refused: the previous set stays. The audit is kept for
/// [`last_audit`].
pub fn load(level: &str, text: &str) -> Audit {
    let Some(lv) = level_name(level) else {
        return Audit { ok: false, source: "capabilities", levels: vec![], issues: vec![issue("bad_level", None, None, None)] };
    };
    with_state(|st| {
        let parsed = parse_text(text).map_err(|i| vec![i]).and_then(|doc| match section_of(doc) {
            None => Ok(None),
            Some(v) => parse_config(lv, &v).map(Some),
        });
        let result = parsed.and_then(|cfg| {
            let mut next = st.levels.clone();
            next.set(lv, cfg);
            let issues = validate_levels(&next);
            if issues.is_empty() { Ok(next) } else { Err(issues) }
        });
        let audit = match result {
            Ok(next) => {
                st.levels = next;
                audit_of(&st.levels, "capabilities", vec![])
            }
            Err(issues) => audit_of(&st.levels, "capabilities", issues),
        };
        st.audit = Some(audit.clone());
        audit
    })
}

/// [`load`] from a file.
pub fn load_file(level: &str, path: &str) -> Audit {
    match read_file(path) {
        Ok(t) => load(level, &t),
        Err(i) => with_state(|st| {
            let a = audit_of(&st.levels, "capabilities", vec![i]);
            st.audit = Some(a.clone());
            a
        }),
    }
}

/// Offers all three levels at once (the way shared mode will feed them): `{"install", "org", "workspace"}`.
pub fn set_levels(json_text: &str) -> Audit {
    with_state(|st| {
        let r = serde_json::from_str::<Value>(json_text).map_err(|_| vec![issue("unparseable", None, None, None)]).and_then(|v| levels_from_json(&v));
        let a = match r {
            Ok(l) => {
                st.levels = l;
                audit_of(&st.levels, "capabilities", vec![])
            }
            Err(is) => audit_of(&st.levels, "capabilities", is),
        };
        st.audit = Some(a.clone());
        a
    })
}

/// Clears one level.
pub fn clear(level: &str) {
    with_state(|st| st.levels.set(level, None));
}

/// Back to zero config and no plugins, ignoring the environment files (tests).
pub fn reset() {
    *STATE.write().unwrap_or_else(|e| e.into_inner()) =
        Some(State { levels: Levels::default(), plugins: BTreeMap::new(), plugin_titles: BTreeMap::new(), audit: None });
}

/// The audit of the last offer, `None` before any.
pub fn last_audit() -> Option<Audit> {
    read_state(|s| s.audit.clone())
}

// ---- plugins ----

fn plugin_entries() -> Vec<Entry> {
    read_state(|s| {
        let mut v = Vec::new();
        for (name, ids) in &s.plugin_titles {
            v.push(entry("plugin", name, name, "discovery", &format!("plugin:{name}")));
            for (id, title) in ids {
                if let Some((k, n)) = id.split_once(':') {
                    if let Some(kind) = KINDS.iter().copied().find(|x| *x == k) {
                        v.push(entry(kind, n, title, "", &format!("plugin:{name}")));
                    }
                }
            }
        }
        v
    })
}

fn plugin_name_ok(n: &str) -> bool {
    let b = n.as_bytes();
    !b.is_empty() && b.len() <= 40 && b[0].is_ascii_lowercase() && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-'))
}

/// Registers a plugin from its manifest (`{"name", "version"?, "capabilities": [id | {"id", "title"?}]}`; data only).
/// The plugin becomes `plugin:<name>`; its ids are off when it is. Refused whole (nothing registered) when: the name
/// is malformed, an id names a control (`control_not_configurable`), is not an exact `<kind>:<name>` of a kind a
/// plugin may add (everything but `provider` and `plugin`: `kind_not_allowed`), collides with a built-in or another
/// plugin's id (`id_collision`), or the manifest has any other field (`unknown_field`: a plugin has nowhere to put a
/// control or a verdict).
pub fn register_plugin(manifest_json: &str) -> Audit {
    let refuse = |code: &'static str| Audit { ok: false, source: "plugin", levels: vec![], issues: vec![issue(code, None, None, None)] };
    let Ok(v) = serde_json::from_str::<Value>(manifest_json) else { return refuse("unparseable") };
    let Some(m) = v.as_object() else { return refuse("bad_shape") };
    let mut issues: Vec<Issue> = Vec::new();
    let mut codes: Vec<&'static str> = Vec::new();
    for k in m.keys() {
        if !matches!(k.as_str(), "name" | "version" | "capabilities") {
            codes.push(if is_control_name(k) { "control_not_configurable" } else { "unknown_field" });
        }
    }
    let name = m.get("name").and_then(Value::as_str).unwrap_or("");
    if !plugin_name_ok(name) {
        codes.push("invalid_pattern");
    } else if is_control_name(name) {
        codes.push("control_not_configurable");
    }
    if m.get("version").is_some_and(|x| !x.is_string() || x.as_str().map_or(0, str::len) > 40) {
        codes.push("bad_shape");
    }
    let mut ids: Vec<(String, String)> = Vec::new();
    match m.get("capabilities") {
        None => {}
        Some(Value::Array(a)) if a.len() <= MAX_PLUGIN_IDS => {
            let taken: BTreeSet<String> = builtin_entries().into_iter().map(|e| e.id).chain(providers::active().rows().map(|(p, _)| format!("provider:{}", p.id))).collect();
            let others: BTreeSet<String> = read_state(|s| s.plugins.iter().filter(|(n, _)| n.as_str() != name).flat_map(|(_, i)| i.clone()).collect());
            for item in a {
                let (id, title) = match item {
                    Value::String(s) => (s.as_str(), s.as_str()),
                    Value::Object(o) => {
                        if o.keys().any(|k| k != "id" && k != "title") {
                            codes.push(if o.keys().any(|k| is_control_name(k)) { "control_not_configurable" } else { "unknown_field" });
                        }
                        (o.get("id").and_then(Value::as_str).unwrap_or(""), o.get("title").and_then(Value::as_str).unwrap_or(o.get("id").and_then(Value::as_str).unwrap_or("")))
                    }
                    _ => ("", ""),
                };
                match parse_pattern(id) {
                    Ok(p) if p.is_exact() && p.raw == id => {
                        if p.kind == "provider" || p.kind == "plugin" {
                            codes.push("kind_not_allowed");
                        } else if taken.contains(&p.raw) || others.contains(&p.raw) || ids.iter().any(|(i, _)| *i == p.raw) {
                            codes.push("id_collision");
                        } else {
                            ids.push((p.raw.clone(), title.chars().take(80).collect()));
                        }
                    }
                    Ok(_) => codes.push("invalid_pattern"),
                    Err(code) => codes.push(code),
                }
            }
        }
        Some(_) => codes.push("bad_shape"),
    }
    for c in codes {
        issues.push(issue(c, None, None, None));
    }
    if !issues.is_empty() {
        return Audit { ok: false, source: "plugin", levels: vec![], issues };
    }
    with_state(|st| {
        st.plugins.insert(name.to_string(), ids.iter().map(|(i, _)| i.clone()).collect());
        st.plugin_titles.insert(name.to_string(), ids);
    });
    Audit { ok: true, source: "plugin", levels: vec![], issues: vec![] }
}

// ---- asking ----

/// The levels in force (a copy).
pub fn active_levels() -> Levels {
    read_state(|s| s.levels.clone())
}

/// The decision for `id` under the levels in force.
pub fn decide(id: &str) -> Decision {
    read_state(|s| decide_with(&s.levels, &s.plugins, &id.to_ascii_lowercase()))
}

/// A refusal: the code to answer, the id, and who decided.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Refusal {
    /// `provider_excluded` for a provider, `capability_excluded` for everything else.
    pub code: &'static str,
    /// The capability id.
    pub capability: String,
    /// The deciding level.
    pub level: &'static str,
    /// The rule.
    pub rule: &'static str,
}

impl Refusal {
    /// As JSON text.
    pub fn to_json(&self) -> String { serde_json::to_string(self).unwrap_or_else(|_| "{}".to_string()) }
}

/// `None` when `id` is on, else the refusal.
pub fn check(id: &str) -> Option<Refusal> {
    let d = decide(id);
    if d.enabled {
        return None;
    }
    let code = if id.starts_with("provider:") { "provider_excluded" } else { "capability_excluded" };
    Some(Refusal { code, capability: d.id, level: d.level, rule: d.rule })
}

/// The id of the provider a target (URL or host) is: `provider:<profile id>`, or `provider:local` for a host that
/// cannot leave the machine and matches no profile. `None` for a disabled, unknown or invalid target (the profile
/// registry refuses those itself).
pub fn provider_id_of(target: &str) -> Option<String> {
    match providers::active().detect(target) {
        providers::Detect::Profile(p) => Some(format!("provider:{}", p.id)),
        providers::Detect::Local => Some("provider:local".to_string()),
        _ => None,
    }
}

/// The capability refusal for a call to `target`, `None` when the provider is on (or is not one the table lists:
/// `unsupported_provider` is [`providers::check_target`]'s). The one decision the proxy and both embedded wrappers carry.
pub fn check_provider_target(target: &str) -> Option<Refusal> {
    if !is_configured() {
        return None;
    }
    provider_id_of(target).and_then(|id| check(&id))
}

/// The id an integration name stands for: Node spells a few with a suffix (`langchain-js`, `claude-agent-ts`).
pub fn framework_id(integration: &str) -> String {
    let n = integration.trim().to_ascii_lowercase();
    let n = n.strip_suffix("-js").or_else(|| n.strip_suffix("-ts")).unwrap_or(&n);
    format!("framework:{n}")
}

/// The refusal for attaching the framework helper `integration`, `None` when it is on.
pub fn check_framework(integration: &str) -> Option<Refusal> {
    if !is_configured() {
        return None;
    }
    check(&framework_id(integration))
}

/// The refusal for the gateway `name` (`mcp`, `a2a`, `portkey`, `litellm`): the gateway's own id first, then the
/// protocol of the same name (excluding a protocol closes its gateway).
pub fn check_gateway(name: &str) -> Option<Refusal> {
    if !is_configured() {
        return None;
    }
    let n = name.trim().to_ascii_lowercase();
    check(&format!("gateway:{n}")).or_else(|| PROTOCOLS.iter().any(|(p, _, _)| *p == n).then(|| check(&format!("protocol:{n}"))).flatten())
}

/// The refusal for the dashboard page `name` (the first path segment of its route).
pub fn check_ui(name: &str) -> Option<Refusal> {
    if !is_configured() || !ui_ids().contains(&name) {
        return None;
    }
    check(&format!("ui:{name}"))
}

/// The refusal for the optional feature `name` (`stale-truncate`, `cache-guard`, ...), `None` when it is on or unknown.
pub fn check_feature(name: &str) -> Option<Refusal> {
    if !is_configured() || !FEATURES.iter().any(|(n, _, _)| *n == name) {
        return None;
    }
    check(&format!("feature:{name}"))
}

/// The refusal for the connector `kind`.
pub fn check_connector(kind: &str) -> Option<Refusal> {
    if !is_configured() {
        return None;
    }
    check(&format!("connector:{}", kind.trim().to_ascii_lowercase()))
}

/// The names of the compression passes that are off (for the compile schedule). Empty at zero config.
pub fn excluded_passes() -> Vec<String> {
    if !is_configured() {
        return vec![];
    }
    PASSES.iter().filter(|(n, _)| !decide(&format!("pass:{n}")).enabled).map(|(n, _)| n.to_string()).collect()
}

/// True when any level sets anything (the fast path of every check: zero config returns at once).
pub fn is_configured() -> bool {
    read_state(|s| !s.levels.is_empty() || !s.plugins.is_empty())
}

/// One row per id: `{"id", "kind", "name", "title", "tier", "enforced_at", "source", "enabled", "level", "rule",
/// "pattern"?}`, in kind then id order.
pub fn list_json() -> String {
    let mut rows: Vec<Value> = Vec::new();
    let mut es = all_entries();
    es.sort_by(|a, b| (KINDS.iter().position(|k| *k == a.kind), &a.id).cmp(&(KINDS.iter().position(|k| *k == b.kind), &b.id)));
    for e in es {
        let d = decide(&e.id);
        let mut v = serde_json::to_value(&e).unwrap_or(Value::Null);
        v["tier"] = json!(e.tier.as_str());
        v["enforced"] = json!(!e.enforced_at.is_empty());
        v["enabled"] = json!(d.enabled);
        v["level"] = json!(d.level);
        v["rule"] = json!(d.rule);
        if let Some(p) = d.pattern {
            v["pattern"] = json!(p);
        }
        rows.push(v);
    }
    json!({"schema": SCHEMA, "capabilities": rows}).to_string()
}

/// The decision for `id` with the entry it names, as JSON: `{"id", "known", "enabled", "level", "rule", "pattern"?,
/// "entry"?, "why"}`. `why` is one plain sentence naming the deciding level and rule.
pub fn explain_json(id: &str) -> String {
    let id = id.trim().to_ascii_lowercase();
    if let Err(code) = parse_pattern(&id).and_then(|p| if p.is_exact() { Ok(p) } else { Err("invalid_pattern") }) {
        return json!({"id": id.chars().take(100).collect::<String>(), "known": false, "error": code}).to_string();
    }
    let d = decide(&id);
    let ent = all_entries().into_iter().find(|e| e.id == id);
    let how = match (d.rule, &d.pattern) {
        ("default", _) => "nothing set it, so it keeps today's behaviour".to_string(),
        ("plugin", Some(p)) => format!("the plugin that declares it is off ({p})"),
        (r, Some(p)) => format!("{r} rule `{p}`"),
        (r, None) => format!("the {r} rule"),
    };
    let why = if d.level == "default" { format!("{} (on): {how}", id) } else {
        format!("{} ({}) at the {} level: {how}", id, if d.enabled { "on" } else { "off" }, d.level)
    };
    let mut v = json!({"id": id, "known": ent.is_some(), "enabled": d.enabled, "level": d.level, "rule": d.rule, "why": why});
    if let Some(p) = d.pattern {
        v["pattern"] = json!(p);
    }
    if let Some(e) = ent {
        let mut ev = serde_json::to_value(&e).unwrap_or(Value::Null);
        ev["tier"] = json!(e.tier.as_str());
        v["entry"] = ev;
    }
    v.to_string()
}

/// One lock for the process-wide tables (providers and capabilities) in unit tests.
#[cfg(test)]
pub(crate) static TEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

#[cfg(test)]
#[path = "capabilities_tests.rs"]
mod tests;
