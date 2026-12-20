//! The connector egress check: the cc-catalog outbound rules, applied to a URL before the first byte and to every
//! redirect target. Pure: the host resolves names and then calls `cc_catalog::outbound::pick_answer`.
use cc_catalog::outbound::{plan_host, url_check, url_precheck, HostPlan, UrlVerdict};
use serde_json::{json, Value};

/// The verdict on a target.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Target {
    /// Refused, with a stable reason.
    Refused(&'static str),
    /// A literal address that passed: connect to it.
    Connect(String),
    /// A name: resolve, then validate every answer (`loopback_only` for `localhost` in a local install).
    Resolve {
        /// Every answer must be loopback.
        loopback_only: bool,
    },
}

/// (scheme, host, has_credentials) of an absolute URL; `None` when it is not one.
pub fn split(url: &str) -> Option<(String, String, bool)> {
    let u = url_precheck(url)?;
    let (scheme, rest) = u.split_once("://")?;
    let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
    let (cred, hostport) = match auth.rsplit_once('@') {
        Some((c, h)) => (!c.is_empty(), h),
        None => (false, auth),
    };
    let host = if let Some(r) = hostport.strip_prefix('[') {
        r.split(']').next().unwrap_or("").to_string()
    } else {
        match hostport.rsplit_once(':') {
            Some((h, p)) if p.chars().all(|c| c.is_ascii_digit()) => h.to_string(),
            _ => hostport.to_string(),
        }
    };
    Some((scheme.to_ascii_lowercase(), host, cred))
}

/// Judge a connector target. Shared mode: https only, no loopback or private ranges. Local mode: http allowed, loopback
/// and `localhost` allowed (a stub or a collector on this machine). Link-local, metadata names, unspecified and
/// multicast are refused in both.
pub fn check_target(url: &str, shared: bool) -> Target {
    let Some((scheme, host, cred)) = split(url) else { return Target::Refused("bad_url") };
    if cred {
        return Target::Refused("credentials_in_url");
    }
    if scheme != "http" && scheme != "https" {
        return Target::Refused("scheme");
    }
    if url_check(&scheme, &host, cred, shared, shared) == UrlVerdict::Refused {
        return Target::Refused("egress_refused");
    }
    match plan_host(&host, shared, !shared) {
        HostPlan::Refused => Target::Refused("egress_refused"),
        HostPlan::Connect(ip) => Target::Connect(ip),
        HostPlan::Resolve { loopback_only } => Target::Resolve { loopback_only },
    }
}

/// [`check_target`] as JSON for hosts.
pub fn check_target_json(url: &str, shared: bool) -> Value {
    match check_target(url, shared) {
        Target::Refused(r) => json!({"ok": false, "reason": r}),
        Target::Connect(ip) => json!({"ok": true, "plan": "connect", "ip": ip}),
        Target::Resolve { loopback_only } => json!({"ok": true, "plan": "resolve", "loopback_only": loopback_only}),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn refused(u: &str, shared: bool) -> bool {
        matches!(check_target(u, shared), Target::Refused(_))
    }

    #[test]
    fn ssrf_matrix() {
        // always refused, local or shared
        for u in [
            "http://169.254.169.254/latest/meta-data", "https://169.254.169.254/", "http://metadata.google.internal/", "http://[fe80::1]/",
            "http://0.0.0.0/", "http://224.0.0.1/", "http://2852039166/", "http://0xA9FEA9FE/", "http://[::ffff:169.254.169.254]/",
            "ftp://example.com/", "file:///etc/passwd", "https://user:pw@example.com/", "https:///x", "not a url", "",
        ] {
            assert!(refused(u, false), "local {u}");
            assert!(refused(u, true), "shared {u}");
        }
        // shared: loopback, private, localhost, plain http refused
        for u in [
            "https://127.0.0.1/", "https://localhost/x", "https://10.0.0.5/", "https://192.168.1.1/", "https://172.16.0.1/",
            "https://[::1]/", "http://example.com/", "https://[::ffff:10.0.0.1]/",
        ] {
            assert!(refused(u, true), "shared {u}");
        }
        // local: loopback and http allowed (a collector or stub on this machine)
        for u in ["http://127.0.0.1:4318/v1/logs", "http://localhost:8080/x", "http://[::1]:9000/"] {
            assert!(!refused(u, false), "local {u}");
        }
        // a public name or literal passes and is resolved or connected by the host
        assert!(matches!(check_target("https://hooks.example.com/x", true), Target::Resolve { loopback_only: false }));
        assert!(matches!(check_target("https://8.8.8.8/", true), Target::Connect(_)));
        assert!(matches!(check_target("http://localhost:1/", false), Target::Resolve { loopback_only: true }));
    }

    #[test]
    fn redirect_targets_use_the_same_check() {
        assert!(refused("http://169.254.169.254/", true));
        assert!(!refused("https://hooks.example.com/next", true));
    }
}
