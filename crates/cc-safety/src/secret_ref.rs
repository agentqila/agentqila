//! The one rule for a credential REFERENCE an administrator can set (audit finding H1).
//!
//! A reference names where a secret lives; the server later reads it and sends the value to an endpoint the same
//! administrator configured. So a reference must never be able to name an arbitrary environment variable or file: that
//! would hand `CC_SECRET_KEY`, the encryption key, the database DSN or any readable file to a URL of the admin's choice.
//! This is the rule the OIDC client secret, the MCP, A2A and gateway credentials and the connector secrets already
//! follow (`idp_store.secret_ref_valid` in the Python package), decided here so every caller shares it:
//!
//! - `env:<PREFIX><NAME>`: the variable name is a fixed prefix followed by 1 to 64 of `A-Z 0-9 _`. The prefix is its own
//!   namespace, so a reference can never name one of the install's configuration variables.
//! - `env:<NAME>` for a name the OPERATOR listed (a comma-separated environment variable, set where the process is
//!   started, never through the dashboard). A listed name that starts with `CC_` is ignored: the install's own
//!   variables can never be listed, by mistake or otherwise.
//! - `file:<PATH>`: the path, with symbolic links resolved, lies inside the operator's secrets directory (and is not the
//!   directory itself). A relative path is taken from that directory. No directory configured: no file reference.
//!
//! Anything else is refused with the fixed code [`REFUSED`]. Nothing here reads a secret; the host reads the variable or
//! the file the returned [`Plan`] names.

use std::path::{Component, Path, PathBuf};

/// The fixed refusal code. Never accompanied by the reference's resolved value.
pub const REFUSED: &str = "credential_reference_not_allowed";
/// Prefix of the environment variables a model connection or the evaluation judge may read its key from.
pub const MODEL_ENV_PREFIX: &str = "CC_MODEL_SECRET_";
/// Operator variable: the directory `file:` references of model connections must resolve inside.
pub const MODEL_SECRETS_DIR_ENV: &str = "CC_MODEL_SECRETS_DIR";
/// Operator variable: comma-separated extra variable names (for example `ANTHROPIC_API_KEY`) a reference may name.
pub const MODEL_ENV_ALLOW_ENV: &str = "CC_MODEL_ENV_ALLOW";
/// Plain words for the refusal, for a form or a log line (no input in it).
pub const MODEL_REFUSED_MESSAGE: &str = "Use env:CC_MODEL_SECRET_<NAME> (or a variable the operator listed in CC_MODEL_ENV_ALLOW), or file:<path inside CC_MODEL_SECRETS_DIR>.";

/// Which references are allowed for one kind of credential.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Policy {
    /// Required prefix of an environment variable name.
    pub env_prefix: String,
    /// The secrets directory (empty: no `file:` reference is allowed).
    pub secrets_dir: String,
    /// Extra variable names the operator listed.
    pub env_allow: Vec<String>,
}

fn plain_env_name(n: &str) -> bool {
    let mut cs = n.chars();
    matches!(cs.next(), Some(c) if c.is_ascii_alphabetic() || c == '_') && n.len() <= 128 && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

impl Policy {
    /// A policy from its parts. `allow_csv` is the operator's list; entries that are not a variable name, or that start
    /// with `CC_` (any case: Windows variable names are case-insensitive), are dropped.
    pub fn new(env_prefix: &str, secrets_dir: &str, allow_csv: &str) -> Policy {
        let env_allow = allow_csv
            .split(',')
            .map(str::trim)
            .filter(|n| plain_env_name(n) && !n.to_ascii_uppercase().starts_with("CC_"))
            .map(str::to_string)
            .collect();
        Policy { env_prefix: env_prefix.to_string(), secrets_dir: secrets_dir.trim().to_string(), env_allow }
    }

    /// The model-credential policy for a given secrets directory and operator list.
    pub fn model(secrets_dir: &str, allow_csv: &str) -> Policy {
        Policy::new(MODEL_ENV_PREFIX, secrets_dir, allow_csv)
    }

    /// The model-credential policy of this process: [`MODEL_SECRETS_DIR_ENV`] and [`MODEL_ENV_ALLOW_ENV`].
    pub fn model_from_env() -> Policy {
        let get = |n: &str| std::env::var(n).unwrap_or_default();
        Policy::model(&get(MODEL_SECRETS_DIR_ENV), &get(MODEL_ENV_ALLOW_ENV))
    }
}

/// What the host must read for an allowed reference.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Plan {
    /// Read this environment variable.
    Env(String),
    /// Read this file (the resolved path inside the secrets directory).
    File(PathBuf),
}

/// Whether a reference may name this environment variable.
pub fn env_name_allowed(name: &str, policy: &Policy) -> bool {
    if let Some(rest) = name.strip_prefix(policy.env_prefix.as_str()) {
        if !policy.env_prefix.is_empty() && (1..=64).contains(&rest.len()) && rest.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_') {
            return true;
        }
    }
    policy.env_allow.iter().any(|n| n == name)
}

/// `p` with symbolic links resolved. A tail that does not exist yet is kept as written under its resolved parent (a
/// reference may be saved before the file is put there); a dangling link or any other failure is None.
fn resolve(p: &Path) -> Option<PathBuf> {
    match std::fs::canonicalize(p) {
        Ok(r) => Some(r),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            if std::fs::symlink_metadata(p).is_ok() {
                return None; // a link whose target is missing: where it will point is not known
            }
            let name = p.file_name()?;
            Some(resolve(p.parent()?)?.join(name))
        }
        Err(_) => None,
    }
}

/// For the path of a `file:` reference: the resolved path when it lies inside the policy's secrets directory.
pub fn file_path_inside(path: &str, policy: &Policy) -> Option<PathBuf> {
    if path.is_empty() || path.len() > 512 || path.chars().any(char::is_control) || policy.secrets_dir.is_empty() {
        return None;
    }
    if Path::new(path).components().any(|c| matches!(c, Component::ParentDir)) || path.split(['/', '\\']).any(|s| s == "..") {
        return None;
    }
    let root = std::fs::canonicalize(&policy.secrets_dir).ok()?;
    if !root.is_dir() {
        return None;
    }
    let full = resolve(&root.join(path))?;
    (full != root && full.starts_with(&root)).then_some(full)
}

/// Decide one reference (`env:NAME` or `file:PATH`): what to read, or [`REFUSED`].
pub fn plan(reference: &str, policy: &Policy) -> Result<Plan, &'static str> {
    if let Some(name) = reference.strip_prefix("env:") {
        return if env_name_allowed(name, policy) { Ok(Plan::Env(name.to_string())) } else { Err(REFUSED) };
    }
    if let Some(path) = reference.strip_prefix("file:") {
        return file_path_inside(path, policy).map(Plan::File).ok_or(REFUSED);
    }
    Err(REFUSED)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Names of the install's own secrets and settings: none may ever be named by a reference.
    const INSTALL_SECRETS: [&str; 12] = [
        "CC_SECRET_KEY", "CC_SECRET_KEY_FILE", "CC_ENCRYPTION_KEY", "CC_VAULT_KEY", "CC_METRICS_DSN", "CC_PROXY_DSN", "CC_OIDC_CLIENT", "CC_MCP_SECRET_X",
        "CC_GW_SECRET_X", "CC_MODEL_SECRETS_DIR", "CC_MODEL_ENV_ALLOW", "CC_A2A_PAIRWISE_KEY",
    ];

    fn scratch(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("cc-secret-ref-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(d.join("secrets")).unwrap();
        d
    }

    #[test]
    fn env_reference_needs_the_prefix_or_an_operator_listing() {
        let p = Policy::model("", "");
        assert_eq!(plan("env:CC_MODEL_SECRET_OPENAI", &p), Ok(Plan::Env("CC_MODEL_SECRET_OPENAI".into())));
        for bad in ["env:ANTHROPIC_API_KEY", "env:PATH", "env:HOME", "env:", "env:CC_MODEL_SECRET_", "env:CC_MODEL_SECRET_lower", "env:cc_model_secret_X",
                    "env:CC_MODEL_SECRET_A B", "env: CC_MODEL_SECRET_A", "CC_MODEL_SECRET_A", "vault:x", ""] {
            assert_eq!(plan(bad, &p), Err(REFUSED), "{bad}");
        }
        assert_eq!(plan(&format!("env:CC_MODEL_SECRET_{}", "A".repeat(64)), &p).is_ok(), true);
        assert_eq!(plan(&format!("env:CC_MODEL_SECRET_{}", "A".repeat(65)), &p), Err(REFUSED));
        let listed = Policy::model("", " ANTHROPIC_API_KEY ,OPENAI_API_KEY,, not a name");
        assert_eq!(plan("env:ANTHROPIC_API_KEY", &listed), Ok(Plan::Env("ANTHROPIC_API_KEY".into())));
        assert_eq!(plan("env:OPENAI_API_KEY", &listed), Ok(Plan::Env("OPENAI_API_KEY".into())));
        assert_eq!(plan("env:anthropic_api_key", &listed), Err(REFUSED));
        assert_eq!(plan("env:MISTRAL_API_KEY", &listed), Err(REFUSED));
    }

    #[test]
    fn install_secrets_are_refused_even_when_the_operator_lists_them() {
        let all = INSTALL_SECRETS.join(",") + ",cc_secret_key,Cc_Encryption_Key";
        for p in [Policy::model("", ""), Policy::model("", &all)] {
            assert!(p.env_allow.is_empty());
            for n in INSTALL_SECRETS.iter().copied().chain(["cc_secret_key", "Cc_Encryption_Key"]) {
                assert_eq!(plan(&format!("env:{n}"), &p), Err(REFUSED), "{n}");
                assert!(!env_name_allowed(n, &p), "{n}");
            }
        }
    }

    #[test]
    fn file_reference_must_resolve_inside_the_secrets_directory() {
        let d = scratch("file");
        let dir = d.join("secrets");
        std::fs::write(dir.join("key"), "k").unwrap();
        std::fs::write(d.join("outside"), "o").unwrap();
        std::fs::create_dir_all(dir.join("sub")).unwrap();
        std::fs::write(dir.join("sub").join("k2"), "k").unwrap();
        let p = Policy::model(dir.to_str().unwrap(), "");
        let root = std::fs::canonicalize(&dir).unwrap();
        assert_eq!(plan("file:key", &p), Ok(Plan::File(root.join("key"))));
        assert_eq!(plan("file:sub/k2", &p), Ok(Plan::File(root.join("sub").join("k2"))));
        assert_eq!(plan(&format!("file:{}", dir.join("key").display()), &p), Ok(Plan::File(root.join("key"))));
        assert_eq!(plan("file:not-there-yet", &p), Ok(Plan::File(root.join("not-there-yet"))));
        let outside = d.join("outside");
        for bad in ["file:".to_string(), "file:.".to_string(), "file:../outside".to_string(), "file:sub/../../outside".to_string(), "file:sub\\..\\..\\outside".to_string(),
                    format!("file:{}", outside.display()), format!("file:{}", dir.display()), "file:/etc/passwd".to_string(), "file:C:/Windows/win.ini".to_string(),
                    "file:key\n".to_string(), format!("file:{}", "a".repeat(513))] {
            assert_eq!(plan(&bad, &p), Err(REFUSED), "{bad}");
        }
        // no directory configured, or one that does not exist: no file reference at all
        assert_eq!(plan("file:key", &Policy::model("", "")), Err(REFUSED));
        assert_eq!(plan(&format!("file:{}", dir.join("key").display()), &Policy::model("", "")), Err(REFUSED));
        assert_eq!(plan("file:key", &Policy::model(d.join("missing").to_str().unwrap(), "")), Err(REFUSED));
        // another rule's directory does not count
        assert_eq!(plan(&format!("file:{}", outside.display()), &Policy::model(dir.join("sub").to_str().unwrap(), "")), Err(REFUSED));
        let _ = std::fs::remove_dir_all(&d);
    }

    /// The containment decision without any link (so it runs where symbolic links cannot be created, Windows
    /// included): `..` in every spelling, absolute paths outside, a sibling directory whose name merely starts with the
    /// secrets directory's name, and the directory itself.
    #[test]
    fn containment_holds_without_symbolic_links() {
        let d = scratch("contain");
        let dir = d.join("secrets");
        std::fs::create_dir_all(dir.join("sub")).unwrap();
        std::fs::create_dir_all(d.join("secrets-other")).unwrap();
        std::fs::create_dir_all(d.join("secretsX")).unwrap();
        for f in [dir.join("key"), dir.join("sub").join("k2"), d.join("outside"), d.join("secrets-other").join("key"), d.join("secretsX").join("key")] {
            std::fs::write(f, "k").unwrap();
        }
        let p = Policy::new("CC_X_", dir.to_str().unwrap(), "");
        let root = std::fs::canonicalize(&dir).unwrap();
        let abs = |path: PathBuf| format!("file:{}", path.display());
        // inside: relative, absolute, absolute through the canonical spelling, a file that does not exist yet
        assert_eq!(plan("file:key", &p), Ok(Plan::File(root.join("key"))));
        assert_eq!(plan(&abs(dir.join("sub").join("k2")), &p), Ok(Plan::File(root.join("sub").join("k2"))));
        assert_eq!(plan(&abs(root.join("key")), &p), Ok(Plan::File(root.join("key"))));
        assert_eq!(plan("file:sub/new", &p), Ok(Plan::File(root.join("sub").join("new"))));
        assert_eq!(plan("file:new-dir/new", &p), Ok(Plan::File(root.join("new-dir").join("new"))));
        // `..` is refused wherever it stands, even when the result would be inside
        for bad in ["file:..", "file:../outside", "file:../secrets/key", "file:sub/../key", "file:sub/../../outside", "file:sub\\..\\..\\outside", "file:./../outside",
                    "file:new-dir/../../outside", "file:../secrets-other/key"] {
            assert_eq!(plan(bad, &p), Err(REFUSED), "{bad}");
        }
        assert_eq!(plan(&abs(dir.join("..").join("outside")), &p), Err(REFUSED));
        assert_eq!(plan(&abs(dir.join("sub").join("..").join("..").join("outside")), &p), Err(REFUSED));
        // absolute paths outside: the parent, a sibling sharing the name as a prefix, another root, the directory itself
        for outside in [d.join("outside"), d.join("secrets-other").join("key"), d.join("secretsX").join("key"), d.clone(), dir.clone(), root.clone(),
                        std::env::temp_dir(), d.join("no-such-dir").join("key")] {
            assert_eq!(plan(&abs(outside.clone()), &p), Err(REFUSED), "{}", outside.display());
        }
        for bad in ["file:/", "file:/etc/passwd", "file:\\Windows\\win.ini", "file:C:/Windows/win.ini", "file:C:\\Windows\\win.ini", "file://server/share/key", "file:\\\\server\\share\\key",
                    "file:.", "file:./", "file:"] {
            assert_eq!(plan(bad, &p), Err(REFUSED), "{bad}");
        }
        // the same checks through the secrets directory's canonical spelling as the configured value
        let canon = Policy::new("CC_X_", root.to_str().unwrap(), "");
        assert_eq!(plan("file:key", &canon), Ok(Plan::File(root.join("key"))));
        assert_eq!(plan(&abs(dir.join("key")), &canon), Ok(Plan::File(root.join("key"))));
        assert_eq!(plan(&abs(d.join("secretsX").join("key")), &canon), Err(REFUSED));
        // a secrets "directory" that is a file allows nothing
        assert_eq!(plan("file:key", &Policy::new("CC_X_", dir.join("key").to_str().unwrap(), "")), Err(REFUSED));
        let _ = std::fs::remove_dir_all(&d);
    }

    #[cfg(unix)]
    #[test]
    fn a_symlink_out_of_the_secrets_directory_is_refused() {
        let d = scratch("link");
        let dir = d.join("secrets");
        std::fs::write(d.join("outside"), "o").unwrap();
        std::fs::write(dir.join("real"), "k").unwrap();
        std::os::unix::fs::symlink(d.join("outside"), dir.join("escape")).unwrap();
        std::os::unix::fs::symlink(&d, dir.join("up")).unwrap();
        std::os::unix::fs::symlink(dir.join("real"), dir.join("inside")).unwrap();
        let p = Policy::model(dir.to_str().unwrap(), "");
        assert_eq!(plan("file:escape", &p), Err(REFUSED));
        assert_eq!(plan("file:up/outside", &p), Err(REFUSED));
        assert_eq!(plan("file:up/new-file", &p), Err(REFUSED));
        assert_eq!(plan("file:inside", &p), Ok(Plan::File(std::fs::canonicalize(dir.join("real")).unwrap())));
        let _ = std::fs::remove_dir_all(&d);
    }
}
