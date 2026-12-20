//! Minimum group size ("floor") for aggregate-only dashboards.
//!
//! A group counted over fewer than `min` distinct people is merged into its parent when the parent clears the floor,
//! otherwise hidden. All hidden amounts go into one `"(hidden)"` remainder row so totals still add up. Two guards keep
//! the remainder from re-identifying anyone: exactly one hidden group also hides the smallest visible group (no
//! subtraction isolates it), and a remainder that covers fewer than `min` people is folded into the largest visible
//! group instead of being shown.

//!
//! Contract: a row's `values` and `people` are its OWN amounts, never rollups. Merging a child into a visible parent
//! adds the child's values onto the parent and sets `parent.people = max(parent.people, child.people)`. `people` is
//! always combined with MAX (a lower bound on the distinct count of a union, because a person can sit in several
//! groups); a caller that knows the true distinct count of the hidden groups passes it as `remainder_people`.
//! Merging is one level only (a parent is never followed to a grandparent), so cycles and self-parents are
//! harmless: a small row whose parent is not a visible group is simply hidden.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Key of the remainder row.
pub const HIDDEN_KEY: &str = "(hidden)";
/// The engine minimum: a floor below this is treated as this.
pub const ENGINE_MIN: u32 = 2;

/// One group of a breakdown.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GroupRow {
    /// Group name.
    pub key: String,
    /// Distinct people behind the group itself (its own amount, not a rollup of its children).
    pub people: u32,
    /// Summable amounts (cost, tokens, calls, ...) of the group itself (not a rollup).
    #[serde(default)]
    pub values: BTreeMap<String, f64>,
    /// Key of the parent group, when the breakdown is hierarchical.
    #[serde(default)]
    pub parent: Option<String>,
}

/// Rows that may be shown.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FloorResult {
    /// Visible groups sorted by key, then the `"(hidden)"` row when there is one.
    pub rows: Vec<GroupRow>,
    /// True when nothing may be shown at all.
    pub suppressed_all: bool,
    /// Sorted keys of the groups whose amounts went into the remainder (hidden or folded), so a caller can count the
    /// distinct people behind them and pass that back as `remainder_people`.
    #[serde(default)]
    pub hidden_keys: Vec<String>,
    /// For every group whose amounts are not shown under its own key: the key they are shown under, either the visible
    /// group they were merged or folded into, or `"(hidden)"` when the remainder row is shown. Groups shown under their
    /// own key are absent. A caller relabelling a second breakdown over the same rows uses this and nothing else.
    #[serde(default)]
    pub folded_into: BTreeMap<String, String>,
}

fn add(into: &mut BTreeMap<String, f64>, from: &BTreeMap<String, f64>) {
    for (k, v) in from {
        *into.entry(k.clone()).or_insert(0.0) += v;
    }
}

/// Apply the floor `min` (below 2 counts as 2) to `rows`.
pub fn apply_floor(rows: &[GroupRow], min: u32) -> FloorResult {
    apply_floor_with(rows, min, None)
}

/// [`apply_floor`] with the caller's distinct-people count for the hidden groups. It is used only when it lies between
/// the largest hidden group and the sum of hidden groups; anything else is ignored.
pub fn apply_floor_with(rows: &[GroupRow], min: u32, remainder_people: Option<u32>) -> FloorResult {
    let min = min.max(ENGINE_MIN);
    let suppressed = FloorResult { rows: vec![], suppressed_all: !rows.is_empty(), hidden_keys: vec![], folded_into: BTreeMap::new() };
    let mut vis: BTreeMap<String, GroupRow> = BTreeMap::new();
    for r in rows.iter().filter(|r| r.people >= min && r.key != HIDDEN_KEY) {
        match vis.get_mut(&r.key) {
            Some(e) => {
                e.people = e.people.max(r.people);
                add(&mut e.values, &r.values);
            }
            None => {
                vis.insert(r.key.clone(), r.clone());
            }
        }
    }
    let mut hidden_vals: BTreeMap<String, f64> = BTreeMap::new();
    let (mut h_max, mut h_sum) = (0u32, 0u32);
    let mut hidden_keys: Vec<String> = Vec::new();
    let mut merged_into: BTreeMap<String, String> = BTreeMap::new();
    for r in rows.iter().filter(|r| r.people < min || r.key == HIDDEN_KEY) {
        match r.parent.as_ref().filter(|p| **p != r.key).and_then(|p| vis.get_mut(p)) {
            Some(p) => {
                merged_into.insert(r.key.clone(), p.key.clone());
                p.people = p.people.max(r.people);
                add(&mut p.values, &r.values);
            }
            None => {
                add(&mut hidden_vals, &r.values);
                h_max = h_max.max(r.people);
                h_sum = h_sum.saturating_add(r.people);
                hidden_keys.push(r.key.clone());
            }
        }
    }
    // Differencing: one hidden group must not be recoverable as total minus visible.
    if hidden_keys.len() == 1 && !vis.is_empty() {
        let smallest = vis.values().min_by(|a, b| a.people.cmp(&b.people).then_with(|| a.key.cmp(&b.key))).map(|r| r.key.clone());
        if let Some(r) = smallest.and_then(|k| vis.remove(&k)) {
            add(&mut hidden_vals, &r.values);
            h_max = h_max.max(r.people);
            h_sum = h_sum.saturating_add(r.people);
            hidden_keys.push(r.key);
        }
    }
    if vis.is_empty() {
        return suppressed;
    }
    let h_people = match remainder_people {
        Some(n) if n >= h_max && n <= h_sum => n,
        _ => h_max,
    };
    hidden_keys.sort();
    hidden_keys.dedup();
    let mut out: Vec<GroupRow> = vis.into_values().collect();
    let mut remainder_key = HIDDEN_KEY.to_string();
    if !hidden_keys.is_empty() {
        if h_people < min {
            // Too few people to show as a number: fold into the largest visible group.
            let i = (0..out.len()).max_by(|&a, &b| out[a].people.cmp(&out[b].people).then_with(|| out[b].key.cmp(&out[a].key))).unwrap_or(0);
            add(&mut out[i].values, &hidden_vals);
            remainder_key = out[i].key.clone();
        } else {
            out.push(GroupRow { key: HIDDEN_KEY.into(), people: h_people, values: hidden_vals, parent: None });
        }
    }
    let mut folded_into: BTreeMap<String, String> = hidden_keys.iter().map(|k| (k.clone(), remainder_key.clone())).collect();
    for (child, parent) in merged_into {
        // A parent that itself went into the remainder (differencing guard) takes its child along.
        let to = folded_into.get(&parent).cloned().unwrap_or(parent);
        folded_into.insert(child, to);
    }
    folded_into.retain(|k, _| !out.iter().any(|r| r.key == *k)); // a key shown under its own name is not folded
    if out.iter().any(|r| r.values.values().any(|v| !v.is_finite())) {
        return suppressed; // an overflowed sum would serialize as null: fail closed
    }
    FloorResult { rows: out, suppressed_all: false, hidden_keys, folded_into }
}
