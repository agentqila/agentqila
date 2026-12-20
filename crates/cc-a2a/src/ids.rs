//! Gateway-owned task and context ids (AG18).
//!
//! The gate mints a gateway id for every upstream task or context id it first sees: `a2at_` (tasks) or `a2ac_`
//! (contexts) + 22 base64url characters (16 bytes from the OS). Each id is bound to a [`Binding`] (workspace, origin
//! principal, chain digest, agent); the host looks the row up and [`check`] answers whether the caller may name it.
//! An id that is malformed, unknown, of another binding or of another agent gets the same answer as a missing one:
//! `-32001 task_not_found` for tasks, `-32602 context_not_found` for contexts, so a caller never learns that an id
//! exists.

use crate::json::{jcs, sha256_hex};
use crate::methods::{INVALID_PARAMS, TASK_NOT_FOUND};
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use serde::Deserialize;
use serde_json::Value;

pub const TASK_PREFIX: &str = "a2at_";
pub const CONTEXT_PREFIX: &str = "a2ac_";
/// Base64url characters after the prefix (16 bytes).
pub const ID_CHARS: usize = 22;
/// Most links in a chain digest's input (`MAX_CHAIN` 8 plus the target).
pub const MAX_CHAIN_LINKS: usize = 9;
const MAX_PRINCIPAL_BYTES: usize = 256;

/// A gateway id's kind.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum IdKind {
    Task,
    Context,
}

impl IdKind {
    pub fn prefix(self) -> &'static str {
        match self {
            IdKind::Task => TASK_PREFIX,
            IdKind::Context => CONTEXT_PREFIX,
        }
    }
    /// The code and reason of "not found" for this kind.
    pub fn not_found(self) -> (i64, &'static str) {
        match self {
            IdKind::Task => (TASK_NOT_FOUND, "task_not_found"),
            IdKind::Context => (INVALID_PARAMS, "context_not_found"),
        }
    }
}

/// A new gateway id of `kind` from OS randomness; `rng_unavailable` when the OS has none.
pub fn mint(kind: IdKind) -> Result<String, &'static str> {
    let mut bytes = [0u8; 16];
    getrandom::getrandom(&mut bytes).map_err(|_| "rng_unavailable")?;
    Ok(format!(
        "{}{}",
        kind.prefix(),
        URL_SAFE_NO_PAD.encode(bytes)
    ))
}

/// Whether `id` has the shape of a gateway id of `kind`.
pub fn id_valid(kind: IdKind, id: &str) -> bool {
    id.strip_prefix(kind.prefix()).is_some_and(|rest| {
        rest.len() == ID_CHARS
            && rest
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    })
}

/// SHA-256 hex of the chain's principal ids (origin first) as a JCS array; `invalid_chain` for an empty chain, more
/// than 9 links or a link that is not 1-256 bytes.
pub fn chain_digest(chain: &[String]) -> Result<String, &'static str> {
    if chain.is_empty()
        || chain.len() > MAX_CHAIN_LINKS
        || chain
            .iter()
            .any(|p| p.is_empty() || p.len() > MAX_PRINCIPAL_BYTES)
    {
        return Err("invalid_chain");
    }
    let arr = Value::Array(chain.iter().cloned().map(Value::String).collect());
    Ok(sha256_hex(jcs(&arr).as_bytes()))
}

/// What a task or context is bound to (and what the caller presents).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Binding {
    pub workspace: String,
    pub origin: String,
    pub chain_digest: String,
    pub agent: String,
}

/// A refused id: code and reason (the same for missing and foreign ids).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NotFound {
    pub code: i64,
    pub reason: &'static str,
}

/// Whether `caller` may name the gateway id `id` of `kind`, given the stored `row` (none when the host found none).
pub fn check(
    kind: IdKind,
    id: &str,
    row: Option<&Binding>,
    caller: &Binding,
) -> Result<(), NotFound> {
    let (code, reason) = kind.not_found();
    match row {
        Some(r) if id_valid(kind, id) && r == caller => Ok(()),
        _ => Err(NotFound { code, reason }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn b(ws: &str) -> Binding {
        Binding {
            workspace: ws.into(),
            origin: "alice".into(),
            chain_digest: chain_digest(&["alice".into()]).unwrap(),
            agent: "a2a_0123456789abcdef".into(),
        }
    }

    #[test]
    fn minted_ids_are_valid_and_distinct() {
        let a = mint(IdKind::Task).unwrap();
        let c = mint(IdKind::Context).unwrap();
        assert!(id_valid(IdKind::Task, &a) && !id_valid(IdKind::Context, &a));
        assert!(id_valid(IdKind::Context, &c));
        assert_ne!(a, mint(IdKind::Task).unwrap());
    }

    #[test]
    fn another_binding_is_not_found() {
        let id = mint(IdKind::Task).unwrap();
        assert!(check(IdKind::Task, &id, Some(&b("ws1")), &b("ws1")).is_ok());
        let e = check(IdKind::Task, &id, Some(&b("ws2")), &b("ws1")).unwrap_err();
        assert_eq!(e, check(IdKind::Task, &id, None, &b("ws1")).unwrap_err());
        assert_eq!(e.code, -32001);
        let e = check(IdKind::Context, "upstream-id", Some(&b("ws1")), &b("ws1")).unwrap_err();
        assert_eq!((e.code, e.reason), (-32602, "context_not_found"));
    }
}
