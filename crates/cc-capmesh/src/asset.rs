//! (b) Asset mapping: a CapMesh version -> an AgentQila catalog asset, its use-list grant id, its governance
//! status and the capability verdict; and the change-feed rule that keeps the host's copy current.
//!
//! | CapMesh `kind` / `interface.protocol` | catalog asset kind | use-list grant id | gate key |
//! |---|---|---|---|
//! | `skill` (or protocol `skill`) | `skill` | `skill:<name>` | skills surface, by name |
//! | protocol `mcp` | `mcp_server` | `mcp_server:<name>` | `mcp__<name>__<tool>` |
//! | `tool` over `rest` | `tool` | `tool:<name>` | `<name>` |
//! | `agent` over `a2a` | none (`kind_not_in_use_list`): agents are assets of kind `agent`, outside the use list | | |
//!
//! `<name>` is the CapMesh local name (the last part of `org/namespace/name`); the catalog namespace is the CapMesh
//! namespace (the department registry boundary) and the asset id is `cm_` + 32 hex of
//! `sha256("capmesh:" + org/namespace/name)`, stable across versions (the digest identifies the version).
//!
//! Verdicts per lifecycle state (`hard` = denied in `observe` and `enforce`: a kill switch is never "observed";
//! `soft` = follows the use-list mode, `would_deny` in observe):
//!
//! | CapMesh state | verdict | reason | governance status (`cc_catalog::governance::AssetStatus`) |
//! |---|---|---|---|
//! | `active` | allow | - | `approved` |
//! | `deprecated` | allow, flagged | `capability_deprecated` (flag) | `approved` |
//! | `degraded` | soft deny (allow + flag with `allow_degraded`) | `capability_degraded` | `approved` |
//! | `pending_approval` | soft deny | `capability_not_approved` | `pending` |
//! | `suspended` | hard deny | `capability_suspended` | `quarantined` |
//! | `withdrawn` | hard deny | `capability_withdrawn` | `quarantined` |
//! | `rejected` | hard deny | `capability_rejected` | `quarantined` |
//! | anything else | hard deny | `capability_unknown` | `quarantined` |
use crate::{cc_name_ok, Code};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

/// What the host knows about one CapMesh version (from `GET /v1/snapshot`, `inspect`, or the change feed).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CapStatus {
    /// `org/namespace/name`.
    pub name: String,
    /// Strict semver.
    pub version: String,
    /// `sha256:<64 hex>` (v2 digest: the identity).
    pub digest: String,
    /// Lifecycle state (`active`, `degraded`, `suspended`, ...).
    pub state: String,
    /// Manifest `metadata.kind` (`agent` | `skill` | `tool`).
    pub kind: String,
    /// Manifest `interface.protocol` (`a2a` | `mcp` | `skill` | `rest`).
    pub protocol: String,
    /// Registry generation the status was read at.
    #[serde(default)]
    pub generation: u64,
    /// The host's policy lets degraded versions be used (flagged), as CapMesh `RuleSet.allow_degraded`.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub allow_degraded: bool,
}

/// The capability verdict that narrows AgentQila's own decision (deny wins).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CapVerdict {
    /// `allow` | `soft_deny` | `hard_deny`.
    pub effect: String,
    /// Reason code (or the flag for an allowed but flagged state).
    #[serde(default)]
    pub reason: Option<String>,
}

/// The catalog asset a version maps to.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CcAsset {
    /// Stable asset id (`cm_<32 hex>`).
    pub asset_id: String,
    /// `skill` | `mcp_server` | `tool`; `None` when the kind is outside the use list.
    pub kind: Option<String>,
    /// Resource name (CapMesh local name).
    pub name: String,
    /// `kind:name` (the use-list grant id), when mapped.
    pub grant_id: Option<String>,
    /// Organization.
    pub org: String,
    /// Catalog namespace (CapMesh namespace = department registry boundary).
    pub namespace: String,
    /// `org/namespace/name`.
    pub capmesh_name: String,
    /// Version.
    pub version: String,
    /// Digest.
    pub digest: String,
    /// `cc_catalog::governance::AssetStatus` string.
    pub governance_status: String,
    /// The capability verdict.
    pub verdict: CapVerdict,
    /// Registry generation.
    pub generation: u64,
    /// Why `kind` is `None`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unmapped_reason: Option<String>,
}

fn is_digest(s: &str) -> bool {
    s.strip_prefix("sha256:").is_some_and(|h| h.len() == 64 && h.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// The stable asset id of a CapMesh capability name.
pub fn asset_id(full_name: &str) -> String {
    let h = Sha256::digest(format!("capmesh:{full_name}").as_bytes());
    let hex: String = h.iter().take(16).map(|b| format!("{b:02x}")).collect();
    format!("cm_{hex}")
}

/// The verdict and governance status of a lifecycle state.
pub fn state_verdict(state: &str, allow_degraded: bool) -> (CapVerdict, &'static str) {
    let v = |effect: &str, reason: Option<&str>| CapVerdict { effect: effect.into(), reason: reason.map(String::from) };
    match state {
        "active" => (v("allow", None), "approved"),
        "deprecated" => (v("allow", Some("capability_deprecated")), "approved"),
        "degraded" if allow_degraded => (v("allow", Some("capability_degraded")), "approved"),
        "degraded" => (v("soft_deny", Some("capability_degraded")), "approved"),
        "pending_approval" => (v("soft_deny", Some("capability_not_approved")), "pending"),
        "suspended" => (v("hard_deny", Some("capability_suspended")), "quarantined"),
        "withdrawn" => (v("hard_deny", Some("capability_withdrawn")), "quarantined"),
        "rejected" => (v("hard_deny", Some("capability_rejected")), "quarantined"),
        _ => (v("hard_deny", Some("capability_unknown")), "quarantined"),
    }
}

/// Map a version to its catalog asset.
pub fn asset_for(s: &CapStatus) -> Result<CcAsset, Code> {
    let parts: Vec<&str> = s.name.split('/').collect();
    let [org, namespace, name] = parts.as_slice() else { return Err(Code("invalid_name")) };
    if !is_digest(&s.digest) {
        return Err(Code("invalid_digest"));
    }
    if !cc_name_ok(org) || !cc_name_ok(namespace) || !cc_name_ok(name) {
        return Err(Code("name_not_mappable"));
    }
    let (kind, why) = match (s.kind.as_str(), s.protocol.as_str()) {
        (_, "skill") | ("skill", _) => (Some("skill"), None),
        (_, "mcp") => (Some("mcp_server"), None),
        ("tool", "rest") => (Some("tool"), None),
        ("agent", _) | (_, "a2a") => (None, Some("kind_not_in_use_list")),
        _ => (None, Some("kind_not_in_use_list")),
    };
    let (verdict, gov) = state_verdict(&s.state, s.allow_degraded);
    Ok(CcAsset {
        asset_id: asset_id(&s.name),
        kind: kind.map(String::from),
        name: name.to_string(),
        grant_id: kind.map(|k| format!("{k}:{name}")),
        org: org.to_string(),
        namespace: namespace.to_string(),
        capmesh_name: s.name.clone(),
        version: s.version.clone(),
        digest: s.digest.clone(),
        governance_status: gov.into(),
        verdict,
        generation: s.generation,
        unmapped_reason: why.map(String::from),
    })
}

/// The use-list verdict for a capability verdict under a use-list mode (`observe` | `enforce`), in the shape of
/// `cc_catalog::use_list::UseDecision::json` (`verdict`, `reason`): `hard_deny` -> `deny` in both modes;
/// `soft_deny` -> `would_deny` (observe) / `deny` (enforce); `allow` -> `allow` (a flag stays in `flag`).
/// The host applies it after its own decision with `apply_use` (any deny wins).
pub fn use_verdict(v: &CapVerdict, mode: &str) -> Result<Value, Code> {
    if !matches!(mode, "observe" | "enforce") {
        return Err(Code("invalid_mode"));
    }
    Ok(match v.effect.as_str() {
        "allow" => json!({"verdict": "allow", "reason": null, "flag": v.reason}),
        "hard_deny" => json!({"verdict": "deny", "reason": v.reason}),
        "soft_deny" if mode == "observe" => json!({"verdict": "would_deny", "reason": v.reason}),
        "soft_deny" => json!({"verdict": "deny", "reason": v.reason}),
        _ => return Err(Code("invalid_verdict")),
    })
}

/// What a change-feed entry means for the host's copy of one version.
///
/// Fields watched (`GET /v1/changes` / SSE `data`): `generation`, `kind`, `name`, `version`, `digest`,
/// `to_state`. `status_changed`, `withdrawn`, `published`, `federated` with a `to_state` update the state;
/// `tagged`/`untagged` change no state; a `hidden` placeholder (no name: the reader may not see it) or a `resync`
/// means "re-read `GET /v1/snapshot`". A change for another (name, version) is ignored. An entry older than the
/// copy's generation is ignored (replays are idempotent).
pub fn feed_apply(current: Option<&CapStatus>, change: &Value) -> Value {
    let kind = change.get("kind").and_then(Value::as_str).unwrap_or("");
    if kind == "hidden" || kind == "resync" || change.get("resync") == Some(&Value::Bool(true)) {
        return json!({"type": "resync"});
    }
    let Some(cur) = current else { return json!({"type": "ignore"}) };
    let g = change.get("generation").and_then(Value::as_u64).unwrap_or(0);
    let same = change.get("name").and_then(Value::as_str) == Some(cur.name.as_str())
        && change.get("version").and_then(Value::as_str) == Some(cur.version.as_str());
    if !same || g <= cur.generation {
        return json!({"type": "ignore"});
    }
    match (kind, change.get("to_state").and_then(Value::as_str)) {
        ("status_changed" | "withdrawn" | "published" | "federated", Some(to)) => {
            let mut next = cur.clone();
            next.state = to.into();
            next.generation = g;
            if let Some(d) = change.get("digest").and_then(Value::as_str) {
                if d != cur.digest {
                    // a different digest under the same (name, version) cannot happen locally (D7); treat as resync
                    return json!({"type": "resync"});
                }
            }
            let (verdict, gov) = state_verdict(to, cur.allow_degraded);
            json!({"type": "update", "status": next, "verdict": verdict, "governance_status": gov})
        }
        _ => json!({"type": "ignore"}),
    }
}
