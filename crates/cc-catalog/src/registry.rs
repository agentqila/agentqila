//! Registry authorisation: who may submit, approve, revoke and manage rules for registrations (slice 8, part B).
//!
//! This is the same single policy engine as [`crate::decide`], one more family of actions, with one rule per
//! sentence:
//!
//! - A principal may do a `registry.*` action at a scope (an asset, namespace, catalog or organization) only if an
//!   **allow** grant of that action reaches the scope through the hierarchy (asset, namespace, catalog, org; a grant
//!   on a node covers everything below it), held by the principal or by one of its groups. The org `admin` role holds
//!   all four actions in its own organization without an explicit grant.
//! - **Deny wins**: a deny grant anywhere on the lineage beats every allow. Narrowest-outward only decides which
//!   allow is reported as the source.
//! - An allow or deny grant may carry `environments`. A conditioned allow applies only when the request names an
//!   environment in that list (a request with no environment fails closed); a conditioned deny applies unless the
//!   request names an environment outside its list. A caller that is itself bound to an environment
//!   (`actor.environment`) cannot act on an asset of another environment (a staging caller cannot approve prod).
//! - **Cross-organisation is never decided here as one key**: an actor whose organization is not the scope's
//!   organization is refused (`cross_org_requires_two_key` for approve). [`may_cross_org`] answers the two-key case: each
//!   organization needs its own distinct approver who holds the key in that organization; it names the missing key.
//! - **Separation of duties** (submitter and owner may not approve their own) is the approvals engine's rule, not
//!   decided here. This module only answers "may this principal approve at this scope".
//! - [`approver_candidates`] lists who holds `registry.approve` at a scope, narrowest level first: the facts the
//!   engine's approver groups and group members are built from.
//!
//! The actor's organization, role and groups are facts the **host** reads from its authenticated session; this module
//! trusts them and never reads them from a request body. No I/O. Everything fails closed.
use crate::access::role_ceiling;
use crate::hierarchy::{Hierarchy, Node};
use crate::mode::InstallMode;
use crate::scope::{is_asset_id, Kind};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The registry actions decided here by [`may`].
pub const ACTIONS: [&str; 4] = [
    "registry.submit",
    "registry.approve",
    "registry.revoke",
    "registry.manage_rules",
];
/// The two-key action, decided by [`may_cross_org`].
pub const CROSS_ORG: &str = "registry.approve_cross_org";
/// The newest request version.
pub const VERSION: u16 = 1;
/// The largest request accepted, in bytes.
pub const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;
const ENVIRONMENTS: [&str; 3] = ["dev", "staging", "prod"];

/// Allow or deny.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Effect {
    /// Gives the action. The default.
    #[default]
    Allow,
    /// Removes the action, beating every allow.
    Deny,
}

/// Whether a grant is held by a person or a group.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HolderKind {
    /// A principal (user, service principal). The default.
    #[default]
    User,
    /// A group.
    Group,
}

/// One registry grant: an action on a node (and below), held by a principal or group, optionally per environment.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RegGrant {
    /// The principal id or group id.
    pub holder: String,
    /// Person or group.
    #[serde(default)]
    pub holder_kind: HolderKind,
    /// A registry action id.
    pub action: String,
    /// The node (or asset) id the grant is on.
    pub scope: String,
    /// Allow or deny.
    #[serde(default)]
    pub effect: Effect,
    /// The environments (`dev`, `staging`, `prod`) the grant is limited to; empty: all.
    #[serde(default)]
    pub environments: Vec<String>,
}

/// The acting principal, as the host's authenticated session says.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Actor {
    /// Who.
    #[serde(default)]
    pub sub: String,
    /// The dashboard role.
    #[serde(default)]
    pub role: String,
    /// The organization the session belongs to (a node id of kind org).
    #[serde(default)]
    pub org: String,
    /// The groups it belongs to.
    #[serde(default)]
    pub groups: Vec<String>,
    /// The environment the caller is bound to, when it is (a staging service, say).
    #[serde(default)]
    pub environment: Option<String>,
}

/// An org admin, for [`approver_candidates`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Admin {
    /// The principal.
    pub sub: String,
    /// The organization it administers.
    pub org: String,
}

/// A group membership.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Member {
    /// The group id.
    pub group: String,
    /// The member's principal id.
    pub member: String,
}

/// The decision for one actor, action and scope.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Verdict {
    /// Allowed or not.
    pub allowed: bool,
    /// The reason code.
    pub reason: &'static str,
    /// The node the deciding grant is on (allowed through a grant).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_scope: Option<String>,
    /// The group the deciding grant was held through.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub via: Option<String>,
}

fn deny(reason: &'static str) -> Verdict {
    Verdict { allowed: false, reason, source_scope: None, via: None }
}

fn env_valid(e: &str) -> bool {
    ENVIRONMENTS.contains(&e)
}

fn holds(g: &RegGrant, a: &Actor) -> bool {
    match g.holder_kind {
        HolderKind::User => !a.sub.is_empty() && g.holder == a.sub,
        HolderKind::Group => a.groups.iter().any(|x| *x == g.holder),
    }
}

/// Does a conditioned allow apply to `env`? Unconditioned: always; conditioned: only a named, listed environment.
fn allow_applies(g: &RegGrant, env: Option<&str>) -> bool {
    g.environments.is_empty() || env.is_some_and(|e| g.environments.iter().any(|x| x == e))
}

/// Does a conditioned deny apply to `env`? Fails closed: an unnamed environment is hit by every conditioned deny.
fn deny_applies(g: &RegGrant, env: Option<&str>) -> bool {
    g.environments.is_empty() || env.is_none_or(|e| g.environments.iter().any(|x| x == e))
}

/// Everything [`may`] reads.
pub struct Facts<'a> {
    /// The install mode.
    pub mode: InstallMode,
    /// The scope's lineage, nearest first, organization last (empty: unknown scope).
    pub lineage: &'a [String],
    /// The asset or node environment, when the request names one.
    pub environment: Option<&'a str>,
    /// All registry grants.
    pub grants: &'a [RegGrant],
}

/// May `actor` do the registry `action` at the scope whose lineage is in `facts`?
pub fn may(action: &str, actor: &Actor, facts: &Facts) -> Verdict {
    if !ACTIONS.contains(&action) {
        return deny("unknown_action");
    }
    let Some(ceiling) = role_ceiling(&actor.role) else {
        return deny("no_role");
    };
    if let Some(e) = facts.environment {
        if !env_valid(e) {
            return deny("invalid_environment");
        }
    }
    if let (Some(c), Some(e)) = (actor.environment.as_deref(), facts.environment) {
        if c != e {
            return deny("environment_mismatch");
        }
    }
    if facts.mode == InstallMode::Local {
        let need = if action == "registry.submit" {
            crate::access::Privilege::Content
        } else {
            crate::access::Privilege::Manage
        };
        return if ceiling >= need {
            Verdict { allowed: true, reason: "local_mode", source_scope: None, via: None }
        } else {
            deny("insufficient")
        };
    }
    let Some(org) = facts.lineage.last() else {
        return deny("unknown_scope");
    };
    if actor.org != *org {
        return deny(if action == "registry.approve" { "cross_org_requires_two_key" } else { "other_org" });
    }
    let mine = || {
        facts
            .grants
            .iter()
            .filter(|g| g.action == action && holds(g, actor))
            .filter(|g| facts.lineage.iter().any(|l| *l == g.scope))
    };
    if mine().any(|g| g.effect == Effect::Deny && deny_applies(g, facts.environment)) {
        return deny("deny_grant");
    }
    let best = mine()
        .filter(|g| g.effect == Effect::Allow && allow_applies(g, facts.environment))
        .min_by_key(|g| facts.lineage.iter().position(|l| *l == g.scope));
    if let Some(g) = best {
        return Verdict {
            allowed: true,
            reason: "grant",
            source_scope: Some(g.scope.clone()),
            via: (g.holder_kind == HolderKind::Group).then(|| g.holder.clone()),
        };
    }
    if actor.role == "admin" {
        return Verdict { allowed: true, reason: "role_admin", source_scope: Some(org.clone()), via: None };
    }
    if mine().any(|g| g.effect == Effect::Allow) {
        return deny("environment_not_granted");
    }
    deny("no_grant")
}

/// One key of a cross-organisation approval.
pub struct Key<'a> {
    /// The organization the key belongs to.
    pub org: &'a str,
    /// The scope in that organization.
    pub lineage: Vec<String>,
    /// The principal holding the key.
    pub actor: &'a Actor,
}

/// The two-key answer: every organization has its own approver, and they are two different principals.
pub fn may_cross_org(keys: &[Key], mode: InstallMode, environment: Option<&str>, grants: &[RegGrant]) -> Value {
    let orgs: BTreeSet<&str> = keys.iter().map(|k| k.org).collect();
    if keys.len() != 2 || orgs.len() != 2 {
        return json!({"allowed": false, "reason": "two_keys_required", "action": CROSS_ORG, "missing": []});
    }
    let mut missing = vec![];
    let mut rows = vec![];
    for k in keys {
        let in_org = k.lineage.last().is_some_and(|o| o == k.org);
        let v = if in_org {
            let f = Facts { mode, lineage: &k.lineage, environment, grants };
            // each key is that organization's own approval: the approver acts inside their own organization
            may("registry.approve", k.actor, &f)
        } else {
            deny("scope_not_in_org")
        };
        if !v.allowed {
            missing.push(k.org.to_string());
        }
        rows.push(json!({"org": k.org, "sub": k.actor.sub, "held": v.allowed, "reason": v.reason}));
    }
    if missing.is_empty() && keys[0].actor.sub == keys[1].actor.sub {
        missing.push(keys[1].org.to_string());
        rows[1]["held"] = json!(false);
        rows[1]["reason"] = json!("same_principal_both_keys");
    }
    let allowed = missing.is_empty();
    json!({
        "allowed": allowed,
        "reason": if allowed { "two_keys_present" } else { "key_missing" },
        "action": CROSS_ORG,
        "missing": missing,
        "keys": rows,
    })
}

/// Who holds `registry.approve` at a scope.
pub fn approver_candidates(
    lineage: &[String],
    environment: Option<&str>,
    grants: &[RegGrant],
    admins: &[Admin],
    members: &[Member],
) -> Value {
    let act = "registry.approve";
    let relevant = |g: &&RegGrant| g.action == act && lineage.iter().any(|l| *l == g.scope);
    let denied: Vec<&RegGrant> = grants
        .iter()
        .filter(relevant)
        .filter(|g| g.effect == Effect::Deny && deny_applies(g, environment))
        .collect();
    let denied_users: BTreeSet<&str> =
        denied.iter().filter(|g| g.holder_kind == HolderKind::User).map(|g| g.holder.as_str()).collect();
    let denied_groups: BTreeSet<&str> =
        denied.iter().filter(|g| g.holder_kind == HolderKind::Group).map(|g| g.holder.as_str()).collect();
    let mut levels = vec![];
    let mut all_groups = BTreeSet::new();
    let mut all_users = BTreeSet::new();
    for scope in lineage {
        let at: Vec<&RegGrant> = grants
            .iter()
            .filter(relevant)
            .filter(|g| &g.scope == scope && g.effect == Effect::Allow && allow_applies(g, environment))
            .collect();
        let groups: BTreeSet<&str> = at
            .iter()
            .filter(|g| g.holder_kind == HolderKind::Group && !denied_groups.contains(g.holder.as_str()))
            .map(|g| g.holder.as_str())
            .collect();
        let users: BTreeSet<&str> = at
            .iter()
            .filter(|g| g.holder_kind == HolderKind::User && !denied_users.contains(g.holder.as_str()))
            .map(|g| g.holder.as_str())
            .collect();
        all_groups.extend(groups.iter().copied());
        all_users.extend(users.iter().copied());
        levels.push((scope.as_str(), groups, users));
    }
    let org = lineage.last().map(String::as_str).unwrap_or("");
    let admin_subs: BTreeSet<&str> = admins
        .iter()
        .filter(|a| a.org == org && !org.is_empty() && !denied_users.contains(a.sub.as_str()))
        .map(|a| a.sub.as_str())
        .collect();
    let mut group_members: BTreeMap<&str, BTreeSet<&str>> = BTreeMap::new();
    for g in &all_groups {
        let ms = members
            .iter()
            .filter(|m| m.group == *g && !denied_users.contains(m.member.as_str()))
            .map(|m| m.member.as_str())
            .collect();
        group_members.insert(g, ms);
    }
    let level_rows: Vec<Value> = levels
        .iter()
        .map(|(s, g, u)| json!({"scope": s, "groups": g, "principals": u}))
        .collect();
    let default_level = levels
        .iter()
        .find(|(_, g, u)| {
            g.iter().any(|x| group_members.get(x).is_some_and(|m| !m.is_empty())) || !u.is_empty()
        })
        .map(|(s, _, _)| *s)
        .or(if admin_subs.is_empty() { None } else { Some("org_admins") });
    json!({
        "org": org,
        "levels": level_rows,
        "groups": all_groups,
        "principals": all_users,
        "admins": admin_subs,
        "group_members": group_members,
        "default_level": default_level,
    })
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct KeyIn {
    org: String,
    scope: String,
    actor: Actor,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    v: u16,
    op: String,
    #[serde(default)]
    mode: Option<InstallMode>,
    #[serde(default)]
    nodes: Vec<Node>,
    #[serde(default)]
    grants: Vec<RegGrant>,
    #[serde(default)]
    admins: Vec<Admin>,
    #[serde(default)]
    memberships: Vec<Member>,
    #[serde(default)]
    action: String,
    #[serde(default)]
    actor: Actor,
    #[serde(default)]
    scope: String,
    /// For an asset scope: the namespace the asset lives in.
    #[serde(default)]
    asset_namespace: Option<String>,
    #[serde(default)]
    environment: Option<String>,
    #[serde(default)]
    keys: Vec<KeyIn>,
}

fn lineage_of(h: &Hierarchy, scope: &str, asset_ns: Option<&str>) -> Vec<String> {
    if is_asset_id(scope) {
        let Some(ns) = asset_ns else { return vec![] };
        if h.kind(ns) != Some(Kind::Namespace) {
            return vec![];
        }
        let mut v = vec![scope.to_string()];
        v.extend(h.lineage(ns).into_iter().map(str::to_string));
        v
    } else {
        h.lineage(scope).into_iter().map(str::to_string).collect()
    }
}

/// JSON in, JSON out for every binding. Request `{"v": 1, "op": "may" | "may_cross_org" | "approver_candidates" |
/// "actions", "mode", "nodes": [Node], "grants": [RegGrant], "actor": Actor, "action", "scope", "asset_namespace"?,
/// "environment"?}`; `may_cross_org` takes `"keys": [{"org", "scope", "actor"}]`; `approver_candidates` also takes
/// `"admins": [{"sub", "org"}]` and `"memberships": [{"group", "member"}]`. A missing mode is shared. Never panics
/// on any input; an error is a denial for the caller.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return err("too_large");
    }
    let Ok(req) = serde_json::from_str::<Request>(request) else {
        return err("invalid_request");
    };
    if req.v != VERSION {
        return err("unsupported_version");
    }
    if req.op == "actions" {
        return json!({"ok": true, "actions": ACTIONS, "cross_org": CROSS_ORG}).to_string();
    }
    let mode = req.mode.unwrap_or(InstallMode::Shared);
    let h = match Hierarchy::build(req.nodes) {
        Ok(h) => h,
        Err(e) => return err(e.code()),
    };
    if req.environment.as_deref().is_some_and(|e| !env_valid(e)) {
        return json!({"ok": true, "allowed": false, "reason": "invalid_environment"}).to_string();
    }
    let env = req.environment.as_deref();
    let with = |mut v: Value| {
        v["ok"] = json!(true);
        v.to_string()
    };
    match req.op.as_str() {
        "may" => {
            let lineage = lineage_of(&h, &req.scope, req.asset_namespace.as_deref());
            let f = Facts { mode, lineage: &lineage, environment: env, grants: &req.grants };
            let v = may(&req.action, &req.actor, &f);
            with(json!({"allowed": v.allowed, "reason": v.reason, "source_scope": v.source_scope, "via": v.via, "action": req.action}))
        }
        "may_cross_org" => {
            let keys: Vec<Key> = req
                .keys
                .iter()
                .map(|k| Key {
                    org: &k.org,
                    lineage: lineage_of(&h, &k.scope, req.asset_namespace.as_deref()),
                    actor: &k.actor,
                })
                .collect();
            with(may_cross_org(&keys, mode, env, &req.grants))
        }
        "approver_candidates" => {
            let lineage = lineage_of(&h, &req.scope, req.asset_namespace.as_deref());
            if lineage.is_empty() {
                return json!({"ok": true, "error": null, "org": "", "levels": [], "groups": [], "principals": [], "admins": [], "group_members": {}, "default_level": null, "reason": "unknown_scope"}).to_string();
            }
            with(approver_candidates(&lineage, env, &req.grants, &req.admins, &req.memberships))
        }
        _ => err("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn nodes() -> Vec<Node> {
        let n = |id: &str, p: Option<&str>| Node { id: id.into(), parent: p.map(Into::into), name: id.into() };
        vec![
            n("org_a", None),
            n("cat_a", Some("org_a")),
            n("ns_a", Some("cat_a")),
            n("ns_b", Some("cat_a")),
            n("org_b", None),
            n("cat_b", Some("org_b")),
            n("ns_x", Some("cat_b")),
        ]
    }
    fn lin(id: &str) -> Vec<String> {
        Hierarchy::build(nodes()).unwrap().lineage(id).into_iter().map(str::to_string).collect()
    }
    fn actor(sub: &str, role: &str, org: &str, groups: &[&str]) -> Actor {
        Actor { sub: sub.into(), role: role.into(), org: org.into(), groups: groups.iter().map(|s| s.to_string()).collect(), environment: None }
    }
    fn g(holder: &str, kind: HolderKind, action: &str, scope: &str, effect: Effect, envs: &[&str]) -> RegGrant {
        RegGrant { holder: holder.into(), holder_kind: kind, action: action.into(), scope: scope.into(), effect, environments: envs.iter().map(|s| s.to_string()).collect() }
    }
    fn ask(action: &str, a: &Actor, scope: &str, env: Option<&str>, grants: &[RegGrant]) -> Verdict {
        let l = lin(scope);
        may(action, a, &Facts { mode: InstallMode::Shared, lineage: &l, environment: env, grants })
    }
    const U: HolderKind = HolderKind::User;
    const G: HolderKind = HolderKind::Group;
    const A: &str = "registry.approve";

    #[test]
    fn table_of_decisions() {
        let alice = actor("alice", "operator", "org_a", &["grp_rev"]);
        let viewer = actor("vic", "viewer", "org_a", &[]);
        let admin = actor("root", "admin", "org_a", &[]);
        let nobody = actor("x", "nobody", "org_a", &[]);
        let grants = vec![
            g("alice", U, A, "cat_a", Effect::Allow, &[]),
            g("grp_rev", G, A, "ns_b", Effect::Allow, &[]),
            g("vic", U, "registry.submit", "ns_a", Effect::Allow, &[]),
        ];
        // (who, action, scope, expected allowed, reason)
        let rows: Vec<(&Actor, &str, &str, bool, &str)> = vec![
            (&alice, A, "ns_a", true, "grant"),                 // catalog grant reaches a namespace below
            (&alice, A, "cat_a", true, "grant"),
            (&alice, A, "org_a", false, "no_grant"),            // grants never flow upward
            (&alice, "registry.revoke", "ns_a", false, "no_grant"), // one action does not imply another
            (&viewer, A, "ns_a", false, "no_grant"),            // a viewer holds nothing without a grant
            (&viewer, "registry.submit", "ns_a", true, "grant"),
            (&viewer, "registry.submit", "ns_b", false, "no_grant"),
            (&admin, A, "ns_a", true, "role_admin"),
            (&admin, "registry.manage_rules", "org_a", true, "role_admin"),
            (&alice, A, "ns_x", false, "cross_org_requires_two_key"),
            (&admin, A, "ns_x", false, "cross_org_requires_two_key"), // an admin of another org is not an approver here
            (&admin, "registry.submit", "ns_x", false, "other_org"),
            (&alice, A, "ns_missing", false, "unknown_scope"),
            (&alice, "registry.nonsense", "ns_a", false, "unknown_action"),
            (&nobody, A, "ns_a", false, "no_role"),
        ];
        for (a, act, scope, allowed, reason) in rows {
            let v = ask(act, a, scope, None, &grants);
            assert_eq!((v.allowed, v.reason), (allowed, reason), "{} {} at {}", a.sub, act, scope);
        }
        // group grants count, and name the group
        let m = actor("mia", "operator", "org_a", &["grp_rev"]);
        let v = ask(A, &m, "ns_b", None, &grants);
        assert_eq!((v.allowed, v.via.as_deref(), v.source_scope.as_deref()), (true, Some("grp_rev"), Some("ns_b")));
        assert!(!ask(A, &m, "ns_a", None, &grants).allowed);
    }

    #[test]
    fn deny_wins_at_any_level_and_for_group_or_person() {
        let alice = actor("alice", "operator", "org_a", &["grp_rev"]);
        for deny_scope in ["org_a", "cat_a", "ns_a"] {
            for (holder, kind) in [("alice", U), ("grp_rev", G)] {
                let grants = vec![
                    g("alice", U, A, "ns_a", Effect::Allow, &[]),
                    g(holder, kind, A, deny_scope, Effect::Deny, &[]),
                ];
                let v = ask(A, &alice, "ns_a", None, &grants);
                assert_eq!((v.allowed, v.reason), (false, "deny_grant"), "{deny_scope} {holder}");
            }
        }
        // a deny on a sibling namespace does not touch ns_a
        let grants = vec![g("alice", U, A, "cat_a", Effect::Allow, &[]), g("alice", U, A, "ns_b", Effect::Deny, &[])];
        assert!(ask(A, &alice, "ns_a", None, &grants).allowed);
        assert!(!ask(A, &alice, "ns_b", None, &grants).allowed);
        // a deny beats the admin role too
        let admin = actor("root", "admin", "org_a", &[]);
        assert!(!ask(A, &admin, "ns_a", None, &[g("root", U, A, "ns_a", Effect::Deny, &[])]).allowed);
    }

    #[test]
    fn narrowest_grant_is_the_reported_source() {
        let a = actor("alice", "operator", "org_a", &["grp_rev"]);
        let grants = vec![g("alice", U, A, "org_a", Effect::Allow, &[]), g("grp_rev", G, A, "ns_a", Effect::Allow, &[])];
        let v = ask(A, &a, "ns_a", None, &grants);
        assert_eq!((v.source_scope.as_deref(), v.via.as_deref()), (Some("ns_a"), Some("grp_rev")));
    }

    #[test]
    fn asset_scope_reaches_through_its_namespace() {
        let h = Hierarchy::build(nodes()).unwrap();
        let l = lineage_of(&h, "asset_1", Some("ns_a"));
        assert_eq!(l, vec!["asset_1", "ns_a", "cat_a", "org_a"]);
        let a = actor("alice", "operator", "org_a", &[]);
        let grants = vec![g("alice", U, A, "asset_1", Effect::Allow, &[])];
        let f = |l: &[String]| may(A, &a, &Facts { mode: InstallMode::Shared, lineage: l, environment: None, grants: &grants });
        assert!(f(&l).allowed);
        assert!(!f(&lineage_of(&h, "asset_2", Some("ns_a"))).allowed, "an asset grant is for that asset only");
        assert!(!f(&lineage_of(&h, "ns_a", None)).allowed, "and not for its namespace");
        assert!(lineage_of(&h, "asset_1", None).is_empty());
    }

    #[test]
    fn environment_conditions() {
        let alice = actor("alice", "operator", "org_a", &[]);
        let grants = vec![g("alice", U, A, "cat_a", Effect::Allow, &["staging", "dev"])];
        let r = |env: Option<&str>| ask(A, &alice, "ns_a", env, &grants);
        assert!(r(Some("staging")).allowed);
        assert!(r(Some("dev")).allowed);
        assert_eq!((r(Some("prod")).allowed, r(Some("prod")).reason), (false, "environment_not_granted"));
        assert_eq!(r(None).reason, "environment_not_granted", "no environment named: a conditioned grant fails closed");
        assert_eq!(r(Some("qa")).reason, "invalid_environment");
        // an unconditioned grant covers every environment
        let any = vec![g("alice", U, A, "cat_a", Effect::Allow, &[])];
        assert!(ask(A, &alice, "ns_a", Some("prod"), &any).allowed);
        assert!(ask(A, &alice, "ns_a", None, &any).allowed);
        // a conditioned deny: prod only
        let d = vec![g("alice", U, A, "cat_a", Effect::Allow, &[]), g("alice", U, A, "ns_a", Effect::Deny, &["prod"])];
        assert!(!ask(A, &alice, "ns_a", Some("prod"), &d).allowed);
        assert!(ask(A, &alice, "ns_a", Some("staging"), &d).allowed);
        assert!(!ask(A, &alice, "ns_a", None, &d).allowed, "an unnamed environment is hit by a conditioned deny");
        // a caller bound to staging cannot approve a prod asset, whatever it holds
        let mut staging = actor("root", "admin", "org_a", &[]);
        staging.environment = Some("staging".into());
        assert_eq!(ask(A, &staging, "ns_a", Some("prod"), &[]).reason, "environment_mismatch");
        assert!(ask(A, &staging, "ns_a", Some("staging"), &[]).allowed);
        assert!(ask(A, &staging, "ns_a", None, &[]).allowed);
    }

    #[test]
    fn local_mode_follows_the_role_ceiling() {
        let f = |role: &str, act: &str| {
            may(act, &actor("me", role, "", &[]), &Facts { mode: InstallMode::Local, lineage: &[], environment: None, grants: &[] })
        };
        assert!(f("admin", A).allowed && f("admin", "registry.manage_rules").allowed);
        assert!(f("operator", "registry.submit").allowed && !f("operator", A).allowed);
        assert!(!f("viewer", "registry.submit").allowed);
        assert!(!f("nobody", "registry.submit").allowed);
    }

    #[test]
    fn two_key_needs_both_orgs_and_names_the_missing_one() {
        let ka = actor("ann", "operator", "org_a", &[]);
        let kb = actor("bob", "operator", "org_b", &[]);
        let grants = vec![g("ann", U, A, "cat_a", Effect::Allow, &[]), g("bob", U, A, "cat_b", Effect::Allow, &[])];
        let run = |keys: Vec<Key>, grants: &[RegGrant]| may_cross_org(&keys, InstallMode::Shared, Some("prod"), grants);
        let key = |org: &'static str, scope: &str, a: &'static Actor| Key { org, lineage: lin(scope), actor: a };
        let (ka, kb) = (Box::leak(Box::new(ka)), Box::leak(Box::new(kb)));
        let both = run(vec![key("org_a", "ns_a", ka), key("org_b", "ns_x", kb)], &grants);
        assert_eq!((both["allowed"].clone(), both["reason"].clone()), (json!(true), json!("two_keys_present")));
        // org B's key missing
        let only_a = run(vec![key("org_a", "ns_a", ka), key("org_b", "ns_x", kb)], &grants[..1]);
        assert_eq!((only_a["allowed"].clone(), only_a["missing"].clone()), (json!(false), json!(["org_b"])));
        // org A's key missing
        let only_b = run(vec![key("org_a", "ns_a", ka), key("org_b", "ns_x", kb)], &grants[1..]);
        assert_eq!(only_b["missing"], json!(["org_a"]));
        // an actor of org A cannot supply org B's key
        let wrong = run(vec![key("org_a", "ns_a", ka), key("org_b", "ns_x", ka)], &grants);
        assert_eq!(wrong["missing"], json!(["org_b"]));
        // one person cannot be both keys
        let both_orgs = Box::leak(Box::new(actor("ann", "operator", "org_b", &[])));
        let g2 = vec![g("ann", U, A, "cat_a", Effect::Allow, &[]), g("ann", U, A, "cat_b", Effect::Allow, &[])];
        let same = run(vec![key("org_a", "ns_a", ka), key("org_b", "ns_x", both_orgs)], &g2);
        assert_eq!((same["allowed"].clone(), same["keys"][1]["reason"].clone()), (json!(false), json!("same_principal_both_keys")));
        // not two organizations
        assert_eq!(run(vec![key("org_a", "ns_a", ka)], &grants)["reason"], json!("two_keys_required"));
        assert_eq!(run(vec![key("org_a", "ns_a", ka), key("org_a", "ns_b", ka)], &grants)["reason"], json!("two_keys_required"));
        // a scope that is not in the named org
        let off = run(vec![key("org_a", "ns_x", ka), key("org_b", "ns_x", kb)], &grants);
        assert_eq!(off["missing"], json!(["org_a"]));
        // the environment condition applies to each key
        let cond = vec![g("ann", U, A, "cat_a", Effect::Allow, &["staging"]), g("bob", U, A, "cat_b", Effect::Allow, &[])];
        let c = run(vec![key("org_a", "ns_a", ka), key("org_b", "ns_x", kb)], &cond);
        assert_eq!(c["missing"], json!(["org_a"]));
    }

    #[test]
    fn candidates_are_listed_narrowest_first_minus_the_denied() {
        let grants = vec![
            g("grp_ns", G, A, "ns_a", Effect::Allow, &[]),
            g("grp_cat", G, A, "cat_a", Effect::Allow, &[]),
            g("pat", U, A, "cat_a", Effect::Allow, &[]),
            g("grp_prod", G, A, "org_a", Effect::Allow, &["prod"]),
            g("zed", U, A, "ns_a", Effect::Deny, &[]),
            g("grp_other", G, A, "ns_b", Effect::Allow, &[]),
        ];
        let members = vec![
            Member { group: "grp_ns".into(), member: "ann".into() },
            Member { group: "grp_ns".into(), member: "zed".into() },
            Member { group: "grp_cat".into(), member: "cy".into() },
        ];
        let admins = vec![Admin { sub: "root".into(), org: "org_a".into() }, Admin { sub: "boss".into(), org: "org_b".into() }];
        let r = approver_candidates(&lin("ns_a"), Some("staging"), &grants, &admins, &members);
        assert_eq!(r["levels"][0]["scope"], json!("ns_a"));
        assert_eq!(r["levels"][0]["groups"], json!(["grp_ns"]));
        assert_eq!(r["levels"][1]["groups"], json!(["grp_cat"]));
        assert_eq!(r["levels"][1]["principals"], json!(["pat"]));
        assert_eq!(r["groups"], json!(["grp_cat", "grp_ns"]), "the prod-only group is not an approver for staging; the sibling's is not in the lineage");
        assert_eq!(r["group_members"]["grp_ns"], json!(["ann"]), "a denied member is removed");
        assert_eq!(r["admins"], json!(["root"]), "only the scope's org admins");
        assert_eq!(r["default_level"], json!("ns_a"));
        let prod = approver_candidates(&lin("ns_a"), Some("prod"), &grants, &admins, &members);
        assert_eq!(prod["groups"], json!(["grp_cat", "grp_ns", "grp_prod"]));
        // an empty namespace group falls through to the next level that has someone
        let only_empty = approver_candidates(&lin("ns_a"), None, &[g("grp_e", G, A, "ns_a", Effect::Allow, &[]), g("pat", U, A, "cat_a", Effect::Allow, &[])], &[], &[]);
        assert_eq!(only_empty["default_level"], json!("cat_a"));
        let none = approver_candidates(&lin("ns_a"), None, &[], &[], &[]);
        assert_eq!(none["default_level"], Value::Null);
        // every listed principal also passes `may` at that scope (candidates and decide agree)
        let c = actor("pat", "operator", "org_a", &[]);
        assert!(ask(A, &c, "ns_a", Some("staging"), &grants).allowed);
    }

    #[test]
    fn json_entry_fails_closed() {
        let r = |s: &str| -> Value { serde_json::from_str(&handle(s)).unwrap() };
        assert_eq!(r("{"), json!({"ok": false, "error": "invalid_request"}));
        assert_eq!(r(r#"{"v":2,"op":"may"}"#)["error"], json!("unsupported_version"));
        assert_eq!(r(r#"{"v":1,"op":"zzz"}"#)["error"], json!("unknown_op"));
        assert_eq!(r(r#"{"v":1,"op":"may","extra":1}"#)["error"], json!("invalid_request"));
        let nodes = serde_json::to_string(&nodes()).unwrap();
        let req = format!(
            r#"{{"v":1,"op":"may","nodes":{nodes},"action":"registry.approve","scope":"ns_a","actor":{{"sub":"al","role":"operator","org":"org_a"}},"grants":[{{"holder":"al","action":"registry.approve","scope":"cat_a"}}]}}"#
        );
        let v = r(&req);
        assert_eq!((v["ok"].clone(), v["allowed"].clone(), v["reason"].clone()), (json!(true), json!(true), json!("grant")));
        let bad_env = req.replace(r#""scope":"ns_a""#, r#""scope":"ns_a","environment":"qa""#);
        assert_eq!(r(&bad_env)["allowed"], json!(false));
        assert_eq!(r(r#"{"v":1,"op":"actions"}"#)["actions"].as_array().unwrap().len(), 4);
    }

    /// Deterministic generator (xorshift), so the property runs the same everywhere.
    struct Rng(u64);
    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }
        fn pick<'a, T>(&mut self, xs: &'a [T]) -> &'a T {
            &xs[(self.next() % xs.len() as u64) as usize]
        }
    }

    #[test]
    fn properties_over_generated_grants() {
        let scopes = ["org_a", "cat_a", "ns_a", "ns_b", "org_b", "cat_b", "ns_x"];
        let envs = [None, Some("dev"), Some("staging"), Some("prod")];
        let holders = [("alice", U), ("bob", U), ("grp_rev", G), ("grp_x", G)];
        let mut rng = Rng(0x9e3779b97f4a7c15);
        for _ in 0..5000 {
            let n = (rng.next() % 7) as usize;
            let grants: Vec<RegGrant> = (0..n)
                .map(|_| {
                    let (h, k) = *rng.pick(&holders);
                    let envs: Vec<&str> = match rng.next() % 3 {
                        0 => vec![],
                        1 => vec![*rng.pick(&["dev", "staging", "prod"])],
                        _ => vec!["staging", "prod"],
                    };
                    let eff = if rng.next() % 3 == 0 { Effect::Deny } else { Effect::Allow };
                    g(h, k, A, rng.pick(&scopes), eff, &envs)
                })
                .collect();
            let a = actor("alice", ["operator", "viewer", "admin"][(rng.next() % 3) as usize], "org_a", &["grp_rev"]);
            let scope = *rng.pick(&scopes);
            let env = *rng.pick(&envs);
            let v = ask(A, &a, scope, env, &grants);
            let l = lin(scope);
            let mine: Vec<&RegGrant> = grants.iter().filter(|x| holds(x, &a) && l.contains(&x.scope)).collect();
            // deny wins: any applicable deny on the lineage means no
            if mine.iter().any(|x| x.effect == Effect::Deny && deny_applies(x, env)) {
                assert!(!v.allowed, "deny must win: {grants:?} {scope} {env:?}");
            }
            // no grant and not admin: never allowed; never for another org's scope
            if !mine.iter().any(|x| x.effect == Effect::Allow) && a.role != "admin" {
                assert!(!v.allowed);
            }
            if l.last().map(String::as_str) != Some("org_a") {
                assert!(!v.allowed, "cross-org is never a single key");
            }
            // the reported source is a grant on the lineage and the narrowest applicable allow
            if v.allowed && v.reason == "grant" {
                let src = v.source_scope.unwrap();
                let pos = |s: &str| l.iter().position(|x| x == s).unwrap();
                let best = mine.iter().filter(|x| x.effect == Effect::Allow && allow_applies(x, env)).map(|x| pos(&x.scope)).min().unwrap();
                assert_eq!(pos(&src), best);
            }
            // a caller bound to another environment never acts on this one
            if let Some(e) = env {
                let mut b = a.clone();
                b.environment = Some(if e == "prod" { "staging".into() } else { "prod".into() });
                assert!(!ask(A, &b, scope, env, &grants).allowed);
            }
            // candidates agree with decide for a user holder
            let cands = approver_candidates(&l, env, &grants, &[], &[]);
            let listed = cands["principals"].as_array().unwrap().iter().any(|p| p == "alice");
            let direct = grants.iter().any(|x| x.holder == "alice" && x.holder_kind == U && x.effect == Effect::Allow && l.contains(&x.scope) && allow_applies(x, env));
            let denied = grants.iter().any(|x| x.holder == "alice" && x.holder_kind == U && x.effect == Effect::Deny && l.contains(&x.scope) && deny_applies(x, env));
            assert_eq!(listed, direct && !denied);
        }
    }
}
