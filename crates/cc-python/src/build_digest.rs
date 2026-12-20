//! The source digest of the Rust workspace the extension is built from: one half of the build/load handshake.
//!
//! This file is compiled twice: by `build.rs`, which bakes the digest of the tree it builds from into the binary
//! (`CC_SOURCE_DIGEST`), and into the library, which digests the tree on disk when Python asks. One function, so
//! the two disagree only when the sources differ. Inputs: the root `Cargo.toml` and `Cargo.lock`, and for every
//! workspace member listed as `"crates/<name>"`: its `Cargo.toml`, its `build.rs` and every file under `src/`,
//! `data/` and `policy/` (what `include_str!` reads). Dot-files are skipped; a crate's own `target/` and `tests/`, `benches/` are never read (only the three directories
//! above), so test-only edits never make `_core` stale, but a `src/target/` directory is hashed. CRLF is read as LF, so
//! a Windows checkout and a Linux checkout of one commit agree.
use std::fs;
use std::path::{Path, PathBuf};

/// Bumped whenever the inputs or the hashing change; part of the digest, so an old binary never matches.
pub const SCHEME: u32 = 2;
/// The per-crate directories that are hashed.
pub const DIRS: [&str; 3] = ["src", "data", "policy"];

/// Workspace member directories named in the `members = [...]` array of the root manifest's `[workspace]` table as
/// `"crates/<name>"`, sorted. Other tables (`[workspace.dependencies]`, `exclude`, `[patch]`) are not read.
pub fn members(root: &Path) -> Option<Vec<String>> {
    let manifest = fs::read_to_string(root.join("Cargo.toml")).ok()?;
    let mut in_workspace = false;
    let mut in_members = false;
    let mut out: Vec<String> = Vec::new();
    for line in manifest.lines() {
        let t = line.split('#').next().unwrap_or("").trim();
        if t.starts_with('[') && !in_members {
            in_workspace = t == "[workspace]";
            continue;
        }
        if !in_workspace {
            continue;
        }
        let body = if in_members {
            t
        } else if let Some(rest) = t.strip_prefix("members") {
            match rest.trim_start().strip_prefix('=') {
                Some(r) => {
                    in_members = true;
                    r
                }
                None => continue,
            }
        } else {
            continue;
        };
        out.extend(
            body.split('"')
                .skip(1)
                .step_by(2)
                .filter(|s| s.starts_with("crates/") && !s.contains("..") && s.len() < 128)
                .map(str::to_string),
        );
        if body.contains(']') {
            in_members = false;
        }
    }
    out.sort();
    out.dedup();
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

fn walk(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(rd) = fs::read_dir(dir) else { return };
    for e in rd.flatten() {
        let name = e.file_name();
        let name = name.to_string_lossy();
        if name.starts_with('.') {
            continue;
        }
        let p = e.path();
        match e.file_type() {
            Ok(t) if t.is_dir() => walk(&p, out),
            Ok(t) if t.is_file() => out.push(p),
            _ => {}
        }
    }
}

/// Every input file, as paths relative to `root` with `/` separators, sorted; `None` when `root` is not the
/// workspace root.
pub fn inputs(root: &Path) -> Option<Vec<String>> {
    let mut files: Vec<PathBuf> = vec![root.join("Cargo.toml"), root.join("Cargo.lock")];
    for m in members(root)? {
        let dir = root.join(&m);
        files.push(dir.join("Cargo.toml"));
        files.push(dir.join("build.rs"));
        for d in DIRS {
            walk(&dir.join(d), &mut files);
        }
    }
    let mut rel: Vec<String> = files
        .iter()
        .filter(|p| p.is_file())
        .filter_map(|p| p.strip_prefix(root).ok())
        .map(|p| p.to_string_lossy().replace('\\', "/"))
        .collect();
    rel.sort();
    rel.dedup();
    Some(rel)
}

fn lf(bytes: Vec<u8>) -> Vec<u8> {
    if !bytes.contains(&b'\r') {
        return bytes;
    }
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\r' && bytes.get(i + 1) == Some(&b'\n') {
            i += 1;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    out
}

/// `"s<SCHEME>-<32 hex>"`: BLAKE3 over (path, length, LF-normalised content) of every input; `None` when `root`
/// is not a workspace root or an input cannot be read.
pub fn digest(root: &Path) -> Option<String> {
    let mut h = blake3::Hasher::new();
    h.update(&SCHEME.to_le_bytes());
    for rel in inputs(root)? {
        let content = lf(fs::read(root.join(&rel)).ok()?);
        h.update(&(rel.len() as u64).to_le_bytes());
        h.update(rel.as_bytes());
        h.update(&(content.len() as u64).to_le_bytes());
        h.update(&content);
    }
    Some(format!("s{SCHEME}-{}", &h.finalize().to_hex().as_str()[..32]))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tree(name: &str) -> PathBuf {
        let root = std::env::temp_dir().join(format!("cc-digest-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("crates/a/src")).unwrap();
        fs::create_dir_all(root.join("crates/a/target")).unwrap();
        fs::write(root.join("Cargo.toml"), "[workspace]\nmembers = [\"crates/a\"]\n").unwrap();
        fs::write(root.join("Cargo.lock"), "lock\n").unwrap();
        fs::write(root.join("crates/a/Cargo.toml"), "[package]\n").unwrap();
        fs::write(root.join("crates/a/src/lib.rs"), "pub fn f() {}\n").unwrap();
        fs::write(root.join("crates/a/target/junk.o"), "x").unwrap();
        root
    }

    #[test]
    fn a_content_change_or_a_new_file_changes_the_digest() {
        let root = tree("change");
        let a = digest(&root).unwrap();
        assert!(a.starts_with("s2-") && a.len() == 35, "{a}");
        assert_eq!(digest(&root).unwrap(), a);
        fs::write(root.join("crates/a/src/lib.rs"), "pub fn g() {}\n").unwrap();
        let b = digest(&root).unwrap();
        assert_ne!(a, b);
        fs::create_dir_all(root.join("crates/a/data")).unwrap();
        fs::write(root.join("crates/a/data/prices.json"), "{}").unwrap();
        assert_ne!(digest(&root).unwrap(), b);
    }

    #[test]
    fn crlf_target_and_dotfiles_do_not_matter() {
        let root = tree("crlf");
        let a = digest(&root).unwrap();
        fs::write(root.join("crates/a/src/lib.rs"), "pub fn f() {}\r\n").unwrap();
        fs::write(root.join("crates/a/target/more.o"), "y").unwrap();
        fs::create_dir_all(root.join("crates/a/tests")).unwrap();
        fs::create_dir_all(root.join("crates/a/benches")).unwrap();
        fs::write(root.join("crates/a/tests/t.rs"), "fn t() {}").unwrap();
        fs::write(root.join("crates/a/benches/b.rs"), "fn b() {}").unwrap();
        fs::write(root.join("crates/a/src/.swp"), "z").unwrap();
        assert_eq!(digest(&root).unwrap(), a);
    }

    #[test]
    fn a_directory_that_is_not_a_workspace_root_has_no_digest() {
        let root = tree("none");
        fs::write(root.join("Cargo.toml"), "[package]\nname = \"x\"\n").unwrap();
        assert_eq!(digest(&root), None);
        assert_eq!(digest(&root.join("missing")), None);
    }

    #[test]
    fn the_lock_file_and_root_manifest_count_but_tests_and_benches_do_not() {
        let root = tree("lock");
        let a = digest(&root).unwrap();
        fs::create_dir_all(root.join("crates/a/tests")).unwrap();
        fs::write(root.join("crates/a/tests/t.rs"), "fn t() {}").unwrap();
        assert_eq!(digest(&root).unwrap(), a);
        fs::write(root.join("Cargo.lock"), "lock2
").unwrap();
        let b = digest(&root).unwrap();
        assert_ne!(a, b);
        fs::write(root.join("Cargo.toml"), "[workspace]
members = [\"crates/a\"]
# c
").unwrap();
        assert_ne!(digest(&root).unwrap(), b);
    }

    #[test]
    fn only_the_workspace_members_array_names_crates() {
        let root = tree("members");
        fs::write(
            root.join("Cargo.toml"),
            "[workspace]
members = [
  \"crates/b\", # x
  \"crates/a\",
]
exclude = [\"crates/c\"]

[patch.x]
y = { path = \"crates/d\" }
",
        )
        .unwrap();
        assert_eq!(members(&root).unwrap(), vec!["crates/a".to_string(), "crates/b".to_string()]);
    }

    #[test]
    fn a_target_directory_under_src_is_hashed() {
        let root = tree("srctarget");
        let a = digest(&root).unwrap();
        fs::create_dir_all(root.join("crates/a/src/target")).unwrap();
        fs::write(root.join("crates/a/src/target/m.rs"), "x").unwrap();
        assert_ne!(digest(&root).unwrap(), a);
    }
}
