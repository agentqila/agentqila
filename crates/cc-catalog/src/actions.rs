//! The action registry: every thing a principal can ask to do is a registered action id, and the registry (not the
//! caller) says what it needs. Routes, gateways and hooks name an action; none of them names a role.
//!
//! - An action needs a [`Privilege`] (`need`): the principal's role ceiling, and in a scope also its grants, must reach
//!   it. Some dashboard actions also name `roles` that hold the action outright (the push token's `push`).
//! - The coarse dashboard permissions keep their historic ids (`read`, `content`, `write`, ...): the dashboard route
//!   table, its tests and the audit trail already speak them. The finer dotted ids (`content.view`, ...) are the same
//!   requirements under the names the access plan uses; they are registered now so features can declare them, and
//!   `tests` pins each to the coarse permission it equals.
//! - `open` actions (`public`, `runtime`) are not privileges: nobody holds them through a role; the host lets the
//!   route through without a dashboard credential (it authenticates itself).
//!
//! Adding an action here is the only way a route can be gated; ids are unique (tested).
use crate::access::Privilege;
use serde::Serialize;

/// How hard a decision on this action is to get around (the A7 label; today every registered action is enforced by
/// the dashboard or proxy process that calls `decide`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Tier {
    /// Enforced at the proxy or gateway.
    Strong,
    /// Enforced inside an embedded process.
    Medium,
    /// Enforced by framework middleware that a host can bypass.
    Advisory,
}

/// What an action is done to.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ResourceKind {
    /// The dashboard surface itself: no node, the role ceiling decides.
    Dashboard,
    /// An organization node.
    Org,
    /// A namespace node (and what is under it).
    Namespace,
}

/// One registered action.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct ActionDef {
    /// The id callers name.
    pub id: &'static str,
    /// What it is done to.
    pub kind: ResourceKind,
    /// The privilege it needs; `None`: only `roles` (or nobody, for an `open` action) hold it.
    pub need: Option<Privilege>,
    /// Roles that hold the action without the privilege check.
    pub roles: &'static [&'static str],
    /// The enforcement tier.
    pub tier: Tier,
    /// True for an action that is not a privilege (the route authenticates itself, or is public).
    pub open: bool,
    /// The name the dashboard's refusal message uses (`forbidden: role 'x' lacks '<label>'`): the historic coarse
    /// permission, so a message never changes when an action gets a finer id.
    pub label: &'static str,
    /// One line for the effective-permissions view.
    pub summary: &'static str,
}

const fn p(
    id: &'static str,
    kind: ResourceKind,
    need: Privilege,
    summary: &'static str,
) -> ActionDef {
    pl(id, kind, need, id, summary)
}

const fn pl(
    id: &'static str,
    kind: ResourceKind,
    need: Privilege,
    label: &'static str,
    summary: &'static str,
) -> ActionDef {
    ActionDef {
        id,
        kind,
        need: Some(need),
        roles: &[],
        tier: Tier::Strong,
        open: false,
        label,
        summary,
    }
}

const fn open(id: &'static str, summary: &'static str) -> ActionDef {
    ActionDef {
        id,
        kind: ResourceKind::Dashboard,
        need: None,
        roles: &[],
        tier: Tier::Advisory,
        open: true,
        label: id,
        summary,
    }
}

/// An action only the named roles hold: no privilege reaches it, so no role ceiling (not even `admin`) and no grant
/// stands in for it.
const fn held(
    id: &'static str,
    roles: &'static [&'static str],
    summary: &'static str,
) -> ActionDef {
    ActionDef { id, kind: ResourceKind::Dashboard, need: None, roles, tier: Tier::Strong, open: false, label: id, summary }
}

/// The custody role (telemetry stage 2, decision 8): approves and releases re-identification of a pseudonymised
/// person, and nothing else. It has no role ceiling (it reads no metrics, runs or content), it does not imply
/// `admin`, and `admin` does not hold it.
pub const CUSTODIAN: &str = "custodian";

/// Whether `role` is the custody role.
pub fn is_custodian(role: &str) -> bool {
    role == CUSTODIAN
}

use crate::delegated::{APPLICATION_OWNER, AUDITOR, DEPARTMENT_ADMIN};
use Privilege::{Content, Manage, Read};
use ResourceKind::{Dashboard, Namespace};

/// The registry. Order is display order.
pub const ACTIONS: &[ActionDef] = &[
    // not privileges
    open("public", "No credential: the route is public or authenticates itself"),
    open("runtime", "Embedded-SDK control plane: the handler authenticates the CC token"),
    // today's dashboard permissions, by their historic ids
    p("read", Dashboard, Read, "See metrics, runs and counts"),
    p("content", Dashboard, Content, "Read stored prompt, response and tool text"),
    p("write", Dashboard, Content, "Operational changes (playground, datasets, annotations, run stops)"),
    p("export", Dashboard, Content, "Export data"),
    p("token", Dashboard, Read, "Hold a workspace access token"),
    p("delete", Dashboard, Manage, "Remove data"),
    p("config", Dashboard, Manage, "Change settings, rules, channels and configuration"),
    p("users", Dashboard, Manage, "Manage accounts, groups and grants"),
    p("audit", Dashboard, Manage, "Read the audit trail"),
    p("restore", Dashboard, Manage, "Decrypt vault tokens"),
    ActionDef {
        id: "push",
        kind: Dashboard,
        need: None,
        roles: &["admin", "pusher"],
        tier: Tier::Strong,
        open: false,
        label: "push",
        summary: "Push telemetry into the dashboard",
    },
    // the same requirements under the access plan's names (not yet routed)
    pl("content.view", Dashboard, Content, "content", "View stored content"),
    pl("content.restore", Dashboard, Manage, "restore", "Restore tokenized content"),
    pl("audit.read", Dashboard, Manage, "audit", "Read the audit trail"),
    pl("session.stop", Dashboard, Content, "write", "Stop a session or run"),
    pl("budget.edit", Dashboard, Manage, "config", "Edit budgets"),
    pl("rules.edit", Dashboard, Manage, "config", "Edit rules"),
    pl("grants.manage", Dashboard, Manage, "users", "Manage grants"),
    pl("identity.manage", Dashboard, Manage, "users", "Manage identity settings"),
    pl("partners.manage", Dashboard, Manage, "config", "Manage cross-organization partners"),
    pl("features.manage", Dashboard, Manage, "config", "Switch features on and off, request and approve risky switches"),
    pl("reconcile.manage", Dashboard, Manage, "config", "Import a provider usage export and read the reconciliation against recorded usage"),
    pl("judges.author", Dashboard, Manage, "config", "Create and edit judge definitions"),
    pl("judges.approve", Dashboard, Manage, "config", "Approve judge definitions and set judge policy"),
    // debug mode
    pl("run.debug.list", Namespace, Read, "read", "List held requests (metadata)"),
    pl("run.debug.list_content", Namespace, Content, "content", "List held requests with their content"),
    pl("run.debug.control", Namespace, Manage, "config", "Breakpoints, resume, step, reject, stop"),
    // registry approvals: decided by `crate::registry` (grants of these actions, deny wins, environment conditions);
    // the generic `decide` refuses them so a Manage grant can never stand in for an approver grant
    pl("registry.submit", Namespace, Content, "registry.submit", "Submit an asset for registration"),
    pl("registry.approve", Namespace, Manage, "registry.approve", "Approve a registration"),
    pl("registry.revoke", Namespace, Manage, "registry.revoke", "Revoke an approved registration"),
    pl("registry.manage_rules", Namespace, Manage, "registry.manage_rules", "Edit approval rules and workflows"),
    pl("registry.approve_cross_org", Namespace, Manage, "registry.approve_cross_org", "Supply one key of a two-organization approval"),
    // re-identification under dual control (telemetry stage 2): a manager asks, custodians approve and release
    pl("privacy_reident_request", Dashboard, Manage, "privacy_reident_request", "Ask to re-identify a pseudonymised person (reason required)"),
    ActionDef {
        id: "privacy_reident_read",
        kind: Dashboard,
        need: Some(Manage),
        roles: &[CUSTODIAN],
        tier: Tier::Strong,
        open: false,
        label: "privacy_reident_read",
        summary: "List re-identification requests (no identifiers)",
    },
    held("privacy_reident_approve", &[CUSTODIAN], "Approve a re-identification request (custodian, not the requester)"),
    held("privacy_reident_release", &[CUSTODIAN], "Release the sealed copies of an approved request (custodian, single use)"),
    // delegated administration (D-E1): decided by `crate::delegated` from scope facts; the generic `decide` refuses
    // them (`delegated_engine_required`), so no role ceiling or grant stands in for a delegation
    held("delegated.workspace.create", &[DEPARTMENT_ADMIN], "Create a workspace inside the department"),
    held("delegated.workspace.administer", &[DEPARTMENT_ADMIN], "Administer a workspace in scope"),
    held("delegated.workspace.move_department", &[], "Move a workspace out of its department (org admin only)"),
    held("delegated.department.policy", &[DEPARTMENT_ADMIN], "Set department policy within org-mandated limits"),
    held("delegated.department.view", &[DEPARTMENT_ADMIN], "See the department's workspaces"),
    held("delegated.workspace.view", &[DEPARTMENT_ADMIN], "See a workspace's metrics, runs, cost, agents"),
    held("delegated.department.read_metrics", &[DEPARTMENT_ADMIN], "Read aggregates and run metadata of the department's workspaces"),
    held("delegated.application.approve_onboarding", &[DEPARTMENT_ADMIN], "Approve application onboarding"),
    held("delegated.application.manage", &[DEPARTMENT_ADMIN, APPLICATION_OWNER], "Manage an application's credential, use list, evaluation, agents"),
    held("delegated.application.view", &[DEPARTMENT_ADMIN, APPLICATION_OWNER], "See an application's runs, health, evaluation"),
    held("delegated.audit.read", &[AUDITOR], "Read audit log, decisions, configuration history, evidence"),
    held("delegated.delegations.read", &[DEPARTMENT_ADMIN, AUDITOR], "List delegations in scope"),
    held("delegated.grant", &[DEPARTMENT_ADMIN], "Appoint a strictly weaker delegated role"),
    held("delegated.revoke", &[DEPARTMENT_ADMIN], "Remove a strictly weaker delegated role"),
    held("delegated.content.read", &[], "Stored content or secrets: never through delegation"),
];

/// The registered action with this id.
pub fn action(id: &str) -> Option<&'static ActionDef> {
    ACTIONS.iter().find(|a| a.id == id)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_custodian_role_is_its_own_thing() {
        assert!(is_custodian("custodian") && !is_custodian("admin") && !is_custodian(""));
        assert_eq!(crate::access::role_ceiling(CUSTODIAN), None, "a custodian reads nothing by role");
        for id in ["privacy_reident_approve", "privacy_reident_release"] {
            let a = action(id).unwrap();
            assert_eq!((a.need, a.roles, a.open), (None, &[CUSTODIAN][..], false), "{id}");
        }
        assert_eq!(action("privacy_reident_request").unwrap().need, Some(Manage));
        assert_eq!(action("privacy_reident_read").unwrap().roles, &[CUSTODIAN][..]);
    }

    #[test]
    fn every_delegated_engine_action_is_registered() {
        for (id, _, _, _) in crate::delegated::ACTIONS {
            let a = action(id).unwrap_or_else(|| panic!("{id} not registered"));
            assert_eq!((a.need, a.open), (None, false), "{id}");
        }
    }

    #[test]
    fn ids_are_unique() {
        for (i, a) in ACTIONS.iter().enumerate() {
            assert!(
                ACTIONS[i + 1..].iter().all(|b| b.id != a.id),
                "duplicate action id {}",
                a.id
            );
        }
    }

    #[test]
    fn every_action_is_either_open_or_gated() {
        for a in ACTIONS {
            if a.id == "delegated.workspace.move_department" || a.id == "delegated.content.read" {
                continue; // org admin only / never: decided by crate::delegated, no role listed
            }
            assert_eq!(
                a.open,
                a.need.is_none() && a.roles.is_empty(),
                "{} must be open or name a privilege or roles",
                a.id
            );
        }
    }

    #[test]
    fn plan_names_equal_the_coarse_permission_they_refine() {
        for (fine, coarse) in [
            ("content.view", "content"),
            ("content.restore", "restore"),
            ("audit.read", "audit"),
            ("session.stop", "write"),
            ("budget.edit", "config"),
            ("rules.edit", "config"),
            ("grants.manage", "users"),
            ("identity.manage", "users"),
            ("partners.manage", "config"),
            ("features.manage", "config"),
            ("reconcile.manage", "config"),
            ("judges.author", "config"),
            ("judges.approve", "config"),
        ] {
            let (f, c) = (action(fine).unwrap(), action(coarse).unwrap());
            assert_eq!((f.need, f.roles), (c.need, c.roles), "{fine} vs {coarse}");
            assert_eq!(f.label, c.id, "{fine} refuses under its coarse name");
        }
    }

    #[test]
    fn debug_actions_need_what_the_debugger_rules_say() {
        assert_eq!(action("run.debug.list").unwrap().need, Some(Privilege::Read));
        assert_eq!(action("run.debug.list_content").unwrap().need, Some(Privilege::Content));
        assert_eq!(action("run.debug.control").unwrap().need, Some(Privilege::Manage));
    }
}
