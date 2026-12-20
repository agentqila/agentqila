//! Span hierarchy for the dashboard: the ancestor path and depth of a span, and a capped subtree.
//!
//! The database hands over plain rows (an ancestor walk and the children of a frontier); everything that decides
//! what the tree looks like lives here: root-to-parent order, depth, cycle safety, missing parents, the per-parent
//! cap and the `has_more` markers. Pure functions, so the same rules hold on every backend.

use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

/// One crumb of a span's path.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathItem {
    /// Span id.
    pub span_id: String,
    /// Kind (conversation, run, agent, tool, ...).
    pub kind: String,
    /// Display name.
    pub name: String,
}

/// One row of an upward walk: `origin` is the span the walk started from, `d` how many steps up this row is
/// (0 = the origin itself).
#[derive(Debug, Clone, Deserialize)]
pub struct AncestorRow {
    /// The span the walk started from.
    pub origin: String,
    /// The span of this row.
    pub span_id: String,
    /// Its parent, if recorded.
    pub parent_id: Option<String>,
    /// Kind.
    pub kind: String,
    /// Display name.
    pub name: String,
    /// Steps up from the origin.
    pub d: u32,
}

/// Where a span sits: parent, depth (0 = root) and the ancestors root..parent.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Placement {
    /// The span.
    pub span_id: String,
    /// Its parent, or None for a root.
    pub parent_id: Option<String>,
    /// Number of ancestors found (0 = root).
    pub depth: usize,
    /// Ancestors, root first, parent last.
    pub path: Vec<PathItem>,
    /// True when the walk was cut (depth cap reached, or a cycle) before a root was found.
    pub truncated: bool,
}

/// Placement of every origin in `rows`. A missing parent ends the path (the span is treated as a root of what is
/// known); a cycle or a walk deeper than `max_depth` ends it too and sets `truncated`.
pub fn placements(rows: &[AncestorRow], max_depth: usize) -> Vec<Placement> {
    let mut by_origin: HashMap<&str, Vec<&AncestorRow>> = HashMap::new();
    let mut order: Vec<&str> = Vec::new();
    for r in rows {
        let e = by_origin.entry(r.origin.as_str()).or_default();
        if e.is_empty() {
            order.push(r.origin.as_str());
        }
        e.push(r);
    }
    order
        .into_iter()
        .map(|o| {
            let mut chain = by_origin.remove(o).unwrap_or_default();
            chain.sort_by_key(|r| r.d);
            let mut seen: HashSet<&str> = HashSet::new();
            let mut walk: Vec<&AncestorRow> = Vec::new();
            let mut truncated = false;
            for r in &chain {
                if !seen.insert(r.span_id.as_str()) {
                    truncated = true; // came round to a span already walked: a cycle
                    break;
                }
                walk.push(r);
            }
            if !truncated {
                if let Some(last) = walk.last() {
                    // the walk stopped with a parent still recorded: the cap was hit (a deleted parent has no
                    // row either, but then the walk is shorter than the cap and is not marked)
                    truncated = last.parent_id.is_some() && walk.len() > max_depth;
                }
            }
            let own = walk.first().copied();
            // ancestors only (not the origin), nearest `max_depth` of them, root first
            let mut anc: Vec<PathItem> = walk
                .iter()
                .skip(1)
                .take(max_depth)
                .map(|r| PathItem { span_id: r.span_id.clone(), kind: r.kind.clone(), name: r.name.clone() })
                .collect();
            anc.reverse();
            Placement {
                span_id: o.to_string(),
                parent_id: own.and_then(|r| r.parent_id.clone()),
                depth: anc.len(),
                path: anc,
                truncated,
            }
        })
        .collect()
}

/// A span row as the subtree reader returns it.
#[derive(Debug, Clone, Deserialize)]
pub struct NodeRow {
    /// Span id.
    pub span_id: String,
    /// Parent id.
    pub parent_id: Option<String>,
    /// Kind.
    pub kind: String,
    /// Display name.
    pub name: String,
    /// Extra fields the caller wants echoed on the node (agent, calls, times, ...).
    #[serde(default)]
    pub extra: serde_json::Value,
}

/// A node of the subtree.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TreeNode {
    /// Span id.
    pub span_id: String,
    /// Parent id.
    pub parent_id: Option<String>,
    /// Kind.
    pub kind: String,
    /// Display name.
    pub name: String,
    /// Depth below the subtree root (root = 0).
    pub depth: usize,
    /// All children recorded in the database.
    pub child_count: usize,
    /// True when the children of this node were looked at (so `children` is the loaded part).
    pub children_loaded: bool,
    /// True when loaded children are fewer than `child_count` (the cap cut them).
    pub has_more: bool,
    /// Extra fields echoed from the row.
    pub extra: serde_json::Value,
    /// Loaded children, in the order given.
    pub children: Vec<TreeNode>,
}

/// Build the subtree of `root` from rows (the root and the children read level by level, in display order).
/// `child_counts` is the true number of children per span. A node is `children_loaded` only when its level is above
/// `max_depth`. A span reached twice (cycle) is attached once. None when the root is not among the rows.
pub fn subtree(root: &str, rows: &[NodeRow], child_counts: &HashMap<String, usize>, max_depth: usize, limit: usize) -> Option<TreeNode> {
    let mut kids: HashMap<&str, Vec<&NodeRow>> = HashMap::new();
    let mut by_id: HashMap<&str, &NodeRow> = HashMap::new();
    for r in rows {
        by_id.entry(r.span_id.as_str()).or_insert(r);
        if let Some(p) = r.parent_id.as_deref() {
            if p != r.span_id {
                kids.entry(p).or_default().push(r);
            }
        }
    }
    let r = by_id.get(root).copied()?;
    let mut seen: HashSet<String> = HashSet::new();
    Some(build(r, 0, max_depth, limit, &kids, child_counts, &mut seen))
}

fn build(
    r: &NodeRow,
    depth: usize,
    max_depth: usize,
    limit: usize,
    kids: &HashMap<&str, Vec<&NodeRow>>,
    counts: &HashMap<String, usize>,
    seen: &mut HashSet<String>,
) -> TreeNode {
    seen.insert(r.span_id.clone());
    let total = counts.get(&r.span_id).copied().unwrap_or(0);
    let loaded = depth < max_depth;
    let mut children = Vec::new();
    if loaded {
        for c in kids.get(r.span_id.as_str()).map(|v| v.as_slice()).unwrap_or(&[]) {
            if children.len() >= limit || seen.contains(&c.span_id) {
                continue;
            }
            children.push(build(c, depth + 1, max_depth, limit, kids, counts, seen));
        }
    }
    TreeNode {
        span_id: r.span_id.clone(),
        parent_id: r.parent_id.clone(),
        kind: r.kind.clone(),
        name: r.name.clone(),
        depth,
        child_count: total,
        children_loaded: loaded,
        has_more: loaded && total > children.len(),
        extra: r.extra.clone(),
        children,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn a(origin: &str, id: &str, parent: Option<&str>, kind: &str, d: u32) -> AncestorRow {
        AncestorRow { origin: origin.into(), span_id: id.into(), parent_id: parent.map(String::from), kind: kind.into(), name: format!("n-{id}"), d }
    }

    #[test]
    fn path_runs_root_to_parent_and_depth_counts_ancestors() {
        let rows = vec![
            a("t", "t", Some("g"), "tool", 0),
            a("t", "g", Some("r"), "agent", 1),
            a("t", "r", Some("c"), "run", 2),
            a("t", "c", None, "conversation", 3),
            a("c", "c", None, "conversation", 0),
        ];
        let p = placements(&rows, 12);
        assert_eq!(p[0].depth, 3);
        assert_eq!(p[0].parent_id.as_deref(), Some("g"));
        let kinds: Vec<_> = p[0].path.iter().map(|x| x.kind.as_str()).collect();
        assert_eq!(kinds, ["conversation", "run", "agent"]);
        assert!(!p[0].truncated);
        assert_eq!((p[1].depth, p[1].path.len(), p[1].parent_id.clone()), (0, 0, None));
    }

    #[test]
    fn missing_parent_is_a_root_of_what_is_known() {
        let rows = vec![a("t", "t", Some("gone"), "tool", 0)];
        let p = placements(&rows, 12);
        assert_eq!(p[0].depth, 0);
        assert_eq!(p[0].parent_id.as_deref(), Some("gone"));
        assert!(!p[0].truncated);
    }

    #[test]
    fn cycle_ends_the_walk() {
        let rows = vec![
            a("x", "x", Some("y"), "run", 0),
            a("x", "y", Some("x"), "run", 1),
            a("x", "x", Some("y"), "run", 2),
            a("x", "y", Some("x"), "run", 3),
        ];
        let p = placements(&rows, 12);
        assert!(p[0].truncated);
        assert_eq!(p[0].path.len(), 1);
        let selfloop = placements(&[a("s", "s", Some("s"), "run", 0), a("s", "s", Some("s"), "run", 1)], 12);
        assert!(selfloop[0].truncated && selfloop[0].depth == 0);
    }

    #[test]
    fn depth_cap_keeps_nearest_ancestors() {
        let rows: Vec<_> = (0..6).map(|i| a("o", &format!("s{i}"), Some(&format!("s{}", i + 1)), "run", i)).collect();
        let p = placements(&rows, 3);
        assert_eq!(p[0].depth, 3);
        assert_eq!(p[0].path.last().unwrap().span_id, "s1");
        assert!(p[0].truncated);
    }

    fn n(id: &str, parent: Option<&str>, kind: &str) -> NodeRow {
        NodeRow { span_id: id.into(), parent_id: parent.map(String::from), kind: kind.into(), name: id.into(), extra: serde_json::Value::Null }
    }

    #[test]
    fn subtree_caps_children_marks_has_more_and_stops_at_max_depth() {
        let rows = vec![n("r", None, "run"), n("a", Some("r"), "agent"), n("b", Some("r"), "agent"), n("c", Some("r"), "agent"), n("t", Some("a"), "tool")];
        let counts: HashMap<String, usize> = [("r", 3), ("a", 1)].iter().map(|(k, v)| (k.to_string(), *v)).collect();
        let t = subtree("r", &rows, &counts, 1, 2).unwrap();
        assert_eq!(t.children.len(), 2);
        assert!(t.has_more && t.children_loaded);
        assert!(!t.children[0].children_loaded && t.children[0].children.is_empty());
        assert_eq!(t.children[0].child_count, 1);
        let t2 = subtree("r", &rows, &counts, 2, 10).unwrap();
        assert!(!t2.has_more);
        assert_eq!(t2.children[0].children[0].span_id, "t");
    }

    #[test]
    fn subtree_survives_a_cycle_and_a_missing_root() {
        let rows = vec![n("x", Some("y"), "run"), n("y", Some("x"), "run")];
        let counts = HashMap::new();
        let t = subtree("x", &rows, &counts, 5, 10).unwrap();
        assert_eq!(t.children.len(), 1);
        assert!(t.children[0].children.is_empty());
        assert!(subtree("nope", &rows, &counts, 5, 10).is_none());
    }
}
