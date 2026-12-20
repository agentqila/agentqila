//! The rules of custom roles v2 (role-based views, phase P1): every decision the store and the routes need, in Rust.
//! JSON in, JSON out through `custom_roles::handle` (ops `role_save_check`, `role_reverse_map`, `lockout_check`,
//! `role_impact`; `role_assign_check` is extended in `custom_roles`).
//!
//! - **`role_save_check`**: a role is `{id, name, description, level, capabilities, legacy_actions, profile}` owned by
//!   a node (`org`, a `department` or a `workspace`). Refused: unknown capabilities, a missing `needs`, a `conflicts`
//!   pair, a capability above the role's level, a profile that names a page the capabilities do not unlock, an owner
//!   that does not fit the level and (the no-escalation rule) anything the saver does not hold at the owner node. Org
//!   admins hold every capability; a workspace or department admin may define roles owned by their own node and limited
//!   to what they hold (decision D4); org-owned roles are org admin only. The derived action list is the expansion of
//!   the capabilities plus the hidden `legacy_actions` (what an older role had that no capability covers), and passes
//!   the same per-action rules as before ([`crate::custom_roles::validate`]): never content, never an escalation.
//! - **`role_reverse_map`**: the smallest covering capability set for an action list, and the remainder as
//!   `legacy_actions`, so migrating a role leaves its effective actions identical.
//! - **`lockout_check`**: the organization keeps at least one enabled, non-service principal holding `roles.manage` and
//!   `users.manage`; a listed workspace keeps one holding `workspaces.administer`.
//! - **`role_impact`**: what a change does to the people who hold the role (counts; ids only when asked for).
use crate::actions::ACTIONS;
use crate::custom_roles::{self, Level, ALL_LEVELS};
use crate::role_caps::{self, capability, CAPABILITIES};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// Most pinned nav items in a profile.
pub const MAX_PINNED: usize = 6;
/// The capability that lets a non-org admin define roles owned by their own department or workspace (D4).
pub const OWNER_ADMIN_CAPABILITY: &str = "workspaces.administer";

fn refuse(reason: &str) -> Value {
    json!({"allowed": false, "reason": reason})
}

fn refuse_with(reason: &str, key: &str, value: &str) -> Value {
    json!({"allowed": false, "reason": reason, key: value})
}

fn parse_level(s: &str) -> Option<Level> {
    ALL_LEVELS.iter().copied().find(|l| l.as_str() == s)
}

/// The capabilities `ids` plus everything they need, catalogue order.
fn in_catalogue_order<S: AsRef<str>>(ids: &[S]) -> Vec<&'static str> {
    CAPABILITIES.iter().map(|c| c.id).filter(|id| ids.iter().any(|x| x.as_ref() == *id)).collect()
}

// ---- profile ---------------------------------------------------------------------------------------------------------

/// The pages (`nav:<key>` stripped) the capabilities unlock.
fn unlocked_pages(caps: &[&str]) -> BTreeSet<String> {
    let mut out: BTreeSet<String> = role_caps::ALWAYS_SURFACES.iter().filter_map(|s| s.strip_prefix("nav:")).map(str::to_string).collect();
    for c in caps.iter().filter_map(|id| capability(id)) {
        out.extend(c.surfaces.iter().filter_map(|s| s.strip_prefix("nav:")).map(str::to_string));
    }
    out
}

fn str_list(v: &Value, field: &str) -> Result<Vec<String>, ()> {
    match v.get(field) {
        None | Some(Value::Null) => Ok(vec![]),
        Some(Value::Array(a)) => a.iter().map(|x| x.as_str().map(str::to_string).ok_or(())).collect(),
        _ => Err(()),
    }
}

/// Validate a profile against the pages the role's capabilities unlock; the normalised profile, or the refusal reason.
/// A profile only removes or reorders: it never names a page the capabilities do not unlock.
fn check_profile(profile: &Value, caps: &[&str]) -> Result<Value, &'static str> {
    let Some(p) = profile.as_object() else {
        return if profile.is_null() { Ok(json!({})) } else { Err("invalid_profile") };
    };
    let pages = unlocked_pages(caps);
    let mut out = Map::new();
    for k in p.keys() {
        if !["landing", "nav", "dashboard", "density"].contains(&k.as_str()) {
            return Err("invalid_profile");
        }
    }
    if let Some(l) = p.get("landing") {
        match l.as_str() {
            Some("") => {}
            Some(page) if pages.contains(page) => {
                out.insert("landing".into(), json!(page));
            }
            Some(_) => return Err("landing_not_unlocked"),
            None => return Err("invalid_profile"),
        }
    }
    if let Some(d) = p.get("density") {
        match d.as_str() {
            Some(x @ ("simple" | "full")) => {
                out.insert("density".into(), json!(x));
            }
            _ => return Err("invalid_density"),
        }
    }
    if let Some(d) = p.get("dashboard") {
        match d.as_str() {
            Some(x) if x.chars().count() <= 64 => {
                if !x.is_empty() {
                    out.insert("dashboard".into(), json!(x));
                }
            }
            _ => return Err("invalid_profile"),
        }
    }
    if let Some(nav) = p.get("nav") {
        let Some(n) = nav.as_object() else { return Err("invalid_profile") };
        if n.keys().any(|k| !["groups", "pinned", "hidden"].contains(&k.as_str())) {
            return Err("invalid_profile");
        }
        let mut nav_out = Map::new();
        let groups = str_list(nav, "groups").map_err(|_| "invalid_profile")?;
        if groups.iter().any(|g| !role_caps::GROUPS.iter().any(|x| x.as_str() == g)) || has_dup(&groups) {
            return Err("invalid_profile");
        }
        let pinned = str_list(nav, "pinned").map_err(|_| "invalid_profile")?;
        let hidden = str_list(nav, "hidden").map_err(|_| "invalid_profile")?;
        if pinned.len() > MAX_PINNED {
            return Err("too_many_pinned");
        }
        if has_dup(&pinned) || has_dup(&hidden) {
            return Err("invalid_profile");
        }
        if pinned.iter().chain(hidden.iter()).any(|x| !pages.contains(x)) {
            return Err("profile_not_unlocked");
        }
        if pinned.iter().any(|x| hidden.contains(x)) {
            return Err("invalid_profile");
        }
        if let Some(l) = out.get("landing").and_then(Value::as_str) {
            if hidden.iter().any(|h| h == l) {
                return Err("landing_hidden");
            }
        }
        if n.contains_key("groups") {
            nav_out.insert("groups".into(), json!(groups));
        }
        if n.contains_key("pinned") {
            nav_out.insert("pinned".into(), json!(pinned));
        }
        if n.contains_key("hidden") {
            nav_out.insert("hidden".into(), json!(hidden));
        }
        out.insert("nav".into(), Value::Object(nav_out));
    }
    Ok(Value::Object(out))
}

fn has_dup(v: &[String]) -> bool {
    v.iter().enumerate().any(|(i, x)| v[i + 1..].contains(x))
}

// ---- who holds what --------------------------------------------------------------------------------------------------

/// The capabilities a principal holds at a node, as the host reports them. An org admin holds every capability.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Holder {
    #[serde(default)]
    org_admin: bool,
    #[serde(default)]
    capabilities: Vec<String>,
}

impl Holder {
    fn holds(&self, id: &str) -> bool {
        self.org_admin || self.capabilities.iter().any(|c| c == id)
    }
}

// ---- role_save_check -------------------------------------------------------------------------------------------------

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RoleV2 {
    #[serde(default)]
    id: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    description: String,
    level: String,
    #[serde(default)]
    capabilities: Vec<String>,
    #[serde(default)]
    legacy_actions: Vec<String>,
    #[serde(default)]
    profile: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Owner {
    kind: String,
    #[serde(default)]
    id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Existing {
    id: String,
    name: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SaveCheck {
    role: RoleV2,
    owner: Owner,
    #[serde(default)]
    existing: Vec<Existing>,
    #[serde(default)]
    saver: Holder,
}

/// Whether a role of `level` may be owned by a node of `owner_kind`: org-owned roles may be any level; a department's
/// roles are department level or narrower on the governance ladder; a workspace's, workspace or narrower.
fn owner_fits(owner_kind: &str, level: Level) -> bool {
    match owner_kind {
        "org" => true,
        "department" => matches!(level.rank(), Some(r) if r >= 1),
        "workspace" => matches!(level.rank(), Some(r) if r >= 2),
        _ => false,
    }
}

fn save_check(c: SaveCheck) -> Value {
    let r = c.role;
    if !["org", "department", "workspace"].contains(&c.owner.kind.as_str()) {
        return refuse("invalid_owner");
    }
    if c.owner.kind != "org" && c.owner.id.is_empty() {
        return refuse("invalid_owner");
    }
    let Some(level) = parse_level(&r.level) else { return refuse("invalid_level") };
    for id in &r.capabilities {
        if capability(id).is_none() {
            return refuse_with("unknown_capability", "capability", id);
        }
    }
    if has_dup(&r.capabilities) {
        return refuse("duplicate_capability");
    }
    if r.capabilities.is_empty() && r.legacy_actions.is_empty() {
        return refuse("empty_capabilities");
    }
    if let Some((cap, need)) = role_caps::missing_need(&r.capabilities) {
        return json!({"allowed": false, "reason": "missing_dependency", "capability": cap, "needs": need});
    }
    if let Some((cap, with)) = role_caps::conflicting(&r.capabilities) {
        return json!({"allowed": false, "reason": "conflicting_capabilities", "capability": cap, "with": with});
    }
    for id in &r.capabilities {
        if !custom_roles::fits(level, capability(id).expect("checked").min_level) {
            return refuse_with("above_level", "capability", id);
        }
    }
    if !owner_fits(&c.owner.kind, level) {
        return refuse("owner_level_mismatch");
    }
    let caps = in_catalogue_order(&r.capabilities);
    let profile = match check_profile(&r.profile, &caps) {
        Ok(p) => p,
        Err(why) => return refuse(why),
    };
    // the derived action list: the capabilities' expansion plus the hidden legacy pass-through, then the same rules
    // every action list has always passed (registered, never content, never an escalation, fits the level, unique name)
    let mut derived: Vec<&str> = role_caps::expand(&caps).expect("checked");
    for a in &r.legacy_actions {
        if !derived.contains(&a.as_str()) {
            derived.push(a);
        }
    }
    let derived_owned: Vec<String> = derived.iter().map(|s| s.to_string()).collect();
    let existing: Vec<Value> = c.existing.iter().map(|e| json!({"id": e.id, "name": e.name})).collect();
    let checked = custom_roles::validate_value(json!({
        "role": {"id": r.id, "name": r.name, "description": r.description, "level": r.level, "actions": derived_owned},
        "existing": existing,
    }));
    if checked["allowed"] != json!(true) {
        return checked;
    }
    // no escalation: the saver holds every capability (hence every action) of the role at the owner node
    if !c.saver.org_admin {
        if c.owner.kind == "org" {
            return refuse("org_roles_admin_only");
        }
        if !c.saver.holds(OWNER_ADMIN_CAPABILITY) {
            return refuse("roles_manage_required");
        }
        if !r.legacy_actions.is_empty() {
            return refuse("legacy_actions_org_admin_only");
        }
        for id in &caps {
            if !c.saver.holds(id) {
                return refuse_with("escalation", "capability", id);
            }
        }
    }
    let mut role = checked["role"].clone();
    role["capabilities"] = json!(caps);
    role["legacy_actions"] = json!(sorted_actions(&r.legacy_actions));
    role["profile"] = profile;
    role["owner"] = json!({"kind": c.owner.kind, "id": c.owner.id});
    json!({"allowed": true, "role": role})
}

/// `actions` in registry order, deduplicated (unregistered ids kept last, in the given order).
fn sorted_actions(actions: &[String]) -> Vec<String> {
    let mut out: Vec<String> = ACTIONS.iter().map(|a| a.id).filter(|id| actions.iter().any(|x| x == id)).map(str::to_string).collect();
    for a in actions {
        if !out.contains(a) {
            out.push(a.clone());
        }
    }
    out
}

// ---- role_reverse_map ------------------------------------------------------------------------------------------------

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReverseMap {
    actions: Vec<String>,
    #[serde(default)]
    level: Option<String>,
}

/// The smallest covering capability set for `actions` and the remainder: capabilities are taken greedily (most new
/// actions first, catalogue order on ties) while everything they and their needs expand to is inside `actions`, they fit
/// the level and do not conflict with those already taken; what no capability covers is `legacy_actions`. The effective
/// action set is exactly `actions`: `expand(capabilities) + legacy_actions`.
pub fn reverse_map(actions: &[String], level: Option<Level>) -> (Vec<&'static str>, Vec<String>) {
    let want: BTreeSet<&str> = actions.iter().map(String::as_str).collect();
    // each candidate with its needs closure
    let closure = |id: &'static str| -> Vec<&'static str> {
        let mut out = vec![id];
        let mut i = 0;
        while i < out.len() {
            for n in capability(out[i]).map(|c| c.needs).unwrap_or(&[]) {
                if !out.contains(n) {
                    out.push(n);
                }
            }
            i += 1;
        }
        out
    };
    let mut chosen: Vec<&'static str> = Vec::new();
    let mut covered: BTreeSet<&str> = BTreeSet::new();
    loop {
        let mut best: Option<(usize, Vec<&'static str>)> = None;
        for c in CAPABILITIES {
            if chosen.contains(&c.id) {
                continue;
            }
            let cl = closure(c.id);
            if level.map(|l| cl.iter().any(|x| !custom_roles::fits(l, capability(x).expect("known").min_level))).unwrap_or(false) {
                continue;
            }
            let acts: Vec<&str> = cl.iter().flat_map(|x| capability(x).expect("known").actions.iter().copied()).collect();
            if acts.iter().any(|a| !want.contains(a)) {
                continue;
            }
            let mut union: Vec<&'static str> = chosen.clone();
            union.extend(cl.iter().copied());
            if role_caps::conflicting(&union).is_some() {
                continue;
            }
            let gain = acts.iter().filter(|a| !covered.contains(*a)).collect::<BTreeSet<_>>().len();
            if gain > 0 && best.as_ref().map(|(g, _)| gain > *g).unwrap_or(true) {
                best = Some((gain, cl));
            }
        }
        let Some((_, cl)) = best else { break };
        for x in cl {
            if !chosen.contains(&x) {
                chosen.push(x);
                covered.extend(capability(x).expect("known").actions.iter().copied());
            }
        }
    }
    let caps = in_catalogue_order(&chosen);
    let legacy: Vec<String> = sorted_actions(actions).into_iter().filter(|a| !covered.contains(a.as_str())).collect();
    (caps, legacy)
}

fn reverse_map_op(r: ReverseMap) -> Value {
    let level = match r.level.as_deref() {
        None | Some("") => None,
        Some(s) => match parse_level(s) {
            Some(l) => Some(l),
            None => return refuse("invalid_level"),
        },
    };
    let (caps, legacy) = reverse_map(&r.actions, level);
    json!({"allowed": true, "capabilities": caps, "legacy_actions": legacy})
}

// ---- lockout_check ---------------------------------------------------------------------------------------------------

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)] // the host sends the id; only the facts decide
struct Person {
    #[serde(default)]
    id: String,
    #[serde(default = "yes")]
    enabled: bool,
    #[serde(default)]
    service: bool,
    #[serde(default)]
    org_admin: bool,
    #[serde(default)]
    capabilities: Vec<String>,
}

fn yes() -> bool {
    true
}

impl Person {
    fn holds_all(&self, ids: &[&str]) -> bool {
        self.enabled && !self.service && ids.iter().all(|i| self.org_admin || self.capabilities.iter().any(|c| c == i))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WsWorld {
    id: String,
    #[serde(default)]
    people: Vec<Person>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Lockout {
    /// Everyone with any org-level access, after the change.
    #[serde(default)]
    org: Vec<Person>,
    /// Workspaces to check, each with the people who hold anything there after the change.
    #[serde(default)]
    workspaces: Vec<WsWorld>,
}

/// The org keeps one enabled non-service holder of `roles.manage` and `users.manage`; each listed workspace keeps one
/// holder of `workspaces.administer`.
fn lockout_check(l: Lockout) -> Value {
    if !l.org.iter().any(|p| p.holds_all(&["roles.manage", "users.manage"])) {
        return refuse("last_org_admin");
    }
    for w in &l.workspaces {
        if !w.people.iter().any(|p| p.holds_all(&[OWNER_ADMIN_CAPABILITY])) {
            return refuse_with("last_workspace_admin", "workspace", &w.id);
        }
    }
    json!({"allowed": true})
}

// ---- role_impact -----------------------------------------------------------------------------------------------------

#[derive(Deserialize, Clone, Default)]
#[serde(deny_unknown_fields)]
struct Side {
    #[serde(default)]
    capabilities: Vec<String>,
    /// Accepted so a stored version can be sent as it is; the capabilities decide what is gained or lost.
    #[serde(default)]
    #[allow(dead_code)]
    legacy_actions: Vec<String>,
    #[serde(default)]
    profile: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Who {
    id: String,
    /// What the person holds through their other roles.
    #[serde(default)]
    other_capabilities: Vec<String>,
    /// Whether this role is the one that sets their landing page.
    #[serde(default)]
    primary: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Impact {
    before: Side,
    after: Side,
    #[serde(default)]
    holders: Vec<Who>,
    /// Answer with user ids (only for a caller who may manage users).
    #[serde(default)]
    include_ids: bool,
    /// The world after the change, for the lockout verdict.
    #[serde(default)]
    world_after: Option<Lockout>,
}

fn landing_of(p: &Value) -> String {
    p.get("landing").and_then(Value::as_str).unwrap_or("").to_string()
}

/// What a role change does: how many holders gain or lose which capabilities, how many land on a different page, and
/// whether the organization would be locked out.
fn impact(i: Impact) -> Value {
    let mut gained: BTreeMap<&'static str, u64> = BTreeMap::new();
    let mut lost: BTreeMap<&'static str, u64> = BTreeMap::new();
    let (mut affected, mut landing_changed) = (0u64, 0u64);
    let mut ids: Vec<&str> = Vec::new();
    let landing_moves = landing_of(&i.before.profile) != landing_of(&i.after.profile);
    for w in &i.holders {
        let others: BTreeSet<&str> = w.other_capabilities.iter().map(String::as_str).collect();
        let before: BTreeSet<&str> = i.before.capabilities.iter().map(String::as_str).chain(others.iter().copied()).collect();
        let after: BTreeSet<&str> = i.after.capabilities.iter().map(String::as_str).chain(others.iter().copied()).collect();
        let (g, l): (Vec<&str>, Vec<&str>) = (after.difference(&before).copied().collect(), before.difference(&after).copied().collect());
        for id in &g {
            if let Some(c) = capability(id) {
                *gained.entry(c.id).or_default() += 1;
            }
        }
        for id in &l {
            if let Some(c) = capability(id) {
                *lost.entry(c.id).or_default() += 1;
            }
        }
        let moved = w.primary && landing_moves;
        if moved {
            landing_changed += 1;
        }
        if !g.is_empty() || !l.is_empty() || moved {
            affected += 1;
            ids.push(&w.id);
        }
    }
    let mut out = json!({
        "users_affected": affected,
        "gained": gained, "lost": lost,
        "landing_changed": landing_changed,
        "holders": i.holders.len(),
    });
    if i.include_ids {
        out["user_ids"] = json!(ids);
    }
    let verdict = i.world_after.map(lockout_check).unwrap_or_else(|| json!({"allowed": true}));
    out["lockout"] = verdict;
    out
}

// ---- role_expand and role_diff ---------------------------------------------------------------------------------------

#[derive(Deserialize, Clone, Default)]
#[serde(deny_unknown_fields)]
struct Version {
    #[serde(default)]
    capabilities: Vec<String>,
    #[serde(default)]
    legacy_actions: Vec<String>,
    #[serde(default)]
    profile: Value,
}

impl Version {
    /// The effective action ids: the capabilities' expansion plus the legacy pass-through, registry order.
    fn actions(&self) -> Result<Vec<String>, String> {
        let mut held: Vec<String> = role_caps::expand(&self.capabilities)?.into_iter().map(str::to_string).collect();
        for a in &self.legacy_actions {
            if !held.contains(a) {
                held.push(a.clone());
            }
        }
        Ok(sorted_actions(&held))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Expand {
    #[serde(default)]
    capabilities: Vec<String>,
    #[serde(default)]
    legacy_actions: Vec<String>,
}

fn expand_op(e: Expand) -> Value {
    let v = Version { capabilities: e.capabilities, legacy_actions: e.legacy_actions, profile: Value::Null };
    match v.actions() {
        Ok(actions) => json!({"allowed": true, "actions": actions}),
        Err(id) => refuse_with("unknown_capability", "capability", &id),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Diff {
    before: Version,
    after: Version,
}

fn minus<'a>(a: &'a [String], b: &[String]) -> Vec<&'a str> {
    a.iter().filter(|x| !b.contains(x)).map(String::as_str).collect()
}

/// What changed between two versions of a role: capabilities and effective actions added and removed, and which
/// profile fields differ (`landing`, `density`, `dashboard`, `nav.groups`, `nav.pinned`, `nav.hidden`).
fn diff_op(d: Diff) -> Value {
    let (ba, aa) = match (d.before.actions(), d.after.actions()) {
        (Ok(b), Ok(a)) => (b, a),
        (Err(id), _) | (_, Err(id)) => return refuse_with("unknown_capability", "capability", &id),
    };
    let mut fields: Vec<String> = Vec::new();
    let get = |p: &Value, path: &[&str]| -> Value {
        let mut cur = p;
        for k in path {
            match cur.get(k) {
                Some(x) => cur = x,
                None => return Value::Null,
            }
        }
        cur.clone()
    };
    for path in [&["landing"][..], &["density"], &["dashboard"], &["nav", "groups"], &["nav", "pinned"], &["nav", "hidden"]] {
        if get(&d.before.profile, path) != get(&d.after.profile, path) {
            fields.push(path.join("."));
        }
    }
    json!({
        "allowed": true,
        "capabilities_added": minus(&d.after.capabilities, &d.before.capabilities),
        "capabilities_removed": minus(&d.before.capabilities, &d.after.capabilities),
        "legacy_added": minus(&d.after.legacy_actions, &d.before.legacy_actions),
        "legacy_removed": minus(&d.before.legacy_actions, &d.after.legacy_actions),
        "actions_added": minus(&aa, &ba),
        "actions_removed": minus(&ba, &aa),
        "profile_changed": fields,
        "landing": {"before": landing_of(&d.before.profile), "after": landing_of(&d.after.profile)},
    })
}

// ---- entry -----------------------------------------------------------------------------------------------------------

/// The ops of this module, or `None` for an op it does not own.
pub fn handle(op: &str, v: Value) -> Option<Value> {
    let bad = || json!({"ok": false, "error": "invalid_request"});
    let out = match op {
        "role_save_check" => match serde_json::from_value::<SaveCheck>(v) {
            Ok(x) => save_check(x),
            Err(_) => return Some(bad()),
        },
        "role_reverse_map" => match serde_json::from_value::<ReverseMap>(v) {
            Ok(x) => reverse_map_op(x),
            Err(_) => return Some(bad()),
        },
        "lockout_check" => match serde_json::from_value::<Lockout>(v) {
            Ok(x) => lockout_check(x),
            Err(_) => return Some(bad()),
        },
        "role_impact" => match serde_json::from_value::<Impact>(v) {
            Ok(x) => impact(x),
            Err(_) => return Some(bad()),
        },
        "role_expand" => match serde_json::from_value::<Expand>(v) {
            Ok(x) => expand_op(x),
            Err(_) => return Some(bad()),
        },
        "role_diff" => match serde_json::from_value::<Diff>(v) {
            Ok(x) => diff_op(x),
            Err(_) => return Some(bad()),
        },
        _ => return None,
    };
    let mut out = out;
    out["ok"] = Value::Bool(true);
    Some(out)
}

/// Whether a holder reported by the host holds `id` (used by the assign check).
pub(crate) fn holder_holds(org_admin: bool, caps: &[String], id: &str) -> bool {
    Holder { org_admin, capabilities: caps.to_vec() }.holds(id)
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "crole_0123456789abcdef";

    fn call(op: &str, v: Value) -> Value {
        let mut v = v;
        v["op"] = json!(op);
        custom_roles::handle(v)
    }

    fn save(role: Value, owner: Value, saver: Value) -> Value {
        call("role_save_check", json!({"role": role, "owner": owner, "existing": [], "saver": saver}))
    }

    fn role(caps: Value) -> Value {
        json!({"id": ID, "name": "Finance reviewer", "description": "d", "level": "org", "capabilities": caps})
    }

    fn admin() -> Value {
        json!({"org_admin": true})
    }

    fn org() -> Value {
        json!({"kind": "org", "id": "org_default"})
    }

    #[test]
    fn an_org_admin_saves_a_role_and_gets_its_derived_actions() {
        let out = save(role(json!(["cost.view_totals", "audit.read"])), org(), admin());
        assert_eq!(out["allowed"], json!(true), "{out}");
        assert_eq!(out["role"]["actions"], json!(["read", "audit", "audit.read"]));
        assert_eq!(out["role"]["capabilities"], json!(["cost.view_totals", "audit.read"]));
        assert_eq!(out["role"]["owner"], json!({"kind": "org", "id": "org_default"}));
        assert_eq!(out["role"]["slug"], json!("finance_reviewer"));
    }

    #[test]
    fn unknown_missing_conflicting_and_too_high_capabilities_are_refused() {
        let why = |caps: Value, level: &str| {
            let mut r = role(caps);
            r["level"] = json!(level);
            let o = save(r, org(), admin());
            (o["reason"].clone(), o.get("capability").cloned().or(o.get("with").cloned()).unwrap_or(Value::Null))
        };
        assert_eq!(why(json!(["nope.nope"]), "org"), (json!("unknown_capability"), json!("nope.nope")));
        assert_eq!(why(json!(["debug.control"]), "org").0, json!("missing_dependency"));
        assert_eq!(why(json!(["evidence.read", "roles.manage"]), "org"), (json!("conflicting_capabilities"), json!("evidence.read")));
        assert_eq!(why(json!(["settings.manage"]), "workspace"), (json!("above_level"), json!("settings.manage")));
        assert_eq!(why(json!(["overview.view"]), "galaxy").0, json!("invalid_level"));
        assert_eq!(why(json!([]), "org").0, json!("empty_capabilities"));
        assert_eq!(why(json!(["overview.view", "overview.view"]), "org").0, json!("duplicate_capability"));
        assert_eq!(why(json!(["debug.inspect"]), "workspace").0, json!("above_level"));
        assert_eq!(why(json!(["debug.inspect"]), "namespace").0, Value::Null);
    }

    #[test]
    fn legacy_actions_pass_the_old_rules_and_never_carry_content() {
        let mut r = role(json!(["overview.view"]));
        r["legacy_actions"] = json!(["audit"]);
        assert_eq!(save(r.clone(), org(), admin())["role"]["actions"], json!(["read", "audit"]));
        for (a, why) in [("content", "content_action"), ("delegated.grant", "escalation"), ("nope", "unknown_action")] {
            r["legacy_actions"] = json!([a]);
            assert_eq!(save(r.clone(), org(), admin())["reason"], json!(why), "{a}");
        }
        let mut only = role(json!([]));
        only["legacy_actions"] = json!(["read"]);
        assert_eq!(save(only, org(), admin())["allowed"], json!(true));
    }

    #[test]
    fn names_are_still_unique_and_reserved() {
        let out = call("role_save_check", json!({"role": role(json!(["overview.view"])), "owner": org(), "saver": admin(),
            "existing": [{"id": "crole_ffffffffffffffff", "name": "finance  reviewer"}]}));
        assert_eq!(out["reason"], json!("name_taken"));
        let mut r = role(json!(["overview.view"]));
        r["name"] = json!("Auditor");
        assert_eq!(save(r, org(), admin())["reason"], json!("reserved_name"));
    }

    #[test]
    fn nobody_saves_more_than_they_hold() {
        let ws = json!({"kind": "workspace", "id": "ws_1"});
        let saver = |caps: Value| json!({"capabilities": caps});
        let mut r = role(json!(["runs.view_rows", "cost.view_totals"]));
        r["level"] = json!("workspace");
        // a workspace admin defines a workspace-owned role limited to what they hold (D4)
        let held = saver(json!(["workspaces.administer", "runs.view_rows", "cost.view_totals"]));
        assert_eq!(save(r.clone(), ws.clone(), held)["allowed"], json!(true));
        let short = saver(json!(["workspaces.administer", "runs.view_rows"]));
        let out = save(r.clone(), ws.clone(), short);
        assert_eq!((out["reason"].clone(), out["capability"].clone()), (json!("escalation"), json!("cost.view_totals")));
        assert_eq!(save(r.clone(), ws.clone(), saver(json!(["runs.view_rows", "cost.view_totals"])))["reason"], json!("roles_manage_required"));
        // org-owned roles are org admin only, whatever the saver holds
        assert_eq!(save(r.clone(), org(), saver(json!(["workspaces.administer", "runs.view_rows", "cost.view_totals"])))["reason"],
            json!("org_roles_admin_only"));
        // a workspace-owned role cannot be wider than the workspace
        let mut wide = role(json!(["overview.view"]));
        wide["level"] = json!("org");
        assert_eq!(save(wide, ws.clone(), admin())["reason"], json!("owner_level_mismatch"));
        // legacy pass-through is org admin only
        r["legacy_actions"] = json!(["token"]);
        assert_eq!(save(r, ws, saver(json!(["workspaces.administer", "runs.view_rows", "cost.view_totals"])))["reason"],
            json!("legacy_actions_org_admin_only"));
        assert_eq!(save(role(json!(["overview.view"])), json!({"kind": "galaxy", "id": "x"}), admin())["reason"], json!("invalid_owner"));
        assert_eq!(save(role(json!(["overview.view"])), json!({"kind": "workspace", "id": ""}), admin())["reason"], json!("invalid_owner"));
    }

    /// Q3 as a property: over every combination of a saver's held capabilities and a role's capabilities (small
    /// worlds, exhaustive), no saved role holds a capability the saver does not.
    #[test]
    fn no_saved_role_ever_contains_a_capability_the_saver_lacks() {
        let pool = ["overview.view", "cost.view_totals", "runs.view_rows", "guard.view", "guard.manage", "debug.inspect"];
        let n = pool.len();
        let pick = |mask: u32| -> Vec<&str> { (0..n).filter(|i| mask >> i & 1 == 1).map(|i| pool[i]).collect() };
        let mut saved = 0;
        for held in 0..(1u32 << n) {
            let saver_caps: Vec<&str> = std::iter::once("workspaces.administer").chain(pick(held)).collect();
            for want in 1..(1u32 << n) {
                let mut r = role(json!(pick(want)));
                r["level"] = json!("workspace");
                let out = save(r, json!({"kind": "workspace", "id": "ws_1"}), json!({"capabilities": saver_caps}));
                if out["allowed"] == json!(true) {
                    saved += 1;
                    for c in out["role"]["capabilities"].as_array().unwrap() {
                        assert!(saver_caps.contains(&c.as_str().unwrap()), "saved {c} without holding it");
                    }
                }
            }
        }
        assert!(saved > 0);
    }

    #[test]
    fn a_profile_only_removes_or_reorders_what_the_capabilities_unlock() {
        let with = |profile: Value| {
            let mut r = role(json!(["runs.view_rows", "cost.view_totals"]));
            r["profile"] = profile;
            save(r, org(), admin())
        };
        let ok = with(json!({"landing": "runs", "density": "simple", "nav": {"groups": ["observe"], "pinned": ["runs"], "hidden": ["cost"]}}));
        assert_eq!(ok["allowed"], json!(true), "{ok}");
        assert_eq!(ok["role"]["profile"]["landing"], json!("runs"));
        assert_eq!(with(json!({"landing": "guard"}))["reason"], json!("landing_not_unlocked"));
        assert_eq!(with(json!({"nav": {"pinned": ["guard"]}}))["reason"], json!("profile_not_unlocked"));
        assert_eq!(with(json!({"nav": {"hidden": ["settings"]}}))["reason"], json!("profile_not_unlocked"));
        assert_eq!(with(json!({"density": "huge"}))["reason"], json!("invalid_density"));
        assert_eq!(with(json!({"colour": "red"}))["reason"], json!("invalid_profile"));
        assert_eq!(with(json!({"landing": "runs", "nav": {"hidden": ["runs"]}}))["reason"], json!("landing_hidden"));
        assert_eq!(with(json!({"nav": {"groups": ["nope"]}}))["reason"], json!("invalid_profile"));
        assert_eq!(with(json!({"nav": {"pinned": ["runs", "runs"]}}))["reason"], json!("invalid_profile"));
        assert_eq!(with(Value::Null)["role"]["profile"], json!({}));
    }

    #[test]
    fn at_most_six_pins() {
        let mut r = role(json!(["overview.view", "cost.view_totals", "runs.view_rows", "incidents.view", "quality.view", "guard.view", "connect.view"]));
        r["profile"] = json!({"nav": {"pinned": ["overview", "control-tower", "cost", "runs", "compare", "incidents", "quality"]}});
        assert_eq!(save(r, org(), admin())["reason"], json!("too_many_pinned"));
    }

    // ---- reverse map

    fn rm(actions: Value, level: Option<&str>) -> (Vec<String>, Vec<String>) {
        let mut v = json!({"actions": actions});
        if let Some(l) = level {
            v["level"] = json!(l);
        }
        let out = call("role_reverse_map", v);
        let get = |k: &str| out[k].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect::<Vec<_>>();
        (get("capabilities"), get("legacy_actions"))
    }

    #[test]
    fn reverse_mapping_keeps_the_effective_actions_identical() {
        for acts in [
            json!(["read", "audit"]),
            json!(["read", "audit", "audit.read", "run.debug.list"]),
            json!(["run.debug.list", "run.debug.control"]),
            json!(["delegated.workspace.view", "read"]),
            json!(["config"]),
            json!(["audit"]),
            json!(["read", "nope", "content"]),
            json!(["read", "delegated.audit.read", "users"]),
        ] {
            let (caps, legacy) = rm(acts.clone(), None);
            let mut got: BTreeSet<String> = role_caps::expand(&caps).unwrap().into_iter().map(str::to_string).collect();
            got.extend(legacy.iter().cloned());
            let want: BTreeSet<String> = acts.as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect();
            assert_eq!(got, want, "{acts}");
        }
    }

    #[test]
    fn reverse_mapping_takes_the_smallest_cover_and_leaves_the_remainder_hidden() {
        let (caps, legacy) = rm(json!(["read", "audit", "audit.read"]), None);
        assert_eq!(caps, vec!["overview.view", "audit.read"]);
        assert!(legacy.is_empty());
        let (caps, legacy) = rm(json!(["audit"]), None);
        assert!(caps.is_empty() && legacy == vec!["audit"], "{caps:?} {legacy:?}");
        let (caps, legacy) = rm(json!(["run.debug.list", "run.debug.control"]), Some("namespace"));
        assert_eq!(caps, vec!["debug.inspect", "debug.control"]);
        assert!(legacy.is_empty());
        // a conflicting pair is not both taken: the second stays legacy
        let (caps, legacy) = rm(json!(["delegated.audit.read", "users", "grants.manage", "identity.manage"]), None);
        assert!(role_caps::conflicting(&caps).is_none(), "{caps:?}");
        assert_eq!(caps.len() + legacy.len() > 0, true);
    }

    #[test]
    fn every_preset_reverse_maps_to_an_equal_action_set() {
        for p in role_caps::PRESETS {
            let acts: Vec<String> = role_caps::preset_actions(p).iter().map(|s| s.to_string()).collect();
            let (caps, legacy) = reverse_map(&acts, None);
            let mut got: BTreeSet<String> = role_caps::expand(&caps).unwrap().into_iter().map(str::to_string).collect();
            got.extend(legacy);
            assert_eq!(got, acts.iter().cloned().collect::<BTreeSet<_>>(), "{}", p.id);
        }
    }

    // ---- lockout

    fn person(id: &str, enabled: bool, service: bool, caps: Value) -> Value {
        json!({"id": id, "enabled": enabled, "service": service, "capabilities": caps})
    }

    #[test]
    fn the_org_keeps_an_enabled_person_who_manages_roles_and_users() {
        let check = |org: Value| call("lockout_check", json!({"org": org}));
        let both = json!(["roles.manage", "users.manage"]);
        assert_eq!(check(json!([person("a", true, false, both.clone())]))["allowed"], json!(true));
        assert_eq!(check(json!([{"id": "root", "org_admin": true}]))["allowed"], json!(true));
        assert_eq!(check(json!([]))["reason"], json!("last_org_admin"));
        assert_eq!(check(json!([person("a", false, false, both.clone())]))["reason"], json!("last_org_admin"));
        assert_eq!(check(json!([person("svc", true, true, both.clone())]))["reason"], json!("last_org_admin"));
        assert_eq!(check(json!([person("a", true, false, json!(["roles.manage"]))]))["reason"], json!("last_org_admin"));
        assert_eq!(check(json!([person("a", true, false, json!(["roles.manage"])), person("b", true, false, json!(["users.manage"]))]))["reason"],
            json!("last_org_admin"));
    }

    #[test]
    fn a_workspace_keeps_an_admin() {
        let out = call("lockout_check", json!({"org": [{"id": "root", "org_admin": true}],
            "workspaces": [{"id": "ws_1", "people": [person("a", true, false, json!(["workspaces.administer"]))]},
                           {"id": "ws_2", "people": [person("b", true, false, json!(["workspaces.view"]))]}]}));
        assert_eq!((out["reason"].clone(), out["workspace"].clone()), (json!("last_workspace_admin"), json!("ws_2")));
    }

    /// Q6 as a property: over every sequence of up to three single-step edits (disable, demote, archive) of a small
    /// world, whenever the check allows the new world it still has an admin; whenever it refuses there was none.
    #[test]
    fn no_allowed_sequence_leaves_the_org_without_an_admin() {
        // three people; each is `admin` (both caps) or `other`; each step removes one person's admin caps
        let steps = 3;
        for seq in 0..(3u32.pow(steps)) {
            let mut admin = [true, true, false];
            let mut s = seq;
            for _ in 0..steps {
                let who = (s % 3) as usize;
                s /= 3;
                let mut after = admin;
                after[who] = false;
                let org: Vec<Value> = (0..3)
                    .map(|i| person(&format!("p{i}"), true, false, if after[i] { json!(["roles.manage", "users.manage"]) } else { json!([]) }))
                    .collect();
                let out = call("lockout_check", json!({"org": org}));
                if out["allowed"] == json!(true) {
                    admin = after; // the write goes ahead
                    assert!(admin.iter().any(|a| *a), "an allowed edit left no admin");
                }
            }
            assert!(admin.iter().any(|a| *a), "sequence {seq} ended with no admin");
        }
    }

    // ---- impact

    #[test]
    fn impact_counts_gained_lost_and_moved_landing() {
        let out = call("role_impact", json!({
            "before": {"capabilities": ["cost.view_totals", "runs.view_rows"], "profile": {"landing": "cost"}},
            "after": {"capabilities": ["runs.view_rows", "incidents.view"], "profile": {"landing": "runs"}},
            "holders": [
                {"id": "u1", "primary": true}, {"id": "u2"}, {"id": "u3", "other_capabilities": ["cost.view_totals"], "primary": true},
                {"id": "u4", "other_capabilities": ["cost.view_totals", "incidents.view"]}],
            "include_ids": true,
        }));
        assert_eq!(out["users_affected"], json!(3));
        assert_eq!(out["lost"], json!({"cost.view_totals": 2}));
        assert_eq!(out["gained"], json!({"incidents.view": 3}));
        assert_eq!(out["landing_changed"], json!(2));
        assert_eq!(out["user_ids"], json!(["u1", "u2", "u3"]));
        assert_eq!(out["lockout"]["allowed"], json!(true));
        let quiet = call("role_impact", json!({"before": {"capabilities": ["runs.view_rows"]}, "after": {"capabilities": ["runs.view_rows"]},
            "holders": [{"id": "u1"}]}));
        assert_eq!((quiet["users_affected"].clone(), quiet.get("user_ids").cloned()), (json!(0), None), "ids only when asked for");
    }

    #[test]
    fn impact_carries_the_lockout_verdict() {
        let out = call("role_impact", json!({"before": {"capabilities": ["roles.manage", "users.manage"]}, "after": {"capabilities": []},
            "holders": [{"id": "u1"}], "world_after": {"org": [{"id": "u1", "capabilities": []}]}}));
        assert_eq!(out["lockout"]["reason"], json!("last_org_admin"));
    }

    #[test]
    fn expand_and_diff_describe_a_version_change() {
        let e = call("role_expand", json!({"capabilities": ["audit.read", "overview.view"], "legacy_actions": ["token", "read"]}));
        assert_eq!(e["actions"], json!(["read", "token", "audit", "audit.read"]));
        assert_eq!(call("role_expand", json!({"capabilities": ["nope"]}))["reason"], json!("unknown_capability"));
        let d = call("role_diff", json!({
            "before": {"capabilities": ["overview.view"], "profile": {"landing": "overview", "nav": {"pinned": ["runs"]}}},
            "after": {"capabilities": ["overview.view", "audit.read"], "legacy_actions": ["token"],
                      "profile": {"landing": "audit", "nav": {"pinned": ["runs"], "hidden": ["cost"]}, "density": "full"}}}));
        assert_eq!(d["capabilities_added"], json!(["audit.read"]));
        assert_eq!(d["capabilities_removed"], json!([]));
        assert_eq!(d["actions_added"], json!(["token", "audit", "audit.read"]));
        assert_eq!(d["profile_changed"], json!(["landing", "density", "nav.hidden"]));
        assert_eq!(d["landing"], json!({"before": "overview", "after": "audit"}));
    }

    #[test]
    fn bad_input_is_an_error_not_a_panic() {
        for op in ["role_save_check", "role_reverse_map", "lockout_check", "role_impact", "role_expand", "role_diff"] {
            assert_eq!(call(op, json!({"nonsense": 1}))["error"], json!("invalid_request"), "{op}");
        }
    }
}
