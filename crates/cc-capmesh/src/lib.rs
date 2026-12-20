//! `cc-capmesh` (VENDORED FROM CapMesh `capmesh-cc-adapter`, see tests/golden/VENDORED.json): the CapMesh 2 <-> AgentQila integration contract as pure functions.
//!
//! No I/O, no clock, no AgentQila dependency: the host (AgentQila, later) reads its own facts, calls
//! these mappings, sends the results to CapMesh (`handle` / REST) and applies CapMesh's answers with its own
//! decisions (`cc_catalog::use_list::apply_use`, deny wins). The contract is written in
//! `docs/rust-rewrite/CC-INTEGRATION.md`; golden vectors in `tests/golden/cc_adapter/*.json` are replayed through
//! [`handle`].
//!
//! - [`facts`]: AgentQila principals (contract-2 chain links with delegated scopes and registry grants) to
//!   CapMesh authorization facts (`actor`, `denies`), one `authorize` request per chain link, all must allow;
//! - [`asset`]: a CapMesh version (digest + lifecycle state) to a catalog asset (`skill` / `mcp_server` / `tool`),
//!   its use-list grant id, its governance status and the capability verdict (`deny(capability_suspended)`), plus
//!   the change-feed rule that keeps it current within one generation;
//! - [`topology`]: hierarchy nodes to CapMesh federation levels and peer configuration;
//! - [`approvals`]: CapMesh approval requests to AgentQila approval items and back.
#![forbid(unsafe_code)]
#![deny(missing_docs)]

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub mod approvals;
pub mod asset;
pub mod facts;
pub mod topology;

/// Contract version of this adapter's wire shapes (additive changes keep it; a breaking change bumps it).
pub const CONTRACT: u32 = 1;

/// A stable error code (never echoes input).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(transparent)]
pub struct Code(pub &'static str);

impl std::fmt::Display for Code {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}

fn fail(code: &str) -> Value {
    json!({"ok": false, "error": code})
}

fn ok(mut v: Value) -> Value {
    if let Value::Object(m) = &mut v {
        m.insert("ok".into(), Value::Bool(true));
        v
    } else {
        json!({"ok": true, "result": v})
    }
}

fn arg<T: serde::de::DeserializeOwned>(req: &Value, name: &str) -> Result<T, Value> {
    serde_json::from_value(req.get(name).cloned().unwrap_or(Value::Null)).map_err(|_| fail("request_unreadable"))
}

/// One JSON request in, one JSON reply out (`{"contract": 1, "op": ..., ...}`), for golden replay by any host.
/// Ops: `facts`, `asset`, `use_verdict`, `feed_apply`, `peer`, `approval_item`, `decision_request`.
pub fn handle(request: &str) -> String {
    let out = (|| -> Result<Value, Value> {
        let req: Value = serde_json::from_str(request).map_err(|_| fail("request_unreadable"))?;
        if req.get("contract").and_then(Value::as_u64) != Some(u64::from(CONTRACT)) {
            return Err(fail("unsupported_contract"));
        }
        let op = req.get("op").and_then(Value::as_str).ok_or_else(|| fail("request_unreadable"))?;
        let r = match op {
            "facts" => {
                let f: facts::CcFacts = arg(&req, "facts")?;
                let action: String = arg(&req, "action")?;
                let resource: Value = arg(&req, "resource")?;
                facts::authorize_requests(&f, &action, &resource)
                    .map(|reqs| json!({"requests": reqs}))
                    .map_err(|c| fail(c.0))?
            }
            "asset" => {
                let s: asset::CapStatus = arg(&req, "status")?;
                let a = asset::asset_for(&s).map_err(|c| fail(c.0))?;
                json!({"asset": a})
            }
            "use_verdict" => {
                let v: asset::CapVerdict = arg(&req, "verdict")?;
                let mode: String = arg(&req, "mode")?;
                asset::use_verdict(&v, &mode).map_err(|c| fail(c.0))?
            }
            "feed_apply" => {
                let cur: Option<asset::CapStatus> = arg(&req, "current")?;
                let change: Value = arg(&req, "change")?;
                json!({"action": asset::feed_apply(cur.as_ref(), &change)})
            }
            "peer" => {
                let u: topology::UpperRegistry = arg(&req, "upper")?;
                let local: String = arg(&req, "local_kind")?;
                topology::peer_for(&local, &u).map(|p| json!({"peer": p})).map_err(|c| fail(c.0))?
            }
            "approval_item" => {
                let view: Value = arg(&req, "view")?;
                let registry: String = arg(&req, "registry")?;
                let i = approvals::approval_item(&registry, &view).map_err(|c| fail(c.0))?;
                json!({"item": i})
            }
            "decision_request" => {
                let item: approvals::CcApprovalItem = arg(&req, "item")?;
                let d: approvals::CcDecision = arg(&req, "decision")?;
                approvals::decision_request(&item, &d).map(|r| json!({"http": r})).map_err(|c| fail(c.0))?
            }
            _ => return Err(fail("unknown_op")),
        };
        Ok(ok(r))
    })();
    let v = out.unwrap_or_else(|e| e);
    serde_json::to_string(&v).unwrap_or_else(|_| r#"{"ok":false,"error":"engine_error"}"#.into())
}

/// Whether `s` can be an AgentQila resource name (`cc_catalog::use_list` rule: 1..=128 bytes of
/// `[A-Za-z0-9_.:-]`). CapMesh names are wider (any non-space text without `/ : @`), so a name outside this set is
/// refused by the mapping (`name_not_mappable`) instead of being rewritten.
pub fn cc_name_ok(s: &str) -> bool {
    (1..=128).contains(&s.len())
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

/// Whether `s` can be an AgentQila id (`[A-Za-z0-9_.-]{1,64}`: org, department, workspace, application).
pub fn cc_id_ok(s: &str) -> bool {
    (1..=64).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}
