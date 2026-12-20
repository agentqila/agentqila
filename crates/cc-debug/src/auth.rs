//! Who may do what with the debugger. The permission is an ordinary C3 privilege decided by `cc-catalog`
//! (`ws_decide` for a run's namespace, `decide` for the organization); nothing here compares a role string except
//! through `cc_catalog::access::role_ceiling`.
//!
//! - list paused (metadata): `read`; with content: `content`; anything that changes flow (breakpoints, continue, step,
//!   reject, stop, clear_stop): `manage`.
//! - A run's namespace is checked in the caller's workspace (membership, binding cap, role ceiling, grants). A target
//!   without a namespace (an `all` or `agent` break, a run no one assigned) is checked on the organization.
//! - The run's owner passes the need on its own run when the owner's role ceiling is at least `operator`: the ceiling
//!   still applies, so a read-only person (or an agent acting for one) never controls a run.
//! - A delegation chain passes only if every link does.
use cc_catalog::access::role_ceiling;
use cc_catalog::{decide, ws_decide, InstallMode, Kind, Principal2, Privilege, Snapshot, ORG_DEFAULT};
use serde::{Deserialize, Serialize};

/// What the caller wants to do.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DebugAction {
    /// List held requests (metadata only).
    ReadPaused,
    /// List held requests with their recorded content.
    ReadContent,
    /// Change flow: breakpoints, continue, step, reject, stop, clear_stop.
    Change,
}

impl DebugAction {
    /// The registered action id (`cc_catalog::actions`).
    pub fn action_id(self) -> &'static str {
        match self {
            DebugAction::ReadPaused => "run.debug.list",
            DebugAction::ReadContent => "run.debug.list_content",
            DebugAction::Change => "run.debug.control",
        }
    }

    /// The privilege the action needs: what the action registry says (an unregistered id would need the most).
    pub fn needs(self) -> Privilege {
        cc_catalog::actions::action(self.action_id()).and_then(|a| a.need).unwrap_or(Privilege::Manage)
    }
}

/// One question for [`authorize`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuthRequest {
    /// What for.
    pub action: DebugAction,
    /// The workspace the request is in.
    #[serde(default)]
    pub workspace: String,
    /// The namespace of the run; absent: the organization is asked.
    #[serde(default)]
    pub namespace: Option<String>,
    /// The run's owner (principal id).
    #[serde(default)]
    pub owner: Option<String>,
    /// The delegation chain, origin first.
    pub chain: Vec<Principal2>,
}

/// The answer.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct AuthDecision {
    /// Allowed or not.
    pub allowed: bool,
    /// `owner`, `local_mode`, `org_admin`, `role_admin`, `grant` when allowed; `no_chain`, `invalid_chain`, or the
    /// `cc-catalog` denial (`no_grant`, `insufficient`, `capped`, `not_member`, ...) when denied.
    pub reason: String,
    /// The privilege the action needed.
    pub needs: Privilege,
    /// The first link that was denied.
    pub chain_failed: Option<usize>,
}

fn org_id(snap: &Snapshot) -> String {
    let h = snap.hierarchy();
    h.ids().find(|id| h.kind(id) == Some(Kind::Org)).unwrap_or(ORG_DEFAULT).to_string()
}

/// Decides whether every link of the chain may do the action.
pub fn authorize(snap: &Snapshot, req: &AuthRequest) -> AuthDecision {
    let needs = req.action.needs();
    let deny = |reason: &str, at: Option<usize>| AuthDecision { allowed: false, reason: reason.to_string(), needs, chain_failed: at };
    if req.chain.is_empty() {
        return deny("no_chain", None);
    }
    if cc_catalog::validate_chain(&req.chain).is_err() {
        return deny("invalid_chain", None);
    }
    let (mode, h) = (snap.mode(), snap.hierarchy());
    let org = org_id(snap);
    let mut last = "grant".to_string();
    for (i, link) in req.chain.iter().enumerate() {
        let is_owner = req.owner.as_deref().is_some_and(|o| !o.is_empty() && o == link.sub);
        let member = mode == InstallMode::Local || link.role == "admin" || link.is_member(&req.workspace);
        if is_owner && member && role_ceiling(&link.role).is_some_and(|c| c >= Privilege::Content) {
            last = "owner".into();
            continue;
        }
        let (allowed, reason) = match req.namespace.as_deref().filter(|n| !n.is_empty()) {
            Some(ns) => {
                let d = ws_decide(mode, h, snap.workspaces(), &req.workspace, ns, needs, std::slice::from_ref(link));
                (d.allowed, d.reason)
            }
            None => {
                let d = decide(mode, h, &link.as_v1(), &org, needs);
                (d.allowed, d.reason)
            }
        };
        if !allowed {
            return deny(reason, Some(i));
        }
        last = reason.to_string();
    }
    AuthDecision { allowed: true, reason: last, needs, chain_failed: None }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    const NODES: &str = r#"[{"id":"org_default","name":"Acme"},{"id":"cat_legacy","parent":"org_default","name":"Legacy"},{"id":"ns_unassigned","parent":"cat_legacy","name":"Unassigned"},{"id":"cat_finance","parent":"org_default","name":"Finance"},{"id":"ns_payroll","parent":"cat_finance","name":"Payroll"},{"id":"cat_support","parent":"org_default","name":"Support"},{"id":"ns_tier1","parent":"cat_support","name":"Tier 1"}]"#;
    const WS: &str = r#"{"workspaces":[{"id":"ws_fin","name":"Finance"},{"id":"ws_sup","name":"Support"}],"bindings":[{"workspace":"ws_fin","catalog":"cat_finance"},{"workspace":"ws_sup","catalog":"cat_support"}]}"#;

    fn shared() -> Snapshot {
        Snapshot::from_parts("shared", NODES, WS, 1).unwrap()
    }

    fn person(sub: &str, role: &str, grant: Option<(&str, &str)>) -> Value {
        let grants: Vec<Value> = grant.into_iter().map(|(s, p)| json!({"scope": s, "privilege": p})).collect();
        json!({"sub": sub, "role": role, "grants": grants, "memberships": [{"workspace": "ws_fin"}]})
    }

    fn ask(snap: &Snapshot, action: DebugAction, ns: Option<&str>, owner: Option<&str>, chain: Vec<Value>) -> AuthDecision {
        let req: AuthRequest = serde_json::from_value(json!({
            "action": action, "workspace": "ws_fin", "namespace": ns, "owner": owner, "chain": chain
        }))
        .unwrap();
        authorize(snap, &req)
    }

    #[test]
    fn an_operator_manage_grant_is_capped_by_the_role_ceiling_and_an_admin_may_change() {
        let s = shared();
        let m = person("mia", "operator", Some(("cat_finance", "manage")));
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("ann"), vec![m.clone()]);
        assert_eq!((d.allowed, d.reason.as_str()), (false, "capped"), "an operator's ceiling is content: manage grant is capped");
        let admin = person("adm", "admin", None);
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("ann"), vec![admin]);
        assert_eq!((d.allowed, d.reason.as_str()), (true, "org_admin"));
    }

    #[test]
    fn without_a_grant_there_is_no_resume() {
        let s = shared();
        let viewer = person("vic", "viewer", None);
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("ann"), vec![viewer]);
        assert_eq!((d.allowed, d.reason.as_str(), d.chain_failed), (false, "no_grant", Some(0)));
        assert_eq!(d.needs, Privilege::Manage);
    }

    #[test]
    fn a_read_grant_lists_but_does_not_resume_or_see_content() {
        let s = shared();
        let v = person("vic", "viewer", Some(("ns_payroll", "read")));
        assert!(ask(&s, DebugAction::ReadPaused, Some("ns_payroll"), None, vec![v.clone()]).allowed);
        assert!(!ask(&s, DebugAction::ReadContent, Some("ns_payroll"), None, vec![v.clone()]).allowed);
        assert!(!ask(&s, DebugAction::Change, Some("ns_payroll"), None, vec![v]).allowed);
    }

    #[test]
    fn a_content_grant_sees_content() {
        let s = shared();
        let o = person("opa", "operator", Some(("cat_finance", "content")));
        assert!(ask(&s, DebugAction::ReadContent, Some("ns_payroll"), None, vec![o.clone()]).allowed);
        assert!(!ask(&s, DebugAction::Change, Some("ns_payroll"), None, vec![o]).allowed);
    }

    #[test]
    fn the_owner_of_the_run_may_resume_it_with_an_operator_role() {
        let s = shared();
        let owner = person("ann", "operator", None);
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("ann"), vec![owner.clone()]);
        assert_eq!((d.allowed, d.reason.as_str()), (true, "owner"));
        // but not someone else's run
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("bob"), vec![owner]);
        assert!(!d.allowed);
    }

    #[test]
    fn a_viewer_owner_does_not_control_their_run_the_ceiling_applies() {
        let s = shared();
        let owner = person("ann", "viewer", Some(("ns_payroll", "manage")));
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("ann"), vec![owner]);
        assert_eq!((d.allowed, d.reason.as_str()), (false, "capped"));
    }

    #[test]
    fn an_agent_acting_for_a_read_only_person_is_denied() {
        let s = shared();
        let viewer = person("ann", "viewer", Some(("ns_payroll", "read")));
        let mut agent = person("asset_0123456789abcdef", "admin", None);
        agent["kind"] = json!("agent");
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), Some("ann"), vec![viewer, agent]);
        assert_eq!((d.allowed, d.chain_failed), (false, Some(0)), "the first link that fails is named");
    }

    #[test]
    fn an_agent_acting_for_an_admin_passes_only_if_the_agent_itself_may() {
        let s = shared();
        let admin = person("adm", "admin", None);
        let weak_agent = {
            let mut a = person("asset_0123456789abcdef", "viewer", None);
            a["kind"] = json!("agent");
            a
        };
        let d = ask(&s, DebugAction::Change, Some("ns_payroll"), None, vec![admin.clone(), weak_agent]);
        assert_eq!((d.allowed, d.chain_failed), (false, Some(1)));
        let strong = {
            let mut a = person("asset_fedcba9876543210", "admin", None);
            a["kind"] = json!("agent");
            a
        };
        assert!(ask(&s, DebugAction::Change, Some("ns_payroll"), None, vec![admin, strong]).allowed);
    }

    #[test]
    fn a_member_of_another_workspace_is_denied() {
        let s = shared();
        let mut stranger = person("eve", "operator", Some(("cat_finance", "content")));
        stranger["memberships"] = json!([{"workspace": "ws_sup"}]);
        let d = ask(&s, DebugAction::ReadPaused, Some("ns_payroll"), None, vec![stranger]);
        assert_eq!((d.allowed, d.reason.as_str()), (false, "not_member"));
    }

    #[test]
    fn organization_level_targets_need_the_admin_role_or_an_org_grant() {
        let s = shared();
        let admin = person("adm", "admin", None);
        assert_eq!(ask(&s, DebugAction::Change, None, None, vec![admin]).reason, "role_admin");
        let op = person("opa", "operator", Some(("cat_finance", "manage")));
        assert!(!ask(&s, DebugAction::Change, None, None, vec![op]).allowed, "a catalog grant is not an org grant");
        let viewer = person("vic", "viewer", None);
        assert!(!ask(&s, DebugAction::Change, None, Some("vic"), vec![viewer]).allowed);
    }

    #[test]
    fn local_mode_allows_by_role_ceiling_only() {
        let s = Snapshot::from_json("local", r#"[{"id":"org_default","name":"Me"},{"id":"cat_default","parent":"org_default","name":"C"},{"id":"ns_default","parent":"cat_default","name":"N"}]"#, 1).unwrap();
        let admin = json!({"sub": "me", "role": "admin"});
        let d = ask(&s, DebugAction::Change, Some("ns_default"), None, vec![admin.clone()]);
        assert_eq!((d.allowed, d.reason.as_str()), (true, "local_mode"));
        assert!(ask(&s, DebugAction::Change, None, None, vec![admin]).allowed);
        let viewer = json!({"sub": "me", "role": "viewer"});
        assert!(!ask(&s, DebugAction::Change, Some("ns_default"), None, vec![viewer]).allowed);
    }

    #[test]
    fn an_empty_or_invalid_chain_is_denied() {
        let s = shared();
        assert_eq!(ask(&s, DebugAction::ReadPaused, None, None, vec![]).reason, "no_chain");
        let mut group = person("grp_0123456789abcdef", "admin", None);
        group["kind"] = json!("group");
        assert_eq!(ask(&s, DebugAction::ReadPaused, None, None, vec![group]).reason, "invalid_chain");
    }
    #[test]
    fn every_debug_action_by_role_and_grant_follows_the_registry_needs() {
        let s = shared();
        // the registry names what each action needs; no debug role exists, only ceilings and grants
        assert_eq!(DebugAction::ReadPaused.action_id(), "run.debug.list");
        let rank = |p: &str| ["browse", "read", "content", "manage"].iter().position(|x| *x == p).unwrap();
        let ceiling = |role: &str| match role { "admin" => 3, "operator" => 2, "viewer" => 1, _ => 0 };
        for role in ["admin", "operator", "viewer", "pusher"] {
            for grant in [None, Some("browse"), Some("read"), Some("content"), Some("manage")] {
                for (action, need) in [(DebugAction::ReadPaused, 1i32), (DebugAction::ReadContent, 2), (DebugAction::Change, 3)] {
                    assert_eq!(action.needs(), [Privilege::Browse, Privilege::Read, Privilege::Content, Privilege::Manage][need as usize]);
                    let who = person("zed", role, grant.map(|g| ("cat_finance", g)));
                    let d = ask(&s, action, Some("ns_payroll"), Some("ann"), vec![who]);
                    let have = if role == "admin" { 3 } else { grant.map_or(-1, |g| rank(g) as i32).min(ceiling(role)) };
                    assert_eq!(d.allowed, have >= need, "{role} {grant:?} {action:?}: {d:?}");
                }
            }
        }
    }
}
