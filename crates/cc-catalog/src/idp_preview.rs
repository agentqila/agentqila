//! IdP group mappings: dry-run preview and drift report (access plan, phase D). The host reads the stored facts (people,
//! their provider groups, their workspace rows, the mappings, the workspaces) and sends them; every decision is here.
//! JSON in, JSON out through [`handle`] (reached by `effective_access::handle` for the `idp_*` ops). Read-only: nothing
//! here writes, and nothing is decided from a name or an email.
//!
//! - `idp_preview`: `{people, workspaces, groups, ws_mappings, role_mappings, changes, limit?}`; `changes` is the edit
//!   under review (`ws_set`, `ws_remove`, `role_set`, `role_remove`). The answer lists, per person and node (the
//!   organization and each active workspace), the effective role **before** (the stored state) and **after** (the
//!   mappings with the edit applied, workspace rows the mappings own recomputed, hand-made rows untouched), both
//!   capped by the person's org role as `ws_roles::capped` does. `kind` is `gain` (no access to some), `lose` (some to
//!   none) or `change`. Rows cover the first `limit` affected people (default 200); the counts cover everyone.
//! - `idp_drift`: the same facts without `changes`: people whose stored role differs from what today's mappings give,
//!   provider-made people with no mapped role, mapped groups with no members, mappings that point at an archived or
//!   missing workspace. Each row says why and what to do.
//!
//! The org role rule mirrors `idp_store`: a hand-made account keeps its own role; an account the provider made (or a
//! person with no account) follows the group mappings when any of their groups is mapped. The workspace rule mirrors
//! `recompute_principal`: one membership per mapped workspace with the strongest role (lowest group id on a tie), only
//! rows added by `mapping:<group>` are replaced, a hand-made row is never touched.
use crate::principal::WsRole;
use crate::ws_roles::{cap_for, capped};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The prefix `added_by` carries on a membership a mapping made.
pub const MAPPING_PREFIX: &str = "mapping:";
/// People (preview) or rows (drift) listed when the request names no limit.
pub const DEFAULT_LIMIT: usize = 200;
/// The most a request may ask for.
pub const MAX_LIMIT: usize = 1000;

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct WsMap {
    group: String,
    workspace: String,
    ws_role: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct RoleMap {
    group: String,
    role: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct WsKey {
    group: String,
    workspace: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct GroupKey {
    group: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Changes {
    #[serde(default)]
    ws_set: Vec<WsMap>,
    #[serde(default)]
    ws_remove: Vec<WsKey>,
    #[serde(default)]
    role_set: Vec<RoleMap>,
    #[serde(default)]
    role_remove: Vec<GroupKey>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Ws {
    id: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    status: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Account {
    #[serde(default)]
    role: String,
    #[serde(default)]
    sso: bool,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Row {
    workspace: String,
    ws_role: String,
    #[serde(default)]
    added_by: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct GroupRow {
    workspace: String,
    ws_role: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Person {
    id: String,
    #[serde(default)]
    name: String,
    /// The principal's source: `local` or the provider's name.
    #[serde(default)]
    source: String,
    #[serde(default)]
    account: Option<Account>,
    /// Active provider groups the person belongs to.
    #[serde(default)]
    groups: Vec<String>,
    /// The person's own workspace rows.
    #[serde(default)]
    memberships: Vec<Row>,
    /// Rows of the workspaces the person's groups belong to.
    #[serde(default)]
    group_memberships: Vec<GroupRow>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    #[serde(default)]
    people: Vec<Person>,
    #[serde(default)]
    workspaces: Vec<Ws>,
    /// Every known active group id (a change naming another is refused).
    #[serde(default)]
    groups: Vec<String>,
    /// Members per mapped group (users only), for the empty-group finding.
    #[serde(default)]
    group_sizes: BTreeMap<String, u64>,
    #[serde(default)]
    ws_mappings: Vec<WsMap>,
    #[serde(default)]
    role_mappings: Vec<RoleMap>,
    #[serde(default)]
    changes: Changes,
    #[serde(default)]
    limit: Option<usize>,
}

fn bad(code: &str) -> Value {
    json!({"ok": false, "error": code})
}

fn org_rank(role: &str) -> u8 {
    match role {
        "admin" => 3,
        "operator" => 2,
        "" => 0,
        _ => 1,
    }
}

fn ws_rank(r: WsRole) -> u8 {
    match r {
        WsRole::Admin => 3,
        WsRole::Operator => 2,
        WsRole::Viewer => 1,
    }
}

fn valid_org_role(r: &str) -> bool {
    matches!(r, "admin" | "operator" | "viewer")
}

/// The mappings with `changes` applied (a set replaces the row of the same key).
fn apply(req: &Request) -> Result<(Vec<WsMap>, Vec<RoleMap>), &'static str> {
    let c = &req.changes;
    let groups: BTreeSet<&str> = req.groups.iter().map(String::as_str).collect();
    let active: BTreeSet<&str> = req.workspaces.iter().filter(|w| w.status != "archived").map(|w| w.id.as_str()).collect();
    for m in &c.ws_set {
        if WsRole::parse(&m.ws_role).is_none() {
            return Err("invalid_ws_role");
        }
        if !groups.contains(m.group.as_str()) {
            return Err("unknown_group");
        }
        if !active.contains(m.workspace.as_str()) {
            return Err("unknown_workspace");
        }
    }
    for m in &c.role_set {
        if !valid_org_role(&m.role) {
            return Err("invalid_role");
        }
        if !groups.contains(m.group.as_str()) {
            return Err("unknown_group");
        }
    }
    let mut ws: BTreeMap<(String, String), WsMap> =
        req.ws_mappings.iter().map(|m| ((m.group.clone(), m.workspace.clone()), m.clone())).collect();
    for k in &c.ws_remove {
        ws.remove(&(k.group.clone(), k.workspace.clone()));
    }
    for m in &c.ws_set {
        ws.insert((m.group.clone(), m.workspace.clone()), m.clone());
    }
    let mut roles: BTreeMap<String, RoleMap> = req.role_mappings.iter().map(|m| (m.group.clone(), m.clone())).collect();
    for k in &c.role_remove {
        roles.remove(&k.group);
    }
    for m in &c.role_set {
        roles.insert(m.group.clone(), m.clone());
    }
    Ok((ws.into_values().collect(), roles.into_values().collect()))
}

/// The dashboard role the person's groups give (`None` when none of them is mapped).
fn mapped_org_role(p: &Person, roles: &[RoleMap]) -> Option<&'static str> {
    let mine: BTreeSet<&str> = p.groups.iter().map(String::as_str).collect();
    roles
        .iter()
        .filter(|m| mine.contains(m.group.as_str()))
        .map(|m| match m.role.as_str() {
            "admin" => "admin",
            "operator" => "operator",
            _ => "viewer",
        })
        .max_by_key(|r| org_rank(r))
}

/// The person's org role under `roles`: `(role, managed by mappings)`.
fn org_role_of(p: &Person, roles: &[RoleMap]) -> (String, bool) {
    let mapped = mapped_org_role(p, roles);
    let followed = p.account.as_ref().map_or(true, |a| a.sso);
    match (followed, mapped) {
        (true, Some(r)) => (r.to_string(), true),
        _ => (p.account.as_ref().map(|a| a.role.clone()).unwrap_or_default(), false),
    }
}

/// The memberships the person's groups earn: workspace -> (role, group that gave it).
fn wanted(p: &Person, maps: &[WsMap], active: &BTreeSet<&str>) -> BTreeMap<String, (WsRole, String)> {
    let mine: BTreeSet<&str> = p.groups.iter().map(String::as_str).collect();
    let mut best: BTreeMap<String, (WsRole, String)> = BTreeMap::new();
    for m in maps.iter().filter(|m| mine.contains(m.group.as_str()) && active.contains(m.workspace.as_str())) {
        let role = WsRole::parse(&m.ws_role).unwrap_or(WsRole::Viewer);
        let e = best.entry(m.workspace.clone()).or_insert((role, m.group.clone()));
        if role > e.0 || (role == e.0 && m.group < e.1) {
            *e = (role, m.group.clone());
        }
    }
    best
}

/// One node's effective role: `(role, source, capped, stored role)`; `role` is empty for no access.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Eff {
    role: String,
    source: String,
    capped: bool,
    stored: String,
}

impl Eff {
    fn none() -> Eff {
        Eff { role: String::new(), source: String::new(), capped: false, stored: String::new() }
    }
    fn json(&self) -> Value {
        json!({"role": if self.role.is_empty() { Value::Null } else { json!(self.role) }, "source": self.source,
               "capped": self.capped, "stored_role": if self.capped { json!(self.stored) } else { Value::Null }})
    }
}

/// The person's workspace role under a set of direct rows: org admins are admin everywhere; otherwise the strongest of
/// the direct row and the rows their groups' workspaces carry, each capped by the org role.
fn ws_effective(org_role: &str, direct: Option<(WsRole, String)>, via_groups: &[WsRole]) -> Eff {
    if org_role == "admin" {
        return Eff { role: "admin".into(), source: "org-admin".into(), capped: false, stored: String::new() };
    }
    let mut best: Option<Eff> = None;
    let mut consider = |role: WsRole, source: String| {
        let (eff, over) = capped(Some(org_role), role);
        let cand = Eff { role: eff.as_str().into(), source, capped: over, stored: role.as_str().into() };
        if best.as_ref().map_or(true, |b| ws_rank(eff) > ws_rank(WsRole::parse(&b.role).unwrap_or(WsRole::Viewer))) {
            best = Some(cand);
        }
    };
    if let Some((r, src)) = direct {
        consider(r, src);
    }
    for r in via_groups {
        consider(*r, "group-member".into());
    }
    best.unwrap_or_else(Eff::none)
}

/// The person's direct workspace rows after the mappings are applied: hand-made rows stay, rows the mappings own are
/// replaced by what the groups earn (a workspace the person holds by hand keeps the hand-made row).
fn rows_after(p: &Person, want: &BTreeMap<String, (WsRole, String)>) -> BTreeMap<String, (WsRole, String)> {
    let mut out: BTreeMap<String, (WsRole, String)> = BTreeMap::new();
    for r in p.memberships.iter().filter(|r| !r.added_by.starts_with(MAPPING_PREFIX)) {
        out.insert(r.workspace.clone(), (WsRole::parse(&r.ws_role).unwrap_or(WsRole::Viewer), "manual".into()));
    }
    for (w, (role, g)) in want {
        out.entry(w.clone()).or_insert((*role, format!("{MAPPING_PREFIX}{g}")));
    }
    out
}

fn rows_before(p: &Person) -> BTreeMap<String, (WsRole, String)> {
    p.memberships
        .iter()
        .map(|r| {
            let src = if r.added_by.starts_with(MAPPING_PREFIX) { r.added_by.clone() } else { "manual".to_string() };
            (r.workspace.clone(), (WsRole::parse(&r.ws_role).unwrap_or(WsRole::Viewer), src))
        })
        .collect()
}

fn group_roles(p: &Person, ws: &str) -> Vec<WsRole> {
    p.group_memberships.iter().filter(|g| g.workspace == ws).map(|g| WsRole::parse(&g.ws_role).unwrap_or(WsRole::Viewer)).collect()
}

fn org_eff(role: &str, managed: bool, sso_or_none: bool) -> Eff {
    let source = if role.is_empty() {
        ""
    } else if managed {
        "group-mapping"
    } else if sso_or_none {
        "account"
    } else {
        "manual"
    };
    Eff { role: role.to_string(), source: source.into(), capped: false, stored: String::new() }
}

fn rank_of(kind: &str, role: &str) -> u8 {
    if kind == "org" {
        org_rank(role)
    } else {
        ws_rank(WsRole::parse(role).unwrap_or(WsRole::Viewer))
    }
}

fn why(kind: &str, node_name: &str, before: &Eff, after: &Eff, org_after: &str) -> String {
    if kind == "org" {
        return if after.source == "group-mapping" {
            format!("the groups now map to the org role {}", after.role)
        } else if after.role.is_empty() {
            "no org role remains".to_string()
        } else {
            format!("no group role applies; the account's own role {} stands", after.role)
        };
    }
    if after.role.is_empty() {
        return format!("no mapping or membership gives access to {node_name} any more");
    }
    if after.capped {
        return format!("the mapped role {} is capped to {} by the org role {}", after.stored_role(), after.role, org_after);
    }
    if after.source.starts_with(MAPPING_PREFIX) {
        return format!("mapped by group {} as {}", &after.source[MAPPING_PREFIX.len()..], after.role);
    }
    if before.capped && !after.capped {
        return "the org role no longer caps this role".to_string();
    }
    format!("role {} in {node_name} from {}", after.role, after.source)
}

impl Eff {
    fn stored_role(&self) -> &str {
        &self.stored
    }
}

fn preview(req: &Request) -> Value {
    let (ws_after_maps, role_after_maps) = match apply(req) {
        Ok(x) => x,
        Err(code) => return bad(code),
    };
    let limit = req.limit.unwrap_or(DEFAULT_LIMIT).clamp(1, MAX_LIMIT);
    let active: BTreeSet<&str> = req.workspaces.iter().filter(|w| w.status != "archived").map(|w| w.id.as_str()).collect();
    let mut shown: Vec<Value> = Vec::new();
    let (mut gain, mut lose, mut change, mut rows_total, mut affected) = (0u64, 0u64, 0u64, 0u64, 0u64);
    let (mut p_gain, mut p_lose, mut p_change) = (0u64, 0u64, 0u64);
    let mut people: Vec<&Person> = req.people.iter().collect();
    people.sort_by(|a, b| a.id.cmp(&b.id));
    for p in people {
        let (org_b, managed_b) = org_role_of(p, &req.role_mappings);
        let (org_a, managed_a) = org_role_of(p, &role_after_maps);
        let plain = p.account.as_ref().map_or(true, |a| a.sso);
        let want_a = wanted(p, &ws_after_maps, &active);
        let (rb, ra) = (rows_before(p), rows_after(p, &want_a));
        let mut rows: Vec<Value> = Vec::new();
        let mut push = |kind: &str, id: &str, name: &str, b: Eff, a: Eff| {
            if b.role == a.role {
                return;
            }
            let k = if b.role.is_empty() {
                "gain"
            } else if a.role.is_empty() {
                "lose"
            } else {
                "change"
            };
            let dir = if rank_of(kind, &a.role) > rank_of(kind, &b.role) { "up" } else { "down" };
            rows.push(json!({
                "person": p.id, "name": p.name, "node_kind": if kind == "org" { "org" } else { "workspace" },
                "node_id": id, "node_name": name, "kind": k, "direction": if k == "change" { json!(dir) } else { Value::Null },
                "before": b.json(), "after": a.json(), "why": why(kind, name, &b, &a, &org_a),
            }));
        };
        push("org", "org", "Organization", org_eff(&org_b, managed_b, plain), org_eff(&org_a, managed_a, plain));
        let mut wss: Vec<&Ws> = req.workspaces.iter().filter(|w| w.status != "archived").collect();
        wss.sort_by(|a, b| a.id.cmp(&b.id));
        for w in wss {
            let g = group_roles(p, &w.id);
            let b = ws_effective(&org_b, rb.get(&w.id).cloned(), &g);
            let a = ws_effective(&org_a, ra.get(&w.id).cloned(), &g);
            push("ws", &w.id, if w.name.is_empty() { &w.id } else { &w.name }, b, a);
        }
        if rows.is_empty() {
            continue;
        }
        affected += 1;
        let kinds: BTreeSet<&str> = rows.iter().filter_map(|r| r["kind"].as_str()).collect();
        p_gain += kinds.contains("gain") as u64;
        p_lose += kinds.contains("lose") as u64;
        p_change += kinds.contains("change") as u64;
        for r in &rows {
            rows_total += 1;
            match r["kind"].as_str() {
                Some("gain") => gain += 1,
                Some("lose") => lose += 1,
                _ => change += 1,
            }
        }
        if affected as usize <= limit {
            shown.extend(rows);
        }
    }
    json!({
        "ok": true,
        "counts": {"people_total": req.people.len(), "people_affected": affected, "people_gain": p_gain,
                   "people_lose": p_lose, "people_change": p_change, "rows": rows_total,
                   "gain": gain, "lose": lose, "change": change},
        "rows": shown, "limit": limit, "truncated": affected as usize > limit,
    })
}

const KIND_ORDER: [&str; 9] = [
    "org_role_override", "org_role_stale", "ws_role_override", "ws_membership_stale", "ws_role_above_org_role",
    "no_mapped_role", "empty_group", "deleted_workspace", "archived_workspace",
];

#[allow(clippy::too_many_arguments)]
fn finding(kind: &str, subject_kind: &str, subject: &str, name: &str, node: Option<(&str, &str)>, expected: Value, actual: Value, reason: String, action: &str) -> Value {
    json!({"kind": kind, "subject_kind": subject_kind, "subject": subject, "subject_name": name,
           "node_kind": node.map(|n| n.0), "node_id": node.map(|n| n.1),
           "expected": expected, "actual": actual, "reason": reason, "action": action})
}

fn drift(req: &Request) -> Value {
    let limit = req.limit.unwrap_or(DEFAULT_LIMIT).clamp(1, MAX_LIMIT);
    let active: BTreeSet<&str> = req.workspaces.iter().filter(|w| w.status != "archived").map(|w| w.id.as_str()).collect();
    let statuses: BTreeMap<&str, &str> = req.workspaces.iter().map(|w| (w.id.as_str(), w.status.as_str())).collect();
    let mut out: Vec<Value> = Vec::new();
    let mapped_groups: BTreeSet<&str> =
        req.ws_mappings.iter().map(|m| m.group.as_str()).chain(req.role_mappings.iter().map(|m| m.group.as_str())).collect();
    for p in &req.people {
        let mapped = mapped_org_role(p, &req.role_mappings);
        if let (Some(exp), Some(acc)) = (mapped, p.account.as_ref()) {
            if acc.role != exp {
                if acc.sso {
                    out.push(finding("org_role_stale", "person", &p.id, &p.name, Some(("org", "org")), json!(exp), json!(acc.role),
                        format!("the groups map to {exp} but the stored dashboard role is {}; the sync has not run since the groups or mappings changed", acc.role),
                        "Recompute: have the person sign in again, or edit one of their groups' members to re-sync."));
                } else {
                    out.push(finding("org_role_override", "person", &p.id, &p.name, Some(("org", "org")), json!(exp), json!(acc.role),
                        format!("a hand-made account holds {} while the groups map to {exp}; mappings never change a hand-made account", acc.role),
                        &format!("Decide: keep the manual role {}, or set the account to {exp} to match the groups.", acc.role)));
                }
            }
        }
        let (org_role, _) = org_role_of(p, &req.role_mappings);
        let want = wanted(p, &req.ws_mappings, &active);
        let have: BTreeMap<&str, &Row> = p.memberships.iter().filter(|r| active.contains(r.workspace.as_str())).map(|r| (r.workspace.as_str(), r)).collect();
        for (w, (role, g)) in &want {
            match have.get(w.as_str()) {
                None => out.push(finding("ws_membership_stale", "person", &p.id, &p.name, Some(("workspace", w.as_str())), json!(role.as_str()), Value::Null,
                    format!("group {g} maps to {} in {w} but the person has no membership there", role.as_str()),
                    "Recompute: edit one of the group's members, or have the person sign in again.")),
                Some(r) => {
                    let cur = WsRole::parse(&r.ws_role).unwrap_or(WsRole::Viewer);
                    if !r.added_by.starts_with(MAPPING_PREFIX) {
                        if cur != *role {
                            out.push(finding("ws_role_override", "person", &p.id, &p.name, Some(("workspace", w.as_str())), json!(role.as_str()), json!(cur.as_str()),
                                format!("a hand-made membership holds {} in {w} while group {g} maps to {}; mappings never change a hand-made row", cur.as_str(), role.as_str()),
                                "Decide: keep the manual role, or remove the manual membership so the mapping applies."));
                        }
                    } else if cur != *role || r.added_by != format!("{MAPPING_PREFIX}{g}") {
                        out.push(finding("ws_membership_stale", "person", &p.id, &p.name, Some(("workspace", w.as_str())), json!(role.as_str()), json!(cur.as_str()),
                            format!("the stored mapped membership ({}) differs from what group {g} gives ({})", cur.as_str(), role.as_str()),
                            "Recompute: edit one of the group's members, or have the person sign in again."));
                    }
                }
            }
        }
        for (w, r) in &have {
            if !want.contains_key(*w) && r.added_by.starts_with(MAPPING_PREFIX) {
                out.push(finding("ws_membership_stale", "person", &p.id, &p.name, Some(("workspace", *w)), Value::Null,
                    json!(WsRole::parse(&r.ws_role).unwrap_or(WsRole::Viewer).as_str()),
                    format!("the membership was made by {} which no longer gives it", r.added_by),
                    "Recompute: it is removed on the next sync of the person's groups."));
            }
            if org_role != "admin" {
                let role = WsRole::parse(&r.ws_role).unwrap_or(WsRole::Viewer);
                if capped(Some(org_role.as_str()), role).1 {
                    out.push(finding("ws_role_above_org_role", "person", &p.id, &p.name, Some(("workspace", *w)), json!(cap_for(&org_role).as_str()), json!(role.as_str()),
                        format!("the stored role {} in {w} is above what the org role {} allows; it acts as {}", role.as_str(), if org_role.is_empty() { "(none)" } else { &org_role }, cap_for(&org_role).as_str()),
                        "Lower the workspace role, or raise the org role."));
                }
            }
        }
        let provider_made = !p.source.is_empty() && p.source != "local";
        if provider_made && p.groups.iter().all(|g| !mapped_groups.contains(g.as_str())) {
            out.push(finding("no_mapped_role", "person", &p.id, &p.name, None, Value::Null, json!(org_role),
                "the person was provisioned by the identity provider but none of their groups is mapped to a role or workspace".to_string(),
                "Map one of their groups here, or add them to a mapped group in the provider."));
        }
    }
    for g in &mapped_groups {
        if req.group_sizes.get(*g).copied().unwrap_or(0) == 0 {
            out.push(finding("empty_group", "group", g, g, None, Value::Null, json!(0),
                format!("the group {g} is mapped but has no members"),
                "Check the group's membership in the provider, or remove the mapping."));
        }
    }
    for m in &req.ws_mappings {
        match statuses.get(m.workspace.as_str()).copied() {
            None => out.push(finding("deleted_workspace", "mapping", &format!("{}/{}", m.group, m.workspace), &m.group, Some(("workspace", &m.workspace)), Value::Null, json!(m.ws_role),
                format!("the mapping of group {} points at workspace {} which no longer exists", m.group, m.workspace),
                "Remove the mapping.")),
            Some("archived") => out.push(finding("archived_workspace", "mapping", &format!("{}/{}", m.group, m.workspace), &m.group, Some(("workspace", &m.workspace)), Value::Null, json!(m.ws_role),
                format!("the mapping of group {} points at workspace {} which is archived", m.group, m.workspace),
                "Remove the mapping, or restore the workspace.")),
            _ => {}
        }
    }
    out.sort_by(|a, b| {
        let k = |v: &Value| KIND_ORDER.iter().position(|x| Some(*x) == v["kind"].as_str()).unwrap_or(99);
        (k(a), a["subject"].as_str(), a["node_id"].as_str()).cmp(&(k(b), b["subject"].as_str(), b["node_id"].as_str()))
    });
    let mut by_kind: BTreeMap<String, u64> = BTreeMap::new();
    for r in &out {
        *by_kind.entry(r["kind"].as_str().unwrap_or("").to_string()).or_default() += 1;
    }
    let total = out.len();
    out.truncate(limit);
    json!({"ok": true, "counts": {"total": total, "by_kind": by_kind}, "rows": out, "limit": limit, "truncated": total > limit})
}

/// Answers one `idp_*` op (`v["op"]`).
pub fn handle(mut v: Value) -> Value {
    let op = v.get("op").and_then(Value::as_str).unwrap_or("").to_string();
    if let Some(o) = v.as_object_mut() {
        o.remove("op");
    }
    let Ok(req) = serde_json::from_value::<Request>(v) else { return bad("invalid_request") };
    match op.as_str() {
        "idp_preview" => preview(&req),
        "idp_drift" => drift(&req),
        _ => bad("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base() -> Value {
        json!({
            "workspaces": [{"id": "ws_1", "name": "One", "status": "active"}, {"id": "ws_2", "name": "Two", "status": "active"},
                           {"id": "ws_old", "name": "Old", "status": "archived"}],
            "groups": ["g_eng", "g_ops", "g_empty"],
            "group_sizes": {"g_eng": 2, "g_ops": 1},
            "ws_mappings": [{"group": "g_eng", "workspace": "ws_1", "ws_role": "operator"}],
            "role_mappings": [{"group": "g_eng", "role": "operator"}],
            "people": [
                {"id": "ann", "name": "Ann", "source": "entra", "account": {"role": "operator", "sso": true}, "groups": ["g_eng"],
                 "memberships": [{"workspace": "ws_1", "ws_role": "operator", "added_by": "mapping:g_eng"}]},
                {"id": "bob", "name": "Bob", "source": "entra", "account": {"role": "viewer", "sso": true}, "groups": ["g_eng", "g_ops"],
                 "memberships": [{"workspace": "ws_1", "ws_role": "viewer", "added_by": "mapping:g_eng"}]},
                {"id": "cy", "name": "Cy", "source": "local", "account": {"role": "admin", "sso": false}, "groups": ["g_ops"], "memberships": []},
            ],
        })
    }

    fn run(mut v: Value, op: &str) -> Value {
        v["op"] = json!(op);
        handle(v)
    }

    fn row<'a>(out: &'a Value, person: &str, node: &str) -> Option<&'a Value> {
        out["rows"].as_array().unwrap().iter().find(|r| r["person"] == json!(person) && r["node_id"] == json!(node))
    }

    #[test]
    fn an_unchanged_draft_shows_only_stored_state_that_differs_from_the_mappings() {
        let out = run(base(), "idp_preview");
        assert_eq!(out["ok"], json!(true), "{out}");
        // Bob is stored as viewer (stale); the current mappings already give him operator, so the draft changes nothing:
        // before is the stored state, after is the recompute, so Bob shows as a change that a recompute would make.
        assert!(row(&out, "ann", "ws_1").is_none());
        assert!(row(&out, "bob", "ws_1").is_some());
    }

    #[test]
    fn a_new_ws_mapping_gives_a_gain_capped_by_the_org_role() {
        let mut v = base();
        v["changes"] = json!({"ws_set": [{"group": "g_ops", "workspace": "ws_2", "ws_role": "admin"}]});
        let out = run(v, "idp_preview");
        // Bob is an operator after the draft (g_eng), so the admin mapping is capped to operator
        let r = row(&out, "bob", "ws_2").unwrap();
        assert_eq!(r["kind"], json!("gain"));
        assert_eq!(r["after"]["role"], json!("operator"));
        assert_eq!(r["after"]["capped"], json!(true));
        assert_eq!(r["after"]["stored_role"], json!("admin"));
        assert_eq!(r["before"]["role"], Value::Null);
        // Cy has a hand-made admin account: org admin is admin everywhere already, so nothing changes for Cy
        assert!(row(&out, "cy", "ws_2").is_none());
        assert_eq!(out["counts"]["gain"], json!(1));
    }

    #[test]
    fn removing_a_mapping_loses_access_and_an_org_role_edit_moves_the_cap() {
        let mut v = base();
        v["changes"] = json!({"ws_remove": [{"group": "g_eng", "workspace": "ws_1"}], "role_remove": [{"group": "g_eng"}]});
        let out = run(v, "idp_preview");
        let r = row(&out, "ann", "ws_1").unwrap();
        assert_eq!(r["kind"], json!("lose"));
        assert_eq!(r["after"]["role"], Value::Null);
        // Ann is an SSO account: with no role mapping left she keeps her stored account role (operator): no org row
        assert!(row(&out, "ann", "org").is_none());
        assert_eq!(out["counts"]["people_lose"], json!(2));
    }

    #[test]
    fn an_org_role_mapping_change_recaps_workspace_roles() {
        let mut v = base();
        v["ws_mappings"] = json!([{"group": "g_eng", "workspace": "ws_1", "ws_role": "admin"}]);
        v["people"] = json!([{"id": "ann", "source": "entra", "account": {"role": "admin", "sso": true}, "groups": ["g_eng"],
            "memberships": [{"workspace": "ws_1", "ws_role": "admin", "added_by": "mapping:g_eng"}]}]);
        v["role_mappings"] = json!([{"group": "g_eng", "role": "admin"}]);
        v["changes"] = json!({"role_set": [{"group": "g_eng", "role": "viewer"}]});
        let out = run(v, "idp_preview");
        let o = row(&out, "ann", "org").unwrap();
        assert_eq!((o["kind"].clone(), o["direction"].clone()), (json!("change"), json!("down")));
        let w = row(&out, "ann", "ws_1").unwrap();
        assert_eq!(w["before"]["role"], json!("admin"));
        assert_eq!(w["before"]["source"], json!("org-admin"));
        assert_eq!(w["after"]["role"], json!("viewer"));
        assert_eq!(w["after"]["capped"], json!(true));
    }

    #[test]
    fn two_groups_give_the_union_and_a_hand_made_row_is_never_replaced() {
        let mut v = base();
        v["people"] = json!([{"id": "dee", "account": {"role": "admin", "sso": true}, "groups": ["g_eng", "g_ops"],
            "memberships": [{"workspace": "ws_2", "ws_role": "viewer", "added_by": "alice"}]}]);
        v["role_mappings"] = json!([]);
        v["ws_mappings"] = json!([]);
        v["changes"] = json!({"role_set": [{"group": "g_eng", "role": "viewer"}, {"group": "g_ops", "role": "operator"}],
                              "ws_set": [{"group": "g_eng", "workspace": "ws_2", "ws_role": "operator"}]});
        let out = run(v, "idp_preview");
        let o = row(&out, "dee", "org").unwrap();
        assert_eq!(o["after"]["role"], json!("operator"), "the union of two mapped roles: the strongest");
        let w = row(&out, "dee", "ws_2").unwrap();
        assert_eq!(w["after"]["source"], json!("manual"), "the hand-made viewer row stays");
        assert_eq!(w["after"]["role"], json!("viewer"));
    }

    #[test]
    fn a_hand_made_account_keeps_its_role_and_bad_changes_are_refused() {
        let mut v = base();
        v["changes"] = json!({"role_set": [{"group": "g_ops", "role": "admin"}]});
        let out = run(v, "idp_preview");
        assert!(row(&out, "cy", "org").is_none(), "a hand-made account is not changed by a mapping");
        for (c, code) in [
            (json!({"role_set": [{"group": "nope", "role": "admin"}]}), "unknown_group"),
            (json!({"role_set": [{"group": "g_ops", "role": "root"}]}), "invalid_role"),
            (json!({"ws_set": [{"group": "g_ops", "workspace": "ws_old", "ws_role": "viewer"}]}), "unknown_workspace"),
            (json!({"ws_set": [{"group": "g_ops", "workspace": "ws_1", "ws_role": "boss"}]}), "invalid_ws_role"),
        ] {
            let mut v = base();
            v["changes"] = c;
            assert_eq!(run(v, "idp_preview")["error"], json!(code));
        }
        assert_eq!(run(json!({"people": 3}), "idp_preview")["error"], json!("invalid_request"));
        assert_eq!(run(base(), "idp_nope")["error"], json!("unknown_op"));
    }

    #[test]
    fn the_result_is_capped_to_the_first_people_with_full_counts() {
        let mut v = base();
        let people: Vec<Value> = (0..5)
            .map(|i| json!({"id": format!("p{i}"), "account": {"role": "viewer", "sso": true}, "groups": ["g_ops"], "memberships": []}))
            .collect();
        v["people"] = json!(people);
        v["changes"] = json!({"ws_set": [{"group": "g_ops", "workspace": "ws_2", "ws_role": "viewer"}]});
        v["limit"] = json!(2);
        let out = run(v, "idp_preview");
        assert_eq!(out["counts"]["people_affected"], json!(5));
        assert_eq!(out["rows"].as_array().unwrap().len(), 2);
        assert_eq!(out["truncated"], json!(true));
        assert_eq!(out["rows"][0]["person"], json!("p0"));
    }

    #[test]
    fn drift_finds_overrides_stale_rows_unmapped_people_empty_groups_and_dead_workspaces() {
        let mut v = base();
        v["people"] = json!([
            {"id": "man", "source": "entra", "account": {"role": "viewer", "sso": false}, "groups": ["g_eng"],
             "memberships": [{"workspace": "ws_1", "ws_role": "viewer", "added_by": "alice"}]},
            {"id": "stale", "source": "entra", "account": {"role": "viewer", "sso": true}, "groups": ["g_eng"],
             "memberships": [{"workspace": "ws_2", "ws_role": "operator", "added_by": "mapping:g_gone"}]},
            {"id": "lost", "source": "entra", "account": {"role": "viewer", "sso": true}, "groups": [], "memberships": []},
            {"id": "ok", "source": "entra", "account": {"role": "operator", "sso": true}, "groups": ["g_eng"],
             "memberships": [{"workspace": "ws_1", "ws_role": "operator", "added_by": "mapping:g_eng"}]},
        ]);
        v["ws_mappings"] = json!([{"group": "g_eng", "workspace": "ws_1", "ws_role": "operator"},
                                  {"group": "g_empty", "workspace": "ws_old", "ws_role": "viewer"}]);
        let out = run(v, "idp_drift");
        let kinds: Vec<(String, String)> = out["rows"].as_array().unwrap().iter()
            .map(|r| (r["kind"].as_str().unwrap().into(), r["subject"].as_str().unwrap().into())).collect();
        let has = |k: &str, s: &str| kinds.contains(&(k.to_string(), s.to_string()));
        assert!(has("org_role_override", "man"), "{kinds:?}");
        assert!(has("ws_role_override", "man"));
        assert!(has("org_role_stale", "stale"));
        assert!(has("ws_membership_stale", "stale"));
        assert!(has("no_mapped_role", "lost"));
        assert!(has("empty_group", "g_empty"));
        assert!(has("archived_workspace", "g_empty/ws_old"));
        assert!(kinds.iter().all(|(_, s)| s != "ok"), "a person in line with the mappings has no finding");
        assert!(out["rows"][0]["reason"].as_str().unwrap().len() > 10 && out["rows"][0]["action"].as_str().unwrap().len() > 10);
        assert_eq!(out["counts"]["total"], json!(kinds.len()));
    }

    #[test]
    fn drift_flags_a_stored_role_above_the_org_role_and_a_missing_workspace() {
        let mut v = base();
        v["people"] = json!([{"id": "hi", "source": "local", "account": {"role": "viewer", "sso": false}, "groups": [],
            "memberships": [{"workspace": "ws_2", "ws_role": "admin", "added_by": "alice"}]}]);
        v["ws_mappings"] = json!([{"group": "g_eng", "workspace": "ws_gone", "ws_role": "viewer"}]);
        v["role_mappings"] = json!([]);
        let out = run(v, "idp_drift");
        let kinds: Vec<&str> = out["rows"].as_array().unwrap().iter().map(|r| r["kind"].as_str().unwrap()).collect();
        assert!(kinds.contains(&"ws_role_above_org_role"));
        assert!(kinds.contains(&"deleted_workspace"));
        assert!(!kinds.contains(&"no_mapped_role"), "a local person is not provider-made");
    }
}
