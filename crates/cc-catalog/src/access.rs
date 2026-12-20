//! Grants, effective privileges and decisions.
//!
//! - A grant on a node applies to the node and everything below it (inheritance runs downward only).
//! - The effective privilege is the strongest applicable grant, capped by the role's ceiling: a grant never gives
//!   more than the dashboard role allows (`viewer` reads, `operator` also sees content, `admin` manages).
//! - `browse` is discovery: the node is listed, nothing in it can be read (discovery is not invocation).
//! - In shared mode the `admin` role manages the whole organization; every other principal is denied by default.
//! - In local mode every check allows (one person, one implicit namespace); the role still applies in the host.
use crate::hierarchy::Hierarchy;
use crate::mode::InstallMode;
use crate::scope::Kind;
use serde::{Deserialize, Serialize};

/// What a principal may do in a scope, weakest first (the derived `Ord` is the strength order).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Privilege {
    /// See that the node exists and its name.
    Browse,
    /// Read metrics, runs and counts in the node.
    Read,
    /// Also read stored content (prompts, responses, transcripts) in the node.
    Content,
    /// Also change the node: its namespaces, grants, budgets, assignments.
    Manage,
}

/// One grant: a privilege on a node and everything below it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Grant {
    /// The node id the grant is on.
    pub scope: String,
    /// The privilege granted.
    pub privilege: Privilege,
}

/// The signed-in principal, as the host verified it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Principal {
    /// Who (the dashboard user name).
    pub sub: String,
    /// The dashboard role (`admin`, `operator`, `viewer`); anything else has no ceiling and gets nothing.
    pub role: String,
    /// The principal's grants.
    #[serde(default)]
    pub grants: Vec<Grant>,
}

/// The strongest privilege a role can ever hold in a scope.
pub fn role_ceiling(role: &str) -> Option<Privilege> {
    match role {
        "admin" => Some(Privilege::Manage),
        "operator" => Some(Privilege::Content),
        "viewer" => Some(Privilege::Read),
        _ => None,
    }
}

/// Where an effective privilege came from.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "kind")]
pub enum Source {
    /// Local mode: one person, every scope.
    LocalMode,
    /// The `admin` role in shared mode: the whole organization.
    RoleAdmin,
    /// The role's ceiling alone (a decision on the dashboard surface, not on a node).
    RoleCeiling,
    /// A grant on this node or an ancestor.
    Grant {
        /// The node the deciding grant is on.
        on: String,
        /// The privilege it grants, before the role ceiling.
        granted: Privilege,
    },
}

/// A principal's effective privilege on one node.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Effective {
    /// The privilege, `None` when nothing applies.
    pub privilege: Option<Privilege>,
    /// Where it came from.
    pub source: Option<Source>,
    /// True when a grant was stronger than the role allows and was capped.
    pub capped: bool,
}

/// The effective privilege of `who` on node `id` (the stage 1-2 core lives in [`crate::decide`]).
pub fn effective(mode: InstallMode, h: &Hierarchy, who: &Principal, id: &str) -> Effective {
    crate::decide::effective_at(mode, &who.role, &who.grants, &h.lineage(id))
}

/// The answer to "may `who` do `need` on this node?".
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Decision {
    /// Allowed or not.
    pub allowed: bool,
    /// `local_mode`, `role_admin`, `grant` when allowed; `unknown_scope`, `browse_only`, `insufficient`,
    /// `no_grant` when denied.
    pub reason: &'static str,
    /// The effective privilege the decision was made from.
    pub effective: Effective,
}

/// Decide whether `who` may do `need` on node `id`. Shared mode denies an unknown node and anything without an
/// applicable grant; `browse` never allows more than browsing. A thin wrapper over the same core as the
/// four-argument [`crate::decide::decide`] (empty attribute bags); `tests/access_golden.json` pins the answers.
pub fn decide(
    mode: InstallMode,
    h: &Hierarchy,
    who: &Principal,
    id: &str,
    need: Privilege,
) -> Decision {
    let v = crate::decide::scoped_verdict(mode, &who.role, &who.grants, &h.lineage(id), need);
    Decision {
        allowed: v.allowed,
        reason: v.reason,
        effective: v.effective,
    }
}

/// The namespaces a principal may read (`need`) within a node.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Visible {
    /// True in local mode: no filter applies.
    pub all: bool,
    /// The namespace ids, in id order (empty when `all`).
    pub namespaces: Vec<String>,
}

/// The namespaces at or below `within` where `who` holds at least `need`. Local mode: everything (`all`). Same
/// answer as calling [`decide`] on each namespace, computed in one pass over the namespaces.
pub fn visible_namespaces(
    mode: InstallMode,
    h: &Hierarchy,
    who: &Principal,
    within: &str,
    need: Privilege,
) -> Visible {
    let Some(ceiling) = role_ceiling(&who.role) else {
        return Visible {
            all: false,
            namespaces: Vec::new(),
        };
    };
    if mode == InstallMode::Local {
        return Visible {
            all: ceiling >= need,
            namespaces: Vec::new(),
        };
    }
    if ceiling < need {
        return Visible {
            all: false,
            namespaces: Vec::new(),
        };
    }
    let admin = who.role == "admin";
    let mut root = vec![false; h.len()];
    for g in who.grants.iter().filter(|g| g.privilege >= need) {
        if let Some(p) = h.position(&g.scope) {
            root[p] = true;
        }
    }
    let namespaces = h
        .namespace_positions_under(within)
        .into_iter()
        .filter(|&ns| {
            let cat = h.parent_position(ns);
            admin
                || root[ns]
                || cat.is_some_and(|c| root[c] || h.parent_position(c).is_some_and(|o| root[o]))
        })
        .map(|ns| h.id_at(ns).to_string())
        .collect();
    Visible {
        all: false,
        namespaces,
    }
}

/// One node of the explorer tree a principal may see.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TreeNode {
    /// The node id.
    pub id: String,
    /// Its kind.
    pub kind: Kind,
    /// Its name.
    pub name: String,
    /// Its parent id.
    pub parent: Option<String>,
    /// The principal's effective privilege on it (`None` for a node shown only as the path to a granted one).
    pub privilege: Option<Privilege>,
}

/// The nodes `who` may browse, plus the ancestors that lead to them (with `privilege: None`), ordered by kind,
/// then name, then id. Local mode: every node.
pub fn tree(mode: InstallMode, h: &Hierarchy, who: &Principal) -> Vec<TreeNode> {
    tree_with(mode, h, who, &[])
}

/// [`tree`] where the namespaces `browse` names (contract 5: those holding an asset the principal has a grant on)
/// are also shown, at `browse` when nothing stronger applies, with the path to them. Unknown ids are ignored.
pub(crate) fn tree_with(
    mode: InstallMode,
    h: &Hierarchy,
    who: &Principal,
    browse: &[&str],
) -> Vec<TreeNode> {
    let browse: std::collections::HashSet<&str> = browse.iter().copied().collect();
    let mut keep: std::collections::BTreeMap<&str, Option<Privilege>> =
        std::collections::BTreeMap::new();
    for id in h.ids() {
        let mut p = effective(mode, h, who, id).privilege;
        if p.is_none() && browse.contains(&id) {
            p = Some(Privilege::Browse);
        }
        if p.is_some() {
            keep.insert(id, p);
            for anc in h.lineage(id).into_iter().skip(1) {
                keep.entry(anc).or_insert(None);
            }
        }
    }
    let mut out: Vec<TreeNode> = keep
        .into_iter()
        .map(|(id, privilege)| TreeNode {
            id: id.to_string(),
            kind: h.kind(id).unwrap_or(Kind::Namespace),
            name: h.name(id).unwrap_or("").to_string(),
            parent: h.parent(id).map(str::to_string),
            privilege,
        })
        .collect();
    out.sort_by(|a, b| (a.kind, &a.name, &a.id).cmp(&(b.kind, &b.name, &b.id)));
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hierarchy::Node;

    fn h() -> Hierarchy {
        let n = |id: &str, p: Option<&str>| Node {
            id: id.into(),
            parent: p.map(Into::into),
            name: id[id.find('_').unwrap() + 1..].into(),
        };
        Hierarchy::build(vec![
            n("org_default", None),
            n("cat_fin", Some("org_default")),
            n("ns_payroll", Some("cat_fin")),
            n("ns_ap", Some("cat_fin")),
            n("cat_sup", Some("org_default")),
            n("ns_tier1", Some("cat_sup")),
        ])
        .unwrap()
    }

    fn who(role: &str, grants: &[(&str, Privilege)]) -> Principal {
        Principal {
            sub: "u".into(),
            role: role.into(),
            grants: grants
                .iter()
                .map(|(s, p)| Grant {
                    scope: (*s).into(),
                    privilege: *p,
                })
                .collect(),
        }
    }

    #[test]
    fn a_catalog_grant_is_inherited_by_its_namespaces_only() {
        let alice = who("operator", &[("cat_fin", Privilege::Read)]);
        assert!(
            decide(
                InstallMode::Shared,
                &h(),
                &alice,
                "ns_payroll",
                Privilege::Read
            )
            .allowed
        );
        let other = decide(
            InstallMode::Shared,
            &h(),
            &alice,
            "ns_tier1",
            Privilege::Read,
        );
        assert_eq!((other.allowed, other.reason), (false, "no_grant"));
        let up = decide(
            InstallMode::Shared,
            &h(),
            &alice,
            "org_default",
            Privilege::Read,
        );
        assert!(!up.allowed, "inheritance never runs upward");
    }

    #[test]
    fn browse_is_discovery_not_reading() {
        let bob = who("operator", &[("ns_ap", Privilege::Browse)]);
        let d = decide(InstallMode::Shared, &h(), &bob, "ns_ap", Privilege::Read);
        assert_eq!((d.allowed, d.reason), (false, "browse_only"));
        assert!(decide(InstallMode::Shared, &h(), &bob, "ns_ap", Privilege::Browse).allowed);
    }

    #[test]
    fn a_grant_never_exceeds_the_role() {
        let viewer = who("viewer", &[("cat_fin", Privilege::Manage)]);
        let e = effective(InstallMode::Shared, &h(), &viewer, "ns_ap");
        assert_eq!((e.privilege, e.capped), (Some(Privilege::Read), true));
        let d = decide(
            InstallMode::Shared,
            &h(),
            &viewer,
            "ns_ap",
            Privilege::Content,
        );
        assert_eq!((d.allowed, d.reason), (false, "insufficient"));
        let nobody = who("pusher", &[("org_default", Privilege::Manage)]);
        assert_eq!(
            effective(InstallMode::Shared, &h(), &nobody, "ns_ap").privilege,
            None
        );
    }

    #[test]
    fn the_strongest_applicable_grant_wins() {
        let carol = who(
            "operator",
            &[
                ("org_default", Privilege::Browse),
                ("cat_fin", Privilege::Content),
            ],
        );
        let e = effective(InstallMode::Shared, &h(), &carol, "ns_payroll");
        assert_eq!(e.privilege, Some(Privilege::Content));
        assert_eq!(
            e.source,
            Some(Source::Grant {
                on: "cat_fin".into(),
                granted: Privilege::Content
            })
        );
        assert_eq!(
            effective(InstallMode::Shared, &h(), &carol, "ns_tier1").privilege,
            Some(Privilege::Browse)
        );
    }

    #[test]
    fn admins_manage_everything_and_unknown_scopes_are_denied_in_shared_mode() {
        let admin = who("admin", &[]);
        assert_eq!(
            decide(
                InstallMode::Shared,
                &h(),
                &admin,
                "ns_tier1",
                Privilege::Manage
            )
            .reason,
            "role_admin"
        );
        let d = decide(
            InstallMode::Shared,
            &h(),
            &admin,
            "ns_gone",
            Privilege::Read,
        );
        assert_eq!((d.allowed, d.reason), (false, "unknown_scope"));
    }

    #[test]
    fn local_mode_allows_up_to_the_role_and_filters_nothing() {
        let viewer = who("viewer", &[]);
        assert_eq!(
            decide(
                InstallMode::Local,
                &Hierarchy::default(),
                &viewer,
                "ns_default",
                Privilege::Read
            )
            .reason,
            "local_mode"
        );
        assert!(
            !decide(
                InstallMode::Local,
                &Hierarchy::default(),
                &viewer,
                "ns_default",
                Privilege::Content
            )
            .allowed
        );
        let v = visible_namespaces(
            InstallMode::Local,
            &Hierarchy::default(),
            &viewer,
            "org_default",
            Privilege::Read,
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
    fn visible_namespaces_are_the_readable_ones_within_the_selection() {
        let alice = who(
            "operator",
            &[
                ("cat_fin", Privilege::Read),
                ("ns_tier1", Privilege::Browse),
            ],
        );
        let v = visible_namespaces(
            InstallMode::Shared,
            &h(),
            &alice,
            "org_default",
            Privilege::Read,
        );
        assert_eq!(v.namespaces, vec!["ns_ap", "ns_payroll"]);
        let none = visible_namespaces(
            InstallMode::Shared,
            &h(),
            &alice,
            "cat_sup",
            Privilege::Read,
        );
        assert!(none.namespaces.is_empty() && !none.all);
    }

    #[test]
    fn visible_namespaces_agree_with_decide_on_every_namespace() {
        let cases = [
            who(
                "operator",
                &[
                    ("cat_fin", Privilege::Read),
                    ("ns_tier1", Privilege::Browse),
                ],
            ),
            who("viewer", &[("org_default", Privilege::Content)]),
            who(
                "operator",
                &[("ns_ap", Privilege::Content), ("cat_sup", Privilege::Read)],
            ),
            who("admin", &[]),
            who("pusher", &[("org_default", Privilege::Manage)]),
        ];
        let hh = h();
        for p in &cases {
            for need in [
                Privilege::Browse,
                Privilege::Read,
                Privilege::Content,
                Privilege::Manage,
            ] {
                for within in ["org_default", "cat_fin", "cat_sup", "ns_ap", "ns_gone"] {
                    let fast =
                        visible_namespaces(InstallMode::Shared, &hh, p, within, need).namespaces;
                    let slow: Vec<String> = hh
                        .namespaces_under(within)
                        .into_iter()
                        .filter(|ns| decide(InstallMode::Shared, &hh, p, ns, need).allowed)
                        .map(str::to_string)
                        .collect();
                    assert_eq!(fast, slow, "{p:?} {need:?} {within}");
                }
            }
        }
    }

    #[test]
    fn the_tree_shows_granted_nodes_and_only_the_path_to_them() {
        let dave = who("viewer", &[("ns_tier1", Privilege::Read)]);
        let t = tree(InstallMode::Shared, &h(), &dave);
        let ids: Vec<(&str, Option<Privilege>)> =
            t.iter().map(|n| (n.id.as_str(), n.privilege)).collect();
        assert_eq!(
            ids,
            vec![
                ("org_default", None),
                ("cat_sup", None),
                ("ns_tier1", Some(Privilege::Read))
            ]
        );
    }
}
