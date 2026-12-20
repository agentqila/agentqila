//! Delegation tree for a run family: depth, fan-out, parallel groups,
//! cost per node, orchestrator share, and stats per sub-agent type.
//!
//! Pure functions over run rows (`cc_runs` joined with per-run cost). Odd
//! input never panics: missing parents attach to the root and are counted as
//! orphans, cycles and self-parents are cut, depth is capped at
//! [`MAX_DEPTH`], and NaN, infinite or negative costs count as 0.

use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

/// Deepest level kept in the tree (root is 0). Nodes below are dropped.
pub const MAX_DEPTH: u32 = 64;

/// Fewest runs a sub-agent type needs before it can be flagged.
pub const MIN_RUNS_FOR_VERDICT: u64 = 5;

/// Flag set on a type whose median cost is > 2x the all-types median and
/// whose redo or tool-error rate is above the all-types rate.
pub const FLAG_COSTLY: &str = "costly_for_results";

/// One run row as loaded by the dashboard.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RunNode {
    /// Run id.
    pub run_id: String,
    /// Parent run id, `None` for a root.
    pub parent_run_id: Option<String>,
    /// Sub-agent type label (or the root's agent label).
    pub agent_label: String,
    /// Client the run came from (`claude-code`, `codex`, ...).
    pub client: String,
    /// Start, Unix ms.
    pub started_ms: i64,
    /// End, Unix ms; `None` while running.
    pub ended_ms: Option<i64>,
    /// Cost of this run's own model calls, USD.
    pub self_cost_usd: f64,
    /// This run's own model calls.
    pub self_calls: u64,
    /// Tool calls in this run that failed.
    pub tool_errors: u64,
    /// Whether the run was redone.
    pub redone: bool,
    /// This run's own time use (passed through untouched).
    #[serde(default)]
    pub self_time: Option<serde_json::Value>,
}

/// A node of the delegation tree.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TreeNode {
    /// Run id.
    pub run_id: String,
    /// Agent label.
    pub label: String,
    /// Depth (root 0).
    pub depth: u32,
    /// Child runs ordered by start time.
    pub children: Vec<TreeNode>,
    /// Own cost, USD (bad values as 0).
    pub self_cost_usd: f64,
    /// Own cost plus all descendants, USD.
    pub subtree_cost_usd: f64,
    /// Number of direct children.
    pub fan_out: u32,
    /// Widths of groups (>= 2) of children whose intervals overlap.
    pub parallel_groups: Vec<u32>,
}

/// Delegation summary of one run family.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Delegation {
    /// The tree.
    pub root: TreeNode,
    /// Deepest level reached (root only = 0).
    pub depth: u32,
    /// Largest fan-out of any node.
    pub max_fan_out: u32,
    /// Number of nodes below the root.
    pub subagents: u64,
    /// Over parents with >= 2 children: the share of those children's time
    /// that belongs to children overlapping no sibling at all, pooled across
    /// the tree. A lone child does not count (nothing to parallelise). An
    /// open-ended child overlaps any sibling starting after it. `None` when no
    /// parent has >= 2 children or their total time is 0.
    pub serial_share: Option<f64>,
    /// Root self cost / family cost; `None` when family cost is 0.
    pub orchestrator_share: Option<f64>,
    /// Runs whose parent was missing or unreachable, attached to the root.
    pub orphans: u64,
    /// Nodes left out because they sit below [`MAX_DEPTH`].
    pub truncated_nodes: u32,
    /// Rows whose run id repeated an earlier row; the first row is kept.
    pub duplicate_run_ids: u32,
}

/// Stats for one sub-agent type.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TypeStats {
    /// Type label.
    pub label: String,
    /// Runs of this type.
    pub runs: u64,
    /// Median self cost, USD.
    pub median_cost: f64,
    /// Total self cost, USD.
    pub total_cost: f64,
    /// Median wall-clock of finished runs, ms.
    pub median_wall_ms: Option<i64>,
    /// Tool errors / model calls (0 with no calls). Not a probability: a run
    /// can have more tool errors than model calls, so it may exceed 1 and
    /// callers must label it "errors per model call".
    pub tool_error_rate: f64,
    /// Redone runs / runs.
    pub redo_rate: f64,
    /// [`FLAG_COSTLY`] when the rule fires, else `None`.
    pub flag: Option<&'static str>,
    /// The cost baseline (median of per-type medians) is 0, so no type can
    /// be flagged by cost.
    pub baseline_zero: bool,
}

fn clean_cost(c: f64) -> f64 {
    if c.is_finite() && c > 0.0 { c } else { 0.0 }
}

fn median_f(v: &mut [f64]) -> f64 {
    if v.is_empty() {
        return 0.0;
    }
    v.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let n = v.len();
    if n % 2 == 1 { v[n / 2] } else { (v[n / 2 - 1] + v[n / 2]) / 2.0 }
}

fn median_i(v: &mut [i64]) -> Option<i64> {
    if v.is_empty() {
        return None;
    }
    v.sort_unstable();
    let n = v.len();
    Some(if n % 2 == 1 { v[n / 2] } else { v[n / 2 - 1] + (v[n / 2] - v[n / 2 - 1]) / 2 })
}

/// Widths of groups of overlapping intervals. Touching is not overlap;
/// an unfinished run is open-ended.
/// Zero-length children are skipped (they overlap nothing), matching serial_share.
fn parallel_groups(kids: &[&RunNode]) -> Vec<u32> {
    let mut iv: Vec<(i64, i64)> = kids
        .iter()
        .map(|r| (r.started_ms, r.ended_ms.unwrap_or(i64::MAX).max(r.started_ms)))
        .filter(|&(s, e)| e > s)
        .collect();
    iv.sort_unstable();
    let mut out = Vec::new();
    let mut width = 0u32;
    let mut cur_end = i64::MIN;
    for (s, e) in iv {
        if width > 0 && s < cur_end {
            width = width.saturating_add(1);
            cur_end = cur_end.max(e);
        } else {
            if width >= 2 {
                out.push(width);
            }
            width = 1;
            cur_end = e;
        }
    }
    if width >= 2 {
        out.push(width);
    }
    out
}

/// Fewest children of one parent that ran strictly one after another (each overlapping no sibling) to be reported.
pub const SERIAL_MIN_CHILDREN: usize = 3;

/// Children of one parent that ran serially.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SerialGroup {
    /// The parent run.
    pub parent_run_id: String,
    /// Children of the parent (all).
    pub siblings: u32,
    /// Finished children that overlap no sibling (at least [`SERIAL_MIN_CHILDREN`]).
    pub serial_children: u32,
    /// Their summed wall time, ms.
    pub serial_ms: i64,
    /// The longest of them, ms: spawned together they would take about this long.
    pub longest_ms: i64,
}

/// Parents with at least [`SERIAL_MIN_CHILDREN`] finished children that each overlap no sibling (touching is not
/// overlap; an unfinished or zero-length child counts as a sibling for overlap but is never counted as serial).
/// Whether the children were independent cannot be seen, so this is a "ran one after another" signal. Ordered by
/// parent id.
pub fn serial_groups(runs: &[RunNode]) -> Vec<SerialGroup> {
    let mut by_parent: std::collections::BTreeMap<&str, Vec<&RunNode>> = std::collections::BTreeMap::new();
    let ids: HashSet<&str> = runs.iter().map(|r| r.run_id.as_str()).collect();
    for r in runs {
        if let Some(p) = r.parent_run_id.as_deref() {
            if ids.contains(p) {
                by_parent.entry(p).or_default().push(r);
            }
        }
    }
    let mut out = Vec::new();
    for (parent, kids) in by_parent {
        let iv: Vec<(i64, i64, bool)> = kids
            .iter()
            .map(|r| (r.started_ms, r.ended_ms.unwrap_or(i64::MAX).max(r.started_ms), r.ended_ms.is_some()))
            .collect();
        let (mut n, mut sum, mut longest) = (0u32, 0i64, 0i64);
        for (i, &(s, e, done)) in iv.iter().enumerate() {
            let alone = e > s
                && done
                && iv.iter().enumerate().all(|(j, &(s2, e2, _))| j == i || e2 <= s2 || e2 <= s || s2 >= e);
            if alone {
                n += 1;
                sum = sum.saturating_add(e - s);
                longest = longest.max(e - s);
            }
        }
        if n as usize >= SERIAL_MIN_CHILDREN {
            out.push(SerialGroup {
                parent_run_id: parent.to_string(),
                siblings: kids.len() as u32,
                serial_children: n,
                serial_ms: sum,
                longest_ms: longest,
            });
        }
    }
    out
}

struct Ctx<'a> {
    kids: HashMap<&'a str, Vec<&'a RunNode>>,
    visited: HashSet<&'a str>,
    max_depth: u32,
    max_fan_out: u32,
    nodes: u64,
    sibling_time: f64,
    serial_time: f64,
    truncated: u64,
}

/// (total sibling time, time of siblings that overlap no sibling).
///
/// Two children overlap when their intervals intersect with positive length
/// (touching is not overlap). A child with no end is open-ended for overlap.
/// For time weighting only, an open child's time runs to the latest known
/// start or end among its siblings, since its true length is unknown.
fn sibling_time(kids: &[&RunNode]) -> (f64, f64) {
    let mut iv: Vec<(i64, i64)> = kids
        .iter()
        .map(|r| (r.started_ms, r.ended_ms.unwrap_or(i64::MAX).max(r.started_ms)))
        .collect();
    iv.sort_unstable();
    let n = iv.len();
    let mut overlaps = vec![false; n];
    // with an earlier sibling j (s_j <= s_i): needs e_j > s_i and e_i > s_i
    let mut max_end = i64::MIN;
    for (i, &(s, e)) in iv.iter().enumerate() {
        if e > s && max_end > s {
            overlaps[i] = true;
        }
        max_end = max_end.max(e);
    }
    // with a later positive-length sibling j (s_j >= s_i): needs s_j < e_i
    let mut min_start = i64::MAX;
    for i in (0..n).rev() {
        let (s, e) = iv[i];
        if min_start < e {
            overlaps[i] = true;
        }
        if e > s {
            min_start = min_start.min(s);
        }
    }
    let latest = kids
        .iter()
        .map(|r| r.ended_ms.unwrap_or(r.started_ms).max(r.started_ms))
        .max()
        .unwrap_or(0);
    let (mut total, mut serial) = (0f64, 0f64);
    for (i, &(s, e)) in iv.iter().enumerate() {
        let e = if e == i64::MAX { latest.max(s) } else { e };
        let t = (e as f64) - (s as f64);
        total += t;
        if !overlaps[i] {
            serial += t;
        }
    }
    (total, serial)
}

impl<'a> Ctx<'a> {
    fn build(&mut self, r: &'a RunNode, depth: u32, extra: Vec<&'a RunNode>) -> TreeNode {
        self.visited.insert(r.run_id.as_str());
        self.nodes += 1;
        self.max_depth = self.max_depth.max(depth);
        let mut kids: Vec<&'a RunNode> = Vec::new();
        let own = self.kids.get(r.run_id.as_str()).cloned().unwrap_or_default();
        for k in own.into_iter().chain(extra) {
            if self.visited.insert(k.run_id.as_str()) {
                kids.push(k);
            }
        }
        if depth >= MAX_DEPTH {
            // Count (and mark) everything below the cap instead of dropping it silently.
            let mut stack = kids;
            kids = Vec::new();
            while let Some(k) = stack.pop() {
                self.truncated += 1;
                if let Some(v) = self.kids.get(k.run_id.as_str()) {
                    for c in v.clone() {
                        if self.visited.insert(c.run_id.as_str()) {
                            stack.push(c);
                        }
                    }
                }
            }
        }
        kids.sort_by(|a, b| a.started_ms.cmp(&b.started_ms).then_with(|| a.run_id.cmp(&b.run_id)));
        let groups = parallel_groups(&kids);
        let fan_out = u32::try_from(kids.len()).unwrap_or(u32::MAX);
        self.max_fan_out = self.max_fan_out.max(fan_out);
        if kids.len() >= 2 {
            let (t, a) = sibling_time(&kids);
            self.sibling_time += t;
            self.serial_time += a;
        }
        let children: Vec<TreeNode> =
            kids.into_iter().map(|k| self.build(k, depth + 1, Vec::new())).collect();
        let self_cost = clean_cost(r.self_cost_usd);
        let subtree = self_cost + children.iter().map(|c| c.subtree_cost_usd).sum::<f64>();
        TreeNode {
            run_id: r.run_id.clone(),
            label: r.agent_label.clone(),
            depth,
            children,
            self_cost_usd: self_cost,
            subtree_cost_usd: subtree,
            fan_out,
            parallel_groups: groups,
        }
    }
}

/// Mark every run reachable from `start` through child links (iterative).
fn reach<'a>(start: &'a str, kids: &HashMap<&'a str, Vec<&'a RunNode>>, seen: &mut HashSet<&'a str>) {
    let mut stack = vec![start];
    while let Some(id) = stack.pop() {
        if !seen.insert(id) {
            continue;
        }
        if let Some(v) = kids.get(id) {
            stack.extend(v.iter().map(|k| k.run_id.as_str()));
        }
    }
}

fn empty_root(root_id: &str) -> Delegation {
    Delegation {
        root: TreeNode {
            run_id: root_id.to_string(),
            label: String::new(),
            depth: 0,
            children: Vec::new(),
            self_cost_usd: 0.0,
            subtree_cost_usd: 0.0,
            fan_out: 0,
            parallel_groups: Vec::new(),
        },
        depth: 0,
        max_fan_out: 0,
        subagents: 0,
        serial_share: None,
        orchestrator_share: None,
        orphans: 0,
        truncated_nodes: 0,
        duplicate_run_ids: 0,
    }
}

/// Build the delegation tree rooted at `root_id` from a run family.
///
/// Runs whose parent is missing, themselves, or only reachable through a
/// cycle attach to the root (as its direct children, so they count in the
/// root's fan-out and parallel groups) and count in `orphans`. The root's own parent
/// link is ignored. Nodes deeper than [`MAX_DEPTH`] are dropped. A missing
/// root yields an empty root node. Duplicate run ids keep the first row.
pub fn delegation_tree(root_id: &str, runs: &[RunNode]) -> Delegation {
    let mut by_id: HashMap<&str, &RunNode> = HashMap::new();
    let mut uniq: Vec<&RunNode> = Vec::new();
    let mut duplicates = 0u64;
    for r in runs {
        if by_id.contains_key(r.run_id.as_str()) {
            duplicates += 1;
        } else {
            by_id.insert(r.run_id.as_str(), r);
            uniq.push(r);
        }
    }
    let dup = u32::try_from(duplicates).unwrap_or(u32::MAX);
    let Some(&root) = by_id.get(root_id) else {
        let mut d = empty_root(root_id);
        d.duplicate_run_ids = dup;
        return d;
    };
    let mut kids: HashMap<&str, Vec<&RunNode>> = HashMap::new();
    for &r in &uniq {
        if r.run_id == root_id {
            continue;
        }
        if let Some(p) = r.parent_run_id.as_deref() {
            if p != r.run_id && by_id.contains_key(p) {
                kids.entry(p).or_default().push(r);
            }
        }
    }
    let mut reachable = HashSet::new();
    reach(root_id, &kids, &mut reachable);
    // Orphan tops: missing/self parent first, then cycle members, by start.
    let mut rest: Vec<&RunNode> =
        uniq.iter().copied().filter(|r| !reachable.contains(r.run_id.as_str())).collect();
    rest.sort_by(|a, b| {
        let broken = |r: &RunNode| match r.parent_run_id.as_deref() {
            Some(p) => p == r.run_id || !by_id.contains_key(p),
            None => true,
        };
        broken(b)
            .cmp(&broken(a))
            .then_with(|| a.started_ms.cmp(&b.started_ms))
            .then_with(|| a.run_id.cmp(&b.run_id))
    });
    let mut tops: Vec<&RunNode> = Vec::new();
    for r in rest {
        if !reachable.contains(r.run_id.as_str()) {
            tops.push(r);
            reach(r.run_id.as_str(), &kids, &mut reachable);
        }
    }
    let orphans = tops.len() as u64;
    let mut ctx = Ctx {
        kids,
        visited: HashSet::new(),
        max_depth: 0,
        max_fan_out: 0,
        nodes: 0,
        sibling_time: 0.0,
        serial_time: 0.0,
        truncated: 0,
    };
    let tree = ctx.build(root, 0, tops);
    let family = tree.subtree_cost_usd;
    Delegation {
        depth: ctx.max_depth,
        max_fan_out: ctx.max_fan_out,
        subagents: ctx.nodes.saturating_sub(1),
        serial_share: (ctx.sibling_time > 0.0).then(|| ctx.serial_time / ctx.sibling_time),
        truncated_nodes: u32::try_from(ctx.truncated).unwrap_or(u32::MAX),
        duplicate_run_ids: dup,
        orchestrator_share: (family > 0.0).then(|| tree.self_cost_usd / family),
        orphans,
        root: tree,
    }
}

/// Stats per sub-agent type over child runs, highest total cost first.
///
/// Cost baseline = the median of the per-type median costs (each type
/// weighted equally, Decision 8). If that baseline is 0 no type is flagged
/// (nothing to compare against) and every row carries `baseline_zero`.
/// Rate baselines (redo, tool error) stay pooled over all child runs, the
/// plan's "all-types rate". A median of exactly 2x does not flag.
///
/// A type with fewer than `min_runs` runs never gets a flag. A type is
/// flagged [`FLAG_COSTLY`] when its median cost is > 2x the baseline and
/// its redo or tool-error rate is above the all-types rate.
/// Tool-error rate = tool errors / model calls; redo rate = redone / runs.
pub fn type_stats(children: &[RunNode], min_runs: u64) -> Vec<TypeStats> {
    if children.is_empty() {
        return Vec::new();
    }
    let mut groups: HashMap<&str, Vec<&RunNode>> = HashMap::new();
    for r in children {
        groups.entry(r.agent_label.as_str()).or_default().push(r);
    }
    let rate = |num: u64, den: u64| if den > 0 { num as f64 / den as f64 } else { 0.0 };
    let sum = |rs: &[&RunNode], f: fn(&RunNode) -> u64| rs.iter().map(|r| f(r)).fold(0u64, u64::saturating_add);
    let all: Vec<&RunNode> = children.iter().collect();
    let mut type_medians: Vec<f64> = groups
        .values()
        .map(|rs| median_f(&mut rs.iter().map(|r| clean_cost(r.self_cost_usd)).collect::<Vec<_>>()))
        .collect();
    let baseline = median_f(&mut type_medians);
    let baseline_zero = baseline <= 0.0;
    let all_err_rate = rate(sum(&all, |r| r.tool_errors), sum(&all, |r| r.self_calls));
    let all_redo = rate(all.iter().filter(|r| r.redone).count() as u64, all.len() as u64);
    let mut out: Vec<TypeStats> = groups
        .into_iter()
        .map(|(label, rs)| {
            let mut costs: Vec<f64> = rs.iter().map(|r| clean_cost(r.self_cost_usd)).collect();
            let total: f64 = costs.iter().sum();
            let median = median_f(&mut costs);
            let mut walls: Vec<i64> = rs
                .iter()
                .filter_map(|r| r.ended_ms.map(|e| e.saturating_sub(r.started_ms).max(0)))
                .collect();
            let err_rate = rate(sum(&rs, |r| r.tool_errors), sum(&rs, |r| r.self_calls));
            let n = rs.len() as u64;
            let redo = rate(rs.iter().filter(|r| r.redone).count() as u64, n);
            let flag = (n >= min_runs.max(1)
                && !baseline_zero
                && median > 2.0 * baseline
                && (redo > all_redo || err_rate > all_err_rate))
                .then_some(FLAG_COSTLY);
            TypeStats {
                label: label.to_string(),
                runs: n,
                median_cost: median,
                total_cost: total,
                median_wall_ms: median_i(&mut walls),
                tool_error_rate: err_rate,
                redo_rate: redo,
                flag,
                baseline_zero,
            }
        })
        .collect();
    out.sort_by(|a, b| {
        b.total_cost
            .partial_cmp(&a.total_cost)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.label.cmp(&b.label))
    });
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(id: &str, parent: Option<&str>, label: &str, start: i64, end: Option<i64>, cost: f64) -> RunNode {
        RunNode {
            run_id: id.into(),
            parent_run_id: parent.map(String::from),
            agent_label: label.into(),
            client: "claude-code".into(),
            started_ms: start,
            ended_ms: end,
            self_cost_usd: cost,
            self_calls: 1,
            tool_errors: 0,
            redone: false,
            self_time: None,
        }
    }

    fn count(n: &TreeNode) -> u64 {
        1 + n.children.iter().map(count).sum::<u64>()
    }

    #[test]
    fn delegation_m1_tree() {
        let runs = vec![
            run("root", None, "main", 0, Some(1000), 0.10),
            run("a", Some("root"), "Explore", 10, Some(500), 0.20),
            run("b", Some("root"), "Explore", 12, Some(400), 0.30),
            run("c", Some("root"), "Plan", 15, Some(600), 0.05),
            run("g", Some("a"), "Explore", 20, Some(100), 0.01),
        ];
        let d = delegation_tree("root", &runs);
        assert_eq!(d.depth, 2);
        assert_eq!(d.max_fan_out, 3);
        assert_eq!(d.root.parallel_groups, vec![3]);
        assert_eq!(d.subagents, 4);
        assert_eq!(d.orphans, 0);
        let kids: f64 = d.root.children.iter().map(|c| c.subtree_cost_usd).sum();
        assert!((d.root.self_cost_usd + kids - 0.66).abs() < 1e-9);
        assert!((d.root.subtree_cost_usd - 0.66).abs() < 1e-9);
        // a + its grandchild
        assert!((d.root.children[0].subtree_cost_usd - 0.21).abs() < 1e-9);
        // g is a lone child: nothing to parallelise, so it does not count.
        assert_eq!(d.serial_share, Some(0.0));
        assert_eq!(d.truncated_nodes, 0);
        assert!((d.orchestrator_share.unwrap() - 0.10 / 0.66).abs() < 1e-9);
    }

    #[test]
    fn delegation_single_node_codex() {
        let mut r = run("x", None, "codex", 0, Some(10), 1.0);
        r.client = "codex".into();
        let d = delegation_tree("x", &[r]);
        assert_eq!(d.depth, 0);
        assert_eq!(d.subagents, 0);
        assert_eq!(d.serial_share, None);
        assert_eq!(d.max_fan_out, 0);
        assert_eq!(d.orchestrator_share, Some(1.0));
    }

    #[test]
    fn delegation_empty_and_missing_root() {
        let d = delegation_tree("nope", &[]);
        assert_eq!(d.root.run_id, "nope");
        assert_eq!(d.subagents, 0);
        assert_eq!(d.orchestrator_share, None);
        assert_eq!(d.serial_share, None);
    }

    #[test]
    fn delegation_sequential_children_are_serial() {
        let runs = vec![
            run("r", None, "m", 0, Some(100), 0.0),
            run("a", Some("r"), "t", 10, Some(20), 0.0),
            // touching: starts exactly when a ends -> not overlapping
            run("b", Some("r"), "t", 20, Some(30), 0.0),
        ];
        let d = delegation_tree("r", &runs);
        assert!(d.root.parallel_groups.is_empty());
        assert_eq!(d.serial_share, Some(1.0));
        assert_eq!(d.orchestrator_share, None);
    }

    #[test]
    fn delegation_mixed_groups_and_open_interval() {
        let runs = vec![
            run("r", None, "m", 0, None, 0.0),
            run("a", Some("r"), "t", 10, Some(20), 0.0),
            run("b", Some("r"), "t", 15, Some(18), 0.0),
            run("c", Some("r"), "t", 30, None, 0.0),
            run("d", Some("r"), "t", 1000, Some(1001), 0.0),
        ];
        let d = delegation_tree("r", &runs);
        // a+b overlap; c is still running so overlaps d
        assert_eq!(d.root.parallel_groups, vec![2, 2]);
        // a(10-20) overlaps b(15-18); c(30, open) overlaps d(1000-1001), which
        // starts after it. Every sibling overlaps one, so serial time = 0 -> 0.0.
        assert_eq!(d.serial_share, Some(0.0));
    }

    #[test]
    fn delegation_serial_share_sibling_groups_only() {
        let runs = vec![
            run("r", None, "m", 0, Some(100), 0.0),
            run("a", Some("r"), "t", 10, Some(20), 0.0),
            run("b", Some("r"), "t", 30, Some(40), 0.0),
            // lone grandchild: contributes nothing
            run("g", Some("a"), "t", 11, Some(12), 0.0),
        ];
        assert_eq!(delegation_tree("r", &runs).serial_share, Some(1.0));
        // only lone children anywhere -> nothing to parallelise
        let chain = vec![
            run("r", None, "m", 0, Some(100), 0.0),
            run("a", Some("r"), "t", 10, Some(20), 0.0),
        ];
        assert_eq!(delegation_tree("r", &chain).serial_share, None);
    }

    fn share(kids: &[(i64, Option<i64>)]) -> Option<f64> {
        let mut runs = vec![run("r", None, "m", 0, None, 0.0)];
        for (i, &(s, e)) in kids.iter().enumerate() {
            runs.push(run(&format!("k{i}"), Some("r"), "t", s, e, 0.0));
        }
        delegation_tree("r", &runs).serial_share
    }

    #[test]
    fn delegation_serial_share_overlap_rules() {
        // three children spawned in one turn share one interval
        assert_eq!(share(&[(10, Some(500)), (10, Some(500)), (10, Some(500))]), Some(0.0));
        // strictly sequential
        assert_eq!(share(&[(0, Some(10)), (20, Some(30))]), Some(1.0));
        // a,b overlap; c overlaps neither: 10 / (10 + 10 + 10)
        let v = share(&[(0, Some(10)), (5, Some(15)), (20, Some(30))]).unwrap();
        assert!((v - 1.0 / 3.0).abs() < 1e-12);
        // chain a-b and b-c overlap, a-c do not: nobody is fully serial
        assert_eq!(share(&[(0, Some(10)), (5, Some(15)), (12, Some(20))]), Some(0.0));
        let chain = vec![
            run("r", None, "m", 0, None, 0.0),
            run("a", Some("r"), "t", 0, Some(10), 0.0),
            run("b", Some("r"), "t", 5, Some(15), 0.0),
            run("c", Some("r"), "t", 12, Some(20), 0.0),
        ];
        assert_eq!(delegation_tree("r", &chain).root.parallel_groups, vec![3]);
        // open-ended a overlaps b starting after it
        assert_eq!(share(&[(0, None), (50, Some(60))]), Some(0.0));
        // open-ended child starting last overlaps nothing; its time is 0
        // (no known end), so the share is a's 10 / 10
        assert_eq!(share(&[(0, Some(10)), (20, None)]), Some(1.0));
        // zero-length child never overlaps; a and b do
        let v = share(&[(0, Some(10)), (5, Some(15)), (7, Some(7))]).unwrap();
        assert_eq!(v, 0.0);
    }

    #[test]
    fn delegation_orphan_attaches_to_root() {
        let runs = vec![
            run("r", None, "m", 0, Some(100), 1.0),
            run("o", Some("gone"), "t", 5, Some(6), 1.0),
        ];
        let d = delegation_tree("r", &runs);
        assert_eq!(d.orphans, 1);
        assert_eq!(d.root.children.len(), 1);
        assert_eq!(d.root.children[0].depth, 1);
        assert!((d.root.subtree_cost_usd - 2.0).abs() < 1e-9);
    }

    #[test]
    fn delegation_cycle_and_self_parent_terminate() {
        let runs = vec![
            // root's parent points at its own descendant
            run("r", Some("a"), "m", 0, Some(100), 0.0),
            run("a", Some("r"), "t", 1, Some(2), 0.0),
            run("s", Some("s"), "t", 3, Some(4), 0.0),
            run("x", Some("y"), "t", 5, Some(6), 0.0),
            run("y", Some("x"), "t", 7, Some(8), 0.0),
        ];
        let d = delegation_tree("r", &runs);
        assert_eq!(count(&d.root), 5);
        assert_eq!(d.subagents, 4);
        assert_eq!(d.orphans, 2);
    }

    #[test]
    fn delegation_depth_cap_and_huge_fan_out() {
        let mut runs = vec![run("n0", None, "m", 0, Some(1), 0.0)];
        for i in 1..500 {
            runs.push(run(&format!("n{i}"), Some(&format!("n{}", i - 1)), "t", i, Some(i + 1), 0.0));
        }
        let d = delegation_tree("n0", &runs);
        assert_eq!(d.depth, MAX_DEPTH);
        assert_eq!(d.truncated_nodes, 500 - 1 - MAX_DEPTH);
        assert_eq!(d.subagents, MAX_DEPTH as u64);

        let mut wide = vec![run("r", None, "m", 0, Some(10), 0.0)];
        for i in 0..10_000 {
            wide.push(run(&format!("c{i}"), Some("r"), "t", 1, Some(5), 0.001));
        }
        let d = delegation_tree("r", &wide);
        assert_eq!(d.max_fan_out, 10_000);
        assert_eq!(d.root.parallel_groups, vec![10_000]);
        assert!((d.root.subtree_cost_usd - 10.0).abs() < 1e-6);
    }

    #[test]
    fn delegation_bad_costs_count_as_zero() {
        let runs = vec![
            run("r", None, "m", 0, Some(10), f64::NAN),
            run("a", Some("r"), "t", 1, Some(2), -3.0),
            run("b", Some("r"), "t", 3, Some(4), f64::INFINITY),
            run("c", Some("r"), "t", 5, Some(6), 2.0),
        ];
        let d = delegation_tree("r", &runs);
        assert_eq!(d.root.self_cost_usd, 0.0);
        assert_eq!(d.root.subtree_cost_usd, 2.0);
        assert_eq!(d.orchestrator_share, Some(0.0));
        let ts = type_stats(&runs[1..], 1);
        assert_eq!(ts[0].total_cost, 2.0);
    }

    fn typed(label: &str, n: usize, cost: f64, redone: usize, errors: u64) -> Vec<RunNode> {
        (0..n)
            .map(|i| {
                let mut r = run(&format!("{label}{i}"), Some("r"), label, 0, Some(1000), cost);
                r.redone = i < redone;
                r.tool_errors = errors;
                r.self_calls = 10;
                r
            })
            .collect()
    }

    #[test]
    fn delegation_type_stats_below_min_runs_no_flag() {
        let mut runs = typed("cheap", 10, 0.01, 0, 0);
        runs.extend(typed("dear", 4, 5.0, 4, 5));
        let ts = type_stats(&runs, MIN_RUNS_FOR_VERDICT);
        let dear = ts.iter().find(|t| t.label == "dear").unwrap();
        assert_eq!(dear.runs, 4);
        assert_eq!(dear.flag, None);
        assert_eq!(dear.median_wall_ms, Some(1000));
    }

    #[test]
    fn delegation_type_stats_costly_rule() {
        // per-type medians [0.01, 0.01, 0.01, 1, 1] -> baseline 0.01
        let mut runs = typed("cheap", 20, 0.01, 0, 0);
        runs.extend(typed("cheap2", 5, 0.01, 0, 0));
        runs.extend(typed("cheap3", 5, 0.01, 0, 0));
        runs.extend(typed("dear", 5, 1.0, 3, 0));
        runs.extend(typed("dear_clean", 5, 1.0, 0, 0));
        let ts = type_stats(&runs, MIN_RUNS_FOR_VERDICT);
        let get = |l: &str| ts.iter().find(|t| t.label == l).unwrap().clone();
        assert_eq!(get("dear").flag, Some(FLAG_COSTLY));
        assert!(!get("dear").baseline_zero);
        assert!((get("dear").redo_rate - 0.6).abs() < 1e-9);
        assert_eq!(get("dear_clean").flag, None); // costly but clean
        assert_eq!(get("cheap").flag, None);
        // costly by tool errors alone also fires; medians [0.01, 0.01, 1] -> 0.01
        let mut runs = typed("cheap", 10, 0.01, 0, 0);
        runs.extend(typed("cheap2", 5, 0.01, 0, 0));
        runs.extend(typed("noisy", 5, 1.0, 0, 5));
        let ts = type_stats(&runs, MIN_RUNS_FOR_VERDICT);
        assert_eq!(ts.iter().find(|t| t.label == "noisy").unwrap().flag, Some(FLAG_COSTLY));
    }

    #[test]
    fn delegation_type_stats_dominant_type_vs_per_type_baseline() {
        // 100 dear runs dominate: a pooled median would be 1.0 (no flag);
        // per-type medians [0.01, 0.01, 1.0] -> baseline 0.01, 1.0 > 0.02
        let mut runs = typed("dear", 100, 1.0, 100, 0);
        runs.extend(typed("cheap", 5, 0.01, 0, 0));
        runs.extend(typed("cheap2", 5, 0.01, 0, 0));
        let ts = type_stats(&runs, MIN_RUNS_FOR_VERDICT);
        assert_eq!(ts.iter().find(|t| t.label == "dear").unwrap().flag, Some(FLAG_COSTLY));
    }

    #[test]
    fn delegation_type_stats_zero_baseline_flags_nothing() {
        // per-type medians [0, 0, 1] -> baseline 0: cannot compare
        let mut runs = typed("free", 5, 0.0, 0, 0);
        runs.extend(typed("free2", 5, 0.0, 0, 0));
        runs.extend(typed("dear", 5, 1.0, 5, 5));
        let ts = type_stats(&runs, MIN_RUNS_FOR_VERDICT);
        assert!(ts.iter().all(|t| t.flag.is_none() && t.baseline_zero));
    }

    #[test]
    fn delegation_type_stats_exactly_2x_not_flagged_and_empty() {
        assert!(type_stats(&[], 5).is_empty());
        // per-type medians [1, 1, 2] -> baseline 1; dear 2.0 is not > 2x
        let mut runs = typed("base", 6, 1.0, 0, 0);
        runs.extend(typed("base2", 5, 1.0, 0, 0));
        runs.extend(typed("dear", 5, 2.0, 5, 0));
        let ts = type_stats(&runs, 5);
        assert_eq!(ts.iter().find(|t| t.label == "dear").unwrap().flag, None);
    }

    #[test]
    fn delegation_type_stats_even_count_medians() {
        let mk = |vals: &[i64]| -> TypeStats {
            let runs: Vec<RunNode> = vals
                .iter()
                .enumerate()
                .map(|(i, &v)| run(&format!("k{i}"), Some("r"), "t", 0, Some(v), v as f64))
                .collect();
            type_stats(&runs, 1).remove(0)
        };
        // [1, 3]: mean of the two middles (1 + 3) / 2 = 2; v[n/2] would be 3
        let t = mk(&[3, 1]);
        assert_eq!(t.median_cost, 2.0);
        assert_eq!(t.median_wall_ms, Some(2));
        // [1, 2, 3, 10]: (2 + 3) / 2 = 2.5; v[n/2] would be 3
        let t = mk(&[10, 1, 3, 2]);
        assert_eq!(t.median_cost, 2.5);
        // wall ms is integer: (2 + 3) / 2 = 2.5, floored to 2
        assert_eq!(t.median_wall_ms, Some(2));
    }

    #[test]
    fn delegation_zero_length_child_not_in_parallel_group() {
        let runs = vec![
            run("r", None, "m", 0, Some(100), 0.0),
            run("a", Some("r"), "t", 0, Some(10), 0.0),
            run("b", Some("r"), "t", 5, Some(15), 0.0),
            run("z", Some("r"), "t", 7, Some(7), 0.0),
        ];
        assert_eq!(delegation_tree("r", &runs).root.parallel_groups, vec![2]);
    }

    #[test]
    fn delegation_duplicate_run_ids_counted() {
        let runs = vec![
            run("r", None, "m", 0, Some(100), 1.0),
            run("a", Some("r"), "t", 1, Some(2), 1.0),
            run("a", Some("r"), "t", 1, Some(2), 9.0),
        ];
        let d = delegation_tree("r", &runs);
        assert_eq!(d.duplicate_run_ids, 1);
        assert_eq!(d.root.subtree_cost_usd, 2.0); // first row kept
    }

    #[test]
    fn delegation_serde_out() {
        let d = delegation_tree("x", &[run("x", None, "m", 0, None, 0.5)]);
        let v = serde_json::to_value(&d).unwrap();
        assert_eq!(v["depth"], 0);
        let r: RunNode = serde_json::from_str(
            r#"{"run_id":"a","parent_run_id":null,"agent_label":"t","client":"c","started_ms":0,
                "ended_ms":null,"self_cost_usd":0.0,"self_calls":0,"tool_errors":0,"redone":false}"#,
        ).unwrap();
        assert_eq!(r.self_time, None);
    }

    #[test]
    fn delegation_serial_groups_threshold_and_overlap() {
        let mk = |kids: &[(i64, Option<i64>)]| {
            let mut runs = vec![run("r", None, "m", 0, None, 0.0)];
            for (i, &(s, e)) in kids.iter().enumerate() {
                runs.push(run(&format!("k{i}"), Some("r"), "t", s, e, 0.0));
            }
            serial_groups(&runs)
        };
        // three in a row: reported, 30 ms serial, longest 10
        let g = mk(&[(0, Some(10)), (10, Some(20)), (30, Some(40))]);
        assert_eq!(g.len(), 1);
        assert_eq!((g[0].serial_children, g[0].serial_ms, g[0].longest_ms, g[0].siblings), (3, 30, 10, 3));
        // two in a row: below the threshold
        assert!(mk(&[(0, Some(10)), (20, Some(30))]).is_empty());
        // three spawned together: not serial
        assert!(mk(&[(0, Some(10)), (0, Some(10)), (0, Some(10))]).is_empty());
        // two overlap, three others serial: only the three count
        let g = mk(&[(0, Some(10)), (5, Some(15)), (20, Some(30)), (30, Some(40)), (50, Some(60))]);
        assert_eq!(g[0].serial_children, 3);
        // an unfinished child is never counted
        assert!(mk(&[(0, Some(10)), (20, Some(30)), (40, None)]).is_empty());
    }
}
