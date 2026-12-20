//! The install mode: `local` (one person on loopback, the default) or `shared` (a shared or Docker install).
use serde::{Deserialize, Serialize};

/// How this install is deployed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InstallMode {
    /// One person on their own machine: one implicit organization, catalog and namespace, no scope checks.
    Local,
    /// A shared or Docker install: the hierarchy, grants and scoped reads are on.
    Shared,
}

impl InstallMode {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            InstallMode::Local => "local",
            InstallMode::Shared => "shared",
        }
    }
}

/// Why a mode cannot be used.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ModeError {
    /// `local` was asked for, but the server binds a non-loopback address: other people could reach an install
    /// that does no scope checks.
    LocalOffLoopback,
}

impl ModeError {
    /// The stable error code.
    pub fn code(self) -> &'static str {
        match self {
            ModeError::LocalOffLoopback => "local_mode_off_loopback",
        }
    }
}

/// The resolved mode, and a warning code when the setting was not understood.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ModeResolution {
    /// The mode to run in.
    pub mode: InstallMode,
    /// `Some("unknown_value_treated_as_shared")` when the value was neither `local` nor `shared`.
    pub warning: Option<&'static str>,
}

/// Resolve the `CC_INSTALL_MODE` value (`None` or empty when unset) for a server that binds a loopback address or
/// not. Unset: `local` on loopback, `shared` otherwise. Any value other than `local` or `shared` means `shared`
/// (the stricter reading wins). `local` on a non-loopback bind is refused.
pub fn resolve_mode(value: Option<&str>, loopback: bool) -> Result<ModeResolution, ModeError> {
    let v = value.unwrap_or("").trim().to_ascii_lowercase();
    let ok = |mode| {
        Ok(ModeResolution {
            mode,
            warning: None,
        })
    };
    match v.as_str() {
        "" if loopback => ok(InstallMode::Local),
        "" => ok(InstallMode::Shared),
        "local" if loopback => ok(InstallMode::Local),
        "local" => Err(ModeError::LocalOffLoopback),
        "shared" => ok(InstallMode::Shared),
        _ => Ok(ModeResolution {
            mode: InstallMode::Shared,
            warning: Some("unknown_value_treated_as_shared"),
        }),
    }
}

/// Whether the workspace hierarchy is on for this install. A shared install always has it. A local install has it
/// unless `CC_LOCAL_WORKSPACES` (`value`, `None` or empty when unset) is `off`, `0`, `false`, `no` or `disabled`
/// (any case): the default is on, and any other value keeps it on. Off restores the single implicit workspace.
pub fn workspaces_enabled(mode: InstallMode, value: Option<&str>) -> bool {
    if mode == InstallMode::Shared {
        return true;
    }
    let v = value.unwrap_or("").trim().to_ascii_lowercase();
    !matches!(v.as_str(), "off" | "0" | "false" | "no" | "disabled")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unset_follows_the_bind_address() {
        assert_eq!(resolve_mode(None, true).unwrap().mode, InstallMode::Local);
        assert_eq!(
            resolve_mode(Some("  "), false).unwrap().mode,
            InstallMode::Shared
        );
    }

    #[test]
    fn local_off_loopback_is_refused_and_shared_is_always_allowed() {
        assert_eq!(
            resolve_mode(Some("LOCAL"), false),
            Err(ModeError::LocalOffLoopback)
        );
        assert_eq!(
            resolve_mode(Some("local"), true).unwrap().mode,
            InstallMode::Local
        );
        assert_eq!(
            resolve_mode(Some("shared"), true).unwrap().mode,
            InstallMode::Shared
        );
    }

    #[test]
    fn an_unknown_value_is_shared_with_a_warning() {
        let r = resolve_mode(Some("multi"), true).unwrap();
        assert_eq!(r.mode, InstallMode::Shared);
        assert_eq!(r.warning, Some("unknown_value_treated_as_shared"));
    }

    #[test]
    fn workspaces_default_on_and_only_a_clear_off_disables_them() {
        for v in [None, Some(""), Some("on"), Some("1"), Some("true"), Some("banana")] {
            assert!(workspaces_enabled(InstallMode::Local, v), "{v:?}");
        }
        for v in ["off", "OFF", " 0 ", "false", "No", "disabled"] {
            assert!(!workspaces_enabled(InstallMode::Local, Some(v)), "{v}");
        }
        assert!(workspaces_enabled(InstallMode::Shared, Some("off")), "shared never switches off");
    }
}
