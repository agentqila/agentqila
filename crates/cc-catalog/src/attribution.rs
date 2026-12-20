//! Traffic attribution in a local install with workspaces on (local-mode plan, phase L4).
//!
//! Which workspace a proxy request belongs to, and whether a request without a workspace token is refused:
//! 1. a workspace token names its workspace (the token resolver already decided it);
//! 2. else the request's client profile, when an admin mapped that profile to an active workspace;
//! 3. else `ws_default`.
//!
//! `attribute_only` (the default) never refuses a tokenless request; `require_token` refuses it with 401
//! `credential_required`. No I/O: the host passes the mappings and the active workspaces in.

/// The workspace unmatched traffic lands in.
pub const WS_DEFAULT: &str = "ws_default";
/// Enforcement words (the instance setting's options).
pub const ENFORCEMENTS: [&str; 2] = ["attribute_only", "require_token"];

/// One admin mapping: a client profile id to a workspace id.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Mapping {
    /// Client profile id.
    pub client: String,
    /// Workspace id.
    pub workspace: String,
}

/// The attribution answer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Decision {
    /// False: refuse the request (nothing is forwarded).
    pub allowed: bool,
    /// The workspace (None when refused).
    pub workspace: Option<String>,
    /// `token`, `profile`, `default`, or `refused`.
    pub via: &'static str,
    /// HTTP status of a refusal.
    pub status: Option<u16>,
    /// Refusal code.
    pub reason: Option<&'static str>,
}

fn granted(workspace: &str, via: &'static str) -> Decision {
    Decision { allowed: true, workspace: Some(workspace.to_string()), via, status: None, reason: None }
}

/// Decide the request's workspace. An unknown `enforcement` word reads as `require_token` (stricter wins).
pub fn decide(
    token_workspace: Option<&str>,
    client: Option<&str>,
    mappings: &[Mapping],
    active: &[String],
    enforcement: &str,
) -> Decision {
    if let Some(ws) = token_workspace.filter(|w| !w.is_empty()) {
        return granted(ws, "token");
    }
    if enforcement != "attribute_only" {
        return Decision {
            allowed: false,
            workspace: None,
            via: "refused",
            status: Some(401),
            reason: Some("credential_required"),
        };
    }
    if let Some(c) = client.filter(|c| !c.is_empty()) {
        if let Some(m) = mappings.iter().find(|m| m.client == c) {
            if active.iter().any(|w| *w == m.workspace) {
                return granted(&m.workspace, "profile");
            }
        }
    }
    granted(WS_DEFAULT, "default")
}

/// Check an admin's mapping request: the profile must be a known client profile and the workspace an active one.
pub fn validate_mapping(
    client: &str,
    workspace: &str,
    clients: &[String],
    active: &[String],
) -> Result<(), &'static str> {
    if !clients.iter().any(|c| c == client) {
        return Err("unknown_client");
    }
    if !active.iter().any(|w| w == workspace) {
        return Err("unknown_workspace");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(c: &str, w: &str) -> Mapping {
        Mapping { client: c.into(), workspace: w.into() }
    }
    fn act() -> Vec<String> {
        vec!["ws_default".into(), "ws_a".into()]
    }

    #[test]
    fn token_wins_over_a_mapped_profile() {
        let d = decide(Some("ws_a"), Some("codex"), &[m("codex", "ws_default")], &act(), "attribute_only");
        assert_eq!((d.allowed, d.workspace.as_deref(), d.via), (true, Some("ws_a"), "token"));
    }

    #[test]
    fn a_token_is_served_even_under_require_token() {
        let d = decide(Some("ws_a"), None, &[], &act(), "require_token");
        assert!(d.allowed && d.via == "token");
    }

    #[test]
    fn a_mapped_profile_lands_in_its_workspace() {
        let d = decide(None, Some("codex"), &[m("codex", "ws_a")], &act(), "attribute_only");
        assert_eq!((d.workspace.as_deref(), d.via), (Some("ws_a"), "profile"));
    }

    #[test]
    fn unmatched_and_unmapped_land_in_the_default() {
        for client in [None, Some(""), Some("claude_code")] {
            let d = decide(None, client, &[m("codex", "ws_a")], &act(), "attribute_only");
            assert_eq!((d.workspace.as_deref(), d.via), (Some("ws_default"), "default"));
        }
    }

    #[test]
    fn a_mapping_to_an_inactive_workspace_is_ignored() {
        let d = decide(None, Some("codex"), &[m("codex", "ws_gone")], &act(), "attribute_only");
        assert_eq!(d.workspace.as_deref(), Some("ws_default"));
    }

    #[test]
    fn require_token_refuses_a_tokenless_request_even_when_mapped() {
        let d = decide(None, Some("codex"), &[m("codex", "ws_a")], &act(), "require_token");
        assert_eq!((d.allowed, d.status, d.reason, d.via), (false, Some(401), Some("credential_required"), "refused"));
        assert!(d.workspace.is_none());
    }

    #[test]
    fn an_unknown_enforcement_word_is_the_strict_one() {
        assert!(!decide(None, None, &[], &act(), "whatever").allowed);
    }

    #[test]
    fn mapping_validation() {
        let clients = vec!["codex".to_string()];
        assert_eq!(validate_mapping("codex", "ws_a", &clients, &act()), Ok(()));
        assert_eq!(validate_mapping("nope", "ws_a", &clients, &act()), Err("unknown_client"));
        assert_eq!(validate_mapping("codex", "ws_x", &clients, &act()), Err("unknown_workspace"));
    }
}
