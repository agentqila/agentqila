//! Workspace access: membership, binding and grant, decided per link of a delegation chain.
//!
//! A workspace is where a team works; catalogs are bound to it (`read_write` or `read_only`) and a catalog bound to
//! several workspaces is shared between them. For each link, in order:
//!
//! 1. the workspace exists (else `unknown_workspace`) and the link is a member, directly or through a group
//!    (else `not_member`); an org admin (role `admin`) needs no membership and no grant (`org_admin`), but the
//!    binding still applies to it, so a workspace only ever reaches its bound catalogs;
//! 2. the workspace is `active` (else `workspace_archived`, org admins included);
//! 3. the scope's catalog (the scope itself, or a namespace's parent) is bound to the workspace (else `not_bound`;
//!    an organization is never bound); a `read_only` binding caps the privilege at `content`;
//! 4. R1's effective privilege (strongest grant, own or group, on the node or an ancestor, capped by the role) capped
//!    by the binding is at least `need`; else `capped` when the grant alone was enough, otherwise R1's reasons
//!    (`browse_only`, `insufficient`, `no_grant`).
//!
//! A chain is allowed only if every link is; `chain_failed` is the first failing link. Local mode allows up to the
//! role, as R1 does, and has one workspace, `ws_default`.
use crate::access::{
    effective, role_ceiling, visible_namespaces, Effective, Privilege, Source, Visible,
};
use crate::hierarchy::{Hierarchy, MAX_NAME_LEN};
use crate::mode::InstallMode;
use crate::principal::{validate_chain, Principal2, WsRole};
use crate::scope::{is_workspace_id, Kind, WS_DEFAULT};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap, HashSet};

/// The most workspaces one snapshot may hold.
pub const MAX_WORKSPACES: usize = 10_000;
/// The most bindings one snapshot may hold.
pub const MAX_BINDINGS: usize = 100_000;

/// Whether a workspace is in use.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WsStatus {
    /// In use. The default.
    #[default]
    Active,
    /// Archived: nobody works in it, org admins included.
    Archived,
}

/// One workspace as the host stores it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Workspace {
    /// Immutable id (`ws_…`).
    pub id: String,
    /// Display name.
    pub name: String,
    /// Whether it is in use.
    #[serde(default)]
    pub status: WsStatus,
}

/// What a binding lets a workspace do in a catalog.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BindingAccess {
    /// Everything the grants allow. The default.
    #[default]
    ReadWrite,
    /// At most `content`: the catalog can be read, not changed, from this workspace.
    ReadOnly,
}

impl BindingAccess {
    /// The strongest privilege the binding allows.
    pub fn cap(self) -> Privilege {
        match self {
            BindingAccess::ReadWrite => Privilege::Manage,
            BindingAccess::ReadOnly => Privilege::Content,
        }
    }
}

/// A catalog bound to a workspace.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Binding {
    /// The workspace id.
    pub workspace: String,
    /// The catalog id.
    pub catalog: String,
    /// What the binding allows.
    #[serde(default)]
    pub access: BindingAccess,
}

/// The workspaces and their bindings, validated once against a hierarchy.
#[derive(Debug, Clone, Default)]
pub struct Workspaces {
    by_id: HashMap<String, Workspace>,
    bound: HashMap<String, BTreeMap<String, BindingAccess>>,
}

impl Workspaces {
    /// Validate the host's rows: well-formed unique workspace ids, names of 1 to 128 characters, bindings of a known
    /// workspace to a catalog of `h`, each pair once. Any problem is `invalid_workspaces`.
    pub fn build(ws: Vec<Workspace>, b: Vec<Binding>, h: &Hierarchy) -> Result<Self, &'static str> {
        const BAD: &str = "invalid_workspaces";
        if ws.len() > MAX_WORKSPACES || b.len() > MAX_BINDINGS {
            return Err(BAD);
        }
        let mut by_id = HashMap::with_capacity(ws.len());
        for w in ws {
            let named = !w.name.trim().is_empty() && w.name.chars().count() <= MAX_NAME_LEN;
            if !is_workspace_id(&w.id) || !named || by_id.contains_key(&w.id) {
                return Err(BAD);
            }
            by_id.insert(w.id.clone(), w);
        }
        let mut bound: HashMap<String, BTreeMap<String, BindingAccess>> = HashMap::new();
        for x in b {
            if !by_id.contains_key(&x.workspace) || h.kind(&x.catalog) != Some(Kind::Catalog) {
                return Err(BAD);
            }
            let cats = bound.entry(x.workspace).or_default();
            if cats.insert(x.catalog, x.access).is_some() {
                return Err(BAD);
            }
        }
        Ok(Workspaces { by_id, bound })
    }

    /// The workspace with this id.
    pub fn get(&self, id: &str) -> Option<&Workspace> {
        self.by_id.get(id)
    }

    /// What the binding of `catalog` to `workspace` allows; `None` when not bound.
    pub fn binding(&self, workspace: &str, catalog: &str) -> Option<BindingAccess> {
        self.bound.get(workspace)?.get(catalog).copied()
    }

    /// The number of workspaces.
    pub fn len(&self) -> usize {
        self.by_id.len()
    }

    /// Whether there are no workspaces.
    pub fn is_empty(&self) -> bool {
        self.by_id.is_empty()
    }

    fn bound_catalogs(&self, workspace: &str) -> impl Iterator<Item = (&str, BindingAccess)> {
        self.bound
            .get(workspace)
            .into_iter()
            .flat_map(|m| m.iter().map(|(c, a)| (c.as_str(), *a)))
    }
}

/// The answer to "may this chain do `need` on this scope in this workspace?".
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WsDecision {
    /// Allowed or not.
    pub allowed: bool,
    /// `local_mode`, `org_admin`, `grant` when allowed; `invalid_chain`, `unknown_workspace`, `not_member`,
    /// `workspace_archived`, `unknown_scope`, `not_bound`, `capped`, `browse_only`, `insufficient`, `no_grant`
    /// when denied. With a chain: the first failing link's reason, or the last link's when allowed.
    pub reason: &'static str,
    /// The effective privilege the decision was made from (after the binding cap); `None` when the link was denied
    /// before grants were looked at.
    pub effective: Option<Effective>,
    /// The index of the first link that was denied (0 for a single principal).
    pub chain_failed: Option<usize>,
}

pub(crate) fn is_org_admin(p: &Principal2) -> bool {
    p.role == "admin"
}

pub(crate) fn from_privilege(
    privilege: Option<Privilege>,
    need: Privilege,
    granted: Option<Privilege>,
) -> &'static str {
    match privilege {
        Some(p) if p >= need => "grant",
        _ if granted.is_some_and(|g| g >= need) => "capped",
        Some(Privilege::Browse) => "browse_only",
        Some(_) => "insufficient",
        None => "no_grant",
    }
}

/// One link: (reason, effective). Allowed when the reason is `local_mode`, `org_admin` or `grant`.
pub(crate) fn link(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    scope: &str,
    need: Privilege,
    p: &Principal2,
) -> (&'static str, Option<Effective>) {
    if mode == InstallMode::Local {
        let eff = effective(mode, h, &p.as_v1(), scope);
        let reason = match eff.privilege {
            Some(x) if x >= need => "local_mode",
            other => from_privilege(other, need, None),
        };
        return (reason, Some(eff));
    }
    let Some(ws) = w.get(workspace) else {
        return ("unknown_workspace", None);
    };
    let admin = is_org_admin(p);
    if !admin && !p.is_member(workspace) {
        return ("not_member", None);
    }
    if ws.status != WsStatus::Active {
        return ("workspace_archived", None);
    }
    if !h.contains(scope) {
        return ("unknown_scope", None);
    }
    let Some(access) = scope_catalog(h, scope).and_then(|c| w.binding(workspace, c)) else {
        return ("not_bound", None);
    };
    if admin {
        let privilege = Privilege::Manage.min(access.cap());
        let eff = Effective {
            privilege: Some(privilege),
            source: Some(Source::RoleAdmin),
            capped: privilege < Privilege::Manage,
        };
        let reason = if privilege >= need {
            "org_admin"
        } else {
            "capped"
        };
        return (reason, Some(eff));
    }
    let eff = effective(mode, h, &p.as_v1(), scope);
    let granted = match &eff.source {
        Some(Source::Grant { granted, .. }) => Some(*granted),
        _ => None,
    };
    let privilege = eff.privilege.map(|x| x.min(access.cap()));
    let eff = Effective {
        capped: eff.capped || privilege < eff.privilege,
        privilege,
        source: eff.source,
    };
    (from_privilege(privilege, need, granted), Some(eff))
}

/// The catalog a scope belongs to: the scope itself for a catalog, its parent for a namespace, `None` otherwise
/// (an organization is never bound).
pub(crate) fn scope_catalog<'a>(h: &'a Hierarchy, scope: &'a str) -> Option<&'a str> {
    match h.kind(scope) {
        Some(Kind::Catalog) => Some(scope),
        Some(Kind::Namespace) => h.parent(scope),
        _ => None,
    }
}

pub(crate) fn allows(reason: &str) -> bool {
    matches!(reason, "local_mode" | "org_admin" | "grant")
}

/// Decide whether every link of `chain` may do `need` on `scope` in `workspace`. A single principal is a chain of
/// one.
pub fn ws_decide(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    scope: &str,
    need: Privilege,
    chain: &[Principal2],
) -> WsDecision {
    if let Err(code) = validate_chain(chain) {
        return WsDecision {
            allowed: false,
            reason: code,
            effective: None,
            chain_failed: None,
        };
    }
    let mut last = ("invalid_chain", None);
    for (i, p) in chain.iter().enumerate() {
        let (reason, effective) = link(mode, h, w, workspace, scope, need, p);
        if !allows(reason) {
            return WsDecision {
                allowed: false,
                reason,
                effective,
                chain_failed: Some(i),
            };
        }
        last = (reason, effective);
    }
    WsDecision {
        allowed: true,
        reason: last.0,
        effective: last.1,
        chain_failed: None,
    }
}

/// The namespaces at or below `within` (default: every catalog bound to the workspace) where every link of `chain`
/// may do `need` in `workspace`, in id order. Same answer as [`ws_decide`] on each namespace, computed in one pass:
/// R1's [`visible_namespaces`] per link, intersected, kept to bound catalogs. Local mode: everything (`all`) when
/// every link's role allows `need`.
pub fn ws_visible(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    within: Option<&str>,
    need: Privilege,
    chain: &[Principal2],
) -> Visible {
    ws_visible_with(mode, h, w, workspace, within, need, chain, |_| Vec::new())
}

/// [`ws_visible`] where each non-admin link also sees the namespaces `extra(link)` names (contract 5: the namespaces
/// of its asset grants, at `browse`). The binding and `within` filters apply to them as to every namespace.
#[allow(clippy::too_many_arguments)]
pub(crate) fn ws_visible_with(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    within: Option<&str>,
    need: Privilege,
    chain: &[Principal2],
    extra: impl Fn(&Principal2) -> Vec<String>,
) -> Visible {
    let empty = Visible {
        all: false,
        namespaces: Vec::new(),
    };
    if validate_chain(chain).is_err() {
        return empty;
    }
    if mode == InstallMode::Local {
        let all = chain
            .iter()
            .all(|p| role_ceiling(&p.role).is_some_and(|c| c >= need));
        return Visible {
            all,
            namespaces: Vec::new(),
        };
    }
    match w.get(workspace) {
        Some(ws) if ws.status == WsStatus::Active => {}
        _ => return empty,
    }
    let bound: HashMap<&str, BindingAccess> = w.bound_catalogs(workspace).collect();
    let roots: Vec<&str> = match within {
        Some(id) => vec![id],
        None => bound.keys().copied().collect(),
    };
    let mut keep: Vec<usize> = roots
        .iter()
        .flat_map(|r| h.namespace_positions_under(r))
        .filter(|&ns| {
            h.parent_position(ns)
                .and_then(|c| bound.get(h.id_at(c)))
                .is_some_and(|a| a.cap() >= need)
        })
        .collect();
    keep.sort_unstable();
    keep.dedup();
    for p in chain.iter().filter(|p| !is_org_admin(p)) {
        if !p.is_member(workspace) {
            return empty;
        }
        let v1 = p.as_v1();
        let mut seen: HashSet<String> = roots
            .iter()
            .flat_map(|r| visible_namespaces(mode, h, &v1, r, need).namespaces)
            .collect();
        seen.extend(extra(p));
        keep.retain(|&ns| seen.contains(h.id_at(ns)));
    }
    Visible {
        all: false,
        namespaces: keep.into_iter().map(|ns| h.id_at(ns).to_string()).collect(),
    }
}

/// One workspace a principal may work in.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WsEntry {
    /// The workspace id.
    pub id: String,
    /// Its name.
    pub name: String,
    /// The principal's role in it (`admin` for org admins).
    pub ws_role: WsRole,
}

/// The active workspaces `p` belongs to (direct or through a group) with its strongest role, ordered by name then
/// id; org admins get every active workspace as `admin`. Local mode: `ws_default` ("Default"). A group gets nothing.
pub fn workspaces_of(mode: InstallMode, w: &Workspaces, p: &Principal2) -> Vec<WsEntry> {
    if validate_chain(std::slice::from_ref(p)).is_err() {
        return Vec::new();
    }
    if mode == InstallMode::Local {
        return vec![WsEntry {
            id: WS_DEFAULT.into(),
            name: "Default".into(),
            ws_role: WsRole::Operator,
        }];
    }
    let admin = is_org_admin(p);
    let mut out: Vec<WsEntry> = w
        .by_id
        .values()
        .filter(|ws| ws.status == WsStatus::Active)
        .filter_map(|ws| {
            let role = if admin {
                Some(WsRole::Admin)
            } else {
                p.ws_role(&ws.id)
            };
            role.map(|ws_role| WsEntry {
                id: ws.id.clone(),
                name: ws.name.clone(),
                ws_role,
            })
        })
        .collect();
    out.sort_by(|a, b| (&a.name, &a.id).cmp(&(&b.name, &b.id)));
    out
}

/// Whether `p` manages `workspace`: an org admin (any existing workspace, archived included, so it can be restored)
/// or a member with `ws_role = admin`, direct or through a group, of an active one. Local mode: true.
pub fn ws_admin(mode: InstallMode, w: &Workspaces, workspace: &str, p: &Principal2) -> bool {
    if validate_chain(std::slice::from_ref(p)).is_err() {
        return false;
    }
    if mode == InstallMode::Local {
        return true;
    }
    let Some(ws) = w.get(workspace) else {
        return false;
    };
    is_org_admin(p)
        || (ws.status == WsStatus::Active && p.ws_role(workspace) == Some(WsRole::Admin))
}

/// One workspace a catalog is bound to, as the asset page's "where" block shows it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WhereEntry {
    /// The workspace id.
    pub workspace: String,
    /// Its name.
    pub name: String,
    /// Whether it is in use.
    pub status: WsStatus,
    /// What the binding allows.
    pub access: BindingAccess,
}

/// The bindings of `catalog` that `p`, asking from `request_ws`, may see, ordered by name then id. An org admin (and
/// local mode, one user) sees every binding, archived workspaces included; anyone else sees at most the request's own
/// workspace, when it is active, `p` is a member of it and the catalog is bound there, so a member never learns of a
/// foreign workspace. An invalid principal (a group, say) or an unknown catalog sees nothing.
pub fn catalog_where(
    mode: InstallMode,
    w: &Workspaces,
    catalog: &str,
    request_ws: &str,
    p: &Principal2,
) -> Vec<WhereEntry> {
    if validate_chain(std::slice::from_ref(p)).is_err() {
        return Vec::new();
    }
    let all = mode == InstallMode::Local || is_org_admin(p);
    let mut out: Vec<WhereEntry> = w
        .bound
        .iter()
        .filter(|(ws, _)| {
            all || (ws.as_str() == request_ws
                && p.is_member(ws)
                && w.get(ws).map(|x| x.status) == Some(WsStatus::Active))
        })
        .filter_map(|(ws, cats)| {
            let access = *cats.get(catalog)?;
            let x = w.get(ws)?;
            Some(WhereEntry {
                workspace: x.id.clone(),
                name: x.name.clone(),
                status: x.status,
                access,
            })
        })
        .collect();
    out.sort_by(|a, b| (&a.name, &a.workspace).cmp(&(&b.name, &b.workspace)));
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hierarchy::Node;
    use crate::principal::{GrantV2, Membership, PrincipalKind};

    const GRP: &str = "grp_0123456789abcdef";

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
            n("ns_ap", Some("cat_finance")),
            n("cat_support", Some("org_default")),
            n("ns_tier1", Some("cat_support")),
        ])
        .unwrap()
    }

    fn ws(id: &str, status: WsStatus) -> Workspace {
        Workspace {
            id: id.into(),
            name: id[3..].into(),
            status,
        }
    }

    fn bind(w: &str, c: &str, access: BindingAccess) -> Binding {
        Binding {
            workspace: w.into(),
            catalog: c.into(),
            access,
        }
    }

    fn w(hh: &Hierarchy) -> Workspaces {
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
            hh,
        )
        .unwrap()
    }

    fn who(
        role: &str,
        member: &[(&str, WsRole, bool)],
        grants: &[(&str, Privilege, bool)],
    ) -> Principal2 {
        let via = |g: bool| g.then(|| GRP.to_string());
        Principal2 {
            sub: "u".into(),
            kind: PrincipalKind::User,
            role: role.into(),
            groups: vec![GRP.into()],
            grants: grants
                .iter()
                .map(|(s, p, g)| GrantV2 {
                    scope: (*s).into(),
                    privilege: *p,
                    via: via(*g),
                })
                .collect(),
            memberships: member
                .iter()
                .map(|(ws, r, g)| Membership {
                    workspace: (*ws).into(),
                    ws_role: *r,
                    via: via(*g),
                })
                .collect(),
        }
    }

    fn analyst() -> Principal2 {
        who(
            "operator",
            &[("ws_fin", WsRole::Operator, false)],
            &[
                ("cat_finance", Privilege::Content, false),
                ("cat_legacy", Privilege::Manage, false),
            ],
        )
    }

    fn decide1(p: &Principal2, workspace: &str, scope: &str, need: Privilege) -> WsDecision {
        let hh = h();
        ws_decide(
            InstallMode::Shared,
            &hh,
            &w(&hh),
            workspace,
            scope,
            need,
            std::slice::from_ref(p),
        )
    }

    fn reason(d: &WsDecision) -> (bool, &'static str) {
        (d.allowed, d.reason)
    }

    #[test]
    fn a_member_with_a_grant_in_a_bound_catalog_is_allowed() {
        let d = decide1(&analyst(), "ws_fin", "ns_payroll", Privilege::Read);
        assert_eq!(reason(&d), (true, "grant"));
        assert_eq!(d.chain_failed, None);
        assert_eq!(d.effective.unwrap().privilege, Some(Privilege::Content));
    }

    #[test]
    fn an_unknown_workspace_is_denied() {
        let d = decide1(&analyst(), "ws_gone", "ns_payroll", Privilege::Read);
        assert_eq!(reason(&d), (false, "unknown_workspace"));
        assert_eq!(d.chain_failed, Some(0));
        let admin = who("admin", &[], &[]);
        assert_eq!(
            reason(&decide1(&admin, "ws_gone", "ns_payroll", Privilege::Read)),
            (false, "unknown_workspace")
        );
    }

    #[test]
    fn a_non_member_is_denied_whatever_the_grants() {
        let d = decide1(&analyst(), "ws_sup", "ns_tier1", Privilege::Browse);
        assert_eq!(reason(&d), (false, "not_member"));
        assert_eq!(d.effective, None);
    }

    #[test]
    fn group_membership_and_group_grants_count() {
        let p = who(
            "viewer",
            &[("ws_sup", WsRole::Operator, true)],
            &[("cat_support", Privilege::Read, true)],
        );
        assert_eq!(
            reason(&decide1(&p, "ws_sup", "ns_tier1", Privilege::Read)),
            (true, "grant")
        );
    }

    #[test]
    fn an_archived_workspace_denies_everyone_org_admins_included() {
        let p = who(
            "operator",
            &[("ws_old", WsRole::Admin, false)],
            &[("cat_finance", Privilege::Manage, false)],
        );
        assert_eq!(
            reason(&decide1(&p, "ws_old", "ns_payroll", Privilege::Read)),
            (false, "workspace_archived")
        );
        let admin = who("admin", &[], &[]);
        assert_eq!(
            reason(&decide1(&admin, "ws_old", "ns_payroll", Privilege::Read)),
            (false, "workspace_archived")
        );
    }

    #[test]
    fn a_catalog_not_bound_to_the_workspace_is_denied() {
        let p = who(
            "operator",
            &[("ws_fin", WsRole::Operator, false)],
            &[("org_default", Privilege::Manage, false)],
        );
        for scope in ["ns_tier1", "cat_support", "org_default"] {
            assert_eq!(
                reason(&decide1(&p, "ws_fin", scope, Privilege::Browse)),
                (false, "not_bound"),
                "{scope}"
            );
        }
        assert_eq!(
            reason(&decide1(&p, "ws_fin", "cat_finance", Privilege::Read)),
            (true, "grant")
        );
    }

    #[test]
    fn an_unknown_scope_is_denied() {
        assert_eq!(
            reason(&decide1(&analyst(), "ws_fin", "ns_gone", Privilege::Read)),
            (false, "unknown_scope")
        );
        let admin = who("admin", &[], &[]);
        assert_eq!(
            reason(&decide1(&admin, "ws_fin", "ns_gone", Privilege::Read)),
            (false, "unknown_scope")
        );
    }

    #[test]
    fn a_read_only_binding_caps_at_content() {
        let d = decide1(&analyst(), "ws_fin", "ns_unassigned", Privilege::Manage);
        assert_eq!(reason(&d), (false, "capped"));
        let e = d.effective.unwrap();
        assert_eq!((e.privilege, e.capped), (Some(Privilege::Content), true));
        assert_eq!(
            reason(&decide1(
                &analyst(),
                "ws_fin",
                "ns_unassigned",
                Privilege::Content
            )),
            (true, "grant")
        );
    }

    #[test]
    fn the_role_ceiling_caps_and_says_so() {
        let p = who(
            "viewer",
            &[("ws_fin", WsRole::Operator, false)],
            &[("cat_finance", Privilege::Manage, false)],
        );
        assert_eq!(
            reason(&decide1(&p, "ws_fin", "ns_payroll", Privilege::Content)),
            (false, "capped")
        );
    }

    #[test]
    fn r1_reasons_hold_inside_a_workspace() {
        let p = who(
            "operator",
            &[("ws_fin", WsRole::Operator, false)],
            &[
                ("ns_payroll", Privilege::Browse, false),
                ("ns_ap", Privilege::Read, false),
            ],
        );
        assert_eq!(
            reason(&decide1(&p, "ws_fin", "ns_payroll", Privilege::Read)),
            (false, "browse_only")
        );
        assert_eq!(
            reason(&decide1(&p, "ws_fin", "ns_ap", Privilege::Content)),
            (false, "insufficient")
        );
        assert_eq!(
            reason(&decide1(&p, "ws_fin", "ns_unassigned", Privilege::Browse)),
            (false, "no_grant")
        );
    }

    #[test]
    fn org_admins_are_allowed_in_every_active_workspace() {
        let admin = who("admin", &[], &[]);
        for (ws, scope) in [
            ("ws_fin", "ns_payroll"),
            ("ws_fin", "cat_finance"),
            ("ws_sup", "ns_tier1"),
        ] {
            let d = decide1(&admin, ws, scope, Privilege::Manage);
            assert_eq!(reason(&d), (true, "org_admin"), "{ws} {scope}");
        }
        // the binding still applies: a workspace never reaches an unbound catalog, a read-only one stays read-only
        assert_eq!(
            reason(&decide1(&admin, "ws_sup", "ns_payroll", Privilege::Browse)),
            (false, "not_bound")
        );
        assert_eq!(
            reason(&decide1(
                &admin,
                "ws_fin",
                "ns_unassigned",
                Privilege::Manage
            )),
            (false, "capped")
        );
        assert_eq!(
            reason(&decide1(
                &admin,
                "ws_fin",
                "ns_unassigned",
                Privilege::Content
            )),
            (true, "org_admin")
        );
    }

    #[test]
    fn a_chain_is_allowed_only_if_every_link_is() {
        let hh = h();
        let ww = w(&hh);
        let weak = who("operator", &[("ws_fin", WsRole::Operator, false)], &[]);
        let d = ws_decide(
            InstallMode::Shared,
            &hh,
            &ww,
            "ws_fin",
            "ns_payroll",
            Privilege::Read,
            &[analyst(), weak.clone()],
        );
        assert_eq!(
            (d.allowed, d.reason, d.chain_failed),
            (false, "no_grant", Some(1))
        );
        let d = ws_decide(
            InstallMode::Shared,
            &hh,
            &ww,
            "ws_fin",
            "ns_payroll",
            Privilege::Read,
            &[analyst(), who("admin", &[], &[])],
        );
        assert_eq!(
            (d.allowed, d.reason, d.chain_failed),
            (true, "org_admin", None)
        );
        let mut g = analyst();
        g.kind = PrincipalKind::Group;
        let d = ws_decide(
            InstallMode::Shared,
            &hh,
            &ww,
            "ws_fin",
            "ns_payroll",
            Privilege::Read,
            &[g],
        );
        assert_eq!(
            (d.allowed, d.reason, d.chain_failed),
            (false, "invalid_chain", None)
        );
    }

    #[test]
    fn local_mode_allows_and_lists_the_default_workspace() {
        let hh = Hierarchy::default();
        let ww = Workspaces::default();
        let op = who("operator", &[], &[]);
        let d = ws_decide(
            InstallMode::Local,
            &hh,
            &ww,
            WS_DEFAULT,
            "ns_default",
            Privilege::Content,
            std::slice::from_ref(&op),
        );
        assert_eq!(reason(&d), (true, "local_mode"));
        // the role still applies, as in R1
        let viewer = who("viewer", &[], &[]);
        assert!(
            !ws_decide(
                InstallMode::Local,
                &hh,
                &ww,
                WS_DEFAULT,
                "ns_default",
                Privilege::Content,
                std::slice::from_ref(&viewer),
            )
            .allowed
        );
        assert_eq!(
            workspaces_of(InstallMode::Local, &ww, &op),
            vec![WsEntry {
                id: WS_DEFAULT.into(),
                name: "Default".into(),
                ws_role: WsRole::Operator
            }]
        );
        assert!(ws_admin(InstallMode::Local, &ww, WS_DEFAULT, &op));
        let v = ws_visible(
            InstallMode::Local,
            &hh,
            &ww,
            WS_DEFAULT,
            None,
            Privilege::Read,
            std::slice::from_ref(&op),
        );
        assert_eq!(
            v,
            Visible {
                all: true,
                namespaces: vec![]
            }
        );
    }

    #[test]
    fn workspaces_lists_active_memberships_and_org_admins_see_all() {
        let hh = h();
        let ww = w(&hh);
        let p = who(
            "operator",
            &[
                ("ws_sup", WsRole::Operator, true),
                ("ws_sup", WsRole::Admin, false),
                ("ws_old", WsRole::Operator, false),
                ("ws_fin", WsRole::Operator, false),
            ],
            &[],
        );
        let got: Vec<(String, WsRole)> = workspaces_of(InstallMode::Shared, &ww, &p)
            .into_iter()
            .map(|e| (e.id, e.ws_role))
            .collect();
        assert_eq!(
            got,
            vec![
                ("ws_fin".into(), WsRole::Operator),
                ("ws_sup".into(), WsRole::Admin)
            ]
        );
        let admin = who("admin", &[], &[]);
        let all: Vec<String> = workspaces_of(InstallMode::Shared, &ww, &admin)
            .into_iter()
            .map(|e| e.id)
            .collect();
        assert_eq!(all, vec!["ws_fin", "ws_sup"]);
        let mut g = p.clone();
        g.kind = PrincipalKind::Group;
        assert!(workspaces_of(InstallMode::Shared, &ww, &g).is_empty());
    }

    #[test]
    fn ws_admin_is_an_org_admin_or_a_workspace_admin() {
        let hh = h();
        let ww = w(&hh);
        let p = who(
            "viewer",
            &[
                ("ws_sup", WsRole::Admin, true),
                ("ws_fin", WsRole::Operator, false),
            ],
            &[],
        );
        assert!(ws_admin(InstallMode::Shared, &ww, "ws_sup", &p));
        assert!(!ws_admin(InstallMode::Shared, &ww, "ws_fin", &p));
        assert!(!ws_admin(InstallMode::Shared, &ww, "ws_gone", &p));
        let admin = who("admin", &[], &[]);
        assert!(ws_admin(InstallMode::Shared, &ww, "ws_old", &admin));
        assert!(!ws_admin(InstallMode::Shared, &ww, "ws_gone", &admin));
    }

    #[test]
    fn invalid_workspace_rows_are_refused() {
        let hh = h();
        let one = |id: &str, name: &str| {
            vec![Workspace {
                id: id.into(),
                name: name.into(),
                status: WsStatus::Active,
            }]
        };
        let bad = [
            Workspaces::build(one("team_x", "X"), vec![], &hh),
            Workspaces::build(one("ws_x", " "), vec![], &hh),
            Workspaces::build(one("ws_x", &"a".repeat(MAX_NAME_LEN + 1)), vec![], &hh),
            Workspaces::build([one("ws_x", "X"), one("ws_x", "Y")].concat(), vec![], &hh),
            Workspaces::build(
                one("ws_x", "X"),
                vec![bind("ws_x", "cat_gone", BindingAccess::ReadWrite)],
                &hh,
            ),
            Workspaces::build(
                one("ws_x", "X"),
                vec![bind("ws_x", "ns_payroll", BindingAccess::ReadWrite)],
                &hh,
            ),
            Workspaces::build(
                one("ws_x", "X"),
                vec![bind("ws_y", "cat_finance", BindingAccess::ReadWrite)],
                &hh,
            ),
            Workspaces::build(
                one("ws_x", "X"),
                vec![
                    bind("ws_x", "cat_finance", BindingAccess::ReadWrite),
                    bind("ws_x", "cat_finance", BindingAccess::ReadOnly),
                ],
                &hh,
            ),
        ];
        for (i, b) in bad.into_iter().enumerate() {
            assert_eq!(b.unwrap_err(), "invalid_workspaces", "case {i}");
        }
    }

    #[test]
    fn ws_visible_agrees_with_ws_decide_on_every_namespace() {
        let hh = h();
        let ww = w(&hh);
        let principals = [
            analyst(),
            who(
                "viewer",
                &[
                    ("ws_fin", WsRole::Operator, true),
                    ("ws_sup", WsRole::Operator, true),
                ],
                &[("org_default", Privilege::Read, true)],
            ),
            who("admin", &[], &[]),
            who(
                "operator",
                &[("ws_sup", WsRole::Operator, false)],
                &[
                    ("ns_tier1", Privilege::Manage, false),
                    ("cat_finance", Privilege::Read, false),
                ],
            ),
            who(
                "pusher",
                &[("ws_fin", WsRole::Operator, false)],
                &[("org_default", Privilege::Manage, false)],
            ),
            who(
                "operator",
                &[
                    ("ws_fin", WsRole::Admin, false),
                    ("ws_old", WsRole::Operator, false),
                ],
                &[
                    ("org_default", Privilege::Browse, false),
                    ("ns_ap", Privilege::Manage, true),
                    ("cat_legacy", Privilege::Content, false),
                ],
            ),
        ];
        let mut chains: Vec<Vec<Principal2>> = principals.iter().map(|p| vec![p.clone()]).collect();
        for a in &principals {
            for b in &principals {
                chains.push(vec![a.clone(), b.clone()]);
            }
        }
        let needs = [
            Privilege::Browse,
            Privilege::Read,
            Privilege::Content,
            Privilege::Manage,
        ];
        let mut allowed_somewhere = 0;
        for chain in &chains {
            for need in needs {
                for within in [
                    None,
                    Some("org_default"),
                    Some("cat_finance"),
                    Some("ns_unassigned"),
                ] {
                    for workspace in ["ws_fin", "ws_sup", "ws_old"] {
                        let fast = ws_visible(
                            InstallMode::Shared,
                            &hh,
                            &ww,
                            workspace,
                            within,
                            need,
                            chain,
                        );
                        assert!(!fast.all);
                        let slow: Vec<String> = hh
                            .namespaces_under(within.unwrap_or("org_default"))
                            .into_iter()
                            .filter(|ns| {
                                ws_decide(InstallMode::Shared, &hh, &ww, workspace, ns, need, chain)
                                    .allowed
                            })
                            .map(str::to_string)
                            .collect();
                        allowed_somewhere += slow.len();
                        assert_eq!(
                            fast.namespaces, slow,
                            "{need:?} {within:?} {workspace} {chain:?}"
                        );
                    }
                }
            }
        }
        assert!(
            allowed_somewhere > 100,
            "the property test must exercise allowed namespaces"
        );
    }

    #[test]
    fn catalog_where_shows_admins_every_binding_and_members_only_their_own() {
        let hh = h();
        let ww = w(&hh);
        let ids = |v: Vec<WhereEntry>| -> Vec<(String, BindingAccess)> {
            v.into_iter().map(|e| (e.workspace, e.access)).collect()
        };
        let admin = who("admin", &[], &[]);
        assert_eq!(
            ids(catalog_where(
                InstallMode::Shared,
                &ww,
                "cat_finance",
                "ws_sup",
                &admin
            )),
            vec![
                ("ws_fin".into(), BindingAccess::ReadWrite),
                ("ws_old".into(), BindingAccess::ReadWrite)
            ]
        );
        // a member of ws_fin and ws_sup asking from ws_fin sees ws_fin only, never ws_old (foreign)
        let p = who(
            "operator",
            &[
                ("ws_fin", WsRole::Operator, false),
                ("ws_sup", WsRole::Operator, true),
            ],
            &[],
        );
        assert_eq!(
            ids(catalog_where(
                InstallMode::Shared,
                &ww,
                "cat_finance",
                "ws_fin",
                &p
            )),
            vec![("ws_fin".into(), BindingAccess::ReadWrite)]
        );
        // from ws_sup the catalog is not bound there: nothing, even though ws_fin (also theirs) binds it
        assert!(catalog_where(InstallMode::Shared, &ww, "cat_finance", "ws_sup", &p).is_empty());
        // not a member of the request's workspace, or an archived one: nothing
        let old = who("operator", &[("ws_old", WsRole::Operator, false)], &[]);
        assert!(catalog_where(InstallMode::Shared, &ww, "cat_finance", "ws_old", &old).is_empty());
        assert!(catalog_where(InstallMode::Shared, &ww, "cat_finance", "ws_fin", &old).is_empty());
        assert!(catalog_where(InstallMode::Shared, &ww, "cat_gone", "ws_fin", &admin).is_empty());
        let e = &catalog_where(InstallMode::Shared, &ww, "cat_legacy", "ws_fin", &p)[0];
        assert_eq!(
            (e.name.as_str(), e.status, e.access),
            ("fin", WsStatus::Active, BindingAccess::ReadOnly)
        );
        let mut g = p.clone();
        g.kind = PrincipalKind::Group;
        assert!(catalog_where(InstallMode::Shared, &ww, "cat_finance", "ws_fin", &g).is_empty());
    }
}
