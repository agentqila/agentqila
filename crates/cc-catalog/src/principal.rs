//! Principals of contract 2: their kind, groups, grants and workspace memberships, and the delegation chain.
//!
//! - The host reads a principal's groups, grants (its own and its groups') and workspace memberships (direct and
//!   through groups) and passes them flattened; `via` names the group a fact came from, so an answer can say why.
//! - A chain is the principals a request acts for, origin first and actor last, 1 to [`MAX_CHAIN`] links. A request
//!   is allowed only if every link is. Groups never act: a chain link of kind `group` makes the chain invalid.
use crate::access::{Grant, Principal, Privilege};
use serde::{Deserialize, Serialize};

/// What kind of principal acts.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrincipalKind {
    /// A person (a dashboard user). The default.
    #[default]
    User,
    /// A group of principals; it holds grants and memberships but never acts.
    Group,
    /// A non-human principal owned by the organization (reserved).
    ServicePrincipal,
    /// An agent asset acting as itself (contract 7: its id is the asset id).
    Agent,
}

/// A grant as contract 2 carries it: R1's grant plus the group it came from.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GrantV2 {
    /// The node id the grant is on.
    pub scope: String,
    /// The privilege granted.
    pub privilege: Privilege,
    /// The group the grant is held through; `None` for the principal's own grant.
    #[serde(default)]
    pub via: Option<String>,
}

/// A principal's role inside one workspace.
#[derive(
    Debug, Clone, Copy, Default, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize,
)]
#[serde(rename_all = "snake_case")]
pub enum WsRole {
    /// Reads in the workspace.
    Viewer,
    /// Works in the workspace. The default. The stored value `user` of earlier versions reads as this role.
    #[default]
    #[serde(alias = "user")]
    Operator,
    /// Also manages the workspace's members, bindings and tokens.
    Admin,
}

impl WsRole {
    /// The wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            WsRole::Viewer => "viewer",
            WsRole::Operator => "operator",
            WsRole::Admin => "admin",
        }
    }

    /// Parses a wire name; the legacy `user` is `operator`.
    pub fn parse(s: &str) -> Option<WsRole> {
        match s {
            "viewer" => Some(WsRole::Viewer),
            "operator" | "user" => Some(WsRole::Operator),
            "admin" => Some(WsRole::Admin),
            _ => None,
        }
    }
}

/// Membership of one workspace, direct or through a group.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Membership {
    /// The workspace id.
    pub workspace: String,
    /// The role it gives.
    #[serde(default)]
    pub ws_role: WsRole,
    /// The group the membership is held through; `None` for a direct membership.
    #[serde(default)]
    pub via: Option<String>,
}

/// A principal of contract 2, as the host verified it and read its facts.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Principal2 {
    /// The principal id (a username, `grp_…`, `sp_…` or `asset_…`).
    pub sub: String,
    /// What kind of principal it is.
    #[serde(default)]
    pub kind: PrincipalKind,
    /// The dashboard role (`admin`, `operator`, `viewer`); anything else has no ceiling and gets nothing.
    pub role: String,
    /// The groups it belongs to.
    #[serde(default)]
    pub groups: Vec<String>,
    /// Its grants, own and its groups'.
    #[serde(default)]
    pub grants: Vec<GrantV2>,
    /// Its workspace memberships, direct and through groups.
    #[serde(default)]
    pub memberships: Vec<Membership>,
}

/// The longest delegation chain.
pub const MAX_CHAIN: usize = 8;

/// Whether `chain` may act: 1 to [`MAX_CHAIN`] links, none of them a group. The error is `invalid_chain`.
pub fn validate_chain(chain: &[Principal2]) -> Result<(), &'static str> {
    let ok = (1..=MAX_CHAIN).contains(&chain.len())
        && chain.iter().all(|p| p.kind != PrincipalKind::Group);
    if ok {
        Ok(())
    } else {
        Err("invalid_chain")
    }
}

/// The number of links of kind `agent` in `chain` (contract 7: a chain's delegation depth before the target).
pub fn agent_links(chain: &[Principal2]) -> usize {
    chain
        .iter()
        .filter(|p| p.kind == PrincipalKind::Agent)
        .count()
}

impl Principal2 {
    /// R1's principal: the same subject and role with every grant (own and group, `via` dropped), for R1's
    /// [`crate::access::effective`] and friends.
    pub fn as_v1(&self) -> Principal {
        Principal {
            sub: self.sub.clone(),
            role: self.role.clone(),
            grants: self
                .grants
                .iter()
                .map(|g| Grant {
                    scope: g.scope.clone(),
                    privilege: g.privilege,
                })
                .collect(),
        }
    }

    /// Whether any of its memberships is of `workspace`.
    pub fn is_member(&self, workspace: &str) -> bool {
        self.memberships.iter().any(|m| m.workspace == workspace)
    }

    /// Its strongest role in `workspace` (direct or through a group); `None` when not a member.
    pub fn ws_role(&self, workspace: &str) -> Option<WsRole> {
        self.memberships
            .iter()
            .filter(|m| m.workspace == workspace)
            .map(|m| m.ws_role)
            .max()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn user(sub: &str) -> Principal2 {
        Principal2 {
            sub: sub.into(),
            kind: PrincipalKind::User,
            role: "operator".into(),
            groups: vec![],
            grants: vec![],
            memberships: vec![],
        }
    }

    #[test]
    fn a_group_link_is_an_invalid_chain() {
        let mut g = user("grp_0123456789abcdef");
        g.kind = PrincipalKind::Group;
        assert_eq!(
            validate_chain(&[user("a"), g.clone()]),
            Err("invalid_chain")
        );
        assert_eq!(validate_chain(&[g]), Err("invalid_chain"));
        assert_eq!(validate_chain(&[]), Err("invalid_chain"));
        assert_eq!(validate_chain(&[user("a"), user("b")]), Ok(()));
    }

    #[test]
    fn agent_links_counts_only_agents() {
        let mut a = user("asset_a");
        a.kind = PrincipalKind::Agent;
        let mut sp = user("sp_x");
        sp.kind = PrincipalKind::ServicePrincipal;
        assert_eq!(agent_links(&[]), 0);
        assert_eq!(agent_links(&[user("u"), a.clone(), sp, a]), 2);
    }

    #[test]
    fn a_chain_of_nine_is_invalid() {
        let eight = vec![user("a"); MAX_CHAIN];
        assert_eq!(validate_chain(&eight), Ok(()));
        let nine = vec![user("a"); MAX_CHAIN + 1];
        assert_eq!(validate_chain(&nine), Err("invalid_chain"));
    }

    #[test]
    fn as_v1_keeps_every_grant() {
        let mut p = user("alice");
        p.grants = vec![
            GrantV2 {
                scope: "cat_fin".into(),
                privilege: Privilege::Read,
                via: None,
            },
            GrantV2 {
                scope: "ns_tier1".into(),
                privilege: Privilege::Content,
                via: Some("grp_0123456789abcdef".into()),
            },
        ];
        let v1 = p.as_v1();
        assert_eq!((v1.sub.as_str(), v1.role.as_str()), ("alice", "operator"));
        assert_eq!(
            v1.grants,
            vec![
                Grant {
                    scope: "cat_fin".into(),
                    privilege: Privilege::Read
                },
                Grant {
                    scope: "ns_tier1".into(),
                    privilege: Privilege::Content
                },
            ]
        );
    }

    #[test]
    fn the_strongest_membership_role_wins_and_defaults_apply() {
        let p: Principal2 = serde_json::from_value(serde_json::json!({
            "sub": "bob", "role": "viewer",
            "memberships": [{"workspace": "ws_fin"},
                            {"workspace": "ws_fin", "ws_role": "admin", "via": "grp_0123456789abcdef"}]}))
        .unwrap();
        assert_eq!(p.kind, PrincipalKind::User);
        assert!(p.is_member("ws_fin") && !p.is_member("ws_sup"));
        assert_eq!(p.ws_role("ws_fin"), Some(WsRole::Admin));
        assert_eq!(p.ws_role("ws_sup"), None);
        let unknown = serde_json::from_value::<Principal2>(
            serde_json::json!({"sub": "x", "role": "viewer", "secret": 1}),
        );
        assert!(unknown.is_err());
    }
}
