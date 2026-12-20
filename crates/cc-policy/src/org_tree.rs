//! The organization tree: ONE place that answers what the organization looks like for a viewer and how settings flow
//! down it (spec docs/superpowers/specs/2026-11-23-organization-tree.md, section 4).
//!
//! Pure and clock-free; JSON in, JSON out, like `view_scopes`. Python gathers FACTS (rows from the stores, one query per
//! fact group, never per node) and passes them in; this module decides everything the UI shows: which nodes the viewer
//! may see, counts and status dots, paging and search, the tabs, and for every per-node setting its value, where it comes
//! from (`source`), what it is here (`here`) and whether and why the viewer may change it. No second policy engine:
//! the viewer's levels come from the same facts `view_scopes::resolve` takes, narrowing is the Feature Map rule.
//!
//! Input: `{"facts": {local, org_admin, org: {id, name}, departments: [{id, name, workspaces, metrics}],
//! workspaces: [{id, name, department_id, member, ws_admin}], read_only, permissions: {members, budget, features},
//! data: {people: {ws: n}, issues: {ws: n}, critical: {ws: n}, catalogs: {ws: n}, budget: {ws: {limit_usd, warn_pct,
//! enforce, spent_usd}}, compliance: {...}}, ...tab facts}, "request": {parent, after, limit, q, select, tab}}`.
//! A node the viewer cannot see is absent (never greyed); a request for one is `denied: "level_not_allowed"`.
use crate::features as fm;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// Children are paged by this many unless the request asks for fewer (never more).
pub const PAGE: usize = 50;

/// The seed name every organization starts with: not a name anyone chose.
pub const PLACEHOLDER_NAME: &str = "Organization";
/// What an organization with no chosen name is called on screen.
pub const DEFAULT_LABEL: &str = "Your organization";
/// The one implicit department of a local install (never stored).
pub const LOCAL_DEPARTMENT_ID: &str = "dept_general";
/// What that department is called on screen.
pub const LOCAL_DEPARTMENT_NAME: &str = "General";

/// The name to show for an organization: its own name, or [`DEFAULT_LABEL`] while it is empty or still the seed placeholder.
pub fn org_label(name: &str) -> String {
    let n = name.trim();
    if n.is_empty() || n == PLACEHOLDER_NAME { DEFAULT_LABEL.to_string() } else { n.to_string() }
}

/// Whether the organization has a name somebody chose.
pub fn org_named(name: &str) -> bool { org_label(name) != DEFAULT_LABEL }

/// Validate a new organization name: trimmed, 1 to 80 characters, no control characters. `{"ok": true, "name"}` or
/// `{"ok": false, "error": "empty" | "too_long" | "control_chars"}`.
pub fn org_name_check(name: &str) -> Value {
    let n = name.trim();
    if n.is_empty() { return json!({"ok": false, "error": "empty"}); }
    if n.chars().any(char::is_control) { return json!({"ok": false, "error": "control_chars"}); }
    if n.chars().count() > 80 { return json!({"ok": false, "error": "too_long"}); }
    json!({"ok": true, "name": n})
}

/// [`org_name_check`] over a plain string, as JSON text.
pub fn org_name_check_json(name: &str) -> String { org_name_check(name).to_string() }

fn text<'a>(v: &'a Value, k: &str) -> &'a str { v.get(k).and_then(Value::as_str).unwrap_or("") }
fn flag(v: &Value, k: &str) -> bool { v.get(k).and_then(Value::as_bool).unwrap_or(false) }
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] { v.get(k).and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]) }
fn num(v: &Value, k: &str) -> f64 { v.get(k).and_then(Value::as_f64).unwrap_or(0.0) }
fn count_map(v: &Value, k: &str) -> BTreeMap<String, i64> {
    v.get(k).and_then(Value::as_object).map(|m| m.iter().map(|(a, b)| (a.clone(), b.as_i64().unwrap_or(0))).collect()).unwrap_or_default()
}

#[derive(Clone, Debug)]
struct Node {
    id: String,
    kind: &'static str, // org | department | workspace | catalog | namespace
    name: String,
    parent: Option<String>,
    depth: usize,
    /// A non-selectable ancestor shown only as a breadcrumb (no counts, no siblings).
    crumb: bool,
    ws: Vec<String>, // the workspaces at or below this node that the viewer may see
    dept_id: String, // the department of a workspace
    editable: bool,  // the viewer may change settings at this node (before the per-setting permission and read-only)
}

struct Tree {
    nodes: BTreeMap<String, Node>,
    children: BTreeMap<String, Vec<String>>,
    org_id: String,
}

fn key(n: &Node, nodes: &BTreeMap<String, Node>) -> (String, String) {
    let _ = nodes;
    (n.name.to_lowercase(), n.id.clone())
}

/// Build the visible tree from the facts (visibility is decided here, nowhere else).
fn build(facts: &Value) -> Tree {
    let local = flag(facts, "local");
    let org_admin = flag(facts, "org_admin");
    let org = facts.get("org").cloned().unwrap_or(Value::Null);
    let org_id = if text(&org, "id").is_empty() { "org_default".to_string() } else { text(&org, "id").to_string() };
    let org_name = org_label(text(&org, "name"));
    let wss = list(facts, "workspaces");
    // A local install has one organization, one department and one workspace, none of them stored: the tree is still the real one (organization >
    // department "General" > workspace > agents and workflows), built from the one implicit department and the install's own workspace.
    let general = json!({"id": LOCAL_DEPARTMENT_ID, "name": LOCAL_DEPARTMENT_NAME, "metrics": true,
        "workspaces": wss.iter().map(|w| text(w, "id")).collect::<Vec<_>>()});
    let synthetic: Vec<Value> = if local && list(facts, "departments").is_empty() { vec![general] } else { list(facts, "departments").to_vec() };
    let depts: &[Value] = &synthetic;
    let my_depts: BTreeSet<&str> = depts.iter().filter(|d| org_admin || flag(d, "metrics")).map(|d| text(d, "id")).collect();
    let dept_ws: BTreeSet<&str> = depts.iter().filter(|d| my_depts.contains(text(d, "id")))
        .flat_map(|d| list(d, "workspaces")).filter_map(Value::as_str).collect();
    let ws_dept = |w: &Value| -> String {
        let d = text(w, "department_id");
        if !d.is_empty() { return d.to_string(); }
        depts.iter().find(|d| list(d, "workspaces").iter().any(|x| x.as_str() == Some(text(w, "id")))).map(|d| text(d, "id").to_string()).unwrap_or_default()
    };
    let visible_ws: Vec<&Value> = wss.iter().filter(|w| org_admin || flag(w, "member") || dept_ws.contains(text(w, "id"))).collect();
    let mut t = Tree { nodes: BTreeMap::new(), children: BTreeMap::new(), org_id: org_id.clone() };

    if visible_ws.is_empty() && my_depts.is_empty() && !org_admin { return t; }

    let dept_name: BTreeMap<&str, &str> = depts.iter().map(|d| (text(d, "id"), text(d, "name"))).collect();
    let mut visible_depts: BTreeSet<String> = my_depts.iter().map(|s| s.to_string()).collect();
    let mut crumb_depts: BTreeSet<String> = BTreeSet::new();
    for w in &visible_ws {
        let d = ws_dept(w);
        if !d.is_empty() && !visible_depts.contains(&d) { crumb_depts.insert(d); }
    }
    visible_depts.extend(std::iter::empty());
    let root_ws: Vec<String> = visible_ws.iter().map(|w| text(w, "id").to_string()).collect();
    t.nodes.insert(org_id.clone(), Node { id: org_id.clone(), kind: "org", name: org_name, parent: None, depth: 0, crumb: !org_admin,
        ws: root_ws, dept_id: String::new(), editable: org_admin });
    t.children.insert(String::new(), vec![org_id.clone()]);
    // agents seen with no workspace to place them in (proxy traffic without a workspace token): organization admins only
    let un = count_map(&facts.get("data").cloned().unwrap_or(Value::Null), "agents").get("_unassigned").copied().unwrap_or(0)
        + count_map(&facts.get("data").cloned().unwrap_or(Value::Null), "workflows").get("_unassigned").copied().unwrap_or(0);
    if org_admin && un > 0 {
        let id = "grp:_unassigned:agents".to_string();
        t.nodes.insert(id.clone(), Node { id: id.clone(), kind: "group", name: "Unassigned".to_string(), parent: Some(org_id.clone()), depth: 1, crumb: false,
            ws: vec![], dept_id: String::new(), editable: false });
        t.children.entry(org_id.clone()).or_default().push(id);
    }
    let add_dept = |t: &mut Tree, d: &str, crumb: bool| {
        let ws: Vec<String> = visible_ws.iter().filter(|w| ws_dept(w) == d).map(|w| text(w, "id").to_string()).collect();
        t.nodes.insert(d.to_string(), Node { id: d.to_string(), kind: "department", name: dept_name.get(d).copied().unwrap_or(d).to_string(),
            parent: Some(org_id.clone()), depth: 1, crumb, ws, dept_id: d.to_string(), editable: org_admin || my_depts.contains(d) });
        t.children.entry(org_id.clone()).or_default().push(d.to_string());
    };
    for d in &visible_depts { add_dept(&mut t, d, false); }
    for d in &crumb_depts { add_dept(&mut t, d, true); }
    for w in &visible_ws {
        let d = ws_dept(w);
        let parent = if t.nodes.contains_key(&d) { d.clone() } else { org_id.clone() };
        let depth = t.nodes[&parent].depth + 1;
        let id = text(w, "id").to_string();
        let editable = org_admin || my_depts.contains(d.as_str()) || flag(w, "ws_admin");
        t.nodes.insert(id.clone(), Node { id: id.clone(), kind: "workspace", name: text(w, "name").to_string(), parent: Some(parent.clone()), depth,
            crumb: false, ws: vec![id.clone()], dept_id: d, editable });
        t.children.entry(parent).or_default().push(id);
    }
    let nodes = t.nodes.clone();
    for v in t.children.values_mut() { v.sort_by_key(|i| key(&nodes[i], &nodes)); }
    t
}

fn ancestors(t: &Tree, id: &str) -> Vec<String> {
    let mut out = vec![];
    let mut cur = t.nodes.get(id).and_then(|n| n.parent.clone());
    while let Some(p) = cur { out.push(p.clone()); cur = t.nodes.get(&p).and_then(|n| n.parent.clone()); }
    out.reverse();
    out
}

fn status(level: &str, word: &str, rule: &str) -> Value { json!({"level": level, "word": word, "rule": rule}) }

/// Budget dot for a set of workspaces: the worst of them (`over` > `warn` > `ok`), `none` when none has a budget.
fn budget_status(facts: &Value, ws: &[String]) -> Value {
    let data = facts.get("data").cloned().unwrap_or(Value::Null);
    let b = data.get("budget").cloned().unwrap_or(Value::Null);
    let (mut over, mut warn, mut ok) = (0, 0, 0);
    for w in ws {
        let Some(r) = b.get(w).filter(|r| num(r, "limit_usd") > 0.0) else { continue };
        let (limit, spent) = (num(r, "limit_usd"), num(r, "spent_usd"));
        let warn_pct = if num(r, "warn_pct") > 0.0 { num(r, "warn_pct") } else { 80.0 };
        if spent >= limit { over += 1 } else if spent * 100.0 >= limit * warn_pct { warn += 1 } else { ok += 1 }
    }
    if over > 0 { status("bad", "Budget: over limit", "spend at or above the limit of a workspace below") }
    else if warn > 0 { status("warn", "Budget: near limit", "spend at or above the warning percentage of a workspace below") }
    else if ok > 0 { status("ok", "Budget: within limit", "every budget below is within its limit") }
    else { status("none", "Budget: none set", "no workspace below has a budget") }
}

fn incident_status(facts: &Value, ws: &[String]) -> Value {
    let d = facts.get("data").cloned().unwrap_or(Value::Null);
    let (issues, crit) = (count_map(&d, "issues"), count_map(&d, "critical"));
    let n: i64 = ws.iter().map(|w| issues.get(w).copied().unwrap_or(0)).sum();
    let c: i64 = ws.iter().map(|w| crit.get(w).copied().unwrap_or(0)).sum();
    if c > 0 { status("bad", "Incidents: critical open", "a critical incident is open below") }
    else if n > 0 { status("warn", "Incidents: open", "an incident is open below") }
    else { status("ok", "Incidents: none open", "no open incident below") }
}

fn compliance_status(facts: &Value, node: &Node) -> Value {
    if node.kind != "org" { return status("none", "Compliance: organization level", "compliance is decided for the whole organization") }
    let c = facts.get("data").and_then(|d| d.get("compliance")).cloned().unwrap_or(Value::Null);
    if num(&c, "enabled") <= 0.0 { return status("none", "Compliance: not enabled", "no framework is enabled") }
    if num(&c, "gaps") > 0.0 { status("warn", "Compliance: gaps", "an enabled framework has a control that is not ready") }
    else { status("ok", "Compliance: ready", "every enabled framework is ready") }
}

fn plural(n: i64, one: &str, many: &str) -> String { format!("{n} {}", if n == 1 { one } else { many }) }

fn detail_link(n: &Node) -> String {
    match n.kind {
        "org" => "/account/settings".into(),
        "department" => "/account/departments".into(),
        "workspace" => format!("/account/workspaces/{}", n.id),
        "group" => "/account/agents".into(),
        _ => "/account/catalogs".into(),
    }
}

/// The JSON of one node for the tree call: counts, statuses, links, position among its siblings.
fn node_json(t: &Tree, facts: &Value, n: &Node, pos: usize, set: usize) -> Value {
    let d = facts.get("data").cloned().unwrap_or(Value::Null);
    let (people, issues, runs24) = (count_map(&d, "people"), count_map(&d, "issues"), count_map(&d, "runs24"));
    let kids = t.children.get(&n.id).map(Vec::len).unwrap_or(0);
    // below a workspace: the groups Agents, Workflows and Data (only the ones that hold something)
    let groups = if n.kind == "workspace" { group_counts(&d, &n.id).len() } else { 0 };
    let unassigned = if n.kind == "group" { n.id.split(':').nth(1).map(|w| count_map(&d, "agents").get(w).copied().unwrap_or(0)).unwrap_or(0) as usize } else { 0 };
    let mut out = json!({
        "id": n.id, "kind": n.kind, "name": n.name, "parent_id": n.parent, "depth": n.depth,
        "has_children": kids > 0 || groups > 0 || unassigned > 0, "child_count": kids + groups + unassigned,
        "selectable": !n.crumb && n.kind != "group", "breadcrumb": n.crumb, "posinset": pos, "setsize": set,
        "named": n.kind != "org" || org_named(text(facts.get("org").unwrap_or(&Value::Null), "name")),
        "badges": Value::Null, "status": Value::Null,
        "links": {"detail": detail_link(n), "view": view_context(n)},
    });
    if !n.crumb && n.kind != "group" {
        out["badges"] = json!({"people": n.ws.iter().map(|w| people.get(w).copied().unwrap_or(0)).sum::<i64>(),
                               "workspaces": n.ws.len(), "issues": n.ws.iter().map(|w| issues.get(w).copied().unwrap_or(0)).sum::<i64>(),
                               "runs_24h": n.ws.iter().map(|w| runs24.get(w).copied().unwrap_or(0)).sum::<i64>(),
                               "spend_usd": (n.ws.iter().map(|w| d.get("budget").and_then(|b| b.get(w)).map(|r| num(r, "spent_usd")).unwrap_or(0.0)).sum::<f64>() * 100.0).round() / 100.0});
        out["add"] = json!(add_options(n, facts));
        out["status"] = json!({"budget": budget_status(facts, &n.ws), "compliance": compliance_status(facts, n), "incidents": incident_status(facts, &n.ws)});
    }
    out
}

/// The child a viewer who may change this node can add to it (one valid kind per level) and where the existing flow for it lives:
/// `to` is a page, `tab` a tab of the node itself. Nothing for a viewer who may only look.
fn add_options(n: &Node, facts: &Value) -> Vec<Value> {
    if !n.editable || flag(facts, "read_only") { return vec![]; }
    match n.kind {
        "org" => vec![json!({"kind": "department", "label": "Department", "to": "/account/departments", "tab": ""})],
        "department" => vec![json!({"kind": "workspace", "label": "Workspace", "to": "/account/workspaces", "tab": ""})],
        "workspace" => vec![json!({"kind": "client", "label": "Client", "to": "", "tab": "setup"}), json!({"kind": "application", "label": "Application", "to": "", "tab": "setup"})],
        _ => vec![],
    }
}

fn view_context(n: &Node) -> Value {
    match n.kind {
        "org" => json!({"level": "org", "department": "", "workspace": ""}),
        "department" => json!({"level": "department", "department": n.id, "workspace": ""}),
        "group" => json!({"level": "org", "department": "", "workspace": ""}),
        _ => json!({"level": "workspace", "department": n.dept_id, "workspace": n.ws.first().cloned().unwrap_or_else(|| n.id.clone())}),
    }
}

/// Catalog and namespace children of a workspace (read-only nodes with counts), from facts the caller gathered for
/// exactly the requested parent: `facts.catalog_children: {parent_id: [{id, name, kind, child_count}]}`.
/// The groups under a workspace that hold something: `(slug, label, count)` for Agents, Workflows and Data (its catalogs).
fn group_counts(data: &Value, ws: &str) -> Vec<(&'static str, &'static str, i64)> {
    [("clients", "Clients", "clients"), ("applications", "Applications", "applications"), ("agents", "Agents", "agents"), ("workflows", "Workflows", "workflows"), ("data", "Data", "catalogs")].iter()
        .map(|(slug, label, key)| (*slug, *label, count_map(data, key).get(ws).copied().unwrap_or(0)))
        .filter(|(_, _, n)| *n > 0).collect()
}

/// A dynamic (never stored in the tree) node id is `<prefix>:<workspace>:<rest>`; the workspace part is what decides who may see it.
fn ws_part(id: &str) -> Option<&str> {
    ["grp:", "cat:", "ns:", "agent:", "wf:", "client:", "app:"].iter().find_map(|p| id.strip_prefix(p)).and_then(|r| r.split(':').next())
}

/// "Active" for an agent or workflow: seen in the last 7 days.
fn activity_status(age_s: f64) -> Value {
    if age_s >= 0.0 && age_s <= 7.0 * 86_400.0 { status("ok", "Active: seen in the last 7 days", "the agent made a request in the last 7 days") }
    else { status("none", "Idle: not seen for over 7 days", "no request from this agent in the last 7 days") }
}

/// The incident dot of one agent or workflow: its open incidents (attributed through the runs it took part in) and the guard blocks of the week.
fn leaf_incident_status(item: &Value) -> Value {
    let (n, c, b) = (num(item, "incidents") as i64, num(item, "critical") as i64, num(item, "blocks_7d") as i64);
    if c > 0 { status("bad", "Incidents: critical open", "a critical incident is open on runs this agent took part in") }
    else if n > 0 { status("warn", "Incidents: open", "an incident is open on runs this agent took part in") }
    else if b > 0 { status("warn", "Guard: blocked this week", "the guard blocked a request of this agent in the last 7 days") }
    else { status("ok", "Incidents: none open", "no open incident on runs this agent took part in") }
}

/// The JSON of one item below a workspace (a group, catalog, namespace, agent or workflow) with its place among its siblings.
fn item_json(item: &Value, parent: &str, depth: usize, view: &Value, pos: usize, set: usize) -> Value {
    let kind = match text(item, "kind") { "namespace" => "namespace", "agent" => "agent", "workflow" => "workflow", "client" => "client", "application" => "application", _ => "catalog" };
    let leaf = kind == "agent" || kind == "workflow";
    let setup_leaf = kind == "client" || kind == "application";
    let mut out = json!({"id": text(item, "id"), "kind": kind, "name": text(item, "name"), "parent_id": parent, "depth": depth,
        "has_children": num(item, "child_count") > 0.0, "child_count": num(item, "child_count") as i64, "selectable": leaf,
        "setup_leaf": setup_leaf,
        "breadcrumb": false, "posinset": pos, "setsize": set, "badges": Value::Null, "status": Value::Null,
        "links": {"detail": if leaf || setup_leaf { text(item, "detail").to_string() } else { "/account/catalogs".to_string() }, "view": view}});
    if kind == "client" {
        let age = item.get("age_s").and_then(Value::as_f64).unwrap_or(-1.0);
        out["status"] = json!({"activity": if age < 0.0 { status("none", "Not seen yet: no request from this client", "no request has come in with this client yet") } else { activity_status(age) }});
        out["badges"] = json!({"routed_by": text(item, "routed_by")});
    }
    if kind == "application" {
        let on = text(item, "app_status") != "disabled";
        out["status"] = json!({"activity": if on { status("ok", "Active", "the application is enabled") } else { status("none", "Disabled", "the application is disabled") }});
        out["badges"] = json!({"environment": text(item, "environment"), "client_profile": text(item, "client_profile")});
    }
    if leaf {
        let age = item.get("age_s").and_then(Value::as_f64).unwrap_or(-1.0);
        out["status"] = json!({"activity": activity_status(age), "incidents": leaf_incident_status(item)});
        out["badges"] = json!({"runs": num(item, "runs_7d") as i64, "cost_usd": (num(item, "cost_7d") * 100.0).round() / 100.0,
                               "incidents": num(item, "incidents") as i64, "blocks": num(item, "blocks_7d") as i64});
        // a brand-new agent is marked for a day: it appeared by itself, nobody registered it
        if item.get("first_age_s").and_then(Value::as_f64).map(|a| a >= 0.0 && a < 86_400.0).unwrap_or(false) { out["chip"] = json!("New"); }
    }
    out
}

/// The groups of one workspace as tree nodes (Agents, Workflows, Data), only those that hold something.
fn groups_of(t: &Tree, facts: &Value, ws: &Node, pages: &mut Map<String, Value>) -> Vec<Value> {
    let d = facts.get("data").cloned().unwrap_or(Value::Null);
    let groups = group_counts(&d, &ws.id);
    let set = t.children.get(&ws.id).map(Vec::len).unwrap_or(0) + groups.len();
    let view = view_context(ws);
    let out: Vec<Value> = groups.iter().enumerate().map(|(i, (slug, label, n))| {
        let id = format!("grp:{}:{}", ws.id, slug);
        pages.insert(ws.id.clone(), json!({"total": set, "next": Value::Null}));
        json!({"id": id, "kind": "group", "name": label, "parent_id": ws.id, "depth": ws.depth + 1, "has_children": true, "child_count": n,
               "selectable": false, "breadcrumb": false, "posinset": i + 1, "setsize": set, "badges": {"count": n}, "status": Value::Null,
               "links": {"detail": "/account/catalogs", "view": view}})
    }).collect();
    out
}

/// Children of a dynamic parent (a group, a catalog), one page, from facts the caller gathered for exactly that parent:
/// `facts.catalog_children: {parent_id: [item]}` and `facts.catalog_totals: {parent_id: n}` (the true count, for paging).
fn sub_children(t: &Tree, facts: &Value, parent: &str, after: usize, pages: &mut Map<String, Value>) -> Vec<Value> {
    let kids = facts.get("catalog_children").and_then(|m| m.get(parent)).and_then(Value::as_array).cloned().unwrap_or_default();
    let ws = ws_part(parent).or_else(|| parent.split(':').nth(1)).unwrap_or("");
    let (depth, view) = match t.nodes.get(parent) {
        Some(n) => (n.depth + 1, view_context(n)),
        None => {
            let wsn = t.nodes.get(ws);
            let base = wsn.map(|n| n.depth).unwrap_or(0);
            (base + if parent.starts_with("grp:") { 2 } else { 3 }, wsn.map(view_context).unwrap_or(json!({"level": "org", "department": "", "workspace": ""})))
        }
    };
    let total = facts.get("catalog_totals").and_then(|m| m.get(parent)).and_then(Value::as_u64).map(|n| n as usize).unwrap_or(after + kids.len()).max(after + kids.len());
    pages.insert(parent.to_string(), json!({"total": total, "next": if after + kids.len() < total { json!((after + kids.len()).to_string()) } else { Value::Null }}));
    kids.iter().enumerate().map(|(i, k)| item_json(k, parent, depth, &view, after + i + 1, total)).collect()
}

fn page_of(t: &Tree, facts: &Value, parent: &str, after: usize, limit: usize, out: &mut Vec<Value>, pages: &mut Map<String, Value>) {
    let ids = t.children.get(parent).cloned().unwrap_or_default();
    let total = ids.len();
    let end = (after + limit).min(total);
    for (i, id) in ids[after.min(total)..end].iter().enumerate() {
        out.push(node_json(t, facts, &t.nodes[id], after + i + 1, total));
    }
    pages.insert(parent.to_string(), json!({"total": total, "next": if end < total { json!(end.to_string()) } else { Value::Null }}));
}

fn announce(t: &Tree, facts: &Value, n: &Node) -> String {
    let j = node_json(t, facts, n, 1, 1);
    let kind = match n.kind { "org" => "organization", k => k };
    if n.kind == "agent" || n.kind == "workflow" {
        let runs = facts.get("leaf").map(|l| num(l, "runs_7d") as i64).unwrap_or(0);
        return format!("{}, {}, {}", n.name, kind, plural(runs, "run this week", "runs this week"));
    }
    if n.kind == "workspace" { format!("{}, {}, {}", n.name, kind, plural(j["badges"]["people"].as_i64().unwrap_or(0), "person", "people")) }
    else { format!("{}, {}, {}", n.name, kind, plural(n.ws.len() as i64, "workspace", "workspaces")) }
}

fn tabs_for(n: &Node) -> Vec<Value> {
    if n.kind == "agent" || n.kind == "workflow" { return vec![json!({"key": "overview", "label": "Overview", "loaded": false})]; }
    // Monitor is the Control tower roll-up of THIS node: offered where the viewer administers the node (organization admin: every level;
    // department admin: their department and below; workspace admin: their workspace). Cost (spend, budget, models) holds the former
    // Budget tab and is offered wherever the node is visible.
    let all = [("overview", "Overview"), ("setup", "Setup"), ("members", "Members and roles"), ("monitor", "Monitor"), ("cost", "Cost"), ("features", "Features"), ("connectors", "Connectors"), ("compliance", "Compliance")];
    all.iter().filter(|(k, _)| *k != "monitor" || (n.editable && matches!(n.kind, "org" | "department" | "workspace")))
        .filter(|(k, _)| *k != "setup" || n.kind == "workspace")
        .map(|(k, l)| json!({"key": k, "label": l, "loaded": false})).filter(|_| n.kind != "namespace").collect()
}

fn denied(code: &str, tree_viewer: Value) -> Value {
    json!({"ok": true, "denied": code, "nodes": [], "path": [], "selected": Value::Null, "tabs": [], "viewer": tree_viewer})
}

fn viewer_json(t: &Tree, facts: &Value) -> Value {
    let depts: Vec<&str> = t.nodes.values().filter(|n| n.kind == "department" && !n.crumb).map(|n| n.id.as_str()).collect();
    let wss: Vec<&str> = t.nodes.values().filter(|n| n.kind == "workspace").map(|n| n.id.as_str()).collect();
    let mut levels = vec![];
    if flag(facts, "org_admin") { levels.push("org"); }
    if !depts.is_empty() { levels.push("department"); }
    if !wss.is_empty() { levels.push("workspace"); }
    json!({"levels": levels, "departments": depts, "workspaces": wss, "org_wide": flag(facts, "org_admin"),
           "single_node": false, "placeholder": flag(facts, "local"), "read_only": flag(facts, "read_only"), "org_id": t.org_id})
}

/// The nodes the viewer may open (breadcrumb-only ancestors and groups excluded), the organization id and each node's
/// openable children: the input `scope_prefs::normalize` needs. `{"ids": [..], "org_id": "..", "children": {parent: [ids]}}`.
pub fn visible_nodes(facts: &Value) -> Value {
    let t = build(facts);
    let open = |id: &String| t.nodes.get(id).map(|n| !n.crumb && n.kind != "group").unwrap_or(false);
    let ids: Vec<&String> = t.nodes.keys().filter(|i| open(i)).collect();
    let children: Map<String, Value> = t.children.iter().filter(|(p, _)| open(p))
        .map(|(p, c)| (p.clone(), json!(c.iter().filter(|i| open(i)).collect::<Vec<_>>()))).collect();
    json!({"ids": ids, "org_id": t.org_id, "children": children})
}

/// [`visible_nodes`] over a JSON string of facts.
pub fn visible_nodes_json(facts_json: &str) -> String {
    match serde_json::from_str::<Value>(facts_json) {
        Ok(v) => visible_nodes(&v).to_string(),
        Err(_) => json!({"ids": [], "org_id": "", "children": {}}).to_string(),
    }
}

/// The one entry point: the tree page, a children page, a search, a selection or a tab, by the request.
pub fn tree(input: &Value) -> Value {
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let req = input.get("request").cloned().unwrap_or(Value::Null);
    let t = build(&facts);
    let viewer = viewer_json(&t, &facts);
    if t.nodes.is_empty() { return denied("level_not_allowed", viewer); }
    let limit = (req.get("limit").and_then(Value::as_u64).unwrap_or(PAGE as u64) as usize).clamp(1, PAGE);
    let after: usize = text(&req, "after").parse().unwrap_or(0);
    let parent = text(&req, "parent");
    let q = text(&req, "q").trim().to_lowercase();
    let select = text(&req, "select");
    // the old Budget tab is the Cost tab now: a link with `tab=budget` still opens it
    let tab = match text(&req, "tab") { "budget" => "cost", other => other };

    // a requested node: visible or denied (an org admin may learn a node does not exist; nobody else learns anything)
    let wanted = if !select.is_empty() { select } else { parent };
    let known = |id: &str| -> bool {
        // a dynamic id (`grp:`, `cat:`, `ns:`, `agent:`, `wf:` + workspace) is known only when its workspace is a visible node; the
        // `_unassigned` pseudo-workspace only when the viewer holds the Unassigned group (organization admins)
        t.nodes.contains_key(id) || ws_part(id).map(|w| t.nodes.get(w).map(|n| !n.crumb && n.kind == "workspace").unwrap_or(false)
            || (w == "_unassigned" && t.nodes.contains_key("grp:_unassigned:agents"))).unwrap_or(false)
    };
    if !wanted.is_empty() && !known(wanted) {
        let code = if flag(&facts, "org_admin") { "unknown_node" } else { "level_not_allowed" };
        return denied(code, viewer);
    }
    let root = t.org_id.clone();
    let mut out = json!({"ok": true, "denied": Value::Null, "viewer": viewer, "notes": []});
    let mut nodes: Vec<Value> = vec![];
    let mut pages = Map::new();

    if !q.is_empty() {
        // search: matches plus their ancestor path, in one call
        let mut hits: Vec<&Node> = t.nodes.values().filter(|n| !n.crumb && n.kind != "org" && n.name.to_lowercase().contains(&q)).collect();
        hits.sort_by_key(|n| (n.name.to_lowercase(), n.id.clone()));
        let total = hits.len();
        hits.truncate(limit);
        let mut seen = BTreeSet::new();
        let mut expand = vec![];
        for h in &hits {
            for a in ancestors(&t, &h.id).into_iter().chain(std::iter::once(h.id.clone())) {
                if seen.insert(a.clone()) {
                    let sib = t.children.get(t.nodes[&a].parent.as_deref().unwrap_or("")).cloned().unwrap_or_default();
                    let pos = sib.iter().position(|x| *x == a).map(|p| p + 1).unwrap_or(1);
                    let mut j = node_json(&t, &facts, &t.nodes[&a], pos, sib.len());
                    j["match"] = json!(a == h.id);
                    nodes.push(j);
                    if a != h.id { expand.push(a); }
                }
            }
        }
        nodes.sort_by_key(|j| (j["depth"].as_u64().unwrap_or(0), j["name"].as_str().unwrap_or("").to_lowercase()));
        out["nodes"] = json!(nodes);
        out["matches"] = json!({"q": q, "total": total, "shown": hits.len(), "expand": expand});
        return out;
    }

    if !parent.is_empty() && select.is_empty() {
        // children of one node (load on expand, load more)
        match t.nodes.get(parent) {
            Some(pn) if pn.kind == "group" => nodes.extend(sub_children(&t, &facts, parent, after, &mut pages)),
            Some(pn) => {
                page_of(&t, &facts, parent, after, limit, &mut nodes, &mut pages);
                if pn.kind == "workspace" && after == 0 { nodes.extend(groups_of(&t, &facts, pn, &mut pages)); }
            }
            None => nodes.extend(sub_children(&t, &facts, parent, after, &mut pages)),
        }
        out["nodes"] = json!(nodes);
        out["pages"] = Value::Object(pages);
        return out;
    }

    // first screen: root + its first page, plus every node on the path to the selection with its first page
    let is_leaf = select.starts_with("agent:") || select.starts_with("wf:");
    let sel_id = if select.is_empty() { root.clone() } else { select.to_string() };
    let sel = t.nodes.get(&sel_id).cloned();
    if !select.is_empty() && sel.as_ref().map(|n| n.crumb).unwrap_or(false) { return denied("level_not_allowed", out["viewer"].clone()); }
    // a selected agent or workflow: a synthetic leaf node under its group, from the one fact `leaf` the caller gathered for it
    let mut crumbs: Vec<Value> = vec![];
    let mut path: Vec<String>;
    let sel_node: Node;
    let root_node = &t.nodes[&root];
    nodes.push(node_json(&t, &facts, root_node, 1, 1));
    if is_leaf {
        let Some(leaf) = facts.get("leaf").filter(|l| text(l, "id") == select) else {
            return denied(if flag(&facts, "org_admin") { "unknown_node" } else { "level_not_allowed" }, out["viewer"].clone());
        };
        let w = ws_part(select).unwrap_or("");
        let slug = if select.starts_with("agent:") { "agents" } else { "workflows" };
        let gid = format!("grp:{w}:{slug}");
        let anchor = if w == "_unassigned" { gid.clone() } else { w.to_string() };
        path = ancestors(&t, &anchor);
        path.push(anchor.clone());
        let base = t.nodes[&anchor].clone();
        let mut group_depth = base.depth;
        if w != "_unassigned" {
            nodes.extend(groups_of(&t, &facts, &base, &mut pages));
            group_depth = base.depth + 1;
        }
        crumbs = path.iter().map(|i| { let n = &t.nodes[i]; json!({"id": n.id, "name": n.name, "kind": n.kind, "selectable": !n.crumb && n.kind != "group"}) }).collect();
        if w != "_unassigned" { crumbs.push(json!({"id": gid, "name": if slug == "agents" { "Agents" } else { "Workflows" }, "kind": "group", "selectable": false})); path.push(gid.clone()); }
        let view = view_context(&base);
        for id in path.iter().filter(|i| t.children.contains_key(i.as_str())) {
            let mut page = vec![];
            page_of(&t, &facts, id, 0, limit, &mut page, &mut pages);
            for j in page { if !nodes.iter().any(|x| x["id"] == j["id"]) { nodes.push(j); } }
        }
        for j in sub_children(&t, &facts, &gid, 0, &mut pages) { if !nodes.iter().any(|x| x["id"] == j["id"]) { nodes.push(j); } }
        let me = item_json(leaf, &gid, group_depth + 1, &view, 1, 1);
        if !nodes.iter().any(|x| x["id"] == me["id"]) { nodes.push(me); }
        path.push(select.to_string());
        sel_node = Node { id: select.to_string(), kind: if slug == "agents" { "agent" } else { "workflow" }, name: text(leaf, "name").to_string(),
            parent: Some(gid), depth: group_depth + 1, crumb: false, ws: if w == "_unassigned" { vec![] } else { vec![w.to_string()] }, dept_id: base.dept_id.clone(), editable: false };
    } else {
        // no selection named (or the root is only a breadcrumb): the highest selectable node
        let found = sel.filter(|n| !n.crumb && n.kind != "group").or_else(|| {
            t.nodes.values().filter(|n| !n.crumb && n.kind != "group").min_by_key(|n| (n.depth, n.name.to_lowercase(), n.id.clone())).cloned()
        });
        let Some(n) = found else { return denied("level_not_allowed", out["viewer"].clone()) };
        sel_node = n;
        path = ancestors(&t, &sel_node.id);
        path.push(sel_node.id.clone());
        for id in &path {
            if t.children.contains_key(id.as_str()) {
                let mut page = vec![];
                page_of(&t, &facts, id, 0, limit, &mut page, &mut pages);
                for j in page { if !nodes.iter().any(|x| x["id"] == j["id"]) { nodes.push(j); } }
            }
        }
        if sel_node.kind == "workspace" { nodes.extend(groups_of(&t, &facts, &sel_node, &mut pages)); }
        crumbs = path.iter().map(|i| { let n = &t.nodes[i]; json!({"id": n.id, "name": n.name, "kind": n.kind, "selectable": !n.crumb}) }).collect();
    }
    out["nodes"] = json!(nodes);
    out["pages"] = Value::Object(pages);
    out["path"] = json!(path);
    let leaf_sel = sel_node.kind == "agent" || sel_node.kind == "workflow";
    out["selected"] = json!({"id": sel_node.id, "kind": sel_node.kind, "level": view_context(&sel_node)["level"], "name": sel_node.name,
        "breadcrumb": crumbs, "view_as_context": view_context(&sel_node), "announce": announce(&t, &facts, &sel_node),
        "editable": sel_node.editable && !flag(&facts, "read_only"),
        "links": {"detail": if leaf_sel { facts.get("leaf").map(|l| text(l, "detail").to_string()).unwrap_or_default() } else { detail_link(&sel_node) }},
        "named": sel_node.kind != "org" || org_named(text(facts.get("org").unwrap_or(&Value::Null), "name")),
        "can_rename": sel_node.kind == "org" && flag(&facts, "org_admin") && !flag(&facts, "read_only")});
    out["tabs"] = json!(tabs_for(&sel_node));
    if tab == "monitor" && !out["tabs"].as_array().map(|a| a.iter().any(|x| x["key"] == "monitor")).unwrap_or(false) {
        return denied("level_not_allowed", viewer);
    }
    if !tab.is_empty() {
        out["tab"] = tab_json(&t, &facts, &sel_node, tab);
    }
    out
}

/// [`tree`] over a JSON string; a bad input is `{"ok": false, "error": "bad_input"}`.
pub fn tree_json(input_json: &str) -> String {
    match serde_json::from_str::<Value>(input_json) {
        Ok(v) => tree(&v).to_string(),
        Err(_) => json!({"ok": false, "error": "bad_input"}).to_string(),
    }
}

// ---- tabs -------------------------------------------------------------------------------------------------------

fn level_word(kind: &str) -> &'static str {
    match kind { "org" => "Organization", "department" => "Department", "workspace" => "Workspace", _ => "Catalog" }
}

fn permission(facts: &Value, name: &str) -> bool {
    facts.get("permissions").and_then(|p| p.get(name)).and_then(Value::as_bool).unwrap_or(true)
}

/// Whether the viewer administers the department of this workspace (or department) node (the `metrics` fact is the department admin's own).
fn dept_admin_over(facts: &Value, n: &Node) -> bool {
    matches!(n.kind, "workspace" | "department") && !n.dept_id.is_empty()
        && list(facts, "departments").iter().any(|d| text(d, "id") == n.dept_id && flag(d, "metrics"))
}

/// May the viewer change a setting of this kind at this node, and if not, why not (one rule for every tab).
fn edit_right(facts: &Value, node: &Node, perm: &str) -> (bool, String, &'static str) {
    if flag(facts, "read_only") { return (false, "Preview: nothing can be changed while you view as another role.".into(), "view_as_read_only"); }
    if !node.editable { return (false, format!("You may look at this {}, not change it.", level_word(node.kind).to_lowercase()), "read_only"); }
    if matches!(perm, "budget" | "features") && !flag(facts, "org_admin") {
        // a department admin edits budgets and feature switches of their own department and its workspaces, never above that level
        // (the server decides the same with `delegated.department.policy`); a workspace admin and every other level look only
        return if dept_admin_over(facts, node) { (true, String::new(), "") }
            else { (false, "Only an organization admin, or the admin of this workspace's department, may change this.".into(), "above_level") };
    }
    if !permission(facts, perm) { return (false, "Your role does not include this permission.".into(), "role_lacks"); }
    (true, String::new(), "")
}

fn source_json(n: &Node) -> Value { json!({"level": n.kind, "node_id": n.id, "name": n.name}) }

fn tab_json(t: &Tree, facts: &Value, node: &Node, tab: &str) -> Value {
    match tab {
        "overview" if node.kind == "agent" || node.kind == "workflow" => tab_leaf(facts, node),
        "overview" => tab_overview(t, facts, node),
        "setup" if node.kind == "workspace" => tab_setup(facts, node),
        "members" => tab_members(t, facts, node),
        "monitor" => tab_monitor(facts, node),
        "cost" | "budget" => tab_cost(t, facts, node),
        "features" => tab_features(t, facts, node),
        "connectors" => tab_connectors(t, facts, node),
        "compliance" => tab_compliance(t, facts, node),
        _ => json!({"key": tab, "error": "unknown_tab"}),
    }
}

fn tab_overview(t: &Tree, facts: &Value, n: &Node) -> Value {
    let j = node_json(t, facts, n, 1, 1);
    let children: Vec<Value> = t.children.get(&n.id).map(|ids| ids.iter().take(PAGE).enumerate().map(|(i, c)| {
        let cn = &t.nodes[c];
        let cj = node_json(t, facts, cn, i + 1, ids.len());
        json!({"id": cn.id, "kind": cn.kind, "name": cn.name, "badges": cj["badges"], "status": cj["status"], "selectable": !cn.crumb})
    }).collect()).unwrap_or_default();
    let mut facts_rows = vec![
        json!({"label": "Level", "value": level_word(n.kind)}),
        json!({"label": "Workspaces", "value": n.ws.len()}),
        json!({"label": "People (seats)", "value": j["badges"]["people"]}),
        json!({"label": "Open incidents", "value": j["badges"]["issues"]}),
    ];
    if n.kind == "workspace" {
        let d = facts.get("data").cloned().unwrap_or(Value::Null);
        let (a, w) = (count_map(&d, "agents").get(&n.id).copied().unwrap_or(0), count_map(&d, "workflows").get(&n.id).copied().unwrap_or(0));
        facts_rows.push(json!({"label": "Agents", "value": a}));
        facts_rows.push(json!({"label": "Workflows", "value": w}));
    }
    if n.kind == "org" { facts_rows.push(json!({"label": "Departments", "value": t.children.get(&n.id).map(|c| c.iter().filter(|i| t.nodes[*i].kind == "department").count()).unwrap_or(0)})); }
    json!({"key": "overview", "node_id": n.id, "counts": j["badges"], "status": j["status"], "facts": facts_rows, "children": children,
           "children_total": t.children.get(&n.id).map(Vec::len).unwrap_or(0),
           "links": overview_links(facts, n),
           "agents_note": if n.kind == "workspace" && count_map(&facts.get("data").cloned().unwrap_or(Value::Null), "agents").get(&n.id).copied().unwrap_or(0) == 0
               { json!("No agents yet. They appear here automatically when they make their first request.") } else { Value::Null },
           "options": {}})
}

/// The Setup tab of a workspace: the steps that make a workspace ready, in order, each with how many it has (a step is done when it has
/// at least one). Clients first: a workspace is built, then one or more clients are connected, then its applications, agents and projects.
fn tab_setup(facts: &Value, n: &Node) -> Value {
    let d = facts.get("data").cloned().unwrap_or(Value::Null);
    let c = |k: &str| count_map(&d, k).get(&n.id).copied().unwrap_or(0);
    let steps: Vec<Value> = [
        ("clients", "Clients", "client", "clients", "Connect Claude Code, Codex, the embedded SDK or another client and route it to this workspace."),
        ("applications", "Applications", "application", "applications", "Register what runs against this workspace, with its own credential and limits."),
        ("agents", "Agents", "agent", "agents", "Agents appear by themselves after their first request; register one here to set its owner and tools."),
        ("projects", "Projects", "project", "projects", "Team projects group members and bound catalogs."),
    ].iter().map(|(key, label, one, _many, help)| { let count = c(key); json!({"key": key, "label": label, "noun": one, "count": count, "done": count > 0, "help": help}) }).collect();
    let done = steps.iter().filter(|s| s["done"] == true).count();
    let (can, _why, _code) = edit_right(facts, n, "members");
    json!({"key": "setup", "node_id": n.id, "workspace_id": n.id, "steps": steps, "done": done, "total": steps.len(), "can_edit": can && n.editable})
}

fn tab_members(_t: &Tree, facts: &Value, n: &Node) -> Value {
    let (can, why, code) = edit_right(facts, n, "members");
    let order = |k: &str| match k { "org" => 0, "department" => 1, "workspace" => 2, _ => 3 };
    let my_rank = order(n.kind);
    let mut rows: Vec<Value> = list(facts, "members").iter().map(|m| {
        let src = m.get("source").cloned().unwrap_or(Value::Null);
        let sk = text(&src, "level");
        let here = if text(&src, "node_id") == n.id { "set_here" } else if order(sk) < my_rank { "inherited" } else { "below" };
        let editable = can && here == "set_here";
        let why_row = if editable { String::new() } else if here == "inherited" { format!("Granted at {}: change it there.", level_word(sk)) }
            else if here == "below" { format!("Granted at a workspace below: change it in {}.", text(&src, "name")) } else { why.clone() };
        json!({"person": text(m, "person"), "display": if text(m, "display").is_empty() { text(m, "person") } else { text(m, "display") },
               "role": text(m, "role"), "role_label": text(m, "role_label"), "level": level_word(sk), "source": src, "here": here,
               "editable": editable, "why": why_row})
    }).collect();
    rows.sort_by_key(|r| (order(r["source"]["level"].as_str().unwrap_or("")), r["display"].as_str().unwrap_or("").to_lowercase()));
    let roles: Vec<Value> = match n.kind {
        "workspace" => vec![json!({"value": "user", "label": "Member"}), json!({"value": "admin", "label": "Workspace admin"})],
        "department" => vec![json!({"value": "department_admin", "label": "Department admin"})],
        _ => vec![json!({"value": "admin", "label": "Organization admin"})],
    };
    json!({"key": "members", "node_id": n.id, "rows": rows, "total": facts.get("members_total").cloned().unwrap_or(json!(rows.len())),
           "editable": can, "why": if can { String::new() } else { why }, "code": code,
           "options": {"roles": roles}, "links": [{"label": "Open Users", "to": "/account/users"}, {"label": "Open Departments", "to": "/account/departments"}]})
}

fn money(v: f64) -> f64 { (v * 100.0).round() / 100.0 }

fn tab_cost(t: &Tree, facts: &Value, n: &Node) -> Value {
    let data = facts.get("data").cloned().unwrap_or(Value::Null);
    let b = data.get("budget").cloned().unwrap_or(Value::Null);
    let (can, why, code) = edit_right(facts, n, "budget");
    let row = |w: &str| -> Value {
        let r = b.get(w).cloned().unwrap_or(Value::Null);
        let name = t.nodes.get(w).map(|x| x.name.clone()).unwrap_or_else(|| w.to_string());
        if num(&r, "limit_usd") <= 0.0 { return json!({"id": w, "name": name, "limit_usd": Value::Null, "spent_usd": money(num(&r, "spent_usd")), "status": budget_status(facts, &[w.to_string()])}); }
        let (limit, spent) = (num(&r, "limit_usd"), num(&r, "spent_usd"));
        json!({"id": w, "name": name, "limit_usd": limit, "warn_pct": num(&r, "warn_pct") as i64, "enforce": text(&r, "enforce"), "spent_usd": money(spent),
               "headroom_usd": money(limit - spent), "status": budget_status(facts, &[w.to_string()])})
    };
    let children: Vec<Value> = n.ws.iter().take(200).map(|w| row(w)).collect();
    let budgeted: Vec<&Value> = children.iter().filter(|c| !c["limit_usd"].is_null()).collect();
    let sum: f64 = budgeted.iter().map(|c| c["limit_usd"].as_f64().unwrap_or(0.0)).sum();
    let spent: f64 = n.ws.iter().map(|w| num(&b.get(w).cloned().unwrap_or(Value::Null), "spent_usd")).sum();
    let full_page = if n.kind == "workspace" { format!("/account/cost/w/{}?looking=workspace", n.id) } else { format!("/account/cost?looking={}", n.kind) };
    let mut out = json!({"key": "cost", "node_id": n.id, "level": n.kind, "period": "month",
        "options": {"enforce": [{"value": "warn", "label": "Warn only"}, {"value": "block", "label": "Block requests"}]},
        "links": [{"label": if n.kind == "workspace" { "Open full page: Cost for this workspace" } else { "Open full page: Organization cost and budgets" }, "to": full_page}]});
    out["models"] = cost_models(facts, n);
    if n.kind == "workspace" {
        let mine = row(&n.id);
        let has = !mine["limit_usd"].is_null();
        let setting = json!({"key": "budget.limit", "label": "Monthly limit (USD)", "value": mine["limit_usd"],
            "source": if has { source_json(n) } else { Value::Null }, "here": if has { "set_here" } else { "inherited" },
            "narrowing": false, "editable": can, "why": if can { String::new() } else { why.clone() }, "code": code});
        out["settings"] = json!([setting]);
        out["current"] = mine;
        out["period"] = json!("month");
        out["write"] = json!({"put": format!("/api/account/budgets/{}", n.id), "delete": format!("/api/account/budgets/{}", n.id)});
    } else {
        let note = if n.kind == "department" { "Derived from the workspaces below: the sum of their limits. The department budget below caps their spend." }
            else { "Derived from the workspaces below: the sum of their limits. An organization cap is not available; set a limit on a workspace or a department." };
        if n.kind == "department" { out["department_budget"] = department_budget(facts, n, &children, spent); }
        out["settings"] = json!([{"key": "budget.limit", "label": "Limit (derived)", "value": if budgeted.is_empty() { Value::Null } else { json!(money(sum)) },
            "source": source_json(n), "here": "not_overridable", "narrowing": false, "editable": false, "why": note, "code": "derived"}]);
        out["derived"] = json!({"limit_usd": if budgeted.is_empty() { Value::Null } else { json!(money(sum)) }, "spent_usd": money(spent),
            "budgeted": budgeted.len(), "unbudgeted": children.len() - budgeted.len(), "status": budget_status(facts, &n.ws)});
        out["children"] = json!(children);
        out["children_total"] = json!(n.ws.len());
        if n.kind == "org" {
            // the departments underneath: each the sum of its own workspaces (a department has no cap of its own)
            let mut deps: Vec<&Node> = t.nodes.values().filter(|d| d.kind == "department" && !d.crumb).collect();
            deps.sort_by_key(|d| key(d, &t.nodes));
            out["departments"] = json!(deps.iter().map(|d| {
                let (mut limit, mut spent, mut budgeted) = (0.0, 0.0, 0);
                for w in &d.ws {
                    let r = b.get(w).cloned().unwrap_or(Value::Null);
                    spent += num(&r, "spent_usd");
                    if num(&r, "limit_usd") > 0.0 { limit += num(&r, "limit_usd"); budgeted += 1; }
                }
                let dl = facts.get("data").and_then(|x| x.get("department_budget")).and_then(|m| m.get(&d.id)).map(|r| num(r, "limit_usd")).unwrap_or(0.0);
                json!({"id": d.id, "name": d.name, "workspaces": d.ws.len(), "budgeted": budgeted,
                       "limit_usd": if budgeted > 0 { json!(money(limit)) } else { Value::Null }, "spent_usd": money(spent),
                       "department_limit_usd": if dl > 0.0 { json!(money(dl)) } else { Value::Null },
                       "status": budget_status(facts, &d.ws)})
            }).collect::<Vec<_>>());
        }
    }
    out
}

/// The budget of a department node (`facts.data.department_budget[dept]`: `{limit_usd, warn_pct, enforce}`): the figures
/// (`scope_ladders::department_budget_status` over its workspaces), whether this viewer may change it (organization
/// admins only: a department admin looks, never raises their own department's cap) and the write routes.
fn department_budget(facts: &Value, n: &Node, children: &[Value], spent: f64) -> Value {
    let stored = facts.get("data").and_then(|d| d.get("department_budget")).and_then(|m| m.get(&n.id)).cloned().unwrap_or(Value::Null);
    let ws: Vec<Value> = children.iter().map(|c| json!({"id": c["id"], "limit_usd": c["limit_usd"], "spent_usd": c["spent_usd"]})).collect();
    let mut st = crate::scope_ladders::department_budget_status(&json!({"limit_usd": stored.get("limit_usd").cloned().unwrap_or(Value::Null),
        "warn_pct": stored.get("warn_pct").cloned().unwrap_or(Value::Null), "enforce": stored.get("enforce").cloned().unwrap_or(Value::Null),
        "spent_usd": spent, "workspaces": ws}));
    let (can, why, code) = if flag(facts, "read_only") { (false, "Preview: nothing can be changed while you view as another role.".to_string(), "view_as_read_only") }
        else if !n.editable { (false, "You may look at this department, not change it.".to_string(), "read_only") }
        else if !flag(facts, "org_admin") { (false, "Only an organization admin may set a department budget.".to_string(), "above_level") }
        else { (true, String::new(), "") };
    st["warn_pct"] = json!(if num(&stored, "warn_pct") > 0.0 { num(&stored, "warn_pct") as i64 } else { 80 });
    st["enforce"] = json!(if text(&stored, "enforce").is_empty() { "warn" } else { text(&stored, "enforce") });
    st["editable"] = json!(can);
    st["why"] = json!(why);
    st["code"] = json!(code);
    st["write"] = json!({"put": format!("/api/account/department-budgets/{}", n.id), "delete": format!("/api/account/department-budgets/{}", n.id)});
    st
}

/// The models this node's workspaces spent on this month (`facts.cost_models`: `{workspace: [{model, requests, cost_usd}]}`), summed over
/// the node's workspaces, most spend first. A workspace whose figures are withheld (aggregate-only privacy) is named in the note, not summed.
fn cost_models(facts: &Value, n: &Node) -> Value {
    let by_ws = facts.get("cost_models").and_then(Value::as_object);
    let withheld: BTreeSet<&str> = list(facts, "cost_models_withheld").iter().filter_map(Value::as_str).collect();
    let mut sum: BTreeMap<String, (i64, f64)> = BTreeMap::new();
    for w in &n.ws {
        for m in by_ws.and_then(|o| o.get(w)).and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]) {
            let e = sum.entry(text(m, "model").to_string()).or_insert((0, 0.0));
            e.0 += m.get("requests").and_then(Value::as_i64).unwrap_or(0);
            e.1 += num(m, "cost_usd");
        }
    }
    let mut rows: Vec<(String, i64, f64)> = sum.into_iter().map(|(k, (r, c))| (k, r, c)).collect();
    rows.sort_by(|a, b| b.2.partial_cmp(&a.2).unwrap_or(std::cmp::Ordering::Equal).then(a.0.cmp(&b.0)));
    let hidden = n.ws.iter().filter(|w| withheld.contains(w.as_str())).count();
    let note = if hidden > 0 { json!(format!("Model figures of {} aggregate-only {} are withheld.", hidden, if hidden == 1 { "workspace" } else { "workspaces" })) } else { Value::Null };
    json!({"rows": rows.iter().take(10).map(|(m, r, c)| json!({"model": if m.is_empty() { "(no model reported)" } else { m.as_str() }, "requests": r, "cost_usd": money(*c)})).collect::<Vec<_>>(),
           "total": rows.len(), "note": note})
}

/// The Monitor tab: which Control tower roll-up is THIS node's (the existing `/api/monitor/*` route; the page draws it) and where its full page is.
fn tab_monitor(facts: &Value, n: &Node) -> Value {
    let local = flag(facts, "local");
    let (path, page) = match n.kind {
        "org" => ("/api/monitor/org".to_string(), if local { "/control-tower?looking=org".to_string() } else { "/account/monitor?looking=org".to_string() }),
        "department" => (format!("/api/monitor/departments/{}", n.id), format!("/account/departments/{}/monitor?looking=department", n.id)),
        _ => (format!("/api/monitor/workspaces/{}", n.id), format!("/w/{}/monitor?looking=workspace", n.id)),
    };
    let label = match n.kind { "org" => "Open full page: Organization control tower", "department" => "Open full page: Department control tower", _ => "Open full page: Workspace control tower" };
    json!({"key": "monitor", "node_id": n.id, "level": n.kind, "name": n.name, "api": path,
           "links": [{"label": label, "to": page}]})
}

/// Provenance of every switchable feature at this node. `facts.features`: `{states: {id: {enabled, reason}},
/// narrowings: [{feature_id, scope_kind, scope_id, state}], names: {scope_id: name}}` for the node's own chain.
fn tab_features(t: &Tree, facts: &Value, n: &Node) -> Value {
    let f = facts.get("features").cloned().unwrap_or(Value::Null);
    let states = f.get("states").cloned().unwrap_or(Value::Null);
    let rows_in = list(&f, "narrowings");
    let (can, why, code) = edit_right(facts, n, "features");
    let kind_of_node = n.kind; // org | department | workspace
    let rank = |k: &str| match k { "system" | "install" => 0, "org" => 1, "department" => 2, _ => 3 };
    let my_rank = match kind_of_node { "org" => 1, "department" => 2, _ => 3 };
    let dept_rung = flag(&f, "department_rung");
    let mut rows = vec![];
    for r in fm::rows().iter().filter(|r| r.switchable) {
        // the highest level that switched it off (rank order), among the rows of this chain
        let mine: Vec<&Value> = rows_in.iter().filter(|x| text(x, "feature_id") == r.id && text(x, "state") == "active").collect();
        let top = mine.iter().min_by_key(|x| rank(text(x, "scope_kind")));
        let st = states.get(r.id).cloned().unwrap_or(Value::Null);
        let enabled = st.get("enabled").and_then(Value::as_bool).unwrap_or(true);
        let reason = text(&st, "reason").to_string();
        let (here, source, value, row_why, narrowing) = match top {
            Some(x) if rank(text(x, "scope_kind")) < my_rank => {
                let sk = text(x, "scope_kind");
                let name = f.get("names").and_then(|m| m.get(text(x, "scope_id"))).and_then(Value::as_str).unwrap_or(match sk { "system" => "this install", "org" => "Organization", _ => "" });
                let lvl = if sk == "system" { "instance" } else { sk };
                ("not_overridable", json!({"level": lvl, "node_id": text(x, "scope_id"), "name": name}), "off",
                 format!("Switched off at {}; a lower level cannot switch it back on.", if sk == "system" { "the install".to_string() } else { level_word(sk).to_lowercase() }), true)
            }
            Some(x) if rank(text(x, "scope_kind")) == my_rank =>
                (if n.kind == "org" { "set_here" } else { "overridden" }, source_json(n), "off", "Switched off here.".to_string(), true),
            _ => if !enabled { ("inherited", json!({"level": "instance", "node_id": "", "name": "this install"}), "off", fm_why(&reason), false) }
                 else { ("inherited", json!({"level": "instance", "node_id": "", "name": "this install"}), "on", String::new(), false) },
        };
        let dept_blocked = n.kind == "department" && !dept_rung;
        let editable = can && here != "not_overridable" && !(here == "inherited" && value == "off") && !dept_blocked;
        let why_row = if editable { String::new() } else if dept_blocked { "Per-department switches arrive with the department rung.".to_string() }
            else if here == "not_overridable" || value == "off" && here == "inherited" { row_why } else { why.clone() };
        let blocked_code = if here == "not_overridable" { "above_policy" } else if dept_blocked { "department_rung_off" } else if !can { code } else { "" };
        rows.push(json!({"key": r.id, "label": r.name, "category": r.category, "value": value, "source": source, "here": here, "narrowing": narrowing,
                         "editable": editable, "why": why_row, "code": blocked_code, "risky": r.risky}));
    }
    let affected = if n.kind == "workspace" { vec![] } else { n.ws.clone() };
    json!({"key": "features", "node_id": n.id, "rows": rows, "editable": can, "why": if can { String::new() } else { why }, "code": code,
           "affects": {"workspaces": affected.len()}, "department_rung": dept_rung,
           "options": {"state": [{"value": "on", "label": "On"}, {"value": "off", "label": "Off"}]},
           "scope": {"level": match n.kind { "org" => "org", "department" => "department", _ => "workspace" }, "id": n.id, "org_id": t.org_id},
           "links": [{"label": "Open Features", "to": "/account/features"}]})
}

fn fm_why(reason: &str) -> String { crate::feature_control::why_words(reason) }

fn org_level_tab(key: &str, label: &str, rows_in: &[Value], facts: &Value, n: &Node, perm: &str, open: (&str, &str)) -> Value {
    let (can, why, _c) = edit_right(facts, n, perm);
    let at_org = n.kind == "org";
    let in_subtree: BTreeSet<String> = list(facts, "subtree_ids").iter().filter_map(Value::as_str).map(String::from).collect();
    let rows: Vec<Value> = rows_in.iter().map(|r| {
        let mapped: Vec<Value> = list(r, "nodes").iter().filter(|x| at_org || in_subtree.contains(text(x, "id"))).cloned().collect();
        let enabled = r.get("enabled").and_then(Value::as_bool).unwrap_or(true);
        let mut row = r.clone();
        row["value"] = json!(if enabled { "in force" } else { "off" });
        row["source"] = json!({"level": "org", "node_id": facts.pointer("/org/id").cloned().unwrap_or(json!(t_org(facts))), "name": facts.pointer("/org/name").cloned().unwrap_or(json!("Organization"))});
        row["here"] = json!(if at_org { "set_here" } else { "not_overridable" });
        row["narrowing"] = json!(false);
        row["editable"] = json!(false);
        row["mapped_here"] = json!(mapped);
        row["why"] = json!(if at_org { if can { format!("Change it on the {label} page.") } else { why.clone() } }
                           else { format!("Not overridable here: {label} are set for the whole organization. Open the {label} page to change it.") });
        row
    }).collect();
    json!({"key": key, "node_id": n.id, "rows": rows, "editable": false, "why": if at_org { String::new() } else { format!("Not overridable here: {label} are an organization-level setting.") },
           "org_level": true, "options": {}, "links": [{"label": open.0, "to": open.1}]})
}

fn t_org(facts: &Value) -> String { text(facts.get("org").unwrap_or(&Value::Null), "id").to_string() }

fn tab_connectors(_t: &Tree, facts: &Value, n: &Node) -> Value {
    org_level_tab("connectors", "connectors", list(facts, "connectors"), facts, n, "connectors", ("Open Data connectors", "/account/connectors"))
}

fn tab_compliance(_t: &Tree, facts: &Value, n: &Node) -> Value {
    let mut out = org_level_tab("compliance", "compliance frameworks", list(facts, "frameworks"), facts, n, "compliance", ("Open Compliance frameworks", "/account/compliance-frameworks"));
    out["attribution"] = json!(if n.kind == "org" { "organization" } else { "organization_level" });
    out["note"] = json!(if n.kind == "org" { "" } else { "Readiness is decided per control for the whole organization; it is not attributed to this node." });
    out
}

/// The workspace-count and member-seat sums of a node, for tests and the overview (exposed for the invariants).
/// The (workspaces, member seats, open issues) sums of one visible node, for the roll-up invariants.
pub fn counts(input: &Value, node_id: &str) -> Option<(i64, i64, i64)> {
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let t = build(&facts);
    let n = t.nodes.get(node_id)?;
    let d = facts.get("data").cloned().unwrap_or(Value::Null);
    let (p, i) = (count_map(&d, "people"), count_map(&d, "issues"));
    Some((n.ws.len() as i64, n.ws.iter().map(|w| p.get(w).copied().unwrap_or(0)).sum(), n.ws.iter().map(|w| i.get(w).copied().unwrap_or(0)).sum()))
}

#[cfg(test)]
#[path = "org_tree_tests.rs"]
mod tests;

fn overview_links(facts: &Value, n: &Node) -> Value {
    let _ = facts;
    let mut v = vec![json!({"label": "Open the full page", "to": detail_link(n)}), json!({"label": "Look at this level", "view": view_context(n)})];
    if n.kind == "workspace" { v.push(json!({"label": "Connect an agent", "to": format!("/w/{}/connect", n.id)})); }
    json!(v)
}

/// The Overview of an agent or workflow: what it is, when it was seen, how much it ran and cost, and (read-only, with where it comes
/// from) the tools it may use. `facts.leaf` carries the figures; every link goes to a page that already exists.
fn tab_leaf(facts: &Value, n: &Node) -> Value {
    let leaf = facts.get("leaf").cloned().unwrap_or(Value::Null);
    let src = json!({"level": "workspace", "node_id": n.ws.first().cloned().unwrap_or_default(), "name": text(&leaf, "workspace_name")});
    let tools: Vec<Value> = list(&leaf, "tools").iter().filter_map(Value::as_str).map(|name| json!({
        "name": name, "source": src, "here": "not_overridable", "editable": false,
        "why": "Set in the workspace's agent registry: change it on the Agents page."})).collect();
    let mut facts_rows = vec![
        json!({"label": "Runs (7 days)", "value": num(&leaf, "runs_7d") as i64}),
        json!({"label": "Cost (7 days)", "value": (num(&leaf, "cost_7d") * 100.0).round() / 100.0, "unit": "usd"}),
        json!({"label": "Open incidents", "value": num(&leaf, "incidents") as i64}),
        json!({"label": "Guard blocks (7 days)", "value": num(&leaf, "blocks_7d") as i64}),
        json!({"label": "First seen", "value": leaf.get("first_seen").cloned().unwrap_or(Value::Null)}),
        json!({"label": "Last seen", "value": leaf.get("last_seen").cloned().unwrap_or(Value::Null)}),
    ];
    if n.kind == "agent" {
        facts_rows.push(json!({"label": "Model", "value": leaf.get("model").cloned().unwrap_or(Value::Null)}));
        facts_rows.push(json!({"label": "Owner", "value": leaf.get("owner").cloned().unwrap_or(Value::Null)}));
        facts_rows.push(json!({"label": "Registered", "value": leaf.get("registered").cloned().unwrap_or(json!(false))}));
    } else {
        facts_rows.push(json!({"label": "Versions", "value": num(&leaf, "versions") as i64}));
        facts_rows.push(json!({"label": "Runs linked", "value": num(&leaf, "linked_runs") as i64}));
    }
    json!({"key": "overview", "node_id": n.id, "leaf": true, "kind": n.kind, "name": n.name,
           "status": {"activity": activity_status(leaf.get("age_s").and_then(Value::as_f64).unwrap_or(-1.0)), "incidents": leaf_incident_status(&leaf)},
           "new": leaf.get("first_age_s").and_then(Value::as_f64).map(|a| a >= 0.0 && a < 86_400.0).unwrap_or(false),
           "facts": facts_rows, "tools": tools, "pending_approvals": leaf.get("pending_approvals").cloned().unwrap_or(Value::Null),
           "links": list(&leaf, "links").to_vec(), "options": {}})
}
