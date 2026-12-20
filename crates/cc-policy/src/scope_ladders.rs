//! Scope ladders: the one place that decides how a setting, a connector, an extension, an alert channel or a budget at
//! one level of the organization (workspace, department, org, system) relates to the levels around it (spec
//! docs/superpowers/specs/2026-11-24-admin-scope-ladders.md).
//!
//! Pure and clock-free; JSON in, JSON out. Python gathers rows and ids; every decision is here.
//!
//! * [`resolve`]: rows with a `scope_kind` / `scope_id` and the viewing workspace (and its department) -> the rows that
//!   apply, most specific first (`workspace > department > org > system`) and the winner.
//! * [`route_channels`]: which alert channels an alert for a workspace goes to.
//! * [`department_budget_status`]: a department budget's status and headroom over its workspaces' limits and spend.
//! * [`check_workspace_limit`]: may a workspace limit be set under its department's budget.
use serde_json::{json, Value};

/// The ladder, most specific first.
pub const LADDER: [&str; 4] = ["workspace", "department", "org", "system"];

/// The rank of a scope kind (0 = most specific); `None` for a kind that is not on the ladder.
pub fn rank(kind: &str) -> Option<usize> {
    LADDER.iter().position(|k| *k == kind)
}

fn text<'a>(v: &'a Value, k: &str) -> &'a str { v.get(k).and_then(Value::as_str).unwrap_or("") }
fn flag(v: &Value, k: &str) -> bool { v.get(k).and_then(Value::as_bool).unwrap_or(false) }
fn num(v: &Value, k: &str) -> f64 { v.get(k).and_then(Value::as_f64).unwrap_or(0.0) }
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] { v.get(k).and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]) }
fn money(v: f64) -> f64 { (v * 100.0).round() / 100.0 }

/// Whether a row at `(kind, id)` applies to a viewer in workspace `ws` of department `dept` and organization `org`.
/// A `system` row applies everywhere; an `org` row to its organization (an empty `org` on the viewer matches any);
/// a `department` row to the viewer's department; a `workspace` row to that workspace.
pub fn applies(kind: &str, id: &str, org: &str, dept: &str, ws: &str) -> bool {
    match kind {
        "system" => true,
        "org" => org.is_empty() || id.is_empty() || id == org,
        "department" => !dept.is_empty() && id == dept,
        "workspace" => !ws.is_empty() && id == ws,
        _ => false,
    }
}

/// `{"viewer": {org_id, department_id, workspace_id}, "rows": [{scope_kind, scope_id, ...}]}` ->
/// `{"chain": [rows that apply, most specific first], "winner": first or null, "order": LADDER}`. A row of an unknown
/// kind never applies. The sort is stable, so rows of one level keep their input order.
pub fn resolve(input: &Value) -> Value {
    let v = input.get("viewer").cloned().unwrap_or(Value::Null);
    let (org, dept, ws) = (text(&v, "org_id"), text(&v, "department_id"), text(&v, "workspace_id"));
    let mut chain: Vec<Value> = list(input, "rows").iter()
        .filter(|r| applies(text(r, "scope_kind"), text(r, "scope_id"), org, dept, ws))
        .cloned().collect();
    chain.sort_by_key(|r| rank(text(r, "scope_kind")).unwrap_or(usize::MAX));
    json!({"order": LADDER, "winner": chain.first().cloned().unwrap_or(Value::Null), "chain": chain})
}

/// The levels a channel can be scoped to.
pub const CHANNEL_SCOPES: [&str; 3] = ["workspace", "department", "org"];

/// `{"workspace_id", "department_id", "route": the logical channel a rule names, "channels": [{id, route, scope_kind,
/// scope_id, fallback_only, enabled}]}` -> `{"targets": [channel ids, workspace channels first, then department, then
/// org], "levels": {workspace, department, org}}`.
///
/// A channel is a candidate when its `route` (its own id when empty) is the one asked for and it is enabled (absent =
/// enabled). A workspace channel applies to alerts of that workspace, a department channel to alerts of workspaces in
/// that department, an org channel to every alert. A lower-scope channel does not suppress an org channel, except an
/// org channel marked `fallback_only`, which receives the alert only when no workspace or department channel did.
/// An alert with no workspace reaches org channels only (fallback ones included). Within a level, ids are sorted.
pub fn route_channels(input: &Value) -> Value {
    let (ws, dept, route) = (text(input, "workspace_id"), text(input, "department_id"), text(input, "route"));
    let (mut w, mut d, mut o, mut fallback) = (Vec::new(), Vec::new(), Vec::new(), Vec::new());
    for c in list(input, "channels") {
        let id = text(c, "id");
        let r = if text(c, "route").is_empty() { id } else { text(c, "route") };
        if id.is_empty() || r != route || c.get("enabled").and_then(Value::as_bool) == Some(false) { continue; }
        let (kind, sid) = (text(c, "scope_kind"), text(c, "scope_id"));
        match if kind.is_empty() { "org" } else { kind } {
            "workspace" if !ws.is_empty() && sid == ws => w.push(id.to_string()),
            "department" if !dept.is_empty() && sid == dept => d.push(id.to_string()),
            "org" if flag(c, "fallback_only") => fallback.push(id.to_string()),
            "org" => o.push(id.to_string()),
            _ => {}
        }
    }
    let lower = !w.is_empty() || !d.is_empty();
    if !lower { o.extend(fallback); }
    for v in [&mut w, &mut d, &mut o] { v.sort(); v.dedup(); }
    let mut targets = w.clone();
    targets.extend(d.iter().cloned());
    targets.extend(o.iter().cloned());
    json!({"targets": targets, "levels": {"workspace": w, "department": d, "org": o}})
}

/// Validate a channel's scope: `{"scope_kind", "scope_id", "fallback_only"}` -> `{"ok": true, "scope_kind", "scope_id",
/// "fallback_only"}` or `{"ok": false, "error"}`. An org channel's `scope_id` is the organization (stored as given);
/// a department or workspace channel needs one; `fallback_only` is for org channels only.
pub fn channel_scope_check(input: &Value) -> Value {
    let kind = if text(input, "scope_kind").is_empty() { "org" } else { text(input, "scope_kind") };
    let id = text(input, "scope_id").trim();
    let fb = flag(input, "fallback_only");
    if !CHANNEL_SCOPES.contains(&kind) { return json!({"ok": false, "error": "bad_scope_kind"}); }
    if kind != "org" && id.is_empty() { return json!({"ok": false, "error": "scope_id_required"}); }
    if id.len() > 64 { return json!({"ok": false, "error": "bad_scope_id"}); }
    if fb && kind != "org" { return json!({"ok": false, "error": "fallback_only_org_only"}); }
    json!({"ok": true, "scope_kind": kind, "scope_id": if kind == "org" { "" } else { id }, "fallback_only": fb})
}

/// `{"limit_usd", "warn_pct", "enforce", "spent_usd", "workspaces": [{id, limit_usd (0 or absent = none), spent_usd}]}`
/// -> the department budget's figures:
/// `{"has_budget", "limit_usd", "spent_usd", "headroom_usd" (limit - spent, may be negative), "pct", "status" (none |
/// ok | warn | over), "allocated_usd" (the sum of its workspaces' limits), "allocatable_usd" (limit - allocated, at
/// least 0), "over_allocated" (allocated above the limit), "unbudgeted" (workspaces without a limit)}`.
/// `spent_usd` is the sum of the workspaces' spend when absent.
pub fn department_budget_status(input: &Value) -> Value {
    let mut out = department_budget_figures(input);
    let (level, word) = match out["status"].as_str().unwrap_or("none") {
        "over" => ("bad", "Department budget: over limit"),
        "warn" => ("warn", "Department budget: near limit"),
        "ok" => ("ok", "Department budget: within limit"),
        _ => ("none", "Department budget: none set"),
    };
    out["level"] = json!(level);
    out["word"] = json!(word);
    out["options"] = json!({"enforce": [{"value": "warn", "label": "Warn only"}, {"value": "block", "label": "Block requests"}]});
    out
}

fn department_budget_figures(input: &Value) -> Value {
    let ws = list(input, "workspaces");
    let spent = if input.get("spent_usd").is_some() { num(input, "spent_usd") } else { ws.iter().map(|w| num(w, "spent_usd")).sum() };
    let allocated: f64 = ws.iter().map(|w| num(w, "limit_usd")).filter(|l| *l > 0.0).sum();
    let unbudgeted = ws.iter().filter(|w| num(w, "limit_usd") <= 0.0).count();
    let limit = num(input, "limit_usd");
    if limit <= 0.0 {
        return json!({"has_budget": false, "limit_usd": null, "spent_usd": money(spent), "headroom_usd": null, "pct": null,
            "status": "none", "allocated_usd": money(allocated), "allocatable_usd": null, "over_allocated": false, "unbudgeted": unbudgeted});
    }
    let warn = if num(input, "warn_pct") > 0.0 { num(input, "warn_pct") } else { 80.0 };
    let status = if spent >= limit { "over" } else if spent * 100.0 >= limit * warn { "warn" } else { "ok" };
    json!({"has_budget": true, "limit_usd": money(limit), "spent_usd": money(spent), "headroom_usd": money(limit - spent),
        "pct": (spent / limit * 1000.0).round() / 10.0, "status": status, "enforce": text(input, "enforce"),
        "allocated_usd": money(allocated), "allocatable_usd": money((limit - allocated).max(0.0)),
        "over_allocated": allocated > limit + 0.004, "unbudgeted": unbudgeted})
}

/// May a workspace limit be set? `{"limit_usd": new, "org_admin": bool, "department": {limit_usd (0 = no budget), others_usd:
/// the other workspaces' limits in the department added up}}` -> `{"ok": true}` or `{"ok": false, "code":
/// "exceeds_department_headroom", "allocatable_usd"}`. A department without a budget never refuses; an organization admin
/// is never refused (the department's figures then show it over-allocated).
pub fn check_workspace_limit(input: &Value) -> Value {
    let d = input.get("department").cloned().unwrap_or(Value::Null);
    let dl = num(&d, "limit_usd");
    if dl <= 0.0 || flag(input, "org_admin") { return json!({"ok": true}); }
    let room = (dl - num(&d, "others_usd")).max(0.0);
    if num(input, "limit_usd") > room + 0.004 {
        return json!({"ok": false, "code": "exceeds_department_headroom", "allocatable_usd": money(room)});
    }
    json!({"ok": true, "allocatable_usd": money(room)})
}

/// The scopes a viewer may administer, from the facts the view levels use (`{org_admin, local, org: {id}, departments: [{id,
/// name, metrics}], workspaces: [{id, name, department_id, ws_admin}]}`; `metrics` = the viewer administers that department):
/// `{"kinds": ["org", "department", "workspace"] (those with at least one option), "org": {id, name} or null, "departments":
/// [{id, name}], "workspaces": [{id, name, department_id}]}`. An organization admin may administer everything; a department
/// admin their departments and those departments' workspaces; a workspace admin their workspaces. Nothing is guessed:
/// no facts, no options.
pub fn scope_options(facts: &Value) -> Value {
    let org_admin = flag(facts, "org_admin");
    let admin_depts: Vec<&str> = list(facts, "departments").iter().filter(|d| org_admin || flag(d, "metrics")).map(|d| text(d, "id")).collect();
    let departments: Vec<Value> = list(facts, "departments").iter().filter(|d| admin_depts.contains(&text(d, "id")))
        .map(|d| json!({"id": text(d, "id"), "name": text(d, "name")})).collect();
    let workspaces: Vec<Value> = list(facts, "workspaces").iter()
        .filter(|w| org_admin || flag(w, "ws_admin") || admin_depts.contains(&text(w, "department_id")))
        .map(|w| json!({"id": text(w, "id"), "name": text(w, "name"), "department_id": text(w, "department_id")})).collect();
    let org = if org_admin { json!({"id": facts.get("org").map(|o| text(o, "id")).unwrap_or(""), "name": facts.get("org").map(|o| text(o, "name")).unwrap_or("")}) } else { Value::Null };
    let mut kinds = Vec::new();
    if !org.is_null() { kinds.push("org"); }
    if !departments.is_empty() { kinds.push("department"); }
    if !workspaces.is_empty() { kinds.push("workspace"); }
    json!({"kinds": kinds, "org": org, "departments": departments, "workspaces": workspaces})
}

/// May the viewer administer the scope `(scope_kind, scope_id)`? An org scope needs organization admin.
pub fn scope_allowed(facts: &Value, scope_kind: &str, scope_id: &str) -> bool {
    let o = scope_options(facts);
    match scope_kind {
        "org" => !o["org"].is_null(),
        "department" => list(&o, "departments").iter().any(|d| text(d, "id") == scope_id),
        "workspace" => list(&o, "workspaces").iter().any(|w| text(w, "id") == scope_id),
        _ => false,
    }
}

/// Dispatch by operation name for the bindings: `{"op": "resolve" | "route" | "channel_scope" | "department_status" |
/// "check_workspace_limit", ...}`.
pub fn op_json(input_json: &str) -> String {
    let v: Value = match serde_json::from_str(input_json) { Ok(v) => v, Err(_) => return json!({"ok": false, "error": "bad_input"}).to_string() };
    match text(&v, "op") {
        "resolve" => resolve(&v),
        "route" => route_channels(&v),
        "channel_scope" => channel_scope_check(&v),
        "scope_options" => scope_options(v.get("facts").unwrap_or(&Value::Null)),
        "scope_allowed" => json!({"allowed": scope_allowed(v.get("facts").unwrap_or(&Value::Null), text(&v, "scope_kind"), text(&v, "scope_id"))}),
        "department_status" => department_budget_status(&v),
        "check_workspace_limit" => check_workspace_limit(&v),
        _ => json!({"ok": false, "error": "unknown_op"}),
    }.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ids(v: &Value, k: &str) -> Vec<String> {
        v[k].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect()
    }

    #[test]
    fn ladder_order_is_workspace_department_org_system() {
        let out = resolve(&json!({"viewer": {"org_id": "o1", "department_id": "d1", "workspace_id": "w1"}, "rows": [
            {"scope_kind": "system", "scope_id": "", "n": "s"}, {"scope_kind": "org", "scope_id": "o1", "n": "o"},
            {"scope_kind": "department", "scope_id": "d1", "n": "d"}, {"scope_kind": "workspace", "scope_id": "w1", "n": "w"}]}));
        let order: Vec<&str> = out["chain"].as_array().unwrap().iter().map(|r| r["n"].as_str().unwrap()).collect();
        assert_eq!(order, ["w", "d", "o", "s"]);
        assert_eq!(out["winner"]["n"], "w");
    }

    #[test]
    fn rows_of_other_departments_and_workspaces_do_not_apply() {
        let out = resolve(&json!({"viewer": {"org_id": "o1", "department_id": "d1", "workspace_id": "w1"}, "rows": [
            {"scope_kind": "department", "scope_id": "d2", "n": "other-dept"}, {"scope_kind": "workspace", "scope_id": "w2", "n": "other-ws"},
            {"scope_kind": "org", "scope_id": "o2", "n": "other-org"}, {"scope_kind": "weird", "scope_id": "x", "n": "bad"},
            {"scope_kind": "department", "scope_id": "d1", "n": "mine"}]}));
        assert_eq!(out["chain"].as_array().unwrap().len(), 1);
        assert_eq!(out["winner"]["n"], "mine");
    }

    #[test]
    fn department_sits_between_workspace_and_org() {
        let out = resolve(&json!({"viewer": {"org_id": "o1", "department_id": "d1", "workspace_id": "w1"}, "rows": [
            {"scope_kind": "org", "scope_id": "o1", "n": "o"}, {"scope_kind": "department", "scope_id": "d1", "n": "d"}]}));
        assert_eq!(out["winner"]["n"], "d");
        let no_dept = resolve(&json!({"viewer": {"org_id": "o1", "workspace_id": "w1"}, "rows": [
            {"scope_kind": "org", "scope_id": "o1", "n": "o"}, {"scope_kind": "department", "scope_id": "d1", "n": "d"}]}));
        assert_eq!(no_dept["winner"]["n"], "o");
    }

    #[test]
    fn nothing_applies_gives_null_winner() {
        let out = resolve(&json!({"viewer": {"workspace_id": "w1"}, "rows": []}));
        assert!(out["winner"].is_null());
    }

    fn chans() -> Value {
        json!([
            {"id": "ops", "scope_kind": "org", "scope_id": "o1"},
            {"id": "ops-team-a", "route": "ops", "scope_kind": "workspace", "scope_id": "w1"},
            {"id": "ops-dept", "route": "ops", "scope_kind": "department", "scope_id": "d1"},
            {"id": "ops-fallback", "route": "ops", "scope_kind": "org", "scope_id": "o1", "fallback_only": true},
            {"id": "ops-off", "route": "ops", "scope_kind": "workspace", "scope_id": "w1", "enabled": false},
            {"id": "other", "scope_kind": "workspace", "scope_id": "w1"}])
    }

    #[test]
    fn alert_goes_to_workspace_then_department_then_org() {
        let out = route_channels(&json!({"workspace_id": "w1", "department_id": "d1", "route": "ops", "channels": chans()}));
        assert_eq!(ids(&out, "targets"), ["ops-team-a", "ops-dept", "ops"]);
    }

    #[test]
    fn lower_scope_does_not_suppress_plain_org_channel_but_does_fallback_only() {
        let out = route_channels(&json!({"workspace_id": "w1", "department_id": "d1", "route": "ops", "channels": chans()}));
        assert!(!ids(&out, "targets").contains(&"ops-fallback".to_string()));
        // a workspace with no team channel and no department channel: the fallback channel is used
        let none = route_channels(&json!({"workspace_id": "w9", "department_id": "d9", "route": "ops", "channels": chans()}));
        assert_eq!(ids(&none, "targets"), ["ops", "ops-fallback"]);
    }

    #[test]
    fn fallback_only_alone_receives_when_nothing_lower_matches() {
        let only = json!([{"id": "f", "scope_kind": "org", "scope_id": "o1", "fallback_only": true},
                          {"id": "t", "scope_kind": "workspace", "scope_id": "w1"}]);
        assert_eq!(ids(&route_channels(&json!({"workspace_id": "w1", "route": "t", "channels": only})), "targets"), ["t"]);
        assert_eq!(ids(&route_channels(&json!({"workspace_id": "w2", "route": "f", "channels": only})), "targets"), ["f"]);
        // the lower channel has another route: it does not count as covering this route
        let cov = json!([{"id": "f", "scope_kind": "org", "fallback_only": true}, {"id": "t", "route": "x", "scope_kind": "workspace", "scope_id": "w1"}]);
        assert_eq!(ids(&route_channels(&json!({"workspace_id": "w1", "route": "f", "channels": cov})), "targets"), ["f"]);
    }

    #[test]
    fn alert_without_workspace_reaches_org_channels_only() {
        let out = route_channels(&json!({"route": "ops", "channels": chans()}));
        assert_eq!(ids(&out, "targets"), ["ops", "ops-fallback"]);
    }

    #[test]
    fn legacy_channel_without_scope_is_org_and_route_defaults_to_id() {
        let out = route_channels(&json!({"workspace_id": "w1", "route": "desktop", "channels": [{"id": "desktop"}, {"id": "slack"}]}));
        assert_eq!(ids(&out, "targets"), ["desktop"]);
    }

    #[test]
    fn disabled_and_foreign_scoped_channels_never_receive() {
        let out = route_channels(&json!({"workspace_id": "w2", "department_id": "d2", "route": "ops", "channels": chans()}));
        assert_eq!(ids(&out, "targets"), ["ops", "ops-fallback"]);
    }

    #[test]
    fn channel_scope_rules() {
        assert_eq!(channel_scope_check(&json!({}))["scope_kind"], "org");
        assert_eq!(channel_scope_check(&json!({"scope_kind": "workspace"}))["error"], "scope_id_required");
        assert_eq!(channel_scope_check(&json!({"scope_kind": "system"}))["error"], "bad_scope_kind");
        assert_eq!(channel_scope_check(&json!({"scope_kind": "department", "scope_id": "d", "fallback_only": true}))["error"], "fallback_only_org_only");
        assert_eq!(channel_scope_check(&json!({"scope_kind": "org", "fallback_only": true}))["fallback_only"], true);
    }

    #[test]
    fn department_budget_status_levels() {
        let ws = json!([{"id": "a", "limit_usd": 40.0, "spent_usd": 10.0}, {"id": "b", "limit_usd": 0, "spent_usd": 5.0}]);
        let ok = department_budget_status(&json!({"limit_usd": 100.0, "warn_pct": 80, "workspaces": ws}));
        assert_eq!(ok["status"], "ok");
        assert_eq!(ok["spent_usd"], 15.0);
        assert_eq!(ok["headroom_usd"], 85.0);
        assert_eq!(ok["allocated_usd"], 40.0);
        assert_eq!(ok["allocatable_usd"], 60.0);
        assert_eq!(ok["unbudgeted"], 1);
        assert_eq!(department_budget_status(&json!({"limit_usd": 100.0, "spent_usd": 80.0}))["status"], "warn");
        assert_eq!(department_budget_status(&json!({"limit_usd": 100.0, "spent_usd": 100.0}))["status"], "over");
        let none = department_budget_status(&json!({"workspaces": ws}));
        assert_eq!(none["status"], "none");
        assert!(none["headroom_usd"].is_null());
    }

    #[test]
    fn the_enforce_choices_come_from_the_engine() {
        let s = department_budget_status(&json!({}));
        assert_eq!(s["options"]["enforce"].as_array().unwrap().len(), 2);
        assert_eq!(s["options"]["enforce"][1]["value"], "block");
        assert_eq!(s["level"], "none");
        assert_eq!(department_budget_status(&json!({"limit_usd": 10.0, "spent_usd": 10.0}))["word"], "Department budget: over limit");
    }

    #[test]
    fn over_allocation_is_flagged_and_allocatable_never_negative() {
        let ws = json!([{"id": "a", "limit_usd": 80.0}, {"id": "b", "limit_usd": 50.0}]);
        let s = department_budget_status(&json!({"limit_usd": 100.0, "workspaces": ws}));
        assert_eq!(s["over_allocated"], true);
        assert_eq!(s["allocatable_usd"], 0.0);
    }

    #[test]
    fn workspace_limit_cannot_exceed_department_room_unless_org_admin() {
        let d = json!({"limit_usd": 100.0, "others_usd": 70.0});
        assert_eq!(check_workspace_limit(&json!({"limit_usd": 30.0, "department": d}))["ok"], true);
        let no = check_workspace_limit(&json!({"limit_usd": 30.01, "department": d}));
        assert_eq!(no["ok"], false);
        assert_eq!(no["code"], "exceeds_department_headroom");
        assert_eq!(no["allocatable_usd"], 30.0);
        assert_eq!(check_workspace_limit(&json!({"limit_usd": 500.0, "org_admin": true, "department": d}))["ok"], true);
        assert_eq!(check_workspace_limit(&json!({"limit_usd": 500.0, "department": {"limit_usd": 0, "others_usd": 0}}))["ok"], true);
        assert_eq!(check_workspace_limit(&json!({"limit_usd": 1.0}))["ok"], true);
    }

    fn facts(org_admin: bool, admin_dept: Option<&str>, ws_admin: Option<&str>) -> Value {
        json!({"org_admin": org_admin, "org": {"id": "o1", "name": "Acme"},
            "departments": [{"id": "d1", "name": "Fin", "metrics": admin_dept == Some("d1")}, {"id": "d2", "name": "Ops", "metrics": admin_dept == Some("d2")}],
            "workspaces": [{"id": "w1", "name": "One", "department_id": "d1", "ws_admin": ws_admin == Some("w1")},
                           {"id": "w2", "name": "Two", "department_id": "d2", "ws_admin": ws_admin == Some("w2")}]})
    }

    #[test]
    fn scope_options_follow_what_the_viewer_administers() {
        let all = scope_options(&facts(true, None, None));
        assert_eq!(all["kinds"], json!(["org", "department", "workspace"]));
        assert_eq!(all["departments"].as_array().unwrap().len(), 2);
        let dept = scope_options(&facts(false, Some("d1"), None));
        assert_eq!(dept["kinds"], json!(["department", "workspace"]));
        assert!(dept["org"].is_null());
        assert_eq!(dept["workspaces"].as_array().unwrap().len(), 1);
        assert_eq!(dept["workspaces"][0]["id"], "w1");
        let ws = scope_options(&facts(false, None, Some("w2")));
        assert_eq!(ws["kinds"], json!(["workspace"]));
        assert!(scope_options(&facts(false, None, None))["kinds"].as_array().unwrap().is_empty());
        assert!(scope_options(&Value::Null)["kinds"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_scope_outside_the_options_is_not_allowed() {
        let f = facts(false, Some("d1"), None);
        assert!(scope_allowed(&f, "department", "d1"));
        assert!(scope_allowed(&f, "workspace", "w1"));
        assert!(!scope_allowed(&f, "department", "d2"));
        assert!(!scope_allowed(&f, "workspace", "w2"));
        assert!(!scope_allowed(&f, "org", "o1"));
        assert!(scope_allowed(&facts(true, None, None), "org", "o1"));
        assert!(!scope_allowed(&facts(true, None, None), "system", ""));
    }

    #[test]
    fn op_dispatch_and_bad_input() {
        let r: Value = serde_json::from_str(&op_json(r#"{"op":"channel_scope","scope_kind":"org"}"#)).unwrap();
        assert_eq!(r["ok"], true);
        let bad: Value = serde_json::from_str(&op_json("nope")).unwrap();
        assert_eq!(bad["error"], "bad_input");
        let unk: Value = serde_json::from_str(&op_json(r#"{"op":"x"}"#)).unwrap();
        assert_eq!(unk["error"], "unknown_op");
    }
}
