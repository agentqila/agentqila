//! The build/load handshake: does the loaded `_core` match the Python package and the sources on disk?
//!
//! Two checks, both decided here; `python/context_compiler/_build.py` only supplies the source root and acts on
//! the status. `core_api`: the binding surface the Python package was written against (bumped by hand in both
//! places when Python starts calling a new `_core` symbol); a mismatch means calls will fail, so Python refuses to
//! import. `source_digest`: `build_digest::digest` of the tree this binary was built from, baked in by `build.rs`,
//! against the same digest of the tree on disk now; a mismatch means the binary is stale.
// pyo3 0.22's #[pyfunction] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::path::Path;

use crate::build_digest;

/// The binding surface version. Bump together with `python/context_compiler/_build.py:CORE_API`.
pub const CORE_API: u32 = 6;
/// The digest `build.rs` computed (`"unknown"` when the build tree was not a workspace root, e.g. an sdist).
pub const BUILT_DIGEST: &str = env!("CC_SOURCE_DIGEST");
/// Cargo profile of this build (`debug` or `release`).
pub const PROFILE: &str = env!("CC_BUILD_PROFILE");

/// Cargo features enabled for this build, comma separated and sorted (empty when none).
pub const FEATURES: &str = env!("CC_BUILD_FEATURES");
/// `rustc -V` at build time (`"unknown"` when it could not be run).
pub const RUSTC: &str = env!("CC_RUSTC_VERSION");
/// The profile `python/dev_build_core.py` builds with (`maturin build --release`).
pub const EXPECTED_PROFILE: &str = "release";
/// The feature set `python/dev_build_core.py` builds with: none.
pub const EXPECTED_FEATURES: &str = "";

/// Warning lines for a build that differs from what `dev_build_core.py` produces: another profile (a debug build is
/// much slower) or another feature set. Empty for the expected build.
pub fn build_warnings(profile: &str, features: &str) -> Vec<String> {
    let mut out = Vec::new();
    if profile != EXPECTED_PROFILE {
        out.push(format!("built with the {profile} profile, expected {EXPECTED_PROFILE} (dev_build_core.py)"));
    }
    if features != EXPECTED_FEATURES {
        out.push(format!("built with features [{features}], expected [{EXPECTED_FEATURES}] (dev_build_core.py)"));
    }
    out
}

/// The handshake outcome. `incompatible`: the Python package needs another binding surface. `stale`: built from
/// other sources than the tree on disk. `match`: same sources. `no_source`: no workspace tree to compare against
/// (an installed wheel). `unknown_build`: the binary carries no digest.
pub fn check(root: Option<&str>, required_api: u32) -> (&'static str, Option<String>) {
    if required_api != CORE_API {
        return ("incompatible", None);
    }
    let source = root.and_then(|r| build_digest::digest(Path::new(r)));
    let status = match &source {
        None => "no_source",
        Some(_) if BUILT_DIGEST == "unknown" => "unknown_build",
        Some(s) if s == BUILT_DIGEST => "match",
        Some(_) => "stale",
    };
    (status, source)
}

/// `{"version", "core_api", "source_digest", "digest_scheme", "profile", "features", "rustc", "warnings"}`.
#[pyfunction]
pub fn build_info(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    d.set_item("version", env!("CARGO_PKG_VERSION"))?;
    d.set_item("core_api", CORE_API)?;
    d.set_item("source_digest", BUILT_DIGEST)?;
    d.set_item("digest_scheme", build_digest::SCHEME)?;
    d.set_item("profile", PROFILE)?;
    d.set_item("features", FEATURES)?;
    d.set_item("rustc", RUSTC)?;
    d.set_item("warnings", build_warnings(PROFILE, FEATURES))?;
    Ok(d.into())
}

/// The source digest of the workspace at `root`, or None when `root` is not a workspace root.
#[pyfunction]
pub fn source_digest(py: Python<'_>, root: &str) -> Option<String> {
    let root = root.to_string();
    py.detach(move || build_digest::digest(Path::new(&root)))
}

/// `{"status", "built", "source", "core_api", "required_api", "version", "profile", "features", "rustc",
/// "warnings"}`; see [`check`] for the statuses.
#[pyfunction]
#[pyo3(signature = (root, required_api))]
pub fn build_check(py: Python<'_>, root: Option<String>, required_api: u32) -> PyResult<Py<PyAny>> {
    let (status, source) = py.detach(move || check(root.as_deref(), required_api));
    let d = PyDict::new(py);
    d.set_item("status", status)?;
    d.set_item("built", BUILT_DIGEST)?;
    d.set_item("source", source)?;
    d.set_item("core_api", CORE_API)?;
    d.set_item("required_api", required_api)?;
    d.set_item("version", env!("CARGO_PKG_VERSION"))?;
    d.set_item("profile", PROFILE)?;
    d.set_item("features", FEATURES)?;
    d.set_item("rustc", RUSTC)?;
    d.set_item("warnings", build_warnings(PROFILE, FEATURES))?;
    Ok(d.into())
}

/// Registers the handshake functions and `CORE_API`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("CORE_API", CORE_API)?;
    m.add_function(wrap_pyfunction!(build_info, m)?)?;
    m.add_function(wrap_pyfunction!(source_digest, m)?)?;
    m.add_function(wrap_pyfunction!(build_check, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_wrong_api_is_incompatible_before_any_digest() {
        assert_eq!(check(Some("/definitely/not/here"), CORE_API + 1).0, "incompatible");
    }

    #[test]
    fn a_debug_build_or_another_feature_set_warns() {
        assert!(build_warnings("release", "").is_empty());
        assert_eq!(build_warnings("debug", "").len(), 1);
        assert!(build_warnings("release", "extra")[0].contains("features [extra]"));
        assert_eq!(build_warnings("debug", "a,b").len(), 2);
    }

    #[test]
    fn no_root_or_a_non_workspace_root_has_no_source() {
        assert_eq!(check(None, CORE_API), ("no_source", None));
        let dir = std::env::temp_dir().join(format!("cc-bi-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(check(dir.to_str(), CORE_API).0, "no_source");
    }

    #[test]
    fn the_tree_this_test_was_built_from_matches() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join("..");
        assert_eq!(check(root.to_str(), CORE_API).0, "match", "built {BUILT_DIGEST}");
    }
}
