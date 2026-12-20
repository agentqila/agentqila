//! Delegated administration (enterprise model D-E1): department admin, application owner and auditor.
//!
//! These are scoped grants of authority, never inferred from membership and never a data ceiling: like the custodian
//! role, each is its own role string with no [`crate::access::role_ceiling`] (a delegated admin reads no metrics by
//! role alone). Authority comes from the `delegated.*` actions in [`crate::actions`], decided here from SCOPE FACTS the
//! host passes in: the caller's delegated scopes (department ids, application ids, workspace-admin workspaces, the
//! auditor scope) and the resource's ancestry (org, department, workspace, application).
//!
//! Rules, in order (deny wins):
//! 1. an unknown action or role is denied (`unknown_action`, `unknown_role`);
//! 2. a resource in another organization is denied for everyone (`cross_org`);
//! 3. stored content and secrets are never reached through delegation (`content_separate_grant`), and nothing may be
//!    set above the policy of the layer above (`above_policy`);
//! 4. the organization admin (dashboard role `admin` in the same organization) holds every other action (`org_admin`);
//! 5. a delegated role holds an action only on a resource inside its scope; appointing needs strictly more power than
//!    the role appointed (department admins and auditors: org admins only; workspace admins: department admins of
//!    that department; application owners: workspace or department admins over that application);
//! 6. otherwise denied: `cross_department` (a department admin acting in another department), `auditor_read_only`,
//!    `move_out_needs_org_admin`, `escalation` or `not_delegated`.
//!
//! The generic [`crate::decide::decide`] refuses every `delegated.*` action (`delegated_engine_required`), so no role
//! ceiling or grant stands in for this engine.
use crate::access::{role_ceiling, Privilege};
use crate::custom_roles::{Level, RoleAssignment};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// Department admin: one or more departments and their workspaces.
pub const DEPARTMENT_ADMIN: &str = "department_admin";
/// Application owner: one application.
pub const APPLICATION_OWNER: &str = "application_owner";
/// Auditor: the organization or listed departments, read only.
pub const AUDITOR: &str = "auditor";
/// The existing workspace admin (a membership role), named here as an appointment target and a scope fact.
pub const WORKSPACE_ADMIN: &str = "workspace_admin";

/// The delegated roles stored as delegations, in display order.
pub const ROLES: &[&str] = &[DEPARTMENT_ADMIN, APPLICATION_OWNER, AUDITOR];

/// Whether `role` is one of the delegated role strings.
pub fn is_delegated_role(role: &str) -> bool {
    ROLES.contains(&role)
}

/// The auditor scope of a caller.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuditorScope {
    /// Org-wide auditor.
    #[serde(default)]
    pub org: bool,
    /// Departments audited.
    #[serde(default)]
    pub departments: Vec<String>,
}

/// The caller's delegated scopes (the shape `delegated_scopes` returns, plus the workspace-admin fact).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scopes {
    /// Departments administered.
    #[serde(default)]
    pub department_admin: Vec<String>,
    /// Applications owned.
    #[serde(default)]
    pub application_owner: Vec<String>,
    /// Auditor scope.
    #[serde(default)]
    pub auditor: AuditorScope,
    /// Workspaces where the caller is a workspace admin (membership fact).
    #[serde(default)]
    pub workspace_admin: Vec<String>,
    /// Custom roles assigned to the caller (phase C): each holds the `delegated.*` actions it lists on its node, never
    /// past the dashboard role's ceiling ([`custom_holds`]).
    #[serde(default)]
    pub custom: Vec<RoleAssignment>,
}

/// Who asks.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Actor {
    /// Who.
    #[serde(default)]
    pub sub: String,
    /// The dashboard role (`admin` is the organization admin of `org_id`).
    #[serde(default)]
    pub role: String,
    /// The caller's organization.
    #[serde(default)]
    pub org_id: String,
    /// Delegated scopes.
    #[serde(default)]
    pub scopes: Scopes,
}

/// The resource's ancestry (narrower levels empty when the resource is above them).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Lineage {
    /// Organization.
    #[serde(default)]
    pub org_id: String,
    /// Department.
    #[serde(default)]
    pub department_id: String,
    /// Workspace.
    #[serde(default)]
    pub workspace_id: String,
    /// Application.
    #[serde(default)]
    pub application_id: String,
}

/// One delegated decision request.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Ask {
    /// The caller.
    pub actor: Actor,
    /// A `delegated.*` action id.
    pub action: String,
    /// The resource's ancestry.
    #[serde(default)]
    pub resource: Lineage,
    /// For `delegated.grant` / `delegated.revoke`: the role appointed or removed.
    #[serde(default)]
    pub target_role: String,
    /// True when the change would set something above the layer above (org policy, workspace policy).
    #[serde(default)]
    pub exceeds_policy: bool,
}

/// The answer.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Verdict {
    /// Allowed or not.
    pub allowed: bool,
    /// Why.
    pub reason: &'static str,
    /// The role the allowance came through (`org_admin`, `department_admin`, ...), absent when denied.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub held_as: Option<&'static str>,
}

fn deny(reason: &'static str) -> Verdict {
    Verdict { allowed: false, reason, held_as: None }
}

fn allow(as_role: &'static str) -> Verdict {
    Verdict { allowed: true, reason: "delegated", held_as: Some(as_role) }
}

/// The delegated actions: (id, roles holding it in scope, write?, summary). Org admins hold every one except the
/// `never` ones.
pub const ACTIONS: &[(&str, &[&str], bool, &str)] = &[
    ("delegated.workspace.create", &[DEPARTMENT_ADMIN], true, "Create a workspace inside the department"),
    ("delegated.workspace.administer", &[DEPARTMENT_ADMIN, WORKSPACE_ADMIN], true, "Administer a workspace (members, defaults, tokens)"),
    ("delegated.workspace.move_department", &[], true, "Move a workspace out of its department (org admin only)"),
    ("delegated.department.policy", &[DEPARTMENT_ADMIN], true, "Set department policy within org-mandated limits"),
    ("delegated.department.view", &[DEPARTMENT_ADMIN], false, "See the department's workspaces' metrics, runs, cost, agents, applications"),
    ("delegated.workspace.view", &[DEPARTMENT_ADMIN, WORKSPACE_ADMIN], false, "See a workspace's metrics, runs, cost, agents"),
    ("delegated.department.read_metrics", &[DEPARTMENT_ADMIN], false, "Read aggregates and run metadata of the department's workspaces (never stored content)"),
    ("delegated.application.approve_onboarding", &[DEPARTMENT_ADMIN], true, "Approve application onboarding"),
    ("delegated.application.manage", &[DEPARTMENT_ADMIN, WORKSPACE_ADMIN, APPLICATION_OWNER], true, "Rotate the credential, edit the use list, evaluation settings, agent registry"),
    ("delegated.application.view", &[DEPARTMENT_ADMIN, WORKSPACE_ADMIN, APPLICATION_OWNER], false, "See an application's runs, health, evaluation"),
    ("delegated.audit.read", &[AUDITOR], false, "Read audit log, decisions, configuration history, evaluation evidence, would-deny records"),
    ("delegated.delegations.read", &[DEPARTMENT_ADMIN, AUDITOR], false, "List the delegations in scope"),
    ("delegated.grant", &[DEPARTMENT_ADMIN, WORKSPACE_ADMIN], true, "Appoint a delegated role (strictly weaker than one's own)"),
    ("delegated.revoke", &[DEPARTMENT_ADMIN, WORKSPACE_ADMIN], true, "Remove a delegated role (same rule as appointing)"),
    ("delegated.content.read", &[], false, "Read stored content or secrets (never through delegation)"),
];

const NEVER: &[&str] = &["delegated.content.read"];

fn has(list: &[String], id: &str) -> bool {
    !id.is_empty() && list.iter().any(|x| x == id)
}

/// Power rank used for appointments: one may appoint only a strictly weaker role.
fn rank(role: &str) -> u8 {
    match role {
        "org_admin" => 4,
        DEPARTMENT_ADMIN => 3,
        WORKSPACE_ADMIN => 2,
        APPLICATION_OWNER => 1,
        _ => 0,
    }
}

/// Whether the caller holds `role` over `r` (scope coverage).
fn covers(s: &Scopes, role: &str, r: &Lineage) -> bool {
    match role {
        DEPARTMENT_ADMIN => has(&s.department_admin, &r.department_id),
        WORKSPACE_ADMIN => has(&s.workspace_admin, &r.workspace_id),
        APPLICATION_OWNER => has(&s.application_owner, &r.application_id),
        AUDITOR => s.auditor.org || has(&s.auditor.departments, &r.department_id),
        _ => false,
    }
}

/// The scope level a role is appointed at, and whether `r` names it.
fn target_scope_ok(target: &str, r: &Lineage) -> bool {
    match target {
        DEPARTMENT_ADMIN => !r.department_id.is_empty(),
        WORKSPACE_ADMIN => !r.workspace_id.is_empty(),
        APPLICATION_OWNER => !r.application_id.is_empty(),
        AUDITOR => true, // org scope (no department) or one department
        _ => false,
    }
}

/// Whether a custom role assigned to the caller holds `id` over `r`: the assignment's node is the resource's org,
/// department or workspace for its level, the action survives the role rules, and the dashboard role's ceiling reaches
/// what the action does (a write needs `manage`, a read `read`): a custom role narrows to the ceiling, never widens.
fn custom_holds(a: &Actor, id: &str, write: bool, r: &Lineage) -> bool {
    let need = if write { Privilege::Manage } else { Privilege::Read };
    if !role_ceiling(&a.role).map(|c| c >= need).unwrap_or(false) {
        return false;
    }
    a.scopes.custom.iter().any(|c| {
        let at = match c.level {
            Level::Org => !r.org_id.is_empty() && c.node == r.org_id,
            Level::Department => has(std::slice::from_ref(&c.node), &r.department_id),
            Level::Workspace => has(std::slice::from_ref(&c.node), &r.workspace_id),
            Level::Application => has(std::slice::from_ref(&c.node), &r.application_id),
            Level::Namespace | Level::Agent => false,
        };
        at && c.actions_held().contains(&id)
    })
}

/// Decide one delegated action.
pub fn decide(ask: &Ask) -> Verdict {
    let Some(&(id, holders, write, _)) = ACTIONS.iter().find(|a| a.0 == ask.action) else {
        return deny("unknown_action");
    };
    let (a, r) = (&ask.actor, &ask.resource);
    if a.org_id.is_empty() || r.org_id != a.org_id {
        return deny("cross_org");
    }
    if NEVER.contains(&id) {
        return deny("content_separate_grant");
    }
    if ask.exceeds_policy && write {
        return deny("above_policy");
    }
    let appointing = id == "delegated.grant" || id == "delegated.revoke";
    if appointing && !(ROLES.contains(&ask.target_role.as_str()) || ask.target_role == WORKSPACE_ADMIN) {
        return deny("unknown_role");
    }
    if appointing && !target_scope_ok(&ask.target_role, r) {
        return deny("scope_mismatch");
    }
    if a.role == "admin" {
        return allow("org_admin");
    }
    let s = &a.scopes;
    if appointing {
        // the strongest role the caller holds over this resource; it must be strictly stronger than the target,
        // and department admins / auditors are appointed by org admins only
        let best = [DEPARTMENT_ADMIN, WORKSPACE_ADMIN, APPLICATION_OWNER]
            .into_iter()
            .filter(|role| holders.contains(role) && covers(s, role, r))
            .max_by_key(|role| rank(role));
        return match best {
            Some(role) if ask.target_role != DEPARTMENT_ADMIN
                && ask.target_role != AUDITOR
                && rank(role) > rank(&ask.target_role) => allow(role),
            Some(_) => deny("escalation"),
            None if !s.department_admin.is_empty() && !r.department_id.is_empty() => deny("cross_department"),
            None => deny("not_delegated"),
        };
    }
    if let Some(role) = holders.iter().copied().find(|role| covers(s, role, r)) {
        return allow(role);
    }
    if custom_holds(a, id, write, r) {
        return allow("custom_role");
    }
    if id == "delegated.workspace.move_department" && has(&s.department_admin, &r.department_id) {
        return deny("move_out_needs_org_admin");
    }
    if write && covers(s, AUDITOR, r) {
        return deny("auditor_read_only");
    }
    if !s.department_admin.is_empty() && !r.department_id.is_empty() && !has(&s.department_admin, &r.department_id) {
        return deny("cross_department");
    }
    deny("not_delegated")
}

/// The role options the dashboard draws its selects from (never typed).
pub fn role_options() -> Value {
    json!([
        {"role": DEPARTMENT_ADMIN, "label": "Department admin", "scope_kinds": ["department"], "appointed_by": ["org_admin"],
         "summary": "Administers one department's workspaces; no stored content, no secrets, nothing above org policy"},
        {"role": APPLICATION_OWNER, "label": "Application owner", "scope_kinds": ["application"],
         "appointed_by": ["org_admin", DEPARTMENT_ADMIN, WORKSPACE_ADMIN],
         "summary": "Rotates one application's credential, edits its use list, evaluation settings and agents"},
        {"role": AUDITOR, "label": "Auditor", "scope_kinds": ["org", "department"], "appointed_by": ["org_admin"],
         "summary": "Reads audit log, decisions, configuration history and evaluation evidence; no content, no writes"},
    ])
}

/// The subjects of the generated who-can-do matrix.
pub const MATRIX_ROLES: &[&str] =
    &["org_admin", DEPARTMENT_ADMIN, WORKSPACE_ADMIN, APPLICATION_OWNER, "auditor_org", "auditor_department", "member"];
/// The resource relations of the matrix (relative to the subject's own scope D1/W1/A1 in O1).
pub const MATRIX_RELATIONS: &[&str] = &["in_scope", "other_department", "other_org"];

fn matrix_actor(role: &str) -> Actor {
    let mut s = Scopes::default();
    let v = |x: &str| vec![x.to_string()];
    let mut dash = "viewer";
    match role {
        "org_admin" => dash = "admin",
        DEPARTMENT_ADMIN => s.department_admin = v("D1"),
        WORKSPACE_ADMIN => s.workspace_admin = v("W1"),
        APPLICATION_OWNER => s.application_owner = v("A1"),
        "auditor_org" => s.auditor.org = true,
        "auditor_department" => s.auditor.departments = v("D1"),
        _ => {}
    }
    Actor { sub: role.into(), role: dash.into(), org_id: "O1".into(), scopes: s }
}

fn matrix_resource(relation: &str) -> Lineage {
    let (o, n) = match relation {
        "in_scope" => ("O1", "1"),
        "other_department" => ("O1", "2"),
        _ => ("O2", "9"),
    };
    Lineage { org_id: o.into(), department_id: format!("D{n}"), workspace_id: format!("W{n}"), application_id: format!("A{n}") }
}

/// The matrix rows: action label (grants expanded per target role), then per role per relation `Y`/`-`.
pub fn matrix() -> Vec<(String, Vec<String>)> {
    let mut rows = Vec::new();
    for &(id, _, _, _) in ACTIONS {
        let targets: Vec<&str> = if id == "delegated.grant" || id == "delegated.revoke" {
            vec![DEPARTMENT_ADMIN, AUDITOR, WORKSPACE_ADMIN, APPLICATION_OWNER]
        } else {
            vec![""]
        };
        for t in targets {
            let label = if t.is_empty() { id.to_string() } else { format!("{id}:{t}") };
            let cells = MATRIX_ROLES
                .iter()
                .map(|role| {
                    MATRIX_RELATIONS
                        .iter()
                        .map(|rel| {
                            let ask = Ask {
                                actor: matrix_actor(role),
                                action: id.into(),
                                resource: matrix_resource(rel),
                                target_role: t.into(),
                                exceeds_policy: false,
                            };
                            if decide(&ask).allowed { 'Y' } else { '-' }
                        })
                        .collect::<String>()
                })
                .collect();
            rows.push((label, cells));
        }
    }
    rows
}

/// The matrix as a Markdown table (docs/enterprise/ROLES.md embeds it). Cells: in-scope / other department / other
/// organization.
pub fn matrix_markdown() -> String {
    let mut out = format!("| action | {} |\n|---|{}\n", MATRIX_ROLES.join(" | "), "---|".repeat(MATRIX_ROLES.len()));
    for (label, cells) in matrix() {
        out.push_str(&format!("| `{label}` | {} |\n", cells.join(" | ")));
    }
    out
}

/// JSON entry (through `decide::handle`): `op` `delegated_decide` (an [`Ask`] under `ask`), `delegated_roles`,
/// `delegated_actions`, `delegated_matrix`.
pub fn handle(op: &str, request: &Value) -> String {
    let ok = |v: Value| {
        let mut v = v;
        v["ok"] = Value::Bool(true);
        v.to_string()
    };
    match op {
        "delegated_decide" => match serde_json::from_value::<Ask>(request.get("ask").cloned().unwrap_or(Value::Null)) {
            Ok(ask) => ok(json!(decide(&ask))),
            Err(_) => json!({"ok": false, "error": "invalid_request"}).to_string(),
        },
        "delegated_roles" => ok(json!({"roles": role_options()})),
        "delegated_actions" => ok(json!({"actions": ACTIONS.iter().map(|(id, roles, write, summary)|
            json!({"id": id, "roles": roles, "write": write, "summary": summary})).collect::<Vec<_>>()})),
        "delegated_matrix" => ok(json!({
            "roles": MATRIX_ROLES, "relations": MATRIX_RELATIONS,
            "rows": matrix().into_iter().map(|(a, c)| json!({"action": a, "cells": c})).collect::<Vec<_>>(),
            "markdown": matrix_markdown(),
        })),
        _ => json!({"ok": false, "error": "unknown_op"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ask(role: &str, action: &str, rel: &str, target: &str) -> Verdict {
        decide(&Ask {
            actor: matrix_actor(role),
            action: action.into(),
            resource: matrix_resource(rel),
            target_role: target.into(),
            exceeds_policy: false,
        })
    }

    /// Columns: org_admin, department_admin, workspace_admin, application_owner, auditor_org, auditor_department,
    /// member; each cell in-scope / other department / other org.
    const EXPECTED: &[(&str, [&str; 7])] = &[
        ("delegated.workspace.create", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.workspace.administer", ["YY-", "Y--", "Y--", "---", "---", "---", "---"]),
        ("delegated.workspace.move_department", ["YY-", "---", "---", "---", "---", "---", "---"]),
        ("delegated.department.policy", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.department.view", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.workspace.view", ["YY-", "Y--", "Y--", "---", "---", "---", "---"]),
        ("delegated.department.read_metrics", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.application.approve_onboarding", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.application.manage", ["YY-", "Y--", "Y--", "Y--", "---", "---", "---"]),
        ("delegated.application.view", ["YY-", "Y--", "Y--", "Y--", "---", "---", "---"]),
        ("delegated.audit.read", ["YY-", "---", "---", "---", "YY-", "Y--", "---"]),
        ("delegated.delegations.read", ["YY-", "Y--", "---", "---", "YY-", "Y--", "---"]),
        ("delegated.grant:department_admin", ["YY-", "---", "---", "---", "---", "---", "---"]),
        ("delegated.grant:auditor", ["YY-", "---", "---", "---", "---", "---", "---"]),
        ("delegated.grant:workspace_admin", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.grant:application_owner", ["YY-", "Y--", "Y--", "---", "---", "---", "---"]),
        ("delegated.revoke:department_admin", ["YY-", "---", "---", "---", "---", "---", "---"]),
        ("delegated.revoke:auditor", ["YY-", "---", "---", "---", "---", "---", "---"]),
        ("delegated.revoke:workspace_admin", ["YY-", "Y--", "---", "---", "---", "---", "---"]),
        ("delegated.revoke:application_owner", ["YY-", "Y--", "Y--", "---", "---", "---", "---"]),
        ("delegated.content.read", ["---", "---", "---", "---", "---", "---", "---"]),
    ];

    #[test]
    fn generated_matrix_matches_the_expected_table() {
        let got = matrix();
        assert_eq!(got.len(), EXPECTED.len());
        for ((label, cells), (want_label, want)) in got.iter().zip(EXPECTED) {
            assert_eq!(label, want_label);
            assert_eq!(cells, &want.map(String::from).to_vec(), "{label}");
        }
    }

    #[test]
    fn cross_org_and_cross_department_are_denied_with_their_reason() {
        assert_eq!(ask("org_admin", "delegated.workspace.view", "other_org", "").reason, "cross_org");
        assert_eq!(ask(DEPARTMENT_ADMIN, "delegated.workspace.view", "other_department", "").reason, "cross_department");
        // view levels (D6): a department admin reads their department's metrics, not another's; content stays separate
        assert!(ask(DEPARTMENT_ADMIN, "delegated.department.read_metrics", "in_scope", "").allowed);
        assert_eq!(ask(DEPARTMENT_ADMIN, "delegated.department.read_metrics", "other_department", "").reason, "cross_department");
        assert_eq!(ask(DEPARTMENT_ADMIN, "delegated.department.read_metrics", "other_org", "").reason, "cross_org");
        assert!(!ask(WORKSPACE_ADMIN, "delegated.department.read_metrics", "in_scope", "").allowed);
        assert!(!ask("auditor_department", "delegated.department.read_metrics", "in_scope", "").allowed);
        assert_eq!(ask(DEPARTMENT_ADMIN, "delegated.grant", "other_department", WORKSPACE_ADMIN).reason, "cross_department");
        assert_eq!(ask(DEPARTMENT_ADMIN, "delegated.workspace.move_department", "in_scope", "").reason, "move_out_needs_org_admin");
    }

    #[test]
    fn deny_wins_over_every_allowance() {
        for role in MATRIX_ROLES {
            assert_eq!(ask(role, "delegated.content.read", "in_scope", "").reason, "content_separate_grant");
            let mut a = Ask { actor: matrix_actor(role), action: "delegated.department.policy".into(),
                resource: matrix_resource("in_scope"), target_role: String::new(), exceeds_policy: true };
            assert_eq!(decide(&a).reason, "above_policy", "{role}");
            a.resource.org_id = "O2".into();
            assert_eq!(decide(&a).reason, "cross_org");
        }
        // an auditor writes nothing
        assert_eq!(ask("auditor_org", "delegated.department.policy", "in_scope", "").reason, "auditor_read_only");
    }

    #[test]
    fn no_privilege_escalation_by_delegation() {
        for role in [DEPARTMENT_ADMIN, WORKSPACE_ADMIN, APPLICATION_OWNER, "auditor_org", "auditor_department", "member"] {
            for target in [DEPARTMENT_ADMIN, AUDITOR] {
                assert!(!ask(role, "delegated.grant", "in_scope", target).allowed, "{role} -> {target}");
            }
        }
        assert_eq!(ask(WORKSPACE_ADMIN, "delegated.grant", "in_scope", WORKSPACE_ADMIN).reason, "escalation");
        assert!(!ask(APPLICATION_OWNER, "delegated.grant", "in_scope", APPLICATION_OWNER).allowed);
        // delegated roles carry no data ceiling
        for r in ROLES {
            assert_eq!(crate::access::role_ceiling(r), None);
        }
    }

    #[test]
    fn org_admin_is_a_superset_of_every_delegated_role_in_its_org() {
        for (label, cells) in matrix() {
            let admin = &cells[0];
            for c in &cells[1..] {
                for (x, y) in c.chars().zip(admin.chars()) {
                    assert!(x == '-' || y == 'Y', "{label}: {c} not within {admin}");
                }
            }
        }
    }

    #[test]
    fn unknown_inputs_fail_closed() {
        assert_eq!(ask("org_admin", "delegated.nope", "in_scope", "").reason, "unknown_action");
        assert_eq!(ask("org_admin", "delegated.grant", "in_scope", "admin").reason, "unknown_role");
        let mut a = matrix_actor("org_admin");
        a.org_id.clear();
        assert_eq!(decide(&Ask { actor: a, action: "delegated.workspace.view".into(), resource: matrix_resource("in_scope"),
            ..Ask::default() }).reason, "cross_org");
    }
}
