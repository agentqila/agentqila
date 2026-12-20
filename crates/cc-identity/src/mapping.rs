//! Group mappings: which workspace memberships and which dashboard role a principal's provider groups give.
//!
//! A workspace gets one membership, with the highest `ws_role` any of the principal's mapped groups gives it
//! (`admin` > `operator` > `viewer`); `via` names the group that gave it (the lowest group id among those giving the winning role).
//! The dashboard role is the highest of `admin` > `operator` > `viewer` any group maps to, else `viewer`.
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashSet};

/// A workspace role, ordered by power.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WsRole {
    /// Reads in the workspace.
    Viewer,
    /// Uses the workspace (the stored value `user` of earlier versions reads as this role).
    #[serde(alias = "user")]
    Operator,
    /// Administers the workspace.
    Admin,
}

/// A dashboard role, ordered by power.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OrgRole {
    /// Reads.
    Viewer,
    /// Operates.
    Operator,
    /// Administers.
    Admin,
}

/// A provider group mapped to a workspace role.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WsMapping {
    /// The provider's group id.
    pub group: String,
    /// The workspace id.
    pub workspace: String,
    /// The role the group gives in that workspace.
    pub ws_role: WsRole,
}

/// A provider group mapped to a dashboard role.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RoleMapping {
    /// The provider's group id.
    pub group: String,
    /// The dashboard role the group gives.
    pub role: OrgRole,
}

/// One membership a mapping grants.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Mapped {
    /// The workspace id.
    pub workspace: String,
    /// The role.
    pub ws_role: WsRole,
    /// The group that gave it.
    pub via: String,
}

/// The memberships `groups` earn under `mappings`, one per workspace, sorted by workspace.
pub fn mapped_memberships(groups: &[String], mappings: &[WsMapping]) -> Vec<Mapped> {
    let mine: HashSet<&str> = groups.iter().map(String::as_str).collect();
    let mut best: BTreeMap<&str, (WsRole, &str)> = BTreeMap::new();
    for m in mappings.iter().filter(|m| mine.contains(m.group.as_str())) {
        let entry = best
            .entry(m.workspace.as_str())
            .or_insert((m.ws_role, m.group.as_str()));
        if m.ws_role > entry.0 || (m.ws_role == entry.0 && m.group.as_str() < entry.1) {
            *entry = (m.ws_role, m.group.as_str());
        }
    }
    best.into_iter()
        .map(|(workspace, (ws_role, via))| Mapped {
            workspace: workspace.to_owned(),
            ws_role,
            via: via.to_owned(),
        })
        .collect()
}

/// The dashboard role `groups` earn under `mappings` (`viewer` when none applies).
pub fn org_role(groups: &[String], mappings: &[RoleMapping]) -> OrgRole {
    let mine: HashSet<&str> = groups.iter().map(String::as_str).collect();
    mappings
        .iter()
        .filter(|m| mine.contains(m.group.as_str()))
        .map(|m| m.role)
        .max()
        .unwrap_or(OrgRole::Viewer)
}
