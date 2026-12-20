//! Contract 5 (C3 R3): asset-scoped grants.
//!
//! Spec: docs/superpowers/plans/2026-10-21-c3-r3-asset-grants.md (decisions A1-A6). A grant whose scope is an asset id
//! (`asset_…`) counts for that one asset, never for its namespace:
//!
//! - [`asset_decide`] (A1): a link may do `need` on an asset when it may on the asset's namespace ([`ws_decide`]'s
//!   link) **or** its own and its groups' grants on the asset reach `need`, after every structural check of the
//!   namespace decision (workspace known, membership, workspace active, the namespace's catalog bound) and capped by
//!   the role ceiling and the binding. Org admins answer exactly as on the namespace. Every link must allow.
//! - A2: [`crate::access::decide`], [`ws_decide`] and [`crate::access::effective`] on a namespace, catalog or
//!   organization never look at asset grants (their scope is not a node, so R1's lineage filter drops them).
//! - [`visible_v5`], [`ws_visible_v5`], [`tree_v5`] (A3): at `browse`, a namespace holding an asset the link has a
//!   grant on is visible (names only); the catalog is shown only as the path to it.
//! - [`assets_visible`] (A4): the assets of one namespace a chain may see at `need`.
//! - Tool verdicts at contract 5 (A5) live in [`crate::tools::tool_filter_v5`].
//! - [`Assets`] (A6): the snapshot's `assets` part, validated once.
use crate::access::{
    role_ceiling, tree_with, visible_namespaces, Effective, Principal, Privilege, Source, TreeNode,
    Visible,
};
use crate::hierarchy::Hierarchy;
use crate::mode::InstallMode;
use crate::principal::{validate_chain, Principal2};
use crate::scope::{is_asset_id, Kind};
use crate::workspace::{
    allows, from_privilege, is_org_admin, link, scope_catalog, ws_decide, ws_visible_with,
    Workspaces, WsDecision,
};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// The most assets one snapshot may hold.
pub const MAX_ASSETS: usize = 1_000_000;

/// One asset as the host stores it: its id and the namespace it lives in.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AssetRef {
    /// The asset id (`asset_…`).
    pub id: String,
    /// The namespace it lives in.
    pub namespace: String,
}

/// The assets of a snapshot, validated once against a hierarchy.
#[derive(Debug, Clone, Default)]
pub struct Assets {
    ns_of: HashMap<String, String>,
    by_ns: HashMap<String, Vec<String>>,
}

impl Assets {
    /// Validate the host's rows: at most [`MAX_ASSETS`], each a well-formed unique asset id in a namespace of `h`.
    /// Any problem is `invalid_assets` (the snapshot fails closed).
    pub fn build(list: Vec<AssetRef>, h: &Hierarchy) -> Result<Self, &'static str> {
        const BAD: &str = "invalid_assets";
        if list.len() > MAX_ASSETS {
            return Err(BAD);
        }
        let mut ns_of = HashMap::with_capacity(list.len());
        let mut by_ns: HashMap<String, Vec<String>> = HashMap::new();
        for a in list {
            if !is_asset_id(&a.id)
                || h.kind(&a.namespace) != Some(Kind::Namespace)
                || ns_of.contains_key(&a.id)
            {
                return Err(BAD);
            }
            by_ns
                .entry(a.namespace.clone())
                .or_default()
                .push(a.id.clone());
            ns_of.insert(a.id, a.namespace);
        }
        for ids in by_ns.values_mut() {
            ids.sort_unstable();
        }
        Ok(Assets { ns_of, by_ns })
    }

    /// The namespace the asset lives in; `None` for an asset the snapshot does not know.
    pub fn namespace_of(&self, asset: &str) -> Option<&str> {
        self.ns_of.get(asset).map(String::as_str)
    }

    /// The assets of a namespace, in id order (empty for an unknown namespace).
    pub fn in_namespace(&self, namespace: &str) -> &[String] {
        self.by_ns.get(namespace).map_or(&[], Vec::as_slice)
    }

    /// The number of assets.
    pub fn len(&self) -> usize {
        self.ns_of.len()
    }

    /// Whether there are no assets.
    pub fn is_empty(&self) -> bool {
        self.ns_of.is_empty()
    }

    /// The namespaces of the known assets among `scopes` (grant scopes), each once, in id order.
    fn namespaces_of<'a>(&self, scopes: impl Iterator<Item = &'a str>) -> Vec<String> {
        let mut out: Vec<String> = scopes
            .filter_map(|s| self.namespace_of(s))
            .map(str::to_string)
            .collect();
        out.sort_unstable();
        out.dedup();
        out
    }
}

/// The strongest grant (own or a group's) a link holds on exactly `asset`.
fn asset_grant(p: &Principal2, asset: &str) -> Option<Privilege> {
    p.grants
        .iter()
        .filter(|g| g.scope == asset)
        .map(|g| g.privilege)
        .max()
}

/// One link on an asset in `ns` (A1). The namespace's link decides first; when it denies on privilege alone (every
/// structural check passed) and the link is not an org admin, the link's grant on the asset, capped by the role
/// ceiling and the binding, is used when it is stronger than what the namespace gives. `asset: None` (unknown) is the
/// namespace's answer.
#[allow(clippy::too_many_arguments)]
fn asset_link(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    asset: Option<&str>,
    ns: &str,
    need: Privilege,
    p: &Principal2,
) -> (&'static str, Option<Effective>) {
    let (reason, eff) = link(mode, h, w, workspace, ns, need, p);
    let on_privilege = matches!(
        reason,
        "capped" | "browse_only" | "insufficient" | "no_grant"
    );
    if mode != InstallMode::Shared || !on_privilege || is_org_admin(p) {
        return (reason, eff);
    }
    let (Some(asset), Some(ceiling)) = (asset, role_ceiling(&p.role)) else {
        return (reason, eff);
    };
    let Some(granted) = asset_grant(p, asset) else {
        return (reason, eff);
    };
    let Some(cap) = scope_catalog(h, ns).and_then(|c| w.binding(workspace, c)) else {
        return (reason, eff);
    };
    let privilege = granted.min(ceiling).min(cap.cap());
    let ns_privilege = eff.as_ref().and_then(|e| e.privilege);
    if Some(privilege) <= ns_privilege {
        return (reason, eff);
    }
    let ns_granted = match eff.as_ref().and_then(|e| e.source.as_ref()) {
        Some(Source::Grant { granted, .. }) => Some(*granted),
        _ => None,
    };
    let reason = from_privilege(Some(privilege), need, ns_granted.max(Some(granted)));
    let eff = Effective {
        privilege: Some(privilege),
        source: Some(Source::Grant {
            on: asset.to_string(),
            granted,
        }),
        capped: granted > privilege,
    };
    (reason, Some(eff))
}

/// [`ws_decide`] with [`asset_link`] per link: the chain's decision on `asset` in `ns`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn asset_chain(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    asset: Option<&str>,
    ns: &str,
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
        let (reason, effective) = asset_link(mode, h, w, workspace, asset, ns, need, p);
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

/// Decide whether every link of `chain` may do `need` on `asset` in `workspace` (A1). Same answer shape and reasons
/// as [`ws_decide`]; an allowing asset grant answers `grant` with the asset as the effective source. An asset the
/// snapshot does not know is `unknown_scope` in shared mode (after the workspace checks), whatever the grants.
#[allow(clippy::too_many_arguments)]
pub fn asset_decide(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    workspace: &str,
    asset: &str,
    need: Privilege,
    chain: &[Principal2],
) -> WsDecision {
    match a.namespace_of(asset) {
        Some(ns) => asset_chain(mode, h, w, workspace, Some(asset), ns, need, chain),
        // "" is never a node: the namespace link answers `unknown_scope` after its structural checks
        None => asset_chain(mode, h, w, workspace, None, "", need, chain),
    }
}

/// The assets of one namespace a chain may see.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AssetsVisible {
    /// True in local mode when every link's role allows `need`: no filter applies.
    pub all: bool,
    /// The asset ids, in id order (empty when `all`).
    pub assets: Vec<String>,
}

/// The assets in `namespace` every link of `chain` may do `need` on in `workspace` (A4): all of them when the
/// namespace allows `need` ([`ws_decide`]), else those [`asset_decide`] allows (only an asset grant can). Same answer
/// as [`asset_decide`] on each asset of the namespace. Local mode: `all` when every link's role allows `need`.
#[allow(clippy::too_many_arguments)]
pub fn assets_visible(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    workspace: &str,
    namespace: &str,
    need: Privilege,
    chain: &[Principal2],
) -> AssetsVisible {
    let empty = AssetsVisible {
        all: false,
        assets: Vec::new(),
    };
    if validate_chain(chain).is_err() {
        return empty;
    }
    if mode == InstallMode::Local {
        let all = chain
            .iter()
            .all(|p| role_ceiling(&p.role).is_some_and(|c| c >= need));
        return AssetsVisible {
            all,
            assets: Vec::new(),
        };
    }
    if h.kind(namespace) != Some(Kind::Namespace) {
        return empty;
    }
    let d = ws_decide(mode, h, w, workspace, namespace, need, chain);
    if d.allowed {
        return AssetsVisible {
            all: false,
            assets: a.in_namespace(namespace).to_vec(),
        };
    }
    // The link the namespace failed on must hold a grant on any asset that passes: only those are candidates.
    let Some(failed) = d.chain_failed.and_then(|i| chain.get(i)) else {
        return empty;
    };
    let mut candidates: Vec<&str> = failed
        .grants
        .iter()
        .map(|g| g.scope.as_str())
        .filter(|s| a.namespace_of(s) == Some(namespace))
        .collect();
    candidates.sort_unstable();
    candidates.dedup();
    let assets = candidates
        .into_iter()
        .filter(|id| asset_chain(mode, h, w, workspace, Some(id), namespace, need, chain).allowed)
        .map(str::to_string)
        .collect();
    AssetsVisible { all: false, assets }
}

/// The namespaces a principal's asset grants make browsable (A3): shared mode, `need = browse`, a role with a
/// ceiling; else none.
fn browsable(
    mode: InstallMode,
    a: &Assets,
    role: &str,
    scopes: Vec<&str>,
    need: Privilege,
) -> Vec<String> {
    if mode != InstallMode::Shared || need != Privilege::Browse || role_ceiling(role).is_none() {
        return Vec::new();
    }
    a.namespaces_of(scopes.into_iter())
}

/// [`visible_namespaces`] at contract 5 (A3): at `browse`, also the namespaces at or below `within` holding an asset
/// the principal has a grant on. Any other `need`, and local mode, answer as [`visible_namespaces`].
pub fn visible_v5(
    mode: InstallMode,
    h: &Hierarchy,
    a: &Assets,
    who: &Principal,
    within: &str,
    need: Privilege,
) -> Visible {
    let mut v = visible_namespaces(mode, h, who, within, need);
    let scopes = who.grants.iter().map(|g| g.scope.as_str()).collect();
    let extra = browsable(mode, a, &who.role, scopes, need);
    if extra.is_empty() {
        return v;
    }
    let under = h.namespaces_under(within);
    v.namespaces
        .extend(extra.into_iter().filter(|ns| under.contains(&ns.as_str())));
    v.namespaces.sort_unstable();
    v.namespaces.dedup();
    v
}

/// [`crate::workspace::ws_visible`] at contract 5 (A3): at `browse`, each non-admin link also sees the namespaces
/// holding an asset it has a grant on; the chain intersection, the binding and `within` apply as before.
#[allow(clippy::too_many_arguments)]
pub fn ws_visible_v5(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    workspace: &str,
    within: Option<&str>,
    need: Privilege,
    chain: &[Principal2],
) -> Visible {
    ws_visible_with(mode, h, w, workspace, within, need, chain, |p| {
        let scopes = p.grants.iter().map(|g| g.scope.as_str()).collect();
        browsable(mode, a, &p.role, scopes, need)
    })
}

/// [`crate::access::tree`] at contract 5 (A3): also the namespaces holding an asset the principal has a grant on,
/// at `browse` when nothing stronger applies, with the path to them (privilege `None`).
pub fn tree_v5(mode: InstallMode, h: &Hierarchy, a: &Assets, who: &Principal) -> Vec<TreeNode> {
    let scopes = who.grants.iter().map(|g| g.scope.as_str()).collect();
    let extra = browsable(mode, a, &who.role, scopes, Privilege::Browse);
    let extra: Vec<&str> = extra.iter().map(String::as_str).collect();
    tree_with(mode, h, who, &extra)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hierarchy::Node;
    use crate::workspace::{ws_visible, Binding, BindingAccess, Workspace, WsStatus};
    use serde_json::json;

    fn h() -> Hierarchy {
        let n = |id: &str, p: Option<&str>| Node {
            id: id.into(),
            parent: p.map(Into::into),
            name: id.into(),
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

    fn w(h: &Hierarchy) -> Workspaces {
        let ws = |id: &str, status| Workspace {
            id: id.into(),
            name: id.into(),
            status,
        };
        let b = |c: &str, access| Binding {
            workspace: "ws_fin".into(),
            catalog: c.into(),
            access,
        };
        Workspaces::build(
            vec![
                ws("ws_fin", WsStatus::Active),
                ws("ws_old", WsStatus::Archived),
            ],
            vec![
                b("cat_fin", BindingAccess::ReadWrite),
                b("cat_sup", BindingAccess::ReadOnly),
            ],
            h,
        )
        .unwrap()
    }

    fn assets(h: &Hierarchy) -> Assets {
        let a = |id: &str, ns: &str| AssetRef {
            id: id.into(),
            namespace: ns.into(),
        };
        Assets::build(
            vec![
                a("asset_p1", "ns_payroll"),
                a("asset_p2", "ns_payroll"),
                a("asset_ap1", "ns_ap"),
                a("asset_t1", "ns_tier1"),
            ],
            h,
        )
        .unwrap()
    }

    fn who(role: &str, grants: &[(&str, &str)], ws: &[&str]) -> Principal2 {
        serde_json::from_value(json!({
            "sub": "u", "role": role,
            "grants": grants.iter().map(|(s, p)| json!({"scope": s, "privilege": p})).collect::<Vec<_>>(),
            "memberships": ws.iter().map(|w| json!({"workspace": w})).collect::<Vec<_>>(),
        }))
        .unwrap()
    }

    const NEEDS: [Privilege; 4] = [
        Privilege::Browse,
        Privilege::Read,
        Privilege::Content,
        Privilege::Manage,
    ];

    fn chains() -> Vec<Vec<Principal2>> {
        let fin = ["ws_fin"];
        vec![
            vec![who("operator", &[("asset_p1", "read")], &fin)],
            vec![who(
                "viewer",
                &[("asset_p1", "manage"), ("ns_ap", "browse")],
                &fin,
            )],
            vec![who(
                "operator",
                &[("cat_fin", "read"), ("asset_p2", "content")],
                &fin,
            )],
            vec![who("operator", &[("asset_t1", "manage")], &fin)],
            vec![who("operator", &[("asset_p1", "read")], &["ws_old"])],
            vec![
                who("operator", &[("asset_p1", "read")], &fin),
                who("operator", &[("asset_p2", "read")], &fin),
            ],
            vec![
                who("operator", &[("asset_p1", "content")], &fin),
                who("viewer", &[("cat_fin", "read")], &fin),
            ],
            vec![who("admin", &[], &[])],
            vec![who("pusher", &[("asset_p1", "manage")], &fin)],
        ]
    }

    #[test]
    fn assets_visible_agrees_with_asset_decide_on_every_asset() {
        let (h, a) = (h(), assets(&h()));
        let w = w(&h);
        for chain in chains() {
            for need in NEEDS {
                for ns in ["ns_payroll", "ns_ap", "ns_tier1", "ns_gone", "cat_fin"] {
                    for ws in ["ws_fin", "ws_old", "ws_none"] {
                        let fast =
                            assets_visible(InstallMode::Shared, &h, &w, &a, ws, ns, need, &chain);
                        let slow: Vec<String> = a
                            .in_namespace(ns)
                            .iter()
                            .filter(|id| {
                                asset_decide(InstallMode::Shared, &h, &w, &a, ws, id, need, &chain)
                                    .allowed
                            })
                            .cloned()
                            .collect();
                        assert_eq!(fast.assets, slow, "{chain:?} {need:?} {ns} {ws}");
                    }
                }
            }
        }
    }

    #[test]
    fn an_asset_decision_is_never_weaker_than_its_namespace_and_never_reaches_a_sibling() {
        let (h, a) = (h(), assets(&h()));
        let w = w(&h);
        for chain in chains() {
            for need in NEEDS {
                for asset in ["asset_p1", "asset_p2", "asset_ap1", "asset_t1"] {
                    let ns = a.namespace_of(asset).unwrap();
                    let d = asset_decide(
                        InstallMode::Shared,
                        &h,
                        &w,
                        &a,
                        "ws_fin",
                        asset,
                        need,
                        &chain,
                    );
                    let n = ws_decide(InstallMode::Shared, &h, &w, "ws_fin", ns, need, &chain);
                    assert!(d.allowed >= n.allowed, "{chain:?} {need:?} {asset}");
                    if d.allowed && !n.allowed {
                        // every link either reads the namespace itself or holds a grant on this very asset
                        assert!(chain.iter().all(|p| {
                            let alone = std::slice::from_ref(p);
                            ws_decide(InstallMode::Shared, &h, &w, "ws_fin", ns, need, alone)
                                .allowed
                                || asset_grant(p, asset).is_some()
                        }));
                    }
                }
            }
        }
    }

    #[test]
    fn v5_visibility_adds_only_browse_on_granted_assets_namespaces() {
        let (h, a) = (h(), assets(&h()));
        let w = w(&h);
        for chain in chains() {
            for need in NEEDS {
                let old = ws_visible(InstallMode::Shared, &h, &w, "ws_fin", None, need, &chain);
                let new = ws_visible_v5(
                    InstallMode::Shared,
                    &h,
                    &w,
                    &a,
                    "ws_fin",
                    None,
                    need,
                    &chain,
                );
                if need != Privilege::Browse {
                    assert_eq!(old, new);
                }
                for ns in new
                    .namespaces
                    .iter()
                    .filter(|n| !old.namespaces.contains(n))
                {
                    // every link either sees the namespace itself or holds a grant on one of its assets
                    assert!(chain.iter().all(|p| {
                        let alone = std::slice::from_ref(p);
                        ws_visible(InstallMode::Shared, &h, &w, "ws_fin", None, need, alone)
                            .namespaces
                            .contains(ns)
                            || p.grants
                                .iter()
                                .any(|g| a.namespace_of(&g.scope) == Some(ns.as_str()))
                    }));
                }
            }
        }
        let p = who("operator", &[("asset_p1", "read")], &["ws_fin"]);
        let v = visible_v5(
            InstallMode::Shared,
            &h,
            &a,
            &p.as_v1(),
            "org_default",
            Privilege::Browse,
        );
        assert_eq!(v.namespaces, vec!["ns_payroll"]);
        let t = tree_v5(InstallMode::Shared, &h, &a, &p.as_v1());
        let ids: Vec<(&str, Option<Privilege>)> =
            t.iter().map(|n| (n.id.as_str(), n.privilege)).collect();
        assert_eq!(
            ids,
            vec![
                ("org_default", None),
                ("cat_fin", None),
                ("ns_payroll", Some(Privilege::Browse))
            ]
        );
        assert!(crate::access::tree(InstallMode::Shared, &h, &p.as_v1()).is_empty());
    }

    #[test]
    fn the_assets_part_is_validated() {
        let h = h();
        let a = |id: &str, ns: &str| AssetRef {
            id: id.into(),
            namespace: ns.into(),
        };
        assert!(Assets::build(vec![], &h).unwrap().is_empty());
        for bad in [
            vec![a("asset_x", "ns_gone")],
            vec![a("asset_x", "cat_fin")],
            vec![a("asset_X", "ns_ap")],
            vec![a("ns_ap", "ns_ap")],
            vec![a("asset_x", "ns_ap"), a("asset_x", "ns_payroll")],
        ] {
            assert_eq!(Assets::build(bad, &h).unwrap_err(), "invalid_assets");
        }
        let many = (0..=MAX_ASSETS)
            .map(|i| a(&format!("asset_{i}"), "ns_ap"))
            .collect();
        assert_eq!(Assets::build(many, &h).unwrap_err(), "invalid_assets");
    }
}
