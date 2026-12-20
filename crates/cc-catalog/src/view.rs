//! The effective view of one principal, resolved once (role-based views, phase P2): what capabilities they hold, the
//! registry actions those expand to, how deep their data goes, the experience profile and the navigation composed from
//! the capabilities' surfaces. JSON in, JSON out through `effective_access::handle` (ops `view_resolve`, `view_gate`).
//!
//! No second authorization path: route decisions are still made on registry actions by [`crate::decide`] and the
//! delegated engine. This module only answers "what does this person's view look like" and offers one narrowing check
//! ([`gate`]) that can refuse a route the role's capabilities do not reach. It never grants anything the org-role
//! ceiling does not already allow: the host runs it after the ceiling, and a refusal here is a 403 on top of it.
//!
//! The model, in one paragraph. A principal holds the **preset** of its org role (`viewer`, `operator`...), plus the
//! presets of the delegated roles it holds (department admin, auditor, application owner, workspace admin), plus the
//! custom roles assigned on a node that covers the request's scope. With the flag `role_views` OFF custom roles are
//! ignored and the view is exactly the presets': that is today's navigation. With it ON, a non-admin who holds a custom
//! role is *restricted*: the org-role preset no longer opens pages (the custom role replaces it; the org role stays the
//! ceiling the actions are narrowed by). An org admin is never restricted (lockout safety) and reaches every page.
//!
//! **Preview** (P5): `effective = admin_effective INTERSECT previewed_role`, honoured only for a holder of
//! `roles.manage`; the capabilities, actions and pages are each intersected, and the previewed role's profile is used.
use crate::actions::ACTIONS;
use crate::role_caps::{self, capability, preset, preset_actions, CAPABILITIES, GROUPS};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::collections::BTreeSet;

/// The modern navigation, in order: `(group id, page keys)`. Mirrors `dashboard/src/ds/navLayout.js` `NAV_GROUPS` (a
/// test pins it against the catalogue's `nav:` surfaces).
pub const NAV: &[(&str, &[&str])] = &[
    ("observe", &["overview", "runs", "incidents"]),
    ("evaluate", &["quality", "offline-eval", "compare"]),
    ("govern", &["guard", "cost", "audit", "coverage", "debug"]),
    ("connect", &["connect", "applications", "explore", "control-tower", "agents", "tools", "projects"]),
    ("admin", &["settings", "account", "r1-admin"]),
];

/// Routes every signed-in principal may call whatever its capabilities: the view itself and the person's own account.
pub const ALWAYS_ROUTES: &[&str] =
    &["/api/me/view", "/api/catalog/context", "/api/profile", "/api/profile/password", "/api/profile/sessions/end-others"];

/// POST routes that only read (a widget query); they stay open under a preview.
pub const PREVIEW_READ_POSTS: &[&str] = &["/api/widgets/query", "/api/widgets/query.csv"];

/// The capability that lets someone define roles, and so preview them.
pub const PREVIEW_CAPABILITY: &str = "roles.manage";

fn all_pages() -> Vec<&'static str> {
    NAV.iter().flat_map(|(_, p)| p.iter().copied()).collect()
}

#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct AuditorIn {
    #[serde(default)]
    org: bool,
    #[serde(default)]
    departments: Vec<String>,
}

/// The delegated scopes the host stored for the principal (`delegation_store.scopes_of` plus the workspace admin fact).
#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct ScopesIn {
    #[serde(default)]
    department_admin: Vec<String>,
    #[serde(default)]
    application_owner: Vec<String>,
    #[serde(default)]
    auditor: AuditorIn,
    #[serde(default)]
    workspace_admin: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct ScopeIn {
    #[serde(default)]
    org: String,
    #[serde(default)]
    department: String,
    #[serde(default)]
    workspace: String,
}

/// One custom-role assignment, with the role's stored definition.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct CustomIn {
    role: String,
    #[serde(default)]
    name: String,
    level: String,
    node: String,
    #[serde(default)]
    capabilities: Vec<String>,
    #[serde(default)]
    legacy_actions: Vec<String>,
    #[serde(default)]
    profile: Value,
    /// The role marked primary on the assignment (sets landing, dashboard, density). Else the first one given.
    #[serde(default)]
    primary: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct PreviewCustom {
    id: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    capabilities: Vec<String>,
    #[serde(default)]
    legacy_actions: Vec<String>,
    #[serde(default)]
    profile: Value,
}

/// The role to preview: a preset id, or a custom role the host loaded (never both).
#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct PreviewIn {
    #[serde(default)]
    preset: String,
    #[serde(default)]
    custom: Option<PreviewCustom>,
    /// The node the role would be held at (`role_id;node`); informational.
    #[serde(default)]
    node: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Resolve {
    #[serde(default)]
    org_role: String,
    #[serde(default)]
    scopes: ScopesIn,
    #[serde(default)]
    scope: ScopeIn,
    #[serde(default)]
    custom: Vec<CustomIn>,
    /// The `CC_ROLE_VIEWS` flag. Off: custom roles and previews are ignored and the view is the presets' (today's).
    #[serde(default)]
    role_views: bool,
    #[serde(default)]
    preview: Option<PreviewIn>,
}

fn err(code: &str) -> Value {
    json!({"ok": false, "error": code})
}

/// The built-in roles the delegated scopes make the principal hold.
fn delegated_presets(s: &ScopesIn) -> Vec<&'static str> {
    let mut out = Vec::new();
    if !s.department_admin.is_empty() {
        out.push("department_admin");
    }
    if !s.application_owner.is_empty() {
        out.push("application_owner");
    }
    if s.auditor.org || !s.auditor.departments.is_empty() {
        out.push("auditor");
    }
    if !s.workspace_admin.is_empty() {
        out.push("workspace_admin");
    }
    out
}

/// Whether an assignment covers the request's scope: on the org, the request's department or workspace, or on a level
/// narrower than a workspace (an application, agent or namespace is inside some workspace the view cannot name).
fn applies(c: &CustomIn, sc: &ScopeIn) -> bool {
    if matches!(c.level.as_str(), "application" | "agent" | "namespace") {
        return true;
    }
    (!sc.org.is_empty() && c.node == sc.org)
        || (!sc.department.is_empty() && c.node == sc.department)
        || (!sc.workspace.is_empty() && c.node == sc.workspace)
}

fn pages_of(caps: &BTreeSet<&str>, everything: bool) -> BTreeSet<&'static str> {
    if everything {
        return all_pages().into_iter().collect();
    }
    CAPABILITIES
        .iter()
        .filter(|c| caps.contains(c.id))
        .flat_map(|c| c.surfaces.iter().filter_map(|s| s.strip_prefix("nav:")))
        .filter_map(|k| all_pages().into_iter().find(|p| *p == k))
        .collect()
}

fn custom_actions(caps: &[String], legacy: &[String]) -> BTreeSet<&'static str> {
    let mut held: BTreeSet<&'static str> = role_caps::expand(caps).unwrap_or_default().into_iter().collect();
    held.extend(ACTIONS.iter().map(|a| a.id).filter(|id| legacy.iter().any(|l| l == id)));
    held
}

/// A profile field as text, or `""`.
fn pstr<'a>(p: &'a Value, k: &str) -> &'a str {
    p.get(k).and_then(Value::as_str).unwrap_or("")
}

fn plist(p: &Value, k: &str) -> Option<Vec<String>> {
    p.get("nav")?.get(k)?.as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect())
}

/// The navigation, landing page and effective profile for `pages` under `profile` (a stored profile, `{}` for a
/// preset's default). A profile only removes or reorders: a page the capabilities do not unlock never appears.
fn compose(pages: &BTreeSet<&'static str>, profile: &Value) -> (Value, String, Value) {
    let hidden = plist(profile, "hidden").unwrap_or_default();
    let order: Vec<String> = match plist(profile, "groups") {
        Some(g) if !g.is_empty() => g,
        _ => GROUPS.iter().map(|g| g.as_str().to_string()).collect(),
    };
    let mut groups = Vec::new();
    let mut first: Option<&str> = None;
    for g in &order {
        let Some((id, keys)) = NAV.iter().find(|(id, _)| id == g) else { continue };
        let label = GROUPS.iter().find(|x| x.as_str() == *id).map(|x| x.label()).unwrap_or("");
        let items: Vec<Value> =
            keys.iter().filter(|k| pages.contains(*k) && !hidden.iter().any(|h| h == *k)).map(|k| json!({"key": k})).collect();
        if let Some(k) = keys.iter().find(|k| pages.contains(*k) && !hidden.iter().any(|h| h == *k)) {
            first.get_or_insert(k);
        }
        if !items.is_empty() {
            groups.push(json!({"id": id, "label": label, "items": items}));
        }
    }
    let shown = |k: &str| pages.contains(k) && !hidden.iter().any(|h| h == k);
    let pinned: Vec<String> = plist(profile, "pinned").unwrap_or_default().into_iter().filter(|k| shown(k)).take(6).collect();
    let want = pstr(profile, "landing");
    let landing = if !want.is_empty() && shown(want) {
        want.to_string()
    } else {
        first.map(str::to_string).or_else(|| all_pages().into_iter().find(|k| pages.contains(k)).map(str::to_string)).unwrap_or_default()
    };
    let density = if pstr(profile, "density") == "simple" { "simple" } else { "full" };
    let eff = json!({
        "landing": landing, "density": density, "dashboard": pstr(profile, "dashboard"),
        "nav": {"groups": order, "pinned": pinned, "hidden": hidden},
    });
    let nav = json!({"groups": groups, "pinned": pinned, "hidden": hidden});
    (nav, landing, eff)
}

/// One resolved side: capabilities, actions, pages, profile, role names.
struct Side {
    caps: BTreeSet<&'static str>,
    actions: BTreeSet<&'static str>,
    pages: BTreeSet<&'static str>,
    profile: Value,
    roles: Vec<Value>,
}

fn catalogue_order(caps: &BTreeSet<&str>) -> Vec<&'static str> {
    CAPABILITIES.iter().map(|c| c.id).filter(|id| caps.contains(id)).collect()
}

fn resolve_side(r: &Resolve) -> Side {
    let admin = r.org_role == "admin";
    let custom: Vec<&CustomIn> = if r.role_views { r.custom.iter().filter(|c| applies(c, &r.scope)).collect() } else { vec![] };
    let restricted = !admin && !custom.is_empty();
    let mut caps: BTreeSet<&'static str> = BTreeSet::new();
    let mut actions: BTreeSet<&'static str> = BTreeSet::new();
    let mut roles = Vec::new();
    let mut take = |id: &str| {
        if let Some(p) = preset(id) {
            caps.extend(p.capabilities.iter().copied());
            actions.extend(preset_actions(p));
        }
    };
    if !restricted && !r.org_role.is_empty() {
        take(&r.org_role);
        roles.push(json!({"id": r.org_role, "kind": "preset", "source": "org-role"}));
    }
    for d in delegated_presets(&r.scopes) {
        take(d);
        roles.push(json!({"id": d, "kind": "preset", "source": "delegation"}));
    }
    for c in &custom {
        let named: Vec<&str> = c.capabilities.iter().map(String::as_str).filter(|id| capability(id).is_some()).collect();
        caps.extend(CAPABILITIES.iter().map(|k| k.id).filter(|id| named.contains(id)));
        actions.extend(custom_actions(&c.capabilities, &c.legacy_actions));
        let name = if c.name.is_empty() { &c.role } else { &c.name };
        roles.push(json!({"id": c.role, "name": name, "kind": "custom", "source": "assignment", "node": c.node}));
    }
    let profile = custom.iter().find(|c| c.primary).or_else(|| custom.first()).map(|c| c.profile.clone()).unwrap_or_else(|| json!({}));
    let pages = pages_of(&caps, admin);
    Side { caps, actions, pages, profile, roles }
}

/// Whether the resolution is narrower than the org role's preset: a non-admin holding a custom role (flag on).
fn is_restricted(r: &Resolve) -> bool {
    r.role_views && r.org_role != "admin" && r.custom.iter().any(|c| applies(c, &r.scope))
}

fn resolve(r: Resolve) -> Value {
    let mut side = resolve_side(&r);
    let mut restricted = is_restricted(&r);
    let mut preview_out = Value::Null;
    if let (true, Some(p)) = (r.role_views, r.preview.as_ref()) {
        let held = side.caps.contains(PREVIEW_CAPABILITY);
        // the previewed side: a preset (everything it is today) or a custom role's capabilities
        let target: Option<(Side, String)> = if let Some(c) = &p.custom {
            let named: BTreeSet<&'static str> =
                CAPABILITIES.iter().map(|k| k.id).filter(|id| c.capabilities.iter().any(|x| x == id)).collect();
            let pages = pages_of(&named, false);
            let actions = custom_actions(&c.capabilities, &c.legacy_actions);
            let name = if c.name.is_empty() { c.id.clone() } else { c.name.clone() };
            Some((Side { caps: named, actions, pages, profile: c.profile.clone(), roles: vec![] }, name))
        } else if let Some(pr) = preset(&p.preset) {
            let caps: BTreeSet<&'static str> = pr.capabilities.iter().copied().collect();
            let name = crate::custom_roles::BUILTIN.iter().find(|(id, ..)| *id == pr.id).map(|(_, n, ..)| n.to_string()).unwrap_or_default();
            let pages = pages_of(&caps, pr.id == "admin");
            Some((Side { caps, actions: preset_actions(pr).into_iter().collect(), pages, profile: json!({}), roles: vec![] }, name))
        } else {
            None
        };
        let Some((t, name)) = target else { return err("unknown_preview_role") };
        let id = p.custom.as_ref().map(|c| c.id.clone()).unwrap_or_else(|| p.preset.clone());
        if !held {
            preview_out = json!({"role": id, "name": name, "honoured": false, "reason": "roles_manage_required"});
        } else {
            side = Side {
                caps: side.caps.intersection(&t.caps).copied().collect(),
                actions: side.actions.intersection(&t.actions).copied().collect(),
                pages: side.pages.intersection(&t.pages).copied().collect(),
                profile: t.profile,
                roles: vec![json!({"id": id, "name": name, "kind": if p.custom.is_some() { "custom" } else { "preset" }, "source": "preview"})],
            };
            restricted = true;
            preview_out = json!({"role": id, "name": name, "honoured": true, "node": p.node});
        }
    }
    let (nav, landing, profile) = compose(&side.pages, &side.profile);
    let runs = side.caps.contains("runs.view_rows");
    let caps = catalogue_order(&side.caps);
    json!({
        "ok": true,
        "org_role": r.org_role,
        "roles": side.roles,
        "capabilities": caps,
        "actions": ACTIONS.iter().map(|a| a.id).filter(|id| side.actions.contains(id)).collect::<Vec<_>>(),
        "data_depth": if runs { "runs" } else { "totals" },
        "aggregate_only": !runs,
        "restricted": restricted,
        "pages": all_pages().into_iter().filter(|k| side.pages.contains(k)).collect::<Vec<_>>(),
        "profile": profile,
        "nav": nav,
        "landing": landing,
        "preview": preview_out,
    })
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Gate {
    #[serde(default)]
    method: String,
    #[serde(default)]
    route: String,
    #[serde(default)]
    action: String,
    /// The view's `restricted` (nothing to narrow when false).
    #[serde(default)]
    restricted: bool,
    /// The request carries an honoured preview.
    #[serde(default)]
    preview: bool,
    #[serde(default)]
    capabilities: Vec<String>,
    #[serde(default)]
    actions: Vec<String>,
    /// A widget metric key (`@runs` for a widget over run rows): the metric's capability must be held.
    #[serde(default)]
    metric: String,
}

fn deny(reason: &str, capability: &str) -> Value {
    json!({"ok": true, "allowed": false, "reason": reason, "capability": capability})
}

/// May the view reach this route (and metric)? Narrowing only: `allowed: true` means "nothing here forbids it", and the
/// org-role ceiling and scope guard have already decided or will decide the rest.
fn gate(g: Gate) -> Value {
    let get = matches!(g.method.as_str(), "GET" | "HEAD" | "OPTIONS");
    if g.preview && !get && !PREVIEW_READ_POSTS.contains(&g.route.as_str()) {
        return deny("preview_read_only", "");
    }
    if !g.restricted {
        return json!({"ok": true, "allowed": true});
    }
    if !g.metric.is_empty() {
        return match role_caps::metric_capability(&g.metric) {
            Some(c) if g.capabilities.iter().any(|x| x == c) => json!({"ok": true, "allowed": true}),
            Some(c) => deny("capability_required", c),
            None => deny("capability_required", ""),
        };
    }
    if ALWAYS_ROUTES.contains(&g.route.as_str()) || g.action.is_empty() || g.action == "public" || g.action == "runtime" {
        return json!({"ok": true, "allowed": true});
    }
    if g.actions.iter().any(|a| *a == g.action) {
        return json!({"ok": true, "allowed": true});
    }
    deny("capability_required", role_caps::capability_for_action(&g.action).unwrap_or(""))
}

/// The ops of this module, or `None` for an op it does not own.
pub fn handle(op: &str, v: Value) -> Option<Value> {
    let bad = || err("invalid_request");
    Some(match op {
        "view_resolve" => match serde_json::from_value::<Resolve>(v) {
            Ok(x) => resolve(x),
            Err(_) => bad(),
        },
        "view_gate" => match serde_json::from_value::<Gate>(v) {
            Ok(x) => gate(x),
            Err(_) => bad(),
        },
        _ => return None,
    })
}

/// The default experience profile of a preset (flag off): every group in order, nothing pinned or hidden, landing on the
/// first unlocked page. Used by tests and the schema.
pub fn default_profile(pages: &BTreeSet<&'static str>) -> Value {
    let (_, _, p) = compose(pages, &Value::Object(Map::new()));
    p
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(op: &str, v: Value) -> Value {
        handle(op, v).expect("known op")
    }

    fn view(v: Value) -> Value {
        let out = call("view_resolve", v);
        assert_eq!(out["ok"], json!(true), "{out}");
        out
    }

    fn strs(v: &Value) -> Vec<&str> {
        v.as_array().unwrap().iter().map(|x| x.as_str().unwrap()).collect()
    }

    fn finance() -> Value {
        json!({"role": "crole_0123456789abcdef", "name": "Finance reviewer", "level": "workspace", "node": "ws_1",
               "capabilities": ["cost.view_totals", "overview.view"], "profile": {"landing": "cost"}})
    }

    #[test]
    fn nav_mirrors_the_catalogue_surfaces() {
        let in_nav: BTreeSet<&str> = all_pages().into_iter().collect();
        let in_caps: BTreeSet<&str> =
            CAPABILITIES.iter().flat_map(|c| c.surfaces.iter().filter_map(|s| s.strip_prefix("nav:"))).collect();
        assert_eq!(in_nav, in_caps);
        assert_eq!(NAV.iter().map(|(g, _)| *g).collect::<Vec<_>>(), GROUPS.iter().map(|g| g.as_str()).collect::<Vec<_>>());
    }

    #[test]
    fn a_preset_view_equals_the_preset_and_is_not_restricted() {
        for id in ["admin", "operator", "viewer", "custodian", "pusher"] {
            let out = view(json!({"org_role": id}));
            let p = preset(id).unwrap();
            let want: Vec<&str> = preset_actions(p);
            assert_eq!(strs(&out["actions"]), want, "{id}");
            assert_eq!(out["restricted"], json!(false), "{id}");
        }
    }

    #[test]
    fn the_default_profile_lands_on_the_first_unlocked_page_and_shows_every_group() {
        let out = view(json!({"org_role": "viewer"}));
        assert_eq!(out["landing"], json!("overview"));
        assert_eq!(out["profile"]["density"], json!("full"));
        let groups: Vec<&str> = out["nav"]["groups"].as_array().unwrap().iter().map(|g| g["id"].as_str().unwrap()).collect();
        assert_eq!(groups, vec!["observe", "evaluate", "govern", "connect"], "a viewer has no Admin pages");
        let admin = view(json!({"org_role": "admin"}));
        assert_eq!(strs(&admin["pages"]), all_pages(), "an org admin reaches every page");
        let ids: Vec<&str> = admin["nav"]["groups"].as_array().unwrap().iter().map(|g| g["id"].as_str().unwrap()).collect();
        assert_eq!(ids.len(), 5);
        let none = view(json!({"org_role": "custodian"}));
        assert_eq!((none["landing"].clone(), none["pages"].clone()), (json!(""), json!([])));
    }

    #[test]
    fn a_custom_role_is_ignored_with_the_flag_off() {
        let off = view(json!({"org_role": "viewer", "scope": {"workspace": "ws_1"}, "custom": [finance()]}));
        assert_eq!(off, view(json!({"org_role": "viewer"})), "flag off: the presets' view, byte for byte");
    }

    #[test]
    fn a_custom_role_replaces_the_org_role_preset_for_the_view_and_restricts() {
        let out = view(json!({"org_role": "operator", "role_views": true, "scope": {"workspace": "ws_1"}, "custom": [finance()]}));
        assert_eq!(out["restricted"], json!(true));
        assert_eq!(strs(&out["capabilities"]), vec!["overview.view", "cost.view_totals"]);
        assert_eq!(strs(&out["pages"]), vec!["overview", "cost", "control-tower"]);
        assert_eq!(out["landing"], json!("cost"));
        assert_eq!(strs(&out["actions"]), vec!["read"]);
        assert_eq!(out["aggregate_only"], json!(true), "no runs.view_rows: totals only");
        assert_eq!(out["data_depth"], json!("totals"));
        // an admin holding the role is not narrowed
        let admin = view(json!({"org_role": "admin", "role_views": true, "scope": {"workspace": "ws_1"}, "custom": [finance()]}));
        assert_eq!(admin["restricted"], json!(false));
        assert_eq!(admin["data_depth"], json!("runs"));
    }

    #[test]
    fn a_role_assigned_on_another_workspace_does_not_apply() {
        let out = view(json!({"org_role": "viewer", "role_views": true, "scope": {"workspace": "ws_2"}, "custom": [finance()]}));
        assert_eq!(out["restricted"], json!(false));
        let via_org = {
            let mut c = finance();
            c["node"] = json!("org_default");
            c["level"] = json!("org");
            view(json!({"org_role": "viewer", "role_views": true, "scope": {"org": "org_default", "workspace": "ws_2"}, "custom": [c]}))
        };
        assert_eq!(via_org["restricted"], json!(true));
    }

    #[test]
    fn delegated_presets_add_to_a_restricted_view_and_primary_sets_the_profile() {
        let mut second = finance();
        second["role"] = json!("crole_1111111111111111");
        second["capabilities"] = json!(["incidents.view"]);
        second["profile"] = json!({"landing": "incidents", "density": "simple"});
        second["primary"] = json!(true);
        let out = view(json!({"org_role": "viewer", "role_views": true, "scope": {"workspace": "ws_1"},
            "scopes": {"auditor": {"org": true}}, "custom": [finance(), second]}));
        assert_eq!(strs(&out["capabilities"]), vec!["overview.view", "cost.view_totals", "incidents.view", "evidence.read", "delegations.view"]);
        assert_eq!(out["landing"], json!("incidents"));
        assert_eq!(out["profile"]["density"], json!("simple"));
        assert!(strs(&out["pages"]).contains(&"audit"));
    }

    #[test]
    fn a_profile_hides_pins_reorders_and_falls_back_when_the_landing_is_lost() {
        let mut c = finance();
        c["profile"] = json!({"landing": "cost", "nav": {"groups": ["govern", "observe"], "pinned": ["cost"], "hidden": ["control-tower"]}});
        let out = view(json!({"org_role": "viewer", "role_views": true, "scope": {"workspace": "ws_1"}, "custom": [c.clone()]}));
        let ids: Vec<&str> = out["nav"]["groups"].as_array().unwrap().iter().map(|g| g["id"].as_str().unwrap()).collect();
        assert_eq!(ids, vec!["govern", "observe"]);
        assert_eq!(out["nav"]["pinned"], json!(["cost"]));
        let observe: Vec<&str> = out["nav"]["groups"][1]["items"].as_array().unwrap().iter().map(|i| i["key"].as_str().unwrap()).collect();
        assert_eq!(observe, vec!["overview"]);
        // the landing names a page the role no longer unlocks: first unlocked page of the first group
        c["profile"] = json!({"landing": "runs"});
        let out = view(json!({"org_role": "viewer", "role_views": true, "scope": {"workspace": "ws_1"}, "custom": [c.clone()]}));
        assert_eq!(out["landing"], json!("overview"));
        // a profile never adds a surface
        c["profile"] = json!({"nav": {"pinned": ["audit"]}});
        let out = view(json!({"org_role": "viewer", "role_views": true, "scope": {"workspace": "ws_1"}, "custom": [c]}));
        assert_eq!(out["nav"]["pinned"], json!([]));
    }

    #[test]
    fn a_preview_is_the_intersection_and_needs_roles_manage() {
        let out = view(json!({"org_role": "admin", "role_views": true, "preview": {"preset": "viewer"}}));
        assert_eq!(out["preview"]["honoured"], json!(true));
        assert_eq!(out["restricted"], json!(true));
        let viewer = view(json!({"org_role": "viewer"}));
        assert_eq!(out["pages"], viewer["pages"], "the preview of a preset equals that preset's own nav");
        assert_eq!(out["actions"], viewer["actions"]);
        assert_eq!(out["landing"], viewer["landing"]);
        // a viewer cannot preview
        let denied = view(json!({"org_role": "viewer", "role_views": true, "preview": {"preset": "admin"}}));
        assert_eq!(denied["preview"]["honoured"], json!(false));
        assert_eq!(denied["preview"]["reason"], json!("roles_manage_required"));
        assert_eq!(denied["restricted"], json!(false));
        assert_eq!(denied["pages"], viewer["pages"]);
        let flagless = view(json!({"org_role": "admin", "preview": {"preset": "viewer"}}));
        assert_eq!(flagless["preview"], Value::Null, "the preview is ignored with the flag off");
        let bad = call("view_resolve", json!({"org_role": "admin", "role_views": true, "preview": {"preset": "nope"}}));
        assert_eq!(bad["error"], json!("unknown_preview_role"));
        let custom = view(json!({"org_role": "admin", "role_views": true,
            "preview": {"custom": {"id": "crole_0123456789abcdef", "name": "Finance reviewer", "capabilities": ["cost.view_totals"], "profile": {"landing": "cost"}}}}));
        assert_eq!(strs(&custom["pages"]), vec!["cost"]);
        assert_eq!(custom["landing"], json!("cost"));
        assert_eq!(custom["aggregate_only"], json!(true));
    }

    #[test]
    fn the_gate_narrows_by_action_and_names_the_capability() {
        let g = |v: Value| call("view_gate", v);
        let held = json!({"restricted": true, "capabilities": ["cost.view_totals"], "actions": ["read"]});
        let mut v = held.clone();
        v["method"] = json!("PUT");
        v["route"] = json!("/api/guard/rules");
        v["action"] = json!("rules.edit");
        let out = g(v);
        assert_eq!((out["allowed"].clone(), out["reason"].clone(), out["capability"].clone()), (json!(false), json!("capability_required"), json!("guard.manage")));
        let mut v = held.clone();
        v["method"] = json!("GET");
        v["route"] = json!("/api/cost");
        v["action"] = json!("read");
        assert_eq!(g(v)["allowed"], json!(true));
        let mut v = held.clone();
        v["method"] = json!("GET");
        v["route"] = json!("/api/me/view");
        v["action"] = json!("audit");
        assert_eq!(g(v)["allowed"], json!(true), "the view itself is always open");
        // an action no capability gives names no capability
        let mut v = held.clone();
        v["method"] = json!("POST");
        v["route"] = json!("/api/x");
        v["action"] = json!("content");
        assert_eq!((g(v.clone())["capability"].clone(), g(v)["allowed"].clone()), (json!(""), json!(false)));
        // not restricted: nothing to narrow
        let out = g(json!({"restricted": false, "method": "POST", "route": "/api/x", "action": "content"}));
        assert_eq!(out["allowed"], json!(true));
    }

    #[test]
    fn the_gate_checks_widget_metrics_and_refuses_writes_under_a_preview() {
        let g = |v: Value| call("view_gate", v);
        let out = g(json!({"restricted": true, "capabilities": ["cost.view_totals"], "metric": "spend"}));
        assert_eq!(out["allowed"], json!(true));
        let out = g(json!({"restricted": true, "capabilities": ["cost.view_totals"], "metric": "blocked"}));
        assert_eq!((out["allowed"].clone(), out["capability"].clone()), (json!(false), json!("guard.view")));
        let out = g(json!({"restricted": true, "capabilities": ["cost.view_totals"], "metric": "@runs"}));
        assert_eq!(out["capability"], json!("runs.view_rows"));
        let out = g(json!({"restricted": true, "capabilities": [], "metric": "no_such_metric"}));
        assert_eq!((out["allowed"].clone(), out["capability"].clone()), (json!(false), json!("")));
        let post = |route: &str| g(json!({"restricted": true, "preview": true, "method": "POST", "route": route, "action": "read", "actions": ["read"]}));
        assert_eq!(post("/api/dashboards")["reason"], json!("preview_read_only"));
        assert_eq!(post("/api/widgets/query")["allowed"], json!(true), "a read-only POST stays open");
        let out = g(json!({"restricted": true, "preview": true, "method": "GET", "route": "/api/cost", "action": "read", "actions": ["read"]}));
        assert_eq!(out["allowed"], json!(true));
        let out = g(json!({"restricted": false, "preview": true, "method": "PATCH", "route": "/api/profile"}));
        assert_eq!(out["reason"], json!("preview_read_only"), "nothing persists under a preview, the person's own account included");
    }

    #[test]
    fn bad_input_is_an_error_not_a_panic() {
        assert_eq!(call("view_resolve", json!({"org_role": 1}))["ok"], json!(false));
        assert_eq!(call("view_gate", json!({"nope": 1}))["ok"], json!(false));
        assert!(handle("view_other", json!({})).is_none());
    }

    #[test]
    fn the_default_profile_helper_matches_a_resolved_preset() {
        let pages = pages_of(&preset("viewer").unwrap().capabilities.iter().copied().collect(), false);
        assert_eq!(default_profile(&pages), view(json!({"org_role": "viewer"}))["profile"]);
    }
}
