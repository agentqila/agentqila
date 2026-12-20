//! The Organization > Catalog > Namespace hierarchy, validated once per request from the host's rows.
use crate::scope::{kind_of, Kind};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// The most nodes one hierarchy may hold.
pub const MAX_NODES: usize = 10_000;
/// The longest node name, in characters.
pub const MAX_NAME_LEN: usize = 128;

/// One node as the host stores it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Node {
    /// Immutable id (`org_…`, `cat_…`, `ns_…`).
    pub id: String,
    /// The parent's id; `None` for an organization.
    #[serde(default)]
    pub parent: Option<String>,
    /// Display name.
    pub name: String,
}

/// Why the host's rows do not form a hierarchy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HierarchyError {
    /// More than [`MAX_NODES`] nodes.
    TooMany,
    /// An id that is not well formed (index of the node).
    BadId(usize),
    /// A name that is empty or longer than [`MAX_NAME_LEN`] (index of the node).
    BadName(usize),
    /// The same id twice (index of the second node).
    Duplicate(usize),
    /// A missing parent, a parent of the wrong kind, or a parent on an organization (index of the node).
    BadParent(usize),
}

impl HierarchyError {
    /// The stable error code.
    pub fn code(&self) -> &'static str {
        match self {
            HierarchyError::TooMany => "too_many_nodes",
            HierarchyError::BadId(_) => "bad_node_id",
            HierarchyError::BadName(_) => "bad_node_name",
            HierarchyError::Duplicate(_) => "duplicate_node",
            HierarchyError::BadParent(_) => "bad_parent",
        }
    }
}

#[derive(Debug, Clone)]
struct Entry {
    id: String,
    kind: Kind,
    parent: Option<usize>,
    name: String,
}

/// A validated hierarchy: every catalog's parent is an organization and every namespace's parent a catalog.
/// Nodes are held in id order with parent links by position, so lookups below never compare strings twice.
#[derive(Debug, Clone, Default)]
pub struct Hierarchy {
    entries: Vec<Entry>,
    index: HashMap<String, usize>,
    namespaces: Vec<usize>,
}

impl Hierarchy {
    /// Validate the host's rows.
    pub fn build(nodes: Vec<Node>) -> Result<Self, HierarchyError> {
        if nodes.len() > MAX_NODES {
            return Err(HierarchyError::TooMany);
        }
        let mut kinds = Vec::with_capacity(nodes.len());
        let mut seen = HashMap::with_capacity(nodes.len());
        for (i, n) in nodes.iter().enumerate() {
            kinds.push(kind_of(&n.id).ok_or(HierarchyError::BadId(i))?);
            if n.name.trim().is_empty() || n.name.chars().count() > MAX_NAME_LEN {
                return Err(HierarchyError::BadName(i));
            }
            if seen.insert(n.id.as_str(), i).is_some() {
                return Err(HierarchyError::Duplicate(i));
            }
        }
        for (i, n) in nodes.iter().enumerate() {
            let got = n.parent.as_deref().map(|p| seen.get(p).map(|&j| kinds[j]));
            match (kinds[i].parent_kind(), got) {
                (None, None) => {}
                (Some(w), Some(Some(k))) if w == k => {}
                _ => return Err(HierarchyError::BadParent(i)),
            }
        }
        let mut order: Vec<usize> = (0..nodes.len()).collect();
        order.sort_by(|&a, &b| nodes[a].id.cmp(&nodes[b].id));
        let index: HashMap<String, usize> = order
            .iter()
            .enumerate()
            .map(|(pos, &i)| (nodes[i].id.clone(), pos))
            .collect();
        let entries: Vec<Entry> = order
            .iter()
            .map(|&i| Entry {
                id: nodes[i].id.clone(),
                kind: kinds[i],
                parent: nodes[i].parent.as_deref().map(|p| index[p]),
                name: nodes[i].name.clone(),
            })
            .collect();
        let namespaces = (0..entries.len())
            .filter(|&i| entries[i].kind == Kind::Namespace)
            .collect();
        Ok(Hierarchy {
            entries,
            index,
            namespaces,
        })
    }

    /// The position of a node (stable for this hierarchy only).
    pub fn position(&self, id: &str) -> Option<usize> {
        self.index.get(id).copied()
    }

    /// Whether the id names a node.
    pub fn contains(&self, id: &str) -> bool {
        self.index.contains_key(id)
    }

    /// The node's kind.
    pub fn kind(&self, id: &str) -> Option<Kind> {
        self.position(id).map(|i| self.entries[i].kind)
    }

    /// The node's display name.
    pub fn name(&self, id: &str) -> Option<&str> {
        self.position(id).map(|i| self.entries[i].name.as_str())
    }

    /// The node's parent id.
    pub fn parent(&self, id: &str) -> Option<&str> {
        let p = self.entries[self.position(id)?].parent?;
        Some(self.entries[p].id.as_str())
    }

    /// The node and its ancestors, the node first and the organization last. Empty for an unknown id.
    pub fn lineage(&self, id: &str) -> Vec<&str> {
        self.lineage_positions(id)
            .into_iter()
            .map(|i| self.entries[i].id.as_str())
            .collect()
    }

    /// [`Hierarchy::lineage`] as positions.
    pub fn lineage_positions(&self, id: &str) -> Vec<usize> {
        let mut out = Vec::with_capacity(3);
        let mut cur = self.position(id);
        while let Some(c) = cur {
            out.push(c);
            cur = self.entries[c].parent;
        }
        out
    }

    /// The namespaces at or below the node, in id order. Empty for an unknown id.
    pub fn namespaces_under(&self, id: &str) -> Vec<&str> {
        self.namespace_positions_under(id)
            .into_iter()
            .map(|i| self.entries[i].id.as_str())
            .collect()
    }

    /// [`Hierarchy::namespaces_under`] as positions.
    pub fn namespace_positions_under(&self, id: &str) -> Vec<usize> {
        let Some(at) = self.position(id) else {
            return Vec::new();
        };
        let parent = |i: usize| self.entries[i].parent;
        let below = |ns: usize| match self.entries[at].kind {
            Kind::Namespace => ns == at,
            Kind::Catalog => parent(ns) == Some(at),
            Kind::Org => parent(ns).and_then(parent) == Some(at),
        };
        self.namespaces
            .iter()
            .copied()
            .filter(|&ns| below(ns))
            .collect()
    }

    /// The parent position of a position.
    pub fn parent_position(&self, pos: usize) -> Option<usize> {
        self.entries.get(pos).and_then(|e| e.parent)
    }

    /// The id at a position.
    pub fn id_at(&self, pos: usize) -> &str {
        &self.entries[pos].id
    }

    /// The number of nodes.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Whether there are no nodes.
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Every node id, in id order.
    pub fn ids(&self) -> impl Iterator<Item = &str> {
        self.entries.iter().map(|e| e.id.as_str())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn node(id: &str, parent: Option<&str>) -> Node {
        Node {
            id: id.into(),
            parent: parent.map(Into::into),
            name: id.into(),
        }
    }

    fn sample() -> Hierarchy {
        Hierarchy::build(vec![
            node("org_default", None),
            node("cat_fin", Some("org_default")),
            node("ns_payroll", Some("cat_fin")),
            node("ns_ap", Some("cat_fin")),
            node("cat_sup", Some("org_default")),
            node("ns_tier1", Some("cat_sup")),
        ])
        .unwrap()
    }

    #[test]
    fn lineage_runs_from_the_node_to_the_organization() {
        assert_eq!(
            sample().lineage("ns_payroll"),
            vec!["ns_payroll", "cat_fin", "org_default"]
        );
        assert!(sample().lineage("ns_missing").is_empty());
    }

    #[test]
    fn namespaces_under_a_node_are_its_descendants_only() {
        let h = sample();
        assert_eq!(h.namespaces_under("cat_fin"), vec!["ns_ap", "ns_payroll"]);
        assert_eq!(
            h.namespaces_under("org_default"),
            vec!["ns_ap", "ns_payroll", "ns_tier1"]
        );
        assert_eq!(h.namespaces_under("ns_tier1"), vec!["ns_tier1"]);
        assert!(h.namespaces_under("cat_none").is_empty());
    }

    #[test]
    fn a_wrong_parent_kind_a_missing_parent_or_a_duplicate_is_refused() {
        let wrong = Hierarchy::build(vec![
            node("org_default", None),
            node("ns_x", Some("org_default")),
        ]);
        assert_eq!(wrong.unwrap_err(), HierarchyError::BadParent(1));
        let missing = Hierarchy::build(vec![node("cat_x", Some("org_gone"))]);
        assert_eq!(missing.unwrap_err(), HierarchyError::BadParent(0));
        let orphan_org = Hierarchy::build(vec![node("org_a", None), node("org_b", Some("org_a"))]);
        assert_eq!(orphan_org.unwrap_err(), HierarchyError::BadParent(1));
        let dup = Hierarchy::build(vec![node("org_a", None), node("org_a", None)]);
        assert_eq!(dup.unwrap_err(), HierarchyError::Duplicate(1));
        let bad = Hierarchy::build(vec![node("org_A", None)]);
        assert_eq!(bad.unwrap_err(), HierarchyError::BadId(0));
        let unnamed = Hierarchy::build(vec![Node {
            id: "org_a".into(),
            parent: None,
            name: " ".into(),
        }]);
        assert_eq!(unnamed.unwrap_err(), HierarchyError::BadName(0));
    }

    #[test]
    fn names_are_counted_in_characters_not_bytes() {
        let org = |name: String| {
            vec![Node {
                id: "org_a".into(),
                parent: None,
                name,
            }]
        };
        assert!(Hierarchy::build(org("界".repeat(MAX_NAME_LEN))).is_ok());
        let too_long = Hierarchy::build(org("界".repeat(MAX_NAME_LEN + 1)));
        assert_eq!(too_long.unwrap_err(), HierarchyError::BadName(0));
    }
}
