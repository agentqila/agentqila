//! Shared event correlation: a server request UUID and an optional keyed tool reference.
use serde::Serialize;

/// Metadata-only identity. Missing values mean unknown and never authorize a timestamp join.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Correlation {
    /// Canonical request UUID shared by trace, usage, policy and tool events.
    pub correlation_id: Option<String>,
    /// Workspace-separated tool call identity, absent for missing keys or short IDs.
    pub tool_call_ref: Option<String>,
}

/// Normalize an existing request identity; never manufacture one for historical events.
pub fn identify(request: &str, workspace: &str, call: Option<&str>, secret: Option<&[u8; 32]>, run_id: Option<&str>) -> Correlation {
    let correlation_id = uuid::Uuid::parse_str(request).ok().filter(|u| !u.is_nil()).map(|u| u.to_string());
    let run = run_id.and_then(|r| uuid::Uuid::parse_str(r).ok()).filter(|u| !u.is_nil());
    let tool_call_ref = secret.zip(call.filter(|c| c.chars().count() >= 8 && c.len() <= 4096))
        .filter(|_| correlation_id.is_some() && !workspace.is_empty() && run.is_some())
        .map(|(key, call)| {
            let key = blake3::derive_key("cc correlation v1/tool-call", key);
            let mut hash = blake3::Hasher::new_keyed(&key);
            hash.update(&(workspace.len() as u64).to_le_bytes()).update(workspace.as_bytes());
            hash.update(run.as_ref().expect("validated run").as_bytes());
            hash.update(&(call.len() as u64).to_le_bytes()).update(call.as_bytes());
            hash.finalize().to_hex().to_string()
        });
    Correlation { correlation_id, tool_call_ref }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn identity_is_canonical_and_tool_links_require_a_key_and_workspace() {
        let request = "00000000-0000-4000-8000-00000000ABCD";
        let first = identify(request, "ws_a", Some("private_call_123"), Some(&[1;32]), Some(request));
        assert_eq!(first.correlation_id.as_deref(), Some("00000000-0000-4000-8000-00000000abcd"));
        assert_ne!(first.tool_call_ref, identify(request, "ws_b", Some("private_call_123"), Some(&[1;32]), Some(request)).tool_call_ref);
        assert_ne!(first.tool_call_ref, identify(request, "ws_a", Some("private_call_123"), Some(&[2;32]), Some(request)).tool_call_ref);
        assert_ne!(first.tool_call_ref, identify(request, "ws_a", Some("private_call_123"), Some(&[1;32]), Some("00000000-0000-4000-8000-000000000001")).tool_call_ref);
        assert!(identify(request, "ws_a", Some("private_call_123"), Some(&[1;32]), None).tool_call_ref.is_none());
        assert!(identify(request, "ws_a", Some("private_call_123"), None, Some(request)).tool_call_ref.is_none());
        assert!(identify(request, "ws_a", Some("short"), Some(&[1;32]), Some(request)).tool_call_ref.is_none());
        assert!(identify("legacy-opaque-id", "ws_a", None, None, Some(request)).correlation_id.is_none());
        assert!(identify("00000000-0000-0000-0000-000000000000", "ws_a", None, None, Some(request)).correlation_id.is_none());
        assert!(!serde_json::to_string(&first).unwrap().contains("private"));
    }
}
