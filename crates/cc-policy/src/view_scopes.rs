//! View levels: which level (organization, department, workspace, user) each page may be looked at, and what a
//! viewer's grants let them choose (spec docs/superpowers/specs/2026-11-23-view-granularity-audit.md, D1 to D8).
//!
//! This is a lookup table plus an intersection, not a second policy engine. The route permission stays the ceiling
//! (ROUTE_PERMISSIONS), the catalog and delegated engines stay the only source of facts; the Python layer gathers the
//! facts and passes them in, and this module answers three things: the page's row, the levels the viewer may pick on
//! it, and the exact workspaces a requested level covers. A level the viewer does not hold, a department outside
//! their grants and a workspace they cannot see all give `denied: "level_not_allowed"`, never an empty answer.
//!
//! Pure and clock-free. Page keys are the dashboard's NAV_PAGES and ADMIN_PAGES keys, so role-view keys do not change.
use serde_json::{json, Value};
use std::collections::BTreeSet;

/// The levels, widest first. A person's levels are derived from their grants, never stored.
pub const LEVELS: [&str; 4] = ["org", "department", "workspace", "user"];

/// One page row: key, kind (`data` shows a run set; `settings` shows a configuration layer), the levels the page may
/// be looked at, whether a parent aggregates its children (`false`: a configuration layer or a per-child list), what
/// attributes a row to a level, and whether the server rolls the page up across workspaces today (`served`).
pub struct Page {
    /// NAV_PAGES or ADMIN_PAGES key.
    pub key: &'static str,
    /// `data` or `settings`.
    pub kind: &'static str,
    /// Levels the page offers, in LEVELS order.
    pub allowed: &'static [&'static str],
    /// A parent level aggregates its children (D5).
    pub rolls_up: bool,
    /// `run_set`, `workspace_column`, `catalog_node`, `own_rows`, `config_layer` or `instance`.
    pub attribution: &'static str,
    /// The server answers this page at the department and org levels today.
    pub served: bool,
}

const O: &str = "org";
const D: &str = "department";
const W: &str = "workspace";
const U: &str = "user";

const fn p(key: &'static str, kind: &'static str, allowed: &'static [&'static str], rolls_up: bool,
           attribution: &'static str, served: bool) -> Page {
    Page { key, kind, allowed, rolls_up, attribution, served }
}

/// Every page, keyed like NAV_PAGES (first block) and ADMIN_PAGES (second block); an Admin page whose key NAV_PAGES also
/// uses (`cost`, `agents`, `tools`) is keyed `admin:<key>`.
pub const PAGES: &[Page] = &[
    // NAV_PAGES
    p("overview", "data", &[O, D, W, U], true, "run_set", true),
    p("control-tower", "data", &[O, D, W], true, "workspace_column", true),
    p("runs", "data", &[O, D, W, U], true, "run_set", true),
    p("incidents", "data", &[O, D, W], true, "workspace_column", true),
    p("debug", "data", &[O], false, "instance", false),
    p("quality", "data", &[O, D, W], true, "run_set", true),
    // Offline evaluation (own page since 2026-11-27, the offline tabs of Quality): same levels and attribution as Quality; its reads (datasets, probes,
    // review, compare setups / runs) are workspace reads today, so the server does not roll them up yet (`served` false).
    p("offline-eval", "data", &[O, D, W], true, "run_set", false),
    p("compare", "data", &[W], false, "run_set", false),
    p("guard", "data", &[O, D, W], true, "run_set", true),
    p("cost", "data", &[O, D, W], true, "run_set", true),
    p("audit", "data", &[O, D, W, U], true, "workspace_column", true),
    p("coverage", "data", &[O, D, W], true, "run_set", false),
    p("connect", "data", &[W], false, "run_set", false),
    p("applications", "data", &[O, D, W], true, "workspace_column", false),
    p("explore", "data", &[W], false, "catalog_node", false),
    // The Context catalog (/context-catalog) is governance across Org > Department > Namespace > Asset, so it is looked at on three levels (a
    // roll-up of its catalog nodes). `explore` stays the workspace-scoped role-view key; this row is the level matrix's own.
    p("context-catalog", "data", &[O, D, W], true, "catalog_node", false),
    p("agents", "data", &[W], false, "run_set", false),
    p("tools", "data", &[W], false, "catalog_node", false),
    p("projects", "data", &[W], false, "catalog_node", false),
    p("settings", "settings", &[W], false, "config_layer", false),
    p("account", "settings", &[O, D, W, U], false, "config_layer", false),
    // ADMIN_PAGES
    p("organization-tree", "settings", &[O, D, W], false, "config_layer", false),
    p("users", "settings", &[O, D, W, U], false, "workspace_column", false),
    p("groups", "settings", &[O, D, W], false, "workspace_column", false),
    p("roles", "settings", &[O, D], false, "config_layer", false),
    p("tokens", "settings", &[O, D, W, U], false, "workspace_column", false),
    p("grants", "settings", &[O], false, "catalog_node", false),
    p("org-monitor", "data", &[O], true, "workspace_column", false),
    p("departments", "settings", &[O, D], false, "config_layer", false),
    p("workspaces", "settings", &[O, D, W], false, "workspace_column", false),
    p("collections", "settings", &[O], false, "catalog_node", false),
    p("admin:cost", "data", &[O, D, W], true, "workspace_column", false),
    p("namespaces", "settings", &[O], false, "catalog_node", false),
    p("budgets", "settings", &[O], false, "catalog_node", false),
    p("org-settings", "settings", &[O], false, "config_layer", false),
    p("features", "settings", &[O, D, W], false, "config_layer", false),
    p("configuration", "settings", &[O], false, "instance", false),
    p("evaluation-settings", "settings", &[O], false, "instance", false),
    p("privacy", "settings", &[O], false, "instance", false),
    p("custody", "settings", &[O], false, "instance", false),
    p("access-reviews", "data", &[O, D], false, "config_layer", false),
    p("org-audit", "data", &[O, D], true, "workspace_column", false),
    p("admin-audit", "data", &[O], false, "instance", false),
    p("telemetry", "settings", &[O], false, "instance", false),
    p("telemetry-schema", "settings", &[O], false, "instance", false),
    p("telemetry-me", "settings", &[U], false, "own_rows", false),
    p("data-plane", "settings", &[O], false, "instance", false),
    p("reconciliation", "data", &[O, D], true, "workspace_column", false),
    p("dictionary", "settings", &[W], false, "config_layer", false),
    p("identity", "settings", &[O], false, "config_layer", false),
    p("integrations", "settings", &[O], false, "config_layer", false),
    p("model-connections", "settings", &[O, W], false, "config_layer", false),
    p("connectors", "settings", &[O], false, "config_layer", false),
    p("gateways", "settings", &[O], false, "instance", false),
    // The Workspaces tabs (Clients, Applications, Agents, Projects) configure one workspace; each carries the levels of the page
    // it stands for (`navKey`: connect, applications, agents, projects).
    p("workspace-clients", "settings", &[W], false, "run_set", false),
    p("workspace-applications", "settings", &[O, D, W], true, "workspace_column", false),
    p("workspace-agents", "settings", &[W], false, "run_set", false),
    p("workspace-projects", "settings", &[W], false, "catalog_node", false),
    p("admin:agents", "data", &[O], false, "workspace_column", false),
    p("admin:tools", "data", &[O], false, "catalog_node", false),
    p("extensions", "settings", &[O], false, "instance", false),
    p("capabilities", "settings", &[O], false, "config_layer", false),
    p("compliance-frameworks", "settings", &[O], false, "config_layer", false),
    p("agentic-posture", "settings", &[O], false, "config_layer", false),
    p("incident-detector", "settings", &[O], false, "instance", false),
    p("debug-setup", "settings", &[O], false, "instance", false),
    p("setup", "settings", &[O], false, "instance", false),   // the Deployment setup page (mode, preset, adopters): install-wide
    p("get-started", "settings", &[U], false, "own_rows", false),
];

/// The row of a page key (the first row for a key that both lists use, such as `cost`).
pub fn page(key: &str) -> Option<&'static Page> {
    PAGES.iter().find(|r| r.key == key)
}

fn page_json(r: &Page) -> Value {
    json!({"key": r.key, "kind": r.kind, "levels": r.allowed, "rolls_up": r.rolls_up,
           "row_attribution": r.attribution, "served": r.served})
}

/// The whole matrix as JSON: `{"ok": true, "levels": [...], "pages": [row...]}`.
pub fn matrix_json() -> String {
    json!({"ok": true, "levels": LEVELS, "pages": PAGES.iter().map(page_json).collect::<Vec<_>>()}).to_string()
}

fn text<'a>(v: &'a Value, k: &str) -> &'a str { v.get(k).and_then(Value::as_str).unwrap_or("") }
fn flag(v: &Value, k: &str) -> bool { v.get(k).and_then(Value::as_bool).unwrap_or(false) }
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] { v.get(k).and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]) }

/// Resolve the viewer's options on a page and the set a requested level covers.
///
/// Input: `{"page", "facts": {"local", "org_admin", "departments": [{"id", "name", "workspaces": [ids], "metrics"}],
/// "workspaces": [{"id", "name", "department_id", "member"}]}, "requested": {"level", "department", "workspace"}}`.
/// `metrics` is the answer of the delegated action `delegated.department.read_metrics` for that department (decided
/// in cc-catalog, `cross_department` included); `member` is the catalog's membership fact. Output: see [`resolve_json`].
pub fn resolve(input: &Value) -> Value {
    let Some(row) = page(text(input, "page")) else {
        return json!({"ok": false, "denied": "unknown_page"});
    };
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let req = input.get("requested").cloned().unwrap_or(Value::Null);
    let local = flag(&facts, "local");
    let org_admin = flag(&facts, "org_admin");
    let all_ws: Vec<&Value> = list(&facts, "workspaces").iter().collect();

    // departments the viewer reads metrics of (an org admin reads all)
    let depts: Vec<&Value> = list(&facts, "departments").iter().filter(|d| org_admin || flag(d, "metrics")).collect();
    let dept_ws: BTreeSet<&str> = depts.iter().flat_map(|d| list(d, "workspaces")).filter_map(Value::as_str).collect();
    // workspaces the viewer may pick
    let visible: Vec<&Value> = all_ws.iter().copied()
        .filter(|w| org_admin || flag(w, "member") || dept_ws.contains(text(w, "id"))).collect();

    // The User level on a page whose rows are runs needs a recorded person: a workspace the viewer belongs to whose runs
    // carry their own principal (`attributed`: the privacy mode stores the person, not a pseudonym). With none, the level
    // is not offered and `user.why` says so; a page with its own rows (profile, tokens, telemetry choice) always has it.
    let own_ws: Vec<&Value> = all_ws.iter().copied().filter(|w| flag(w, "member") && flag(w, "attributed")).collect();
    let run_page = row.attribution == "run_set";
    let user_ok = !run_page || !own_ws.is_empty();
    let mut held: Vec<&str> = Vec::new();
    if org_admin { held.push(O); }
    if !depts.is_empty() { held.push(D); }
    if !visible.is_empty() { held.push(W); }
    if user_ok { held.push(U); }
    let mut levels: Vec<&str> = LEVELS.iter().copied().filter(|l| held.contains(l) && row.allowed.contains(l)).collect();
    if local {
        // one org, one department, one workspace: the levels collapse to the viewer's role, nothing to switch
        let only = if row.allowed.contains(&W) { Some(W) } else if row.allowed.contains(&O) && org_admin { Some(O) }
                   else if row.allowed.contains(&U) { Some(U) } else { None };
        levels = only.into_iter().collect();
    }
    let default = levels.first().copied();
    let ws_json = |w: &Value| json!({"id": text(w, "id"), "name": text(w, "name"), "department_id": text(w, "department_id")});
    let dept_json = |d: &Value| json!({"id": text(d, "id"), "name": text(d, "name"),
                                       "workspaces": list(d, "workspaces")});
    let mut out = json!({
        "ok": true, "page": row.key, "kind": row.kind, "rolls_up": row.rolls_up, "row_attribution": row.attribution,
        "served": row.served, "levels": levels, "default_level": default, "collapsed": levels.len() <= 1,
        "user": json!({"offered": levels.contains(&U),
                       "why": if row.allowed.contains(&U) && run_page && !user_ok && !local { "not_attributed" } else { "" }}),
        "departments": depts.iter().map(|d| dept_json(d)).collect::<Vec<_>>(),
        "workspaces": visible.iter().map(|w| ws_json(w)).collect::<Vec<_>>(),
        "selected": Value::Null, "denied": Value::Null,
    });

    let want = text(&req, "level");
    let level = if want.is_empty() { default } else { Some(want) };
    let Some(level) = level.filter(|l| levels.contains(l)) else {
        out["denied"] = json!("level_not_allowed");
        return out;
    };
    let denied = |mut o: Value| { o["denied"] = json!("level_not_allowed"); o };
    let ids_of = |ws: &[&Value]| ws.iter().map(|w| text(w, "id").to_string()).collect::<Vec<_>>();
    out["selected"] = match level {
        "org" => json!({"level": "org", "department_ids": depts.iter().map(|d| text(d, "id")).collect::<Vec<_>>(),
                        "workspace_ids": ids_of(&visible), "via": "org"}),
        "department" => {
            let wanted = text(&req, "department");
            let chosen: Vec<&&Value> = depts.iter().filter(|d| wanted.is_empty() || text(d, "id") == wanted).collect();
            if chosen.is_empty() { return denied(out); }
            let ws: BTreeSet<&str> = chosen.iter().flat_map(|d| list(d, "workspaces")).filter_map(Value::as_str).collect();
            // only workspaces that exist and are active (the facts list them)
            let ids: Vec<String> = all_ws.iter().map(|w| text(w, "id")).filter(|i| ws.contains(i)).map(String::from).collect();
            json!({"level": "department", "department_ids": chosen.iter().map(|d| text(d, "id")).collect::<Vec<_>>(),
                   "workspace_ids": ids, "via": "department"})
        }
        "workspace" => {
            let id = text(&req, "workspace");
            let Some(w) = visible.iter().find(|w| text(w, "id") == id) else { return denied(out); };
            let via = if flag(w, "member") || org_admin { "member" } else { "department" };
            let dep = text(w, "department_id");
            json!({"level": "workspace", "department_ids": if dep.is_empty() { vec![] } else { vec![dep] },
                   "workspace_ids": [id], "via": via})
        }
        _ => json!({"level": "user", "department_ids": [],
                    "workspace_ids": if run_page { own_ws.iter().map(|w| text(w, "id").to_string()).collect::<Vec<_>>() } else { vec![] },
                    "via": "user"}),
    };
    out
}

/// What level each person's grants sit at, for the Level column of the Admin lists (spec D12): the highest of
/// organization (the account's role is admin), department (a department admin delegation), workspace (a member of
/// one) and personal (signed in, no grant yet). Input `{"principals": [{"id", "kind", "org_admin", "departments":
/// [{id, name}], "workspaces": [{id, name}]}]}`; output `{"ok": true, "levels": {id: {"level", "label", "detail"}}}`.
/// `level` uses the dashboard's SCOPES keys (`organization`, `department`, `workspace`, `personal`) so the page labels it
/// with the same words as everywhere else; `detail` names where (departments or workspaces, at most three).
///
/// Also derived per person: `workspaces` and `departments` (`[{id, name}]` by name; a department is one they administer
/// or the one a member workspace belongs to, from `workspaces[].department_id` and the top-level `department_names`
/// map), and `workspace_chips` / `department_chips` (`{shown: first two, more: N}`). With `visible: {workspaces,
/// departments}` (id lists) only those are named. With `filter: {workspaces: [id], departments: [id]}` the answer holds
/// `matches`: the person ids that satisfy it (any-of within a dimension, both dimensions together; `__none__` means
/// "no workspace"/"no department"), or null when no filter is active.
pub fn principal_levels(input: &Value) -> Value {
    let word = |k: &str| match k { "organization" => "Organization", "department" => "Department", "workspace" => "Workspace", _ => "Personal" };
    let names = |v: &Value, key: &str| -> Vec<String> {
        list(v, key).iter().map(|d| { let n = text(d, "name"); if n.is_empty() { text(d, "id").to_string() } else { n.to_string() } }).collect()
    };
    let cap = |v: Vec<String>| -> String {
        let more = v.len().saturating_sub(3);
        let head = v.iter().take(3).cloned().collect::<Vec<_>>().join(", ");
        if more > 0 { format!("{head} and {more} more") } else { head }
    };
    // Optional visibility: ids the viewer may see. A chip, a filter match and an option never name what they may not.
    let seen = |key: &str| -> Option<BTreeSet<String>> {
        input.get("visible").and_then(|v| v.get(key)).and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect())
    };
    let (vis_ws, vis_dep) = (seen("workspaces"), seen("departments"));
    let dept_names: std::collections::BTreeMap<String, String> = input.get("department_names").and_then(Value::as_object)
        .map(|m| m.iter().filter_map(|(k, v)| v.as_str().map(|n| (k.clone(), n.to_string()))).collect()).unwrap_or_default();
    let mut out = serde_json::Map::new();
    let mut scopes: Vec<(String, Vec<(String, String)>, Vec<(String, String)>)> = Vec::new();
    for p in list(input, "principals") {
        let (level, detail) = if flag(p, "org_admin") { ("organization", String::new()) }
            else if !list(p, "departments").is_empty() { ("department", cap(names(p, "departments"))) }
            else if !list(p, "workspaces").is_empty() { ("workspace", cap(names(p, "workspaces"))) }
            else { ("personal", String::new()) };
        // Derived, never stored: a workspace is one the person is a member of (direct or through a group, as gathered);
        // a department is one they administer (a delegation) or the one a member workspace belongs to.
        let mut ws: std::collections::BTreeMap<String, String> = std::collections::BTreeMap::new();
        let mut dep: std::collections::BTreeMap<String, String> = std::collections::BTreeMap::new();
        for w in list(p, "workspaces") {
            let id = text(w, "id");
            if id.is_empty() || !vis_ws.as_ref().map_or(true, |s| s.contains(id)) { continue; }
            let n = text(w, "name");
            ws.insert(id.to_string(), if n.is_empty() { id } else { n }.to_string());
            let d = text(w, "department_id");
            if !d.is_empty() && vis_dep.as_ref().map_or(true, |s| s.contains(d)) {
                dep.entry(d.to_string()).or_insert_with(|| dept_names.get(d).cloned().unwrap_or_else(|| d.to_string()));
            }
        }
        for d in list(p, "departments") {
            let id = text(d, "id");
            if id.is_empty() || !vis_dep.as_ref().map_or(true, |s| s.contains(id)) { continue; }
            let n = text(d, "name");
            dep.insert(id.to_string(), if n.is_empty() { id } else { n }.to_string());
        }
        let by_name = |m: std::collections::BTreeMap<String, String>| -> Vec<(String, String)> {
            let mut v: Vec<(String, String)> = m.into_iter().collect();
            v.sort_by(|a, b| a.1.to_lowercase().cmp(&b.1.to_lowercase()).then(a.0.cmp(&b.0)));
            v
        };
        let (ws, dep) = (by_name(ws), by_name(dep));
        let chips = |v: &[(String, String)]| json!({
            "shown": v.iter().take(CHIPS_SHOWN).map(|(i, n)| json!({"id": i, "name": n})).collect::<Vec<_>>(),
            "more": v.len().saturating_sub(CHIPS_SHOWN)});
        let items = |v: &[(String, String)]| v.iter().map(|(i, n)| json!({"id": i, "name": n})).collect::<Vec<_>>();
        out.insert(text(p, "id").to_string(), json!({"level": level, "label": word(level), "detail": detail,
            "workspaces": items(&ws), "departments": items(&dep),
            "workspace_chips": chips(&ws), "department_chips": chips(&dep)}));
        scopes.push((text(p, "id").to_string(), ws, dep));
    }
    let mut result = json!({"ok": true, "levels": out});
    if let Some(f) = input.get("filter").filter(|f| f.is_object()) {
        let want = |k: &str| -> BTreeSet<String> { list(f, k).iter().filter_map(|v| v.as_str()).map(String::from).collect() };
        let (wf, df) = (want("workspaces"), want("departments"));
        let hit = |chosen: &BTreeSet<String>, have: &[(String, String)]| -> bool {
            chosen.is_empty() || have.iter().any(|(i, _)| chosen.contains(i)) || (chosen.contains(NONE_ID) && have.is_empty())
        };
        // any-of inside a dimension, all dimensions together; `matches` is null when no filter is active
        result["matches"] = if wf.is_empty() && df.is_empty() { Value::Null }
            else { json!(scopes.iter().filter(|(_, w, d)| hit(&wf, w) && hit(&df, d)).map(|(i, _, _)| i.clone()).collect::<Vec<_>>()) };
    }
    result
}

/// How many workspace or department chips a row shows before "+N".
pub const CHIPS_SHOWN: usize = 2;
/// The filter value that means "no workspace" (or "no department").
pub const NONE_ID: &str = "__none__";

/// [`principal_levels`] over a JSON string; a bad input is `{"ok": false, "error": "bad_input"}`.
pub fn principal_levels_json(input_json: &str) -> String {
    match serde_json::from_str::<Value>(input_json) {
        Ok(v) => principal_levels(&v).to_string(),
        Err(_) => json!({"ok": false, "error": "bad_input"}).to_string(),
    }
}

/// [`resolve`] over a JSON string; a bad input is `{"ok": false, "error": "bad_input"}`.
pub fn resolve_json(input_json: &str) -> String {
    match serde_json::from_str::<Value>(input_json) {
        Ok(v) => resolve(&v).to_string(),
        Err(_) => json!({"ok": false, "error": "bad_input"}).to_string(),
    }
}

/// Workspace, department and owner scope of the rows of an admin list (Reconciliation by workspace, org Agents, org
/// Tools, the CapMesh registry, the audit logs): which workspaces and departments each row belongs to, the
/// first-two-plus-N chips, the filter predicate, the dropdown options and the department roll-up of numeric sums.
///
/// Input `{"rows": [{"id", "workspaces": [id], "departments": [id], "owner", "sums": {field: number}}], "catalog":
/// {"workspaces": [{id, name, department_id}], "departments": [{id, name}]}, "visible": {"workspaces": [id],
/// "departments": [id]}, "org_wide": bool, "filter": {"workspaces", "departments", "owners"}}`. A row's departments are
/// its own `departments` plus the department of each workspace it names. `org_wide` (or no `visible`) shows everything;
/// otherwise a workspace or department the viewer may not see is never named, and a row with none of them visible is
/// `hidden` (a department or workspace admin sees only their own scope). The filter is any-of inside a dimension, all
/// dimensions together; `__none__` means no workspace / department / owner.
///
/// Output `{"ok": true, "rows": {id: {workspaces, departments, workspace_chips, department_chips, owner}}, "hidden":
/// [id], "matches": [id] | null, "options": {workspaces, departments, owners}, "rollup": {"by_department": [{id, name,
/// rows, sums}], "unassigned": {rows, sums}, "total": {rows, sums}}}`; the roll-up covers the matched, shown rows.
pub fn row_scopes(input: &Value) -> Value {
    use std::collections::BTreeMap;
    let cat = input.get("catalog").cloned().unwrap_or(Value::Null);
    let ws_cat: BTreeMap<String, (String, String)> = list(&cat, "workspaces").iter()
        .map(|w| (text(w, "id").to_string(), (text(w, "name").to_string(), text(w, "department_id").to_string()))).collect();
    let dep_cat: BTreeMap<String, String> = list(&cat, "departments").iter()
        .map(|d| (text(d, "id").to_string(), text(d, "name").to_string())).collect();
    let org_wide = flag(input, "org_wide") || input.get("visible").is_none();
    let seen = |key: &str| -> Option<BTreeSet<String>> {
        if org_wide { return None; }
        Some(input.get("visible").and_then(|v| v.get(key)).and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect()).unwrap_or_default())
    };
    let (vis_ws, vis_dep) = (seen("workspaces"), seen("departments"));
    let ok_ws = |id: &str| vis_ws.as_ref().map_or(true, |s| s.contains(id));
    let ok_dep = |id: &str| vis_dep.as_ref().map_or(true, |s| s.contains(id));
    let label = |name: &str, id: &str| if name.is_empty() { id.to_string() } else { name.to_string() };
    let name_ws = |id: &str| label(ws_cat.get(id).map(|w| w.0.as_str()).unwrap_or(""), id);
    let name_dep = |id: &str| label(dep_cat.get(id).map(String::as_str).unwrap_or(""), id);
    let by_name = |m: BTreeMap<String, String>| -> Vec<(String, String)> {
        let mut v: Vec<(String, String)> = m.into_iter().collect();
        v.sort_by(|a, b| a.1.to_lowercase().cmp(&b.1.to_lowercase()).then(a.0.cmp(&b.0)));
        v
    };
    let items = |v: &[(String, String)]| v.iter().map(|(i, n)| json!({"id": i, "name": n})).collect::<Vec<_>>();
    let chips = |v: &[(String, String)]| json!({"shown": items(&v[..v.len().min(CHIPS_SHOWN)]), "more": v.len().saturating_sub(CHIPS_SHOWN)});

    struct Shown { id: String, ws: Vec<(String, String)>, dep: Vec<(String, String)>, owner: String, sums: Vec<(String, f64)> }
    let (mut hidden, mut shown): (Vec<String>, Vec<Shown>) = (Vec::new(), Vec::new());
    for r in list(input, "rows") {
        let id = text(r, "id").to_string();
        let mut ws = BTreeMap::new();
        let mut dep = BTreeMap::new();
        let (mut any_ws, mut any_dep) = (false, false);
        for w in list(r, "workspaces").iter().filter_map(Value::as_str) {
            if !ok_ws(w) { continue; }
            any_ws = true;
            ws.insert(w.to_string(), name_ws(w));
            if let Some((_, d)) = ws_cat.get(w) {
                if !d.is_empty() && ok_dep(d) { dep.insert(d.clone(), name_dep(d)); }
            }
        }
        for d in list(r, "departments").iter().filter_map(Value::as_str) {
            if !ok_dep(d) { continue; }
            any_dep = true;
            dep.insert(d.to_string(), name_dep(d));
        }
        // a scoped viewer sees a row only when some workspace or department of it is theirs
        if !org_wide && !any_ws && !any_dep { hidden.push(id); continue; }
        let sums = r.get("sums").and_then(Value::as_object)
            .map(|m| m.iter().filter_map(|(k, v)| v.as_f64().map(|n| (k.clone(), n))).collect()).unwrap_or_default();
        shown.push(Shown { id, ws: by_name(ws), dep: by_name(dep), owner: text(r, "owner").to_string(), sums });
    }

    let mut rows = serde_json::Map::new();
    for s in &shown {
        rows.insert(s.id.clone(), json!({"workspaces": items(&s.ws), "departments": items(&s.dep),
            "workspace_chips": chips(&s.ws), "department_chips": chips(&s.dep), "owner": s.owner}));
    }
    let f = input.get("filter").filter(|f| f.is_object());
    let want = |k: &str| -> BTreeSet<String> { f.map(|f| list(f, k).iter().filter_map(|v| v.as_str()).map(String::from).collect()).unwrap_or_default() };
    let (wf, df, of) = (want("workspaces"), want("departments"), want("owners"));
    let hit = |chosen: &BTreeSet<String>, have: &[(String, String)]| -> bool {
        chosen.is_empty() || have.iter().any(|(i, _)| chosen.contains(i)) || (chosen.contains(NONE_ID) && have.is_empty())
    };
    let hit_owner = |s: &Shown| of.is_empty() || of.contains(&s.owner) || (of.contains(NONE_ID) && s.owner.is_empty());
    let active = !(wf.is_empty() && df.is_empty() && of.is_empty());
    let kept: Vec<&Shown> = shown.iter().filter(|s| !active || (hit(&wf, &s.ws) && hit(&df, &s.dep) && hit_owner(s))).collect();

    // options: what the viewer may see (never a workspace or department outside their scope), owners of the shown rows
    let opt_ws = by_name(ws_cat.iter().filter(|(i, _)| ok_ws(i)).map(|(i, w)| (i.clone(), label(&w.0, i))).collect());
    let opt_dep = by_name(dep_cat.iter().filter(|(i, _)| ok_dep(i)).map(|(i, n)| (i.clone(), label(n, i))).collect());
    let mut owners: Vec<String> = shown.iter().map(|s| s.owner.clone()).filter(|o| !o.is_empty()).collect::<BTreeSet<_>>().into_iter().collect();
    owners.sort_by_key(|o| o.to_lowercase());

    let add = |into: &mut BTreeMap<String, f64>, s: &Shown| for (k, n) in &s.sums { *into.entry(k.clone()).or_insert(0.0) += n; };
    let mut by_dep: BTreeMap<String, (String, u64, BTreeMap<String, f64>)> = BTreeMap::new();
    let (mut unassigned, mut total) = ((0u64, BTreeMap::new()), (0u64, BTreeMap::new()));
    for s in &kept {
        total.0 += 1; add(&mut total.1, s);
        if s.dep.is_empty() { unassigned.0 += 1; add(&mut unassigned.1, s); }
        for (d, n) in &s.dep {
            let e = by_dep.entry(d.clone()).or_insert_with(|| (n.clone(), 0, BTreeMap::new()));
            e.1 += 1; add(&mut e.2, s);
        }
    }
    let mut dep_rows: Vec<(String, (String, u64, BTreeMap<String, f64>))> = by_dep.into_iter().collect();
    dep_rows.sort_by(|a, b| (a.1).0.to_lowercase().cmp(&(b.1).0.to_lowercase()).then(a.0.cmp(&b.0)));
    json!({"ok": true, "rows": rows, "hidden": hidden,
        "matches": if active { json!(kept.iter().map(|s| s.id.clone()).collect::<Vec<_>>()) } else { Value::Null },
        "options": {"workspaces": items(&opt_ws), "departments": items(&opt_dep),
                    "owners": owners.iter().map(|o| json!({"id": o, "name": o})).collect::<Vec<_>>()},
        "rollup": {"by_department": dep_rows.iter().map(|(i, (n, c, m))| json!({"id": i, "name": n, "rows": c, "sums": m})).collect::<Vec<_>>(),
                   "unassigned": {"rows": unassigned.0, "sums": unassigned.1}, "total": {"rows": total.0, "sums": total.1}}})
}

/// [`row_scopes`] over a JSON string; a bad input is `{"ok": false, "error": "bad_input"}`.
pub fn row_scopes_json(input_json: &str) -> String {
    match serde_json::from_str::<Value>(input_json) {
        Ok(v) => row_scopes(&v).to_string(),
        Err(_) => json!({"ok": false, "error": "bad_input"}).to_string(),
    }
}

/// "View as": the facts an administrator would have in a chosen role, for a read-only preview (spec
/// docs/superpowers/specs/2026-11-23-view-granularity-audit.md, section 9). The substitution is the whole feature: the
/// same [`resolve`] then answers for the previewed role, so a preview can never show more than the role itself would.
///
/// Input: `{"facts": <the real viewer's facts, as for resolve>, "target": {"kind": "org" | "department" |
/// "workspace_admin" | "member", "department", "workspace"}}`. Rules: a local install has one level (`local_install`);
/// a role above the viewer's own is refused (`role_above_own`: ranks org 3, department 2, workspace admin 1, member 0,
/// the viewer's rank from their facts); a department or workspace outside the viewer's reach, or one that does not
/// exist, is `unknown_target`. Output: `{"ok": true, "facts": <substituted>, "label", "target"}` or `{"ok": false,
/// "denied"}`. The substituted facts never hold a membership of the viewer: a department admin has no workspace
/// membership, a workspace role holds exactly the one workspace.
pub fn view_as(input: &Value) -> Value {
    let refuse = |why: &str| json!({"ok": false, "denied": why});
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let target = input.get("target").cloned().unwrap_or(Value::Null);
    if flag(&facts, "local") { return refuse("local_install"); }
    let org_admin = flag(&facts, "org_admin");
    let depts = list(&facts, "departments");
    let wss = list(&facts, "workspaces");
    let my_depts: BTreeSet<&str> = depts.iter().filter(|d| org_admin || flag(d, "metrics")).map(|d| text(d, "id")).collect();
    let dept_ws: BTreeSet<&str> = depts.iter().filter(|d| my_depts.contains(text(d, "id")))
        .flat_map(|d| list(d, "workspaces")).filter_map(Value::as_str).collect();
    let reach = |w: &Value| org_admin || flag(w, "member") || dept_ws.contains(text(w, "id"));
    let mine: i32 = if org_admin { 3 } else if !my_depts.is_empty() { 2 } else if wss.iter().any(|w| flag(w, "member")) { 0 } else { -1 };
    let kind = text(&target, "kind");
    let want = match kind { "org" => 3, "department" => 2, "workspace_admin" => 1, "member" => 0, _ => return refuse("unknown_target") };
    if want > mine { return refuse("role_above_own"); }
    let (dep, ws) = (text(&target, "department"), text(&target, "workspace"));
    let dept_json = |d: &Value| json!({"id": text(d, "id"), "name": text(d, "name"), "workspaces": list(d, "workspaces"), "metrics": true});
    let ws_json = |w: &Value, member: bool| json!({"id": text(w, "id"), "name": text(w, "name"),
        "department_id": text(w, "department_id"), "member": member});
    let mut out = json!({"local": false, "org_admin": false, "departments": [], "workspaces": []});
    let label;
    match kind {
        "org" => {
            out["org_admin"] = json!(true);
            out["departments"] = json!(depts.iter().map(|d| dept_json(d)).collect::<Vec<_>>());
            out["workspaces"] = json!(wss.iter().map(|w| ws_json(w, true)).collect::<Vec<_>>());
            label = "Organization admin".to_string();
        }
        "department" => {
            let Some(d) = depts.iter().find(|d| text(d, "id") == dep && my_depts.contains(dep)) else { return refuse("unknown_target"); };
            out["departments"] = json!([dept_json(d)]);
            out["workspaces"] = json!(wss.iter().filter(|w| text(w, "department_id") == dep).map(|w| ws_json(w, false)).collect::<Vec<_>>());
            label = format!("Department admin of {}", text(d, "name"));
        }
        _ => {
            let Some(w) = wss.iter().find(|w| text(w, "id") == ws && reach(w)) else { return refuse("unknown_target"); };
            out["workspaces"] = json!([ws_json(w, true)]);
            label = if kind == "member" { format!("Member of {}", text(w, "name")) }
                    else { format!("Workspace admin of {}", text(w, "name")) };
        }
    }
    json!({"ok": true, "facts": out, "label": label, "target": {"kind": kind, "department": dep, "workspace": ws}})
}

/// [`view_as`] over a JSON string; a bad input is `{"ok": false, "denied": "bad_input"}`.
pub fn view_as_json(input_json: &str) -> String {
    match serde_json::from_str::<Value>(input_json) {
        Ok(v) => view_as(&v).to_string(),
        Err(_) => json!({"ok": false, "denied": "bad_input"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts(org_admin: bool, metrics: &[&str], members: &[&str]) -> Value {
        json!({"local": false, "org_admin": org_admin,
               "departments": [
                   {"id": "dept_fin", "name": "Finance", "workspaces": ["ws_f1", "ws_f2"], "metrics": metrics.contains(&"dept_fin")},
                   {"id": "dept_ops", "name": "Ops", "workspaces": ["ws_o1"], "metrics": metrics.contains(&"dept_ops")}],
               "workspaces": [
                   {"id": "ws_f1", "name": "F1", "department_id": "dept_fin", "member": members.contains(&"ws_f1")},
                   {"id": "ws_f2", "name": "F2", "department_id": "dept_fin", "member": members.contains(&"ws_f2")},
                   {"id": "ws_o1", "name": "O1", "department_id": "dept_ops", "member": members.contains(&"ws_o1")}]})
    }

    fn scope_input() -> Value {
        json!({"catalog": {"workspaces": [
                {"id": "ws_f1", "name": "F1", "department_id": "dept_fin"}, {"id": "ws_f2", "name": "F2", "department_id": "dept_fin"},
                {"id": "ws_o1", "name": "O1", "department_id": "dept_ops"}, {"id": "ws_x", "name": "Loose", "department_id": ""}],
               "departments": [{"id": "dept_fin", "name": "Finance"}, {"id": "dept_ops", "name": "Ops"}]},
               "rows": [
                {"id": "a", "workspaces": ["ws_f1"], "owner": "ann", "sums": {"cost": 1.5, "n": 2}},
                {"id": "b", "workspaces": ["ws_f1", "ws_o1"], "owner": "bob", "sums": {"cost": 2.0, "n": 1}},
                {"id": "c", "workspaces": ["ws_o1"], "owner": "", "sums": {"cost": 4.0, "n": 1}},
                {"id": "d", "workspaces": [], "departments": ["dept_ops"], "owner": "ann"},
                {"id": "e", "workspaces": ["ws_x"]},
                {"id": "f", "workspaces": []}],
               "org_wide": true})
    }

    #[test]
    fn features_cascade_is_org_department_workspace() {
        assert_eq!(page("features").unwrap().allowed, &[O, D, W]);
    }

    #[test]
    fn row_scopes_name_workspaces_departments_and_chips() {
        let out = row_scopes(&scope_input());
        assert_eq!(out["rows"]["b"]["departments"], json!([{"id": "dept_fin", "name": "Finance"}, {"id": "dept_ops", "name": "Ops"}]));
        assert_eq!(out["rows"]["d"]["departments"], json!([{"id": "dept_ops", "name": "Ops"}]));
        assert_eq!(out["rows"]["e"]["departments"], json!([]));
        assert_eq!(out["matches"], Value::Null);
        assert_eq!(out["options"]["owners"], json!([{"id": "ann", "name": "ann"}, {"id": "bob", "name": "bob"}]));
        assert_eq!(out["options"]["workspaces"].as_array().unwrap().len(), 4);
    }

    #[test]
    fn row_scope_filters_are_any_of_within_and_all_across_dimensions() {
        let run = |f: Value| { let mut i = scope_input(); i["filter"] = f; row_scopes(&i)["matches"].clone() };
        assert_eq!(run(json!({"workspaces": ["ws_f1"]})), json!(["a", "b"]));
        assert_eq!(run(json!({"workspaces": ["ws_f1", "ws_o1"]})), json!(["a", "b", "c"]));
        assert_eq!(run(json!({"departments": ["dept_ops"]})), json!(["b", "c", "d"]));
        assert_eq!(run(json!({"workspaces": ["ws_f1"], "departments": ["dept_ops"]})), json!(["b"]));
        assert_eq!(run(json!({"workspaces": ["__none__"]})), json!(["d", "f"]));
        assert_eq!(run(json!({"departments": ["__none__"]})), json!(["e", "f"]));
        assert_eq!(run(json!({"owners": ["ann"]})), json!(["a", "d"]));
        assert_eq!(run(json!({"owners": ["__none__"]})), json!(["c", "e", "f"]));
        assert_eq!(run(json!({"owners": ["ann"], "workspaces": ["ws_o1"]})), json!([]));
    }

    #[test]
    fn row_scopes_roll_sums_up_per_department_over_matched_rows() {
        let mut i = scope_input();
        i["filter"] = json!({"workspaces": ["ws_f1", "ws_o1"]});
        let r = row_scopes(&i)["rollup"].clone();
        let fin = r["by_department"].as_array().unwrap().iter().find(|d| d["id"] == "dept_fin").unwrap().clone();
        assert_eq!(fin["rows"], json!(2));
        assert_eq!(fin["sums"]["cost"], json!(3.5));
        let ops = r["by_department"].as_array().unwrap().iter().find(|d| d["id"] == "dept_ops").unwrap().clone();
        assert_eq!(ops["sums"]["cost"], json!(6.0)); // b and c
        assert_eq!(r["total"]["rows"], json!(3));
        assert_eq!(r["total"]["sums"]["cost"], json!(7.5)); // a row counts once in the total, once per department
        assert_eq!(r["unassigned"]["rows"], json!(0));
    }

    #[test]
    fn a_scoped_viewer_is_only_shown_and_offered_their_own_scope() {
        let mut i = scope_input();
        i["org_wide"] = json!(false);
        i["visible"] = json!({"workspaces": ["ws_o1"], "departments": ["dept_ops"]});
        let out = row_scopes(&i);
        // rows with nothing of the viewer's are hidden; b keeps only the visible workspace and department
        assert_eq!(out["hidden"], json!(["a", "e", "f"]));
        assert_eq!(out["rows"]["b"]["workspaces"], json!([{"id": "ws_o1", "name": "O1"}]));
        assert_eq!(out["rows"]["b"]["departments"], json!([{"id": "dept_ops", "name": "Ops"}]));
        assert!(out["rows"].get("a").is_none());
        assert_eq!(out["options"]["workspaces"], json!([{"id": "ws_o1", "name": "O1"}]));
        assert_eq!(out["options"]["departments"], json!([{"id": "dept_ops", "name": "Ops"}]));
        // owners offered are those of the shown rows only (bob, ann; never a hidden row's owner)
        assert_eq!(out["options"]["owners"], json!([{"id": "ann", "name": "ann"}, {"id": "bob", "name": "bob"}]));
        // a filter naming a workspace outside the scope matches nothing
        i["filter"] = json!({"workspaces": ["ws_f1"]});
        assert_eq!(row_scopes(&i)["matches"], json!([]));
        // visible given but empty: nothing shown (never everything)
        i["visible"] = json!({"workspaces": [], "departments": []});
        assert_eq!(row_scopes(&i)["rows"].as_object().unwrap().len(), 0);
    }

    #[test]
    fn row_scopes_bad_input_is_an_error() {
        assert_eq!(serde_json::from_str::<Value>(&row_scopes_json("nope")).unwrap()["ok"], json!(false));
    }

    #[test]
    fn user_level_on_run_pages_needs_a_recorded_person() {
        // a member of ws_f1 whose workspace stores the person: the level is offered and covers that workspace only
        let mut f = facts(false, &[], &["ws_f1", "ws_f2"]);
        f["workspaces"][0]["attributed"] = json!(true);
        let r = ask("runs", f.clone(), "user", "", "");
        assert_eq!(r["levels"], json!(["workspace", "user"]));
        assert_eq!(r["selected"]["workspace_ids"], json!(["ws_f1"]));
        assert_eq!(r["user"]["offered"], json!(true));
        // nobody's runs carry a person: not offered, and the reason is stated
        let none = ask("runs", facts(false, &[], &["ws_f1"]), "user", "", "");
        assert_eq!(none["levels"], json!(["workspace"]));
        assert_eq!(none["user"], json!({"offered": false, "why": "not_attributed"}));
        assert_eq!(none["denied"], json!("level_not_allowed"));
        // a page with its own rows keeps the level whatever the runs say; a page without one never offers it
        assert_eq!(ask("telemetry-me", facts(false, &[], &[]), "", "", "")["levels"], json!(["user"]));
        assert_eq!(ask("guard", f, "user", "", "")["denied"], json!("level_not_allowed"));
    }

    #[test]
    fn levels_of_people_are_the_highest_grant() {
        let out = principal_levels(&json!({"principals": [
            {"id": "root", "org_admin": true, "workspaces": [{"id": "w1"}]},
            {"id": "dep", "departments": [{"id": "d1", "name": "Finance"}], "workspaces": [{"id": "w1"}]},
            {"id": "mem", "workspaces": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}, {"id": "c", "name": "C"}, {"id": "d", "name": "D"}]},
            {"id": "new"}]}));
        let l = &out["levels"];
        assert_eq!(l["root"]["level"], "organization");
        assert_eq!((l["dep"]["level"].as_str(), l["dep"]["detail"].as_str()), (Some("department"), Some("Finance")));
        assert_eq!((l["mem"]["level"].as_str(), l["mem"]["detail"].as_str()), (Some("workspace"), Some("A, B, C and 1 more")));
        assert_eq!((l["new"]["level"].as_str(), l["new"]["label"].as_str()), (Some("personal"), Some("Personal")));
    }

    fn scoped() -> Value {
        json!({"department_names": {"d_fin": "Finance", "d_ops": "Ops"},
               "principals": [
                   {"id": "many", "workspaces": [{"id": "w3", "name": "C", "department_id": "d_ops"}, {"id": "w1", "name": "A", "department_id": "d_fin"}, {"id": "w2", "name": "B", "department_id": "d_fin"}]},
                   {"id": "admin", "departments": [{"id": "d_ops", "name": "Ops"}]},
                   {"id": "none"}]})
    }

    #[test]
    fn workspaces_and_departments_are_derived_with_two_chips_and_a_remainder() {
        let out = principal_levels(&scoped());
        let many = &out["levels"]["many"];
        assert_eq!(many["workspaces"].as_array().unwrap().len(), 3);
        assert_eq!(many["workspace_chips"]["shown"], json!([{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]));
        assert_eq!(many["workspace_chips"]["more"], json!(1));
        // departments come from the member workspaces' departments and from delegations
        assert_eq!(many["departments"], json!([{"id": "d_fin", "name": "Finance"}, {"id": "d_ops", "name": "Ops"}]));
        assert_eq!(out["levels"]["admin"]["departments"], json!([{"id": "d_ops", "name": "Ops"}]));
        assert_eq!(out["levels"]["none"]["workspace_chips"], json!({"shown": [], "more": 0}));
        assert!(out.get("matches").is_none());
    }

    #[test]
    fn the_filter_is_any_of_within_a_dimension_and_all_dimensions_together() {
        let run = |f: Value| { let mut i = scoped(); i["filter"] = f; principal_levels(&i)["matches"].clone() };
        assert_eq!(run(json!({"workspaces": ["w1", "w9"]})), json!(["many"]));
        assert_eq!(run(json!({"departments": ["d_ops"]})), json!(["many", "admin"]));
        assert_eq!(run(json!({"workspaces": ["w2"], "departments": ["d_ops"]})), json!(["many"]));
        assert_eq!(run(json!({"workspaces": ["__none__"]})), json!(["admin", "none"]));
        assert_eq!(run(json!({"workspaces": [], "departments": []})), Value::Null);
    }

    #[test]
    fn what_the_viewer_may_not_see_is_never_named_or_matched() {
        let mut i = scoped();
        i["visible"] = json!({"workspaces": ["w1"], "departments": ["d_fin"]});
        i["filter"] = json!({"departments": ["d_ops"]});
        let out = principal_levels(&i);
        assert_eq!(out["levels"]["many"]["workspaces"], json!([{"id": "w1", "name": "A"}]));
        assert_eq!(out["levels"]["many"]["departments"], json!([{"id": "d_fin", "name": "Finance"}]));
        assert_eq!(out["levels"]["admin"]["departments"], json!([]));
        assert_eq!(out["matches"], json!([]));
        // the level itself is unchanged by what is hidden
        assert_eq!(out["levels"]["admin"]["level"], json!("department"));
    }

    fn ask(page: &str, f: Value, level: &str, dept: &str, ws: &str) -> Value {
        resolve(&json!({"page": page, "facts": f, "requested": {"level": level, "department": dept, "workspace": ws}}))
    }

    #[test]
    fn every_nav_and_admin_page_has_a_row_with_a_valid_default() {
        // the dashboard's NAV_PAGES and ADMIN_PAGES keys (a JS-side test keeps this list equal to the real keys)
        for key in ["overview", "control-tower", "runs", "incidents", "debug", "quality", "offline-eval", "compare", "guard",
            "cost", "audit", "coverage", "connect", "applications", "explore", "context-catalog", "agents", "tools", "projects", "settings",
            "account", "users", "groups", "roles", "tokens", "grants", "org-monitor", "departments", "workspaces",
            "collections", "namespaces", "budgets", "org-settings", "features", "configuration", "evaluation-settings",
            "privacy", "custody", "access-reviews", "org-audit", "admin-audit", "admin:cost", "admin:agents", "admin:tools", "telemetry", "telemetry-schema",
            "telemetry-me", "data-plane", "reconciliation", "dictionary", "identity", "integrations", "model-connections",
            "connectors", "gateways", "extensions", "capabilities", "compliance-frameworks", "agentic-posture", "incident-detector", "debug-setup", "setup", "get-started",
            "workspace-clients", "workspace-applications", "workspace-agents", "workspace-projects"] {
            assert!(page(key).is_some(), "no row for {key}");
        }
        for row in PAGES {
            assert!(!row.allowed.is_empty(), "{} offers no level", row.key);
            assert!(row.allowed.iter().all(|l| LEVELS.contains(l)), "{} lists an unknown level", row.key);
            // widest-first, so the default (the first level held and allowed) is always inside the allowed set
            let mut order = row.allowed.iter().map(|l| LEVELS.iter().position(|x| x == l).unwrap());
            let mut prev = order.next().unwrap();
            for i in order { assert!(i > prev, "{} lists levels out of order", row.key); prev = i; }
        }
    }

    #[test]
    fn workspace_tabs_carry_the_levels_of_the_page_they_stand_for() {
        for (tab, nav) in [("workspace-clients", "connect"), ("workspace-applications", "applications"),
                           ("workspace-agents", "agents"), ("workspace-projects", "projects")] {
            let (t, n) = (page(tab).unwrap(), page(nav).unwrap());
            assert_eq!(t.allowed, n.allowed, "{tab} levels");
            assert_eq!(t.rolls_up, n.rolls_up, "{tab} roll-up");
            assert_eq!(t.attribution, n.attribution, "{tab} attribution");
        }
        assert_eq!(page("workspace-clients").unwrap().allowed, &[W]);
    }

    #[test]
    fn context_catalog_is_a_governance_row_and_explore_stays_workspace_scoped() {
        let c = page("context-catalog").unwrap();
        assert_eq!(c.allowed, &[O, D, W]);
        assert!(c.rolls_up, "a parent level aggregates its catalog nodes");
        assert_eq!(c.attribution, "catalog_node");
        // the existing role-view key is unchanged
        assert_eq!(page("explore").unwrap().allowed, &[W]);
    }

    #[test]
    fn org_admin_gets_every_level_and_every_department() {
        let r = ask("overview", facts(true, &[], &[]), "", "", "");
        assert_eq!(r["levels"], json!(["org", "department", "workspace"]));
        assert_eq!(r["default_level"], json!("org"));
        assert_eq!(r["departments"].as_array().unwrap().len(), 2);
        assert_eq!(r["workspaces"].as_array().unwrap().len(), 3);
        assert_eq!(r["selected"]["workspace_ids"], json!(["ws_f1", "ws_f2", "ws_o1"]));
    }

    #[test]
    fn department_admin_with_no_membership_sees_department_and_workspace_of_their_department_only() {
        let r = ask("overview", facts(false, &["dept_fin"], &[]), "", "", "");
        assert_eq!(r["levels"], json!(["department", "workspace"]));
        assert_eq!(r["departments"].as_array().unwrap().len(), 1);
        assert_eq!(r["departments"][0]["name"], json!("Finance"));
        let ids: Vec<&str> = r["workspaces"].as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["ws_f1", "ws_f2"]);
        assert_eq!(r["selected"]["level"], json!("department"));
        assert_eq!(r["selected"]["workspace_ids"], json!(["ws_f1", "ws_f2"]));
    }

    #[test]
    fn plain_member_gets_workspace_only() {
        let r = ask("overview", facts(false, &[], &["ws_f1"]), "", "", "ws_f1");
        assert_eq!(r["levels"], json!(["workspace"]));
        assert_eq!(r["collapsed"], json!(true));
        assert_eq!(r["selected"]["via"], json!("member"));
    }

    #[test]
    fn a_level_the_viewer_does_not_hold_is_denied_never_empty() {
        for lvl in ["org", "department"] {
            let r = ask("runs", facts(false, &[], &["ws_f1"]), lvl, "dept_fin", "ws_f1");
            assert_eq!(r["denied"], json!("level_not_allowed"), "{lvl}");
            assert!(r["selected"].is_null());
        }
        // a department admin of Finance cannot pick Ops, nor the org level
        let f = facts(false, &["dept_fin"], &[]);
        assert_eq!(ask("runs", f.clone(), "department", "dept_ops", "")["denied"], json!("level_not_allowed"));
        assert_eq!(ask("runs", f.clone(), "org", "", "")["denied"], json!("level_not_allowed"));
        assert_eq!(ask("runs", f.clone(), "workspace", "", "ws_o1")["denied"], json!("level_not_allowed"));
        assert_eq!(ask("runs", f, "workspace", "", "ws_f2")["selected"]["via"], json!("department"));
    }

    #[test]
    fn a_page_that_does_not_offer_a_level_denies_it() {
        // pages with no workspace on their rows (debug) stay organization-only
        let r = ask("debug", facts(true, &[], &[]), "department", "dept_fin", "");
        assert_eq!(r["denied"], json!("level_not_allowed"));
        assert_eq!(ask("debug", facts(true, &[], &[]), "", "", "")["selected"]["level"], json!("org"));
    }

    #[test]
    fn department_level_without_a_named_department_covers_every_administered_one() {
        let r = ask("cost", facts(false, &["dept_fin", "dept_ops"], &[]), "department", "", "");
        assert_eq!(r["selected"]["workspace_ids"], json!(["ws_f1", "ws_f2", "ws_o1"]));
    }

    #[test]
    fn local_mode_collapses_to_one_level() {
        let mut f = facts(true, &[], &["ws_f1"]);
        f["local"] = json!(true);
        let r = ask("overview", f.clone(), "", "", "ws_f1");
        assert_eq!(r["levels"], json!(["workspace"]));
        assert_eq!(r["collapsed"], json!(true));
        assert_eq!(ask("overview", f, "org", "", "")["denied"], json!("level_not_allowed"));
    }

    #[test]
    fn unknown_page_and_bad_input_are_errors() {
        assert_eq!(resolve(&json!({"page": "nope"}))["denied"], json!("unknown_page"));
        assert_eq!(serde_json::from_str::<Value>(&resolve_json("not json")).unwrap()["error"], json!("bad_input"));
    }

    // -- view as ---------------------------------------------------------------------------------------------------

    fn va(real: Value, kind: &str, dept: &str, ws: &str) -> Value {
        view_as(&json!({"facts": real, "target": {"kind": kind, "department": dept, "workspace": ws}}))
    }

    fn page_for(out: &Value, page: &str, level: &str, dept: &str, ws: &str) -> Value {
        assert_eq!(out["ok"], json!(true), "{out}");
        resolve(&json!({"page": page, "facts": out["facts"], "requested": {"level": level, "department": dept, "workspace": ws}}))
    }

    #[test]
    fn an_org_admin_previewing_a_department_sees_exactly_what_that_department_admin_sees() {
        let out = va(facts(true, &[], &[]), "department", "dept_fin", "");
        assert_eq!(out["label"], json!("Department admin of Finance"));
        let preview = page_for(&out, "overview", "", "", "");
        let real = ask("overview", facts(false, &["dept_fin"], &[]), "", "", "");
        for k in ["levels", "default_level", "departments", "workspaces", "selected"] { assert_eq!(preview[k], real[k], "{k}"); }
        assert_eq!(preview["levels"], json!(["department", "workspace"]));
        assert_eq!(preview["selected"]["workspace_ids"], json!(["ws_f1", "ws_f2"]));
        assert_eq!(page_for(&out, "runs", "department", "dept_ops", "")["denied"], json!("level_not_allowed"));
        assert_eq!(page_for(&out, "runs", "org", "", "")["denied"], json!("level_not_allowed"));
        assert_eq!(page_for(&out, "runs", "workspace", "", "ws_o1")["denied"], json!("level_not_allowed"));
    }

    #[test]
    fn a_workspace_preview_holds_one_workspace_and_no_wider_level() {
        for kind in ["workspace_admin", "member"] {
            let out = va(facts(true, &[], &[]), kind, "", "ws_o1");
            let r = page_for(&out, "overview", "", "", "ws_o1");
            assert_eq!(r["levels"], json!(["workspace"]), "{kind}");
            assert_eq!(r["workspaces"].as_array().unwrap().len(), 1);
            assert_eq!(page_for(&out, "overview", "org", "", "")["denied"], json!("level_not_allowed"));
            assert_eq!(page_for(&out, "overview", "workspace", "", "ws_f1")["denied"], json!("level_not_allowed"));
        }
        assert_eq!(va(facts(true, &[], &[]), "member", "", "ws_o1")["label"], json!("Member of O1"));
        assert_eq!(va(facts(true, &[], &[]), "workspace_admin", "", "ws_f1")["label"], json!("Workspace admin of F1"));
    }

    #[test]
    fn the_org_preview_is_the_org_admins_own_view() {
        let r = page_for(&va(facts(true, &[], &[]), "org", "", ""), "overview", "", "", "");
        assert_eq!(r["levels"], json!(["org", "department", "workspace"]));
        assert_eq!(r["selected"]["workspace_ids"], json!(["ws_f1", "ws_f2", "ws_o1"]));
    }

    #[test]
    fn a_role_above_the_viewers_own_is_refused() {
        let dept_admin = facts(false, &["dept_fin"], &[]);
        assert_eq!(va(dept_admin.clone(), "org", "", "")["denied"], json!("role_above_own"));
        let member = facts(false, &[], &["ws_f1"]);
        for k in ["org", "department", "workspace_admin"] {
            assert_eq!(va(member.clone(), k, "dept_fin", "ws_f1")["denied"], json!("role_above_own"), "{k}");
        }
        // a department admin may preview inside their own department only
        assert_eq!(va(dept_admin.clone(), "department", "dept_ops", "")["denied"], json!("unknown_target"));
        assert_eq!(va(dept_admin.clone(), "member", "", "ws_o1")["denied"], json!("unknown_target"));
        assert_eq!(va(dept_admin, "member", "", "ws_f2")["ok"], json!(true));
        assert_eq!(va(facts(false, &[], &[]), "member", "", "ws_f1")["denied"], json!("role_above_own"));
    }

    #[test]
    fn a_preview_never_grants_more_than_the_real_facts_and_refuses_odd_targets() {
        let real = facts(true, &[], &[]);
        let ids = |v: &Value| v["workspaces"].as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap().to_string()).collect::<BTreeSet<_>>();
        let universe = ids(&ask("overview", real.clone(), "", "", ""));
        for (k, d, w) in [("department", "dept_fin", ""), ("department", "dept_ops", ""), ("workspace_admin", "", "ws_f1"), ("member", "", "ws_o1")] {
            assert!(ids(&page_for(&va(real.clone(), k, d, w), "overview", "", "", w)).is_subset(&universe));
        }
        assert_eq!(va(real.clone(), "department", "nope", "")["denied"], json!("unknown_target"));
        assert_eq!(va(real.clone(), "member", "", "nope")["denied"], json!("unknown_target"));
        assert_eq!(va(real.clone(), "owner", "", "")["denied"], json!("unknown_target"));
        let mut local = real;
        local["local"] = json!(true);
        assert_eq!(va(local, "member", "", "ws_f1")["denied"], json!("local_install"));
        assert_eq!(serde_json::from_str::<Value>(&view_as_json("x")).unwrap()["denied"], json!("bad_input"));
    }
}
