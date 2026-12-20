//! Bakes the source digest of the workspace into the extension (`_core.build_info()["source_digest"]`), so a
//! Python process can tell whether the `_core` it loaded was built from the sources on disk.
#[path = "src/build_digest.rs"]
mod build_digest;

use std::path::Path;

fn main() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join("..");
    let digest = build_digest::digest(&root).unwrap_or_else(|| "unknown".to_string());
    println!("cargo:rustc-env=CC_SOURCE_DIGEST={digest}");
    println!("cargo:rustc-env=CC_BUILD_PROFILE={}", std::env::var("PROFILE").unwrap_or_default());
    let mut features: Vec<String> = std::env::vars()
        .filter_map(|(k, _)| k.strip_prefix("CARGO_FEATURE_").map(|f| f.to_lowercase()))
        .collect();
    features.sort();
    println!("cargo:rustc-env=CC_BUILD_FEATURES={}", features.join(","));
    let rustc = std::env::var("RUSTC").unwrap_or_else(|_| "rustc".to_string());
    let version = std::process::Command::new(rustc)
        .arg("-V")
        .output()
        .ok()
        .and_then(|o| String::from_utf8(o.stdout).ok())
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "unknown".to_string());
    println!("cargo:rustc-env=CC_RUSTC_VERSION={version}");
    // Re-run when any input changes; a directory makes Cargo watch everything below it (new files included).
    // Only existing paths: Cargo re-runs the script on every build for a path that does not exist.
    let mut watch = vec![root.join("Cargo.toml"), root.join("Cargo.lock")];
    for m in build_digest::members(&root).unwrap_or_default() {
        let dir = root.join(&m);
        watch.push(dir.join("Cargo.toml"));
        watch.push(dir.join("build.rs"));
        watch.extend(build_digest::DIRS.iter().map(|d| dir.join(d)));
    }
    for p in watch.iter().filter(|p| p.exists()) {
        println!("cargo:rerun-if-changed={}", p.display());
    }
}
