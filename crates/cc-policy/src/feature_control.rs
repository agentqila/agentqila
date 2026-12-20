//! Admin switches over the Feature Map (plan 2026-11-22 ecosystem-and-feature-control, section 3.2, track E3).
//!
//! The Rust core DECIDES; Python stores and calls. Three pure, clock-free answers, all JSON in and out:
//!
//! * [`plan_json`] (`feature_plan`): what a switch would do before it is confirmed. The dependency cascade (turning X on
//!   turns its prerequisites on; turning X off stops the rows that need it), what blocks it (a row that is not
//!   switchable, a setting an environment variable locks, a level that cannot widen what a higher level narrowed, a
//!   prerequisite that cannot be turned on here), whether it is risky, and the exact writes that would make it so.
//! * [`controls_json`]: per row, how it is switched here (the schema the Admin page renders): kind, the scopes, whether an
//!   environment variable locks it, whether it has a kill switch.
//! * [`approval_json`]: the separation-of-duties decision for a risky switch (`risky_needs_second_approver`).
//!
//! Scopes are four and only narrow: `instance` (the install), `org`, `department`, `workspace`. The organization owns every switchable
//! feature; a department or workspace may only NARROW it, and only where the organization allowed that for the feature (`override_at`:
//! none, department, workspace). An install-locked feature (`set_at: install`) is switched at the install only. A feature a higher level
//! switched off cannot be switched on lower down. At the instance level a row backed by a registry flag writes THROUGH the registry
//! (so environment locks, ceilings and Live/Restart labels keep working); other rows keep a narrowing record
//! (`cc_feature_state`). Safety controls and core pages are never switchable (`switchable: false` in the map).
//! Disabling never needs approval (an emergency can only turn things OFF); enabling a risky row does (the Python layer
//! asks [`approval_json`]).

use crate::features::{self as fm, FeatureRow, OnWhen, StateInput};
use cc_safety::instance_settings as iset;
use cc_safety::instance_settings::Kind;
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// Where a switch applies. Only ever narrows downwards: instance, then org, then workspace.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Scope {
    /// The whole install.
    Instance,
    /// One organization of a shared install.
    Org,
    /// One department of an organization.
    Department,
    /// One workspace.
    Workspace,
}

impl Scope {
    /// Parses `instance`, `org` or `workspace`.
    pub fn parse(s: &str) -> Option<Scope> {
        match s.trim() { "instance" => Some(Scope::Instance), "org" => Some(Scope::Org), "department" => Some(Scope::Department), "workspace" => Some(Scope::Workspace), _ => None }
    }
    /// The level word the state input uses (`install`, `org`, `workspace`).
    pub fn level(self) -> &'static str {
        match self { Scope::Instance => "install", Scope::Org => "org", Scope::Department => "department", Scope::Workspace => "workspace" }
    }
    /// The `scope_kind` the store keeps (`system`, `org`, `workspace`).
    pub fn store_kind(self) -> &'static str {
        match self { Scope::Instance => "system", Scope::Org => "org", Scope::Department => "department", Scope::Workspace => "workspace" }
    }
    fn rank(self) -> u8 { match self { Scope::Instance => 0, Scope::Org => 1, Scope::Department => 2, Scope::Workspace => 3 } }
}

fn level_rank(level: &str) -> u8 { match level { "install" | "system" => 0, "org" => 1, "department" => 2, _ => 3 } }

/// How a row is switched on this page.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum SwitchKind {
    /// A core page or a control: never switched.
    Fixed,
    /// Backed by a registry flag: the instance switch writes through the registry.
    Registry,
    /// On by default with no setting: the instance switch is a narrowing record.
    Narrow,
    /// A value setting (a number, a list) that its own page edits: not an on/off switch.
    Value,
    /// Another page owns the switch (capture, gateways, connectors, telemetry).
    Linked,
}

/// The kind of switch a row is.
pub fn switch_kind(r: &FeatureRow) -> SwitchKind {
    if !r.switchable { SwitchKind::Fixed }
    else if r.flag.is_some() { SwitchKind::Registry }
    else if !r.settings.is_empty() { SwitchKind::Value }
    else if r.default_on { SwitchKind::Narrow }
    else { SwitchKind::Linked }
}

fn is_switch(k: SwitchKind) -> bool { matches!(k, SwitchKind::Registry | SwitchKind::Narrow) }

/// What a flag row's setting is set to for it to read ON (the most conservative value that does).
fn on_value(r: &FeatureRow) -> Option<String> {
    let (name, how) = r.flag?;
    let first_other = |w: &str| match iset::find(name).map(|d| d.kind) {
        Some(Kind::Choice(opts)) => opts.iter().find(|o| **o != w).map(|s| s.to_string()),
        _ => None,
    };
    match how {
        OnWhen::Flag => Some("on".into()),
        OnWhen::Equals(w) => Some(w.to_string()),
        OnWhen::NotEquals(w) => first_other(w),
    }
}

/// What a flag row's setting is set to for it to read OFF.
fn off_value(r: &FeatureRow) -> Option<String> {
    let (name, how) = r.flag?;
    let first_other = |w: &str| match iset::find(name).map(|d| d.kind) {
        Some(Kind::Choice(opts)) => opts.iter().find(|o| **o != w).map(|s| s.to_string()),
        _ => None,
    };
    match how {
        OnWhen::Flag => Some("off".into()),
        OnWhen::Equals(w) => first_other(w),
        OnWhen::NotEquals(w) => Some(w.to_string()),
    }
}

/// A block: the switch cannot be made as asked.
#[derive(Debug, Clone, Serialize)]
pub struct Block {
    /// Machine code: `unknown_feature | not_switchable | managed_elsewhere | shared_only | scope_unavailable | env_locked |
    /// env_ceiling | locked_by_install | override_not_allowed | not_narrowing | needs:<id> | kill_is_instance`.
    pub code: String,
    /// The row it concerns.
    pub id: String,
    /// Plain words.
    pub message: String,
}

/// What else moves with the switch.
#[derive(Debug, Clone, Serialize)]
pub struct Cascade {
    /// The row.
    pub id: String,
    /// Its name.
    pub name: String,
    /// `enable` (a prerequisite that is turned on with it) or `stops` (a dependent that will stop working).
    pub action: &'static str,
    /// Plain words.
    pub reason: String,
}

fn name_of(id: &str) -> String { fm::find(id).map(|r| r.name.to_string()).unwrap_or_else(|| id.to_string()) }

struct Ctx<'a> {
    input: &'a StateInput,
    env: &'a BTreeMap<String, String>,
    scope: Scope,
    levels: crate::capabilities::Levels,
    blocks: Vec<Block>,
    cascades: Vec<Cascade>,
    writes: Vec<Value>,
    enabling: Vec<&'static str>,
}

impl Ctx<'_> {
    fn block(&mut self, code: &str, id: &str, message: String) {
        self.blocks.push(Block { code: code.to_string(), id: id.to_string(), message });
    }
    fn state(&self, r: &FeatureRow) -> fm::FeatureState { fm::state_of(r, self.input, &self.levels, 0) }
    fn killed(&self, r: &FeatureRow) -> bool { self.state(r).reason == "killed" }

    fn write_setting(&mut self, owner: &FeatureRow, name: &str, value: &str) -> bool {
        let current = fm::setting_value(self.input, name);
        if current.trim() == value {
            return true;
        }
        match iset::validate_with_env(name, value, self.env.get(name).map(String::as_str)) {
            Ok(v) => { self.writes.push(json!({"kind": "setting", "feature_id": owner.id, "name": name, "value": v})); true }
            Err(e) if e == "locked" => {
                self.block("env_locked", owner.id, format!("{name} is set by an environment variable, so it cannot be changed here; change it where the variable is set."));
                false
            }
            Err(_) => {
                self.block("env_ceiling", owner.id, format!("The environment variable {name} sets a ceiling that does not allow this value."));
                false
            }
        }
    }

    fn write_scope(&mut self, r: &FeatureRow, enabled: bool) {
        self.writes.push(json!({"kind": "scope", "feature_id": r.id, "scope_kind": self.scope.store_kind(), "enabled": enabled}));
    }

    /// Turns row `r` on at the plan's scope, prerequisites first.
    fn enable(&mut self, r: &'static FeatureRow, seen: &mut BTreeSet<&'static str>) {
        if !seen.insert(r.id) {
            return;
        }
        let kind = switch_kind(r);
        let st = self.state(r);
        if st.enabled && !self.killed(r) {
            return;
        }
        // prerequisites first
        for d in r.requires {
            if let Some(dep) = fm::find(d) {
                let ds = self.state(dep);
                if ds.enabled {
                    continue;
                }
                if !ds.available {
                    self.block(&format!("needs:{d}"), r.id, format!("{} needs {}, which is not available on this install ({}).", r.name, dep.name, ds.reason));
                    continue;
                }
                if !is_switch(switch_kind(dep)) {
                    self.block(&format!("needs:{d}"), r.id, format!("{} needs {}, which is not turned on here; turn it on on its own page first.", r.name, dep.name));
                    continue;
                }
                let before = self.blocks.len();
                self.enable(dep, seen);
                if self.blocks.len() == before {
                    self.cascades.push(Cascade { id: dep.id.to_string(), name: dep.name.to_string(), action: "enable",
                        reason: format!("{} needs {}.", r.name, dep.name) });
                }
            }
        }
        if !is_switch(kind) {
            let why = if kind == SwitchKind::Fixed { "not_switchable" } else { "managed_elsewhere" };
            self.block(why, r.id, format!("{} cannot be switched here.", r.name));
            return;
        }
        match self.scope {
            Scope::Instance => match kind {
                SwitchKind::Registry => {
                    let (flag, _) = r.flag.expect("registry row has a flag");
                    // un-kill first, then the flag
                    if self.killed(r) {
                        if let Some(k) = r.kill_switch.filter(|k| *k != flag) {
                            self.write_setting(r, k, "off");
                        }
                    }
                    if let Some(v) = on_value(r) {
                        self.write_setting(r, flag, &v);
                    }
                }
                _ => self.write_scope(r, true),
            },
            _ => {
                let here = self.input.scope_off.get(r.id).map(|l| level_rank(l));
                match here {
                    Some(rk) if rk < self.scope.rank() => self.block("not_narrowing", r.id,
                        format!("{} is switched off at a higher level; turn it on there first (a lower level can only narrow).", r.name)),
                    Some(_) => self.write_scope(r, true),
                    None => {
                        if !st.enabled {
                            self.block("not_narrowing", r.id, format!("{} is off for a reason above this level ({}); a lower level can only narrow, so it cannot be turned on here.", r.name, st.reason));
                        }
                    }
                }
            }
        }
        self.enabling.push(r.id);
    }

    /// Turns row `r` off at the plan's scope (kill: the install level, through the row's kill switch when it has one).
    fn disable(&mut self, r: &'static FeatureRow, kill: bool) {
        match self.scope {
            Scope::Instance => match switch_kind(r) {
                SwitchKind::Registry => {
                    let (flag, _) = r.flag.expect("registry row has a flag");
                    match r.kill_switch.filter(|k| kill && *k != flag) {
                        Some(k) => { self.write_setting(r, k, "on"); }
                        None => { if let Some(v) = off_value(r) { self.write_setting(r, flag, &v); } }
                    }
                }
                _ => self.write_narrowing(r),
            },
            _ => self.write_narrowing(r),
        }
    }

    /// A narrowing record, unless this level or a higher one already switched the row off.
    fn write_narrowing(&mut self, r: &FeatureRow) {
        if !self.input.scope_off.get(r.id).is_some_and(|l| level_rank(l) <= self.scope.rank()) {
            self.write_scope(r, false);
        }
    }
}

/// The plan for switching `id` to `desired_on` at `scope`.
fn plan(id: &str, desired_on: bool, scope: Scope, kill: bool, input: &StateInput, env: &BTreeMap<String, String>, levels: crate::capabilities::Levels) -> Value {
    let mut cx = Ctx { input, env, scope, levels, blocks: vec![], cascades: vec![], writes: vec![], enabling: vec![] };
    let Some(row) = fm::find(id) else {
        return json!({"ok": false, "id": id, "blocks": [{"code": "unknown_feature", "id": id, "message": "There is no such feature."}],
                      "cascades": [], "writes": [], "risky": false, "needs_approval": false});
    };
    let kind = switch_kind(row);
    let st = cx.state(row);
    let mut noop = false;
    if kill && (!desired_on) && scope != Scope::Instance {
        cx.block("kill_is_instance", row.id, "A kill switch acts on the whole install.".to_string());
    }
    if kind == SwitchKind::Fixed {
        cx.block("not_switchable", row.id, format!("{} is a core part or a safety control and is always on.", row.name));
    } else if !is_switch(kind) {
        cx.block("managed_elsewhere", row.id, format!("{} is switched on its own page, not here.", row.name));
    } else if row.shared_only && !input.shared {
        cx.block("shared_only", row.id, format!("{} exists only on a shared (hosted) install.", row.name));
    } else if scope != Scope::Instance && !input.shared {
        cx.block("scope_unavailable", row.id, "A local install has one scope; only the instance switch applies.".to_string());
    } else if scope != Scope::Instance && row.set_at == "install" {
        cx.block("locked_by_install", row.id, format!("{} is set at the install level: it cannot be switched below the install.", row.name));
    } else if matches!(scope, Scope::Department | Scope::Workspace)
        && !override_allows(row, scope.store_kind(), input.override_at.get(row.id).map(String::as_str).unwrap_or("none")) {
        cx.block("override_not_allowed", row.id, format!("{} is set by the organization; overriding it for a {} is not allowed.", row.name, scope.noun()));
    }
    let mut stops: Vec<Cascade> = Vec::new();
    if cx.blocks.is_empty() {
        if desired_on {
            let mut seen = BTreeSet::new();
            cx.enable(row, &mut seen);
            if cx.writes.is_empty() && cx.blocks.is_empty() {
                noop = true;
            }
        } else {
            cx.disable(row, kill);
            if cx.writes.is_empty() && cx.blocks.is_empty() {
                noop = true;
            }
            // dependents (transitive) that are on now stop
            let mut queue = vec![row.id];
            let mut seen: BTreeSet<&str> = BTreeSet::new();
            while let Some(cur) = queue.pop() {
                for d in fm::rows().iter().filter(|o| o.requires.contains(&cur)) {
                    if seen.insert(d.id) {
                        if cx.state(d).enabled {
                            stops.push(Cascade { id: d.id.to_string(), name: d.name.to_string(), action: "stops",
                                reason: format!("{} needs {}.", d.name, name_of(cur)) });
                        }
                        queue.push(d.id);
                    }
                }
            }
        }
    }
    let mut cascades = std::mem::take(&mut cx.cascades);
    cascades.extend(stops);
    let enabling: Vec<&str> = cx.enabling.clone();
    let risky_ids: Vec<&str> = enabling.iter().copied().filter(|i| fm::find(i).is_some_and(|r| r.risky)).collect();
    let consequences: Vec<Value> = risky_ids.iter().filter_map(|i| fm::find(i)).map(|r| {
        let c = cc_safety::features::catalog().iter().find(|c| c.id == r.id);
        json!({"id": r.id, "name": r.name, "on": c.map(|c| c.on).unwrap_or(""), "cost": c.map(|c| c.cost).unwrap_or("")})
    }).collect();
    let catalog = cc_safety::features::catalog().iter().find(|c| c.id == row.id);
    let ok = cx.blocks.is_empty();
    let needs_approval = ok && desired_on && !risky_ids.is_empty();
    json!({
        "ok": ok, "id": row.id, "name": row.name, "desired": if desired_on { "on" } else { "off" }, "scope": scope.as_str_pub(),
        "kill": kill && !desired_on, "noop": ok && noop, "kind": kind, "blocks": cx.blocks, "cascades": cascades,
        "writes": if ok { cx.writes } else { vec![] },
        "risky": !risky_ids.is_empty(), "risky_ids": risky_ids, "consequences": consequences, "needs_approval": needs_approval,
        "effect": json!({"on": catalog.map(|c| c.on), "off": catalog.map(|c| c.off), "cost": catalog.map(|c| c.cost)}),
        "state": st,
    })
}

/// Whether the organization lets `row` be narrowed at `kind` (a `scope_kind` word) given its `override_at`: the install level always,
/// the organization level for any row not locked to the install, a department or workspace only as far down as `override_at` says.
fn override_allows(row: &FeatureRow, kind: &str, override_at: &str) -> bool {
    let free = row.set_at != "install";
    match kind {
        "system" | "install" => true,
        "org" => free,
        "department" => free && fm::override_rank(override_at) >= 1,
        "workspace" => free && fm::override_rank(override_at) >= 2,
        _ => false,
    }
}

impl Scope {
    fn noun(self) -> &'static str { match self { Scope::Instance => "install", Scope::Org => "organization", Scope::Department => "department", Scope::Workspace => "workspace" } }
    /// The scope word as the API uses it.
    pub fn as_str_pub(self) -> &'static str {
        match self { Scope::Instance => "instance", Scope::Org => "org", Scope::Department => "department", Scope::Workspace => "workspace" }
    }
}

fn env_of(v: &Value) -> BTreeMap<String, String> {
    v.get("env").and_then(Value::as_object).map(|m| m.iter().filter_map(|(k, x)| x.as_str().map(|s| (k.clone(), s.to_string()))).collect()).unwrap_or_default()
}

fn levels_of(v: &Value) -> Result<crate::capabilities::Levels, ()> {
    match v.get("levels") {
        Some(l) if !l.is_null() => crate::capabilities::levels_from_json(l).map_err(|_| ()),
        _ => Ok(crate::capabilities::active_levels()),
    }
}

/// `feature_plan`: input `{id, desired: "on"|"off", scope: "instance"|"org"|"workspace", kill?, state: {StateInput JSON}, env: {NAME: value}}`.
/// Output `{ok, id, name, desired, scope, kill, noop, kind, blocks[], cascades[], writes[], risky, risky_ids[], consequences[],
/// needs_approval, effect, state}`. A write is `{kind: "setting", name, value}` (through the registry) or `{kind: "scope",
/// feature_id, scope_kind, enabled}` (a narrowing record).
pub fn plan_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let bad = |m: &str| json!({"ok": false, "error": m, "blocks": [], "cascades": [], "writes": []}).to_string();
    let Some(id) = v.get("id").and_then(Value::as_str) else { return bad("id_required") };
    let desired_on = match v.get("desired").and_then(Value::as_str) { Some("on") => true, Some("off") => false, _ => return bad("desired_must_be_on_or_off") };
    let scope = match v.get("scope").and_then(Value::as_str) { None => Scope::Instance, Some(s) => match Scope::parse(s) { Some(s) => s, None => return bad("bad_scope") } };
    let kill = v.get("kill").and_then(Value::as_bool).unwrap_or(false);
    let state_v = v.get("state").cloned().unwrap_or(Value::Null);
    let input = fm::input_from(&state_v);
    let Ok(levels) = levels_of(&state_v) else { return bad("bad_levels") };
    plan(id, desired_on, scope, kill, &input, &env_of(&v), levels).to_string()
}

/// The plain-words "why disabled" for a `feature_state` reason (empty for none).
pub fn why_words(reason: &str) -> String {
    match reason {
        "" => String::new(),
        "not_in_edition" => "Not part of this edition.".to_string(),
        "shared_only" => "Exists only on a shared (hosted) install.".to_string(),
        "disabled_by_install" => "An administrator switched it off for this whole install.".to_string(),
        "disabled_by_scope" => "Switched off for this organization or workspace.".to_string(),
        "excluded_by_policy" => "Excluded by the install's capability policy.".to_string(),
        "killed" => "Stopped by its kill switch.".to_string(),
        "flag_off" => "Turned off: it is off until an administrator switches it on.".to_string(),
        r if r.starts_with("needs:") => format!("Needs {}, which is off.", name_of(&r["needs:".len()..])),
        r if r.starts_with("role_lacks:") => "Your role does not include this permission.".to_string(),
        other => format!("Not available ({other})."),
    }
}

/// The rank of a narrowing level word (`install`/`system` 0, `org` 1, `workspace` 2); the lower rank wins.
fn narrow_rank(level: &str) -> Option<(u8, &'static str)> {
    match level { "install" | "system" => Some((0, "install")), "org" => Some((1, "org")), "department" => Some((2, "department")), "workspace" => Some((3, "workspace")), _ => None }
}

/// `narrowing_resolve`: input `{"rows": [{"feature_id", "scope_kind", "scope_id"?, "state"}], "override_at": {feature_id: none|department|workspace}}`
/// (the rows of `cc_feature_state` that apply to the caller's install, org, department and workspace, and what the organization allows).
/// Output `{"scope_off": {feature_id: level}, "ignored": [{feature_id, scope_kind, scope_id}]}`: only `active` rows count (a `lifted`,
/// `pending`, `rejected` row narrows nothing), an unknown feature or scope kind is ignored, a row below the install is ignored when the
/// organization does not allow overriding at its level (or the feature is locked to the install) and is reported in `ignored` so the
/// admin can clear it, and the HIGHEST level that switched a feature off wins. The caller never decides precedence.
pub fn narrowing_resolve_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let over = |id: &str| v.get("override_at").and_then(|o| o.get(id)).and_then(Value::as_str).unwrap_or("none").to_string();
    let mut out: BTreeMap<String, (u8, &'static str)> = BTreeMap::new();
    let mut ignored: Vec<Value> = Vec::new();
    for r in v.get("rows").and_then(Value::as_array).map(|a| a.as_slice()).unwrap_or(&[]) {
        let (Some(id), Some(kind)) = (r.get("feature_id").and_then(Value::as_str), r.get("scope_kind").and_then(Value::as_str)) else { continue };
        let Some(row) = fm::find(id) else { continue };
        if r.get("state").and_then(Value::as_str).unwrap_or("active") != "active" {
            continue;
        }
        let Some(lv) = narrow_rank(kind) else { continue };
        if !override_allows(row, kind, &over(id)) {
            ignored.push(json!({"feature_id": id, "scope_kind": kind, "scope_id": r.get("scope_id").cloned().unwrap_or(Value::Null)}));
            continue;
        }
        let e = out.entry(id.to_string()).or_insert(lv);
        if lv.0 < e.0 { *e = lv; }
    }
    json!({"scope_off": out.into_iter().map(|(k, (_, l))| (k, l)).collect::<BTreeMap<_, _>>(), "ignored": ignored}).to_string()
}

/// `feature_overrides`: input `{"rows": [<cc_feature_state row: feature_id, scope_kind, scope_id, state, + any display fields>], "override_at": {...}}`.
/// Output `{"features": {feature_id: {"active": [row + level], "stale": [row + level]}}, "stale_total": n}`: the department and workspace
/// overrides in force and those that no longer apply (the organization narrowed `override_at`, or the feature became install-locked).
/// Stale rows are kept, not deleted: widening again restores them, and only an admin's explicit clear removes them.
pub fn overrides_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let mut feats: BTreeMap<String, (Vec<Value>, Vec<Value>)> = BTreeMap::new();
    let mut stale_total = 0;
    for r in v.get("rows").and_then(Value::as_array).map(|a| a.as_slice()).unwrap_or(&[]) {
        let (Some(id), Some(kind)) = (r.get("feature_id").and_then(Value::as_str), r.get("scope_kind").and_then(Value::as_str)) else { continue };
        let Some(row) = fm::find(id) else { continue };
        if r.get("state").and_then(Value::as_str).unwrap_or("active") != "active" || !matches!(kind, "org" | "department" | "workspace") {
            continue;
        }
        let over = v.get("override_at").and_then(|o| o.get(id)).and_then(Value::as_str).unwrap_or("none");
        let mut item = r.clone();
        if let Value::Object(m) = &mut item { m.insert("level".into(), json!(kind)); }
        let e = feats.entry(id.to_string()).or_default();
        if kind == "org" && override_allows(row, kind, over) { continue; }  // the organization's own switch is not an override
        if override_allows(row, kind, over) { e.0.push(item) } else { e.1.push(item); stale_total += 1 }
    }
    json!({"features": feats.into_iter().map(|(k, (a, st))| (k, json!({"active": a, "stale": st}))).collect::<BTreeMap<_, _>>(), "stale_total": stale_total}).to_string()
}

/// `feature_override_plan`: what changing how far down an organization lets `id` be overridden would do. Input `{id, override_at,
/// state: {shared, override_at: {id: current}}}`. Output `{ok, id, name, from, to, noop, blocks[], risky, needs_approval, writes[]}` where a
/// write is `{"kind": "override", "feature_id", "override_at"}`. A risky feature needs a second approver for this change too.
pub fn override_plan_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let id = v.get("id").and_then(Value::as_str).unwrap_or("");
    let to = v.get("override_at").and_then(Value::as_str).unwrap_or("");
    let input = fm::input_from(&v.get("state").cloned().unwrap_or(Value::Null));
    let Some(row) = fm::find(id) else {
        return json!({"ok": false, "id": id, "blocks": [{"code": "unknown_feature", "id": id, "message": "There is no such feature."}], "writes": [], "risky": false, "needs_approval": false}).to_string();
    };
    let from = input.override_at.get(id).map(String::as_str).unwrap_or("none");
    let mut blocks: Vec<Block> = Vec::new();
    let mut block = |code: &str, message: String| blocks.push(Block { code: code.to_string(), id: id.to_string(), message });
    if !fm::OVERRIDE_OPTIONS.iter().any(|(o, _)| *o == to) {
        block("bad_override", format!("`{to}` is not one of: none, department, workspace."));
    } else if row.set_at == "install" {
        block("locked_by_install", format!("{} is set at the install level: it cannot be overridden below the install.", row.name));
    } else if !is_switch(switch_kind(row)) {
        block(if switch_kind(row) == SwitchKind::Fixed { "not_switchable" } else { "managed_elsewhere" }, format!("{} cannot be switched here, so it has nothing to override.", row.name));
    } else if !input.shared {
        block("scope_unavailable", "A local install has one scope; there is nothing to override.".to_string());
    }
    let ok = blocks.is_empty();
    let noop = ok && from == to;
    json!({"ok": ok, "id": id, "name": row.name, "from": from, "to": to, "noop": noop, "blocks": blocks, "risky": row.risky,
           "needs_approval": ok && !noop && row.risky,
           "writes": if ok && !noop { vec![json!({"kind": "override", "feature_id": id, "override_at": to})] } else { vec![] },
           "suggested": row.suggested_override}).to_string()
}

/// The row that owns an API path (longest route prefix, on a path boundary).
fn route_owner(path: &str) -> Option<&'static FeatureRow> {
    let p = path.split('?').next().unwrap_or(path);
    fm::rows().iter()
        .filter_map(|r| r.routes.iter().filter(|pre| p == **pre || p.strip_prefix(**pre).is_some_and(|rest| rest.starts_with('/'))).map(|pre| (pre.len(), r)).max_by_key(|(n, _)| *n))
        .max_by_key(|(n, _)| *n).map(|(_, r)| r)
}

/// `feature_scope_gate`: should a request to `path` be refused because an admin narrowed its feature? Input `{path, scope_off,
/// ...StateInput}` where `scope_off` is the caller's narrowings in force (install, their org, their workspace). Output
/// `{owned, switchable, refuse, ...}`; when `refuse` is true: `status` 403, `code` `feature_disabled_for_scope`, `feature_id`,
/// `name`, `level` (`install | org | workspace`), `reason` (`disabled_by_install | disabled_by_scope | needs:<id>`), `via` (the
/// narrowed row when it is a prerequisite), `why` (plain words), `see` (where to read the state).
/// Never refuses a path no row owns, a core or safety row (`switchable: false`, which includes `/api/features` itself), or a row
/// with no narrowing record: install-level registry switches stay with the settings they have always used.
pub fn scope_gate_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let path = v.get("path").and_then(Value::as_str).unwrap_or("");
    let Some(row) = route_owner(path) else { return json!({"owned": false, "refuse": false}).to_string() };
    if !row.switchable {
        return json!({"owned": true, "switchable": false, "feature_id": row.id, "refuse": false}).to_string();
    }
    let input = fm::input_from(&v);
    // the row itself, else the first transitive prerequisite that is narrowed
    let mut hit: Option<(&str, &String)> = input.scope_off.get(row.id).map(|l| (row.id, l));
    if hit.is_none() {
        let mut stack: Vec<&str> = row.requires.to_vec();
        let mut seen: BTreeSet<&str> = BTreeSet::new();
        while let Some(c) = stack.pop() {
            if !seen.insert(c) { continue; }
            if let Some(l) = input.scope_off.get(c) { hit = Some((c, l)); break; }
            if let Some(d) = fm::find(c) { stack.extend(d.requires.iter().copied()); }
        }
    }
    let Some((via, level)) = hit else {
        return json!({"owned": true, "switchable": true, "feature_id": row.id, "refuse": false}).to_string();
    };
    let lv = narrow_rank(level).map(|(_, l)| l).unwrap_or("install");
    let place = match lv { "workspace" => "this workspace", "department" => "this department", "org" => "this organization", _ => "this install" };
    let reason = if via != row.id { format!("needs:{via}") } else if lv == "install" { "disabled_by_install".to_string() } else { "disabled_by_scope".to_string() };
    let why = if via == row.id { format!("{} is switched off for {place} by an administrator.", row.name) }
              else { format!("{} needs {}, which an administrator switched off for {place}.", row.name, name_of(via)) };
    json!({"owned": true, "switchable": true, "refuse": true, "status": 403, "code": "feature_disabled_for_scope", "feature_id": row.id,
           "name": row.name, "level": lv, "reason": reason, "via": via, "why": why, "see": "GET /api/features/state"}).to_string()
}

/// The first narrowed row (the row itself, else a transitive prerequisite) and its level.
fn narrowed_by<'a>(row: &'static FeatureRow, off: &'a BTreeMap<String, String>) -> Option<(&'static str, &'a String)> {
    if let Some(l) = off.get(row.id) { return Some((row.id, l)); }
    let mut stack: Vec<&'static str> = row.requires.to_vec();
    let mut seen: BTreeSet<&str> = BTreeSet::new();
    while let Some(c) = stack.pop() {
        if !seen.insert(c) { continue; }
        let d = fm::find(c)?;
        if let Some(l) = off.get(d.id) { return Some((d.id, l)); }
        stack.extend(d.requires.iter().copied());
    }
    None
}

/// `detector_pass`: which workspaces the incident detector's tick runs for. Input `{"feature_id"?: "incident_detector",
/// "workspaces": [{"id", "scope_off": {feature_id: level}}]}` (each active workspace with the narrowings Python resolved for it by
/// `narrowing_resolve`: install, its org, its department, itself). Output `{"run": [id], "skipped": [{id, level, reason, via}]}`:
/// a workspace where the feature (or a prerequisite) is switched off is skipped; ids are de-duplicated in input order; an empty
/// list means a local install with only the implicit Default workspace, so `ws_default` runs. An unknown feature id runs everything.
pub fn detector_pass_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let fid = v.get("feature_id").and_then(Value::as_str).unwrap_or("incident_detector");
    let row = fm::find(fid);
    let mut run: Vec<String> = Vec::new();
    let mut skipped: Vec<Value> = Vec::new();
    let mut seen: BTreeSet<String> = BTreeSet::new();
    for w in v.get("workspaces").and_then(Value::as_array).map(|a| a.as_slice()).unwrap_or(&[]) {
        let Some(id) = w.get("id").and_then(Value::as_str).filter(|s| !s.is_empty()) else { continue };
        if !seen.insert(id.to_string()) { continue; }
        let off: BTreeMap<String, String> = w.get("scope_off").and_then(Value::as_object)
            .map(|m| m.iter().filter_map(|(k, x)| x.as_str().map(|s| (k.clone(), s.to_string()))).collect()).unwrap_or_default();
        match row.and_then(|r| narrowed_by(r, &off)) {
            Some((via, level)) => {
                let lv = narrow_rank(level).map(|(_, l)| l).unwrap_or("install");
                skipped.push(json!({"id": id, "level": lv, "via": via,
                                    "reason": if via == fid { "feature_off" } else { "prerequisite_off" }}));
            }
            None => run.push(id.to_string()),
        }
    }
    if seen.is_empty() { run.push("ws_default".to_string()); }
    json!({"run": run, "skipped": skipped}).to_string()
}

/// `feature_scope_hidden`: for the caller's narrowings (`{scope_off}`), the rows an admin switched off and the dashboard nav keys
/// that go with them: `{"features": [{id, level, why, nav[]}], "nav_hidden": [key]}`. A nav key is hidden only when EVERY
/// row that owns it is narrowed; core rows are never listed (they are not switchable). The UI hides these (and fails open when
/// it cannot read this).
pub fn scope_hidden_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let input = fm::input_from(&v);
    let mut feats = Vec::new();
    let mut narrowed: BTreeSet<&str> = BTreeSet::new();
    for r in fm::rows().iter().filter(|r| r.switchable) {
        if let Some((via, level)) = narrowed_by(r, &input.scope_off) {
            narrowed.insert(r.id);
            let lv = narrow_rank(level).map(|(_, l)| l).unwrap_or("install");
            let why = if via == r.id { format!("{} is switched off by an administrator.", r.name) } else { format!("{} needs {}, which an administrator switched off.", r.name, name_of(via)) };
            feats.push(json!({"id": r.id, "level": lv, "why": why, "nav": r.nav}));
        }
    }
    let mut keys: BTreeSet<&str> = BTreeSet::new();
    for r in fm::rows().iter().filter(|r| narrowed.contains(r.id)) { keys.extend(r.nav.iter().copied()); }
    let hidden: Vec<&str> = keys.into_iter().filter(|k| fm::rows().iter().filter(|r| r.nav.contains(k)).all(|r| narrowed.contains(r.id))).collect();
    json!({"features": feats, "nav_hidden": hidden}).to_string()
}

/// Per row, how it is switched here: `{"controls": [{id, kind, scopes[], why, state, locked, locked_by, kill, kill_setting, owner_link, narrowed_by}]}`
/// for the input `{state: {...}, env: {...}}`. `scopes` are the levels the admin may use on this install; `locked_by` names
/// the setting an environment variable fixes.
pub fn controls_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let state_v = v.get("state").cloned().unwrap_or(Value::Null);
    let input = fm::input_from(&state_v);
    let env = env_of(&v);
    let Ok(levels) = levels_of(&state_v) else { return json!({"controls": [], "error": "bad_levels"}).to_string() };
    let rows: Vec<Value> = fm::rows().iter().map(|r| {
        let kind = switch_kind(r);
        let usable = is_switch(kind) && (input.shared || !r.shared_only);
        let over = input.override_at.get(r.id).map(String::as_str).unwrap_or("none");
        let scopes: Vec<&str> = if !usable { vec![] } else if input.shared && r.set_at != "install" {
            ["instance", "org", "department", "workspace"].into_iter().filter(|k| override_allows(r, Scope::parse(k).map(Scope::store_kind).unwrap_or(""), over)).collect()
        } else { vec!["instance"] };
        let mut locked_by: Option<&str> = None;
        if let Some((flag, _)) = r.flag {
            let names: Vec<&str> = std::iter::once(flag).chain(r.kill_switch).collect();
            for n in names {
                let probe = iset::find(n).map(|d| match d.kind { Kind::Flag => "off", _ => d.default }).unwrap_or("off");
                if env.contains_key(n) && iset::validate_with_env(n, probe, env.get(n).map(String::as_str)).as_ref().err().is_some_and(|e| e == "locked") {
                    locked_by = Some(n);
                    break;
                }
            }
        }
        let owner_link = if kind == SwitchKind::Linked || kind == SwitchKind::Value {
            cc_safety::features::catalog().iter().find(|c| c.id == r.id).and_then(|c| c.link)
        } else { None };
        let st = fm::state_of(r, &input, &levels, 0);
        json!({"id": r.id, "kind": kind, "set_at": r.set_at, "override_at": if r.set_at == "install" { "none" } else { over }, "suggested_override": r.suggested_override, "scopes": scopes, "why": why_words(&st.reason), "state": st, "locked": locked_by.is_some(), "locked_by": locked_by,
               "kill": usable,
               "kill_setting": r.kill_switch, "owner_link": owner_link, "narrowed_by": input.scope_off.get(r.id)})
    }).collect();
    json!({"controls": rows}).to_string()
}

/// The separation-of-duties decision for a switch that needs approval. Input `{needs_approval, shared, requester, approver?,
/// solo_optin?, active_admins?}`. Output `{allowed, code, marker}`: `code` is `not_required` (no approval needed),
/// `confirmation` (a local single-user install: the confirmation dialog is the approval), `pending` (shared: waiting for
/// a second approver; `allowed` false, nothing changes yet), `approved` (an approver other than the requester), `self_approval`
/// (refused: the requester cannot approve their own request) or `solo_override` (the audited opt-in escape hatch for an install
/// with exactly one active admin; `marker` says so loudly and the audit row must carry it).
pub fn approval_json(input_json: &str) -> String {
    let v: Value = serde_json::from_str(input_json).unwrap_or(Value::Null);
    let b = |k: &str| v.get(k).and_then(Value::as_bool).unwrap_or(false);
    let s = |k: &str| v.get(k).and_then(Value::as_str).map(str::trim).filter(|x| !x.is_empty());
    let out = |allowed: bool, code: &str, marker: &str| json!({"allowed": allowed, "code": code, "marker": marker}).to_string();
    if !b("needs_approval") {
        return out(true, "not_required", "");
    }
    if !b("shared") {
        return out(true, "confirmation", "");
    }
    let Some(requester) = s("requester") else { return out(false, "requester_required", "") };
    match s("approver") {
        None => out(false, "pending", ""),
        Some(a) if a != requester => out(true, "approved", ""),
        Some(_) => {
            let admins = v.get("active_admins").and_then(Value::as_u64).unwrap_or(0);
            if b("solo_optin") && admins <= 1 {
                out(true, "solo_override", "SELF-APPROVED: the only administrator approved their own risky switch (CC_FEATURES_SOLO_APPROVAL is set).")
            } else {
                out(false, "self_approval", "")
            }
        }
    }
}

#[cfg(test)]
#[path = "feature_control_tests.rs"]
mod tests;
