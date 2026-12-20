//! The role capability catalogue (role-based views, phase P0): the one list of what a role can be given.
//!
//! A **capability** is a named bundle an admin ticks in a role: it expands to registry action ids
//! ([`crate::actions::ACTIONS`], the API and data side), names the surfaces it unlocks (the modern nav page keys of
//! `dashboard/src/ds/navLayout.js`, as `nav:<key>`), says how deep its data goes (`totals`, or `runs`; stored content is
//! never available to a role) and the narrowest level a role holding it can have. It adds no policy of its own: the
//! actions it expands to are what [`crate::decide::decide`] already enforces, so an expansion can never widen what a
//! role may do beyond the registry. In the UI these are "Permissions"; install feature switches (`cc-policy`) are
//! "Features".
//!
//! Built-in roles are **presets**: a named capability set plus `fixed` actions (stored content, push, re-identification
//! custody, delegation appointments: things no custom role may hold, see [`crate::custom_roles::refusal`]). A pinned
//! test asserts that each preset expands to exactly today's role-to-action table; that is the migration guarantee.
//!
//! Rules every test here pins: every registry action a custom role may hold is held by at least one capability, and
//! every other one is `fixed`; surfaces are unique; `needs` exist, are satisfiable and level-compatible; `conflicts`
//! are symmetric and never inside a preset; no capability carries a content action.
use crate::actions::ACTIONS;
use crate::custom_roles::{self, Level, ALL_LEVELS, BUILTIN};
use serde_json::{json, Value};

/// The modern navigation groups a capability sits in (`ds/navLayout.js` `NAV_GROUPS`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Group {
    /// Watch what runs.
    Observe,
    /// Judge quality.
    Evaluate,
    /// Rules, cost, audit.
    Govern,
    /// Sources, applications, agents.
    Connect,
    /// Settings, accounts, roles.
    Admin,
}

impl Group {
    /// The lower-case id.
    pub fn as_str(self) -> &'static str {
        match self {
            Group::Observe => "observe",
            Group::Evaluate => "evaluate",
            Group::Govern => "govern",
            Group::Connect => "connect",
            Group::Admin => "admin",
        }
    }

    /// The display label.
    pub fn label(self) -> &'static str {
        match self {
            Group::Observe => "Observe",
            Group::Evaluate => "Evaluate",
            Group::Govern => "Govern",
            Group::Connect => "Connect",
            Group::Admin => "Admin",
        }
    }
}

/// The groups in navigation order.
pub const GROUPS: [Group; 5] = [Group::Observe, Group::Evaluate, Group::Govern, Group::Connect, Group::Admin];

/// How deep a capability's data goes. Stored content is never one of them.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DataDepth {
    /// Counts, sums and floored series: no person, session or run rows.
    Totals,
    /// Run and trace metadata (never stored content).
    Runs,
}

impl DataDepth {
    /// The lower-case id.
    pub fn as_str(self) -> &'static str {
        match self {
            DataDepth::Totals => "totals",
            DataDepth::Runs => "runs",
        }
    }
}

/// How much care a capability needs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CapTier {
    /// An ordinary permission.
    Normal,
    /// Changes who may do what, or removes data: shown with a badge, grantable only to what the granter holds.
    Sensitive,
}

impl CapTier {
    /// The lower-case id.
    pub fn as_str(self) -> &'static str {
        match self {
            CapTier::Normal => "normal",
            CapTier::Sensitive => "sensitive",
        }
    }
}

/// One catalogue row.
#[derive(Debug, Clone, Copy)]
pub struct Capability {
    /// `area.verb` id stored in roles (`cost.view_totals`).
    pub id: &'static str,
    /// The nav group it is listed under.
    pub group: Group,
    /// One sentence for the matrix.
    pub summary: &'static str,
    /// Registry action ids it grants (the API and data side).
    pub actions: &'static [&'static str],
    /// What it unlocks: `nav:<modern nav page key>`.
    pub surfaces: &'static [&'static str],
    /// How deep its data goes.
    pub data_depth: DataDepth,
    /// The narrowest level a role holding it can have.
    pub min_level: Level,
    /// Capabilities that must come with it.
    pub needs: &'static [&'static str],
    /// Capabilities it may not share a role with (separation of duty).
    pub conflicts: &'static [&'static str],
    /// Normal or sensitive.
    pub tier: CapTier,
}

const fn cap(
    id: &'static str,
    group: Group,
    summary: &'static str,
    actions: &'static [&'static str],
    surfaces: &'static [&'static str],
    data_depth: DataDepth,
    min_level: Level,
    needs: &'static [&'static str],
    conflicts: &'static [&'static str],
    tier: CapTier,
) -> Capability {
    Capability { id, group, summary, actions, surfaces, data_depth, min_level, needs, conflicts, tier }
}

use CapTier::{Normal, Sensitive};
use DataDepth::{Runs, Totals};
use Group::{Admin, Connect, Evaluate, Govern, Observe};

/// The catalogue. Order is display order within a group.
pub const CAPABILITIES: &[Capability] = &[
    // Observe
    cap("overview.view", Observe, "See the overview and control tower: metrics and counts", &["read"],
        &["nav:overview", "nav:control-tower"], Totals, Level::Workspace, &[], &[], Normal),
    cap("cost.view_totals", Observe, "See cost and savings totals", &["read"], &["nav:cost"], Totals, Level::Workspace,
        &[], &[], Normal),
    cap("runs.view_rows", Observe, "See individual runs, traces and comparisons (metadata, never stored content)",
        &["read"], &["nav:runs", "nav:compare"], Runs, Level::Workspace, &[], &[], Normal),
    cap("incidents.view", Observe, "See incidents", &["read"], &["nav:incidents"], Runs, Level::Workspace, &[], &[], Normal),
    cap("debug.inspect", Observe, "List held requests in debug mode (metadata)", &["run.debug.list"], &["nav:debug"],
        Runs, Level::Namespace, &[], &[], Normal),
    cap("debug.control", Observe, "Set breakpoints, resume, step, reject and stop held requests", &["run.debug.control"],
        &[], Runs, Level::Namespace, &["debug.inspect"], &[], Sensitive),
    // Evaluate
    cap("quality.view", Evaluate, "See quality results, checks and datasets", &["read"], &["nav:quality", "nav:offline-eval"], Totals,
        Level::Workspace, &[], &[], Normal),
    cap("judges.author", Evaluate, "Create, edit, test and submit judge definitions for review", &["config", "judges.author"], &[],
        Totals, Level::Org, &["quality.view"], &[], Normal),
    cap("judges.approve", Evaluate, "Approve judge definitions, roll them back and set the judge policy", &["config", "judges.approve"], &[],
        Totals, Level::Org, &["quality.view"], &[], Sensitive),
    // Govern
    cap("guard.view", Govern, "See safety rules, approvals and alerts", &["read"], &["nav:guard"], Totals, Level::Workspace,
        &[], &[], Normal),
    cap("guard.manage", Govern, "Edit safety rules and channels", &["config", "rules.edit"], &[], Totals, Level::Org,
        &["guard.view"], &[], Sensitive),
    cap("cost.manage_budgets", Govern, "Edit budgets and limits", &["config", "budget.edit"], &[], Totals, Level::Org,
        &["cost.view_totals"], &[], Sensitive),
    // enforcement coverage (governance plan G-D): its own block, one capability, one page
    cap("govern.coverage", Govern, "See enforcement coverage: the share of model calls that went through governance",
        &["read"], &["nav:coverage"], Totals, Level::Workspace, &[], &[], Normal),
    cap("audit.read", Govern, "Read the audit trail", &["audit", "audit.read"], &[], Runs, Level::Org, &[], &[], Normal),
    cap("evidence.read", Govern, "Read audit log, decisions, configuration history and evidence (auditor)",
        &["delegated.audit.read"], &["nav:audit"], Runs, Level::Org, &[],
        &["users.manage", "roles.manage", "data.delete", "settings.manage", "features.manage", "reconcile.manage"], Normal),
    cap("delegations.view", Govern, "List the delegated roles in scope", &["delegated.delegations.read"], &[], Totals,
        Level::Department, &[], &[], Normal),
    // Connect
    cap("connect.view", Connect, "See sources, routing and the playground", &["read"], &["nav:connect"], Totals,
        Level::Workspace, &[], &[], Normal),
    cap("applications.view", Connect, "See an application's runs, health and evaluation",
        &["delegated.application.view"], &["nav:applications"], Runs, Level::Application, &[], &[], Normal),
    cap("applications.manage", Connect, "Rotate an application's credential, edit its use list, evaluation and agents",
        &["delegated.application.manage"], &[], Runs, Level::Application, &["applications.view"], &[], Normal),
    cap("applications.approve_onboarding", Connect, "Approve application onboarding",
        &["delegated.application.approve_onboarding"], &[], Totals, Level::Workspace, &["applications.view"], &[],
        Normal),
    cap("explore.view", Connect, "Browse the catalog explorer", &["read"], &["nav:explore"], Totals, Level::Workspace,
        &[], &[], Normal),
    cap("agents.view", Connect, "See agents", &["read"], &["nav:agents"], Totals, Level::Workspace, &[], &[], Normal),
    cap("tools.view", Connect, "See tools and tool decisions", &["read"], &["nav:tools"], Totals, Level::Workspace,
        &[], &[], Normal),
    cap("projects.view", Connect, "See projects", &["read"], &["nav:projects"], Totals, Level::Workspace, &[], &[],
        Normal),
    cap("token.hold", Connect, "Hold a workspace access token", &["token"], &[], Totals, Level::Workspace, &[], &[],
        Normal),
    cap("partners.manage", Connect, "Manage cross-organization partners", &["config", "partners.manage"], &[], Totals,
        Level::Org, &[], &[], Sensitive),
    // Admin
    cap("settings.manage", Admin, "Change settings, rules, channels and configuration", &["config"],
        &["nav:settings", "nav:r1-admin"], Totals, Level::Org, &[], &["evidence.read"], Sensitive),
    cap("features.manage", Admin, "Switch features on and off, request and approve risky switches", &["config", "features.manage"],
        &[], Totals, Level::Org, &[], &["evidence.read"], Sensitive),
    cap("reconcile.manage", Admin, "Import a provider usage export and reconcile it with recorded usage", &["config", "reconcile.manage"],
        &[], Totals, Level::Org, &[], &["evidence.read"], Sensitive),
    cap("users.manage", Admin, "Manage accounts, groups, grants and identity settings",
        &["users", "grants.manage", "identity.manage"], &["nav:account"], Totals, Level::Org, &[], &["evidence.read"],
        Sensitive),
    cap("roles.manage", Admin, "Define roles and assign them", &["users"], &[], Totals, Level::Org, &[],
        &["evidence.read"], Sensitive),
    cap("data.delete", Admin, "Remove data", &["delete"], &[], Totals, Level::Org, &[], &["evidence.read"], Sensitive),
    cap("workspaces.create", Admin, "Create workspaces inside a department", &["delegated.workspace.create"], &[],
        Totals, Level::Department, &[], &[], Normal),
    cap("workspaces.administer", Admin, "Administer a workspace: members, defaults, tokens",
        &["delegated.workspace.administer"], &[], Totals, Level::Workspace, &[], &[], Sensitive),
    cap("workspaces.view", Admin, "See a workspace's metrics, runs, cost and agents", &["delegated.workspace.view"], &[],
        Runs, Level::Workspace, &[], &[], Normal),
    cap("departments.view", Admin, "See a department's workspaces and read their metrics", &["delegated.department.view", "delegated.department.read_metrics"], &[], Runs,
        Level::Department, &[], &[], Normal),
    cap("departments.policy", Admin, "Set department policy within the organization's limits",
        &["delegated.department.policy"], &[], Totals, Level::Department, &[], &[], Sensitive),
];

/// Surfaces visible to every signed-in principal, owned by no capability.
pub const ALWAYS_SURFACES: &[&str] = &[];


/// Which capability a widget metric needs (`cc-observe` `metric_defs`): a metric is one figure of one topic, and the
/// capability of that topic opens it. `@runs` is a widget over run rows (`source: runs`). A metric not listed needs
/// nothing a custom role could give, so it is refused (fail closed). Completeness against the metric catalogue is a
/// Python test (`test_role_views_p2`), since this crate does not depend on `cc-observe`.
pub const METRIC_CAPS: &[(&str, &str)] = &[
    ("@runs", "runs.view_rows"),
    ("runs", "overview.view"), ("failed_runs", "overview.view"), ("requests", "overview.view"),
    ("requests_in_runs", "overview.view"), ("unattributed_calls", "overview.view"), ("tokens_saved", "overview.view"),
    ("latency_p95_ms", "overview.view"), ("subagent_runs", "overview.view"), ("side_calls", "overview.view"),
    ("sent_requests", "overview.view"), ("compression_share_of_input", "overview.view"),
    ("cache_hit_rate", "overview.view"), ("cache_misses", "overview.view"),
    ("spend", "cost.view_totals"), ("budget_metered", "cost.view_totals"), ("cache_savings_usd", "cost.view_totals"),
    ("compression_savings_usd", "cost.view_totals"), ("unattributed_cost_usd", "cost.view_totals"),
    ("spend_in_runs", "cost.view_totals"), ("cache_miss_cost_usd", "cost.view_totals"),
    ("blocked", "guard.view"), ("guard_warnings", "guard.view"), ("safety_events", "guard.view"),
    ("pipeline_errors", "guard.view"),
    // judges (design 2026-11-21): scored results and execution health are quality results; judge spend is cost
    ("judge_score_mean", "quality.view"), ("judge_runs_scored", "quality.view"), ("judge_pass_rate", "quality.view"),
    ("judge_agreement_kappa", "quality.view"), ("judge_executions", "quality.view"), ("judge_coverage", "quality.view"),
    ("judge_error_rate", "quality.view"), ("judge_spend_usd", "cost.view_totals"),
];

/// The capability widget metric `metric` needs, or `None` for a metric no capability opens.
pub fn metric_capability(metric: &str) -> Option<&'static str> {
    METRIC_CAPS.iter().find(|(m, _)| *m == metric).map(|(_, c)| *c)
}

/// The first catalogue capability whose expansion holds registry action `action` (the one a refusal names).
pub fn capability_for_action(action: &str) -> Option<&'static str> {
    CAPABILITIES.iter().find(|c| c.actions.contains(&action)).map(|c| c.id)
}

/// The capability `id`.
pub fn capability(id: &str) -> Option<&'static Capability> {
    CAPABILITIES.iter().find(|c| c.id == id)
}

/// The registry actions the capabilities `ids` expand to, deduplicated, registry order. `Err(id)` names the first id the
/// catalogue does not know.
pub fn expand<S: AsRef<str>>(ids: &[S]) -> Result<Vec<&'static str>, String> {
    let mut held: Vec<&'static str> = Vec::new();
    for id in ids {
        let c = capability(id.as_ref()).ok_or_else(|| id.as_ref().to_string())?;
        held.extend(c.actions.iter().copied());
    }
    Ok(ACTIONS.iter().map(|a| a.id).filter(|id| held.contains(id)).collect())
}

/// `(capability, missing need)` for the first capability in `ids` whose `needs` are not all in `ids`.
pub fn missing_need<S: AsRef<str>>(ids: &[S]) -> Option<(&'static str, &'static str)> {
    for id in ids {
        let Some(c) = capability(id.as_ref()) else { continue };
        for n in c.needs {
            if !ids.iter().any(|x| x.as_ref() == *n) {
                return Some((c.id, n));
            }
        }
    }
    None
}

/// The first pair in `ids` that may not share a role.
pub fn conflicting<S: AsRef<str>>(ids: &[S]) -> Option<(&'static str, &'static str)> {
    for id in ids {
        let Some(c) = capability(id.as_ref()) else { continue };
        for x in c.conflicts {
            if ids.iter().any(|y| y.as_ref() == *x) {
                return Some((c.id, x));
            }
        }
    }
    None
}

/// A built-in role as a capability set. `fixed` actions are the ones no custom role may hold (stored content, push,
/// custody, appointments); they stay with the preset so its expansion equals today's table.
#[derive(Debug, Clone, Copy)]
pub struct Preset {
    /// The built-in role id (`custom_roles::BUILTIN`).
    pub id: &'static str,
    /// Its capabilities.
    pub capabilities: &'static [&'static str],
    /// Its actions outside the catalogue.
    pub fixed: &'static [&'static str],
}

/// What the viewer and the operator see (they differ only in content-tier actions, which are `fixed`).
const READER: &[&str] = &[
    "overview.view", "cost.view_totals", "runs.view_rows", "incidents.view", "debug.inspect", "quality.view",
    "guard.view", "govern.coverage", "connect.view", "explore.view", "agents.view", "tools.view", "projects.view",
    "token.hold",
];

/// The presets, one per `custom_roles::BUILTIN` row.
pub const PRESETS: &[Preset] = &[
    Preset {
        id: "admin",
        capabilities: &[
            "overview.view", "cost.view_totals", "runs.view_rows", "incidents.view", "debug.inspect", "debug.control",
            "quality.view", "judges.author", "judges.approve", "guard.view", "govern.coverage", "guard.manage", "cost.manage_budgets", "audit.read",
            "connect.view",
            "explore.view", "agents.view", "tools.view", "projects.view", "token.hold", "partners.manage",
            "settings.manage", "features.manage", "reconcile.manage", "users.manage", "roles.manage", "data.delete",
        ],
        fixed: &[
            "content", "write", "export", "restore", "push", "content.view", "content.restore", "session.stop",
            "run.debug.list_content", "privacy_reident_request", "privacy_reident_read",
        ],
    },
    Preset {
        id: "operator",
        capabilities: READER,
        fixed: &["content", "write", "export", "content.view", "session.stop", "run.debug.list_content"],
    },
    Preset { id: "viewer", capabilities: READER, fixed: &[] },
    Preset {
        id: "custodian",
        capabilities: &[],
        fixed: &["privacy_reident_read", "privacy_reident_approve", "privacy_reident_release"],
    },
    Preset { id: "pusher", capabilities: &[], fixed: &["push"] },
    Preset {
        id: "department_admin",
        capabilities: &[
            "workspaces.create", "workspaces.administer", "departments.policy", "departments.view", "workspaces.view",
            "applications.approve_onboarding", "applications.manage", "applications.view", "delegations.view",
        ],
        fixed: &["delegated.grant", "delegated.revoke"],
    },
    Preset {
        id: "application_owner",
        capabilities: &["applications.manage", "applications.view"],
        fixed: &[],
    },
    Preset { id: "auditor", capabilities: &["evidence.read", "delegations.view"], fixed: &[] },
    Preset {
        id: "workspace_admin",
        capabilities: &["workspaces.administer", "workspaces.view", "applications.manage", "applications.view"],
        fixed: &["delegated.grant", "delegated.revoke"],
    },
    Preset { id: "namespace_admin", capabilities: &["debug.inspect", "debug.control"], fixed: &[] },
];

/// The preset for built-in role `id`.
pub fn preset(id: &str) -> Option<&'static Preset> {
    PRESETS.iter().find(|p| p.id == id)
}

/// Every action a preset holds: its capabilities' expansion plus its fixed actions, registry order.
pub fn preset_actions(p: &Preset) -> Vec<&'static str> {
    let mut held: Vec<&'static str> = expand(p.capabilities).expect("a preset names known capabilities");
    held.extend(p.fixed.iter().copied());
    ACTIONS.iter().map(|a| a.id).filter(|id| held.contains(id)).collect()
}

/// A capability's JSON row for `role_schema`.
fn cap_json(c: &Capability) -> Value {
    json!({
        "id": c.id, "group": c.group.as_str(), "summary": c.summary, "actions": c.actions, "surfaces": c.surfaces,
        "data_depth": c.data_depth.as_str(), "min_level": c.min_level.as_str(), "needs": c.needs,
        "conflicts": c.conflicts, "tier": c.tier.as_str(),
    })
}

/// The answer of the `role_schema` op: everything the Roles page renders. Static, no tenant data.
pub fn schema() -> Value {
    let presets: Vec<Value> = BUILTIN
        .iter()
        .map(|(id, name, level, summary)| {
            let p = preset(id);
            json!({
                "id": id, "name": name, "level": level.as_str(), "summary": summary,
                "capabilities": p.map(|p| p.capabilities).unwrap_or(&[]),
                "actions": p.map(preset_actions).unwrap_or_default(),
            })
        })
        .collect();
    let mut surfaces: Vec<&str> = CAPABILITIES.iter().flat_map(|c| c.surfaces.iter().copied()).collect();
    surfaces.extend(ALWAYS_SURFACES.iter().copied());
    json!({
        "capabilities": CAPABILITIES.iter().map(cap_json).collect::<Vec<_>>(),
        "presets": presets,
        "levels": ALL_LEVELS.iter().map(|l| l.as_str()).collect::<Vec<_>>(),
        "groups": GROUPS.iter().map(|g| json!({"id": g.as_str(), "label": g.label()})).collect::<Vec<_>>(),
        "data_depths": [DataDepth::Totals.as_str(), DataDepth::Runs.as_str()],
        "tiers": [CapTier::Normal.as_str(), CapTier::Sensitive.as_str()],
        "surfaces": surfaces,
        "metrics": METRIC_CAPS.iter().map(|(m, c)| json!({"metric": m, "capability": c})).collect::<Vec<_>>(),
        "density": ["simple", "full"],
        "profile": {
            "fields": ["landing", "nav.groups", "nav.pinned", "nav.hidden", "dashboard", "density"],
            "max_pinned": 6,
        },
    })
}

/// The narrowest level at which a role may hold every action in `acts`: the ladder level, or the namespace when every
/// action works only there. Used by the integrity tests.
pub fn narrowest_level(acts: &[&str]) -> Option<Level> {
    let levels: Vec<Level> = acts.iter().filter_map(|a| custom_roles::action_level(a)).collect();
    if levels.is_empty() {
        return None;
    }
    if levels.iter().all(|l| *l == Level::Namespace) {
        return Some(Level::Namespace);
    }
    [Level::Agent, Level::Application, Level::Workspace, Level::Department, Level::Org]
        .into_iter()
        .find(|role| levels.iter().all(|l| custom_roles::fits(*role, *l)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::actions;
    use crate::decide::{effective_permissions, Context, Resource, Subject};
    use crate::delegated;
    use crate::mode::InstallMode;
    use std::collections::BTreeSet;

    /// The modern nav page keys (`dashboard/src/ds/navLayout.js` `NAV_PAGES`), mirrored: a page added there is added
    /// to a capability here (the test below fails until it is).
    const NAV_KEYS: &[&str] = &[
        "overview", "control-tower", "runs", "incidents", "debug", "quality", "offline-eval", "compare", "guard", "cost", "audit", "coverage",
        "connect", "applications", "explore", "agents", "tools", "projects", "settings", "account", "r1-admin",
    ];

    fn set(v: Vec<&str>) -> BTreeSet<String> {
        v.into_iter().map(str::to_string).collect()
    }

    /// Today's role-to-action table, read from the engines (not from this module): dashboard roles from the registry
    /// decision, delegated roles from the delegation table, the namespace template from `custom_roles`.
    fn today(role: &str) -> BTreeSet<String> {
        if ["admin", "operator", "viewer", "pusher", "custodian"].contains(&role) {
            let s = Subject { role: role.into(), ..Subject::default() };
            return set(effective_permissions(&s, &Resource::dashboard(), &Context::new(InstallMode::Shared)));
        }
        if role == custom_roles::NAMESPACE_ADMIN {
            return set(custom_roles::NAMESPACE_ADMIN_ACTIONS.to_vec());
        }
        delegated::ACTIONS.iter().filter(|(_, holders, _, _)| holders.contains(&role)).map(|(id, ..)| id.to_string()).collect()
    }

    #[test]
    fn every_preset_expands_to_todays_role_table() {
        for (id, ..) in BUILTIN {
            let p = preset(id).unwrap_or_else(|| panic!("no preset for {id}"));
            assert_eq!(set(preset_actions(p)), today(id), "preset {id}");
        }
        assert_eq!(PRESETS.len(), BUILTIN.len());
    }

    #[test]
    fn the_four_known_presets_have_the_documented_shape() {
        assert!(set(preset_actions(preset("viewer").unwrap())).contains("run.debug.list"));
        assert!(!set(preset_actions(preset("viewer").unwrap())).contains("config"));
        assert_eq!(preset_actions(preset("pusher").unwrap()), vec!["push"]);
        assert!(preset("custodian").unwrap().capabilities.is_empty());
    }

    #[test]
    fn every_holdable_action_is_in_a_capability_and_every_other_one_is_fixed() {
        let in_caps: BTreeSet<&str> = CAPABILITIES.iter().flat_map(|c| c.actions.iter().copied()).collect();
        let fixed: BTreeSet<&str> = PRESETS.iter().flat_map(|p| p.fixed.iter().copied()).collect();
        for a in ACTIONS {
            match custom_roles::refusal(a.id) {
                None => assert!(in_caps.contains(a.id), "action {} is held by no capability", a.id),
                Some(_) => {
                    assert!(!in_caps.contains(a.id), "action {} a custom role may never hold is in a capability", a.id);
                    // an action no role may hold is either open or held outright (preset fixed, or by nobody)
                    assert!(a.open || fixed.contains(a.id) || a.roles.is_empty(), "{} is neither open nor fixed", a.id);
                }
            }
        }
        for id in &in_caps {
            assert!(actions::action(id).is_some(), "capability names unregistered action {id}");
        }
        for id in &fixed {
            assert!(custom_roles::refusal(id).is_some(), "fixed action {id} is something a custom role may hold");
        }
    }

    #[test]
    fn ids_are_unique_and_rows_are_complete() {
        for (i, c) in CAPABILITIES.iter().enumerate() {
            assert!(CAPABILITIES[i + 1..].iter().all(|d| d.id != c.id), "duplicate capability {}", c.id);
            assert!(!c.summary.is_empty() && !c.actions.is_empty(), "{}", c.id);
            assert!(c.id.contains('.') && c.id == c.id.to_ascii_lowercase(), "{}", c.id);
        }
        for g in GROUPS {
            assert!(CAPABILITIES.iter().any(|c| c.group == g), "empty group {}", g.as_str());
        }
    }

    #[test]
    fn surfaces_are_unique_and_cover_every_nav_page() {
        let mut seen = BTreeSet::new();
        for c in CAPABILITIES {
            for s in c.surfaces {
                assert!(seen.insert(*s), "surface {s} is in two capabilities");
                assert!(s.starts_with("nav:"), "{s}");
            }
        }
        for k in NAV_KEYS {
            let s = format!("nav:{k}");
            assert!(seen.contains(s.as_str()) || ALWAYS_SURFACES.contains(&s.as_str()), "page {k} unlocked by no capability");
        }
        for s in &seen {
            assert!(NAV_KEYS.contains(&&s[4..]), "unknown page {s}");
        }
    }

    /// E1 vocabulary rule, enforced from the Rust side over the dashboard's page table: every `NAV_PAGES` key is a mirrored nav key (role-view
    /// keys never change), no two pages share a label (case-insensitive), a label never carries the bare word "Registry", and a label of a page
    /// that has a counterpart at another scope ends in its scope. Skipped when the dashboard sources are not part of the checkout.
    #[test]
    fn nav_labels_unique() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../dashboard/src/ds/navLayout.js");
        let Ok(src) = std::fs::read_to_string(&path) else { return };
        let start = src.find("export const NAV_PAGES = {").expect("NAV_PAGES table");
        let body = &src[start..];
        let body = &body[..body.find("
}").expect("end of NAV_PAGES")];
        let mut pages: Vec<(String, String)> = Vec::new();
        for line in body.lines().skip(1) {
            let t = line.trim();
            let Some((key, rest)) = t.split_once(": {") else { continue };
            let key = key.trim_matches('\'').to_string();
            let Some(i) = rest.find("label: '") else { continue };
            let label = rest[i + 8..].split('\'').next().unwrap().to_string();
            pages.push((key, label));
        }
        assert!(pages.len() >= 15, "parsed {} pages", pages.len());
        let mut seen = BTreeSet::new();
        for (key, label) in &pages {
            assert!(NAV_KEYS.contains(&key.as_str()), "NAV_PAGES key {key} is not a mirrored nav key");
            assert!(seen.insert(label.to_lowercase()), "two pages share the label {label}");
            let lower = label.to_lowercase();
            assert!(!lower.split_whitespace().any(|w| w == "registry") || lower.contains("capmesh registry"), "bare Registry in {label}");
        }
        // control-tower is one roll-up with one name at every scope ("Actions", a deliberate label), so it carries no scope suffix.
        for k in ["agents", "tools"] {
            let label = &pages.iter().find(|(key, _)| key == k).unwrap().1;
            assert!(label.ends_with("(workspace)"), "{k} has a counterpart at organization scope, its label {label} must carry its scope");
        }
    }

    #[test]
    fn min_level_is_the_narrowest_level_its_actions_allow() {
        for c in CAPABILITIES {
            assert_eq!(narrowest_level(c.actions), Some(c.min_level), "{}", c.id);
        }
    }

    #[test]
    fn needs_exist_are_acyclic_level_compatible_and_conflict_free() {
        for c in CAPABILITIES {
            for n in c.needs {
                let need = capability(n).unwrap_or_else(|| panic!("{} needs unknown {n}", c.id));
                assert!(custom_roles::fits(c.min_level, need.min_level), "{} (at {:?}) cannot hold its need {n}", c.id, c.min_level);
                assert!(!need.conflicts.contains(&c.id), "{} needs {n}, which conflicts with it", c.id);
            }
            // the closure of the needs terminates without reaching the capability again
            let mut stack: Vec<&str> = c.needs.to_vec();
            let mut seen = BTreeSet::new();
            while let Some(n) = stack.pop() {
                assert_ne!(n, c.id, "needs cycle through {}", c.id);
                if seen.insert(n) {
                    stack.extend(capability(n).unwrap().needs.iter().copied());
                }
            }
            let closure: Vec<&str> = std::iter::once(c.id).chain(seen.iter().copied()).collect();
            assert_eq!(conflicting(&closure), None, "{} needs something it conflicts with", c.id);
        }
    }

    #[test]
    fn conflicts_are_symmetric_and_never_inside_a_preset() {
        for c in CAPABILITIES {
            for x in c.conflicts {
                let other = capability(x).unwrap_or_else(|| panic!("{} conflicts with unknown {x}", c.id));
                assert_ne!(*x, c.id);
                assert!(other.conflicts.contains(&c.id), "{} conflicts with {x} but not the reverse", c.id);
            }
        }
        for p in PRESETS {
            assert_eq!(conflicting(p.capabilities), None, "preset {}", p.id);
            assert_eq!(missing_need(p.capabilities), None, "preset {} is not closed under needs", p.id);
        }
    }

    #[test]
    fn no_capability_carries_stored_content_or_an_escalation() {
        for c in CAPABILITIES {
            assert!(!c.id.contains("content") && !c.id.contains("restore") && !c.id.contains("reident"), "{}", c.id);
            for a in c.actions {
                assert_eq!(custom_roles::refusal(a), None, "{} holds {a}", c.id);
                let def = actions::action(a).unwrap();
                assert_ne!(def.need, Some(crate::access::Privilege::Content), "{} holds content-tier {a}", c.id);
            }
        }
    }

    #[test]
    fn expand_is_registry_ordered_deduplicated_and_rejects_unknown_ids() {
        assert_eq!(expand(&["audit.read", "overview.view", "cost.view_totals"]).unwrap(), vec!["read", "audit", "audit.read"]);
        assert_eq!(expand::<&str>(&[]).unwrap(), Vec::<&str>::new());
        assert_eq!(expand(&["overview.view", "nope.nope"]).unwrap_err(), "nope.nope");
        assert_eq!(missing_need(&["debug.control"]), Some(("debug.control", "debug.inspect")));
        assert_eq!(conflicting(&["evidence.read", "roles.manage"]), Some(("evidence.read", "roles.manage")));
    }

    #[test]
    fn a_preset_role_expands_within_what_its_level_may_hold() {
        for (id, _, level, _) in BUILTIN {
            let p = preset(id).unwrap();
            for c in p.capabilities {
                assert!(custom_roles::fits(*level, capability(c).unwrap().min_level), "{id} holds {c} above its level");
            }
        }
    }

    #[test]
    fn every_metric_names_a_known_capability_once() {
        for (i, (m, c)) in METRIC_CAPS.iter().enumerate() {
            assert!(capability(c).is_some(), "{m} needs unknown {c}");
            assert!(METRIC_CAPS[i + 1..].iter().all(|(n, _)| n != m), "metric {m} listed twice");
        }
        assert_eq!(metric_capability("spend"), Some("cost.view_totals"));
        assert_eq!(metric_capability("nope"), None);
        assert_eq!(capability_for_action("rules.edit"), Some("guard.manage"));
        assert_eq!(capability_for_action("content"), None);
    }

    #[test]
    fn the_schema_lists_everything_the_page_renders() {
        let s = schema();
        assert_eq!(s["capabilities"].as_array().unwrap().len(), CAPABILITIES.len());
        assert_eq!(s["presets"].as_array().unwrap().len(), BUILTIN.len());
        assert_eq!(s["levels"], json!(["org", "department", "workspace", "application", "agent", "namespace"]));
        assert_eq!(s["density"], json!(["simple", "full"]));
        assert_eq!(s["groups"].as_array().unwrap().len(), 5);
        let viewer = s["presets"].as_array().unwrap().iter().find(|p| p["id"] == "viewer").unwrap();
        assert!(viewer["actions"].as_array().unwrap().contains(&json!("read")));
    }
}
