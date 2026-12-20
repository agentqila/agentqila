//! The one access decision: `decide(subject, action, resource, context) -> Decision`.
//!
//! Stages, in order: (1) RBAC role ceiling; (2) ACL grants with inheritance org > catalog > namespace > asset; (3) ABAC
//! conditions (a stub today: the `attrs` bags exist, no condition reads them); (4) the delegation chain, every link
//! passing; (5) deny wins (no deny exists yet: A3). The verdict and reason strings of the stages that existed before
//! this module (`local_mode`, `role_admin`, `grant`, `unknown_scope`, `browse_only`, `insufficient`, `no_grant`) are
//! unchanged; [`crate::access::decide`] is a thin wrapper over the same core, pinned by `tests/access_golden.json`.
//!
//! A resource with an empty `id` is the dashboard surface itself (not a node): only the role ceiling decides, in every
//! mode, with reasons `ceiling`, `role`, `insufficient`, `no_role`.
//!
//! [`handle`] is the JSON-in/JSON-out entry every binding carries (no logic in the bindings).
use crate::access::{role_ceiling, Effective, Grant, Principal, Privilege, Source};
use crate::actions::{self, ActionDef};
use crate::custom_roles::{RoleAssignment, NAMESPACE_ADMIN};
use crate::hierarchy::{Hierarchy, Node};
use crate::mode::InstallMode;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// Open attribute bag (today every caller passes it empty; ABAC reads it from A3 on).
pub type Attrs = BTreeMap<String, Value>;

/// Who asks.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Subject {
    /// Who (user name, service principal id, agent id).
    #[serde(default)]
    pub sub: String,
    /// The principal kind (`user`, `group`, `service_principal`, `agent`); informational today.
    #[serde(default)]
    pub kind: String,
    /// The dashboard role; anything unknown has no ceiling.
    #[serde(default)]
    pub role: String,
    /// The subject's grants.
    #[serde(default)]
    pub grants: Vec<Grant>,
    /// Principals this subject acts for, origin first. Every link and the subject itself must pass.
    #[serde(default)]
    pub chain: Vec<Subject>,
    /// Attribute bag.
    #[serde(default)]
    pub attrs: Attrs,
    /// Custom roles (and the namespace-admin template) assigned to the subject, each on a node. They add to the grants
    /// and never past the role ceiling (see [`crate::custom_roles`]).
    #[serde(default)]
    pub custom: Vec<RoleAssignment>,
}

impl Subject {
    /// A subject from a v1 principal (no chain, empty attributes).
    pub fn from_principal(p: &Principal) -> Subject {
        Subject {
            sub: p.sub.clone(),
            kind: "user".into(),
            role: p.role.clone(),
            grants: p.grants.clone(),
            chain: vec![],
            attrs: Attrs::new(),
            custom: vec![],
        }
    }
}

/// What is asked: a registered action, resolved against the registry.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Action {
    /// The action id.
    pub id: String,
    /// The privilege it needs.
    pub need: Option<Privilege>,
    /// Roles that hold it outright.
    pub roles: Vec<String>,
    /// True when it is not a privilege.
    pub open: bool,
}

impl Action {
    /// The registered action `id`; `None` when it is not in the registry (callers deny: fail closed).
    pub fn registered(id: &str) -> Option<Action> {
        actions::action(id).map(Action::from_def)
    }

    fn from_def(d: &ActionDef) -> Action {
        Action {
            id: d.id.into(),
            need: d.need,
            roles: d.roles.iter().map(|r| (*r).to_string()).collect(),
            open: d.open,
        }
    }
}

/// What it is done to.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Resource {
    /// The node id; empty: the dashboard surface (role ceiling only).
    #[serde(default)]
    pub id: String,
    /// The resource kind (`org`, `catalog`, `namespace`, `asset`, `dashboard`); informational today.
    #[serde(default)]
    pub kind: String,
    /// The node and its ancestors, nearest first (org last). Empty with a non-empty `id`: an unknown scope.
    #[serde(default)]
    pub lineage: Vec<String>,
    /// The governance nodes the dashboard surface is used in (workspace, department, organization ids): where a custom
    /// role assigned on one of them applies to a dashboard action. Empty: no node, no custom role.
    #[serde(default)]
    pub scope: Vec<String>,
    /// Attribute bag (governed tags land here in A2).
    #[serde(default)]
    pub attrs: Attrs,
}

impl Resource {
    /// The node `id` of `h` with its lineage (empty lineage when the node is unknown).
    pub fn from_hierarchy(h: &Hierarchy, id: &str) -> Resource {
        Resource {
            id: id.into(),
            kind: h.kind(id).map(|k| format!("{k:?}").to_lowercase()).unwrap_or_default(),
            lineage: h.lineage(id).into_iter().map(str::to_string).collect(),
            scope: vec![],
            attrs: Attrs::new(),
        }
    }

    /// The dashboard surface.
    pub fn dashboard() -> Resource {
        Resource { kind: "dashboard".into(), ..Resource::default() }
    }
}

/// The circumstances.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Context {
    /// Install mode.
    pub mode: InstallMode,
    /// Attribute bag (time, placement, spend land here in A3).
    #[serde(default)]
    pub attrs: Attrs,
}

impl Context {
    /// A context with no attributes.
    pub fn new(mode: InstallMode) -> Context {
        Context { mode, attrs: Attrs::new() }
    }
}

/// One stage of the evaluation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Stage {
    /// `rbac`, `acl`, `abac`, `chain`, `deny`.
    pub stage: &'static str,
    /// `pass`, `deny` or `skip`.
    pub outcome: &'static str,
    /// Why.
    pub reason: &'static str,
    /// The chain link (0 = origin) this stage ran for; absent for a single subject.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub link: Option<usize>,
}

/// The answer, with the stages that led to it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Decision {
    /// Allowed or not.
    pub allowed: bool,
    /// The reason code of the deciding stage.
    pub reason: &'static str,
    /// The effective privilege the decision was made from.
    pub effective: Effective,
    /// Every stage that ran, in order.
    pub stages: Vec<Stage>,
    /// The first chain link that failed.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chain_failed: Option<usize>,
    /// The action id asked.
    pub action: String,
}

/// Verdict of the pre-existing scoped logic.
pub(crate) struct Verdict {
    pub allowed: bool,
    pub reason: &'static str,
    pub effective: Effective,
}

/// The effective privilege of a role with `grants` at a node whose lineage (nearest first) is `lineage`; empty
/// lineage is an unknown node. (Lifted unchanged from `access::effective`.)
pub(crate) fn effective_at<S: AsRef<str>>(
    mode: InstallMode,
    role: &str,
    grants: &[Grant],
    lineage: &[S],
) -> Effective {
    let none = Effective { privilege: None, source: None, capped: false };
    let Some(ceiling) = role_ceiling(role) else {
        return none;
    };
    if mode == InstallMode::Local {
        return Effective { privilege: Some(ceiling), source: Some(Source::LocalMode), capped: false };
    }
    if lineage.is_empty() {
        return none;
    }
    if role == "admin" {
        return Effective { privilege: Some(Privilege::Manage), source: Some(Source::RoleAdmin), capped: false };
    }
    let best = grants
        .iter()
        .filter(|g| lineage.iter().any(|l| l.as_ref() == g.scope))
        // strongest grant; on a tie the one nearest the node (lowest lineage index), then the first listed
        .min_by_key(|g| {
            (
                std::cmp::Reverse(g.privilege),
                lineage.iter().position(|l| l.as_ref() == g.scope),
            )
        });
    match best {
        None => none,
        Some(g) => Effective {
            privilege: Some(g.privilege.min(ceiling)),
            source: Some(Source::Grant { on: g.scope.clone(), granted: g.privilege }),
            capped: g.privilege > ceiling,
        },
    }
}

/// Stages 1-2 for a node: may a role with `grants` do `need` there? (Lifted unchanged from `access::decide`.)
pub(crate) fn scoped_verdict<S: AsRef<str>>(
    mode: InstallMode,
    role: &str,
    grants: &[Grant],
    lineage: &[S],
    need: Privilege,
) -> Verdict {
    let eff = effective_at(mode, role, grants, lineage);
    let reason = match (&eff.privilege, &eff.source) {
        (Some(p), Some(src)) if *p >= need => match src {
            Source::LocalMode => "local_mode",
            Source::RoleAdmin => "role_admin",
            Source::Grant { .. } => "grant",
            Source::RoleCeiling => "ceiling",
        },
        _ if mode == InstallMode::Shared && lineage.is_empty() => "unknown_scope",
        (Some(Privilege::Browse), _) => "browse_only",
        (Some(_), _) => "insufficient",
        (None, _) => "no_grant",
    };
    let allowed = matches!(reason, "local_mode" | "role_admin" | "grant");
    Verdict { allowed, reason, effective: eff }
}

/// Stage 1 alone, for a resource that is not a node (the dashboard surface).
fn unscoped_verdict(role: &str, action: &Action) -> Verdict {
    let ceiling = role_ceiling(role);
    let eff = Effective {
        privilege: ceiling,
        source: ceiling.map(|_| Source::RoleCeiling),
        capped: false,
    };
    let reason = if action.open {
        "open_action"
    } else if action.roles.iter().any(|r| r == role) {
        "role"
    } else {
        match (ceiling, action.need) {
            (None, _) => "no_role",
            (Some(c), Some(n)) if c >= n => "ceiling",
            _ => "insufficient",
        }
    };
    Verdict { allowed: matches!(reason, "ceiling" | "role"), reason, effective: eff }
}

/// The grants a subject's assignments imply: the namespace-admin template is a manage grant on its namespace, capped
/// by the role ceiling like any other grant.
fn implied_grants(link: &Subject) -> Vec<Grant> {
    link.custom
        .iter()
        .filter(|c| c.role == NAMESPACE_ADMIN)
        .map(|c| Grant { scope: c.node.clone(), privilege: Privilege::Manage })
        .collect()
}

/// Whether an assignment of the subject holds `action` on `resource` and the role ceiling lets it: the assignment's
/// node is the resource, an ancestor of it (`lineage`), or one of the governance nodes of the dashboard surface
/// (`scope`); the action must pass [`RoleAssignment::actions_held`]; and what it needs is at most the ceiling.
fn custom_holds(link: &Subject, action: &Action, resource: &Resource) -> bool {
    let (Some(need), Some(ceiling)) = (action.need, role_ceiling(&link.role)) else { return false };
    if need > ceiling || action.open {
        return false;
    }
    link.custom.iter().any(|c| {
        let at = if resource.id.is_empty() {
            resource.scope.iter().any(|n| n == &c.node)
        } else {
            resource.lineage.iter().any(|n| n == &c.node)
        };
        at && c.actions_held().contains(&action.id.as_str())
    })
}

fn one_link(
    link: &Subject,
    action: &Action,
    resource: &Resource,
    ctx: &Context,
    at: Option<usize>,
    stages: &mut Vec<Stage>,
) -> Verdict {
    let scoped = !resource.id.is_empty() && !action.open && action.need.is_some();
    let stage = |stage, allowed: bool, reason| Stage {
        stage,
        outcome: if allowed { "pass" } else { "deny" },
        reason,
        link: at,
    };
    let v = if scoped {
        let need = action.need.expect("scoped implies a need");
        let mut grants = link.grants.clone();
        grants.extend(implied_grants(link));
        let mut v = scoped_verdict(ctx.mode, &link.role, &grants, &resource.lineage, need);
        let has_ceiling = role_ceiling(&link.role).is_some();
        if !v.allowed && ctx.mode == InstallMode::Shared && custom_holds(link, action, resource) {
            v.allowed = true;
            v.reason = "custom_role";
        }
        stages.push(stage("rbac", has_ceiling, if has_ceiling { "ceiling" } else { "no_role" }));
        stages.push(stage("acl", v.allowed, v.reason));
        v
    } else {
        let mut v = unscoped_verdict(&link.role, action);
        if !v.allowed && ctx.mode == InstallMode::Shared && custom_holds(link, action, resource) {
            v.allowed = true;
            v.reason = "custom_role";
        }
        stages.push(stage("rbac", v.allowed, v.reason));
        v
    };
    if v.allowed {
        stages.push(Stage { stage: "abac", outcome: "skip", reason: "no_conditions", link: at });
        stages.push(Stage { stage: "deny", outcome: "pass", reason: "no_deny", link: at });
    }
    v
}

/// May `subject` do `action` to `resource` in `context`? Fails closed: an unregistered action is not a thing the
/// caller can build (see [`Action::registered`]); an open action is never held through a role.
pub fn decide(subject: &Subject, action: &Action, resource: &Resource, context: &Context) -> Decision {
    let mut stages = Vec::new();
    if action.id.starts_with("delegated.") {
        stages.push(Stage { stage: "rbac", outcome: "deny", reason: "delegated_engine_required", link: None });
        return Decision {
            allowed: false,
            reason: "delegated_engine_required",
            effective: Effective { privilege: None, source: None, capped: false },
            stages,
            chain_failed: None,
            action: action.id.clone(),
        };
    }
    if action.id.starts_with("registry.") {
        // registry actions are decided by `crate::registry` (their own grants); never by a privilege here
        stages.push(Stage { stage: "rbac", outcome: "deny", reason: "registry_engine_required", link: None });
        return Decision {
            allowed: false,
            reason: "registry_engine_required",
            effective: Effective { privilege: None, source: None, capped: false },
            stages,
            chain_failed: None,
            action: action.id.clone(),
        };
    }
    if subject.chain.is_empty() {
        let v = one_link(subject, action, resource, context, None, &mut stages);
        return Decision {
            allowed: v.allowed,
            reason: v.reason,
            effective: v.effective,
            stages,
            chain_failed: None,
            action: action.id.clone(),
        };
    }
    let links: Vec<&Subject> = subject.chain.iter().chain(std::iter::once(subject)).collect();
    let mut last = None;
    for (i, link) in links.iter().enumerate() {
        let v = one_link(link, action, resource, context, Some(i), &mut stages);
        if !v.allowed {
            stages.push(Stage { stage: "chain", outcome: "deny", reason: "chain_failed", link: Some(i) });
            return Decision {
                allowed: false,
                reason: "chain_failed",
                effective: v.effective,
                stages,
                chain_failed: Some(i),
                action: action.id.clone(),
            };
        }
        last = Some(v);
    }
    let v = last.expect("a chain has at least the subject");
    stages.push(Stage { stage: "chain", outcome: "pass", reason: "all_links_pass", link: None });
    Decision { allowed: true, reason: v.reason, effective: v.effective, stages, chain_failed: None, action: action.id.clone() }
}

/// The ids of the registered, non-open actions that `subject` may do: on the dashboard surface every action (by the
/// role ceiling), at a node the node actions (`org` / `namespace` kind: the grant-aware ones).
pub fn effective_permissions(subject: &Subject, resource: &Resource, context: &Context) -> Vec<&'static str> {
    let scoped = !resource.id.is_empty();
    actions::ACTIONS
        .iter()
        .filter(|a| !a.open && (!scoped || a.kind != actions::ResourceKind::Dashboard))
        .filter(|a| decide(subject, &Action::from_def(a), resource, context).allowed)
        .map(|a| a.id)
        .collect()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    op: String,
    #[serde(default)]
    subject: Subject,
    #[serde(default)]
    action: String,
    #[serde(default)]
    resource: Option<Resource>,
    #[serde(default)]
    context: Option<Context>,
    #[serde(default)]
    nodes: Option<Vec<Node>>,
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn with_ok(v: Value) -> String {
    let mut m = match v {
        Value::Object(m) => m,
        other => {
            let mut m = Map::new();
            m.insert("value".into(), other);
            m
        }
    };
    m.insert("ok".into(), Value::Bool(true));
    Value::Object(m).to_string()
}

/// Largest request [`handle`] reads.
pub const MAX_REQUEST_BYTES: usize = 1 << 20;

/// JSON in, JSON out, for every binding. Requests:
/// `{"op": "decide", "subject": Subject, "action": "<id>", "resource": Resource?, "context": {"mode"}?, "nodes": [Node]?}`
/// answers `{"ok": true, "allowed", "reason", "effective", "stages", "chain_failed"?, "action"}`; `"op": "explain"` is
/// the same answer; `"op": "effective_permissions"` answers `{"ok": true, "permissions": [id]}`; `"op": "actions"`
/// answers `{"ok": true, "actions": [ActionDef]}`. `nodes` (a hierarchy) fills the resource's lineage when it names a
/// node without one. A missing context is shared mode. An unregistered action is a denial (`unknown_action`), never an
/// error: unknown means no.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return err("too_large");
    }
    if let Ok(v) = serde_json::from_str::<Value>(request) {
        if let Some(op) = v.get("op").and_then(Value::as_str).filter(|op| op.starts_with("delegated_")) {
            return crate::delegated::handle(op, &v);
        }
    }
    let Ok(req) = serde_json::from_str::<Request>(request) else {
        return err("invalid_request");
    };
    let ctx = req.context.unwrap_or_else(|| Context::new(InstallMode::Shared));
    let mut resource = req.resource.unwrap_or_else(Resource::dashboard);
    if !resource.id.is_empty() && resource.lineage.is_empty() {
        if let Some(nodes) = req.nodes {
            match Hierarchy::build(nodes) {
                Ok(h) => resource.lineage = h.lineage(&resource.id).into_iter().map(str::to_string).collect(),
                Err(e) => return err(e.code()),
            }
        }
    }
    match req.op.as_str() {
        "decide" | "explain" => match Action::registered(&req.action) {
            Some(a) => with_ok(json!(decide(&req.subject, &a, &resource, &ctx))),
            None => with_ok(json!({
                "allowed": false, "reason": "unknown_action",
                "effective": Effective { privilege: None, source: None, capped: false },
                "stages": [Stage { stage: "rbac", outcome: "deny", reason: "unknown_action", link: None }],
                "action": req.action,
            })),
        },
        "effective_permissions" => with_ok(json!({"permissions": effective_permissions(&req.subject, &resource, &ctx)})),
        "actions" => with_ok(json!({"actions": actions::ACTIONS})),
        _ => err("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn subj(role: &str) -> Subject {
        Subject { sub: "u".into(), role: role.into(), ..Subject::default() }
    }

    #[test]
    fn dashboard_actions_follow_the_role_ceiling_in_every_mode() {
        for mode in [InstallMode::Local, InstallMode::Shared] {
            let ctx = Context::new(mode);
            let d = |role: &str, id: &str| decide(&subj(role), &Action::registered(id).unwrap(), &Resource::dashboard(), &ctx);
            assert_eq!((d("viewer", "read").allowed, d("viewer", "read").reason), (true, "ceiling"));
            assert_eq!((d("viewer", "content").allowed, d("viewer", "content").reason), (false, "insufficient"));
            assert!(d("operator", "write").allowed && !d("operator", "config").allowed);
            assert!(d("admin", "config").allowed && d("admin", "push").allowed && d("pusher", "push").allowed);
            assert_eq!(d("pusher", "read").reason, "no_role");
            assert_eq!(d("nobody", "read").reason, "no_role");
            assert!(!d("admin", "public").allowed && !d("admin", "runtime").allowed);
        }
    }

    #[test]
    fn only_a_custodian_approves_or_releases_and_custodian_is_not_admin() {
        for mode in [InstallMode::Local, InstallMode::Shared] {
            let ctx = Context::new(mode);
            let d = |role: &str, id: &str| decide(&subj(role), &Action::registered(id).unwrap(), &Resource::dashboard(), &ctx).allowed;
            for id in ["privacy_reident_approve", "privacy_reident_release"] {
                assert!(d("custodian", id), "{id}");
                for role in ["admin", "operator", "viewer", "pusher", "nobody"] {
                    assert!(!d(role, id), "{role} {id}");
                }
            }
            assert!(d("admin", "privacy_reident_request") && !d("operator", "privacy_reident_request"));
            assert!(!d("custodian", "privacy_reident_request"), "a custodian does not ask");
            assert!(d("admin", "privacy_reident_read") && d("custodian", "privacy_reident_read"));
            assert!(!d("operator", "privacy_reident_read"));
            for id in ["read", "content", "write", "export", "config", "users", "audit", "restore", "delete", "push"] {
                assert!(!d("custodian", id), "custodian must not hold {id}");
            }
        }
    }

    #[test]
    fn registry_actions_are_never_decided_by_a_privilege() {
        for id in ["registry.submit", "registry.approve", "registry.revoke", "registry.manage_rules", "registry.approve_cross_org"] {
            for mode in [InstallMode::Local, InstallMode::Shared] {
                let d = decide(&subj("admin"), &Action::registered(id).unwrap(), &Resource::dashboard(), &Context::new(mode));
                assert_eq!((d.allowed, d.reason), (false, "registry_engine_required"), "{id}");
            }
        }
    }

    #[test]
    fn a_dashboard_decision_lists_its_stages() {
        let d = decide(&subj("viewer"), &Action::registered("read").unwrap(), &Resource::dashboard(), &Context::new(InstallMode::Shared));
        let names: Vec<_> = d.stages.iter().map(|s| (s.stage, s.outcome)).collect();
        assert_eq!(names, vec![("rbac", "pass"), ("abac", "skip"), ("deny", "pass")]);
    }

    #[test]
    fn a_chain_passes_only_if_every_link_does() {
        let hier = Hierarchy::build(vec![
            Node { id: "org_default".into(), parent: None, name: "o".into() },
            Node { id: "cat_a".into(), parent: Some("org_default".into()), name: "a".into() },
            Node { id: "ns_a".into(), parent: Some("cat_a".into()), name: "a".into() },
        ])
        .unwrap();
        let res = Resource::from_hierarchy(&hier, "ns_a");
        let ctx = Context::new(InstallMode::Shared);
        let act = Action::registered("run.debug.list").unwrap();
        let g = |p| vec![Grant { scope: "cat_a".into(), privilege: p }];
        let agent = Subject { sub: "bot".into(), role: "operator".into(), grants: g(Privilege::Read), ..Subject::default() };
        let alice_ok = Subject { sub: "alice".into(), role: "viewer".into(), grants: g(Privilege::Read), ..Subject::default() };
        let alice_no = Subject { sub: "alice".into(), role: "viewer".into(), ..Subject::default() };
        let with = |origin: Subject| Subject { chain: vec![origin], ..agent.clone() };
        let ok = decide(&with(alice_ok), &act, &res, &ctx);
        assert_eq!((ok.allowed, ok.reason, ok.chain_failed), (true, "grant", None));
        let bad = decide(&with(alice_no), &act, &res, &ctx);
        assert_eq!((bad.allowed, bad.reason, bad.chain_failed), (false, "chain_failed", Some(0)));
    }

    fn assigned(role: &str, level: crate::custom_roles::Level, node: &str, actions: &[&str]) -> RoleAssignment {
        RoleAssignment { role: role.into(), name: "R".into(), level, node: node.into(), actions: actions.iter().map(|a| a.to_string()).collect() }
    }

    fn ns_hier() -> Hierarchy {
        Hierarchy::build(vec![
            Node { id: "org_default".into(), parent: None, name: "o".into() },
            Node { id: "cat_a".into(), parent: Some("org_default".into()), name: "a".into() },
            Node { id: "ns_a".into(), parent: Some("cat_a".into()), name: "a".into() },
            Node { id: "ns_b".into(), parent: Some("cat_a".into()), name: "b".into() },
        ])
        .unwrap()
    }

    #[test]
    fn a_custom_role_on_a_namespace_or_its_ancestor_adds_to_the_grants_and_stops_at_the_ceiling() {
        use crate::custom_roles::Level;
        let h = ns_hier();
        let ctx = Context::new(InstallMode::Shared);
        let ask = |s: &Subject, id: &str, ns: &str| decide(s, &Action::registered(id).unwrap(), &Resource::from_hierarchy(&h, ns), &ctx);
        let mut s = subj("viewer");
        s.custom = vec![assigned("crole_0123456789abcdef", Level::Namespace, "ns_a", &["run.debug.list", "run.debug.control"])];
        let d = ask(&s, "run.debug.list", "ns_a");
        assert_eq!((d.allowed, d.reason), (true, "custom_role"));
        assert!(!ask(&s, "run.debug.list", "ns_b").allowed, "only on its node");
        assert!(!ask(&s, "run.debug.control", "ns_a").allowed, "a viewer's ceiling is read: manage stays out of reach");
        s.role = "admin".into();
        s.role = "operator".into();
        assert!(!ask(&s, "run.debug.control", "ns_a").allowed, "an operator's ceiling is content, below manage");
        // assigned on the catalog, it reaches both namespaces under it
        s.role = "viewer".into();
        s.custom = vec![assigned("crole_0123456789abcdef", Level::Org, "cat_a", &["run.debug.list"])];
        assert!(ask(&s, "run.debug.list", "ns_a").allowed && ask(&s, "run.debug.list", "ns_b").allowed);
        // no role at all has no ceiling, so nothing
        s.role = "".into();
        assert!(!ask(&s, "run.debug.list", "ns_a").allowed);
    }

    #[test]
    fn a_custom_role_cannot_carry_content_even_if_the_row_says_so() {
        use crate::custom_roles::Level;
        let h = ns_hier();
        let ctx = Context::new(InstallMode::Shared);
        let mut s = subj("viewer");
        s.custom = vec![assigned("crole_0123456789abcdef", Level::Org, "org_default", &["run.debug.list_content", "content", "write"])];
        let d = decide(&s, &Action::registered("run.debug.list_content").unwrap(), &Resource::from_hierarchy(&h, "ns_a"), &ctx);
        assert!(!d.allowed, "{d:?}");
        let mut res = Resource::dashboard();
        res.scope = vec!["org_default".into()];
        for id in ["content", "write"] {
            assert!(!decide(&s, &Action::registered(id).unwrap(), &res, &ctx).allowed, "{id}");
        }
    }

    #[test]
    fn a_custom_role_on_the_dashboard_surface_needs_a_scope_node_and_the_ceiling() {
        use crate::custom_roles::Level;
        let ctx = Context::new(InstallMode::Shared);
        let mut s = subj("viewer");
        s.custom = vec![assigned("crole_0123456789abcdef", Level::Workspace, "ws_1", &["read", "token"])];
        let at = |ws: &str| Resource { scope: vec![ws.into()], ..Resource::dashboard() };
        let read = Action::registered("audit").unwrap();
        assert!(!decide(&s, &read, &at("ws_1"), &ctx).allowed, "audit is not in the role");
        s.custom = vec![assigned("crole_0123456789abcdef", Level::Org, "org_default", &["audit"])];
        let o = Resource { scope: vec!["org_default".into()], ..Resource::dashboard() };
        assert!(!decide(&s, &read, &o, &ctx).allowed, "audit needs manage; a viewer's ceiling is read");
        s.role = "admin".into();
        assert!(decide(&s, &read, &Resource::dashboard(), &ctx).allowed, "an admin holds it anyway");
        let mut v = subj("viewer");
        v.custom = vec![assigned("crole_0123456789abcdef", Level::Org, "org_default", &["read"])];
        assert!(decide(&v, &Action::registered("read").unwrap(), &o, &ctx).allowed);
    }

    #[test]
    fn the_namespace_admin_template_is_a_manage_grant_on_its_namespace_under_the_ceiling() {
        use crate::custom_roles::Level;
        let h = ns_hier();
        let ctx = Context::new(InstallMode::Shared);
        let mut s = subj("admin");
        s.role = "operator".into();
        s.custom = vec![assigned("namespace_admin", Level::Namespace, "ns_a", &[])];
        let ask = |s: &Subject, id: &str, ns: &str| decide(s, &Action::registered(id).unwrap(), &Resource::from_hierarchy(&h, ns), &ctx);
        assert!(ask(&s, "run.debug.list", "ns_a").allowed, "read");
        assert!(!ask(&s, "run.debug.control", "ns_a").allowed, "operator ceiling caps the manage grant");
        assert!(!ask(&s, "run.debug.list", "ns_b").allowed);
    }

    #[test]
    fn json_entry_denies_the_unknown_and_explains_the_known() {
        let r: Value = serde_json::from_str(&handle(r#"{"op":"decide","subject":{"role":"admin"},"action":"nope"}"#)).unwrap();
        assert_eq!((r["ok"].clone(), r["allowed"].clone(), r["reason"].clone()), (json!(true), json!(false), json!("unknown_action")));
        let r: Value = serde_json::from_str(&handle(r#"{"op":"effective_permissions","subject":{"role":"viewer"}}"#)).unwrap();
        assert_eq!(r["permissions"], json!(["read", "token", "run.debug.list"]));
        for bad in ["{", r#"{"op":"decide","subject":{},"action":"read","extra":1}"#] {
            let r: Value = serde_json::from_str(&handle(bad)).unwrap();
            assert_eq!(r, json!({"ok": false, "error": "invalid_request"}));
        }
    }
}
