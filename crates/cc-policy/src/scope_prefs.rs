//! Per-person scope-tree sidebar preferences (spec docs/superpowers/specs/2026-11-25-scope-tree-sidebar.md).
//!
//! The ONE place that decides what a stored `scope_prefs` document may hold. Python stores and returns the result; it
//! adds no rule. Pure, JSON in and out.
//!
//! Document: `{v: 1, stars: [id], hidden: [key], order: {parent: [id]}, page_order: {group: [name]}, recent: [id]}`.
//! `hidden` keys: `n:<nodeId>`, `g:<tab>|<group>`, `p:<tab>|<page>` (tab is `ws` or `admin`).
//! Visible nodes: `{"ids": [..], "org_id": "..", "children": {parent: [ids]}}` (`children` optional; when given, an
//! `order` list may hold only that parent's children). Anything unknown is dropped silently; only an oversize or
//! non-object input is an error.
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// Limit (see the module doc).
pub const MAX_BYTES: usize = 32 * 1024;
/// Limit (see the module doc).
pub const MAX_STARS: usize = 8;
/// Limit (see the module doc).
pub const MAX_RECENT: usize = 4;
/// Limit (see the module doc).
pub const MAX_HIDDEN: usize = 400;
/// Limit (see the module doc).
pub const MAX_ORDER_PARENTS: usize = 50;
/// Limit (see the module doc).
pub const MAX_ORDER_IDS: usize = 200;
/// Limit (see the module doc).
pub const MAX_PAGE_GROUPS: usize = 10;
/// Limit (see the module doc).
pub const MAX_PAGE_NAMES: usize = 30;
/// Limit (see the module doc).
pub const MAX_NAME: usize = 60;
/// Limit (see the module doc).
pub const MAX_GROUP: usize = 40;

/// The document of a person who saved nothing.
pub fn empty() -> Value {
    json!({"v": 1, "stars": [], "hidden": [], "order": {}, "page_order": {}, "recent": []})
}

fn strings(v: Option<&Value>) -> Vec<String> {
    v.and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect()).unwrap_or_default()
}

fn short_text(s: &str, max: usize) -> bool {
    !s.is_empty() && s.chars().count() <= max && !s.chars().any(char::is_control)
}

fn hidden_key_ok(k: &str, visible: &BTreeSet<String>, org: &str) -> bool {
    if let Some(id) = k.strip_prefix("n:") {
        return id != org && visible.contains(id);
    }
    let (kind, rest) = match (k.strip_prefix("g:"), k.strip_prefix("p:")) {
        (Some(r), _) => ('g', r),
        (_, Some(r)) => ('p', r),
        _ => return false,
    };
    let Some((tab, name)) = rest.split_once('|') else { return false };
    (tab == "ws" || tab == "admin") && short_text(name, if kind == 'g' { MAX_GROUP } else { MAX_NAME })
}

/// The normalized document, or `Err("too_large" | "bad_doc")`.
pub fn normalize(doc: &Value, nodes: &Value) -> Result<Value, &'static str> {
    if doc.to_string().len() > MAX_BYTES { return Err("too_large"); }
    if !doc.is_object() && !doc.is_null() { return Err("bad_doc"); }
    let org = nodes.get("org_id").and_then(Value::as_str).unwrap_or("").to_string();
    let visible: BTreeSet<String> = strings(nodes.get("ids")).into_iter().collect();
    let children: Option<BTreeMap<String, BTreeSet<String>>> = nodes.get("children").and_then(Value::as_object)
        .map(|m| m.iter().map(|(k, v)| (k.clone(), strings(Some(v)).into_iter().collect())).collect());
    let ok_node = |id: &str| visible.contains(id) && id != org;
    let mut out = empty();

    let mut seen = BTreeSet::new();
    let stars: Vec<String> = strings(doc.get("stars")).into_iter().filter(|s| ok_node(s) && seen.insert(s.clone())).take(MAX_STARS).collect();
    out["stars"] = json!(stars);

    let mut seen = BTreeSet::new();
    let hidden: Vec<String> = strings(doc.get("hidden")).into_iter().filter(|k| hidden_key_ok(k, &visible, &org) && seen.insert(k.clone())).take(MAX_HIDDEN).collect();
    out["hidden"] = json!(hidden);

    let mut order = Map::new();
    if let Some(m) = doc.get("order").and_then(Value::as_object) {
        for (parent, list) in m {
            if order.len() >= MAX_ORDER_PARENTS { break; }
            if !visible.contains(parent) { continue; }
            let mut seen = BTreeSet::new();
            let ids: Vec<String> = strings(Some(list)).into_iter()
                .filter(|id| visible.contains(id) && id != &org
                    && children.as_ref().map(|c| c.get(parent).map(|s| s.contains(id)).unwrap_or(false)).unwrap_or(true)
                    && seen.insert(id.clone()))
                .take(MAX_ORDER_IDS).collect();
            if !ids.is_empty() { order.insert(parent.clone(), json!(ids)); }
        }
    }
    out["order"] = Value::Object(order);

    let mut pages = Map::new();
    if let Some(m) = doc.get("page_order").and_then(Value::as_object) {
        for (group, list) in m {
            if pages.len() >= MAX_PAGE_GROUPS { break; }
            if !short_text(group, MAX_GROUP) { continue; }
            let mut seen = BTreeSet::new();
            let names: Vec<String> = strings(Some(list)).into_iter().filter(|n| short_text(n, MAX_NAME) && seen.insert(n.clone())).take(MAX_PAGE_NAMES).collect();
            if !names.is_empty() { pages.insert(group.clone(), json!(names)); }
        }
    }
    out["page_order"] = Value::Object(pages);

    let mut seen = BTreeSet::new();
    let recent: Vec<String> = strings(doc.get("recent")).into_iter().filter(|s| ok_node(s) && seen.insert(s.clone())).take(MAX_RECENT).collect();
    out["recent"] = json!(recent);
    Ok(out)
}

/// `{"doc": .., "nodes": {ids, org_id, children?}}` -> `{"ok": true, "doc": ..}` or `{"ok": false, "error": ..}`.
pub fn normalize_json(input_json: &str) -> String {
    if input_json.len() > MAX_BYTES + 64 * 1024 { return json!({"ok": false, "error": "too_large"}).to_string(); }
    let Ok(v) = serde_json::from_str::<Value>(input_json) else { return json!({"ok": false, "error": "bad_input"}).to_string() };
    let doc = v.get("doc").cloned().unwrap_or(Value::Null);
    match normalize(&doc, v.get("nodes").unwrap_or(&Value::Null)) {
        Ok(d) => json!({"ok": true, "doc": d}).to_string(),
        Err(e) => json!({"ok": false, "error": e}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn nodes() -> Value {
        json!({"org_id": "org_default", "ids": ["org_default", "d1", "d2", "w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8", "w9", "w10"],
               "children": {"org_default": ["d1", "d2"], "d1": ["w1", "w2"], "d2": ["w3"]}})
    }
    fn run(doc: Value) -> Value { normalize(&doc, &nodes()).unwrap() }

    #[test]
    fn empty_and_null_give_the_empty_document() {
        assert_eq!(run(json!({})), empty());
        assert_eq!(run(Value::Null), empty());
    }

    #[test]
    fn stars_are_capped_deduped_visible_and_never_the_org() {
        let o = run(json!({"stars": ["w1", "w1", "org_default", "ghost", "w2", "w3", "w4", "w5", "w6", "w7", "w8", "w9", "w10"]}));
        assert_eq!(o["stars"], json!(["w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8"]));
    }

    #[test]
    fn hidden_keys_follow_the_three_forms() {
        let o = run(json!({"hidden": ["n:w1", "n:w1", "n:org_default", "n:ghost", "g:ws|Observe", "g:billing|Observe", "g:ws|", "p:admin|Members",
            "p:ws|Runs", "p:ws", "x:w1", "w1", 5, "g:ws|a\u{1}b"]}));
        assert_eq!(o["hidden"], json!(["n:w1", "g:ws|Observe", "p:admin|Members", "p:ws|Runs"]));
    }

    #[test]
    fn order_keeps_only_children_dedupes_and_caps() {
        let o = run(json!({"order": {"d1": ["w2", "w1", "w2", "w3", "ghost", "org_default"], "ghost": ["w1"], "org_default": ["d2", "d1"], "d2": []}}));
        assert_eq!(o["order"], json!({"d1": ["w2", "w1"], "org_default": ["d2", "d1"]}));
        // without a children map any visible id is accepted, still capped at 200
        let mut ids: Vec<String> = (0..300).map(|i| format!("n{i}")).collect();
        let n = json!({"org_id": "o", "ids": ids.iter().cloned().chain(["p".to_string()]).collect::<Vec<_>>()});
        ids.insert(0, "n0".into());
        let o = normalize(&json!({"order": {"p": ids}}), &n).unwrap();
        assert_eq!(o["order"]["p"].as_array().unwrap().len(), MAX_ORDER_IDS);
    }

    #[test]
    fn order_parents_are_capped_at_50() {
        let ids: Vec<String> = (0..80).map(|i| format!("n{i:02}")).collect();
        let n = json!({"org_id": "o", "ids": ids});
        let order: Map<String, Value> = ids.iter().map(|i| (i.clone(), json!([ids[0]]))).collect();
        let o = normalize(&json!({"order": order}), &n).unwrap();
        assert_eq!(o["order"].as_object().unwrap().len(), MAX_ORDER_PARENTS);
    }

    #[test]
    fn page_order_limits() {
        let names: Vec<String> = (0..40).map(|i| format!("Page {i}")).collect();
        let mut m = Map::new();
        for g in 0..14 { m.insert(format!("G{g:02}"), json!(names)); }
        m.insert("".into(), json!(["x"]));
        let o = run(json!({"page_order": m}));
        let po = o["page_order"].as_object().unwrap();
        assert_eq!(po.len(), MAX_PAGE_GROUPS);
        assert!(po.values().all(|v| v.as_array().unwrap().len() == MAX_PAGE_NAMES));
        let long = "x".repeat(61);
        let o = run(json!({"page_order": {"Observe": ["Runs", "Runs", long, "Cost"]}}));
        assert_eq!(o["page_order"], json!({"Observe": ["Runs", "Cost"]}));
    }

    #[test]
    fn recent_is_four_distinct_visible_ids() {
        let o = run(json!({"recent": ["w1", "w1", "ghost", "w2", "org_default", "w3", "w4", "w5"]}));
        assert_eq!(o["recent"], json!(["w1", "w2", "w3", "w4"]));
    }

    #[test]
    fn unknown_keys_and_a_wrong_version_are_dropped_to_v1() {
        let o = run(json!({"v": 7, "extra": 1, "stars": ["w1"], "theme": {"a": 1}}));
        assert_eq!(o, json!({"v": 1, "stars": ["w1"], "hidden": [], "order": {}, "page_order": {}, "recent": []}));
    }

    #[test]
    fn wrong_types_are_dropped_not_errors() {
        let o = run(json!({"stars": "w1", "hidden": {"a": 1}, "order": [1], "page_order": 3, "recent": [1, null, "w1"]}));
        assert_eq!(o["recent"], json!(["w1"]));
        assert_eq!(o["stars"], json!([]));
    }

    #[test]
    fn an_oversize_input_is_rejected() {
        let big: Vec<String> = (0..4000).map(|i| format!("ghost-id-{i}")).collect();
        assert_eq!(normalize(&json!({"stars": big}), &nodes()), Err("too_large"));
        assert_eq!(normalize(&json!([1]), &nodes()), Err("bad_doc"));
        let out: Value = serde_json::from_str(&normalize_json(&json!({"doc": {"stars": big}, "nodes": nodes()}).to_string())).unwrap();
        assert_eq!(out["ok"], false);
        assert_eq!(out["error"], "too_large");
    }

    #[test]
    fn normalizing_twice_changes_nothing() {
        let messy = json!({"stars": ["w1", "w1", "ghost", "w2"], "hidden": ["n:w1", "n:org_default", "p:ws|Runs", "bad"],
            "order": {"d1": ["w2", "w1", "w9"], "x": ["w1"]}, "page_order": {"Observe": ["Runs", "Runs"]}, "recent": ["w3", "w3", "w1"], "junk": 1});
        let once = run(messy);
        assert_eq!(run(once.clone()), once);
    }

    #[test]
    fn json_entry_point_round_trips() {
        let out: Value = serde_json::from_str(&normalize_json(&json!({"doc": {"stars": ["w1", "ghost"]}, "nodes": nodes()}).to_string())).unwrap();
        assert_eq!(out["ok"], true);
        assert_eq!(out["doc"]["stars"], json!(["w1"]));
        assert_eq!(serde_json::from_str::<Value>(&normalize_json("nope")).unwrap()["error"], "bad_input");
    }
}
