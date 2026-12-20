//! Workspace roles and workspace lifecycle rules (access plan, phase B). The host reads rows and sends the facts; every
//! decision is here. JSON in, JSON out through [`handle`] (reached by `effective_access::handle` for the `ws_*` ops):
//!
//! - `ws_role_set`: `{org_role, ws_role}`; `org_role` is the person's org role, `null` for a principal that has none
//!   (a group or a service principal: uncapped). The answer `{ok, allowed, ws_role, cap, reason?}` carries the role
//!   normalized (`user` reads as `operator`), the cap the org role sets and, when refused, `above_org_role`.
//! - `ws_member_change`: `{admins, target, new_role}`; `admins` are the ids holding an admin row now, `new_role` is
//!   `null` for a removal. Removing or demoting the last admin is refused: `last_workspace_admin`.
//! - `ws_transfer`: `{admins, actor, actor_org_role, target, target_org_role}`; the target becomes admin (so the
//!   target's org role must allow it) and the actor, when one of the admins, gives the role up to `operator` (or less
//!   when its own org role caps it).
//! - `ws_members_view`: `{admins, members: [{principal, org_role, ws_role}]}`: per member the role as stored, the
//!   cap, whether the stored role is above it, the options a role dropdown offers (each allowed or refused with its
//!   reason) and `locked` (`last_workspace_admin`) when the member is the last admin.
//! - `ws_delete_check`: `{workspace, name, status, confirm}`: only an archived workspace, never the default one,
//!   and only when the typed name equals the workspace's name.
use crate::principal::WsRole;
use serde::Deserialize;
use serde_json::{json, Value};

/// The refusal for a role above the org role.
pub const ABOVE_ORG_ROLE: &str = "above_org_role";
/// The refusal for removing or demoting the last workspace admin.
pub const LAST_ADMIN: &str = "last_workspace_admin";
/// The default workspace, which can never be deleted.
pub const WS_DEFAULT: &str = "ws_default";

/// The strongest workspace role an org role allows: `admin` any, `operator` at most operator, anything else
/// (`viewer`, `pusher`, `custodian`, unknown, empty) at most viewer.
pub fn cap_for(org_role: &str) -> WsRole {
    match org_role {
        "admin" => WsRole::Admin,
        "operator" => WsRole::Operator,
        _ => WsRole::Viewer,
    }
}

/// `role` under the cap of `org_role`; `None` org role is uncapped. Returns `(role after cap, was capped)`.
pub fn capped(org_role: Option<&str>, role: WsRole) -> (WsRole, bool) {
    match org_role {
        None => (role, false),
        Some(o) => {
            let cap = cap_for(o);
            if role > cap {
                (cap, true)
            } else {
                (role, false)
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RoleSet {
    #[serde(default)]
    org_role: Option<String>,
    ws_role: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MemberChange {
    #[serde(default)]
    admins: Vec<String>,
    target: String,
    #[serde(default)]
    new_role: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Transfer {
    #[serde(default)]
    admins: Vec<String>,
    #[serde(default)]
    actor: String,
    #[serde(default)]
    actor_org_role: Option<String>,
    target: String,
    #[serde(default)]
    target_org_role: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DeleteCheck {
    workspace: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    status: String,
    #[serde(default)]
    confirm: String,
    /// Applications the workspace still has (their identities and their delegations are configuration that a delete
    /// would have to remove; they are removed first, on purpose).
    #[serde(default)]
    applications: u64,
    /// Delegation rows (revoked ones too: rows are never deleted) that name the workspace.
    #[serde(default)]
    delegations: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ViewMember {
    principal: String,
    #[serde(default)]
    org_role: Option<String>,
    #[serde(default)]
    ws_role: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MembersView {
    #[serde(default)]
    admins: Vec<String>,
    #[serde(default)]
    members: Vec<ViewMember>,
}

/// The roles a dropdown offers, strongest first.
pub const OPTIONS: [WsRole; 3] = [WsRole::Admin, WsRole::Operator, WsRole::Viewer];

fn members_view(v: MembersView) -> Value {
    let rows: Vec<Value> = v
        .members
        .iter()
        .map(|m| {
            let stored = WsRole::parse(&m.ws_role).unwrap_or(WsRole::Viewer);
            let cap = m.org_role.as_deref().map(cap_for);
            let (eff, over) = capped(m.org_role.as_deref(), stored);
            let options: Vec<Value> = OPTIONS
                .iter()
                .map(|&o| {
                    let (_, no) = capped(m.org_role.as_deref(), o);
                    if no {
                        json!({"role": o.as_str(), "allowed": false, "reason": ABOVE_ORG_ROLE})
                    } else {
                        json!({"role": o.as_str(), "allowed": true})
                    }
                })
                .collect();
            let last = stored == WsRole::Admin
                && v.admins.iter().any(|a| a == &m.principal)
                && !v.admins.iter().any(|a| a != &m.principal);
            json!({
                "principal": m.principal, "ws_role": stored.as_str(), "effective_role": eff.as_str(),
                "capped": over, "cap": cap.map(WsRole::as_str), "options": options,
                "locked": if last { json!(LAST_ADMIN) } else { Value::Null },
            })
        })
        .collect();
    json!({"ok": true, "members": rows})
}

fn bad(code: &str) -> Value {
    json!({"ok": false, "error": code})
}

fn role_set(r: RoleSet) -> Value {
    let Some(role) = WsRole::parse(&r.ws_role) else { return bad("invalid_ws_role") };
    let cap = r.org_role.as_deref().map(cap_for);
    let (eff, over) = capped(r.org_role.as_deref(), role);
    let mut out = json!({"ok": true, "allowed": !over, "ws_role": role.as_str(), "cap": cap.map(WsRole::as_str)});
    if over {
        out["reason"] = json!(ABOVE_ORG_ROLE);
        out["capped_to"] = json!(eff.as_str());
    }
    out
}

fn member_change(c: MemberChange) -> Value {
    let keeps_admin = match c.new_role.as_deref() {
        None => false,
        Some(r) => match WsRole::parse(r) {
            Some(r) => r == WsRole::Admin,
            None => return bad("invalid_ws_role"),
        },
    };
    let is_admin = c.admins.iter().any(|a| a == &c.target);
    let others = c.admins.iter().any(|a| a != &c.target);
    if is_admin && !keeps_admin && !others {
        return json!({"ok": true, "allowed": false, "reason": LAST_ADMIN});
    }
    json!({"ok": true, "allowed": true})
}

fn transfer(t: Transfer) -> Value {
    if t.target == t.actor {
        return json!({"ok": true, "allowed": false, "reason": "same_principal"});
    }
    let (_, over) = capped(t.target_org_role.as_deref(), WsRole::Admin);
    if over {
        return json!({"ok": true, "allowed": false, "reason": ABOVE_ORG_ROLE,
                      "cap": t.target_org_role.as_deref().map(|o| cap_for(o).as_str())});
    }
    let demote = if !t.actor.is_empty() && t.admins.iter().any(|a| a == &t.actor) {
        let (to, _) = capped(t.actor_org_role.as_deref(), WsRole::Operator);
        json!({"principal": t.actor, "ws_role": to.as_str()})
    } else {
        Value::Null
    };
    json!({"ok": true, "allowed": true, "promote": {"principal": t.target, "ws_role": "admin"}, "demote": demote})
}

fn delete_check(d: DeleteCheck) -> Value {
    let reason = if d.workspace == WS_DEFAULT {
        Some("default_workspace")
    } else if d.status != "archived" {
        Some("not_archived")
    } else if d.confirm.is_empty() || d.confirm != d.name {
        Some("confirm_mismatch")
    } else if d.applications > 0 {
        Some("has_applications")
    } else if d.delegations > 0 {
        Some("has_delegations")
    } else {
        None
    };
    match reason {
        Some(r) => json!({"ok": true, "allowed": false, "reason": r}),
        None => json!({"ok": true, "allowed": true}),
    }
}

/// Answers one `ws_*` op (`v["op"]`).
pub fn handle(mut v: Value) -> Value {
    // `op` is the one field the typed requests do not take
    let op = v.get("op").and_then(Value::as_str).unwrap_or("").to_string();
    if let Some(o) = v.as_object_mut() {
        o.remove("op");
    }
    macro_rules! run {
        ($t:ty, $f:expr) => {
            match serde_json::from_value::<$t>(v) {
                Ok(x) => $f(x),
                Err(_) => bad("invalid_request"),
            }
        };
    }
    match op.as_str() {
        "ws_role_set" => run!(RoleSet, role_set),
        "ws_member_change" => run!(MemberChange, member_change),
        "ws_transfer" => run!(Transfer, transfer),
        "ws_members_view" => run!(MembersView, members_view),
        "ws_delete_check" => run!(DeleteCheck, delete_check),
        _ => bad("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(v: Value) -> Value {
        handle(v)
    }

    #[test]
    fn the_cap_follows_the_org_role() {
        for (org, role, allowed) in [
            ("admin", "admin", true),
            ("admin", "viewer", true),
            ("operator", "admin", false),
            ("operator", "operator", true),
            ("operator", "viewer", true),
            ("viewer", "operator", false),
            ("viewer", "viewer", true),
            ("viewer", "admin", false),
            ("", "operator", false),
            ("pusher", "admin", false),
        ] {
            let out = run(json!({"op": "ws_role_set", "org_role": org, "ws_role": role}));
            assert_eq!(out["allowed"], json!(allowed), "{org} {role}: {out}");
            if !allowed {
                assert_eq!(out["reason"], json!("above_org_role"));
            }
        }
    }

    #[test]
    fn a_principal_without_an_org_role_is_uncapped_and_user_reads_as_operator() {
        let out = run(json!({"op": "ws_role_set", "org_role": null, "ws_role": "admin"}));
        assert_eq!(out["allowed"], json!(true));
        let out = run(json!({"op": "ws_role_set", "org_role": "operator", "ws_role": "user"}));
        assert_eq!((out["allowed"].clone(), out["ws_role"].clone()), (json!(true), json!("operator")));
        assert_eq!(run(json!({"op": "ws_role_set", "ws_role": "root"}))["error"], json!("invalid_ws_role"));
    }

    #[test]
    fn the_last_admin_cannot_be_removed_or_demoted() {
        let c = |admins: Value, target: &str, new_role: Value| {
            run(json!({"op": "ws_member_change", "admins": admins, "target": target, "new_role": new_role}))
        };
        assert_eq!(c(json!(["a"]), "a", Value::Null)["reason"], json!("last_workspace_admin"));
        assert_eq!(c(json!(["a"]), "a", json!("operator"))["reason"], json!("last_workspace_admin"));
        assert_eq!(c(json!(["a"]), "a", json!("user"))["allowed"], json!(false));
        assert_eq!(c(json!(["a"]), "a", json!("admin"))["allowed"], json!(true));
        assert_eq!(c(json!(["a", "b"]), "a", Value::Null)["allowed"], json!(true));
        assert_eq!(c(json!(["a"]), "b", Value::Null)["allowed"], json!(true), "a non-admin goes freely");
        assert_eq!(c(json!([]), "b", json!("viewer"))["allowed"], json!(true));
    }

    #[test]
    fn a_transfer_promotes_the_target_and_demotes_the_actor_admin() {
        let out = run(json!({"op": "ws_transfer", "admins": ["me"], "actor": "me", "actor_org_role": "admin",
                             "target": "you", "target_org_role": "admin"}));
        assert_eq!(out["allowed"], json!(true));
        assert_eq!(out["promote"], json!({"principal": "you", "ws_role": "admin"}));
        assert_eq!(out["demote"], json!({"principal": "me", "ws_role": "operator"}));
        // an org admin who is not a workspace admin demotes nobody
        let out = run(json!({"op": "ws_transfer", "admins": ["me"], "actor": "boss", "target": "you",
                             "target_org_role": "admin"}));
        assert_eq!(out["demote"], Value::Null);
        // an actor capped to viewer drops to viewer
        let out = run(json!({"op": "ws_transfer", "admins": ["me"], "actor": "me", "actor_org_role": "viewer",
                             "target": "you", "target_org_role": "admin"}));
        assert_eq!(out["demote"]["ws_role"], json!("viewer"));
    }

    #[test]
    fn a_transfer_to_a_person_below_admin_or_to_oneself_is_refused() {
        let out = run(json!({"op": "ws_transfer", "actor": "me", "target": "you", "target_org_role": "operator"}));
        assert_eq!(out["reason"], json!("above_org_role"));
        let out = run(json!({"op": "ws_transfer", "actor": "me", "target": "me", "target_org_role": "admin"}));
        assert_eq!(out["reason"], json!("same_principal"));
    }

    #[test]
    fn a_delete_needs_an_archived_non_default_workspace_and_its_typed_name() {
        let d = |ws: &str, status: &str, confirm: &str| {
            run(json!({"op": "ws_delete_check", "workspace": ws, "name": "Finance", "status": status,
                       "confirm": confirm}))
        };
        assert_eq!(d("ws_default", "archived", "Finance")["reason"], json!("default_workspace"));
        assert_eq!(d("ws_fin", "active", "Finance")["reason"], json!("not_archived"));
        assert_eq!(d("ws_fin", "disabled", "Finance")["reason"], json!("not_archived"));
        assert_eq!(d("ws_fin", "archived", "finance")["reason"], json!("confirm_mismatch"));
        assert_eq!(d("ws_fin", "archived", "")["reason"], json!("confirm_mismatch"));
        assert_eq!(d("ws_fin", "archived", "Finance")["allowed"], json!(true));
        let with = |apps: u64, dels: u64| {
            run(json!({"op": "ws_delete_check", "workspace": "ws_fin", "name": "Finance", "status": "archived",
                       "confirm": "Finance", "applications": apps, "delegations": dels}))
        };
        assert_eq!(with(2, 0)["reason"], json!("has_applications"));
        assert_eq!(with(0, 1)["reason"], json!("has_delegations"));
    }

    #[test]
    fn the_members_view_offers_options_with_reasons_and_locks_the_last_admin() {
        let out = run(json!({"op": "ws_members_view", "admins": ["a"], "members": [
            {"principal": "a", "org_role": "admin", "ws_role": "admin"},
            {"principal": "b", "org_role": "viewer", "ws_role": "admin"},
            {"principal": "g", "ws_role": "user"}]}));
        let m = out["members"].as_array().unwrap();
        assert_eq!(m[0]["locked"], json!("last_workspace_admin"));
        assert_eq!(m[0]["options"].as_array().unwrap().iter().filter(|o| o["allowed"] == json!(true)).count(), 3);
        assert_eq!((m[1]["capped"].clone(), m[1]["effective_role"].clone()), (json!(true), json!("viewer")));
        assert_eq!(m[1]["options"][0], json!({"role": "admin", "allowed": false, "reason": "above_org_role"}));
        assert_eq!(m[1]["options"][1]["reason"], json!("above_org_role"));
        assert_eq!(m[1]["options"][2]["allowed"], json!(true));
        assert_eq!((m[2]["cap"].clone(), m[2]["ws_role"].clone()), (Value::Null, json!("operator")));
    }

    #[test]
    fn bad_input_is_an_error() {
        assert_eq!(run(json!({"op": "ws_nope"}))["ok"], json!(false));
        assert_eq!(run(json!({"op": "ws_transfer", "extra": 1, "target": "x"}))["ok"], json!(false));
    }
}
