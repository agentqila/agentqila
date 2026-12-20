//! Directory sync (automatic identity management): the pure decision of what a directory snapshot changes in the account.
//!
//! Input: a [`Snapshot`] of the provider's directory (users, groups, service principals, each with the provider's
//! immutable id), the current local state ([`Local`], only what sync may own plus the ids of what it may not), the
//! group-to-role [`Mapping`]s and the [`Settings`]. Output: a [`Plan`]: create, update, reactivate, deactivate, adopt,
//! group changes, grant changes, skipped lines with a reason, notes (a clamp is never silent) and the safety verdict.
//! No I/O, no clock, no randomness; the same input is the same plan, byte for byte, and applying a plan then planning the
//! same snapshot again yields an empty plan (see the tests).
//!
//! Rules:
//! - Who is in scope: with `scope = mapped` only identities that are, directly or through nested groups, members of a
//!   mapped group; with `scope = all` every active directory identity. Nested groups are expanded with a visited set, so a
//!   cycle terminates and a group is never its own member.
//! - Who sync may touch: only identities it created (`origin = sync`) or, with `adopt_existing`, ones it adopts. Anyone
//!   else (SCIM, sign-in, local) is a `skipped` line with `not_sync_managed` and gets no grant from sync.
//! - Grants: a mapping is (group, level, target, role). Per identity and (level, target) the highest role wins, is then
//!   clamped to the sync ceiling, and at org level `admin` additionally needs `allow_org_admin`. Department level knows
//!   `admin` (department admin) and `viewer` (auditor) only.
//! - Safety: users deactivated or losing a grant, counted once each, above `max_remove_pct` of the managed users or above
//!   `max_remove_count` make the plan need `confirm`; a snapshot with no identities at all is never applicable.
//!
//! Also here: the normalisation of Microsoft Graph pages into a snapshot's shape ([`graph_page`]) and the host
//! allowlist for the provider's two hosts ([`url_allowed`]); the host does the HTTP.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// A role, ordered by power.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    /// Reads.
    Viewer,
    /// Operates.
    Operator,
    /// Administers.
    Admin,
}

/// Where a grant lands.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Level {
    /// The whole organization (the dashboard role).
    Org,
    /// One department (department admin, auditor).
    Department,
    /// One workspace (the workspace role).
    Workspace,
}

/// What a directory identity is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// A person.
    User,
    /// An application identity.
    ServicePrincipal,
}

fn yes() -> bool {
    true
}

/// A user or service principal in the directory.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DirIdentity {
    /// The provider's immutable id (Entra object id).
    pub id: String,
    /// User principal name (or the application's name).
    #[serde(default)]
    pub upn: String,
    /// Mail address, when there is one.
    #[serde(default)]
    pub email: Option<String>,
    /// Display name.
    #[serde(default)]
    pub display_name: String,
    /// Whether the directory says the account is enabled.
    #[serde(default = "yes")]
    pub active: bool,
}

/// A group in the directory, with its members' ids (users, service principals or other groups).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DirGroup {
    /// The provider's group id.
    pub id: String,
    /// Display name.
    #[serde(default)]
    pub display_name: String,
    /// Member ids (direct or already transitive; both are expanded the same way).
    #[serde(default)]
    pub members: Vec<String>,
}

/// One directory read.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Snapshot {
    /// People.
    #[serde(default)]
    pub users: Vec<DirIdentity>,
    /// Groups.
    #[serde(default)]
    pub groups: Vec<DirGroup>,
    /// Application identities.
    #[serde(default)]
    pub service_principals: Vec<DirIdentity>,
}

/// A local identity (user or service principal) with an external id.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalIdentity {
    /// The provider's id it was made from.
    pub external_id: String,
    /// The local principal id.
    pub principal_id: String,
    /// User or service principal.
    pub kind: Kind,
    /// Whether it is active.
    pub active: bool,
    /// True when sync made it (or adopted it): the only ones sync changes.
    pub sync_managed: bool,
    /// Stored user name.
    #[serde(default)]
    pub user_name: String,
    /// Stored display name.
    #[serde(default)]
    pub display_name: String,
    /// Stored email.
    #[serde(default)]
    pub email: Option<String>,
}

/// A local group that carries a provider id.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalGroup {
    /// The provider's group id.
    pub external_id: String,
    /// The local group principal id.
    pub principal_id: String,
    /// True when sync made it.
    pub sync_managed: bool,
    /// Stored display name.
    #[serde(default)]
    pub display_name: String,
    /// External ids of its current members.
    #[serde(default)]
    pub members: Vec<String>,
}

/// A grant sync gave earlier (the only grants sync ever changes or removes).
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalGrant {
    /// The identity's provider id.
    pub external_id: String,
    /// Level.
    pub level: Level,
    /// Department or workspace id (empty at org level).
    #[serde(default)]
    pub target: String,
    /// The role given.
    pub role: Role,
}

/// The current local state.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Local {
    /// Identities that carry a provider id.
    #[serde(default)]
    pub identities: Vec<LocalIdentity>,
    /// Groups that carry a provider id.
    #[serde(default)]
    pub groups: Vec<LocalGroup>,
    /// Grants sync gave.
    #[serde(default)]
    pub grants: Vec<LocalGrant>,
}

/// One group-to-role mapping.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Mapping {
    /// The provider's group id.
    pub group: String,
    /// Where it grants.
    pub level: Level,
    /// The department or workspace id (empty at org level).
    #[serde(default)]
    pub target: String,
    /// The role it grants.
    pub role: Role,
}

/// Who is in scope.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Scope {
    /// Members of mapped groups only.
    Mapped,
    /// Every active identity.
    All,
}

fn default_scope() -> Scope {
    Scope::Mapped
}
fn default_ceiling() -> Role {
    Role::Operator
}
fn default_pct() -> u32 {
    20
}
fn default_count() -> u32 {
    25
}

/// The sync's settings.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    /// Who is in scope (default `mapped`).
    #[serde(default = "default_scope")]
    pub scope: Scope,
    /// The highest role sync may grant anywhere (default `operator`).
    #[serde(default = "default_ceiling")]
    pub ceiling: Role,
    /// Whether sync may grant the org admin role at all (default false).
    #[serde(default)]
    pub allow_org_admin: bool,
    /// Whether an existing, not sync-made identity with a matching provider id is taken over (default false).
    #[serde(default)]
    pub adopt_existing: bool,
    /// Largest share of managed users a plan may remove, in percent (default 20).
    #[serde(default = "default_pct")]
    pub max_remove_pct: u32,
    /// Largest number of users a plan may remove (default 25).
    #[serde(default = "default_count")]
    pub max_remove_count: u32,
    /// The admin confirmed a plan over the cap.
    #[serde(default)]
    pub confirm: bool,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            scope: Scope::Mapped,
            ceiling: Role::Operator,
            allow_org_admin: false,
            adopt_existing: false,
            max_remove_pct: 20,
            max_remove_count: 25,
            confirm: false,
        }
    }
}

/// The request.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanRequest {
    /// The directory read.
    pub snapshot: Snapshot,
    /// The local state.
    #[serde(default)]
    pub local: Local,
    /// The mappings.
    #[serde(default)]
    pub mappings: Vec<Mapping>,
    /// The settings.
    #[serde(default)]
    pub settings: Settings,
}

/// An identity line of the plan.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct IdentityLine {
    /// The provider's id.
    pub external_id: String,
    /// User or service principal.
    pub kind: Kind,
    /// The local principal id when it exists.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub principal_id: Option<String>,
    /// User name (UPN).
    pub user_name: String,
    /// Display name.
    pub display_name: String,
    /// Email.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub email: Option<String>,
    /// Why (deactivate and skipped lines).
    #[serde(skip_serializing_if = "String::is_empty")]
    pub reason: String,
}

/// A grant line of the plan.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct GrantLine {
    /// The identity's provider id.
    pub external_id: String,
    /// Level.
    pub level: Level,
    /// Target id.
    pub target: String,
    /// The role (the new one for add and change, the old one for remove).
    pub role: Role,
    /// The earlier role, for a change.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub from: Option<Role>,
    /// The group that gave it (add and change).
    #[serde(skip_serializing_if = "String::is_empty")]
    pub via: String,
}

/// A group line.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct GroupLine {
    /// The provider's group id.
    pub external_id: String,
    /// Display name.
    pub display_name: String,
    /// The local principal id when it exists.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub principal_id: Option<String>,
}

/// A membership line.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct MemberLine {
    /// The group's provider id.
    pub group: String,
    /// The member's provider id.
    pub member: String,
}

/// A skipped or noted line.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Note {
    /// What it is about (an id).
    pub id: String,
    /// Why.
    pub reason: String,
}

/// Identity changes.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct IdentityChanges {
    /// New.
    pub create: Vec<IdentityLine>,
    /// Fields changed.
    pub update: Vec<IdentityLine>,
    /// Active again.
    pub reactivate: Vec<IdentityLine>,
    /// Taken over.
    pub adopt: Vec<IdentityLine>,
    /// Turned off.
    pub deactivate: Vec<IdentityLine>,
}

/// Group changes.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct GroupChanges {
    /// New.
    pub create: Vec<GroupLine>,
    /// Renamed.
    pub update: Vec<GroupLine>,
    /// Gone from the directory (or no longer mapped).
    pub remove: Vec<GroupLine>,
    /// Members to add.
    pub members_add: Vec<MemberLine>,
    /// Members to remove.
    pub members_remove: Vec<MemberLine>,
}

/// Grant changes.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct GrantChanges {
    /// New.
    pub add: Vec<GrantLine>,
    /// Role changed.
    pub change: Vec<GrantLine>,
    /// Gone.
    pub remove: Vec<GrantLine>,
}

/// The safety verdict.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Cap {
    /// Users removed or losing a grant.
    pub removed_users: u32,
    /// Managed users the share is taken of.
    pub managed_users: u32,
    /// The percentage limit.
    pub limit_pct: u32,
    /// The count limit.
    pub limit_count: u32,
    /// Over a limit.
    pub exceeded: bool,
    /// The admin confirmed.
    pub confirmed: bool,
    /// Why the plan cannot be applied at all (not overridable), empty when it can.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub blocked: String,
}

/// The counts a preview shows.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct Summary {
    /// New identities.
    pub create: usize,
    /// Changed identities.
    pub update: usize,
    /// Reactivated.
    pub reactivate: usize,
    /// Adopted.
    pub adopt: usize,
    /// Deactivated.
    pub deactivate: usize,
    /// New groups.
    pub group_create: usize,
    /// Renamed groups.
    pub group_update: usize,
    /// Removed groups.
    pub group_remove: usize,
    /// Membership additions.
    pub members_add: usize,
    /// Membership removals.
    pub members_remove: usize,
    /// New grants.
    pub grant_add: usize,
    /// Changed grants.
    pub grant_change: usize,
    /// Removed grants.
    pub grant_remove: usize,
    /// Skipped lines.
    pub skipped: usize,
}

/// The plan.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Plan {
    /// Identity changes.
    pub identities: IdentityChanges,
    /// Group changes.
    pub groups: GroupChanges,
    /// Grant changes.
    pub grants: GrantChanges,
    /// Left alone, with the reason.
    pub skipped: Vec<Note>,
    /// Things worth saying (a clamp, a mapping that points at nothing).
    pub notes: Vec<Note>,
    /// Counts.
    pub summary: Summary,
    /// The safety verdict.
    pub cap: Cap,
    /// Whether the plan may be applied now (not blocked, and under the cap or confirmed).
    pub applyable: bool,
}

impl Plan {
    /// True when applying would change nothing.
    pub fn is_empty(&self) -> bool {
        let s = &self.summary;
        s.create + s.update + s.reactivate + s.adopt + s.deactivate + s.group_create + s.group_update + s.group_remove
            + s.members_add + s.members_remove + s.grant_add + s.grant_change + s.grant_remove
            == 0
    }
}

struct Dir<'a> {
    id: &'a DirIdentity,
    kind: Kind,
}

fn line(d: &Dir, principal: Option<&str>, reason: &str) -> IdentityLine {
    IdentityLine {
        external_id: d.id.id.clone(),
        kind: d.kind,
        principal_id: principal.map(str::to_owned),
        user_name: if d.id.upn.is_empty() { d.id.display_name.clone() } else { d.id.upn.clone() },
        display_name: d.id.display_name.clone(),
        email: d.id.email.clone().filter(|e| !e.is_empty()),
        reason: reason.to_owned(),
    }
}

/// Every identity id under `group`, nested groups expanded, each group visited once (a cycle ends).
pub fn expand(group: &str, groups: &BTreeMap<&str, &DirGroup>, identities: &BTreeSet<&str>) -> BTreeSet<String> {
    let mut seen: BTreeSet<&str> = BTreeSet::new();
    let mut out = BTreeSet::new();
    let mut stack = vec![group];
    while let Some(g) = stack.pop() {
        if !seen.insert(g) {
            continue;
        }
        let Some(grp) = groups.get(g) else { continue };
        for m in &grp.members {
            if groups.contains_key(m.as_str()) {
                stack.push(m.as_str());
            } else if identities.contains(m.as_str()) {
                out.insert(m.clone());
            }
        }
    }
    out
}

/// The role a mapping really gives at its level after the ceiling rules, or why none.
fn effective(level: Level, role: Role, s: &Settings) -> Result<Role, &'static str> {
    let mut cap = s.ceiling;
    if level == Level::Org && !s.allow_org_admin {
        cap = cap.min(Role::Operator);
    }
    let r = role.min(cap);
    if level == Level::Department && r == Role::Operator {
        return Err("clamped_below_department_roles");
    }
    Ok(r)
}

fn mapping_valid(m: &Mapping) -> Result<(), &'static str> {
    if m.group.is_empty() {
        return Err("mapping_without_group");
    }
    match m.level {
        Level::Org => Ok(()),
        Level::Department | Level::Workspace if m.target.is_empty() => Err("mapping_without_target"),
        Level::Department if m.role == Role::Operator => Err("department_has_admin_and_viewer_only"),
        _ => Ok(()),
    }
}

/// Plans one sync.
pub fn plan(req: &PlanRequest) -> Plan {
    let s = &req.settings;
    let snap = &req.snapshot;
    let mut skipped: Vec<Note> = Vec::new();
    let mut notes: Vec<Note> = Vec::new();

    // Directory identities by id (first one wins on a duplicate id; the duplicate is noted).
    let mut dir: BTreeMap<&str, Dir> = BTreeMap::new();
    for (list, kind) in [(&snap.users, Kind::User), (&snap.service_principals, Kind::ServicePrincipal)] {
        for i in list.iter() {
            if i.id.is_empty() {
                skipped.push(Note { id: String::new(), reason: "directory_identity_without_id".into() });
            } else if dir.contains_key(i.id.as_str()) {
                notes.push(Note { id: i.id.clone(), reason: "duplicate_directory_id".into() });
            } else {
                dir.insert(i.id.as_str(), Dir { id: i, kind });
            }
        }
    }
    let ids: BTreeSet<&str> = dir.keys().copied().collect();
    let groups: BTreeMap<&str, &DirGroup> = snap.groups.iter().filter(|g| !g.id.is_empty()).map(|g| (g.id.as_str(), g)).collect();

    // Mappings: invalid ones and ones naming a group the directory lacks are noted and ignored.
    let mut mappings: Vec<&Mapping> = Vec::new();
    for m in &req.mappings {
        if let Err(why) = mapping_valid(m) {
            notes.push(Note { id: m.group.clone(), reason: why.into() });
        } else if !groups.contains_key(m.group.as_str()) {
            notes.push(Note { id: m.group.clone(), reason: "mapped_group_not_in_directory".into() });
        } else {
            mappings.push(m);
        }
    }
    let mapped_groups: BTreeSet<&str> = mappings.iter().map(|m| m.group.as_str()).collect();

    // Expansions of the groups that matter.
    let wanted_groups: BTreeSet<&str> = match s.scope {
        Scope::Mapped => mapped_groups.clone(),
        Scope::All => groups.keys().copied().collect(),
    };
    let mut expansion: BTreeMap<&str, BTreeSet<String>> = BTreeMap::new();
    for g in &wanted_groups {
        expansion.insert(g, expand(g, &groups, &ids));
    }

    // In scope: active directory identities that are under a mapped group (scope mapped) or all of them.
    let mut in_scope: BTreeSet<&str> = BTreeSet::new();
    match s.scope {
        Scope::All => in_scope.extend(dir.iter().filter(|(_, d)| d.id.active).map(|(k, _)| *k)),
        Scope::Mapped => {
            for g in &mapped_groups {
                for m in &expansion[g] {
                    if let Some((k, d)) = dir.get_key_value(m.as_str()) {
                        if d.id.active {
                            in_scope.insert(*k);
                        }
                    }
                }
            }
        }
    }

    let local: BTreeMap<&str, &LocalIdentity> = req.local.identities.iter().map(|l| (l.external_id.as_str(), l)).collect();
    let mut ident = IdentityChanges::default();
    // The identities that will be active and sync-managed after the plan: the only ones that get grants and groups.
    let mut managed_active: BTreeSet<&str> = BTreeSet::new();

    for id in &in_scope {
        let d = &dir[id];
        match local.get(id) {
            None => {
                ident.create.push(line(d, None, ""));
                managed_active.insert(id);
            }
            Some(l) if !l.sync_managed => {
                if s.adopt_existing {
                    ident.adopt.push(line(d, Some(&l.principal_id), ""));
                    managed_active.insert(id);
                } else {
                    skipped.push(Note { id: (*id).to_owned(), reason: "not_sync_managed".into() });
                }
            }
            Some(l) => {
                managed_active.insert(id);
                let want_user = if d.id.upn.is_empty() { &d.id.display_name } else { &d.id.upn };
                let want_email = d.id.email.clone().filter(|e| !e.is_empty());
                let changed = l.user_name != *want_user
                    || l.display_name != d.id.display_name
                    || (want_email.is_some() && l.email != want_email);
                if !l.active {
                    ident.reactivate.push(line(d, Some(&l.principal_id), ""));
                } else if changed {
                    ident.update.push(line(d, Some(&l.principal_id), ""));
                }
            }
        }
    }
    // Active directory identities not in scope are not created; an inactive one never is.
    for (id, d) in &dir {
        if !d.id.active && !local.contains_key(id) {
            skipped.push(Note { id: (*id).to_owned(), reason: "inactive_in_directory".into() });
        }
    }
    // Managed identities that leave the in-scope active set are deactivated (once).
    for l in req.local.identities.iter().filter(|l| l.sync_managed) {
        let id = l.external_id.as_str();
        if in_scope.contains(id) {
            continue;
        }
        if l.active {
            let reason = match dir.get(id) {
                None => "deleted_in_directory",
                Some(d) if !d.id.active => "disabled_in_directory",
                Some(_) => "left_mapped_groups",
            };
            ident.deactivate.push(IdentityLine {
                external_id: id.to_owned(),
                kind: l.kind,
                principal_id: Some(l.principal_id.clone()),
                user_name: l.user_name.clone(),
                display_name: l.display_name.clone(),
                email: l.email.clone(),
                reason: reason.into(),
            });
        }
    }

    // Desired grants per managed active identity: highest role per (level, target), clamped.
    type Key = (Level, String);
    let mut want: BTreeMap<&str, BTreeMap<Key, (Role, String)>> = BTreeMap::new();
    for m in &mappings {
        let role = match effective(m.level, m.role, s) {
            Ok(r) => r,
            Err(why) => {
                notes.push(Note { id: m.group.clone(), reason: why.into() });
                continue;
            }
        };
        if role != m.role {
            notes.push(Note { id: m.group.clone(), reason: format!("clamped_{:?}_to_{:?}", m.role, role).to_lowercase() });
        }
        let target = if m.level == Level::Org { String::new() } else { m.target.clone() };
        for member in &expansion[m.group.as_str()] {
            let Some(k) = managed_active.get(member.as_str()) else { continue };
            let slot = want.entry(k).or_default().entry((m.level, target.clone())).or_insert((role, m.group.clone()));
            if role > slot.0 || (role == slot.0 && m.group < slot.1) {
                *slot = (role, m.group.clone());
            }
        }
    }
    let mut have: BTreeMap<(&str, Key), Role> = BTreeMap::new();
    for g in &req.local.grants {
        have.insert((g.external_id.as_str(), (g.level, g.target.clone())), g.role);
    }
    let mut grants = GrantChanges::default();
    let mut losing: BTreeSet<&str> = BTreeSet::new();
    for (ext, per) in &want {
        for ((level, target), (role, via)) in per {
            let mk = |from| GrantLine { external_id: (*ext).to_owned(), level: *level, target: target.clone(), role: *role, from, via: via.clone() };
            match have.get(&(*ext, (*level, target.clone()))) {
                None => grants.add.push(mk(None)),
                Some(r) if r != role => grants.change.push(mk(Some(*r))),
                Some(_) => {}
            }
        }
    }
    for ((ext, (level, target)), role) in &have {
        let kept = want.get(ext).is_some_and(|p| p.contains_key(&(*level, target.clone())));
        if !kept {
            grants.remove.push(GrantLine { external_id: (*ext).to_owned(), level: *level, target: target.clone(), role: *role, from: None, via: String::new() });
            losing.insert(ext);
        }
    }
    // A role drop is a loss too, but it keeps the user: only removals and deactivations count against the cap.

    // Groups: mirrored for the wanted ones; members are the managed active identities under them.
    let lgroups: BTreeMap<&str, &LocalGroup> = req.local.groups.iter().map(|g| (g.external_id.as_str(), g)).collect();
    let mut gch = GroupChanges::default();
    for g in &wanted_groups {
        let dg = groups[g];
        let members: BTreeSet<&str> = expansion[g].iter().filter(|m| managed_active.contains(m.as_str())).map(String::as_str).collect();
        match lgroups.get(g) {
            None => {
                gch.create.push(GroupLine { external_id: (*g).to_owned(), display_name: dg.display_name.clone(), principal_id: None });
                for m in &members {
                    gch.members_add.push(MemberLine { group: (*g).to_owned(), member: (*m).to_owned() });
                }
            }
            Some(l) if !l.sync_managed => skipped.push(Note { id: (*g).to_owned(), reason: "not_sync_managed".into() }),
            Some(l) => {
                if l.display_name != dg.display_name && !dg.display_name.is_empty() {
                    gch.update.push(GroupLine { external_id: (*g).to_owned(), display_name: dg.display_name.clone(), principal_id: Some(l.principal_id.clone()) });
                }
                let cur: BTreeSet<&str> = l.members.iter().map(String::as_str).collect();
                for m in members.difference(&cur) {
                    gch.members_add.push(MemberLine { group: (*g).to_owned(), member: (*m).to_owned() });
                }
                for m in cur.difference(&members) {
                    gch.members_remove.push(MemberLine { group: (*g).to_owned(), member: (*m).to_owned() });
                }
            }
        }
    }
    for l in req.local.groups.iter().filter(|l| l.sync_managed) {
        if !wanted_groups.contains(l.external_id.as_str()) {
            gch.remove.push(GroupLine { external_id: l.external_id.clone(), display_name: l.display_name.clone(), principal_id: Some(l.principal_id.clone()) });
        }
    }

    // The cap.
    let mut removed: BTreeSet<&str> = ident.deactivate.iter().map(|d| d.external_id.as_str()).collect();
    removed.extend(losing.iter().copied().filter(|e| local.get(e).is_some_and(|l| l.active)));
    let managed = req.local.identities.iter().filter(|l| l.sync_managed).count() as u32;
    let removed_users = removed.len() as u32;
    let exceeded = removed_users > s.max_remove_count || u64::from(removed_users) * 100 > u64::from(s.max_remove_pct) * u64::from(managed.max(1));
    let blocked = if snap.users.is_empty() && snap.service_principals.is_empty() { "empty_directory" } else { "" };
    let cap = Cap {
        removed_users,
        managed_users: managed,
        limit_pct: s.max_remove_pct,
        limit_count: s.max_remove_count,
        exceeded,
        confirmed: s.confirm,
        blocked: blocked.into(),
    };
    let applyable = blocked.is_empty() && (!exceeded || s.confirm);

    let summary = Summary {
        create: ident.create.len(),
        update: ident.update.len(),
        reactivate: ident.reactivate.len(),
        adopt: ident.adopt.len(),
        deactivate: ident.deactivate.len(),
        group_create: gch.create.len(),
        group_update: gch.update.len(),
        group_remove: gch.remove.len(),
        members_add: gch.members_add.len(),
        members_remove: gch.members_remove.len(),
        grant_add: grants.add.len(),
        grant_change: grants.change.len(),
        grant_remove: grants.remove.len(),
        skipped: skipped.len(),
    };
    skipped.sort_by(|a, b| (&a.id, &a.reason).cmp(&(&b.id, &b.reason)));
    notes.sort_by(|a, b| (&a.id, &a.reason).cmp(&(&b.id, &b.reason)));
    notes.dedup();
    Plan { identities: ident, groups: gch, grants, skipped, notes, summary, cap, applyable }
}

// ---- Microsoft Graph ----

/// The hosts a provider may be read from: `(graph, token)`.
pub fn provider_hosts(provider: &str) -> Option<(&'static str, &'static str)> {
    match provider {
        "entra" => Some(("graph.microsoft.com", "login.microsoftonline.com")),
        _ => None,
    }
}

/// Whether `url` is an https URL on exactly one of the provider's two hosts (no credentials, no other port, no
/// look-alike suffix). Everything else is refused; the host still applies the install's own outbound check.
pub fn url_allowed(provider: &str, url: &str) -> bool {
    let Some((a, b)) = provider_hosts(provider) else { return false };
    let Some(rest) = url.strip_prefix("https://") else { return false };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') || authority.contains('\\') {
        return false;
    }
    let host = authority.strip_suffix(":443").unwrap_or(authority).to_ascii_lowercase();
    host == a || host == b
}

fn identity_json(v: &Value, id: &str, upn_key: &str) -> Value {
    let mail = text(v, "mail");
    // accountEnabled is absent when the app lacks the permission to read it: treated as enabled only when the key is missing.
    let active = v.get("accountEnabled").and_then(Value::as_bool).unwrap_or(true);
    json!({"id": id, "upn": text(v, upn_key), "email": if mail.is_empty() { Value::Null } else { Value::String(mail) },
           "display_name": text(v, "displayName"), "active": active})
}

fn text(v: &Value, k: &str) -> String {
    v.get(k).and_then(Value::as_str).unwrap_or("").to_owned()
}

/// Normalises one page of Microsoft Graph `value` items. `what` is `users`, `groups`, `service_principals` or
/// `members` (items of `/groups/{id}/transitiveMembers`). Returns the normalised items and, for members, the ids by
/// kind. An item without an id is dropped and counted.
pub fn graph_page(what: &str, value: &[Value]) -> Option<Value> {
    let mut dropped = 0usize;
    let out = match what {
        "users" | "service_principals" => {
            let items: Vec<Value> = value
                .iter()
                .filter_map(|v| {
                    let id = text(v, "id");
                    if id.is_empty() {
                        dropped += 1;
                        return None;
                    }
                    Some(identity_json(v, &id, if what == "users" { "userPrincipalName" } else { "appId" }))
                })
                .collect();
            json!({"items": items, "dropped": dropped})
        }
        "groups" => {
            let items: Vec<Value> = value
                .iter()
                .filter_map(|v| {
                    let id = text(v, "id");
                    if id.is_empty() {
                        dropped += 1;
                        return None;
                    }
                    Some(json!({"id": id, "display_name": text(v, "displayName")}))
                })
                .collect();
            json!({"items": items, "dropped": dropped})
        }
        "members" => {
            let mut users = Vec::new();
            let mut sps = Vec::new();
            let mut user_items = Vec::new();
            let mut sp_items = Vec::new();
            let mut groups = Vec::new();
            for v in value {
                let id = text(v, "id");
                if id.is_empty() {
                    dropped += 1;
                    continue;
                }
                match text(v, "@odata.type").as_str() {
                    "#microsoft.graph.user" => {
                        user_items.push(identity_json(v, &id, "userPrincipalName"));
                        users.push(id);
                    }
                    "#microsoft.graph.servicePrincipal" => {
                        sp_items.push(identity_json(v, &id, "appId"));
                        sps.push(id);
                    }
                    "#microsoft.graph.group" => groups.push(id),
                    _ => {}
                }
            }
            json!({"users": users, "service_principals": sps, "groups": groups, "user_items": user_items,
                   "sp_items": sp_items, "dropped": dropped})
        }
        _ => return None,
    };
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn user(id: &str, active: bool) -> DirIdentity {
        DirIdentity { id: id.into(), upn: format!("{id}@x.test"), email: Some(format!("{id}@x.test")), display_name: id.to_uppercase(), active }
    }
    fn grp(id: &str, members: &[&str]) -> DirGroup {
        DirGroup { id: id.into(), display_name: format!("g-{id}"), members: members.iter().map(|m| (*m).into()).collect() }
    }
    fn map(group: &str, level: Level, target: &str, role: Role) -> Mapping {
        Mapping { group: group.into(), level, target: target.into(), role }
    }
    fn req(users: &[(&str, bool)], groups: Vec<DirGroup>, mappings: Vec<Mapping>) -> PlanRequest {
        PlanRequest {
            snapshot: Snapshot { users: users.iter().map(|(i, a)| user(i, *a)).collect(), groups, service_principals: vec![] },
            local: Local::default(),
            mappings,
            settings: Settings { ceiling: Role::Admin, ..Settings::default() },
        }
    }

    fn sync(r: &mut PlanRequest) {
        let p = plan(r);
        apply(r, &p);
    }

    /// Applies a plan to the local state the way the host does, to test idempotency.
    fn apply(r: &mut PlanRequest, p: &Plan) {
        for c in p.identities.create.iter().chain(&p.identities.adopt) {
            if let Some(l) = r.local.identities.iter_mut().find(|l| l.external_id == c.external_id) {
                l.sync_managed = true;
            } else {
                r.local.identities.push(LocalIdentity { external_id: c.external_id.clone(), principal_id: format!("p-{}", c.external_id), kind: c.kind, active: true, sync_managed: true, user_name: c.user_name.clone(), display_name: c.display_name.clone(), email: c.email.clone() });
            }
        }
        for u in p.identities.update.iter().chain(&p.identities.reactivate) {
            let l = r.local.identities.iter_mut().find(|l| l.external_id == u.external_id).unwrap();
            l.user_name = u.user_name.clone();
            l.display_name = u.display_name.clone();
            l.email = u.email.clone().or(l.email.clone());
            l.active = true;
        }
        for d in &p.identities.deactivate {
            r.local.identities.iter_mut().find(|l| l.external_id == d.external_id).unwrap().active = false;
        }
        for g in &p.groups.create {
            r.local.groups.push(LocalGroup { external_id: g.external_id.clone(), principal_id: format!("g-{}", g.external_id), sync_managed: true, display_name: g.display_name.clone(), members: vec![] });
        }
        for g in &p.groups.update {
            r.local.groups.iter_mut().find(|l| l.external_id == g.external_id).unwrap().display_name = g.display_name.clone();
        }
        for g in &p.groups.remove {
            r.local.groups.retain(|l| l.external_id != g.external_id);
        }
        for m in &p.groups.members_add {
            r.local.groups.iter_mut().find(|l| l.external_id == m.group).unwrap().members.push(m.member.clone());
        }
        for m in &p.groups.members_remove {
            r.local.groups.iter_mut().find(|l| l.external_id == m.group).unwrap().members.retain(|x| *x != m.member);
        }
        for g in p.grants.add.iter().chain(&p.grants.change) {
            r.local.grants.retain(|l| !(l.external_id == g.external_id && l.level == g.level && l.target == g.target));
            r.local.grants.push(LocalGrant { external_id: g.external_id.clone(), level: g.level, target: g.target.clone(), role: g.role });
        }
        for g in &p.grants.remove {
            r.local.grants.retain(|l| !(l.external_id == g.external_id && l.level == g.level && l.target == g.target));
        }
    }

    #[test]
    fn creates_members_of_mapped_groups_with_their_grants() {
        let r = req(&[("a", true), ("b", true), ("c", true)], vec![grp("g1", &["a", "b"])], vec![map("g1", Level::Workspace, "ws1", Role::Operator)]);
        let p = plan(&r);
        assert_eq!(p.summary.create, 2, "c is not in a mapped group");
        assert_eq!(p.summary.grant_add, 2);
        assert_eq!(p.summary.group_create, 1);
        assert_eq!(p.summary.members_add, 2);
        assert!(p.applyable);
    }

    #[test]
    fn nested_groups_expand_and_cycles_end() {
        let groups = vec![grp("top", &["a", "mid"]), grp("mid", &["b", "bottom"]), grp("bottom", &["c", "top"])];
        let r = req(&[("a", true), ("b", true), ("c", true)], groups, vec![map("top", Level::Workspace, "ws", Role::Viewer)]);
        let p = plan(&r);
        assert_eq!(p.summary.create, 3);
        assert_eq!(p.summary.grant_add, 3);
        let mut self_loop = req(&[("a", true)], vec![grp("g", &["g", "a"])], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        assert_eq!(plan(&self_loop).summary.create, 1);
        self_loop.settings.scope = Scope::All;
        assert_eq!(plan(&self_loop).summary.create, 1);
    }

    #[test]
    fn highest_role_wins_per_target_and_via_is_the_lowest_group() {
        let r = req(&[("a", true)], vec![grp("g1", &["a"]), grp("g2", &["a"]), grp("g3", &["a"])],
            vec![map("g2", Level::Workspace, "ws", Role::Operator), map("g1", Level::Workspace, "ws", Role::Viewer), map("g3", Level::Workspace, "ws", Role::Operator)]);
        let p = plan(&r);
        assert_eq!(p.grants.add.len(), 1);
        assert_eq!(p.grants.add[0].role, Role::Operator);
        assert_eq!(p.grants.add[0].via, "g2");
    }

    #[test]
    fn ceiling_and_org_admin_rules_clamp_and_say_so() {
        let mut r = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Org, "", Role::Admin)]);
        r.settings.ceiling = Role::Admin;
        let p = plan(&r);
        assert_eq!(p.grants.add[0].role, Role::Operator, "org admin needs allow_org_admin");
        assert!(p.notes.iter().any(|n| n.reason == "clamped_admin_to_operator"));
        r.settings.allow_org_admin = true;
        assert_eq!(plan(&r).grants.add[0].role, Role::Admin);
        r.settings.ceiling = Role::Operator;
        assert_eq!(plan(&r).grants.add[0].role, Role::Operator, "the ceiling still caps it");
        let mut w = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Workspace, "ws", Role::Admin)]);
        w.settings.ceiling = Role::Viewer;
        assert_eq!(plan(&w).grants.add[0].role, Role::Viewer);
    }

    #[test]
    fn department_level_knows_admin_and_viewer_only() {
        let mut r = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Department, "d1", Role::Operator)]);
        assert!(plan(&r).notes.iter().any(|n| n.reason == "department_has_admin_and_viewer_only"));
        assert!(plan(&r).grants.add.is_empty());
        r.mappings = vec![map("g", Level::Department, "d1", Role::Admin)];
        r.settings.ceiling = Role::Operator;
        let p = plan(&r);
        assert!(p.grants.add.is_empty(), "clamped to operator, which is not a department role");
        assert!(p.notes.iter().any(|n| n.reason == "clamped_below_department_roles"));
    }

    #[test]
    fn non_managed_identities_are_skipped_unless_adopted() {
        let mut r = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        r.local.identities.push(LocalIdentity { external_id: "a".into(), principal_id: "scim-a".into(), kind: Kind::User, active: true, sync_managed: false, user_name: "a@x.test".into(), display_name: "A".into(), email: None });
        let p = plan(&r);
        assert_eq!(p.summary.create + p.summary.adopt + p.summary.grant_add, 0);
        assert_eq!(p.skipped, vec![Note { id: "a".into(), reason: "not_sync_managed".into() }]);
        r.settings.adopt_existing = true;
        let p = plan(&r);
        assert_eq!(p.summary.adopt, 1);
        assert_eq!(p.summary.grant_add, 1);
    }

    #[test]
    fn leavers_are_deactivated_with_a_reason_and_lose_grants() {
        let mut r = req(&[("a", true), ("b", true)], vec![grp("g", &["a", "b"])], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        let first = plan(&r);
        apply(&mut r, &first);
        r.snapshot.users[1].active = false; // b disabled in the directory
        r.snapshot.users.retain(|u| u.id != "a"); // a deleted
        r.snapshot.users.push(user("z", true));
        r.snapshot.groups[0].members.push("z".into());
        let p = plan(&r);
        let why: Vec<_> = p.identities.deactivate.iter().map(|d| (d.external_id.as_str(), d.reason.as_str())).collect();
        assert_eq!(why, vec![("a", "deleted_in_directory"), ("b", "disabled_in_directory")]);
        assert_eq!(p.summary.grant_remove, 2);
        assert_eq!(p.cap.removed_users, 2, "counted once each");
        let mut r2 = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        sync(&mut r2);
        r2.mappings.clear(); // a leaves every mapped group
        let p = plan(&r2);
        assert_eq!(p.identities.deactivate[0].reason, "left_mapped_groups");
    }

    #[test]
    fn same_snapshot_twice_is_an_empty_second_plan() {
        let mut r = req(&[("a", true), ("b", true), ("c", false)], vec![grp("g1", &["a", "g2"]), grp("g2", &["b", "c"])],
            vec![map("g1", Level::Workspace, "ws", Role::Operator), map("g2", Level::Org, "", Role::Viewer), map("g2", Level::Department, "d", Role::Viewer)]);
        r.settings.scope = Scope::Mapped;
        let first = plan(&r);
        assert!(!first.is_empty());
        apply(&mut r, &first);
        let second = plan(&r);
        assert!(second.is_empty(), "{second:?}");
        assert_eq!(plan(&r), second, "deterministic");
    }

    #[test]
    fn a_rename_and_a_reactivation_are_updates() {
        let mut r = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        sync(&mut r);
        r.snapshot.users[0].display_name = "New Name".into();
        r.snapshot.groups[0].display_name = "renamed".into();
        let p = plan(&r);
        assert_eq!((p.summary.update, p.summary.group_update), (1, 1));
        apply(&mut r, &p);
        r.local.identities[0].active = false;
        assert_eq!(plan(&r).summary.reactivate, 1);
    }

    #[test]
    fn the_cap_trips_over_percent_and_over_count_and_confirm_lifts_it() {
        let ids: Vec<String> = (0..10).map(|i| format!("u{i}")).collect();
        let members: Vec<&str> = ids.iter().map(String::as_str).collect();
        let users: Vec<(&str, bool)> = members.iter().map(|m| (*m, true)).collect();
        let mut r = req(&users, vec![grp("g", &members)], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        sync(&mut r);
        // 2 of 10 leave: exactly 20 percent, allowed.
        r.snapshot.groups[0].members.retain(|m| m != "u0" && m != "u1");
        let p = plan(&r);
        assert_eq!(p.cap.removed_users, 2);
        assert!(!p.cap.exceeded && p.applyable);
        // 3 of 10: 30 percent, refused until confirmed.
        r.snapshot.groups[0].members.retain(|m| m != "u2");
        let p = plan(&r);
        assert!(p.cap.exceeded && !p.applyable);
        r.settings.confirm = true;
        assert!(plan(&r).applyable);
        // count limit: 26 of 200 is 13 percent but over 25.
        let big: Vec<String> = (0..200).map(|i| format!("v{i}")).collect();
        let bm: Vec<&str> = big.iter().map(String::as_str).collect();
        let bu: Vec<(&str, bool)> = bm.iter().map(|m| (*m, true)).collect();
        let mut b = req(&bu, vec![grp("g", &bm)], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        sync(&mut b);
        let mut c = b.clone();
        b.snapshot.groups[0].members.truncate(174);
        assert_eq!(plan(&b).cap.removed_users, 26);
        assert!(plan(&b).cap.exceeded);
        c.snapshot.groups[0].members.truncate(175);
        assert!(!plan(&c).cap.exceeded);
    }

    #[test]
    fn an_empty_directory_is_never_applyable() {
        let mut r = req(&[("a", true)], vec![grp("g", &["a"])], vec![map("g", Level::Workspace, "ws", Role::Viewer)]);
        sync(&mut r);
        r.snapshot = Snapshot::default();
        r.settings.confirm = true;
        let p = plan(&r);
        assert_eq!(p.cap.blocked, "empty_directory");
        assert!(!p.applyable);
    }

    #[test]
    fn service_principals_and_scope_all() {
        let mut r = req(&[("a", true)], vec![], vec![]);
        r.snapshot.service_principals.push(user("sp1", true));
        assert_eq!(plan(&r).summary.create, 0, "mapped scope with no mapping creates nobody");
        r.settings.scope = Scope::All;
        let p = plan(&r);
        assert_eq!(p.summary.create, 2);
        assert!(p.identities.create.iter().any(|c| c.kind == Kind::ServicePrincipal));
    }

    #[test]
    fn a_mapping_to_a_missing_group_is_a_note_not_a_failure() {
        let r = req(&[("a", true)], vec![], vec![map("nope", Level::Org, "", Role::Viewer), map("", Level::Org, "", Role::Viewer), map("x", Level::Workspace, "", Role::Viewer)]);
        let p = plan(&r);
        let reasons: BTreeSet<_> = p.notes.iter().map(|n| n.reason.as_str()).collect();
        assert!(reasons.contains("mapped_group_not_in_directory") && reasons.contains("mapping_without_group") && reasons.contains("mapping_without_target"));
    }

    #[test]
    fn only_the_providers_two_hosts_are_allowed() {
        for ok in ["https://graph.microsoft.com/v1.0/users", "https://login.microsoftonline.com/t/oauth2/v2.0/token", "https://GRAPH.microsoft.com:443/v1.0/groups?$top=5"] {
            assert!(url_allowed("entra", ok), "{ok}");
        }
        for bad in ["http://graph.microsoft.com/v1.0", "https://graph.microsoft.com.evil.test/", "https://evil.test/graph.microsoft.com", "https://user@evil.test/", "https://graph.microsoft.com:8443/x", "https://127.0.0.1/", "https://graph.microsoft.us/", ""] {
            assert!(!url_allowed("entra", bad), "{bad}");
        }
        assert!(!url_allowed("okta", "https://graph.microsoft.com/"));
    }

    #[test]
    fn graph_pages_normalise() {
        let users = graph_page("users", &[json!({"id": "1", "userPrincipalName": "a@x", "mail": "a@x", "displayName": "A", "accountEnabled": false}), json!({"displayName": "no id"})]).unwrap();
        assert_eq!(users["items"][0]["active"], false);
        assert_eq!(users["dropped"], 1);
        let m = graph_page("members", &[json!({"id": "u", "@odata.type": "#microsoft.graph.user"}), json!({"id": "g", "@odata.type": "#microsoft.graph.group"}), json!({"id": "d", "@odata.type": "#microsoft.graph.device"})]).unwrap();
        assert_eq!(m["users"], json!(["u"]));
        assert_eq!(m["groups"], json!(["g"]));
        assert!(graph_page("nonsense", &[]).is_none());
    }

    #[test]
    fn the_ops_answer_at_contract_7_only() {
        let q = r#"{"v":7,"op":"dirsync_plan","snapshot":{"users":[{"id":"a"}],"groups":[{"id":"g","members":["a"]}]},"mappings":[{"group":"g","level":"workspace","target":"w","role":"viewer"}]}"#;
        let got: Value = serde_json::from_str(&crate::api::handle(q)).unwrap();
        assert_eq!(got["ok"], true);
        assert_eq!(got["summary"]["create"], 1);
        assert_eq!(got["applyable"], true);
        let old = q.replace("\"v\":7", "\"v\":6");
        assert_eq!(crate::api::handle(&old), r#"{"error":"unknown_op","ok":false}"#);
        let bad = q.replace("\"snapshot\"", "\"snap\"");
        assert_eq!(crate::api::handle(&bad), r#"{"error":"invalid_request","ok":false}"#);
        let url = crate::api::handle(r#"{"v":7,"op":"dirsync_url","provider":"entra","url":"https://graph.microsoft.com/v1.0/users"}"#);
        assert!(url.contains("\"allowed\":true"));
    }
}
