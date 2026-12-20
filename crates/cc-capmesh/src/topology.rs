//! (c) Federation topology: the AgentQila hierarchy onto CapMesh registries and peers.
//!
//! | AgentQila node | CapMesh `federation.level` | Its upper peers |
//! |---|---|---|
//! | application, workspace | `workspace` | its department registry |
//! | department | `department` | the organization registry |
//! | organization | `organization` | partner registries (other organization: cross-org, two-key) |
//! | partner | `partner` | public |
//! | public | `public` | none |
//!
//! An application has no registry of its own (CapMesh levels stop at workspace); its use list narrows what the
//! workspace registry serves. A department registry's namespace is the catalog namespace boundary
//! ([`crate::facts::CcFacts::departments`]).
use crate::{cc_id_ok, Code};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// The CapMesh level of a hierarchy node kind.
pub fn level_for(node_kind: &str) -> Result<&'static str, Code> {
    Ok(match node_kind {
        "application" | "workspace" => "workspace",
        "department" => "department",
        "organization" => "organization",
        "partner" => "partner",
        "public" => "public",
        _ => return Err(Code("unknown_node_kind")),
    })
}

fn rank(level: &str) -> u8 {
    match level {
        "workspace" => 0,
        "department" => 1,
        "organization" => 2,
        "partner" => 3,
        _ => 4,
    }
}

/// An upper registry as the host describes it (secrets by reference only).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpperRegistry {
    /// Peer id (`[A-Za-z0-9_.-]`).
    pub id: String,
    /// Node kind (`department`, `organization`, `partner`, `public`).
    pub node_kind: String,
    /// Its organization.
    pub org: String,
    /// Base URL (`https://...`).
    pub url: String,
    /// Bearer token reference (`env:NAME` | `file:/path`), a CapMesh reader key of that registry.
    #[serde(default)]
    pub token: Option<String>,
    /// Pinned ed25519 keys (`key_id -> base64`), when its manifests are signed.
    #[serde(default)]
    pub ed25519: std::collections::BTreeMap<String, String>,
    /// Pinned CA: `sha256:<hex>` of the CA certificate (DER), for a private PKI (CapMesh `trust.ca_pin`).
    #[serde(default)]
    pub ca_pin: Option<String>,
}

/// The CapMesh `ServerPeer` (`[[federation.peers]]` / `PUT /v1/federation/peers`) for an upper registry seen from a
/// registry of `local_kind`. The peer must be strictly broader; tokens must be references.
pub fn peer_for(local_kind: &str, u: &UpperRegistry) -> Result<Value, Code> {
    let local = level_for(local_kind)?;
    let level = level_for(&u.node_kind)?;
    if rank(level) <= rank(local) {
        return Err(Code("peer_not_upper"));
    }
    if !cc_id_ok(&u.id) || !cc_id_ok(&u.org) {
        return Err(Code("invalid_peer"));
    }
    if !u.url.starts_with("https://") {
        return Err(Code("https_required"));
    }
    if u.token.as_deref().is_some_and(|t| !(t.starts_with("env:") || t.starts_with("file:"))) {
        return Err(Code("secret_must_be_reference"));
    }
    let mut peer = json!({"id": u.id, "level": level, "org": u.org, "url": u.url});
    let mut trust = serde_json::Map::new();
    if !u.ed25519.is_empty() {
        trust.insert("ed25519".into(), json!(u.ed25519));
        trust.insert("require_signature".into(), json!(true));
    }
    if let Some(p) = &u.ca_pin {
        let hex_ok =
            p.strip_prefix("sha256:").is_some_and(|h| h.len() == 64 && h.bytes().all(|b| b.is_ascii_hexdigit()));
        if !hex_ok {
            return Err(Code("invalid_ca_pin"));
        }
        trust.insert("ca_pin".into(), json!(p));
    }
    if !trust.is_empty() {
        peer["trust"] = Value::Object(trust);
    }
    let mut out = json!({"peer": peer, "transport": "sse", "pull_through": level != "public"});
    if let Some(t) = &u.token {
        out["token"] = json!(t);
    }
    Ok(out)
}
