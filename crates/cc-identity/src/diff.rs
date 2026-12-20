//! The mirror diff (C3 R3 Databricks mirror, M5/M6): what a sync adds, changes and removes to turn a connector's
//! current rows into the desired ones.
//!
//! Nodes are keyed by `source_full_name` (every other field is compared whole: a node whose fields differ is a
//! change, carrying the desired node); grants by (full name, principal), in that order (a different privilege is a change, carrying
//! `previous`); labels by (full name, label) (only added or removed). Every list in the answer is sorted by its key, so
//! the same inputs in any order give the same answer, and identical inputs give an empty diff. A duplicate key on
//! either side is refused (the host's rows are ambiguous). `withdraw` is true when any grant is removed or lowered: the
//! host then withdraws cached access.
use crate::uc::{CcPrivilege, Grant, Label};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::BTreeMap;

/// One side of the diff: a connector's rows.
#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MirrorState {
    /// Mirrored nodes: objects with a string `source_full_name` and any other fields.
    pub nodes: Vec<Map<String, Value>>,
    /// Mirrored grants.
    pub grants: Vec<Grant>,
    /// Mirrored labels.
    pub labels: Vec<Label>,
}

/// Rows to add or remove.
#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub struct Rows {
    /// Nodes.
    pub nodes: Vec<Map<String, Value>>,
    /// Grants.
    pub grants: Vec<Grant>,
    /// Labels.
    pub labels: Vec<Label>,
}

/// A grant whose privilege changes.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ChangedGrant {
    /// The CC principal id.
    pub principal: String,
    /// The Unity Catalog full name of the node.
    pub full_name: String,
    /// The desired privilege.
    pub privilege: CcPrivilege,
    /// The current privilege.
    pub previous: CcPrivilege,
}

/// Rows to change in place.
#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub struct Changes {
    /// Nodes (the desired node).
    pub nodes: Vec<Map<String, Value>>,
    /// Grants whose privilege differs.
    pub grants: Vec<ChangedGrant>,
    /// Always empty: a label is its own key.
    pub labels: Vec<Label>,
}

/// The diff from current to desired.
#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub struct MirrorDiff {
    /// Rows only in desired.
    pub add: Rows,
    /// Rows in both that differ.
    pub change: Changes,
    /// Rows only in current.
    pub remove: Rows,
    /// Whether any grant is removed or lowered.
    pub withdraw: bool,
}

/// Why a diff was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiffError {
    /// A node without a string `source_full_name`.
    NodeWithoutKey,
    /// Two rows on one side share a key.
    DuplicateKey,
}

type Keyed<'a, K, T> = BTreeMap<K, &'a T>;

fn keyed<'a, K: Ord, T>(
    rows: &'a [T],
    key: impl Fn(&'a T) -> Option<K>,
) -> Result<Keyed<'a, K, T>, DiffError> {
    let mut out = BTreeMap::new();
    for r in rows {
        let k = key(r).ok_or(DiffError::NodeWithoutKey)?;
        if out.insert(k, r).is_some() {
            return Err(DiffError::DuplicateKey);
        }
    }
    Ok(out)
}

fn node_key(n: &Map<String, Value>) -> Option<&str> {
    n.get("source_full_name").and_then(Value::as_str)
}

/// The diff from `current` to `desired`. See the module docs.
pub fn mirror_diff(current: &MirrorState, desired: &MirrorState) -> Result<MirrorDiff, DiffError> {
    let mut out = MirrorDiff::default();

    let (cur, des) = (
        keyed(&current.nodes, node_key)?,
        keyed(&desired.nodes, node_key)?,
    );
    for (k, d) in &des {
        match cur.get(k) {
            None => out.add.nodes.push((*d).clone()),
            Some(c) if c != d => out.change.nodes.push((*d).clone()),
            Some(_) => {}
        }
    }
    out.remove.nodes = cur
        .iter()
        .filter(|(k, _)| !des.contains_key(*k))
        .map(|(_, c)| (*c).clone())
        .collect();

    let gkey = |g: &'_ Grant| Some((g.full_name.clone(), g.principal.clone()));
    let (cur, des) = (keyed(&current.grants, gkey)?, keyed(&desired.grants, gkey)?);
    for (k, d) in &des {
        match cur.get(k) {
            None => out.add.grants.push((*d).clone()),
            Some(c) if c.privilege != d.privilege => {
                out.withdraw |= d.privilege < c.privilege;
                out.change.grants.push(ChangedGrant {
                    principal: d.principal.clone(),
                    full_name: d.full_name.clone(),
                    privilege: d.privilege,
                    previous: c.privilege,
                });
            }
            Some(_) => {}
        }
    }
    out.remove.grants = cur
        .iter()
        .filter(|(k, _)| !des.contains_key(*k))
        .map(|(_, c)| (*c).clone())
        .collect();
    out.withdraw |= !out.remove.grants.is_empty();

    let (cur, des) = (keyed(&current.labels, Some)?, keyed(&desired.labels, Some)?);
    out.add.labels = des
        .keys()
        .filter(|k| !cur.contains_key(*k))
        .map(|k| (*k).clone())
        .collect();
    out.remove.labels = cur
        .keys()
        .filter(|k| !des.contains_key(*k))
        .map(|k| (*k).clone())
        .collect();
    Ok(out)
}
