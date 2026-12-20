//! The level picker and the "Rolled up from below" table of the Context catalog page, plus the registry write decisions
//! (withhold a shadow name, retire an unused agent).
//!
//! No I/O. The host passes the hierarchy it already read (id, parent, name), per-schema asset counts, and for the roll-up
//! the same observed and registered facts the registry uses; everything below is computed here: the counts and their
//! subtitle ("12 assets in 3 namespaces"), which schemas a node covers, one roll-up row per child with a severity and the
//! impact of what fails, and whether a button's write is allowed.
use crate::hierarchy::{Hierarchy, Node};
use crate::scope::Kind as NodeKind;
use crate::usage_registry::{
    catalog_health, registry_assess, Kind, Observed, Registered, Row, Status,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Debug, Deserialize)]
struct NodeIn {
    id: String,
    #[serde(default)]
    parent: Option<String>,
    name: String,
}

#[derive(Debug, Deserialize)]
struct RegisteredIn {
    #[serde(flatten)]
    reg: Registered,
    #[serde(default)]
    namespace_id: Option<String>,
}

#[derive(Debug, Deserialize)]
struct Request {
    #[serde(default)]
    op: String,
    #[serde(default)]
    nodes: Vec<NodeIn>,
    /// Schema id to asset count, for the schemas the caller may read.
    #[serde(default)]
    asset_counts: BTreeMap<String, u64>,
    /// The schemas the caller may read (counts and roll-ups cover only these).
    #[serde(default)]
    readable: Option<Vec<String>>,
    #[serde(default)]
    node: Option<String>,
    #[serde(default)]
    now_s: i64,
    #[serde(default)]
    traffic_shown: bool,
    #[serde(default)]
    observed: Vec<Observed>,
    #[serde(default)]
    registered: Vec<RegisteredIn>,
    #[serde(default)]
    row: Option<Value>,
}

fn plural(n: u64, one: &str, many: &str) -> String {
    format!("{n} {}", if n == 1 { one } else { many })
}

/// The subtitle of a node under the level picker.
pub fn subtitle(level: NodeKind, assets: u64, namespaces: u64) -> String {
    match level {
        NodeKind::Namespace => {
            if assets == 0 {
                "No assets yet".into()
            } else {
                plural(assets, "asset", "assets")
            }
        }
        _ => {
            if namespaces == 0 {
                "No namespaces yet".into()
            } else if assets == 0 {
                format!("No assets in {}", plural(namespaces, "namespace", "namespaces"))
            } else {
                format!(
                    "{} in {}",
                    plural(assets, "asset", "assets"),
                    plural(namespaces, "namespace", "namespaces")
                )
            }
        }
    }
}

fn level_name(k: NodeKind) -> &'static str {
    match k {
        NodeKind::Org => "Organization",
        NodeKind::Catalog => "Catalog",
        NodeKind::Namespace => "Namespace",
    }
}

fn build(nodes: Vec<NodeIn>) -> Result<Hierarchy, &'static str> {
    Hierarchy::build(
        nodes
            .into_iter()
            .map(|n| Node {
                id: n.id,
                parent: n.parent,
                name: n.name,
            })
            .collect(),
    )
    .map_err(|e| e.code())
}

/// The level picker: the three levels, each with its nodes and counts, the selected node and its path. Only schemas in
/// `readable` (all when `None`) count.
fn levels(h: &Hierarchy, counts: &BTreeMap<String, u64>, readable: &Option<Vec<String>>, selected: Option<&str>) -> Value {
    let ok: Option<BTreeSet<&str>> = readable
        .as_ref()
        .map(|r| r.iter().map(String::as_str).collect());
    let mut by_level: BTreeMap<u8, Vec<Value>> = BTreeMap::new();
    for id in h.ids() {
        let Some(kind) = h.kind(id) else { continue };
        let ns: Vec<&str> = h
            .namespaces_under(id)
            .into_iter()
            .filter(|n| ok.as_ref().is_none_or(|s| s.contains(n)))
            .collect();
        let assets: u64 = ns.iter().map(|n| counts.get(*n).copied().unwrap_or(0)).sum();
        let readable_here = kind != NodeKind::Namespace || !ns.is_empty();
        let sub = if readable_here {
            subtitle(kind, assets, ns.len() as u64)
        } else {
            "Browse only".to_string()
        };
        by_level.entry(kind as u8).or_default().push(json!({
            "id": id, "name": h.name(id), "level": kind.as_str(), "parent": h.parent(id),
            "assets": assets, "namespaces": ns.len(), "readable": readable_here, "subtitle": sub,
        }));
    }
    let order = [NodeKind::Org, NodeKind::Catalog, NodeKind::Namespace];
    let lv: Vec<Value> = order
        .iter()
        .filter_map(|k| {
            by_level.remove(&(*k as u8)).map(|mut nodes| {
                nodes.sort_by(|a, b| {
                    a["name"].as_str().unwrap_or("").to_lowercase().cmp(&b["name"].as_str().unwrap_or("").to_lowercase())
                });
                json!({"level": k.as_str(), "label": level_name(*k), "nodes": nodes})
            })
        })
        .collect();
    let default = h
        .ids()
        .find(|i| h.kind(i) == Some(NodeKind::Org))
        .map(String::from);
    let sel = selected
        .filter(|s| h.contains(s))
        .map(String::from)
        .or(default.clone());
    let path: Vec<Value> = sel
        .as_deref()
        .map(|s| {
            let mut l = h.lineage(s);
            l.reverse();
            l.into_iter()
                .map(|i| json!({"id": i, "name": h.name(i), "level": h.kind(i).map(|k| k.as_str())}))
                .collect()
        })
        .unwrap_or_default();
    json!({"ok": true, "levels": lv, "selected": sel, "default": default, "path": path,
           "found": selected.map(|s| h.contains(s)).unwrap_or(true)})
}

// ---- roll-up ----

/// A measure the roll-up tiles show.
const MEASURES: [(&str, &str); 4] = [
    ("owned", "Owned"),
    ("classified", "Classified"),
    ("under_policy", "Under a policy"),
    ("used_30d", "Used in 30 days"),
];

/// The health measures a registered row fails (an unknown measure is not a failure; without traffic "used in 30 days"
/// is unknown, not failed).
fn failing_measures(r: &Row, traffic: bool) -> Vec<&'static str> {
    let mut out = Vec::new();
    if r.owner_known && r.no_owner {
        out.push("owned");
    }
    if r.classified == Some(false) {
        out.push("classified");
    }
    if r.under_policy == Some(false) {
        out.push("under_policy");
    }
    if traffic && r.status == Status::Unused {
        out.push("used_30d");
    }
    out
}

/// The severity of a group of rows from its lowest recorded percentage: `high` below 50, `medium` below 80, `low`
/// below 100, `ok` at 100, `none` when nothing is registered.
pub fn severity_of_pct(lowest_pct: Option<f64>) -> &'static str {
    match lowest_pct {
        None => "none",
        Some(p) if p < 50.0 => "high",
        Some(p) if p < 80.0 => "medium",
        Some(p) if p < 100.0 => "low",
        _ => "ok",
    }
}

fn severity_rank(s: &str) -> u8 {
    match s {
        "high" => 4,
        "medium" => 3,
        "low" => 2,
        "ok" => 1,
        _ => 0,
    }
}

fn thousands(n: u64) -> String {
    let s = n.to_string();
    let mut out = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// The impact of the rows that fail a measure: how many, and the calls and cost they carry in the window.
fn impact(rows: &[&Row], traffic: bool) -> Value {
    let failing: Vec<&&Row> = rows.iter().filter(|r| !failing_measures(r, traffic).is_empty()).collect();
    let calls: u64 = failing.iter().map(|r| r.calls).sum();
    let priced: Vec<f64> = failing.iter().filter_map(|r| r.cost_usd).collect();
    let cost = (!priced.is_empty()).then(|| (priced.iter().sum::<f64>() * 1e6).round() / 1e6);
    let summary = if rows.is_empty() {
        "Nothing registered here".to_string()
    } else if failing.is_empty() {
        "Nothing to fix".to_string()
    } else {
        format!(
            "{} of {} need attention · {} calls in 30 days",
            failing.len(),
            plural(rows.len() as u64, "asset", "assets"),
            thousands(calls)
        )
    };
    json!({"failing_assets": failing.len(), "assets": rows.len(), "calls": calls, "cost_usd": cost, "summary": summary})
}

fn tiles_of(rows: &[&Row], traffic: bool) -> (Vec<Value>, Option<f64>) {
    let owned: Vec<Row> = rows.iter().map(|r| (*r).clone()).collect();
    let h = catalog_health(&owned);
    let ms = [&h.owned, &h.classified, &h.under_policy, &h.used_30d];
    let mut lowest: Option<f64> = None;
    let tiles = MEASURES
        .iter()
        .zip(ms)
        .map(|((key, label), m)| {
            let recorded = m.den > 0 && (traffic || *key != "used_30d");
            if let (true, Some(p)) = (recorded, m.pct) {
                lowest = Some(lowest.map_or(p, |l: f64| l.min(p)));
            }
            json!({"key": key, "label": label, "recorded": recorded, "num": recorded.then_some(m.num), "den": recorded.then_some(m.den),
                   "pct": if recorded { json!(m.pct) } else { Value::Null }})
        })
        .collect();
    (tiles, lowest)
}

fn rollup(req: Request) -> Value {
    let node_id = req.node.clone();
    let now = req.now_s;
    let traffic = req.traffic_shown;
    let ns_of: BTreeMap<String, String> = req
        .registered
        .iter()
        .filter_map(|r| Some((r.reg.asset_id.clone()?, r.namespace_id.clone()?)))
        .collect();
    let registered: Vec<Registered> = req.registered.into_iter().map(|r| r.reg).collect();
    let h = match build(req.nodes) {
        Ok(h) => h,
        Err(e) => return json!({"ok": false, "error": e}),
    };
    let Some(node) = node_id.as_deref().filter(|n| h.contains(n)) else {
        return json!({"ok": false, "error": "unknown_node"});
    };
    let rows = registry_assess(req.observed, registered, now);
    let attributable: Vec<&Row> = rows
        .iter()
        .filter(|r| r.asset_id.as_ref().is_some_and(|a| ns_of.contains_key(a)))
        .collect();
    let shadow = rows.iter().filter(|r| r.status == Status::Shadow).count();
    let kind = h.kind(node).unwrap_or(NodeKind::Org);
    let mut out: Vec<Value> = Vec::new();
    let child_level;
    if kind == NodeKind::Namespace {
        child_level = "asset";
        for r in attributable
            .iter()
            .filter(|r| r.asset_id.as_ref().and_then(|a| ns_of.get(a)).map(String::as_str) == Some(node))
        {
            let fails = failing_measures(r, traffic);
            let sev = match (r.status == Status::Shadow, fails.len()) {
                (_, 0) => "ok",
                (_, 1) => "low",
                (_, 2) => "medium",
                _ => "high",
            };
            out.push(json!({
                "id": r.asset_id, "name": r.name, "level": "asset", "kind": r.kind, "assets": 1,
                "subtitle": format!("{} · {} calls", match r.kind { Kind::Tool => "Tool", Kind::McpServer => "MCP server", Kind::Agent => "Agent" }, thousands(r.calls)),
                "tiles": [], "failing": fails, "severity": sev,
                "impact": impact(&[r], traffic),
            }));
        }
    } else {
        child_level = if kind == NodeKind::Org { "catalog" } else { "namespace" };
        let children: Vec<&str> = h
            .ids()
            .filter(|c| h.parent(c) == Some(node))
            .collect();
        for c in children {
            let under: BTreeSet<&str> = h.namespaces_under(c).into_iter().collect();
            let mine: Vec<&Row> = attributable
                .iter()
                .copied()
                .filter(|r| {
                    r.asset_id
                        .as_ref()
                        .and_then(|a| ns_of.get(a))
                        .is_some_and(|n| under.contains(n.as_str()))
                })
                .collect();
            let (tiles, lowest) = tiles_of(&mine, traffic);
            let sev = if mine.is_empty() {
                "none"
            } else {
                // registered, but no measure could be read (before the governance migration, or no traffic and no owners)
                lowest.map_or("unknown", |p| severity_of_pct(Some(p)))
            };
            let ns_count = under.len() as u64;
            out.push(json!({
                "id": c, "name": h.name(c), "level": h.kind(c).map(|k| k.as_str()),
                "assets": mine.len(), "namespaces": ns_count,
                "subtitle": subtitle(h.kind(c).unwrap_or(NodeKind::Catalog), mine.len() as u64, ns_count),
                "tiles": tiles, "severity": sev, "impact": impact(&mine, traffic),
            }));
        }
    }
    out.sort_by(|a, b| {
        let key = |v: &Value| (
            severity_rank(v["severity"].as_str().unwrap_or("")),
            v["impact"]["failing_assets"].as_u64().unwrap_or(0),
        );
        key(b)
            .cmp(&key(a))
            .then(a["name"].as_str().unwrap_or("").cmp(b["name"].as_str().unwrap_or("")))
    });
    json!({"ok": true, "node": {"id": node, "name": h.name(node), "level": kind.as_str()},
           "child_level": child_level, "rows": out,
           "unattributed": {"shadow": shadow, "traffic": traffic,
                            "note": "Names seen in traffic that nobody registered belong to no catalog, so they are counted only at the organization."}})
}

// ---- registry write decisions ----

fn refuse(code: &str, text: &str) -> Value {
    json!({"ok": true, "allowed": false, "reason": code, "text": text})
}

/// Whether the registry row may be withheld: only a shadow tool or MCP server (the gate withholds by name; agents are
/// not gated by name).
pub fn withhold_decide(kind: &str, status: &str) -> Value {
    match (kind, status) {
        ("tool" | "mcp_server", "shadow") => json!({"ok": true, "allowed": true}),
        ("agent", _) => refuse(
            "kind_not_withholdable",
            "Agents are not gated by name, so there is nothing to withhold. Register the agent and quarantine it instead.",
        ),
        (_, "shadow") => refuse("invalid_kind", "Only a tool or an MCP server can be withheld."),
        _ => refuse(
            "not_shadow",
            "Only a name seen in traffic that nobody registered can be withheld here. A registered one is quarantined from its asset page.",
        ),
    }
}

/// Whether a withheld registration may be released back to shadow: only a quarantined one.
pub fn unwithhold_decide(approval: &str) -> Value {
    if approval == "quarantined" {
        json!({"ok": true, "allowed": true})
    } else {
        refuse("not_withheld", "It is not withheld.")
    }
}

/// Whether a registry row may be retired: an agent with a registration that no traffic called in the window.
pub fn retire_decide(kind: &str, status: &str, has_asset: bool) -> Value {
    if kind != "agent" {
        return refuse("not_agent", "Only an agent is retired here; unregister a tool or MCP server instead.");
    }
    if !has_asset {
        return refuse("no_registration", "It has no registration to retire.");
    }
    if status != "unused" {
        return refuse(
            "not_unused",
            "It was called in the last 30 days, so it is still in use.",
        );
    }
    json!({"ok": true, "allowed": true})
}

/// JSON in, JSON out. Ops: `levels`, `scope`, `lineage` (a node and its ancestors, nearest first), `rollup`, `withhold_decide`, `unwithhold_decide`, `retire_decide`.
pub fn handle(request: &str) -> String {
    let req: Request = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return json!({"ok": false, "error": "invalid_request"}).to_string(),
    };
    let s = |k: &str| {
        req.row
            .as_ref()
            .and_then(|r| r.get(k))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string()
    };
    match req.op.as_str() {
        "levels" => match build(req.nodes) {
            Ok(h) => levels(&h, &req.asset_counts, &req.readable, req.node.as_deref()).to_string(),
            Err(e) => json!({"ok": false, "error": e}).to_string(),
        },
        "scope" => match build(req.nodes) {
            Ok(h) => match req.node.as_deref().filter(|n| h.contains(n)) {
                Some(n) => json!({"ok": true, "node": n, "level": h.kind(n).map(|k| k.as_str()),
                                  "name": h.name(n), "namespaces": h.namespaces_under(n)})
                .to_string(),
                None => json!({"ok": false, "error": "unknown_node"}).to_string(),
            },
            Err(e) => json!({"ok": false, "error": e}).to_string(),
        },
        "lineage" => match build(req.nodes) {
            Ok(h) => match req.node.as_deref().filter(|n| h.contains(n)) {
                Some(n) => json!({"ok": true, "ids": h.lineage(n)}).to_string(),
                None => json!({"ok": false, "error": "unknown_node"}).to_string(),
            },
            Err(e) => json!({"ok": false, "error": e}).to_string(),
        },
        "rollup" => rollup(req).to_string(),
        "withhold_decide" => withhold_decide(&s("kind"), &s("status")).to_string(),
        "unwithhold_decide" => unwithhold_decide(&s("approval")).to_string(),
        "retire_decide" => {
            let has = req
                .row
                .as_ref()
                .and_then(|r| r.get("has_asset"))
                .and_then(Value::as_bool)
                .unwrap_or(false);
            retire_decide(&s("kind"), &s("status"), has).to_string()
        }
        _ => json!({"ok": false, "error": "unknown_op"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn world() -> Value {
        json!([
            {"id": "org_default", "name": "Org"},
            {"id": "cat_a", "parent": "org_default", "name": "Alpha"},
            {"id": "cat_b", "parent": "org_default", "name": "Beta"},
            {"id": "ns_a1", "parent": "cat_a", "name": "One"},
            {"id": "ns_a2", "parent": "cat_a", "name": "Two"},
            {"id": "ns_b1", "parent": "cat_b", "name": "Three"},
        ])
    }

    fn call(v: Value) -> Value {
        serde_json::from_str(&handle(&v.to_string())).unwrap()
    }

    #[test]
    fn subtitle_counts_and_pluralises() {
        assert_eq!(subtitle(NodeKind::Org, 12, 3), "12 assets in 3 namespaces");
        assert_eq!(subtitle(NodeKind::Catalog, 1, 1), "1 asset in 1 namespace");
        assert_eq!(subtitle(NodeKind::Catalog, 0, 2), "No assets in 2 namespaces");
        assert_eq!(subtitle(NodeKind::Org, 0, 0), "No namespaces yet");
        assert_eq!(subtitle(NodeKind::Namespace, 4, 1), "4 assets");
        assert_eq!(subtitle(NodeKind::Namespace, 0, 1), "No assets yet");
    }

    #[test]
    fn levels_lists_each_level_with_counts_and_the_selected_path() {
        let out = call(json!({"op": "levels", "nodes": world(), "node": "ns_a2",
                              "asset_counts": {"ns_a1": 5, "ns_a2": 2, "ns_b1": 5}}));
        let lv = out["levels"].as_array().unwrap();
        assert_eq!(lv.len(), 3);
        assert_eq!(lv[0]["nodes"][0]["subtitle"], "12 assets in 3 namespaces");
        assert_eq!(lv[1]["nodes"][0]["name"], "Alpha");
        assert_eq!(lv[1]["nodes"][0]["subtitle"], "7 assets in 2 namespaces");
        assert_eq!(lv[2]["nodes"][0]["subtitle"], "5 assets");
        assert_eq!(out["selected"], "ns_a2");
        assert_eq!(out["path"].as_array().unwrap().len(), 3);
        assert_eq!(out["path"][0]["level"], "org");
        assert_eq!(out["default"], "org_default");
    }

    #[test]
    fn levels_counts_only_readable_schemas_and_defaults_the_selection() {
        let out = call(json!({"op": "levels", "nodes": world(), "node": "ns_nope", "readable": ["ns_a1"],
                              "asset_counts": {"ns_a1": 5, "ns_b1": 9}}));
        assert_eq!(out["selected"], "org_default");
        assert_eq!(out["found"], false);
        let org = &out["levels"][0]["nodes"][0];
        assert_eq!(org["assets"], 5);
        assert_eq!(org["namespaces"], 1);
        let unread = out["levels"][2]["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "ns_b1").unwrap();
        assert_eq!(unread["readable"], false);
        assert_eq!(unread["subtitle"], "Browse only");
    }

    #[test]
    fn levels_refuses_a_broken_hierarchy() {
        let out = call(json!({"op": "levels", "nodes": [{"id": "cat_a", "parent": "org_x", "name": "A"}]}));
        assert_eq!(out["ok"], false);
        assert_eq!(out["error"], "bad_parent");
        assert_eq!(call(json!({"op": "zzz"}))["error"], "unknown_op");
        assert!(handle("not json").contains("invalid_request"));
    }

    #[test]
    fn scope_lists_the_schemas_under_a_node() {
        let out = call(json!({"op": "scope", "nodes": world(), "node": "cat_a"}));
        assert_eq!(out["namespaces"], json!(["ns_a1", "ns_a2"]));
        assert_eq!(out["level"], "catalog");
        assert_eq!(call(json!({"op": "scope", "nodes": world(), "node": "org_default"}))["namespaces"].as_array().unwrap().len(), 3);
        assert_eq!(call(json!({"op": "scope", "nodes": world(), "node": "ns_b1"}))["namespaces"], json!(["ns_b1"]));
        assert_eq!(call(json!({"op": "scope", "nodes": world(), "node": "cat_zz"}))["error"], "unknown_node");
    }

    #[test]
    fn lineage_lists_the_node_and_its_ancestors() {
        let out = call(json!({"op": "lineage", "nodes": world(), "node": "ns_a1"}));
        assert_eq!(out["ids"], json!(["ns_a1", "cat_a", "org_default"]));
        assert_eq!(call(json!({"op": "lineage", "nodes": world(), "node": "zz"}))["error"], "unknown_node");
    }

    #[test]
    fn severity_bands() {
        assert_eq!(severity_of_pct(None), "none");
        assert_eq!(severity_of_pct(Some(49.9)), "high");
        assert_eq!(severity_of_pct(Some(50.0)), "medium");
        assert_eq!(severity_of_pct(Some(79.9)), "medium");
        assert_eq!(severity_of_pct(Some(80.0)), "low");
        assert_eq!(severity_of_pct(Some(99.9)), "low");
        assert_eq!(severity_of_pct(Some(100.0)), "ok");
    }

    fn reg(name: &str, ns: &str, owner: Option<&str>, risk: Option<&str>) -> Value {
        json!({"kind": "tool", "name": name, "asset_id": format!("asset_{name}"), "namespace_id": ns,
               "owner": owner, "approval": "approved", "risk_class": risk, "governance_known": true})
    }

    fn obs(name: &str, calls: u64) -> Value {
        json!({"kind": "tool", "name": name, "first_seen_s": 100, "last_seen_s": 9_999_000, "calls": calls, "cost_usd": 0.5})
    }

    #[test]
    fn rollup_rows_per_child_with_severity_and_impact() {
        let out = call(json!({"op": "rollup", "nodes": world(), "node": "org_default", "now_s": 10_000_000, "traffic_shown": true,
            "registered": [reg("a", "ns_a1", Some("ana"), Some("low")), reg("b", "ns_a1", None, None),
                           reg("c", "ns_b1", Some("bob"), Some("low"))],
            "observed": [obs("a", 10), obs("b", 30), obs("c", 5), obs("ghost", 99)]}));
        assert_eq!(out["child_level"], "catalog");
        let rows = out["rows"].as_array().unwrap();
        assert_eq!(rows.len(), 2);
        // Alpha has one of two assets owned and classified: 50% -> medium; Beta is all good
        assert_eq!(rows[0]["name"], "Alpha");
        assert_eq!(rows[0]["severity"], "medium");
        assert_eq!(rows[0]["assets"], 2);
        assert_eq!(rows[0]["impact"]["failing_assets"], 1);
        assert_eq!(rows[0]["impact"]["calls"], 30);
        assert_eq!(rows[0]["impact"]["summary"], "1 of 2 assets need attention · 30 calls in 30 days");
        assert_eq!(rows[0]["tiles"][0]["pct"], 50.0);
        assert_eq!(rows[1]["name"], "Beta");
        assert_eq!(rows[1]["severity"], "ok");
        assert_eq!(rows[1]["impact"]["summary"], "Nothing to fix");
        assert_eq!(out["unattributed"]["shadow"], 1);
    }

    #[test]
    fn rollup_of_a_catalog_lists_namespaces_and_an_empty_one_is_none() {
        let out = call(json!({"op": "rollup", "nodes": world(), "node": "cat_a", "now_s": 10_000_000,
            "registered": [reg("a", "ns_a1", Some("ana"), Some("low"))], "observed": [obs("a", 1)]}));
        assert_eq!(out["child_level"], "namespace");
        let rows = out["rows"].as_array().unwrap();
        let two = rows.iter().find(|r| r["name"] == "Two").unwrap();
        assert_eq!(two["severity"], "none");
        assert_eq!(two["impact"]["summary"], "Nothing registered here");
        assert_eq!(rows.iter().find(|r| r["name"] == "One").unwrap()["severity"], "ok");
    }

    #[test]
    fn rollup_of_a_namespace_lists_assets_by_failing_measures() {
        let out = call(json!({"op": "rollup", "nodes": world(), "node": "ns_a1", "now_s": 10_000_000,
            "registered": [reg("a", "ns_a1", Some("ana"), Some("low")), reg("b", "ns_a1", None, None)],
            "observed": [obs("a", 1)], "traffic_shown": true}));
        assert_eq!(out["child_level"], "asset");
        let rows = out["rows"].as_array().unwrap();
        assert_eq!(rows[0]["name"], "b");
        assert_eq!(rows[0]["severity"], "high");
        assert_eq!(rows[0]["failing"], json!(["owned", "classified", "used_30d"]));
        assert_eq!(rows[1]["severity"], "ok");
    }

    #[test]
    fn rollup_without_traffic_does_not_call_unused_a_failure() {
        let out = call(json!({"op": "rollup", "nodes": world(), "node": "cat_a", "now_s": 10_000_000,
            "registered": [reg("a", "ns_a1", Some("ana"), Some("low"))], "observed": [], "traffic_shown": false}));
        let one = out["rows"].as_array().unwrap().iter().find(|r| r["name"] == "One").unwrap();
        assert_eq!(one["severity"], "ok");
        assert_eq!(one["tiles"][3]["recorded"], false);
        assert_eq!(one["impact"]["summary"], "Nothing to fix");
    }

    #[test]
    fn rollup_says_unknown_when_no_measure_could_be_read() {
        let out = call(json!({"op": "rollup", "nodes": world(), "node": "cat_a", "now_s": 10_000_000,
            "registered": [{"kind": "agent", "name": "x", "asset_id": "asset_x", "namespace_id": "ns_a1", "owner_known": false, "governance_known": false}], "observed": []}));
        let one = out["rows"].as_array().unwrap().iter().find(|r| r["name"] == "One").unwrap();
        assert_eq!(one["assets"], 1);
        assert_eq!(one["severity"], "unknown");
    }

    #[test]
    fn rollup_refuses_an_unknown_node() {
        assert_eq!(call(json!({"op": "rollup", "nodes": world(), "node": "cat_x"}))["error"], "unknown_node");
    }

    #[test]
    fn withhold_applies_to_shadow_tools_and_servers_only() {
        assert_eq!(withhold_decide("tool", "shadow")["allowed"], true);
        assert_eq!(withhold_decide("mcp_server", "shadow")["allowed"], true);
        assert_eq!(withhold_decide("agent", "shadow")["reason"], "kind_not_withholdable");
        assert_eq!(withhold_decide("tool", "registered")["reason"], "not_shadow");
        assert_eq!(unwithhold_decide("quarantined")["allowed"], true);
        assert_eq!(unwithhold_decide("approved")["reason"], "not_withheld");
    }

    #[test]
    fn retire_applies_to_unused_registered_agents_only() {
        assert_eq!(retire_decide("agent", "unused", true)["allowed"], true);
        assert_eq!(retire_decide("agent", "registered", true)["reason"], "not_unused");
        assert_eq!(retire_decide("agent", "unused", false)["reason"], "no_registration");
        assert_eq!(retire_decide("tool", "unused", true)["reason"], "not_agent");
        let out = call(json!({"op": "retire_decide", "row": {"kind": "agent", "status": "unused", "has_asset": true}}));
        assert_eq!(out["allowed"], true);
    }
}
