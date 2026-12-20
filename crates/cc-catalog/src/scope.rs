//! Scope ids. Every node has an immutable id whose prefix names its kind (`org_`, `cat_`, `ns_`); names are
//! separate and may change. The well-known ids exist on every install.
use serde::{Deserialize, Serialize};

/// The one organization of an install (R1 supports one organization per install).
pub const ORG_DEFAULT: &str = "org_default";
/// Local mode's implicit catalog.
pub const CAT_DEFAULT: &str = "cat_default";
/// Local mode's implicit namespace; in shared mode an ordinary namespace.
pub const NS_DEFAULT: &str = "ns_default";
/// The catalog that holds rows written before the hierarchy existed.
pub const CAT_LEGACY: &str = "cat_legacy";
/// Legacy/Unassigned: where every run without an assignment belongs.
pub const NS_UNASSIGNED: &str = "ns_unassigned";

/// The workspace every install has (R2): local mode's only workspace, and where every R1 run and user belongs.
pub const WS_DEFAULT: &str = "ws_default";

/// The longest id, prefix included.
pub const MAX_ID_LEN: usize = 48;

/// A node's kind, in hierarchy order.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// An organization (the root).
    Org,
    /// A catalog, child of an organization.
    Catalog,
    /// A namespace, child of a catalog.
    Namespace,
}

impl Kind {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Org => "org",
            Kind::Catalog => "catalog",
            Kind::Namespace => "namespace",
        }
    }

    /// The kind a node of this kind must have as its parent (`None` for an organization).
    pub fn parent_kind(self) -> Option<Kind> {
        match self {
            Kind::Org => None,
            Kind::Catalog => Some(Kind::Org),
            Kind::Namespace => Some(Kind::Catalog),
        }
    }
}

/// The kind of a well-formed id: a known prefix followed by 1 or more of `[a-z0-9_]`, at most [`MAX_ID_LEN`] bytes.
/// `None` for anything else.
pub fn kind_of(id: &str) -> Option<Kind> {
    if id.len() > MAX_ID_LEN {
        return None;
    }
    const PREFIXES: [(&str, Kind); 3] = [
        ("org_", Kind::Org),
        ("cat_", Kind::Catalog),
        ("ns_", Kind::Namespace),
    ];
    let (kind, rest) = PREFIXES
        .iter()
        .find_map(|(p, k)| id.strip_prefix(p).map(|r| (*k, r)))?;
    let ok = !rest.is_empty()
        && rest
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_');
    ok.then_some(kind)
}

/// Whether `id` is a well-formed workspace id: `ws_` followed by 1 to 45 of `[a-z0-9_]` (at most [`MAX_ID_LEN`]
/// bytes). Workspaces are not hierarchy nodes, so [`kind_of`] does not know them.
pub fn is_workspace_id(id: &str) -> bool {
    id.len() <= MAX_ID_LEN
        && id.strip_prefix("ws_").is_some_and(|rest| {
            !rest.is_empty()
                && rest
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
        })
}

/// Whether `id` is a well-formed project id: `prj_` followed by 1 to 44 of `[a-z0-9_]` (at most [`MAX_ID_LEN`]
/// bytes, the same rule as workspace ids). Projects are not hierarchy nodes, so [`kind_of`] does not know them.
pub fn is_project_id(id: &str) -> bool {
    id.len() <= MAX_ID_LEN
        && id.strip_prefix("prj_").is_some_and(|rest| {
            !rest.is_empty()
                && rest
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
        })
}

/// Whether `id` is a well-formed asset id: `asset_` followed by 1 to 42 of `[a-z0-9_]` (at most [`MAX_ID_LEN`]
/// bytes). Assets are not hierarchy nodes, so [`kind_of`] does not know them; a grant on one is an asset grant.
pub fn is_asset_id(id: &str) -> bool {
    id.len() <= MAX_ID_LEN
        && id.strip_prefix("asset_").is_some_and(|rest| {
            !rest.is_empty()
                && rest
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ids_name_their_kind() {
        assert_eq!(kind_of(ORG_DEFAULT), Some(Kind::Org));
        assert_eq!(kind_of("cat_fin"), Some(Kind::Catalog));
        assert_eq!(kind_of("ns_3f9a"), Some(Kind::Namespace));
    }

    #[test]
    fn malformed_ids_have_no_kind() {
        for bad in [
            "",
            "ns_",
            "NS_x",
            "ns_X",
            "ns_a-b",
            "ns_a/b",
            "team_x",
            "ns_é",
            &format!("ns_{}", "a".repeat(46)),
        ] {
            assert_eq!(kind_of(bad), None, "{bad}");
        }
        assert_eq!(
            kind_of(&format!("ns_{}", "a".repeat(45))),
            Some(Kind::Namespace)
        );
    }

    #[test]
    fn workspace_ids_are_checked_but_have_no_hierarchy_kind() {
        assert!(is_workspace_id(WS_DEFAULT));
        assert!(is_workspace_id(&format!("ws_{}", "a".repeat(45))));
        for bad in [
            "",
            "ws_",
            "WS_a",
            "ws_A",
            "ws_a-b",
            "wsx",
            &format!("ws_{}", "a".repeat(46)),
        ] {
            assert!(!is_workspace_id(bad), "{bad}");
        }
        assert_eq!(kind_of(WS_DEFAULT), None);
    }

    #[test]
    fn project_ids_are_checked_but_have_no_hierarchy_kind() {
        assert!(is_project_id("prj_close"));
        assert!(is_project_id(&format!("prj_{}", "a".repeat(44))));
        for bad in [
            "",
            "prj_",
            "PRJ_a",
            "prj_A",
            "prj_a-b",
            "ws_a",
            &format!("prj_{}", "a".repeat(45)),
        ] {
            assert!(!is_project_id(bad), "{bad}");
        }
        assert_eq!(kind_of("prj_close"), None);
    }

    #[test]
    fn asset_ids_are_checked_but_have_no_hierarchy_kind() {
        assert!(is_asset_id("asset_00000000000000a1"));
        assert!(is_asset_id(&format!("asset_{}", "a".repeat(42))));
        for bad in [
            "",
            "asset_",
            "ASSET_a",
            "asset_A",
            "asset_a-b",
            "ns_a",
            &format!("asset_{}", "a".repeat(43)),
        ] {
            assert!(!is_asset_id(bad), "{bad}");
        }
        assert_eq!(kind_of("asset_a1"), None);
    }
}
