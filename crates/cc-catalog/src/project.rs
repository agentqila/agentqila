//! C3 v3 projects (spec 2026-10-20 section 6): a project belongs to a workspace; a personal project is one user's.
//!
//! ```text
//! prj_enter, in order:
//!   local mode                         -> shared_mode_only (projects exist only in shared mode)
//!   chain invalid (validate_chain)     -> invalid_chain
//!   project missing                    -> unknown_project
//!   `within` given, project's workspace differs -> unknown_project (same answer as missing, for every chain)
//!   project's workspace archived       -> workspace_archived
//!   for each link i (origin first):
//!     kind Agent                       -> passes (agents are bound by grants, checked in prj_decide)
//!     not org admin and not a member of the project's workspace -> not_member, chain_failed i
//!     personal project: link.sub != owner -> unknown_project, chain_failed i   (no existence leak, no admin bypass)
//!     team project: passes if org admin (role "admin"), workspace admin (ws_role Admin), sub in members,
//!                   or any of link.groups in members; else not_project_member, chain_failed i
//!   all links pass, project archived   -> project_archived (a non-member never learns it is archived)
//!   all links pass                     -> allowed, reason "project_member"
//! prj_decide = prj_enter; then ws_decide on the project's workspace (all its codes, its chain_failed);
//!   then the scope's catalog must be bound to the project: personal projects bind every catalog their workspace
//!   binds; team projects bind exactly `catalogs`; else not_bound_to_project (chain_failed None).
//!   Allowed answers keep ws_decide's reason and effective.
//! projects_of(who) = every project where prj_enter(mode, w, p, id, None, [who]) is allowed, sorted by (workspace, name).
//! ```
use std::collections::HashMap;

use serde::{Deserialize, Serialize};

use crate::access::Privilege;
use crate::hierarchy::{Hierarchy, MAX_NAME_LEN};
use crate::mode::InstallMode;
use crate::principal::{validate_chain, Principal2, PrincipalKind, WsRole};
use crate::scope::is_project_id;
use crate::workspace::{scope_catalog, ws_decide, Workspaces, WsDecision, WsStatus};

/// At most this many projects in one snapshot.
pub const MAX_PROJECTS: usize = 100_000;

/// Team project or a user's personal project.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProjectKind {
    /// Shared by its members.
    Team,
    /// One user's private space.
    Personal,
}

/// Active or archived.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProjectStatus {
    /// Usable. The default.
    #[default]
    Active,
    /// Refused.
    Archived,
}

/// One project as the host sends it.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Project {
    /// `prj_…`
    pub id: String,
    /// The owning workspace.
    pub workspace: String,
    /// Display name.
    pub name: String,
    /// Team or personal.
    pub kind: ProjectKind,
    /// The user of a personal project; `None` for a team project.
    #[serde(default)]
    pub owner: Option<String>,
    /// Active or archived.
    #[serde(default)]
    pub status: ProjectStatus,
    /// Principal or group ids (team projects only).
    #[serde(default)]
    pub members: Vec<String>,
    /// Catalogs the team project binds; each must be bound to the workspace (personal: empty, binds all).
    #[serde(default)]
    pub catalogs: Vec<String>,
}

/// One entry of [`projects_of`].
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ProjectEntry {
    /// The project id.
    pub id: String,
    /// Its name.
    pub name: String,
    /// Team or personal.
    pub kind: ProjectKind,
    /// Its workspace.
    pub workspace: String,
}

/// The validated projects of a snapshot.
#[derive(Clone, Debug, Default)]
pub struct Projects {
    by_id: HashMap<String, Project>,
}

impl Projects {
    /// No projects (snapshots built without a projects part).
    pub fn empty() -> Self {
        Self::default()
    }

    /// Validate and index; any problem is `invalid_projects` (the input is never echoed).
    pub fn build(list: Vec<Project>, w: &Workspaces) -> Result<Self, &'static str> {
        const E: &str = "invalid_projects";
        if list.len() > MAX_PROJECTS {
            return Err(E);
        }
        let mut by_id = HashMap::with_capacity(list.len());
        for p in list {
            let name_ok = !p.name.trim().is_empty() && p.name.chars().count() <= MAX_NAME_LEN;
            let shape_ok = match p.kind {
                ProjectKind::Personal => {
                    p.owner.as_deref().is_some_and(|o| !o.is_empty())
                        && p.members.is_empty()
                        && p.catalogs.is_empty()
                }
                ProjectKind::Team => p.owner.is_none(),
            };
            if !is_project_id(&p.id)
                || !name_ok
                || !shape_ok
                || w.get(&p.workspace).is_none()
                || p.catalogs
                    .iter()
                    .any(|c| w.binding(&p.workspace, c).is_none())
                || by_id.contains_key(&p.id)
            {
                return Err(E);
            }
            by_id.insert(p.id.clone(), p);
        }
        Ok(Self { by_id })
    }

    /// The project with this id.
    pub fn get(&self, id: &str) -> Option<&Project> {
        self.by_id.get(id)
    }

    /// The number of projects.
    pub fn len(&self) -> usize {
        self.by_id.len()
    }

    /// Whether there are no projects.
    pub fn is_empty(&self) -> bool {
        self.by_id.is_empty()
    }
}

fn deny(reason: &'static str, chain_failed: Option<usize>) -> WsDecision {
    WsDecision {
        allowed: false,
        reason,
        effective: None,
        chain_failed,
    }
}

fn admits(p: &Project, link: &Principal2) -> Result<(), &'static str> {
    if link.kind == PrincipalKind::Agent {
        return Ok(());
    }
    let org_admin = link.role == "admin";
    if !org_admin && !link.is_member(&p.workspace) {
        return Err("not_member");
    }
    match p.kind {
        ProjectKind::Personal => {
            if p.owner.as_deref() == Some(link.sub.as_str()) {
                Ok(())
            } else {
                Err("unknown_project")
            }
        }
        ProjectKind::Team => {
            let ok = org_admin
                || link.ws_role(&p.workspace) == Some(WsRole::Admin)
                || p.members
                    .iter()
                    .any(|m| m == &link.sub || link.groups.iter().any(|g| g == m));
            if ok {
                Ok(())
            } else {
                Err("not_project_member")
            }
        }
    }
}

/// May this chain work inside `project`? (see the module doc for the order of checks)
///
/// `within`, when given, is the workspace the caller acts in: a project of any other workspace answers
/// `unknown_project`, exactly as a project that does not exist does, so no chain (an org admin included) enters it.
pub fn prj_enter(
    mode: InstallMode,
    w: &Workspaces,
    p: &Projects,
    project: &str,
    within: Option<&str>,
    chain: &[Principal2],
) -> WsDecision {
    if mode == InstallMode::Local {
        return deny("shared_mode_only", None);
    }
    if validate_chain(chain).is_err() {
        return deny("invalid_chain", None);
    }
    let Some(pr) = p.get(project) else {
        return deny("unknown_project", None);
    };
    if within.is_some_and(|ws| ws != pr.workspace) {
        return deny("unknown_project", None);
    }
    match w.get(&pr.workspace) {
        Some(ws) if ws.status == WsStatus::Active => {}
        _ => return deny("workspace_archived", None),
    }
    for (i, link) in chain.iter().enumerate() {
        if let Err(reason) = admits(pr, link) {
            return deny(reason, Some(i));
        }
    }
    // Only a caller who would be admitted learns that the project is archived: a stranger gets the same answer as
    // for a project that does not exist (no probing of archived project ids).
    if pr.status == ProjectStatus::Archived {
        return deny("project_archived", None);
    }
    WsDecision {
        allowed: true,
        reason: "project_member",
        effective: None,
        chain_failed: None,
    }
}

/// `prj_enter` (with the same `within`), then the workspace decision, then the project's catalog bindings.
#[allow(clippy::too_many_arguments)]
pub fn prj_decide(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    p: &Projects,
    project: &str,
    within: Option<&str>,
    scope: &str,
    need: Privilege,
    chain: &[Principal2],
) -> WsDecision {
    let entered = prj_enter(mode, w, p, project, within, chain);
    if !entered.allowed {
        return entered;
    }
    let pr = p.get(project).expect("prj_enter found it");
    let d = ws_decide(mode, h, w, &pr.workspace, scope, need, chain);
    if !d.allowed {
        return d;
    }
    let bound = match pr.kind {
        ProjectKind::Personal => true,
        ProjectKind::Team => {
            scope_catalog(h, scope).is_some_and(|c| pr.catalogs.iter().any(|x| x == c))
        }
    };
    if bound {
        d
    } else {
        deny("not_bound_to_project", None)
    }
}

/// Every project `who` may enter, sorted by (workspace, name).
pub fn projects_of(
    mode: InstallMode,
    w: &Workspaces,
    p: &Projects,
    who: &Principal2,
) -> Vec<ProjectEntry> {
    let one = std::slice::from_ref(who);
    let mut out: Vec<ProjectEntry> = p
        .by_id
        .values()
        .filter(|pr| prj_enter(mode, w, p, &pr.id, None, one).allowed)
        .map(|pr| ProjectEntry {
            id: pr.id.clone(),
            name: pr.name.clone(),
            kind: pr.kind,
            workspace: pr.workspace.clone(),
        })
        .collect();
    out.sort_by(|a, b| (&a.workspace, &a.name, &a.id).cmp(&(&b.workspace, &b.name, &b.id)));
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hierarchy::Node;
    use crate::workspace::{Binding, BindingAccess, Workspace, WsStatus};

    fn h() -> Hierarchy {
        let n = |id: &str, p: Option<&str>| Node {
            id: id.into(),
            parent: p.map(Into::into),
            name: id.into(),
        };
        Hierarchy::build(vec![
            n("org_default", None),
            n("cat_legacy", Some("org_default")),
            n("ns_unassigned", Some("cat_legacy")),
            n("cat_finance", Some("org_default")),
            n("ns_payroll", Some("cat_finance")),
            n("cat_support", Some("org_default")),
            n("ns_tier1", Some("cat_support")),
        ])
        .unwrap()
    }

    fn w(h: &Hierarchy) -> Workspaces {
        let ws = |id: &str, status| Workspace {
            id: id.into(),
            name: id[3..].into(),
            status,
        };
        let bind = |w: &str, c: &str, access| Binding {
            workspace: w.into(),
            catalog: c.into(),
            access,
        };
        Workspaces::build(
            vec![
                ws("ws_fin", WsStatus::Active),
                ws("ws_sup", WsStatus::Active),
                ws("ws_old", WsStatus::Archived),
            ],
            vec![
                bind("ws_fin", "cat_finance", BindingAccess::ReadWrite),
                bind("ws_fin", "cat_legacy", BindingAccess::ReadOnly),
                bind("ws_sup", "cat_support", BindingAccess::ReadWrite),
                bind("ws_old", "cat_finance", BindingAccess::ReadWrite),
            ],
            h,
        )
        .unwrap()
    }

    fn user(sub: &str, ws: &str) -> Principal2 {
        serde_json::from_value(
            serde_json::json!({"sub": sub, "kind": "user", "role": "operator",
            "grants": [{"scope": "org_default", "privilege": "content"}],
            "memberships": [{"workspace": ws, "ws_role": "user"}]}),
        )
        .unwrap()
    }

    fn projects(w: &Workspaces) -> Projects {
        Projects::build(
            serde_json::from_value(serde_json::json!([
                {"id": "prj_close", "workspace": "ws_fin", "name": "Month close", "kind": "team",
                 "members": ["alice", "grp_auditors"], "catalogs": ["cat_finance"]},
                {"id": "prj_p_alice", "workspace": "ws_fin", "name": "alice", "kind": "personal", "owner": "alice"},
                {"id": "prj_old", "workspace": "ws_fin", "name": "Old", "kind": "team", "members": ["alice"],
                 "status": "archived"}
            ]))
            .unwrap(),
            w,
        )
        .unwrap()
    }

    #[test]
    fn a_team_member_enters_and_a_non_member_does_not() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let ok = prj_enter(
            InstallMode::Shared,
            &w,
            &p,
            "prj_close",
            None,
            &[user("alice", "ws_fin")],
        );
        assert_eq!((ok.allowed, ok.reason), (true, "project_member"));
        let no = prj_enter(
            InstallMode::Shared,
            &w,
            &p,
            "prj_close",
            None,
            &[user("bob", "ws_fin")],
        );
        assert_eq!(
            (no.allowed, no.reason, no.chain_failed),
            (false, "not_project_member", Some(0))
        );
    }

    #[test]
    fn a_personal_project_admits_only_its_owner_and_not_an_org_admin() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let mut admin = user("root", "ws_fin");
        admin.role = "admin".into();
        let d = prj_enter(InstallMode::Shared, &w, &p, "prj_p_alice", None, &[admin]);
        assert_eq!((d.allowed, d.reason), (false, "unknown_project"));
        let d = prj_enter(
            InstallMode::Shared,
            &w,
            &p,
            "prj_p_alice",
            None,
            &[user("alice", "ws_fin")],
        );
        assert!(d.allowed);
    }

    #[test]
    fn group_membership_counts_and_an_agent_link_passes_entry() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let mut aud = user("dora", "ws_fin");
        aud.groups = vec!["grp_auditors".into()];
        assert!(prj_enter(InstallMode::Shared, &w, &p, "prj_close", None, &[aud]).allowed);
        let agent: Principal2 = serde_json::from_value(serde_json::json!(
            {"sub": "asset_00000000000000a1", "kind": "agent", "role": "operator"}))
        .unwrap();
        assert!(
            prj_enter(
                InstallMode::Shared,
                &w,
                &p,
                "prj_close",
                None,
                &[user("alice", "ws_fin"), agent]
            )
            .allowed
        );
    }

    #[test]
    fn archived_unknown_and_local_mode() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let a = [user("alice", "ws_fin")];
        assert_eq!(
            prj_enter(InstallMode::Shared, &w, &p, "prj_old", None, &a).reason,
            "project_archived"
        );
        // a caller outside the project's workspace is not told that it is archived
        let stranger = prj_enter(
            InstallMode::Shared,
            &w,
            &p,
            "prj_old",
            None,
            &[user("mallory", "ws_other")],
        );
        assert!(!stranger.allowed && stranger.reason != "project_archived");
        assert_eq!(
            prj_enter(InstallMode::Shared, &w, &p, "prj_nope", None, &a).reason,
            "unknown_project"
        );
        assert_eq!(
            prj_enter(InstallMode::Local, &w, &p, "prj_close", None, &a).reason,
            "shared_mode_only"
        );
    }

    #[test]
    fn decide_intersects_the_workspace_decision_with_the_project_bindings() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let a = [user("alice", "ws_fin")];
        let d = prj_decide(
            InstallMode::Shared,
            &h,
            &w,
            &p,
            "prj_close",
            None,
            "ns_payroll",
            Privilege::Read,
            &a,
        );
        assert_eq!((d.allowed, d.reason), (true, "grant"));
        // cat_legacy is bound to ws_fin but not to the team project
        let d = prj_decide(
            InstallMode::Shared,
            &h,
            &w,
            &p,
            "prj_close",
            None,
            "ns_unassigned",
            Privilege::Read,
            &a,
        );
        assert_eq!((d.allowed, d.reason), (false, "not_bound_to_project"));
        // the personal project binds every catalog of its workspace
        let d = prj_decide(
            InstallMode::Shared,
            &h,
            &w,
            &p,
            "prj_p_alice",
            None,
            "ns_unassigned",
            Privilege::Read,
            &a,
        );
        assert!(d.allowed);
        // the project never widens the workspace: cat_support is not bound to ws_fin
        let d = prj_decide(
            InstallMode::Shared,
            &h,
            &w,
            &p,
            "prj_p_alice",
            None,
            "ns_tier1",
            Privilege::Read,
            &a,
        );
        assert_eq!((d.allowed, d.reason), (false, "not_bound"));
    }

    #[test]
    fn within_another_workspace_is_an_unknown_project_even_for_an_org_admin() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let mut admin = user("root", "ws_sup");
        admin.role = "admin".into();
        let a = [admin];
        let no = prj_enter(InstallMode::Shared, &w, &p, "prj_close", Some("ws_sup"), &a);
        assert_eq!(
            (no.allowed, no.reason, no.chain_failed),
            (false, "unknown_project", None)
        );
        // the same answer as a project that does not exist
        let missing = prj_enter(InstallMode::Shared, &w, &p, "prj_nope", Some("ws_sup"), &a);
        assert_eq!(
            (missing.reason, missing.chain_failed),
            (no.reason, no.chain_failed)
        );
        // without `within`, and with the right one, the admin is admitted
        assert!(prj_enter(InstallMode::Shared, &w, &p, "prj_close", None, &a).allowed);
        assert!(prj_enter(InstallMode::Shared, &w, &p, "prj_close", Some("ws_fin"), &a).allowed);
        // an archived project of another workspace is also unknown, not archived
        let d = prj_enter(InstallMode::Shared, &w, &p, "prj_old", Some("ws_sup"), &a);
        assert_eq!(d.reason, "unknown_project");
        let d = prj_enter(InstallMode::Shared, &w, &p, "prj_old", Some("ws_fin"), &a);
        assert_eq!(d.reason, "project_archived");
    }

    #[test]
    fn decide_within_another_workspace_is_an_unknown_project() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let mut admin = user("root", "ws_fin");
        admin.role = "admin".into();
        let a = [admin];
        let d = prj_decide(
            InstallMode::Shared,
            &h,
            &w,
            &p,
            "prj_close",
            Some("ws_sup"),
            "ns_payroll",
            Privilege::Read,
            &a,
        );
        assert_eq!(
            (d.allowed, d.reason, d.chain_failed),
            (false, "unknown_project", None)
        );
        let d = prj_decide(
            InstallMode::Shared,
            &h,
            &w,
            &p,
            "prj_close",
            Some("ws_fin"),
            "ns_payroll",
            Privilege::Read,
            &a,
        );
        assert!(d.allowed);
    }

    #[test]
    fn build_refuses_bad_projects() {
        let h = h();
        let w = w(&h);
        for bad in [
            serde_json::json!([{"id": "ws_x", "workspace": "ws_fin", "name": "x", "kind": "team"}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_none", "name": "x", "kind": "team"}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_fin", "name": " ", "kind": "team"}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_fin", "name": "x", "kind": "personal"}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_fin", "name": "x", "kind": "team", "owner": "a"}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_fin", "name": "x", "kind": "personal",
                                "owner": "a", "members": ["b"]}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_fin", "name": "x", "kind": "team",
                                "catalogs": ["cat_support"]}]),
            serde_json::json!([{"id": "prj_x", "workspace": "ws_fin", "name": "x", "kind": "team"},
                               {"id": "prj_x", "workspace": "ws_fin", "name": "y", "kind": "team"}]),
        ] {
            let list: Vec<Project> = serde_json::from_value(bad).unwrap();
            assert_eq!(Projects::build(list, &w).unwrap_err(), "invalid_projects");
        }
    }

    #[test]
    fn projects_of_lists_what_entry_allows() {
        let h = h();
        let w = w(&h);
        let p = projects(&w);
        let ids: Vec<_> = projects_of(InstallMode::Shared, &w, &p, &user("alice", "ws_fin"))
            .into_iter()
            .map(|e| e.id)
            .collect();
        // sorted by (workspace, name) in byte order: "Month close" sorts before "alice"; prj_old is archived
        assert_eq!(ids, vec!["prj_close", "prj_p_alice"]);
    }
}
