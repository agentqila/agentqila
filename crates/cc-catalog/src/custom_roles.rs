//! Custom roles and the namespace-admin template (access plan, phase C).
//!
//! A custom role is `{id, name, description, level, actions}`: a named set of ids from the action registry
//! ([`crate::actions::ACTIONS`]) with the level it is assigned at (`org`, `department`, `workspace`, `namespace`). It
//! adds no policy of its own: [`crate::decide::decide`] and [`crate::delegated::decide`] treat an assignment as extra
//! grants, narrowed by the org role ceiling exactly like a catalog grant, and refuse the same things they refuse today.
//!
//! Rules (every one is checked here, never by the host):
//! - an action must be registered; stored content (anything the registry marks content tier, restoring it, and
//!   `delegated.content.read`) is never included; actions that are not privileges (open ones, held by a role such as the
//!   custodian or the push token, decided by the registry engine, re-identification) and appointing or revoking
//!   delegated roles are refused, so a custom role cannot escalate;
//! - a role may not contain an action above its level ([`fits`]);
//! - names are 3-64 characters of letters, digits, space, `-` or `_`, start with a letter or digit and are unique
//!   (compared by slug); the built-in roles are immutable and their ids and names are reserved.
//!
//! JSON entry (through `effective_access::handle`, ops `role_*`): `role_catalog`, `role_validate`, `role_assign_check`,
//! `role_delete_check`.
use crate::access::Privilege;
use crate::actions::{self, ResourceKind};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// The built-in template assignable at a namespace: manage on the namespace's assets, grants and settings, never its
/// stored content.
pub const NAMESPACE_ADMIN: &str = "namespace_admin";

/// The level a role is assigned at.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Level {
    /// The organization.
    Org,
    /// A department.
    Department,
    /// A workspace.
    Workspace,
    /// A namespace.
    Namespace,
    /// An application (below a workspace).
    Application,
    /// An agent (below an application).
    Agent,
}

impl Level {
    /// The lower-case name.
    pub fn as_str(self) -> &'static str {
        match self {
            Level::Org => "org",
            Level::Department => "department",
            Level::Workspace => "workspace",
            Level::Namespace => "namespace",
            Level::Application => "application",
            Level::Agent => "agent",
        }
    }

    /// Position on the governance ladder `org > department > workspace > application > agent` (0 = broadest);
    /// `None` for the namespace, which is the catalog-side level and sits on its own branch.
    pub fn rank(self) -> Option<u8> {
        match self {
            Level::Org => Some(0),
            Level::Department => Some(1),
            Level::Workspace => Some(2),
            Level::Application => Some(3),
            Level::Agent => Some(4),
            Level::Namespace => None,
        }
    }
}

/// The four levels the role catalog (`role_catalog`) has always listed, broadest first.
pub const LEVELS: [Level; 4] = [Level::Org, Level::Department, Level::Workspace, Level::Namespace];

/// Every level a role can be assigned at: the governance ladder, then the catalog-side namespace.
pub const ALL_LEVELS: [Level; 6] =
    [Level::Org, Level::Department, Level::Workspace, Level::Application, Level::Agent, Level::Namespace];

/// One built-in role: id, display name, level, summary.
pub const BUILTIN: &[(&str, &str, Level, &str)] = &[
    ("admin", "Admin", Level::Org, "Everything the dashboard offers, in every workspace"),
    ("operator", "Operator", Level::Org, "Operate: runs, datasets, annotations; no settings, no accounts"),
    ("viewer", "Viewer", Level::Org, "Read metrics, runs and counts"),
    ("custodian", "Custodian", Level::Org, "Approves and releases re-identification; nothing else"),
    ("pusher", "Pusher", Level::Org, "Pushes telemetry; cannot sign in"),
    ("department_admin", "Department admin", Level::Department, "Administers one department's workspaces"),
    ("application_owner", "Application owner", Level::Workspace, "Manages one application"),
    ("auditor", "Auditor", Level::Org, "Reads audit log and evidence; no content, no writes"),
    ("workspace_admin", "Workspace admin", Level::Workspace, "Administers one workspace"),
    (NAMESPACE_ADMIN, "Namespace admin", Level::Namespace,
     "Manages the namespace's assets, grants and settings; never its stored content"),
];

/// The actions the built-in namespace admin holds (informational: its power is a manage grant on the namespace, which
/// the registry's namespace actions then follow).
pub const NAMESPACE_ADMIN_ACTIONS: &[&str] = &["run.debug.list", "run.debug.control"];

/// Longest description.
pub const MAX_DESCRIPTION: usize = 500;
/// Most actions in one role.
pub const MAX_ACTIONS: usize = 64;

/// Lower-case slug of a name: letters and digits, runs of anything else one `_`, no leading or trailing `_`.
pub fn slug(name: &str) -> String {
    let mut out = String::new();
    for c in name.chars() {
        if c.is_ascii_alphanumeric() {
            out.push(c.to_ascii_lowercase());
        } else if !out.is_empty() && !out.ends_with('_') {
            out.push('_');
        }
    }
    out.trim_end_matches('_').to_string()
}

/// Whether `id` or a name's slug is a built-in role's (so it is reserved).
pub fn is_reserved(slug_or_id: &str) -> bool {
    let s = slug(slug_or_id);
    s == "org_admin" || s == "organization_admin" || BUILTIN.iter().any(|(id, name, _, _)| *id == s || slug(name) == s)
}

/// Why a registered action cannot be in a custom role; `None` when it can. Unknown ids are `unknown_action`.
pub fn refusal(id: &str) -> Option<&'static str> {
    let Some(a) = actions::action(id) else { return Some("unknown_action") };
    if a.open {
        return Some("not_a_privilege");
    }
    if id == "delegated.content.read" || a.need == Some(Privilege::Content) || id == "restore" || id == "content.restore" {
        return Some("content_action");
    }
    if id.starts_with("delegated.") {
        return match id {
            "delegated.grant" | "delegated.revoke" | "delegated.workspace.move_department" => Some("escalation"),
            _ => None,
        };
    }
    if id.starts_with("registry.") {
        return Some("engine_only");
    }
    if id.starts_with("privacy_") || a.need.is_none() {
        return Some("role_only");
    }
    None
}

/// The level an action operates at (the narrowest level it makes sense on).
pub fn action_level(id: &str) -> Option<Level> {
    let a = actions::action(id)?;
    Some(match id {
        "delegated.application.manage" | "delegated.application.view" => Level::Application,
        "delegated.workspace.administer" | "delegated.workspace.view" | "delegated.application.approve_onboarding"
        | "read" | "token" => Level::Workspace,
        "delegated.workspace.create" | "delegated.department.policy" | "delegated.department.view" | "delegated.department.read_metrics"
        | "delegated.delegations.read" => Level::Department,
        _ if a.kind == ResourceKind::Namespace => Level::Namespace,
        _ => Level::Org,
    })
}

/// Whether a role at `role_level` may contain an action operating at `action`: nothing above its level. The
/// namespace branch (org > catalog > namespace) and the governance branch (org > department > workspace) are separate.
pub fn fits(role_level: Level, action: Level) -> bool {
    match (role_level.rank(), action.rank()) {
        (Some(0), _) => true,
        (Some(r), Some(a)) => a >= r,
        (None, _) => action == Level::Namespace,
        (Some(_), None) => false,
    }
}

/// One assignment of a role to a node, as `decide` and `delegated::decide` take it. For a custom role the host sends
/// the role's stored actions; they are re-checked here ([`RoleAssignment::actions_held`]).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RoleAssignment {
    /// The role id (`crole_...`, or [`NAMESPACE_ADMIN`]).
    pub role: String,
    /// The role's name, for the source label.
    #[serde(default)]
    pub name: String,
    /// The level the role is assigned at.
    pub level: Level,
    /// The node it is assigned on (an org, department, workspace or namespace id).
    pub node: String,
    /// A custom role's stored actions.
    #[serde(default)]
    pub actions: Vec<String>,
}

impl RoleAssignment {
    /// The registered actions this assignment really holds: the stored ones that pass every rule of this module (a
    /// row edited by hand cannot widen a role), or the built-in template's.
    pub fn actions_held(&self) -> Vec<&'static str> {
        if self.role == NAMESPACE_ADMIN {
            return NAMESPACE_ADMIN_ACTIONS.to_vec();
        }
        actions::ACTIONS
            .iter()
            .filter(|a| self.actions.iter().any(|x| x == a.id))
            .filter(|a| refusal(a.id).is_none() && action_level(a.id).map(|l| fits(self.level, l)).unwrap_or(false))
            .map(|a| a.id)
            .collect()
    }

    /// The label a view shows for where the access comes from.
    pub fn source(&self) -> String {
        format!("custom:{}", if self.name.is_empty() { &self.role } else { &self.name })
    }

    /// The label shown as the role's name.
    pub fn label(&self) -> &str {
        if self.name.is_empty() { &self.role } else { &self.name }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RoleIn {
    #[serde(default)]
    id: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    description: String,
    level: String,
    #[serde(default)]
    actions: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Existing {
    id: String,
    name: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Validate {
    role: RoleIn,
    #[serde(default)]
    existing: Vec<Existing>,
}

fn parse_level(s: &str) -> Option<Level> {
    ALL_LEVELS.iter().copied().find(|l| l.as_str() == s)
}

fn id_ok(id: &str) -> bool {
    id.len() == 22 && id.starts_with("crole_") && id[6..].bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn name_ok(name: &str) -> bool {
    let n = name.chars().count();
    (3..=64).contains(&n)
        && name == name.trim()
        && name.chars().next().map(|c| c.is_ascii_alphanumeric()).unwrap_or(false)
        && name.chars().all(|c| c.is_ascii_alphanumeric() || c == ' ' || c == '-' || c == '_')
        && !slug(name).is_empty()
}

fn refuse(reason: &str, action: Option<&str>) -> Value {
    let mut v = json!({"allowed": false, "reason": reason});
    if let Some(a) = action {
        v["action"] = json!(a);
    }
    v
}

/// Validate a custom role for create (`existing` lists the other roles' ids and names) or update. The answer is
/// `{allowed: true, role: {id, name, slug, description, level, actions}}` with the actions in registry order and
/// deduplicated, or `{allowed: false, reason, action?}`.
fn validate(v: Validate) -> Value {
    let r = v.role;
    if is_reserved(&r.id) && !r.id.is_empty() || BUILTIN.iter().any(|(id, _, _, _)| *id == r.id) {
        return refuse("builtin_immutable", None);
    }
    if !id_ok(&r.id) {
        return refuse("invalid_id", None);
    }
    if !name_ok(&r.name) {
        return refuse("invalid_name", None);
    }
    let s = slug(&r.name);
    if is_reserved(&s) {
        return refuse("reserved_name", None);
    }
    if v.existing.iter().any(|e| e.id != r.id && (slug(&e.name) == s)) {
        return refuse("name_taken", None);
    }
    if r.description.chars().count() > MAX_DESCRIPTION {
        return refuse("description_too_long", None);
    }
    let Some(level) = parse_level(&r.level) else { return refuse("invalid_level", None) };
    if r.actions.is_empty() {
        return refuse("empty_actions", None);
    }
    if r.actions.len() > MAX_ACTIONS {
        return refuse("too_many_actions", None);
    }
    for a in &r.actions {
        if let Some(why) = refusal(a) {
            return refuse(why, Some(a));
        }
        if !action_level(a).map(|l| fits(level, l)).unwrap_or(false) {
            return refuse("above_level", Some(a));
        }
    }
    let actions: Vec<&str> = actions::ACTIONS.iter().map(|a| a.id).filter(|id| r.actions.iter().any(|x| x == id)).collect();
    json!({"allowed": true, "role": {
        "id": r.id, "name": r.name, "slug": s, "description": r.description, "level": level.as_str(), "actions": actions,
    }})
}

/// The catalog the role builder draws from: built-in roles, and every registry action with its level and whether a
/// custom role may hold it (and why not).
fn catalog() -> Value {
    let builtin: Vec<Value> = BUILTIN
        .iter()
        .map(|(id, name, level, summary)| {
            json!({"id": id, "name": name, "level": level.as_str(), "summary": summary,
                   "assignable": *id == NAMESPACE_ADMIN,
                   "actions": if *id == NAMESPACE_ADMIN { json!(NAMESPACE_ADMIN_ACTIONS) } else { Value::Null }})
        })
        .collect();
    let acts: Vec<Value> = actions::ACTIONS
        .iter()
        .filter(|a| !a.open)
        .map(|a| {
            let why = refusal(a.id);
            json!({"id": a.id, "summary": a.summary, "level": action_level(a.id).map(Level::as_str),
                   "eligible": why.is_none(), "reason": why})
        })
        .collect();
    json!({"builtin": builtin, "actions": acts, "levels": LEVELS.iter().map(|l| l.as_str()).collect::<Vec<_>>()})
}

/// Who assigns, as the host reports it: the capabilities held at the target node (an org admin holds every one).
#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Assigner {
    #[serde(default)]
    org_admin: bool,
    #[serde(default)]
    capabilities: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AssignCheck {
    role: String,
    level: String,
    node_kind: String,
    #[serde(default)]
    principal_kind: String,
    /// A custom role's capabilities (role-based views). Absent for a role without any: the older checks only.
    #[serde(default)]
    capabilities: Vec<String>,
    /// The assigner; when present the no-escalation rules run.
    #[serde(default)]
    assigner: Option<Assigner>,
    /// The assigner and the assignee are the same principal.
    #[serde(default)]
    self_assign: bool,
    /// The role is archived: it cannot be newly assigned.
    #[serde(default)]
    archived: bool,
    /// The target node lies inside the node that owns the role (always true for an org-owned role).
    #[serde(default = "node_in_owner_default")]
    node_in_owner: bool,
}

fn node_in_owner_default() -> bool {
    true
}

/// May a role of `level` be assigned on a node of `node_kind`, to this kind of principal? A built-in role is
/// assignable here only when it is the namespace-admin template.
fn assign_check(a: AssignCheck) -> Value {
    if BUILTIN.iter().any(|(id, _, _, _)| *id == a.role) && a.role != NAMESPACE_ADMIN {
        return refuse("builtin_not_assignable", None);
    }
    let Some(level) = parse_level(&a.level) else { return refuse("invalid_level", None) };
    if a.role == NAMESPACE_ADMIN && level != Level::Namespace {
        return refuse("level_mismatch", None);
    }
    if a.node_kind != level.as_str() {
        return refuse("level_mismatch", None);
    }
    if !matches!(a.principal_kind.as_str(), "" | "user" | "group") {
        return refuse("principal_kind", None);
    }
    if a.archived {
        return refuse("role_archived", None);
    }
    if !a.node_in_owner {
        return refuse("outside_owner_scope", None);
    }
    if let Some(who) = &a.assigner {
        // the assigner must hold what the role gives, at the target node; nobody grants themselves more than they hold
        if !who.org_admin && !crate::role_rules::holder_holds(false, &who.capabilities, crate::role_rules::OWNER_ADMIN_CAPABILITY) {
            return refuse("roles_manage_required", None);
        }
        for cap in &a.capabilities {
            if !crate::role_rules::holder_holds(who.org_admin, &who.capabilities, cap) {
                let mut out = refuse(if a.self_assign { "self_escalation" } else { "not_held_by_assigner" }, None);
                out["capability"] = json!(cap);
                return out;
            }
        }
    }
    json!({"allowed": true})
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DeleteCheck {
    #[serde(default)]
    id: String,
    #[serde(default)]
    assignments: u64,
}

fn delete_check(d: DeleteCheck) -> Value {
    if BUILTIN.iter().any(|(id, _, _, _)| *id == d.id) {
        return refuse("builtin_immutable", None);
    }
    if d.assignments > 0 {
        return refuse("role_in_use", None);
    }
    json!({"allowed": true})
}

/// [`validate`] on a JSON request (`{role, existing}`), for the v2 save check.
pub(crate) fn validate_value(v: Value) -> Value {
    match serde_json::from_value::<Validate>(v) {
        Ok(x) => validate(x),
        Err(_) => refuse("invalid_request", None),
    }
}

/// JSON in, JSON out for the `role_*` ops (no `ok` key; the caller adds it).
pub fn handle(v: Value) -> Value {
    let op = v.get("op").and_then(Value::as_str).unwrap_or("").to_string();
    let mut v = v;
    if let Some(m) = v.as_object_mut() {
        m.remove("op");
    }
    let bad = || json!({"ok": false, "error": "invalid_request"});
    let mut out = match op.as_str() {
        "role_catalog" => catalog(),
        "role_schema" => crate::role_caps::schema(),
        "role_validate" => match serde_json::from_value::<Validate>(v) {
            Ok(x) => validate(x),
            Err(_) => return bad(),
        },
        "role_assign_check" => match serde_json::from_value::<AssignCheck>(v) {
            Ok(x) => assign_check(x),
            Err(_) => return bad(),
        },
        "role_delete_check" => match serde_json::from_value::<DeleteCheck>(v) {
            Ok(x) => delete_check(x),
            Err(_) => return bad(),
        },
        other => {
            return crate::role_rules::handle(other, v).unwrap_or_else(|| json!({"ok": false, "error": "unknown_op"}));
        }
    };
    out["ok"] = Value::Bool(true);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "crole_0123456789abcdef";

    fn check(role: Value, existing: Value) -> Value {
        handle(json!({"op": "role_validate", "role": role, "existing": existing}))
    }

    fn ok_role() -> Value {
        json!({"id": ID, "name": "Security reviewer", "description": "d", "level": "org", "actions": ["read", "audit"]})
    }

    #[test]
    fn a_valid_role_comes_back_normalized_in_registry_order() {
        let mut r = ok_role();
        r["actions"] = json!(["audit", "read", "read"]);
        let out = check(r, json!([]));
        assert_eq!(out["allowed"], json!(true), "{out}");
        assert_eq!(out["role"]["actions"], json!(["read", "audit"]));
        assert_eq!(out["role"]["slug"], json!("security_reviewer"));
    }

    #[test]
    fn unknown_content_and_escalating_actions_are_refused() {
        for (a, why) in [
            ("nope", "unknown_action"), ("content", "content_action"), ("content.view", "content_action"),
            ("write", "content_action"), ("export", "content_action"), ("restore", "content_action"),
            ("run.debug.list_content", "content_action"), ("delegated.content.read", "content_action"),
            ("delegated.grant", "escalation"), ("delegated.revoke", "escalation"),
            ("delegated.workspace.move_department", "escalation"), ("registry.approve", "engine_only"),
            ("push", "role_only"), ("privacy_reident_approve", "role_only"), ("privacy_reident_request", "role_only"),
            ("public", "not_a_privilege"),
        ] {
            let mut r = ok_role();
            r["actions"] = json!(["read", a]);
            let out = check(r, json!([]));
            assert_eq!((out["allowed"].clone(), out["reason"].clone(), out["action"].clone()), (json!(false), json!(why), json!(a)));
        }
    }

    #[test]
    fn every_content_tier_registry_action_is_refused() {
        for a in actions::ACTIONS.iter().filter(|a| a.need == Some(Privilege::Content)) {
            assert_eq!(refusal(a.id), Some("content_action"), "{}", a.id);
        }
    }

    #[test]
    fn a_role_may_not_hold_actions_above_its_level() {
        let at = |level: &str, actions: Value| {
            let mut r = ok_role();
            r["level"] = json!(level);
            r["actions"] = actions;
            check(r, json!([]))
        };
        assert_eq!(at("namespace", json!(["run.debug.list", "run.debug.control"]))["allowed"], json!(true));
        assert_eq!(at("namespace", json!(["read"]))["reason"], json!("above_level"));
        assert_eq!(at("workspace", json!(["read", "delegated.workspace.view"]))["allowed"], json!(true));
        assert_eq!(at("workspace", json!(["delegated.department.view"]))["reason"], json!("above_level"));
        assert_eq!(at("workspace", json!(["config"]))["reason"], json!("above_level"));
        assert_eq!(at("department", json!(["delegated.department.view", "delegated.workspace.view"]))["allowed"], json!(true));
        assert_eq!(at("department", json!(["run.debug.list"]))["reason"], json!("above_level"));
        assert_eq!(at("org", json!(["run.debug.list", "config", "delegated.audit.read"]))["allowed"], json!(true));
        assert_eq!(at("galaxy", json!(["read"]))["reason"], json!("invalid_level"));
        assert_eq!(at("org", json!([]))["reason"], json!("empty_actions"));
    }

    #[test]
    fn the_ladder_has_application_and_agent_below_workspace() {
        assert_eq!((Level::Application.as_str(), Level::Agent.as_str()), ("application", "agent"));
        // org > department > workspace > application > agent: a role holds actions at its level or narrower
        let ladder = [Level::Org, Level::Department, Level::Workspace, Level::Application, Level::Agent];
        for (i, role) in ladder.iter().enumerate() {
            for (j, action) in ladder.iter().enumerate() {
                assert_eq!(fits(*role, *action), role == &Level::Org || j >= i, "{role:?} holds {action:?}");
            }
        }
        // the namespace branch stays separate
        assert!(fits(Level::Namespace, Level::Namespace) && !fits(Level::Namespace, Level::Application));
        assert!(!fits(Level::Application, Level::Namespace) && !fits(Level::Workspace, Level::Namespace));
        assert!(fits(Level::Org, Level::Namespace));
        let at = |level: &str, actions: Value| {
            let mut r = ok_role();
            r["level"] = json!(level);
            r["actions"] = actions;
            check(r, json!([]))
        };
        assert_eq!(at("application", json!(["delegated.application.view"]))["allowed"], json!(true));
        assert_eq!(at("agent", json!(["delegated.application.view"]))["reason"], json!("above_level"));
        assert_eq!(at("application", json!(["read"]))["reason"], json!("above_level"));
        assert_eq!(at("workspace", json!(["delegated.application.manage", "read"]))["allowed"], json!(true));
        assert_eq!(at("department", json!(["delegated.application.manage"]))["allowed"], json!(true));
        let a = handle(json!({"op": "role_assign_check", "role": ID, "level": "application", "node_kind": "application", "principal_kind": "user"}));
        assert_eq!(a["allowed"], json!(true));
        // the legacy catalog list of levels is unchanged; the full ladder comes from role_schema
        let c = handle(json!({"op": "role_catalog"}));
        assert_eq!(c["levels"], json!(["org", "department", "workspace", "namespace"]));
    }

    #[test]
    fn assignment_needs_what_the_role_gives_and_never_self_escalates() {
        let a = |extra: Value| {
            let mut v = json!({"op": "role_assign_check", "role": ID, "level": "workspace", "node_kind": "workspace",
                               "principal_kind": "user", "capabilities": ["runs.view_rows", "cost.view_totals"]});
            for (k, x) in extra.as_object().unwrap() {
                v[k] = x.clone();
            }
            handle(v)
        };
        assert_eq!(a(json!({}))["allowed"], json!(true), "no assigner: the older checks only");
        assert_eq!(a(json!({"assigner": {"org_admin": true}}))["allowed"], json!(true));
        let holds = json!({"capabilities": ["workspaces.administer", "runs.view_rows", "cost.view_totals"]});
        assert_eq!(a(json!({"assigner": holds}))["allowed"], json!(true));
        let short = json!({"capabilities": ["workspaces.administer", "runs.view_rows"]});
        let out = a(json!({"assigner": short}));
        assert_eq!((out["reason"].clone(), out["capability"].clone()), (json!("not_held_by_assigner"), json!("cost.view_totals")));
        assert_eq!(a(json!({"assigner": short, "self_assign": true}))["reason"], json!("self_escalation"));
        assert_eq!(a(json!({"assigner": {"capabilities": ["runs.view_rows", "cost.view_totals"]}}))["reason"], json!("roles_manage_required"));
        assert_eq!(a(json!({"archived": true}))["reason"], json!("role_archived"));
        assert_eq!(a(json!({"node_in_owner": false}))["reason"], json!("outside_owner_scope"));
    }

    #[test]
    fn role_schema_is_served_through_handle() {
        let s = handle(json!({"op": "role_schema"}));
        assert_eq!(s["ok"], json!(true));
        assert!(s["capabilities"].as_array().unwrap().iter().any(|c| c["id"] == "roles.manage" && c["tier"] == "sensitive"));
        assert_eq!(s["levels"].as_array().unwrap().len(), 6);
        assert!(s["capabilities"].as_array().unwrap().iter().all(|c| c["id"].as_str().unwrap().find("content").is_none()));
    }

    #[test]
    fn names_are_slug_safe_unique_and_not_built_in() {
        let name = |n: &str, existing: Value| {
            let mut r = ok_role();
            r["name"] = json!(n);
            check(r, existing)["reason"].clone()
        };
        assert_eq!(name("ab", json!([])), json!("invalid_name"));
        assert_eq!(name(&"x".repeat(65), json!([])), json!("invalid_name"));
        assert_eq!(name(" Leading", json!([])), json!("invalid_name"));
        assert_eq!(name("bad/name", json!([])), json!("invalid_name"));
        assert_eq!(name("Admin", json!([])), json!("reserved_name"));
        assert_eq!(name("Department admin", json!([])), json!("reserved_name"));
        assert_eq!(name("workspace-admin", json!([])), json!("reserved_name"));
        assert_eq!(name("Namespace admin", json!([])), json!("reserved_name"));
        let taken = json!([{"id": "crole_ffffffffffffffff", "name": "security  reviewer"}]);
        assert_eq!(name("Security reviewer", taken), json!("name_taken"));
        let itself = json!([{"id": ID, "name": "Security reviewer"}]);
        assert_eq!(name("Security reviewer", itself), Value::Null, "an update keeps its own name");
        assert_eq!(name("a".repeat(64).as_str(), json!([])), Value::Null);
    }

    #[test]
    fn built_in_ids_are_reserved_and_immutable() {
        for id in ["admin", "viewer", "namespace_admin", "department_admin", "auditor"] {
            let mut r = ok_role();
            r["id"] = json!(id);
            assert_eq!(check(r, json!([]))["reason"], json!("builtin_immutable"), "{id}");
        }
        let mut r = ok_role();
        r["id"] = json!("whatever");
        assert_eq!(check(r, json!([]))["reason"], json!("invalid_id"));
        let del = |id: &str, n: u64| handle(json!({"op": "role_delete_check", "id": id, "assignments": n}));
        assert_eq!(del("admin", 0)["reason"], json!("builtin_immutable"));
        assert_eq!(del(ID, 2)["reason"], json!("role_in_use"));
        assert_eq!(del(ID, 0)["allowed"], json!(true));
    }

    #[test]
    fn assignment_follows_the_level() {
        let a = |role: &str, level: &str, kind: &str| {
            handle(json!({"op": "role_assign_check", "role": role, "level": level, "node_kind": kind, "principal_kind": "user"}))
        };
        assert_eq!(a(ID, "namespace", "namespace")["allowed"], json!(true));
        assert_eq!(a(ID, "namespace", "workspace")["reason"], json!("level_mismatch"));
        assert_eq!(a("namespace_admin", "namespace", "namespace")["allowed"], json!(true));
        assert_eq!(a("namespace_admin", "org", "org")["reason"], json!("level_mismatch"));
        assert_eq!(a("admin", "org", "org")["reason"], json!("builtin_not_assignable"));
        let g = handle(json!({"op": "role_assign_check", "role": ID, "level": "org", "node_kind": "org", "principal_kind": "agent"}));
        assert_eq!(g["reason"], json!("principal_kind"));
    }

    #[test]
    fn the_catalog_marks_why_an_action_is_not_offered() {
        let c = handle(json!({"op": "role_catalog"}));
        let acts = c["actions"].as_array().unwrap();
        let get = |id: &str| acts.iter().find(|a| a["id"] == id).unwrap().clone();
        assert_eq!((get("content")["eligible"].clone(), get("content")["reason"].clone()), (json!(false), json!("content_action")));
        assert_eq!(get("read")["eligible"], json!(true));
        assert!(c["builtin"].as_array().unwrap().iter().any(|b| b["id"] == "namespace_admin" && b["assignable"] == true));
    }

    #[test]
    fn a_tampered_stored_action_list_cannot_widen_a_role() {
        let a = RoleAssignment {
            role: ID.into(), name: "x".into(), level: Level::Workspace, node: "ws_1".into(),
            actions: vec!["read".into(), "content".into(), "config".into(), "nope".into(), "delegated.grant".into()],
        };
        assert_eq!(a.actions_held(), vec!["read"]);
        assert_eq!(a.source(), "custom:x");
    }
}
