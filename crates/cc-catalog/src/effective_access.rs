//! One principal's effective access, node by node: "what can this person do, where, and why?" (access plan, phase A).
//!
//! No policy lives here. The host passes the facts it stored (the principal's org role, workspace memberships, group
//! memberships with the role mappings that produced them, delegations and catalog grants) and this module asks the
//! two existing deciders for every node:
//!
//! - [`crate::decide::decide`] for the registry actions (dashboard surface by the role ceiling; org and namespace
//!   nodes by role ceiling plus grants with inheritance);
//! - [`crate::delegated::decide`] for the `delegated.*` actions at org, department and workspace nodes.
//!
//! The answer lists, per node (org, department, workspace, namespace), the effective role, the SOURCE of each
//! contributing role (`manual`, `group:<name>`, `delegation`, `org-admin`; `local-mode` in local mode) and the allowed
//! action ids. A node the principal has no role on is not listed. Which registry actions a node reports:
//!
//! - org: the dashboard actions the org role holds, the org/namespace actions decided at the org node, and the
//!   `delegated.*` actions decided at the org;
//! - department: the `delegated.*` actions decided at the department;
//! - workspace: nothing unless the principal reaches it (org admin, department admin of its department, member); then
//!   the dashboard actions the org role holds (the scope guard's rule: membership, then the role's permission) and the
//!   `delegated.*` actions decided at the workspace;
//! - namespace: the namespace actions decided at the node.
//!
//! `delegated.grant` / `delegated.revoke` are listed per appointed role, as `delegated.grant:<role>`.
//!
//! [`handle`] is the JSON-in/JSON-out entry (`op`: `effective_access` or `role_matrix`).
use crate::access::{Grant, Privilege, Source};
use crate::actions::{self, ResourceKind};
use crate::custom_roles::{Level, RoleAssignment};
use crate::decide::{self, Action, Context, Resource, Subject};
use crate::delegated::{self, Actor, Ask, Lineage, Scopes};
use crate::hierarchy::{Hierarchy, Node};
use crate::mode::InstallMode;
use crate::principal::WsRole;
use crate::ws_roles;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// Source label of a role the principal holds through the `admin` org role.
pub const ORG_ADMIN: &str = "org-admin";
/// Source label of a role a delegation gives.
pub const DELEGATION: &str = "delegation";
/// Source label of a hand-made assignment.
pub const MANUAL: &str = "manual";

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Named {
    id: String,
    #[serde(default)]
    name: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Dept {
    id: String,
    #[serde(default)]
    name: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Ws {
    id: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    department_id: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Member {
    workspace: String,
    ws_role: String,
    /// `manual` or `group:<name>` (the mapping that produced the row).
    #[serde(default)]
    via: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)] // the host sends the whole row; only role and scope decide
struct Deleg {
    role: String,
    scope_kind: String,
    scope_id: String,
    #[serde(default)]
    department_id: String,
    #[serde(default)]
    workspace_id: String,
    #[serde(default)]
    application_id: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct GrantIn {
    scope: String,
    privilege: Privilege,
    /// `manual` or `group:<name>` (whose grant it is).
    #[serde(default)]
    via: String,
}

/// One custom-role (or namespace-admin template) assignment the host stored for the principal or its groups.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct CustomIn {
    role: String,
    #[serde(default)]
    name: String,
    level: Level,
    node: String,
    #[serde(default)]
    actions: Vec<String>,
    /// `manual` or `group:<name>` (the host's note; the source label names the role).
    #[serde(default)]
    #[allow(dead_code)]
    via: String,
}

impl CustomIn {
    fn assignment(&self) -> RoleAssignment {
        RoleAssignment { role: self.role.clone(), name: self.name.clone(), level: self.level, node: self.node.clone(), actions: self.actions.clone() }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct GroupRole {
    group: String,
    role: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct Request {
    #[serde(default)]
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    sub: String,
    org: Named,
    /// The org (dashboard) role the host computed (the account's, or the groups' highest mapped role).
    #[serde(default)]
    org_role: String,
    /// True when the org role follows the identity provider's group mappings (the account is SSO-made).
    #[serde(default)]
    org_role_managed: bool,
    /// `user` (default), `group`, `service_principal`: only a person's workspace roles are capped by the org role.
    #[serde(default)]
    principal_kind: String,
    /// The role each of the principal's groups maps to (`cc_org_role_mappings`), for naming the source.
    #[serde(default)]
    group_roles: Vec<GroupRole>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    grants: Vec<GrantIn>,
    #[serde(default)]
    departments: Vec<Dept>,
    #[serde(default)]
    workspaces: Vec<Ws>,
    #[serde(default)]
    memberships: Vec<Member>,
    #[serde(default)]
    delegations: Vec<Deleg>,
    /// Custom roles assigned to the principal, directly or through a group, each on a node.
    #[serde(default)]
    custom_roles: Vec<CustomIn>,
}

/// One role the principal holds on a node and where it came from.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Via {
    /// The role (`admin`, `department_admin`, `auditor`, workspace `admin`/`user`, a privilege name on a namespace).
    pub role: String,
    /// `manual`, `group:<name>`, `delegation`, `org-admin`, `local-mode`.
    pub source: String,
    /// Workspace roles only: the stored role was stronger than the org role allows; `role` is the capped one.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub capped: bool,
    /// Workspace roles only, when capped: the role as stored.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub stored_role: String,
}

/// One node with the principal's effective role and allowed actions.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct NodeAccess {
    /// `org`, `department`, `workspace`, `namespace`.
    pub kind: &'static str,
    /// Node id.
    pub id: String,
    /// Display name.
    pub name: String,
    /// The parent node's id (department of a workspace, catalog of a namespace); empty for the org.
    pub parent: String,
    /// The strongest role held here.
    pub role: String,
    /// Where that role comes from.
    pub source: String,
    /// Every role held here (the strongest first).
    pub via: Vec<Via>,
    /// The allowed action ids, registry order.
    pub actions: Vec<String>,
    /// Namespace only: the node a deciding grant is on.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub granted_on: Option<String>,
    /// A namespace grant, or a workspace role, was stronger than the org role allows and was capped.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub capped: bool,
}

fn privilege_name(p: Privilege) -> &'static str {
    match p {
        Privilege::Browse => "browse",
        Privilege::Read => "read",
        Privilege::Content => "content",
        Privilege::Manage => "manage",
    }
}

fn manual_or(via: &str) -> String {
    if via.is_empty() { MANUAL.to_string() } else { via.to_string() }
}

fn scopes_of(req: &Request) -> Scopes {
    let mut s = Scopes::default();
    for d in req.delegations.iter() {
        match (d.role.as_str(), d.scope_kind.as_str()) {
            (delegated::DEPARTMENT_ADMIN, "department") => s.department_admin.push(d.scope_id.clone()),
            (delegated::APPLICATION_OWNER, "application") => s.application_owner.push(d.scope_id.clone()),
            (delegated::AUDITOR, "org") => s.auditor.org = true,
            (delegated::AUDITOR, "department") => s.auditor.departments.push(d.scope_id.clone()),
            _ => {}
        }
    }
    s.custom = req.custom_roles.iter().filter(|c| c.level != Level::Namespace).map(CustomIn::assignment).collect();
    s.workspace_admin = req
        .memberships
        .iter()
        .filter(|m| member_role(req, m).0 == WsRole::Admin)
        .map(|m| m.workspace.clone())
        .collect();
    s
}

/// A stored membership's role under the cap of the person's org role: `(role after cap, was capped)`. A stored role
/// this build does not know reads as the weakest, `viewer`.
fn member_role(req: &Request, m: &Member) -> (WsRole, bool) {
    let role = WsRole::parse(&m.ws_role).unwrap_or(WsRole::Viewer);
    let person = req.principal_kind.is_empty() || req.principal_kind == "user";
    ws_roles::capped(if person { Some(req.org_role.as_str()) } else { None }, role)
}

/// The delegated action labels an actor holds over `lineage`, through [`delegated::decide`].
fn delegated_allowed(actor: &Actor, lineage: &Lineage) -> Vec<String> {
    let mut out = Vec::new();
    for &(id, _, _, _) in delegated::ACTIONS {
        let targets: Vec<&str> = if id == "delegated.grant" || id == "delegated.revoke" {
            vec![delegated::DEPARTMENT_ADMIN, delegated::AUDITOR, delegated::WORKSPACE_ADMIN, delegated::APPLICATION_OWNER]
        } else {
            vec![""]
        };
        for t in targets {
            let ask = Ask {
                actor: actor.clone(),
                action: id.into(),
                resource: lineage.clone(),
                target_role: t.into(),
                exceeds_policy: false,
            };
            if delegated::decide(&ask).allowed {
                out.push(if t.is_empty() { id.to_string() } else { format!("{id}:{t}") });
            }
        }
    }
    out
}

/// The registry actions (not `delegated.*`) of `kind` that `subject` may do on `resource`, registry order.
fn registry_allowed(subject: &Subject, resource: &Resource, ctx: &Context, dashboard_kind: bool) -> Vec<String> {
    actions::ACTIONS
        .iter()
        .filter(|a| !a.open && (a.kind == ResourceKind::Dashboard) == dashboard_kind)
        .filter(|a| decide::decide(subject, &Action::registered(a.id).expect("registered"), resource, ctx).allowed)
        .map(|a| a.id.to_string())
        .collect()
}

/// The custom roles assigned on any of `nodes`, as `Via` rows (source `custom:<role name>`).
fn custom_via(req: &Request, nodes: &[&str]) -> Vec<Via> {
    req.custom_roles
        .iter()
        .filter(|c| nodes.contains(&c.node.as_str()))
        .map(|c| Via { role: c.assignment().label().to_string(), source: c.assignment().source(), capped: false, stored_role: String::new() })
        .collect()
}

/// The dashboard surface as used in the governance nodes `scope` (workspace, department, organization).
fn dash(scope: &[&str]) -> Resource {
    Resource { scope: scope.iter().map(|s| s.to_string()).collect(), ..Resource::dashboard() }
}

fn strongest(v: &mut Vec<Via>, rank: &dyn Fn(&str) -> u8) {
    v.sort_by_key(|x| std::cmp::Reverse(rank(&x.role)));
}

fn node_rank(role: &str) -> u8 {
    match role {
        "admin" => 5,
        "department_admin" => 4,
        "auditor" => 1,
        "operator" => 3,
        "viewer" => 2,
        _ => 1,
    }
}

/// Compute the effective access of one principal.
fn effective_access(req: &Request) -> Result<Value, &'static str> {
    let mode = req.mode.unwrap_or(InstallMode::Shared);
    let ctx = Context::new(mode);
    let h = Hierarchy::build(req.nodes.clone()).map_err(|e| e.code())?;
    let is_admin = req.org_role == "admin";
    let scopes = scopes_of(req);
    let actor = Actor { sub: req.sub.clone(), role: req.org_role.clone(), org_id: req.org.id.clone(), scopes: scopes.clone() };
    let grants: Vec<Grant> = req.grants.iter().map(|g| Grant { scope: g.scope.clone(), privilege: g.privilege }).collect();
    let custom: Vec<RoleAssignment> = req.custom_roles.iter().map(CustomIn::assignment).collect();
    let subject = Subject { sub: req.sub.clone(), kind: "user".into(), role: req.org_role.clone(), grants: grants.clone(), custom, ..Subject::default() };
    let admin_via = || Via { role: "admin".into(), source: ORG_ADMIN.into(), capped: false, stored_role: String::new() };

    // the org role and where it comes from
    let org_source = if is_admin && req.org_role_managed && req.group_roles.iter().any(|g| g.role == "admin") {
        format!("group:{}", req.group_roles.iter().find(|g| g.role == "admin").map(|g| g.group.as_str()).unwrap_or(""))
    } else if req.org_role_managed {
        match req.group_roles.iter().find(|g| g.role == req.org_role) {
            Some(g) => format!("group:{}", g.group),
            None => MANUAL.to_string(),
        }
    } else {
        MANUAL.to_string()
    };

    let mut nodes: Vec<NodeAccess> = Vec::new();

    // org
    let org_lineage = Lineage { org_id: req.org.id.clone(), ..Lineage::default() };
    let mut org_actions = registry_allowed(&subject, &dash(&[req.org.id.as_str()]), &ctx, true);
    if h.kind(&req.org.id).is_some() {
        org_actions.extend(registry_allowed(&subject, &Resource::from_hierarchy(&h, &req.org.id), &ctx, false));
    }
    org_actions.extend(delegated_allowed(&actor, &org_lineage));
    let mut org_via = Vec::new();
    if !req.org_role.is_empty() {
        org_via.push(Via { role: req.org_role.clone(), source: if mode == InstallMode::Local { "local-mode".into() } else { org_source.clone() }, capped: false, stored_role: String::new() });
    }
    if scopes.auditor.org {
        org_via.push(Via { role: "auditor".into(), source: DELEGATION.into(), capped: false, stored_role: String::new() });
    }
    org_via.extend(custom_via(req, &[req.org.id.as_str()]));
    if !org_via.is_empty() {
        let (role, source) = (org_via[0].role.clone(), org_via[0].source.clone());
        nodes.push(NodeAccess {
            kind: "org", id: req.org.id.clone(), name: req.org.name.clone(), parent: String::new(), role, source,
            via: org_via, actions: org_actions, granted_on: None, capped: false,
        });
    }

    // departments
    for d in &req.departments {
        let lineage = Lineage { org_id: req.org.id.clone(), department_id: d.id.clone(), ..Lineage::default() };
        let mut via = Vec::new();
        if is_admin {
            via.push(admin_via());
        }
        if scopes.department_admin.contains(&d.id) {
            via.push(Via { role: "department_admin".into(), source: DELEGATION.into(), capped: false, stored_role: String::new() });
        }
        if scopes.auditor.org || scopes.auditor.departments.contains(&d.id) {
            via.push(Via { role: "auditor".into(), source: DELEGATION.into(), capped: false, stored_role: String::new() });
        }
        via.extend(custom_via(req, &[d.id.as_str(), req.org.id.as_str()]));
        if via.is_empty() {
            continue;
        }
        strongest(&mut via, &node_rank);
        nodes.push(NodeAccess {
            kind: "department", id: d.id.clone(), name: d.name.clone(), parent: req.org.id.clone(),
            role: via[0].role.clone(), source: via[0].source.clone(), via,
            actions: delegated_allowed(&actor, &lineage), granted_on: None, capped: false,
        });
    }

    // workspaces
    for w in &req.workspaces {
        let lineage = Lineage {
            org_id: req.org.id.clone(), department_id: w.department_id.clone(), workspace_id: w.id.clone(), ..Lineage::default()
        };
        let mut via = Vec::new();
        let mut reach = false;
        if is_admin {
            via.push(admin_via());
            reach = true;
        }
        if !w.department_id.is_empty() && scopes.department_admin.contains(&w.department_id) {
            via.push(Via { role: "department_admin".into(), source: DELEGATION.into(), capped: false, stored_role: String::new() });
            reach = true;
        }
        for m in req.memberships.iter().filter(|m| m.workspace == w.id) {
            let (role, was_capped) = member_role(req, m);
            via.push(Via {
                role: role.as_str().to_string(), source: manual_or(&m.via), capped: was_capped,
                stored_role: if was_capped { WsRole::parse(&m.ws_role).map(|r| r.as_str().to_string()).unwrap_or_default() } else { String::new() },
            });
            reach = true;
        }
        if !w.department_id.is_empty() && (scopes.auditor.org || scopes.auditor.departments.contains(&w.department_id)) {
            via.push(Via { role: "auditor".into(), source: DELEGATION.into(), capped: false, stored_role: String::new() });
        }
        // a custom role assigned on the workspace itself reaches it; one assigned above only shows where it applies
        if req.custom_roles.iter().any(|c| c.node == w.id) {
            reach = true;
        }
        via.extend(custom_via(req, &[w.id.as_str(), w.department_id.as_str(), req.org.id.as_str()]));
        if via.is_empty() {
            continue;
        }
        strongest(&mut via, &node_rank);
        let mut actions = if reach {
            registry_allowed(&subject, &dash(&[w.id.as_str(), w.department_id.as_str(), req.org.id.as_str()]), &ctx, true)
        } else {
            Vec::new()
        };
        actions.extend(delegated_allowed(&actor, &lineage));
        let top_capped = via.iter().any(|v| v.capped);
        nodes.push(NodeAccess {
            kind: "workspace", id: w.id.clone(), name: w.name.clone(),
            parent: if w.department_id.is_empty() { req.org.id.clone() } else { w.department_id.clone() },
            role: via[0].role.clone(), source: via[0].source.clone(), via, actions, granted_on: None, capped: top_capped,
        });
    }

    // namespaces
    for ns_id in h.namespaces_under(&req.org.id) {
        let lineage = h.lineage(ns_id);
        let mut all_grants = grants.clone();
        all_grants.extend(req.custom_roles.iter().filter(|c| c.role == crate::custom_roles::NAMESPACE_ADMIN)
            .map(|c| Grant { scope: c.node.clone(), privilege: Privilege::Manage }));
        let eff = decide::effective_at(mode, &req.org_role, &all_grants, &lineage);
        let cvia = custom_via(req, &lineage);
        let Some(p) = eff.privilege else {
            if !cvia.is_empty() {
                let acts = registry_allowed(&subject, &Resource::from_hierarchy(&h, ns_id), &ctx, false);
                nodes.push(NodeAccess {
                    kind: "namespace", id: ns_id.to_string(), name: h.name(ns_id).unwrap_or("").to_string(),
                    parent: h.parent(ns_id).unwrap_or("").to_string(),
                    role: cvia[0].role.clone(), source: cvia[0].source.clone(), via: cvia, actions: acts, granted_on: None, capped: false,
                });
            }
            continue;
        };
        let (source, granted_on) = match &eff.source {
            Some(Source::LocalMode) => ("local-mode".to_string(), None),
            Some(Source::RoleAdmin) => (ORG_ADMIN.to_string(), None),
            Some(Source::Grant { on, granted }) => {
                let via = req.grants.iter().find(|g| &g.scope == on && g.privilege == *granted).map(|g| g.via.as_str()).unwrap_or("");
                (manual_or(via), Some(on.clone()))
            }
            _ => (MANUAL.to_string(), None),
        };
        let acts = registry_allowed(&subject, &Resource::from_hierarchy(&h, ns_id), &ctx, false);
        let role = privilege_name(p).to_string();
        nodes.push(NodeAccess {
            kind: "namespace", id: ns_id.to_string(), name: h.name(ns_id).unwrap_or("").to_string(),
            parent: h.parent(ns_id).unwrap_or("").to_string(),
            role: role.clone(), source: source.clone(), via: [vec![Via { role, source, capped: false, stored_role: String::new() }], cvia].concat(), actions: acts, granted_on, capped: eff.capped,
        });
    }

    Ok(json!({
        "sub": req.sub,
        "org_role": {"role": req.org_role, "source": org_source, "managed": req.org_role_managed},
        "mode": mode.as_str(),
        "nodes": nodes,
    }))
}

/// The role-to-permission matrix, from the registry: for each dashboard role the action ids it holds on the dashboard
/// surface, the registry's rows, and the delegated roles with their actions.
fn role_matrix() -> Value {
    let ctx = Context::new(InstallMode::Shared);
    let roles: Vec<Value> = ["admin", "operator", "viewer", "pusher", "custodian"]
        .iter()
        .map(|r| {
            let s = Subject { role: (*r).into(), ..Subject::default() };
            let perms = decide::effective_permissions(&s, &Resource::dashboard(), &ctx);
            json!({
                "role": r,
                "ceiling": crate::access::role_ceiling(r).map(privilege_name),
                "permissions": perms,
            })
        })
        .collect();
    json!({
        "roles": roles,
        "actions": actions::ACTIONS,
        "delegated_roles": delegated::role_options(),
        "delegated_actions": delegated::ACTIONS.iter().map(|(id, holders, write, summary)|
            json!({"id": id, "roles": holders, "write": write, "summary": summary})).collect::<Vec<_>>(),
    })
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

/// JSON in, JSON out. `{"op": "effective_access", ...}` answers `{"ok": true, "sub", "org_role", "mode", "nodes"}`;
/// `{"op": "role_matrix"}` answers `{"ok": true, "roles", "actions", "delegated_roles", "delegated_actions"}`.
pub fn handle(request: &str) -> String {
    if request.len() > decide::MAX_REQUEST_BYTES {
        return err("too_large");
    }
    let Ok(v) = serde_json::from_str::<Value>(request) else { return err("invalid_request") };
    match v.get("op").and_then(Value::as_str) {
        Some(op) if op.starts_with("ws_") => crate::ws_roles::handle(v).to_string(),
        Some(op) if op.starts_with("review_") => crate::access_reviews::handle(v).to_string(),
        Some(op) if op.starts_with("idp_") => crate::idp_preview::handle(v).to_string(),
        Some("role_matrix") => {
            let mut m = role_matrix();
            m["ok"] = Value::Bool(true);
            m.to_string()
        }
        Some(op) if op.starts_with("view_") => {
            let op = op.to_string();
            let mut v = v;
            if let Some(m) = v.as_object_mut() {
                m.remove("op");
            }
            crate::view::handle(&op, v).unwrap_or_else(|| json!({"ok": false, "error": "unknown_op"})).to_string()
        }
        Some(op) if op.starts_with("role_") || op == "lockout_check" => crate::custom_roles::handle(v).to_string(),
        Some("effective_access") => match serde_json::from_value::<Request>(v) {
            Ok(req) => match effective_access(&req) {
                Ok(mut out) => {
                    out["ok"] = Value::Bool(true);
                    out.to_string()
                }
                Err(code) => err(code),
            },
            Err(_) => err("invalid_request"),
        },
        _ => err("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base() -> Value {
        json!({
            "op": "effective_access", "sub": "priya",
            "org": {"id": "org_default", "name": "Acme"},
            "org_role": "viewer",
            "nodes": [
                {"id": "org_default", "name": "Acme"},
                {"id": "cat_a", "parent": "org_default", "name": "a"},
                {"id": "ns_a", "parent": "cat_a", "name": "a"},
                {"id": "ns_b", "parent": "cat_a", "name": "b"},
            ],
            "departments": [{"id": "dept_1", "name": "Eng"}, {"id": "dept_2", "name": "Ops"}],
            "workspaces": [{"id": "ws_1", "name": "One", "department_id": "dept_1"}, {"id": "ws_2", "name": "Two", "department_id": "dept_2"}],
        })
    }

    fn run(v: Value) -> Value {
        let out: Value = serde_json::from_str(&handle(&v.to_string())).unwrap();
        assert_eq!(out["ok"], json!(true), "{out}");
        out
    }

    fn node<'a>(out: &'a Value, id: &str) -> Option<&'a Value> {
        out["nodes"].as_array().unwrap().iter().find(|n| n["id"] == id)
    }

    #[test]
    fn an_org_admin_reaches_every_node_with_org_admin_as_source() {
        let mut v = base();
        v["org_role"] = json!("admin");
        let out = run(v);
        for id in ["org_default", "dept_1", "dept_2", "ws_1", "ws_2", "ns_a", "ns_b"] {
            let n = node(&out, id).unwrap_or_else(|| panic!("{id}"));
            assert_eq!(n["source"], json!(if id == "org_default" { "manual" } else { "org-admin" }), "{id}");
        }
        assert!(node(&out, "ns_a").unwrap()["actions"].as_array().unwrap().contains(&json!("run.debug.control")));
    }

    #[test]
    fn a_viewer_sees_only_what_a_membership_a_delegation_or_a_grant_gives() {
        let mut v = base();
        v["memberships"] = json!([{"workspace": "ws_1", "ws_role": "admin", "via": "group:Eng-Leads"}]);
        v["delegations"] = json!([{"role": "department_admin", "scope_kind": "department", "scope_id": "dept_2", "department_id": "dept_2"}]);
        v["grants"] = json!([{"scope": "ns_a", "privilege": "content", "via": "group:Analysts"}]);
        let out = run(v);
        let ws1 = node(&out, "ws_1").unwrap();
        // the viewer org role caps the stored admin role to viewer, and the node says so
        assert_eq!((ws1["role"].clone(), ws1["source"].clone()), (json!("viewer"), json!("group:Eng-Leads")));
        assert_eq!((ws1["capped"].clone(), ws1["via"][0]["stored_role"].clone()), (json!(true), json!("admin")));
        assert!(!ws1["actions"].as_array().unwrap().contains(&json!("delegated.workspace.administer")));
        assert!(node(&out, "dept_1").is_none(), "a workspace admin is not a department admin");
        let d2 = node(&out, "dept_2").unwrap();
        assert_eq!((d2["role"].clone(), d2["source"].clone()), (json!("department_admin"), json!("delegation")));
        // department admin of dept_2 reaches ws_2
        assert_eq!(node(&out, "ws_2").unwrap()["role"], json!("department_admin"));
        let ns = node(&out, "ns_a").unwrap();
        // viewer ceiling: the content grant is capped to read, and says so
        assert_eq!((ns["role"].clone(), ns["source"].clone(), ns["capped"].clone()), (json!("read"), json!("group:Analysts"), json!(true)));
        assert!(node(&out, "ns_b").is_none());
    }

    #[test]
    fn a_workspace_role_is_capped_by_the_org_role_and_only_for_people() {
        let mut v = base();
        v["org_role"] = json!("operator");
        v["memberships"] = json!([{"workspace": "ws_1", "ws_role": "admin"}, {"workspace": "ws_2", "ws_role": "user"}]);
        let out = run(v.clone());
        let (w1, w2) = (node(&out, "ws_1").unwrap(), node(&out, "ws_2").unwrap());
        assert_eq!((w1["role"].clone(), w1["capped"].clone()), (json!("operator"), json!(true)));
        assert_eq!((w2["role"].clone(), w2.get("capped").cloned()), (json!("operator"), None), "user reads as operator");
        v["org_role"] = json!("admin");
        let out = run(v.clone());
        assert_eq!(node(&out, "ws_1").unwrap()["via"][0]["role"], json!("admin"), "an org admin is never capped");
        v["org_role"] = json!("viewer");
        v["principal_kind"] = json!("service_principal");
        let out = run(v);
        assert_eq!(node(&out, "ws_1").unwrap()["role"], json!("admin"), "a service principal has no org role to cap it");
    }

    #[test]
    fn content_is_never_reached_through_delegation() {
        let mut v = base();
        v["delegations"] = json!([{"role": "department_admin", "scope_kind": "department", "scope_id": "dept_1", "department_id": "dept_1"}]);
        let out = run(v);
        for n in out["nodes"].as_array().unwrap() {
            assert!(!n["actions"].as_array().unwrap().contains(&json!("delegated.content.read")));
        }
    }

    #[test]
    fn a_managed_org_role_names_its_group() {
        let mut v = base();
        v["org_role"] = json!("operator");
        v["org_role_managed"] = json!(true);
        v["group_roles"] = json!([{"group": "Viewers", "role": "viewer"}, {"group": "Ops", "role": "operator"}]);
        let out = run(v);
        assert_eq!(out["org_role"]["source"], json!("group:Ops"));
        assert_eq!(node(&out, "org_default").unwrap()["source"], json!("group:Ops"));
    }

    #[test]
    fn the_role_v2_ops_are_reached_through_the_one_entry() {
        let ok = |req: &str| serde_json::from_str::<Value>(&handle(req)).unwrap();
        assert_eq!(ok(r#"{"op":"lockout_check","org":[]}"#)["reason"], json!("last_org_admin"));
        assert_eq!(ok(r#"{"op":"role_schema"}"#)["ok"], json!(true));
        assert_eq!(ok(r#"{"op":"role_reverse_map","actions":["read"]}"#)["capabilities"], json!(["overview.view"]));
    }

    #[test]
    fn the_role_matrix_comes_from_the_registry() {
        let out: Value = serde_json::from_str(&handle(r#"{"op":"role_matrix"}"#)).unwrap();
        let admin = out["roles"].as_array().unwrap().iter().find(|r| r["role"] == "admin").unwrap();
        assert!(admin["permissions"].as_array().unwrap().contains(&json!("config")));
        let viewer = out["roles"].as_array().unwrap().iter().find(|r| r["role"] == "viewer").unwrap();
        assert!(!viewer["permissions"].as_array().unwrap().contains(&json!("config")));
        assert!(out["actions"].as_array().unwrap().len() > 10);
    }

    fn custom(role: &str, name: &str, level: &str, node: &str, actions: Value) -> Value {
        json!({"role": role, "name": name, "level": level, "node": node, "actions": actions})
    }

    #[test]
    fn a_custom_role_at_a_namespace_gives_its_actions_there_and_is_named_as_the_source() {
        let mut v = base();
        v["custom_roles"] = json!([custom("crole_0123456789abcdef", "Debugger", "namespace", "ns_a", json!(["run.debug.list", "run.debug.control"]))]);
        let out = run(v);
        let ns = node(&out, "ns_a").unwrap();
        assert_eq!((ns["role"].clone(), ns["source"].clone()), (json!("Debugger"), json!("custom:Debugger")));
        let acts = ns["actions"].as_array().unwrap();
        // the viewer ceiling is read: the manage action is narrowed away, the read one stays
        assert!(acts.contains(&json!("run.debug.list")) && !acts.contains(&json!("run.debug.control")), "{acts:?}");
        assert!(node(&out, "ns_b").is_none());
    }

    #[test]
    fn a_custom_role_never_widens_past_the_org_role_or_into_content() {
        let mut v = base();
        v["org_role"] = json!("viewer");
        v["custom_roles"] = json!([custom("crole_0123456789abcdef", "Sneaky", "org", "org_default",
            json!(["config", "content", "run.debug.list_content", "delegated.grant", "read"]))]);
        let out = run(v);
        let org = node(&out, "org_default").unwrap();
        let acts = org["actions"].as_array().unwrap();
        for bad in ["config", "content", "run.debug.list_content", "delegated.grant:department_admin"] {
            assert!(!acts.contains(&json!(bad)), "{bad}");
        }
        assert!(org["via"].as_array().unwrap().iter().any(|x| x["source"] == "custom:Sneaky"));
    }

    #[test]
    fn a_custom_role_at_a_workspace_reaches_it_and_holds_delegated_reads() {
        let mut v = base();
        v["custom_roles"] = json!([custom("crole_0123456789abcdef", "Ws reader", "workspace", "ws_1", json!(["delegated.workspace.view", "read"]))]);
        let out = run(v);
        let ws = node(&out, "ws_1").unwrap();
        assert_eq!(ws["source"], json!("custom:Ws reader"));
        let acts = ws["actions"].as_array().unwrap();
        assert!(acts.contains(&json!("delegated.workspace.view")) && acts.contains(&json!("read")));
        assert!(!acts.contains(&json!("delegated.workspace.administer")));
        assert!(node(&out, "ws_2").is_none());
    }

    #[test]
    fn the_namespace_admin_template_is_a_manage_grant_capped_by_the_org_role() {
        let mut v = base();
        v["org_role"] = json!("admin");
        v["custom_roles"] = json!([custom("namespace_admin", "Namespace admin", "namespace", "ns_a", json!([]))]);
        let out = run(v);
        assert_eq!(node(&out, "ns_a").unwrap()["via"].as_array().unwrap().len(), 2);
        let mut v = base();
        v["org_role"] = json!("operator");
        v["custom_roles"] = json!([custom("namespace_admin", "Namespace admin", "namespace", "ns_a", json!([]))]);
        let out = run(v);
        let ns = node(&out, "ns_a").unwrap();
        assert_eq!((ns["role"].clone(), ns["capped"].clone()), (json!("content"), json!(true)), "an operator is capped to its ceiling");
        assert!(!ns["actions"].as_array().unwrap().contains(&json!("run.debug.control")));
    }

    #[test]
    fn bad_input_is_an_error_not_a_panic() {
        for bad in ["{", r#"{"op":"nope"}"#, r#"{"op":"effective_access"}"#, r#"{"op":"effective_access","org":{"id":"o"},"extra":1}"#] {
            let out: Value = serde_json::from_str(&handle(bad)).unwrap();
            assert_eq!(out["ok"], json!(false), "{bad}");
        }
    }
}
