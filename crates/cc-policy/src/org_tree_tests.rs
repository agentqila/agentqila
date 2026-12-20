use super::*;

/// 3 departments, 6 workspaces: Finance (f1, f2), Ops (o1, o2), Legal (l1, l2).
fn facts(org_admin: bool, admin_of: &[&str], member_of: &[&str]) -> Value {
    let ws = |id: &str, name: &str, dep: &str| json!({"id": id, "name": name, "department_id": dep, "member": member_of.contains(&id), "ws_admin": false});
    json!({"local": false, "org_admin": org_admin, "org": {"id": "org_default", "name": "Acme"},
        "departments": [
            {"id": "dep_fin", "name": "Finance", "workspaces": ["f1", "f2"], "metrics": admin_of.contains(&"dep_fin")},
            {"id": "dep_ops", "name": "Ops", "workspaces": ["o1", "o2"], "metrics": admin_of.contains(&"dep_ops")},
            {"id": "dep_leg", "name": "Legal", "workspaces": ["l1", "l2"], "metrics": admin_of.contains(&"dep_leg")}],
        "workspaces": [ws("f1", "Fin One", "dep_fin"), ws("f2", "Fin Two", "dep_fin"), ws("o1", "Ops One", "dep_ops"),
                       ws("o2", "Ops Two", "dep_ops"), ws("l1", "Legal One", "dep_leg"), ws("l2", "Legal Two", "dep_leg")],
        "permissions": {"members": true, "budget": true, "features": true},
        "data": {"people": {"f1": 3, "f2": 2, "o1": 4, "o2": 1, "l1": 5, "l2": 0}, "issues": {"f1": 1, "o2": 2},
                 "critical": {"o2": 1}, "catalogs": {"f1": 2},
                 "budget": {"f1": {"limit_usd": 100.0, "warn_pct": 80, "enforce": "warn", "spent_usd": 90.0},
                            "f2": {"limit_usd": 50.0, "warn_pct": 80, "enforce": "block", "spent_usd": 60.0}},
                 "compliance": {"enabled": 1, "gaps": 2}}})
}

fn ask(f: Value, req: Value) -> Value { tree(&json!({"facts": f, "request": req})) }
fn ids(o: &Value) -> Vec<String> { o["nodes"].as_array().unwrap().iter().map(|n| n["id"].as_str().unwrap().to_string()).collect() }

#[test]
fn org_admin_sees_every_node_and_the_org_is_the_root() {
    let o = ask(facts(true, &[], &[]), json!({}));
    assert_eq!(o["denied"], Value::Null);
    let got = ids(&o);
    for id in ["org_default", "dep_fin", "dep_ops", "dep_leg"] { assert!(got.contains(&id.to_string()), "{id}"); }
    assert_eq!(o["selected"]["id"], "org_default");
    assert_eq!(o["viewer"]["levels"], json!(["org", "department", "workspace"]));
    let tabs: Vec<&str> = o["tabs"].as_array().unwrap().iter().map(|t| t["key"].as_str().unwrap()).collect();
    assert_eq!(tabs, ["overview", "members", "monitor", "cost", "features", "connectors", "compliance"]);
}

#[test]
fn department_admin_sees_only_their_branch_and_the_org_only_as_a_breadcrumb() {
    let f = facts(false, &["dep_fin"], &[]);
    let o = ask(f.clone(), json!({}));
    let got = ids(&o);
    assert!(got.contains(&"org_default".to_string()) && got.contains(&"dep_fin".to_string()));
    assert!(!got.contains(&"dep_ops".to_string()) && !got.contains(&"dep_leg".to_string()), "siblings are absent");
    let org = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "org_default").unwrap();
    assert_eq!(org["selectable"], false);
    assert!(org["badges"].is_null() && org["status"].is_null(), "no counts on the breadcrumb");
    assert_eq!(o["selected"]["id"], "dep_fin");
    // nothing about other departments anywhere in the payload
    let all = o.to_string();
    for leak in ["Ops", "Legal", "o1", "l1"] { assert!(!all.contains(&format!("\"{leak}")), "leaked {leak}"); }
    // the org-wide badge is not given; Finance counts cover Finance only
    let fin = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "dep_fin").unwrap();
    assert_eq!(fin["badges"]["people"], 5);
    assert_eq!(fin["badges"]["workspaces"], 2);
    // another department, or the org, is denied, never empty
    assert_eq!(ask(f.clone(), json!({"select": "dep_ops"}))["denied"], "level_not_allowed");
    assert_eq!(ask(f.clone(), json!({"select": "org_default"}))["denied"], "level_not_allowed");
    assert_eq!(ask(f, json!({"select": "nope"}))["denied"], "level_not_allowed", "nobody but an org admin learns a node does not exist");
    assert_eq!(ask(facts(true, &[], &[]), json!({"select": "nope"}))["denied"], "unknown_node");
}

#[test]
fn workspace_admin_and_member_see_only_their_workspace_read_only_where_not_admin() {
    let f = facts(false, &[], &["o2"]);
    let o = ask(f, json!({}));
    let got = ids(&o);
    assert!(got.contains(&"o2".to_string()) && !got.contains(&"o1".to_string()) && !got.contains(&"dep_fin".to_string()));
    assert_eq!(o["selected"]["id"], "o2");
    assert_eq!(o["selected"]["editable"], false, "a plain member only looks");
    assert_eq!(o["viewer"]["levels"], json!(["workspace"]));
}

#[test]
fn counts_roll_up_by_summing_children_for_every_viewer() {
    for f in [facts(true, &[], &[]), facts(false, &["dep_fin", "dep_ops"], &[]), facts(false, &[], &["f1", "o1", "o2"])] {
        let input = json!({"facts": f.clone(), "request": {}});
        let t = build(&f);
        for n in t.nodes.values().filter(|n| !n.crumb && n.kind != "workspace") {
            let (w, p, i) = counts(&input, &n.id).unwrap();
            let kids = t.children.get(&n.id).cloned().unwrap_or_default();
            let (mut kw, mut kp, mut ki) = (0, 0, 0);
            for k in kids.iter().filter(|k| !t.nodes[*k].crumb) {
                let (a, b, c) = counts(&input, k).unwrap();
                kw += a; kp += b; ki += c;
            }
            assert_eq!((w, p, i), (kw, kp, ki), "{}", n.id);
        }
    }
}

#[test]
fn statuses_say_what_they_mean_in_words_and_roll_up_worst_first() {
    let o = ask(facts(true, &[], &[]), json!({}));
    let org = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "org_default").unwrap();
    assert_eq!(org["status"]["budget"]["level"], "bad", "f2 is over its limit");
    assert_eq!(org["status"]["budget"]["word"], "Budget: over limit");
    assert_eq!(org["status"]["incidents"]["level"], "bad", "o2 has a critical incident");
    assert_eq!(org["status"]["compliance"]["level"], "warn");
    let ops = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "dep_ops").unwrap();
    assert_eq!(ops["status"]["budget"]["level"], "none");
    assert_eq!(ops["status"]["compliance"]["word"], "Compliance: organization level");
    let leg = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "dep_leg").unwrap();
    assert_eq!(leg["status"]["incidents"]["level"], "ok");
}

#[test]
fn children_are_paged_by_fifty_with_a_cursor_and_the_true_set_size() {
    let mut f = facts(true, &[], &[]);
    let mut wss = vec![];
    let mut fin = vec![];
    for i in 0..120 { let id = format!("w{i:03}"); fin.push(json!(id)); wss.push(json!({"id": id, "name": format!("Space {i:03}"), "department_id": "dep_fin", "member": false})); }
    f["workspaces"] = json!(wss);
    f["departments"][0]["workspaces"] = json!(fin);
    let p1 = ask(f.clone(), json!({"parent": "dep_fin"}));
    assert_eq!(p1["nodes"].as_array().unwrap().len(), 50);
    assert_eq!(p1["pages"]["dep_fin"]["total"], 120);
    assert_eq!(p1["nodes"][0]["posinset"], 1);
    assert_eq!(p1["nodes"][0]["setsize"], 120);
    let p2 = ask(f.clone(), json!({"parent": "dep_fin", "after": p1["pages"]["dep_fin"]["next"]}));
    assert_eq!(p2["nodes"][0]["posinset"], 51);
    let p3 = ask(f.clone(), json!({"parent": "dep_fin", "after": p2["pages"]["dep_fin"]["next"]}));
    assert_eq!(p3["nodes"].as_array().unwrap().len(), 20);
    assert!(p3["pages"]["dep_fin"]["next"].is_null());
    assert_eq!(ask(f, json!({"parent": "dep_fin", "limit": 500}))["nodes"].as_array().unwrap().len(), 50, "the page size is capped");
}

#[test]
fn search_returns_matches_with_their_ancestors_in_one_call() {
    let o = ask(facts(true, &[], &[]), json!({"q": "legal two"}));
    assert_eq!(ids(&o), ["org_default", "dep_leg", "l2"]);
    assert_eq!(o["matches"]["total"], 1);
    assert_eq!(o["matches"]["expand"], json!(["org_default", "dep_leg"]));
    // a department admin cannot find a sibling by search
    let d = ask(facts(false, &["dep_fin"], &[]), json!({"q": "ops"}));
    assert!(d["nodes"].as_array().unwrap().is_empty());
}

#[test]
fn a_thousand_workspaces_first_screen_is_small_and_fast_and_counts_are_summed_not_walked() {
    let mut f = facts(true, &[], &[]);
    let (mut deps, mut wss) = (vec![], vec![]);
    for d in 0..50 {
        let mut ws = vec![];
        for w in 0..20 { let id = format!("w{d}_{w}"); ws.push(json!(id)); wss.push(json!({"id": id, "name": id, "department_id": format!("d{d}"), "member": false})); }
        deps.push(json!({"id": format!("d{d}"), "name": format!("Dept {d:02}"), "workspaces": ws, "metrics": false}));
    }
    f["departments"] = json!(deps);
    f["workspaces"] = json!(wss);
    let t0 = std::time::Instant::now();
    let o = ask(f, json!({}));
    assert!(t0.elapsed().as_millis() < 300, "first screen under 300 ms");
    assert_eq!(o["nodes"].as_array().unwrap().len(), 51, "root plus 50 departments, no workspace");
}

#[test]
fn local_install_is_the_real_tree_organization_general_default_with_the_placeholder_flag() {
    let f = json!({"local": true, "org_admin": true, "org": {"id": "org_default", "name": "Acme"}, "departments": [],
                   "workspaces": [{"id": "ws_default", "name": "Default", "department_id": "", "member": true}],
                   "permissions": {"members": true, "budget": true, "features": true}});
    let o = ask(f.clone(), json!({}));
    assert_eq!(o["viewer"]["placeholder"], true);
    assert_eq!(o["viewer"]["single_node"], false);
    assert_eq!(o["viewer"]["levels"], json!(["org", "department", "workspace"]));
    assert_eq!(ids(&o), ["org_default", "dept_general"], "the root is the named organization, then its one department");
    assert_eq!(o["nodes"][0]["name"], "Acme");
    let kids = ask(f.clone(), json!({"parent": "org_default"}));
    assert_eq!(ids(&kids), ["dept_general"]);
    assert_eq!(kids["nodes"][0]["name"], "General");
    let ws = ask(f.clone(), json!({"parent": "dept_general"}));
    assert_eq!(ids(&ws), ["ws_default"]);
    assert_eq!(ws["nodes"][0]["name"], "Default");
    assert_eq!(ask(f.clone(), json!({"select": "ws_default"}))["selected"]["editable"], true);
    assert_eq!(ask(f, json!({"select": "dep_x"}))["denied"], "unknown_node");
}

#[test]
fn a_shared_tree_is_not_a_placeholder() {
    let o = ask(facts(true, &[], &[]), json!({}));
    assert_eq!(o["viewer"]["placeholder"], false);
}

#[test]
fn multi_org_is_never_summed_the_tree_root_is_the_viewers_org() {
    let o = ask(facts(true, &[], &[]), json!({}));
    assert_eq!(o["viewer"]["org_id"], "org_default");
    assert_eq!(o["nodes"][0]["kind"], "org");
    assert_eq!(o["nodes"][0]["parent_id"], Value::Null);
}

#[test]
fn a_workspace_expands_into_groups_and_each_group_loads_on_expand() {
    let mut f = facts(true, &[], &[]);
    f["data"]["agents"] = json!({"f1": 3});
    f["data"]["workflows"] = json!({"f1": 1});
    f["catalog_children"] = json!({"grp:f1:data": [{"id": "cat:f1:cat_a", "name": "Finance data", "kind": "catalog", "child_count": 2}]});
    // Agents, Workflows and Data, each with its count; an empty group is not drawn
    let o = ask(f.clone(), json!({"parent": "f1"}));
    let names: Vec<&str> = o["nodes"].as_array().unwrap().iter().map(|n| n["name"].as_str().unwrap()).collect();
    assert_eq!(names, ["Agents", "Workflows", "Data"]);
    assert_eq!(o["nodes"][0]["id"], "grp:f1:agents");
    assert_eq!(o["nodes"][0]["child_count"], 3);
    assert!(ask(facts(true, &[], &[]), json!({"parent": "f2"}))["nodes"].as_array().unwrap().is_empty(), "no agents, no workflows, no data: nothing below");
    let ws = ask(f.clone(), json!({"select": "dep_fin"}))["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "f1").cloned().unwrap();
    assert_eq!(ws["has_children"], true);
    // the Data group holds the catalogs, read only
    let d = ask(f.clone(), json!({"parent": "grp:f1:data"}));
    assert_eq!(d["nodes"][0]["kind"], "catalog");
    assert_eq!(d["nodes"][0]["selectable"], false);
    assert_eq!(d["nodes"][0]["depth"], 4);
    // selecting a workspace brings its groups with it
    assert!(ids(&ask(f, json!({"select": "f1"}))).contains(&"grp:f1:agents".to_string()));
}

fn agent_item(name: &str, first_age: f64, age: f64) -> Value {
    json!({"id": format!("agent:f1:{name}"), "name": name, "kind": "agent", "child_count": 0, "runs_7d": 4, "cost_7d": 1.239,
           "age_s": age, "first_age_s": first_age, "detail": "/w/f1/agents"})
}

#[test]
fn agents_are_leaves_with_activity_a_new_chip_and_the_same_paging() {
    let mut f = facts(true, &[], &[]);
    f["data"]["agents"] = json!({"f1": 120});
    f["catalog_children"] = json!({"grp:f1:agents": [agent_item("fresh", 60.0, 30.0), agent_item("old", 90.0 * 86_400.0, 10.0 * 86_400.0)]});
    f["catalog_totals"] = json!({"grp:f1:agents": 120});
    let o = ask(f.clone(), json!({"parent": "grp:f1:agents"}));
    let (fresh, old) = (&o["nodes"][0], &o["nodes"][1]);
    assert_eq!((fresh["kind"].as_str().unwrap(), fresh["selectable"].clone(), fresh["chip"].clone()), ("agent", json!(true), json!("New")));
    assert!(old["chip"].is_null(), "only the first day carries the chip");
    assert_eq!(fresh["status"]["activity"]["level"], "ok");
    assert_eq!(old["status"]["activity"]["level"], "none");
    assert_eq!(old["status"]["activity"]["word"], "Idle: not seen for over 7 days");
    assert_eq!(fresh["badges"]["runs"], 4);
    assert_eq!(fresh["badges"]["cost_usd"], 1.24);
    assert_eq!(fresh["setsize"], 120);
    assert_eq!(o["pages"]["grp:f1:agents"]["total"], 120);
    assert_eq!(o["pages"]["grp:f1:agents"]["next"], "2");
    // the next page continues the numbering
    let p2 = ask(f.clone(), json!({"parent": "grp:f1:agents", "after": "2"}));
    assert_eq!(p2["nodes"][0]["posinset"], 3);
    // visibility: the Finance department admin sees Finance agents, not Ops ones; nobody sees a foreign workspace's group
    let dep = facts(false, &["dep_fin"], &[]);
    let mut g = dep.clone();
    g["data"]["agents"] = json!({"f1": 2, "o1": 5});
    g["catalog_children"] = f["catalog_children"].clone();
    assert_eq!(ask(g.clone(), json!({"parent": "grp:f1:agents"}))["denied"], Value::Null);
    assert_eq!(ask(g.clone(), json!({"parent": "grp:o1:agents"}))["denied"], "level_not_allowed");
    assert_eq!(ask(g.clone(), json!({"select": "agent:o1:x"}))["denied"], "level_not_allowed");
    assert!(!ask(g, json!({}))["nodes"].to_string().contains("o1"));
}

#[test]
fn a_leaf_carries_its_incident_dot_guard_blocks_and_pending_approvals() {
    let mut f = facts(true, &[], &[]);
    f["data"]["agents"] = json!({"f1": 3});
    let quiet = agent_item("quiet", 60.0, 30.0);
    let mut hot = agent_item("hot", 60.0, 30.0);
    hot["incidents"] = json!(2); hot["critical"] = json!(1); hot["blocks_7d"] = json!(3);
    let mut blocked = agent_item("blocked", 60.0, 30.0);
    blocked["blocks_7d"] = json!(1);
    f["catalog_children"] = json!({"grp:f1:agents": [quiet, hot.clone(), blocked]});
    let o = ask(f.clone(), json!({"parent": "grp:f1:agents"}));
    let by = |n: &str| o["nodes"].as_array().unwrap().iter().find(|x| x["name"] == n).unwrap().clone();
    assert_eq!(by("quiet")["status"]["incidents"]["level"], "ok");
    assert_eq!(by("hot")["status"]["incidents"]["level"], "bad");
    assert_eq!(by("hot")["badges"]["incidents"], 2);
    assert_eq!(by("hot")["badges"]["blocks"], 3);
    assert_eq!(by("blocked")["status"]["incidents"]["level"], "warn", "a block without an incident still warns, in words");
    // the selected leaf's Overview: the same figures as facts, the dot, the pending approvals and the links given
    f["leaf"] = json!({"id": "agent:f1:hot", "name": "hot", "kind": "agent", "detail": "/w/f1/agents", "workspace_name": "Fin One", "runs_7d": 4, "cost_7d": 1.0,
        "first_age_s": 9e9, "age_s": 30.0, "incidents": 2, "critical": 1, "blocks_7d": 3, "pending_approvals": 5, "tools": [],
        "links": [{"label": "Open incidents", "to": "/w/f1/incidents"}]});
    f["catalog_children"] = json!({"grp:f1:agents": [hot]});
    let t = ask(f, json!({"select": "agent:f1:hot", "tab": "overview"}))["tab"].clone();
    let row = |l: &str| t["facts"].as_array().unwrap().iter().find(|r| r["label"] == l).unwrap()["value"].clone();
    assert_eq!(row("Open incidents"), 2);
    assert_eq!(row("Guard blocks (7 days)"), 3);
    assert_eq!(t["status"]["incidents"]["level"], "bad");
    assert_eq!(t["pending_approvals"], 5);
}

#[test]
fn selecting_an_agent_gives_an_overview_with_read_only_tool_provenance() {
    let mut f = facts(true, &[], &[]);
    f["data"]["agents"] = json!({"f1": 1});
    f["catalog_children"] = json!({"grp:f1:agents": [agent_item("fresh", 60.0, 30.0)]});
    f["leaf"] = json!({"id": "agent:f1:fresh", "name": "fresh", "kind": "agent", "detail": "/w/f1/agents", "workspace_name": "Fin One", "runs_7d": 4, "cost_7d": 1.239,
        "first_age_s": 60.0, "age_s": 30.0, "first_seen": "2026-11-23T10:00:00Z", "last_seen": "2026-11-23T10:01:00Z", "model": "m", "owner": "ann",
        "registered": false, "tools": ["bash", "read"], "links": [{"label": "Open Agents", "to": "/w/f1/agents"}]});
    let o = ask(f.clone(), json!({"select": "agent:f1:fresh", "tab": "overview"}));
    assert_eq!(o["denied"], Value::Null, "{o}");
    assert_eq!(o["selected"]["kind"], "agent");
    assert_eq!(o["selected"]["view_as_context"]["workspace"], "f1");
    let crumbs: Vec<&str> = o["selected"]["breadcrumb"].as_array().unwrap().iter().map(|c| c["name"].as_str().unwrap()).collect();
    assert_eq!(crumbs, ["Acme", "Finance", "Fin One", "Agents"]);
    assert_eq!(o["tabs"].as_array().unwrap().len(), 1, "an agent has an Overview only");
    assert!(ids(&o).contains(&"agent:f1:fresh".to_string()) && ids(&o).contains(&"grp:f1:agents".to_string()));
    let t = &o["tab"];
    assert_eq!(t["new"], true);
    assert_eq!(t["tools"][0]["here"], "not_overridable");
    assert_eq!(t["tools"][0]["editable"], false);
    assert_eq!(t["tools"][0]["source"]["name"], "Fin One");
    assert_eq!(t["status"]["activity"]["level"], "ok");
    assert_eq!(t["links"][0]["to"], "/w/f1/agents");
    // a leaf with no fact is unknown to an org admin and denied to anyone else
    let mut g = f.clone();
    g["leaf"] = Value::Null;
    assert_eq!(ask(g.clone(), json!({"select": "agent:f1:fresh"}))["denied"], "unknown_node");
    // a workspace with no agents says how they get here
    let none = ask(facts(true, &[], &[]), json!({"select": "f2", "tab": "overview"}));
    assert_eq!(none["tab"]["agents_note"], "No agents yet. They appear here automatically when they make their first request.");
    assert!(none["tab"]["links"].as_array().unwrap().iter().any(|l| l["to"] == "/w/f2/connect"));
}

#[test]
fn agents_seen_without_a_workspace_are_unassigned_for_org_admins_only() {
    let mut f = facts(true, &[], &[]);
    f["data"]["agents"] = json!({"_unassigned": 2});
    f["catalog_children"] = json!({"grp:_unassigned:agents": [{"id": "agent:_unassigned:stray", "name": "stray", "kind": "agent", "runs_7d": 1, "age_s": 5.0, "first_age_s": 5.0, "detail": "/account/agents"}]});
    let o = ask(f.clone(), json!({}));
    let un = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "grp:_unassigned:agents").cloned().expect("the Unassigned group");
    assert_eq!((un["name"].clone(), un["has_children"].clone(), un["selectable"].clone()), (json!("Unassigned"), json!(true), json!(false)));
    let kids = ask(f.clone(), json!({"parent": "grp:_unassigned:agents"}));
    assert_eq!(kids["nodes"][0]["name"], "stray");
    assert_eq!(kids["nodes"][0]["chip"], "New");
    // not for a department admin, who gets neither the group nor its children
    let mut d = facts(false, &["dep_fin"], &[]);
    d["data"]["agents"] = json!({"_unassigned": 2});
    d["catalog_children"] = f["catalog_children"].clone();
    assert!(!ask(d.clone(), json!({}))["nodes"].to_string().contains("Unassigned"));
    assert_eq!(ask(d, json!({"parent": "grp:_unassigned:agents"}))["denied"], "level_not_allowed");
}

// ---- tabs ----

fn tab(f: Value, select: &str, name: &str) -> Value {
    let o = ask(f, json!({"select": select, "tab": name}));
    assert_eq!(o["denied"], Value::Null, "{o}");
    o["tab"].clone()
}

#[test]
fn budget_at_a_workspace_is_editable_by_its_layer_and_derived_above() {
    let t = tab(facts(true, &[], &[]), "f1", "cost");
    assert_eq!(t["settings"][0]["editable"], true);
    assert_eq!(t["settings"][0]["here"], "set_here");
    assert_eq!(t["options"]["enforce"].as_array().unwrap().len(), 2, "enforce is a dropdown from Rust");
    assert_eq!(t["current"]["headroom_usd"], 10.0);
    let d = tab(facts(true, &[], &[]), "dep_fin", "cost");
    assert_eq!(d["derived"]["limit_usd"], 150.0);
    assert_eq!(d["derived"]["spent_usd"], 150.0);
    assert_eq!(d["settings"][0]["editable"], false);
    assert_eq!(d["settings"][0]["here"], "not_overridable");
    assert_eq!(d["children"].as_array().unwrap().len(), 2);
    let ops = tab(facts(true, &[], &[]), "dep_ops", "cost");
    assert_eq!(ops["derived"]["unbudgeted"], 2);
    assert!(ops["derived"]["limit_usd"].is_null());
    // a member sees the budget, read-only with a reason
    let m = tab(facts(false, &[], &["f1"]), "f1", "cost");
    assert_eq!(m["settings"][0]["editable"], false);
    assert!(!m["settings"][0]["why"].as_str().unwrap().is_empty());
}

#[test]
fn a_department_admin_edits_budget_and_features_of_their_own_departments_workspaces_only() {
    // permissions say the role has no config right: the delegated rule still reaches the workspaces of the department
    let mut f = facts(false, &["dep_fin"], &[]);
    f["permissions"] = json!({"members": true, "budget": false, "features": false});
    feature_facts(&mut f, json!([]));
    assert_eq!(tab(f.clone(), "f1", "cost")["settings"][0]["editable"], true, "own department's workspace");
    let own = tab(f.clone(), "f1", "features");
    assert_eq!(own["editable"], true);
    assert!(own["rows"].as_array().unwrap().iter().any(|r| r["editable"] == true));
    // never above their level: another department is not even visible
    assert_eq!(tab(f.clone(), "dep_fin", "cost")["settings"][0]["editable"], false, "a department budget is derived");
    assert_eq!(ask(f.clone(), json!({"select": "o1", "tab": "cost"}))["denied"], "level_not_allowed");
    // a workspace admin never raises their own cap, and a member only looks
    let mut w = facts(false, &[], &["f1"]);
    w["workspaces"][0]["ws_admin"] = json!(true);
    let t = tab(w.clone(), "f1", "cost");
    assert_eq!(t["settings"][0]["editable"], false);
    assert_eq!(t["settings"][0]["code"], "above_level");
    assert_eq!(tab(w, "f1", "features")["editable"], false);
}

#[test]
fn view_as_preview_is_read_only_everywhere() {
    let mut f = facts(false, &["dep_fin"], &[]);
    f["read_only"] = json!(true);
    let o = ask(f.clone(), json!({}));
    assert_eq!(o["selected"]["editable"], false);
    for name in ["members", "cost", "features"] {
        let t = tab(f.clone(), "dep_fin", name);
        let editable_rows = t["rows"].as_array().map(|r| r.iter().filter(|x| x["editable"] == true).count()).unwrap_or(0);
        assert_eq!(editable_rows, 0, "{name}");
        assert_eq!(t["editable"].as_bool().unwrap_or(false), false);
    }
}

#[test]
fn members_carry_provenance_and_only_what_is_granted_here_is_editable() {
    let mut f = facts(true, &[], &[]);
    f["members"] = json!([
        {"person": "ann", "display": "Ann", "role": "admin", "role_label": "Workspace admin", "source": {"level": "workspace", "node_id": "f1", "name": "Fin One"}},
        {"person": "bob", "display": "Bob", "role": "department_admin", "source": {"level": "department", "node_id": "dep_fin", "name": "Finance"}},
        {"person": "cy", "display": "Cy", "role": "admin", "source": {"level": "org", "node_id": "org_default", "name": "Acme"}}]);
    let t = tab(f.clone(), "f1", "members");
    let by = |p: &str| t["rows"].as_array().unwrap().iter().find(|r| r["person"] == p).unwrap().clone();
    assert_eq!(by("ann")["here"], "set_here");
    assert_eq!(by("ann")["editable"], true);
    assert_eq!(by("bob")["here"], "inherited");
    assert_eq!(by("bob")["editable"], false);
    assert!(by("bob")["why"].as_str().unwrap().contains("Department"));
    assert_eq!(by("cy")["level"], "Organization");
    let d = tab(f, "dep_fin", "members");
    assert_eq!(d["rows"].as_array().unwrap().iter().find(|r| r["person"] == "ann").unwrap()["here"], "below");
    assert_eq!(t["options"]["roles"].as_array().unwrap().len(), 2);
}

fn feature_facts(f: &mut Value, narrowings: Value) {
    f["features"] = json!({"states": {}, "narrowings": narrowings, "names": {"org_default": "Acme", "dep_fin": "Finance"}, "department_rung": true});
}

#[test]
fn a_feature_off_at_the_org_is_inherited_and_not_overridable_below() {
    let id = fm::rows().iter().find(|r| r.switchable).unwrap().id;
    for node in ["dep_fin", "f1"] {
        let mut f = facts(true, &[], &[]);
        feature_facts(&mut f, json!([{"feature_id": id, "scope_kind": "org", "scope_id": "org_default", "state": "active"}]));
        let t = tab(f, node, "features");
        let r = t["rows"].as_array().unwrap().iter().find(|r| r["key"] == id).unwrap().clone();
        assert_eq!(r["value"], "off", "{node}");
        assert_eq!(r["here"], "not_overridable");
        assert_eq!(r["source"]["level"], "org");
        assert_eq!(r["editable"], false);
        assert_eq!(r["code"], "above_policy");
        assert!(r["why"].as_str().unwrap().contains("cannot switch it back on"));
    }
}

#[test]
fn a_workspace_that_narrows_is_overridden_here_and_the_org_switch_is_set_here() {
    let id = fm::rows().iter().find(|r| r.switchable).unwrap().id;
    let mut f = facts(true, &[], &[]);
    feature_facts(&mut f, json!([{"feature_id": id, "scope_kind": "workspace", "scope_id": "f1", "state": "active"}]));
    let r = tab(f.clone(), "f1", "features")["rows"].as_array().unwrap().iter().find(|r| r["key"] == id).unwrap().clone();
    assert_eq!((r["here"].as_str().unwrap(), r["value"].as_str().unwrap(), r["narrowing"].as_bool().unwrap()), ("overridden", "off", true));
    assert_eq!(r["editable"], true);
    feature_facts(&mut f, json!([{"feature_id": id, "scope_kind": "org", "scope_id": "org_default", "state": "active"}]));
    let r = tab(f, "org_default", "features")["rows"].as_array().unwrap().iter().find(|r| r["key"] == id).unwrap().clone();
    assert_eq!(r["here"], "set_here");
    // a lifted row narrows nothing
    let mut g = facts(true, &[], &[]);
    feature_facts(&mut g, json!([{"feature_id": id, "scope_kind": "org", "scope_id": "org_default", "state": "lifted"}]));
    let r = tab(g, "f1", "features")["rows"].as_array().unwrap().iter().find(|r| r["key"] == id).unwrap().clone();
    assert_eq!(r["value"], "on");
}

#[test]
fn the_department_rung_is_disabled_with_the_reason_until_it_exists() {
    let mut f = facts(true, &[], &[]);
    feature_facts(&mut f, json!([]));
    f["features"]["department_rung"] = json!(false);
    let t = tab(f.clone(), "dep_fin", "features");
    let rows = t["rows"].as_array().unwrap();
    assert!(rows.iter().all(|r| r["editable"] == false && r["why"].as_str().unwrap().contains("department rung")));
    f["features"]["department_rung"] = json!(true);
    let t = tab(f, "dep_fin", "features");
    assert!(t["rows"].as_array().unwrap().iter().any(|r| r["editable"] == true));
}

#[test]
fn connectors_and_compliance_below_the_org_are_read_only_with_the_reason() {
    let mut f = facts(true, &[], &[]);
    f["connectors"] = json!([{"id": "c1", "name": "Warehouse", "enabled": true, "nodes": [{"id": "ns_a", "name": "A"}, {"id": "ns_b", "name": "B"}]}]);
    f["subtree_ids"] = json!(["ns_a"]);
    f["frameworks"] = json!([{"id": "soc2", "name": "SOC 2", "enabled": true, "readiness_pct": 80}]);
    let c = tab(f.clone(), "f1", "connectors");
    let r = &c["rows"][0];
    assert_eq!(r["here"], "not_overridable");
    assert_eq!(r["mapped_here"].as_array().unwrap().len(), 1, "only the mapping inside the subtree");
    assert!(r["why"].as_str().unwrap().contains("Not overridable here"));
    assert_eq!(r["source"]["level"], "org");
    let org = tab(f.clone(), "org_default", "connectors");
    assert_eq!(org["rows"][0]["here"], "set_here");
    assert_eq!(org["rows"][0]["mapped_here"].as_array().unwrap().len(), 2);
    let k = tab(f, "dep_fin", "compliance");
    assert_eq!(k["attribution"], "organization_level");
    assert_eq!(k["rows"][0]["here"], "not_overridable");
}

#[test]
fn edit_rights_follow_the_layer_department_admin_edits_their_department_not_the_org() {
    let f = facts(false, &["dep_fin"], &[]);
    let o = ask(f.clone(), json!({"select": "dep_fin"}));
    assert_eq!(o["selected"]["editable"], true);
    let mut g = f;
    feature_facts(&mut g, json!([{"feature_id": fm::rows().iter().find(|r| r.switchable).unwrap().id, "scope_kind": "org", "scope_id": "org_default", "state": "active"}]));
    let t = tab(g, "dep_fin", "features");
    assert!(t["rows"].as_array().unwrap().iter().any(|r| r["editable"] == true), "department switches are the department admin's");
    assert!(t["rows"].as_array().unwrap().iter().any(|r| r["code"] == "above_policy"), "the org's value is not theirs to change");
}

#[test]
fn bad_input_and_unknown_tab_are_errors_not_panics() {
    assert_eq!(serde_json::from_str::<Value>(&tree_json("x")).unwrap()["error"], "bad_input");
    let o = ask(facts(true, &[], &[]), json!({"tab": "nope"}));
    assert_eq!(o["tab"]["error"], "unknown_tab");
}


#[test]
fn the_organization_has_its_own_name_and_a_placeholder_until_one_is_chosen() {
    let o = ask(facts(true, &[], &[]), json!({}));
    let root = &o["nodes"][0];
    assert_eq!(root["name"], "Acme");
    assert_eq!(root["named"], true);
    assert_eq!(o["selected"]["can_rename"], true);
    for seed in ["Organization", "", "  "] {
        let mut f = facts(true, &[], &[]);
        f["org"]["name"] = json!(seed);
        let o = ask(f, json!({}));
        assert_eq!(o["nodes"][0]["name"], "Your organization", "{seed:?}");
        assert_eq!(o["selected"]["named"], false);
    }
    // a department admin sees the org only as a path, under its name, and may not rename it
    let d = ask(facts(false, &["dep_fin"], &[]), json!({}));
    assert_eq!(d["nodes"][0]["name"], "Acme");
    assert_eq!(d["selected"]["can_rename"], false);
    // a preview never renames
    let mut f = facts(true, &[], &[]);
    f["read_only"] = json!(true);
    assert_eq!(ask(f, json!({}))["selected"]["can_rename"], false);
}

#[test]
fn org_name_validation_trims_and_bounds() {
    assert_eq!(org_name_check("  Acme Corp  ")["name"], "Acme Corp");
    assert_eq!(org_name_check("")["error"], "empty");
    assert_eq!(org_name_check("   ")["error"], "empty");
    assert_eq!(org_name_check(&"x".repeat(81))["error"], "too_long");
    assert_eq!(org_name_check(&"x".repeat(80))["ok"], true);
    assert_eq!(org_name_check("a\u{0}b")["error"], "control_chars");
    assert_eq!(org_name_check("a\nb")["error"], "control_chars");
    assert_eq!(org_name_check("Société Générale 東京")["ok"], true);
    assert_eq!(serde_json::from_str::<Value>(&org_name_check_json("ok")).unwrap()["name"], "ok");
}

// ---- Monitor and Cost tabs (each level's own roll-up and spend) ----

fn tab_keys(o: &Value) -> Vec<String> { o["tabs"].as_array().unwrap().iter().map(|t| t["key"].as_str().unwrap().to_string()).collect() }

#[test]
fn monitor_tab_is_offered_by_level_and_viewer() {
    // org admin: every level
    for node in ["org_default", "dep_fin", "f1"] {
        assert!(tab_keys(&ask(facts(true, &[], &[]), json!({"select": node}))).contains(&"monitor".to_string()), "{node}");
    }
    // department admin: their department and its workspaces
    let f = facts(false, &["dep_fin"], &[]);
    assert!(tab_keys(&ask(f.clone(), json!({"select": "dep_fin"}))).contains(&"monitor".to_string()));
    assert!(tab_keys(&ask(f.clone(), json!({"select": "f1"}))).contains(&"monitor".to_string()));
    // a plain member of a workspace sees Cost (read-only) but no Monitor, and asking for it is the same denial as any level
    let m = facts(false, &[], &["f1"]);
    let o = ask(m.clone(), json!({"select": "f1"}));
    assert!(!tab_keys(&o).contains(&"monitor".to_string()) && tab_keys(&o).contains(&"cost".to_string()));
    assert_eq!(ask(m, json!({"select": "f1", "tab": "monitor"}))["denied"], "level_not_allowed");
    // a workspace admin: their own workspace
    let mut w = facts(false, &[], &["f1"]);
    w["workspaces"][0]["ws_admin"] = json!(true);
    assert!(tab_keys(&ask(w.clone(), json!({"select": "f1"}))).contains(&"monitor".to_string()));
    assert_eq!(ask(w, json!({"select": "dep_fin"}))["denied"], "level_not_allowed");
    // another department stays denied whatever the tab
    assert_eq!(ask(f, json!({"select": "dep_ops", "tab": "monitor"}))["denied"], "level_not_allowed");
}

#[test]
fn monitor_tab_names_this_nodes_rollup_and_its_full_page() {
    let o = tab(facts(true, &[], &[]), "org_default", "monitor");
    assert_eq!((o["api"].as_str().unwrap(), o["links"][0]["to"].as_str().unwrap()), ("/api/monitor/org", "/account/monitor?looking=org"));
    let d = tab(facts(true, &[], &[]), "dep_fin", "monitor");
    assert_eq!((d["api"].as_str().unwrap(), d["level"].as_str().unwrap()), ("/api/monitor/departments/dep_fin", "department"));
    assert_eq!(d["links"][0]["to"], "/account/departments/dep_fin/monitor?looking=department");
    let w = tab(facts(true, &[], &[]), "f1", "monitor");
    assert_eq!((w["api"].as_str().unwrap(), w["links"][0]["to"].as_str().unwrap()), ("/api/monitor/workspaces/f1", "/w/f1/monitor?looking=workspace"));
}

#[test]
fn cost_tab_is_scoped_to_the_node_and_the_old_budget_key_still_opens_it() {
    let mut f = facts(true, &[], &[]);
    f["cost_models"] = json!({"f1": [{"model": "sonnet", "requests": 4, "cost_usd": 60.0}], "f2": [{"model": "sonnet", "requests": 1, "cost_usd": 30.0}, {"model": "haiku", "requests": 9, "cost_usd": 1.5}],
                              "o1": [{"model": "opus", "requests": 2, "cost_usd": 99.0}]});
    let org = tab(f.clone(), "org_default", "cost");
    assert_eq!(org["key"], "cost");
    assert_eq!(org["derived"]["spent_usd"], 150.0);
    let deps = org["departments"].as_array().unwrap();
    assert_eq!(deps.len(), 3, "departments underneath the organization");
    let fin = deps.iter().find(|d| d["id"] == "dep_fin").unwrap();
    assert_eq!((fin["limit_usd"].clone(), fin["spent_usd"].clone(), fin["workspaces"].clone()), (json!(150.0), json!(150.0), json!(2)));
    assert_eq!(org["links"][0]["to"], "/account/cost?looking=org");
    // a department: the sum of its own workspaces, each listed, only its own models
    let dep = tab(f.clone(), "dep_fin", "cost");
    assert_eq!(dep["children"].as_array().unwrap().len(), 2);
    assert!(dep["departments"].is_null());
    let models: Vec<&str> = dep["models"]["rows"].as_array().unwrap().iter().map(|m| m["model"].as_str().unwrap()).collect();
    assert_eq!(models, ["sonnet", "haiku"]);
    assert_eq!(dep["models"]["rows"][0]["cost_usd"], 90.0);
    // a workspace: its own budget editor and its own models
    let ws = tab(f.clone(), "f1", "cost");
    assert_eq!(ws["settings"][0]["editable"], true);
    assert_eq!(ws["links"][0]["to"], "/account/cost/w/f1?looking=workspace");
    assert_eq!(ws["models"]["rows"].as_array().unwrap().len(), 1);
    // the old tab key opens the same thing
    let old = tab(f, "f1", "budget");
    assert_eq!(old["key"], "cost");
    assert_eq!(old["current"]["limit_usd"], 100.0);
}

#[test]
fn cost_tab_never_shows_other_departments_to_a_department_admin() {
    let f = facts(false, &["dep_fin"], &[]);
    let c = tab(f.clone(), "dep_fin", "cost");
    assert!(!c.to_string().contains("Ops"));
    assert_eq!(ask(f, json!({"select": "dep_ops", "tab": "cost"}))["denied"], "level_not_allowed");
}

// ---- clients, applications, row numbers, add menu, setup tab ----

#[test]
fn a_workspace_lists_clients_and_applications_first_and_their_leaves_are_not_selectable() {
    let mut f = facts(true, &[], &[]);
    f["data"]["clients"] = json!({"f1": 2});
    f["data"]["applications"] = json!({"f1": 1});
    f["data"]["agents"] = json!({"f1": 3});
    f["catalog_children"] = json!({"grp:f1:clients": [
        {"id": "client:f1:claude_code", "name": "claude_code", "kind": "client", "age_s": 60.0, "routed_by": "admin", "detail": "/connect"},
        {"id": "client:f1:codex", "name": "codex", "kind": "client", "age_s": -1.0, "routed_by": "admin", "detail": "/connect"}]});
    let o = ask(f.clone(), json!({"select": "f1"}));
    let groups: Vec<&str> = o["nodes"].as_array().unwrap().iter().filter(|n| n["kind"] == "group").map(|n| n["id"].as_str().unwrap()).collect();
    assert_eq!(groups, vec!["grp:f1:clients", "grp:f1:applications", "grp:f1:agents", "grp:f1:data"]);
    let kids = ask(f, json!({"parent": "grp:f1:clients"}));
    let (a, b) = (&kids["nodes"][0], &kids["nodes"][1]);
    assert_eq!((a["kind"].clone(), a["selectable"].clone(), a["setup_leaf"].clone()), (json!("client"), json!(false), json!(true)));
    assert_eq!(a["status"]["activity"]["level"], "ok");
    assert_eq!(b["status"]["activity"]["level"], "none");
    assert!(b["status"]["activity"]["word"].as_str().unwrap().starts_with("Not seen"));
}

#[test]
fn rows_carry_runs_and_spend_and_the_add_menu_names_the_valid_child_for_who_may_change_the_node() {
    let mut f = facts(true, &[], &[]);
    f["data"]["runs24"] = json!({"f1": 7, "f2": 3});
    let o = ask(f.clone(), json!({}));
    let org = o["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "org_default").unwrap().clone();
    assert_eq!(org["add"][0]["kind"], "department");
    let kids = ask(f, json!({"parent": "dep_fin"}));
    let f1 = kids["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "f1").unwrap().clone();
    assert_eq!(f1["badges"]["runs_24h"], 7);
    assert_eq!(f1["badges"]["spend_usd"], 90.0);
    assert_eq!(f1["add"][0]["kind"], "client");
    // someone who may only look is offered nothing
    let mut ro = facts(true, &[], &[]);
    ro["read_only"] = json!(true);
    assert_eq!(ask(ro, json!({"parent": "dep_fin"}))["nodes"][0]["add"], json!([]));
    let dep = ask(facts(true, &[], &[]), json!({}))["nodes"].as_array().unwrap().iter().find(|n| n["id"] == "dep_fin").unwrap().clone();
    assert_eq!(dep["add"][0]["kind"], "workspace");
}

#[test]
fn the_setup_tab_is_for_workspaces_and_counts_each_step() {
    let mut f = facts(true, &[], &[]);
    f["data"]["clients"] = json!({"f1": 2});
    f["data"]["applications"] = json!({"f1": 0});
    f["data"]["agents"] = json!({"f1": 4});
    let t = tab(f.clone(), "f1", "setup");
    let steps = t["steps"].as_array().unwrap();
    assert_eq!(steps.iter().map(|s| s["key"].as_str().unwrap()).collect::<Vec<_>>(), vec!["clients", "applications", "agents", "projects"]);
    assert_eq!((t["done"].clone(), t["total"].clone(), t["can_edit"].clone()), (json!(2), json!(4), json!(true)));
    assert_eq!(steps[0]["count"], 2);
    assert_eq!(steps[1]["done"], false);
    let o = ask(f.clone(), json!({"select": "f1"}));
    assert!(o["tabs"].as_array().unwrap().iter().any(|x| x["key"] == "setup"));
    assert!(!ask(f, json!({"select": "dep_fin"}))["tabs"].as_array().unwrap().iter().any(|x| x["key"] == "setup"));
}

#[test]
fn a_department_node_shows_its_budget_editable_for_org_admins_only() {
    let mut f = facts(true, &[], &[]);
    f["data"]["department_budget"] = json!({"dep_fin": {"limit_usd": 200.0, "warn_pct": 75, "enforce": "block"}});
    let d = tab(f.clone(), "dep_fin", "cost");
    let b = &d["department_budget"];
    assert_eq!(b["limit_usd"], 200.0);
    assert_eq!(b["spent_usd"], 150.0);
    assert_eq!(b["headroom_usd"], 50.0);
    assert_eq!(b["allocated_usd"], 150.0);
    assert_eq!(b["allocatable_usd"], 50.0);
    assert_eq!(b["status"], "warn");
    assert_eq!(b["enforce"], "block");
    assert_eq!(b["editable"], true);
    assert_eq!(b["write"]["put"], "/api/account/department-budgets/dep_fin");
    let none = tab(facts(true, &[], &[]), "dep_ops", "cost");
    assert_eq!(none["department_budget"]["status"], "none");
    assert_eq!(none["department_budget"]["editable"], true);
    let mut da = facts(false, &["dep_fin"], &[]);
    da["data"]["department_budget"] = f["data"]["department_budget"].clone();
    let t = tab(da, "dep_fin", "cost");
    assert_eq!(t["department_budget"]["editable"], false);
    assert_eq!(t["department_budget"]["code"], "above_level");
    let org = tab(f, "org_default", "cost");
    let row = org["departments"].as_array().unwrap().iter().find(|r| r["id"] == "dep_fin").unwrap();
    assert_eq!(row["department_limit_usd"], 200.0);
    assert!(org.get("department_budget").is_none());
}
