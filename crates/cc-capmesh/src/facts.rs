//! (a) Facts-in authorization: AgentQila principals -> CapMesh `authorize` facts.
//!
//! CapMesh decides `authorize(actor, action, resource, denies)` (D12). AgentQila knows who acts: a contract-2
//! chain (origin first, actor last, 1..=8 links, never a group), each link's dashboard role, groups, delegated scopes
//! (`cc_catalog::delegated::Scopes`) and its registry grants (`registry.*` actions of `cc_catalog::actions`, decided
//! by `cc_catalog::registry`). This module turns each link into a CapMesh `Actor` plus explicit `DenyRule`s and builds
//! one `authorize` request per link; the request is allowed only if **every** link is ([`combine`]), mirroring
//! AgentQila's chain rule.
//!
//! Role mapping (a CapMesh scope is `org > namespace > name`; a department's registry boundary is the catalog
//! namespace the host maps it to in [`CcFacts::departments`]):
//!
//! | AgentQila fact | CapMesh grant |
//! |---|---|
//! | dashboard role `admin` of the same organization (org admin) | `admin` on `{org}` |
//! | `department_admin` of D | `admin` on `{org, ns(D)}` |
//! | auditor (org) / auditor of D | `reader` on `{org}` / `{org, ns(D)}` |
//! | `workspace_admin` of W, `application_owner` of A | `reader` on `{org, ns(department_of(W or A))}` |
//! | registry grant `registry.submit` | `publisher` (org-wide or `{org, ns(D)}`) |
//! | `registry.approve`, `registry.revoke`, `registry.approve_cross_org` | `approver` |
//! | `registry.manage_rules` | `admin` |
//! | a registry grant with `effect: deny` | a CapMesh `DenyRule` for the link's id on the mapped actions (deny wins) |
//!
//! Unknown departments, workspaces, applications or registry actions are refused (`unknown_department`,
//! `unknown_node`, `unknown_action`), never dropped: a silently missing deny would widen access.
use crate::{cc_id_ok, Code};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

/// AgentQila principal kinds (`cc_catalog::principal::PrincipalKind`).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CcKind {
    /// A person.
    #[default]
    User,
    /// A group (never acts: refused as `invalid_chain`).
    Group,
    /// A service principal (an application's identity, a workload identity).
    ServicePrincipal,
    /// An agent asset acting as itself.
    Agent,
}

/// `cc_catalog::delegated::AuditorScope`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcAuditor {
    /// Org-wide auditor.
    #[serde(default)]
    pub org: bool,
    /// Departments audited.
    #[serde(default)]
    pub departments: Vec<String>,
}

/// `cc_catalog::delegated::Scopes`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcScopes {
    /// Departments administered.
    #[serde(default)]
    pub department_admin: Vec<String>,
    /// Applications owned.
    #[serde(default)]
    pub application_owner: Vec<String>,
    /// Auditor scope.
    #[serde(default)]
    pub auditor: CcAuditor,
    /// Workspaces administered (membership fact).
    #[serde(default)]
    pub workspace_admin: Vec<String>,
}

/// Allow or deny.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Effect {
    /// Grants.
    #[default]
    Allow,
    /// Denies (wins).
    Deny,
}

/// A `registry.*` grant as `cc_catalog::registry` holds it, reduced to what CapMesh needs.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcRegistryGrant {
    /// `registry.submit` | `registry.approve` | `registry.revoke` | `registry.manage_rules` |
    /// `registry.approve_cross_org`.
    pub action: String,
    /// The department whose namespace it covers; `None` = the whole organization.
    #[serde(default)]
    pub department: Option<String>,
    /// Allow (default) or deny.
    #[serde(default)]
    pub effect: Effect,
}

/// One chain link: a contract-2 principal with its delegated scopes and registry grants.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcLink {
    /// Principal id (`alice`, `sp_...`, `asset_...`).
    pub sub: String,
    /// Kind.
    #[serde(default)]
    pub kind: CcKind,
    /// Dashboard role (`admin` = org admin of `org_id`).
    #[serde(default)]
    pub role: String,
    /// The principal's organization.
    pub org_id: String,
    /// Groups.
    #[serde(default)]
    pub groups: Vec<String>,
    /// Delegated scopes.
    #[serde(default)]
    pub scopes: CcScopes,
    /// Registry grants (own and through groups, flattened by the host).
    #[serde(default)]
    pub registry_grants: Vec<CcRegistryGrant>,
}

/// Everything the mapping reads.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcFacts {
    /// The chain, origin first, actor last.
    pub chain: Vec<CcLink>,
    /// Department id -> CapMesh namespace (the department registry boundary).
    pub departments: BTreeMap<String, String>,
    /// Workspace or application id -> its department id (ancestry the host read).
    #[serde(default)]
    pub department_of: BTreeMap<String, String>,
    /// Caller environment (`prod`, `dev`, ...), from the credential or principal (`caller_environment`).
    #[serde(default)]
    pub environment: Option<String>,
}

/// The longest chain (`cc_catalog::principal::MAX_CHAIN`).
pub const MAX_CHAIN: usize = 8;

fn ns<'a>(f: &'a CcFacts, dept: &str) -> Result<&'a str, Code> {
    f.departments.get(dept).map(String::as_str).ok_or(Code("unknown_department"))
}

fn grant(role: &str, org: &str, namespace: Option<&str>) -> Value {
    match namespace {
        Some(n) => json!({"role": role, "scope": {"org": org, "namespace": n}}),
        None => json!({"role": role, "scope": {"org": org}}),
    }
}

/// The CapMesh actions a registry action covers (for denies).
fn denied_actions(action: &str) -> Result<Vec<&'static str>, Code> {
    Ok(match action {
        "registry.submit" => vec!["publish", "tag", "untag", "unregister", "deprecate"],
        "registry.approve" | "registry.approve_cross_org" => vec!["approve", "reject"],
        "registry.revoke" => vec!["suspend", "reinstate"],
        "registry.manage_rules" => vec!["manage_policy"],
        _ => return Err(Code("unknown_action")),
    })
}

fn granted_role(action: &str) -> Result<&'static str, Code> {
    Ok(match action {
        "registry.submit" => "publisher",
        "registry.approve" | "registry.revoke" | "registry.approve_cross_org" => "approver",
        "registry.manage_rules" => "admin",
        _ => return Err(Code("unknown_action")),
    })
}

/// The CapMesh actor and denies for one link.
pub fn link_facts(f: &CcFacts, l: &CcLink) -> Result<(Value, Vec<Value>), Code> {
    if l.sub.is_empty() || !cc_id_ok(&l.org_id) {
        return Err(Code("invalid_facts"));
    }
    let kind = match l.kind {
        CcKind::User => "user",
        CcKind::ServicePrincipal => "service",
        CcKind::Agent => "agent",
        CcKind::Group => return Err(Code("invalid_chain")),
    };
    let org = l.org_id.as_str();
    let mut roles = Vec::new();
    if l.role == "admin" {
        roles.push(grant("admin", org, None));
    }
    for d in &l.scopes.department_admin {
        roles.push(grant("admin", org, Some(ns(f, d)?)));
    }
    if l.scopes.auditor.org {
        roles.push(grant("reader", org, None));
    }
    for d in &l.scopes.auditor.departments {
        roles.push(grant("reader", org, Some(ns(f, d)?)));
    }
    for node in l.scopes.workspace_admin.iter().chain(l.scopes.application_owner.iter()) {
        let d = f.department_of.get(node).ok_or(Code("unknown_node"))?;
        roles.push(grant("reader", org, Some(ns(f, d)?)));
    }
    let mut denies = Vec::new();
    for g in &l.registry_grants {
        let n = match &g.department {
            Some(d) => Some(ns(f, d)?),
            None => None,
        };
        match g.effect {
            Effect::Allow => roles.push(grant(granted_role(&g.action)?, org, n)),
            Effect::Deny => {
                let scope = match n {
                    Some(n) => json!({"org": org, "namespace": n}),
                    None => json!({"org": org}),
                };
                denies.push(json!({"principal": l.sub, "actions": denied_actions(&g.action)?, "scope": scope}));
            }
        }
    }
    roles.dedup();
    let mut actor = json!({"id": l.sub, "kind": kind, "org": org, "groups": l.groups, "roles": roles});
    if let Some(e) = &f.environment {
        actor["environment"] = json!(e);
    }
    Ok((actor, denies))
}

/// One CapMesh `authorize` request (`capmesh_core::handle`, contract 1) per chain link, origin first.
/// `resource` is the CapMesh resource (`org`, `namespace`, `name`, `version`, `owner`, `visibility`, `state`,
/// `environments`, `submitter`) as CapMesh reports it.
pub fn authorize_requests(f: &CcFacts, action: &str, resource: &Value) -> Result<Vec<Value>, Code> {
    if f.chain.is_empty() || f.chain.len() > MAX_CHAIN {
        return Err(Code("invalid_chain"));
    }
    let mut out = Vec::new();
    for l in &f.chain {
        let (actor, denies) = link_facts(f, l)?;
        out.push(json!({"contract": 1, "op": "authorize",
                        "facts": {"actor": actor, "action": action, "resource": resource, "denies": denies}}));
    }
    Ok(out)
}

/// Combine the per-link CapMesh replies: allowed only if every link is; the first refusing link (index, origin = 0)
/// and its reasons are reported.
pub fn combine(replies: &[Value]) -> Value {
    if replies.is_empty() {
        return json!({"allowed": false, "reasons": ["invalid_chain"], "link": null});
    }
    for (i, r) in replies.iter().enumerate() {
        let d = r.get("decision").unwrap_or(r);
        if d.get("allowed") != Some(&Value::Bool(true)) {
            return json!({"allowed": false, "reasons": d.get("reasons").cloned().unwrap_or(json!([])), "link": i});
        }
    }
    json!({"allowed": true, "reasons": [], "link": null})
}
