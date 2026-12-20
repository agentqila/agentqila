//! The Feature Map: ONE table that the other mechanisms read (plan 2026-11-22 ecosystem-and-feature-control, section 3).
//!
//! It extends what exists and adds no sixth mechanism: a row joins a `cc_safety::features` catalog row (plain-words
//! on/off/cost), `cc_safety::instance_settings` registry names (`settings`, `flag`, `kill_switch`), a
//! `capabilities` id (`<kind>:<name>`), the dashboard nav keys and the API route prefixes the feature owns.
//!
//! [`feature_state`] answers `{available, enabled, allowed, reason}` for one row; it is pure and clock-free. Editions
//! are two: `community` (free, everything on today) and `enterprise`. The edition a row sits in is DATA; it only
//! affects the answer when the caller sets `enforce_edition` (not set anywhere yet: community equals today). Safety
//! controls (guards, the audit record, security fixes) are never switchable: rows over them are `switchable: false`.
//!
//! Python is a thin caller: `map_json`, `state_json`, `explain_json`, `docs_markdown`.

use crate::capabilities::{self, Levels};
use cc_safety::{features as catalog, instance_settings as iset};
use serde::Serialize;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The editions, lowest first.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Edition {
    /// Free and open source; everything on today.
    Community,
    /// Paid: scale and compliance.
    Enterprise,
}

impl Edition {
    /// The lowercase word.
    pub fn as_str(self) -> &'static str {
        match self { Edition::Community => "community", Edition::Enterprise => "enterprise" }
    }
    /// Parses `community` or `enterprise`.
    pub fn parse(s: &str) -> Option<Edition> {
        match s.trim().to_ascii_lowercase().as_str() { "community" => Some(Edition::Community), "enterprise" => Some(Edition::Enterprise), _ => None }
    }
}

/// How a feature's own setting says it is on.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum OnWhen {
    /// A flag setting that reads on.
    Flag,
    /// A choice setting equal to this word.
    Equals(&'static str),
    /// A choice setting that is anything but this word.
    NotEquals(&'static str),
}

/// What kind of gate guards the feature.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Gate {
    /// Compiled in; always present.
    Build,
    /// Edition / entitlement decides.
    License,
    /// An instance setting or capability decides.
    Config,
    /// A role permission decides.
    Role,
}

/// One row of the map.
#[derive(Debug, Clone, Serialize)]
pub struct FeatureRow {
    /// Stable id (a `cc_safety::features` catalog id when the row is one of those).
    pub id: &'static str,
    /// Short name.
    pub name: &'static str,
    /// Pillar: Compression, Observability, FinOps, Evaluation, Comparison, SecOps, Compliance, Governance or Platform.
    pub category: &'static str,
    /// The edition the row belongs to.
    pub edition: Edition,
    /// Row ids that must be available and enabled for this one to be (acyclic).
    pub requires: &'static [&'static str],
    /// On or off in a fresh install (mirrors the registry default for a setting-backed row).
    pub default_on: bool,
    /// True when it spends money or changes enforcement; the Admin page asks for care.
    pub risky: bool,
    /// False for core pages and controls that are never switched off.
    pub switchable: bool,
    /// The setting (or capability) that stops it at once, when there is one.
    pub kill_switch: Option<&'static str>,
    /// Which kind of gate.
    pub gate: Gate,
    /// The registry setting that turns it on, and how.
    pub flag: Option<(&'static str, OnWhen)>,
    /// A `<kind>:<name>` capability id the evaluator can switch.
    pub capability: Option<&'static str>,
    /// The permission a caller needs to use it, when it is role-gated.
    pub permission: Option<&'static str>,
    /// True when it only exists in a shared install.
    pub shared_only: bool,
    /// NAV_PAGES keys the row owns.
    pub nav: &'static [&'static str],
    /// API route prefixes the row owns.
    pub routes: &'static [&'static str],
    /// Metric names the row owns.
    pub metrics: &'static [&'static str],
    /// Every registry setting the row owns.
    pub settings: &'static [&'static str],
    /// The level the row is set at: `organization` for every switchable feature (the organization admin owns the switch), `install`
    /// for the rows only the install may switch (never switchable below it: shown locked with the reason).
    pub set_at: &'static str,
    /// A SUGGESTED starting value for `override_at` (`none`, `department` or `workspace`). Shown by the UI as a hint only; never
    /// applied on its own.
    pub suggested_override: &'static str,
}

/// How far down an organization lets a feature be overridden (narrowed): the value, and the words the UI shows. The order is the rank.
pub const OVERRIDE_OPTIONS: &[(&str, &str)] = &[("none", "Not allowed"), ("department", "Departments"), ("workspace", "Departments and workspaces")];

/// The rank of an `override_at` word (none 0, department 1, workspace 2); an unknown word ranks as none.
pub fn override_rank(word: &str) -> u8 {
    OVERRIDE_OPTIONS.iter().position(|(v, _)| *v == word).unwrap_or(0) as u8
}

const fn const_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() { return false; }
    let mut i = 0;
    while i < a.len() {
        if a[i] != b[i] { return false; }
        i += 1;
    }
    true
}

const fn in_list(id: &str, list: &[&str]) -> bool {
    let mut i = 0;
    while i < list.len() {
        if const_eq(id, list[i]) { return true; }
        i += 1;
    }
    false
}

const INSTALL_SET: &[&str] = &["compression_pipeline", "runs_traces", "system_map", "control_tower", "debug_replay", "token_lifetime",
    "dashboard_cors", "proxy_debug", "modern_ui", "widget_dashboards", "telemetry_export", "connect_apps", "catalog_explorer"];
const SUGGEST_DEPARTMENT: &[&str] = &["judge_governance", "evaluation_judging", "cost_finops", "enforcement_coverage", "safety_overview"];
const SUGGEST_WORKSPACE: &[&str] = &["quality_monitor", "judges_rules", "prompt_clarity_judge", "async_eval_coverage", "shadow_runs", "comparison",
    "incident_detector", "workspace_settings"];

/// `install` for the rows only the install switches (owner decision 2026-11-24), `organization` for everything else.
const fn set_at_for(id: &str) -> &'static str {
    if in_list(id, INSTALL_SET) { "install" } else { "organization" }
}

/// The owner's suggested starting value for how far down a feature may be overridden; a hint, never applied on its own.
const fn suggested_for(id: &str) -> &'static str {
    if in_list(id, SUGGEST_DEPARTMENT) { "department" } else if in_list(id, SUGGEST_WORKSPACE) { "workspace" } else { "none" }
}

const NONE: &[&str] = &[];

const fn row(id: &'static str, name: &'static str, category: &'static str) -> FeatureRow {
    FeatureRow { id, name, category, edition: Edition::Community, requires: NONE, default_on: true, risky: false, switchable: true,
        kill_switch: None, gate: Gate::Config, flag: None, capability: None, permission: None, shared_only: false,
        nav: NONE, routes: NONE, metrics: NONE, settings: NONE, set_at: set_at_for(id), suggested_override: suggested_for(id) }
}

/// The nav keys of the dashboard (`NAV_PAGES` in `dashboard/src/ds/navLayout.js`; a Python test keeps them in step).
pub const NAV_KEYS: &[&str] = &[
    "overview", "control-tower", "runs", "incidents", "debug", "quality", "offline-eval", "compare", "guard", "cost", "audit", "coverage", "connect",
    "applications", "explore", "agents", "tools", "projects", "settings", "account",
];

static ROWS: &[FeatureRow] = &[
    // ---- Compression and Observability (the core value path: not switchable) ----
    FeatureRow { switchable: false, gate: Gate::Build, routes: &["/api/compression"], ..row("compression_pipeline", "Compression pipeline", "Compression") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["overview", "runs"], routes: &["/api/runs", "/api/spans", "/api/trace"],
        ..row("runs_traces", "Runs, traces and overview", "Observability") },
    FeatureRow { switchable: false, gate: Gate::Build, routes: &["/api/system"],
        ..row("system_map", "System map", "Observability") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["control-tower"], routes: &["/api/monitor"],
        ..row("control_tower", "Control tower", "Observability") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["debug"], routes: &["/api/breakpoints"],
        ..row("debug_replay", "Debug and replay", "Observability") },
    FeatureRow { default_on: false, gate: Gate::Config, flag: Some(("CC_ANOMALY", OnWhen::Flag)), capability: Some("feature:anomaly-detector"),
        nav: &["incidents"], routes: &["/api/incidents", "/api/anomaly"],
        settings: &["CC_ANOMALY", "CC_ANOMALY_INTERVAL_S", "CC_ANOMALY_WEBHOOK_URL", "CC_ANOMALY_WEBHOOK_KIND", "CC_INCIDENT_ESCALATE_H"],
        kill_switch: Some("CC_ANOMALY"), ..row("incident_detector", "Incident detector", "Observability") },
    FeatureRow { default_on: false, gate: Gate::Config, flag: Some(("CC_PROXY_DEBUG", OnWhen::Flag)), settings: &["CC_PROXY_DEBUG"],
        kill_switch: Some("CC_PROXY_DEBUG"), ..row("proxy_debug", "Debug mode (holds live requests)", "Observability") },
    FeatureRow { default_on: false, gate: Gate::Config, flag: Some(("CC_WIDGET_DASHBOARDS", OnWhen::Flag)), settings: &["CC_WIDGET_DASHBOARDS"],
        routes: &["/api/widgets", "/api/dashboards"], kill_switch: Some("CC_WIDGET_DASHBOARDS"),
        ..row("widget_dashboards", "Widget dashboards", "Platform") },
    FeatureRow { default_on: false, gate: Gate::Config, flag: Some(("CC_MODERN_UI", OnWhen::Flag)), settings: &["CC_MODERN_UI"],
        kill_switch: Some("CC_MODERN_UI"), ..row("modern_ui", "Modern interface by default", "Platform") },
    FeatureRow { default_on: false, gate: Gate::Config, permission: Some("config"), nav: NONE, routes: &["/api/telemetry"],
        ..row("telemetry_export", "Telemetry export", "Observability") },
    // ---- FinOps ----
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["cost"], routes: &["/api/account/cost", "/api/llm-usage"],
        ..row("cost_finops", "Cost and savings", "FinOps") },
    // ---- Evaluation and Comparison ----
    FeatureRow { gate: Gate::Config, capability: Some("feature:quality-monitor"), nav: &["quality", "offline-eval"], routes: &["/api/quality-monitor", "/api/eval"],
        ..row("quality_monitor", "Quality monitor and evaluation", "Evaluation") },
    FeatureRow { default_on: false, risky: true, gate: Gate::Config, flag: Some(("CC_JUDGES_RULES", OnWhen::Flag)),
        kill_switch: Some("CC_JUDGES_KILL"), settings: &["CC_JUDGES_RULES", "CC_JUDGES_KILL", "CC_JUDGES_WORKSPACE_CAP_CENTS"],
        routes: &["/api/judges", "/api/judge-rules", "/api/judge-collections", "/api/judge-executions"],
        ..row("judges_rules", "Judges, rules and metric collections", "Evaluation") },
    // Judge governance: the definition editor, lifecycle with approvals, policy (model allowlist, caps, webhooks), test sets and
    // calibration. A judge picks its model ONLY through Model connections (role judge). Risky: it decides what spends money.
    FeatureRow { risky: true, requires: &["judges_rules"], gate: Gate::Config, permission: Some("config"),
        routes: &["/api/judge-policy", "/api/judge-test-sets", "/api/judge-import", "/api/judge-breaches", "/api/judge-disagreement"],
        ..row("judge_governance", "Judge governance and approvals", "Evaluation") },
    FeatureRow { risky: true, gate: Gate::Config, flag: Some(("CC_EVAL_JUDGING_CEILING", OnWhen::NotEquals("off"))),
        settings: &["CC_EVAL_JUDGING_CEILING"], kill_switch: Some("CC_EVAL_JUDGING_CEILING"),
        ..row("evaluation_judging", "Evaluation judging ceiling", "Evaluation") },
    FeatureRow { default_on: false, risky: true, requires: &["evaluation_judging"], gate: Gate::Config, permission: Some("config"),
        ..row("async_eval_coverage", "Asynchronous evaluation coverage", "Evaluation") },
    FeatureRow { gate: Gate::Config, settings: &["CC_CLARITY_JUDGE_URL", "CC_CLARITY_JUDGE_MODEL", "CC_CLARITY_JUDGE_TIMEOUT_S"],
        ..row("prompt_clarity_judge", "Prompt clarity judge", "Evaluation") },
    FeatureRow { default_on: false, risky: true, gate: Gate::Config, permission: Some("config"), flag: Some(("CC_SHADOW_RUNS", OnWhen::Flag)),
        kill_switch: Some("CC_SHADOW_KILL"), settings: &["CC_SHADOW_RUNS", "CC_SHADOW_CONSENT", "CC_SHADOW_KILL", "CC_SHADOW_SAMPLE_PCT", "CC_SHADOW_CAP_CENTS"],
        ..row("shadow_runs", "Shadow runs (measured savings)", "Evaluation") },
    FeatureRow { gate: Gate::Config, permission: Some("config"), nav: NONE, settings: &["CC_RECONCILE_OK_PCT", "CC_RECONCILE_REVIEW_PCT"],
        routes: &["/api/account/reconcile"], ..row("invoice_reconciliation", "Invoice reconciliation", "FinOps") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["compare"], routes: &["/api/ab", "/api/quality-ab"],
        ..row("comparison", "Compare runs and A/B tests", "Comparison") },
    // ---- SecOps and Compliance (controls are pages, never switches) ----
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["guard"], routes: &["/api/guard", "/api/safety"],
        ..row("safety_overview", "Safety page", "SecOps") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["audit"], routes: &["/api/audit"],
        ..row("audit_viewer", "Audit page and export", "Compliance") },
    FeatureRow { default_on: false, gate: Gate::Config, permission: Some("config"), routes: &["/api/privacy", "/api/privacy-mode"],
        risky: true, ..row("content_capture", "Content capture", "Compliance") },
    // ---- Governance ----
    // Enforcement coverage (governance plan G-D): read-only, counts only, no spend; the page and its routes are the whole feature.
    FeatureRow { gate: Gate::Config, flag: Some(("CC_ENFORCEMENT_COVERAGE", OnWhen::Flag)), settings: &["CC_ENFORCEMENT_COVERAGE"],
        nav: &["coverage"], routes: &["/api/governance/coverage"], kill_switch: Some("CC_ENFORCEMENT_COVERAGE"),
        ..row("enforcement_coverage", "Enforcement coverage", "Governance") },
    // Rule statistics: the per-rule firing graphs of the Guard rules page (counts only, nothing is spent). Default on; an organization admin
    // switches it, a workspace may be overridden where the Features page allows it. Off: the stats route refuses and nothing is computed.
    FeatureRow { gate: Gate::Config, flag: Some(("CC_RULE_STATS", OnWhen::Flag)), settings: &["CC_RULE_STATS"],
        routes: &["/api/rules/activity"], kill_switch: Some("CC_RULE_STATS"),
        ..row("rule_statistics", "Rule statistics graphs", "Governance") },
    // Compliance frameworks (2026-11-23): readiness per framework from evidence the install holds. Recorded, not enforced (edition).
    FeatureRow { default_on: false, edition: Edition::Enterprise, gate: Gate::Config, flag: Some(("CC_COMPLIANCE_FRAMEWORKS", OnWhen::Flag)),
        settings: &["CC_COMPLIANCE_FRAMEWORKS"], permission: Some("read"), kill_switch: Some("CC_COMPLIANCE_FRAMEWORKS"),
        routes: &["/api/compliance/frameworks", "/api/compliance/scan", "/api/compliance/attest", "/api/compliance/report"],
        ..row("compliance_frameworks", "Compliance frameworks", "Compliance") },
    FeatureRow { gate: Gate::Config, flag: Some(("CC_LOCAL_WORKSPACES", OnWhen::Flag)), settings: &["CC_LOCAL_WORKSPACES"],
        routes: &["/api/account/workspaces"], kill_switch: Some("CC_LOCAL_WORKSPACES"),
        ..row("local_workspaces", "Workspaces in local mode", "Governance") },
    FeatureRow { default_on: false, risky: true, requires: &["local_workspaces"], gate: Gate::Config,
        flag: Some(("CC_LOCAL_TOKEN_ENFORCEMENT", OnWhen::Equals("require_token"))), settings: &["CC_LOCAL_TOKEN_ENFORCEMENT"],
        kill_switch: Some("CC_LOCAL_TOKEN_ENFORCEMENT"), routes: &["/api/account/tokens"],
        ..row("workspace_token_enforcement", "Workspace token enforcement", "Governance") },
    FeatureRow { gate: Gate::Config, settings: &["CC_TOKEN_EXPIRY_HOURS"], ..row("token_lifetime", "Token lifetime", "Governance") },
    FeatureRow { gate: Gate::Config, settings: &["CC_DASHBOARD_CORS_ORIGINS", "CC_PROMPT_SECRET_SCAN_OVERRIDE", "CC_DEPLOYMENT_MODE"], ..row("dashboard_cors", "Dashboard CORS origins", "Platform") },
    FeatureRow { default_on: false, shared_only: true, gate: Gate::Config, flag: Some(("CC_ROLE_VIEWS", OnWhen::Flag)), settings: &["CC_ROLE_VIEWS"],
        routes: &["/api/me/view", "/api/account/custom-roles", "/api/account/role-schema"], kill_switch: Some("CC_ROLE_VIEWS"),
        ..row("role_views", "Role-based views", "Governance") },
    FeatureRow { default_on: false, edition: Edition::Enterprise, shared_only: true, gate: Gate::License, permission: Some("config"),
        routes: &["/api/account/capmesh"], ..row("capmesh_registry", "CapMesh registry", "Governance") },
    FeatureRow { default_on: false, edition: Edition::Enterprise, gate: Gate::License, permission: Some("config"),
        capability: Some("connector:databricks"), routes: &["/api/account/connectors"],
        ..row("databricks_connector", "Databricks connector", "Governance") },
    // Automatic identity (directory sync from Entra ID): recorded, not enforced; the schedule is CC_IDENTITY_SYNC (off by default) and the page
    // switch; sign-in provisioning is a per-org setting. No flag here: the routes answer in a shared install and do nothing until configured.
    FeatureRow { default_on: false, edition: Edition::Enterprise, shared_only: true, gate: Gate::License, permission: Some("config"),
        routes: &["/api/account/identity/auto"], ..row("automatic_identity", "Automatic identity", "Governance") },
    // The Organization tree page (plan 2026-11-23-organization-tree): on by default; an administrator may switch it off for an organization,
    // which refuses its routes (the page then says so). The flat Admin pages stay.
    FeatureRow { gate: Gate::Config, routes: &["/api/account/org-tree", "/api/account/org-name"],
        ..row("organization_tree", "Organization tree", "Governance") },
    FeatureRow { default_on: false, shared_only: true, gate: Gate::Config, permission: Some("config"), capability: Some("gateway:a2a"),
        routes: &["/api/account/gateways", "/api/account/a2a-agents"], ..row("a2a_gateway", "Agent-to-agent gateway", "Governance") },
    FeatureRow { default_on: false, gate: Gate::Config, permission: Some("config"), capability: Some("gateway:mcp"),
        routes: &["/api/account/mcp-servers"], ..row("mcp_gateway", "MCP gateway", "Governance") },
    // ---- Extensions (track E10/E13) ----
    FeatureRow { default_on: false, gate: Gate::Config, flag: Some(("CC_EXTENSIONS", OnWhen::Flag)), settings: &["CC_EXTENSIONS", "CC_EXT_TRUST_BUNDLED_SEED"], permission: Some("config"),
        routes: &["/api/extensions"], kill_switch: Some("CC_EXTENSIONS"), ..row("extensions", "Extensions", "Platform") },
    FeatureRow { default_on: false, risky: true, requires: &["extensions"], gate: Gate::Config, flag: Some(("CC_EXTENSIONS_REMOTE", OnWhen::Flag)),
        settings: &["CC_EXTENSIONS_REMOTE"], permission: Some("config"), kill_switch: Some("CC_EXTENSIONS_REMOTE"),
        ..row("extensions_remote", "Out-of-process extensions", "Platform") },
    // ---- Platform ----
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["connect", "applications"], routes: &["/api/connect"],
        ..row("connect_apps", "Connect and applications", "Platform") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["explore", "agents", "tools", "projects"], routes: &["/api/catalog"],
        ..row("catalog_explorer", "Explore, agents, tools and projects", "Platform") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["settings"], routes: &["/api/settings"],
        ..row("workspace_settings", "Workspace settings", "Platform") },
    FeatureRow { switchable: false, gate: Gate::Build, nav: &["account"], routes: &["/api/account/settings"],
        ..row("admin_console", "Admin console", "Platform") },
    FeatureRow { switchable: false, gate: Gate::Build,
        routes: &["/api/models/schema", "/api/models/connections", "/api/models/bindings", "/api/models/roles", "/api/models/discover-local", "/api/models/slm-worth-it", "/api/models/cost-estimate"],
        ..row("model_connections", "Model connections and roles", "Platform") },
    FeatureRow { gate: Gate::Config, flag: Some(("CC_CONNECTORS", OnWhen::NotEquals("off"))), settings: &["CC_CONNECTORS"], kill_switch: Some("CC_CONNECTORS"),
        routes: &["/api/connectors"], ..row("connectors", "Connectors to the tools you already use", "Platform") },
    FeatureRow { switchable: false, gate: Gate::Build, routes: &["/api/features", "/api/switchboard", "/api/capabilities"],
        ..row("feature_map", "Feature map and switches", "Platform") },
];

/// Every row, in order.
pub fn rows() -> &'static [FeatureRow] { ROWS }

/// One row by id.
pub fn find(id: &str) -> Option<&'static FeatureRow> { ROWS.iter().find(|r| r.id == id) }

/// The rows that join a `cc_safety::features` catalog row must exist (the old accessors keep working); this returns
/// the catalog ids the map does not cover.
pub fn uncovered_catalog_ids() -> Vec<&'static str> {
    catalog::catalog().iter().map(|c| c.id).filter(|id| find(id).is_none()).collect()
}

// ---- invariants ----

/// Checks a table: unique ids, unique ownership of nav keys, route prefixes (none equal or nested), settings, metrics and
/// capability ids; every `requires` resolves and is acyclic; no row is a safety control or lists a control; a
/// non-switchable row has no switch. Returns one message per problem (empty is good).
pub fn validate(rows: &[FeatureRow]) -> Vec<String> {
    let mut out = Vec::new();
    let mut ids = BTreeSet::new();
    let mut nav: BTreeMap<&str, &str> = BTreeMap::new();
    let mut settings: BTreeMap<&str, &str> = BTreeMap::new();
    let mut metrics: BTreeMap<&str, &str> = BTreeMap::new();
    let mut caps: BTreeMap<&str, &str> = BTreeMap::new();
    let mut routes: Vec<(&str, &str)> = Vec::new();
    for r in rows {
        if !ids.insert(r.id) {
            out.push(format!("duplicate id {}", r.id));
        }
        if capabilities::is_control_name(r.id) {
            out.push(format!("{} is a safety control and cannot be a feature", r.id));
        }
        for (what, list, map) in [("nav key", r.nav, &mut nav), ("setting", r.settings, &mut settings), ("metric", r.metrics, &mut metrics)] {
            for k in list {
                if let Some(o) = map.insert(k, r.id) {
                    out.push(format!("{what} {k} owned by both {o} and {}", r.id));
                }
            }
        }
        if let Some(c) = r.capability {
            if let Some(o) = caps.insert(c, r.id) {
                out.push(format!("capability {c} owned by both {o} and {}", r.id));
            }
            if c.split_once(':').is_some_and(|(_, n)| capabilities::is_control_name(n)) {
                out.push(format!("{} names a control capability {c}", r.id));
            }
        }
        for p in r.routes {
            if !p.starts_with("/api/") || p.ends_with('/') {
                out.push(format!("{}: bad route prefix {p}", r.id));
            }
            routes.push((p, r.id));
        }
        if let Some((s, _)) = r.flag {
            if !r.settings.contains(&s) {
                out.push(format!("{}: flag {s} is not in settings", r.id));
            }
        }
        if let Some(k) = r.kill_switch {
            if !r.settings.contains(&k) && r.capability != Some(k) {
                out.push(format!("{}: kill switch {k} is neither its setting nor its capability", r.id));
            }
        }
        if !r.switchable && (r.flag.is_some() || r.kill_switch.is_some() || r.capability.is_some() || !r.settings.is_empty()) {
            out.push(format!("{}: a non-switchable row has no switch", r.id));
        }
        if !r.switchable && !r.default_on {
            out.push(format!("{}: a non-switchable row is always on", r.id));
        }
    }
    for k in NAV_KEYS {
        if !nav.contains_key(k) {
            out.push(format!("nav key {k} has no owner"));
        }
    }
    for k in nav.keys() {
        if !NAV_KEYS.contains(k) {
            out.push(format!("unknown nav key {k}"));
        }
    }
    for (i, (a, ra)) in routes.iter().enumerate() {
        for (b, rb) in routes.iter().skip(i + 1) {
            let nested = |x: &str, y: &str| x == y || y.starts_with(&format!("{x}/"));
            if nested(a, b) || nested(b, a) {
                out.push(format!("route prefix {a} ({ra}) overlaps {b} ({rb})"));
            }
        }
    }
    // requires: resolve, then cycle check by depth-first search
    let by_id: BTreeMap<&str, &FeatureRow> = rows.iter().map(|r| (r.id, r)).collect();
    for r in rows {
        for d in r.requires {
            if !by_id.contains_key(d) {
                out.push(format!("{} requires unknown {d}", r.id));
            }
        }
    }
    fn cyclic<'a>(id: &'a str, by_id: &BTreeMap<&'a str, &'a FeatureRow>, stack: &mut Vec<&'a str>) -> Option<String> {
        if stack.contains(&id) {
            return Some(format!("requires cycle through {id}"));
        }
        stack.push(id);
        if let Some(r) = by_id.get(id) {
            for d in r.requires {
                if let Some(m) = cyclic(d, by_id, stack) {
                    return Some(m);
                }
            }
        }
        stack.pop();
        None
    }
    for r in rows {
        if let Some(m) = cyclic(r.id, &by_id, &mut Vec::new()) {
            out.push(m);
            break;
        }
    }
    out
}

/// The default of a registry flag read through the row's rule (the truth `default_on` must mirror).
pub(crate) fn on_by(row: &FeatureRow, value: &str) -> bool {
    let Some((_, how)) = row.flag else { return row.default_on };
    match how {
        OnWhen::Flag => matches!(value.trim().to_ascii_lowercase().as_str(), "on" | "1" | "true" | "yes"),
        OnWhen::Equals(w) => value.trim() == w,
        OnWhen::NotEquals(w) => value.trim() != w,
    }
}

/// What a setting-backed row's `default_on` must equal: the registry default read through the row's rule.
pub fn registry_default_on(row: &FeatureRow) -> Option<bool> {
    let (name, _) = row.flag?;
    iset::find(name).map(|d| on_by(row, d.default))
}

// ---- state ----

/// What the caller knows.
#[derive(Debug, Clone, Default)]
pub struct StateInput {
    /// The install's edition (default community).
    pub edition: Option<Edition>,
    /// When false (the default) the edition tier of a row is reported but never narrows anything.
    pub enforce_edition: bool,
    /// A shared (hosted) install.
    pub shared: bool,
    /// Resolved values of registry settings by name; a name that is absent reads as the registry default.
    pub settings: BTreeMap<String, String>,
    /// The on/off state a link-only row reads from its owning page (`"on"`/`"off"`), by row id.
    pub linked: BTreeMap<String, String>,
    /// The caller's permissions, or `None` when the caller is not asked about permissions.
    pub permissions: Option<BTreeSet<String>>,
    /// Admin switches in force: row id to the HIGHEST level that switched it off (`install`, `org` or `workspace`). Only
    /// narrows: an absent id is untouched (see `feature_control`).
    pub scope_off: BTreeMap<String, String>,
    /// How far down the organization lets each feature be overridden (`none`, `department`, `workspace`), by row id; an absent id
    /// is `none`. Used by the plan and the controls (the narrowing resolve takes its own copy).
    pub override_at: BTreeMap<String, String>,
}

/// The answer for one row.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct FeatureState {
    /// The row id.
    pub id: String,
    /// The edition the row belongs to.
    pub edition: &'static str,
    /// Exists for this install: in the edition (when enforced), not shared-only on a local install, requirements available.
    pub available: bool,
    /// Available and turned on (setting, capability policy, kill switch, requirements).
    pub enabled: bool,
    /// Enabled and the caller's permissions allow it.
    pub allowed: bool,
    /// Why not, or `""`: `not_in_edition | shared_only | needs:<id> | disabled_by_install | disabled_by_scope |
    /// excluded_by_policy | killed | flag_off | role_lacks:<permission>`.
    pub reason: String,
}

pub(crate) fn setting_value(input: &StateInput, name: &str) -> String {
    input.settings.get(name).cloned().unwrap_or_else(|| iset::find(name).map(|d| d.default.to_string()).unwrap_or_default())
}

pub(crate) fn state_of(row: &FeatureRow, input: &StateInput, levels: &Levels, depth: usize) -> FeatureState {
    let mk = |available: bool, enabled: bool, allowed: bool, reason: String| FeatureState {
        id: row.id.to_string(), edition: row.edition.as_str(), available, enabled, allowed, reason };
    if depth > ROWS.len() {
        return mk(false, false, false, "needs:cycle".to_string());
    }
    if input.enforce_edition && row.edition > input.edition.unwrap_or(Edition::Community) {
        return mk(false, false, false, "not_in_edition".to_string());
    }
    if row.shared_only && !input.shared {
        return mk(false, false, false, "shared_only".to_string());
    }
    for d in row.requires {
        if let Some(dep) = find(d) {
            let s = state_of(dep, input, levels, depth + 1);
            if !s.available {
                return mk(false, false, false, format!("needs:{d}"));
            }
        }
    }
    let off = |reason: String| mk(true, false, false, reason);
    if let Some(cap) = row.capability {
        let d = capabilities::decide_with(levels, &BTreeMap::new(), cap);
        if !d.enabled {
            let why = match (d.level, d.rule) {
                (_, "preset") => "excluded_by_policy",
                ("install", _) => "disabled_by_install",
                _ => "disabled_by_scope",
            };
            return off(why.to_string());
        }
    }
    if row.switchable {
        if let Some(level) = input.scope_off.get(row.id) {
            return off(if level == "install" { "disabled_by_install" } else { "disabled_by_scope" }.to_string());
        }
        if let Some(k) = row.kill_switch.filter(|k| row.settings.contains(k) && row.flag.map(|(f, _)| f) != Some(*k)) {
            if on_by(&FeatureRow { flag: Some((k, OnWhen::Flag)), ..row.clone() }, &setting_value(input, k)) {
                return off("killed".to_string());
            }
        }
        let on = match row.flag {
            Some((name, _)) => on_by(row, &setting_value(input, name)),
            None => match input.linked.get(row.id).map(String::as_str) {
                Some(v) => v == "on",
                None => row.default_on,
            },
        };
        if !on {
            return off("flag_off".to_string());
        }
        for d in row.requires {
            if let Some(dep) = find(d) {
                if !state_of(dep, input, levels, depth + 1).enabled {
                    return off(format!("needs:{d}"));
                }
            }
        }
    }
    if let (Some(p), Some(have)) = (row.permission, input.permissions.as_ref()) {
        if !have.contains(p) {
            return mk(true, true, false, format!("role_lacks:{p}"));
        }
    }
    mk(true, true, true, String::new())
}

/// The state of one row under the given capability levels; `None` for an unknown id.
pub fn feature_state(id: &str, input: &StateInput, levels: &Levels) -> Option<FeatureState> {
    find(id).map(|r| state_of(r, input, levels, 0))
}

pub(crate) fn input_from(v: &Value) -> StateInput {
    let mut i = StateInput { edition: Some(Edition::Community), ..Default::default() };
    if let Some(e) = v.get("edition").and_then(Value::as_str).and_then(Edition::parse) {
        i.edition = Some(e);
    }
    i.enforce_edition = v.get("enforce_edition").and_then(Value::as_bool).unwrap_or(false);
    i.shared = v.get("shared").and_then(Value::as_bool).unwrap_or(false);
    for (key, dst) in [("settings", &mut i.settings), ("linked", &mut i.linked), ("scope_off", &mut i.scope_off), ("override_at", &mut i.override_at)] {
        if let Some(m) = v.get(key).and_then(Value::as_object) {
            for (k, val) in m {
                if let Some(s) = val.as_str() {
                    dst.insert(k.clone(), s.to_string());
                }
            }
        }
    }
    if let Some(a) = v.get("permissions").and_then(Value::as_array) {
        i.permissions = Some(a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect());
    }
    i
}

/// The states of every row (or only `id`) as JSON `{"states": [...]}` for the input JSON `{edition, enforce_edition,
/// shared, settings, linked, permissions, levels}`. `levels` (capabilities levels JSON) absent means the levels in force.
pub fn state_json(input_json: &str, id: Option<&str>) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let input = input_from(&v);
    let levels = match v.get("levels") {
        Some(l) if !l.is_null() => match capabilities::levels_from_json(l) {
            Ok(l) => l,
            Err(_) => return json!({"ok": false, "error": "bad_levels", "states": []}).to_string(),
        },
        _ => capabilities::active_levels(),
    };
    let states: Vec<FeatureState> = ROWS.iter().filter(|r| id.map_or(true, |i| i == r.id)).map(|r| state_of(r, &input, &levels, 0)).collect();
    let states: Vec<Value> = states.iter().map(|s| {
        let mut m = serde_json::to_value(s).unwrap_or(Value::Null);
        if let Value::Object(o) = &mut m {
            o.insert("why".into(), json!(crate::feature_control::why_words(&s.reason)));
        }
        m
    }).collect();
    json!({"ok": true, "states": states}).to_string()
}

fn row_value(r: &FeatureRow) -> Value {
    let mut m = match serde_json::to_value(r) { Ok(Value::Object(m)) => m, _ => Map::new() };
    m.insert("shared_only".into(), json!(r.shared_only));
    if let Some(c) = catalog::catalog().iter().find(|c| c.id == r.id) {
        m.insert("catalog".into(), json!({"group": c.group, "title": c.title, "on": c.on, "off": c.off, "cost": c.cost,
            "setting": c.setting, "link": c.link}));
    }
    Value::Object(m)
}

/// The table as JSON: `{"editions": [...], "nav_keys": [...], "features": [...]}`.
pub fn map_json() -> String {
    json!({"editions": ["community", "enterprise"], "nav_keys": NAV_KEYS,
        "override_options": OVERRIDE_OPTIONS.iter().map(|(v, l)| json!({"value": v, "label": l})).collect::<Vec<_>>(), "features": ROWS.iter().map(row_value).collect::<Vec<_>>()}).to_string()
}

/// One row with its plain-words catalog text and, when `state_input_json` is given, its state; `{"ok": false}` for an unknown id.
pub fn explain_json(id: &str, state_input_json: &str) -> String {
    match find(id) {
        None => json!({"ok": false, "error": "unknown_feature", "id": id}).to_string(),
        Some(r) => {
            let st: Value = serde_json::from_str(&state_json(state_input_json, Some(id))).unwrap_or(Value::Null);
            let dependents: Vec<&str> = ROWS.iter().filter(|o| o.requires.contains(&r.id)).map(|o| o.id).collect();
            json!({"ok": true, "feature": row_value(r), "state": st.get("states").and_then(|s| s.get(0)).cloned().unwrap_or(Value::Null),
                   "dependents": dependents}).to_string()
        }
    }
}

/// The reference page `docs-site/docs/reference/features.md`, generated from the table (a test fails when the file is stale).
pub fn docs_markdown() -> String {
    let mut s = String::new();
    s.push_str("# Feature map\n\n");
    s.push_str("<!-- GENERATED by `agentqila features docs`; do not edit. A test fails when this file is stale. -->\n\n");
    s.push_str("Every optional part of AgentQila is one row of one table, owned by the Rust core (`cc-policy::features`). A row says which pillar it belongs to, ");
    s.push_str("which edition it sits in, what it needs, whether it is on in a fresh install, what switches it off at once, and which pages and API routes it owns.\n\n");
    s.push_str("There are two editions. **Community** is free and open source, and every row is on for a Community install exactly as it is today. **Enterprise** is paid and covers scale and compliance. ");
    s.push_str("Editions are recorded in the table but are not enforced yet: nothing is removed from a Community install. When enforcement arrives, a feature outside the edition answers HTTP 402 `feature_not_in_edition`.\n\n");
    s.push_str("Safety controls (the guards and the audit record) are never switchable. Rows marked *always on* are pages and core parts, not switches.\n\n");
    s.push_str("Check one feature from the command line: `agentqila features explain <id>`; list them all with `agentqila features list` (`capabilities` remains as an alias for the older id switchboard).\n\n");
    let mut cats: Vec<&str> = Vec::new();
    for r in ROWS {
        if !cats.contains(&r.category) {
            cats.push(r.category);
        }
    }
    for c in cats {
        s.push_str(&format!("## {c}\n\n| Feature | Id | Edition | Fresh install | Switch | Needs | Owns |\n|---|---|---|---|---|---|---|\n"));
        for r in ROWS.iter().filter(|r| r.category == c) {
            let fresh = if !r.switchable { "always on" } else if r.default_on { "on" } else { "off" };
            let mut sw: Vec<String> = Vec::new();
            if let Some((f, _)) = r.flag { sw.push(format!("`{f}`")); }
            if let Some(k) = r.kill_switch { if r.flag.map(|(f, _)| f) != Some(k) { sw.push(format!("kill `{k}`")); } }
            if let Some(cap) = r.capability { sw.push(format!("`{cap}`")); }
            if r.shared_only { sw.push("shared install only".to_string()); }
            let mut owns: Vec<String> = r.nav.iter().map(|n| format!("page `{n}`")).collect();
            owns.extend(r.routes.iter().map(|p| format!("`{p}`")));
            let cell = |v: Vec<String>| if v.is_empty() { "-".to_string() } else { v.join(", ") };
            let needs: Vec<String> = r.requires.iter().map(|d| format!("`{d}`")).collect();
            s.push_str(&format!("| {} | `{}` | {} | {} | {} | {} | {} |\n", r.name, r.id, r.edition.as_str(), fresh, cell(sw), cell(needs), cell(owns)));
        }
        s.push('\n');
    }
    s
}

#[cfg(test)]
#[path = "features_tests.rs"]
mod tests;
