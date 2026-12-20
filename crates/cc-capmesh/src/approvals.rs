//! (d) Approvals mirroring: a CapMesh approval request (the request view of `GET /v1/approvals/{id}`) <-> a Context
//! Compiler approval item, and an AgentQila decision -> the CapMesh call that records it.
//!
//! CapMesh stays the authority: the item is a mirror (read model) and a decision taken in AgentQila's UI is
//! sent to CapMesh as the deciding principal's own call (its credential, see CC-INTEGRATION.md "identity"); CapMesh's
//! approval engine enforces separation of duties, eligibility, quorum and two-key rules and audits the result.
//! [`decision_request`] pre-checks the obvious separation-of-duties case so the UI can refuse early, never instead.
//!
//! | CapMesh request | AgentQila approval item |
//! |---|---|
//! | `id` (`req_...`) + registry id | `item_id` = `capmesh:<registry>:<id>` |
//! | `rev` | `correlation_id` = `capmesh:<registry>:<id>:r<rev>` (also in every audit row both sides write) |
//! | any stage with `distinct_orgs` | action `registry.approve_cross_org`, else `registry.approve` |
//! | `capability`, `version`, `digest` | `asset_id` (`cm_...`), `capmesh_name`, `version`, `digest` |
//! | `state` submitted / evaluating | `pending_evaluation` (not decidable yet) |
//! | `state` awaiting_approval | `pending` |
//! | approved / rejected / withdrawn / expired | the same word (terminal) |
//! | `submitter`, `owner` | `submitter`, `owner`, and both in `excluded_deciders` |
//! | `stage`, `stages[stage].quorum`, approvals of the stage | `stage`, `quorum`, `approvals_in_stage` |
//! | `sla_deadline` | `due_at` |
use crate::asset::asset_id;
use crate::Code;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// An AgentQila approval item mirroring one CapMesh request.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcApprovalItem {
    /// `capmesh:<registry>:<request id>`.
    pub item_id: String,
    /// The CapMesh registry id (federation peer id or `local`).
    pub registry: String,
    /// CapMesh request id.
    pub request_id: String,
    /// `capmesh:<registry>:<request id>:r<rev>`.
    pub correlation_id: String,
    /// `registry.approve` | `registry.approve_cross_org`.
    pub action: String,
    /// Catalog asset id.
    pub asset_id: String,
    /// `org/namespace/name`.
    pub capmesh_name: String,
    /// Version.
    pub version: String,
    /// Digest.
    pub digest: String,
    /// `pending_evaluation` | `pending` | `approved` | `rejected` | `withdrawn` | `expired`.
    pub state: String,
    /// Submitter (CapMesh principal id).
    pub submitter: String,
    /// Owner (`metadata.owner`).
    pub owner: String,
    /// Principals that may never decide (separation of duties).
    pub excluded_deciders: Vec<String>,
    /// Current stage index.
    pub stage: u64,
    /// Approvals the stage needs.
    pub quorum: u64,
    /// Approvals recorded in the stage.
    pub approvals_in_stage: u64,
    /// SLA deadline (Unix seconds), while pending.
    #[serde(default)]
    pub due_at: Option<u64>,
    /// CapMesh's explanation (human text, content-free).
    #[serde(default)]
    pub explanation: String,
}

/// A decision taken in AgentQila.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CcDecision {
    /// `approve` | `reject` | `withdraw`.
    pub decision: String,
    /// The deciding principal (must be the CapMesh principal of the credential the host sends the call with).
    pub decider: String,
    /// Reason code for a rejection (`[a-z0-9_]{1,64}`).
    #[serde(default)]
    pub reason_code: Option<String>,
}

fn s<'a>(v: &'a Value, k: &str) -> Result<&'a str, Code> {
    v.get(k).and_then(Value::as_str).ok_or(Code("invalid_view"))
}

/// Mirror a CapMesh request view.
pub fn approval_item(registry: &str, view: &Value) -> Result<CcApprovalItem, Code> {
    if registry.is_empty() || registry.contains(':') {
        return Err(Code("invalid_registry"));
    }
    let id = s(view, "id")?;
    let rev = view.get("rev").and_then(Value::as_u64).unwrap_or(0);
    let state = match s(view, "state")? {
        "submitted" | "evaluating" => "pending_evaluation",
        "awaiting_approval" => "pending",
        t @ ("approved" | "rejected" | "withdrawn" | "expired") => t,
        _ => return Err(Code("invalid_view")),
    };
    let stages = view.get("stages").and_then(Value::as_array).cloned().unwrap_or_default();
    let stage = view.get("stage").and_then(Value::as_u64).unwrap_or(0);
    let cross = stages.iter().any(|st| st.get("distinct_orgs") == Some(&Value::Bool(true)));
    let quorum = stages.get(stage as usize).and_then(|st| st.get("quorum")).and_then(Value::as_u64).unwrap_or(0);
    let in_stage = view
        .get("approvals")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter(|x| x.get("stage").and_then(Value::as_u64) == Some(stage)).count() as u64)
        .unwrap_or(0);
    let capability = s(view, "capability")?;
    let (submitter, owner) = (s(view, "submitter")?.to_string(), s(view, "owner")?.to_string());
    let mut excluded = vec![submitter.clone(), owner.clone()];
    excluded.dedup();
    Ok(CcApprovalItem {
        item_id: format!("capmesh:{registry}:{id}"),
        registry: registry.into(),
        request_id: id.into(),
        correlation_id: format!("capmesh:{registry}:{id}:r{rev}"),
        action: if cross { "registry.approve_cross_org" } else { "registry.approve" }.into(),
        asset_id: asset_id(capability),
        capmesh_name: capability.into(),
        version: s(view, "version")?.into(),
        digest: s(view, "digest")?.into(),
        state: state.into(),
        submitter,
        owner,
        excluded_deciders: excluded,
        stage,
        quorum,
        approvals_in_stage: in_stage,
        due_at: if state == "pending" { view.get("sla_deadline").and_then(Value::as_u64) } else { None },
        explanation: view.get("explanation").and_then(Value::as_str).unwrap_or("").into(),
    })
}

/// The CapMesh call recording a decision (`POST /v1/approvals/{id}/approve|reject|withdraw`), sent with the
/// decider's own credential. Refuses early: a terminal or not-yet-decidable item (`not_decidable`), a decider among
/// `excluded_deciders` for approve/reject (`sod_violation`), a withdraw by anyone but the submitter or owner
/// (`actor_not_permitted`), a malformed reason code (`invalid_reason_code`).
pub fn decision_request(item: &CcApprovalItem, d: &CcDecision) -> Result<Value, Code> {
    let decidable = match d.decision.as_str() {
        "approve" | "reject" => item.state == "pending",
        "withdraw" => matches!(item.state.as_str(), "pending" | "pending_evaluation"),
        _ => return Err(Code("invalid_decision")),
    };
    if !decidable {
        return Err(Code("not_decidable"));
    }
    if d.decision != "withdraw" && item.excluded_deciders.contains(&d.decider) {
        return Err(Code("sod_violation"));
    }
    if d.decision == "withdraw" && d.decider != item.submitter && d.decider != item.owner {
        return Err(Code("actor_not_permitted"));
    }
    let body = match (d.decision.as_str(), &d.reason_code) {
        ("reject", Some(c)) => {
            if c.is_empty()
                || c.len() > 64
                || !c.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
            {
                return Err(Code("invalid_reason_code"));
            }
            json!({"reason_code": c})
        }
        _ => json!({}),
    };
    Ok(json!({
        "method": "POST",
        "path": format!("/v1/approvals/{}/{}", item.request_id, d.decision),
        "body": body,
        "headers": {"x-correlation-id": item.correlation_id},
    }))
}
