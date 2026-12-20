//! Rules of the dashboard read cache: the key, the freshness classes and the `as_of` stamp. Pure functions; the
//! Python `ReadCache` only stores values and calls these (house rule: the logic is Rust).
//!
//! Tenant isolation is decided here and nowhere else. [`cache_key`] returns `None` (the caller BYPASSES the cache)
//! whenever any part of the key cannot be built, and never guesses a missing part.

use serde::Deserialize;

/// Version prefix of every key. Bump it to drop all old entries.
pub const KEY_VERSION: &str = "v1";

/// What a cache key is built from.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct KeyParts {
    /// Route path, e.g. `/api/overview`.
    pub route: String,
    /// Query parameters that change the answer (name, value). Empty values are dropped; order does not matter.
    #[serde(default)]
    pub query: Vec<(String, String)>,
    /// `local` (single user, loopback) or `shared`.
    pub mode: String,
    /// Scope class the guard resolved: `all` (local only), `org` (an org-wide view) or `workspace`.
    #[serde(default)]
    pub scope: Option<String>,
    /// The request's workspace.
    #[serde(default)]
    pub workspace: Option<String>,
    /// The request's organization.
    #[serde(default)]
    pub org: Option<String>,
    /// Permission class of the route (`read`, ...).
    #[serde(default)]
    pub permission: Option<String>,
    /// Digest naming the visible run set; required for `workspace` scope.
    #[serde(default)]
    pub run_set: Option<String>,
}

fn esc(s: &str) -> String {
    let mut o = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '%' => o.push_str("%25"),
            '|' => o.push_str("%7C"),
            '=' => o.push_str("%3D"),
            '&' => o.push_str("%26"),
            '\n' => o.push_str("%0A"),
            '\r' => o.push_str("%0D"),
            c => o.push(c),
        }
    }
    o
}

fn present(v: &Option<String>) -> Option<&str> {
    v.as_deref().map(str::trim).filter(|s| !s.is_empty())
}

/// The cache key of a read, or `None` when it cannot be built (the call must then bypass the cache).
///
/// Rules: route, permission class, organization and workspace are always required. `local` mode takes scope `all`
/// only; `shared` mode takes `org` or `workspace` only (never `all`), and `workspace` scope also needs the run-set
/// digest, so two workspaces can never share an entry.
pub fn cache_key(p: &KeyParts) -> Option<String> {
    let route = p.route.trim();
    if route.is_empty() || !route.starts_with('/') {
        return None;
    }
    let perm = present(&p.permission)?;
    let org = present(&p.org)?;
    let ws = present(&p.workspace)?;
    let scope = present(&p.scope)?;
    let run_set = match (p.mode.as_str(), scope) {
        // local: the single user sees everything, but a read narrowed to some runs (a run or a session was named) carries
        // the digest of that run set, so its entry is never the unscoped read's (empty when the read is not narrowed)
        ("local", "all") => present(&p.run_set).unwrap_or(""),
        ("shared", "org") => "",
        ("shared", "workspace") => present(&p.run_set)?,
        _ => return None,
    };
    let mut q: Vec<(String, String)> = p
        .query
        .iter()
        .filter(|(k, v)| !k.is_empty() && !v.is_empty())
        .map(|(k, v)| (esc(k), esc(v)))
        .collect();
    q.sort();
    let q = q.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join("&");
    Some(format!(
        "{KEY_VERSION}|{}|{}|{}|{}|{}|{}|{}|{}",
        esc(route),
        esc(perm),
        p.mode,
        esc(scope),
        esc(org),
        esc(ws),
        esc(run_set),
        q
    ))
}

/// The key prefix of a route: every entry of the route (all queries and scopes) starts with it.
pub fn route_prefix(route: &str) -> String {
    format!("{KEY_VERSION}|{}|", esc(route.trim()))
}

/// Freshness rules of one entry, in milliseconds.
#[derive(Debug, Clone, Copy, Deserialize)]
pub struct Rules {
    /// Served as fresh for this long.
    pub ttl_ms: u64,
    /// After the ttl, served stale (with a background refresh) for this long more.
    pub swr_ms: u64,
    /// A value older than this is never served, stale or not.
    pub stale_max_ms: u64,
    /// A failure is remembered as a failure for this long (never as success).
    pub fail_ttl_ms: u64,
}

/// Default failure memory: 5 s (plan R3).
pub const FAIL_TTL_MS: u64 = 5_000;

/// What to do with an entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Freshness {
    /// Serve it.
    Fresh,
    /// Serve it marked stale and refresh in the background.
    Stale,
    /// A remembered failure: fail fast (or serve the last good value, marked stale).
    Failed,
    /// Compute again.
    Expired,
}

impl Freshness {
    /// Name used by the Python binding.
    pub fn name(self) -> &'static str {
        match self {
            Freshness::Fresh => "fresh",
            Freshness::Stale => "stale",
            Freshness::Failed => "failed",
            Freshness::Expired => "expired",
        }
    }
}

/// Class of an entry of `age_ms` that holds a value (`failed` false) or a failure (`failed` true).
pub fn classify(age_ms: u64, failed: bool, r: &Rules) -> Freshness {
    if failed {
        return if age_ms < r.fail_ttl_ms { Freshness::Failed } else { Freshness::Expired };
    }
    if age_ms < r.ttl_ms {
        Freshness::Fresh
    } else if age_ms < r.ttl_ms.saturating_add(r.swr_ms) && age_ms < r.stale_max_ms {
        Freshness::Stale
    } else {
        Freshness::Expired
    }
}

/// May the last good value (age `age_ms`) be served, marked stale, while the live computation fails or is running?
pub fn may_serve_last_good(age_ms: u64, r: &Rules) -> bool {
    age_ms < r.stale_max_ms
}

/// ISO-8601 UTC time of a Unix-millisecond instant (`2026-11-05T12:00:00.000Z`).
pub fn as_of_iso(ms: i64) -> String {
    let days = ms.div_euclid(86_400_000);
    let rem = ms.rem_euclid(86_400_000);
    let (y, m, d) = civil_from_days(days);
    let (h, mi, s, milli) = (rem / 3_600_000, rem / 60_000 % 60, rem / 1000 % 60, rem % 1000);
    format!("{y:04}-{m:02}-{d:02}T{h:02}:{mi:02}:{s:02}.{milli:03}Z")
}

/// Howard Hinnant's days-to-civil conversion.
fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m, d)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn local() -> KeyParts {
        KeyParts {
            route: "/api/overview".into(),
            query: vec![("window".into(), "7d".into()), ("x".into(), "".into())],
            mode: "local".into(),
            scope: Some("all".into()),
            workspace: Some("ws_default".into()),
            org: Some("org_default".into()),
            permission: Some("read".into()),
            run_set: None,
        }
    }

    #[test]
    fn local_key_is_stable_and_normalised() {
        let a = cache_key(&local()).unwrap();
        let mut p = local();
        p.query = vec![("window".into(), "7d".into())]; // the empty value is dropped
        assert_eq!(a, cache_key(&p).unwrap());
        let mut q = local();
        q.query = vec![("b".into(), "2".into()), ("a".into(), "1".into())];
        let mut r = local();
        r.query = vec![("a".into(), "1".into()), ("b".into(), "2".into())];
        assert_eq!(cache_key(&q), cache_key(&r));
        assert!(a.starts_with(&route_prefix("/api/overview")));
    }

    #[test]
    fn every_missing_part_bypasses() {
        let mutations: Vec<fn(&mut KeyParts)> = vec![
            |p| p.route = "".into(),
            |p| p.route = "api/x".into(),
            |p| p.permission = None,
            |p| p.permission = Some("  ".into()),
            |p| p.org = None,
            |p| p.workspace = Some("".into()),
            |p| p.scope = None,
            |p| p.mode = "other".into(),
        ];
        for f in mutations {
            let mut p = local();
            f(&mut p);
            assert_eq!(cache_key(&p), None);
        }
    }

    #[test]
    fn shared_mode_never_takes_scope_all() {
        let mut p = local();
        p.mode = "shared".into();
        assert_eq!(cache_key(&p), None); // scope all in shared mode: refused
        p.scope = Some("org".into());
        assert!(cache_key(&p).is_some());
        let mut l = local();
        l.scope = Some("org".into());
        assert_eq!(cache_key(&l), None); // org scope in local mode: refused
    }

    #[test]
    fn workspace_scope_needs_run_set_and_separates_workspaces() {
        let mut a = local();
        a.mode = "shared".into();
        a.scope = Some("workspace".into());
        assert_eq!(cache_key(&a), None); // no run set: bypass
        a.run_set = Some("abc".into());
        let ka = cache_key(&a).unwrap();
        let mut b = a.clone();
        b.workspace = Some("ws_b".into());
        assert_ne!(ka, cache_key(&b).unwrap());
        let mut c = a.clone();
        c.run_set = Some("abd".into());
        assert_ne!(ka, cache_key(&c).unwrap());
        let mut d = a.clone();
        d.org = Some("org_2".into());
        assert_ne!(ka, cache_key(&d).unwrap());
        let mut e = a.clone();
        e.permission = Some("write".into());
        assert_ne!(ka, cache_key(&e).unwrap());
    }

    #[test]
    fn a_narrowed_local_read_is_its_own_entry() {
        let plain = cache_key(&local()).unwrap();
        let mut n = local();
        n.run_set = Some("abc".into());
        let kn = cache_key(&n).unwrap();
        assert_ne!(plain, kn); // a run-scoped read never shares the unscoped read's entry
        let mut m = local();
        m.run_set = Some("abd".into());
        assert_ne!(kn, cache_key(&m).unwrap());
        let mut blank = local();
        blank.run_set = Some("  ".into());
        assert_eq!(plain, cache_key(&blank).unwrap()); // no digest: the old key, unchanged
    }

    #[test]
    fn delimiters_in_values_cannot_forge_another_key() {
        let mut a = local();
        a.query = vec![("a".into(), "1&b=2".into())];
        let mut b = local();
        b.query = vec![("a".into(), "1".into()), ("b".into(), "2".into())];
        assert_ne!(cache_key(&a), cache_key(&b));
        let mut c = local();
        c.workspace = Some("w|org_default".into());
        assert_ne!(cache_key(&c), cache_key(&local()));
    }

    const R: Rules = Rules { ttl_ms: 15_000, swr_ms: 30_000, stale_max_ms: 600_000, fail_ttl_ms: FAIL_TTL_MS };

    #[test]
    fn freshness_classes() {
        assert_eq!(classify(0, false, &R), Freshness::Fresh);
        assert_eq!(classify(14_999, false, &R), Freshness::Fresh);
        assert_eq!(classify(15_000, false, &R), Freshness::Stale);
        assert_eq!(classify(44_999, false, &R), Freshness::Stale);
        assert_eq!(classify(45_000, false, &R), Freshness::Expired);
        let no_swr = Rules { swr_ms: 0, ..R };
        assert_eq!(classify(15_000, false, &no_swr), Freshness::Expired);
        let capped = Rules { stale_max_ms: 20_000, ..R };
        assert_eq!(classify(25_000, false, &capped), Freshness::Expired); // the stale cap wins over the swr window
    }

    #[test]
    fn failures_are_remembered_briefly_and_never_as_success() {
        assert_eq!(classify(0, true, &R), Freshness::Failed);
        assert_eq!(classify(4_999, true, &R), Freshness::Failed);
        assert_eq!(classify(5_000, true, &R), Freshness::Expired);
        assert_ne!(classify(1, true, &R), Freshness::Fresh);
        assert!(may_serve_last_good(599_999, &R));
        assert!(!may_serve_last_good(600_000, &R));
    }

    #[test]
    fn as_of_formats_utc() {
        assert_eq!(as_of_iso(0), "1970-01-01T00:00:00.000Z");
        assert_eq!(as_of_iso(1_762_300_800_000), "2025-11-05T00:00:00.000Z");
        assert_eq!(as_of_iso(1_762_300_800_123 + 3_600_000 * 13 + 61_000), "2025-11-05T13:01:01.123Z");
        assert_eq!(as_of_iso(-1), "1969-12-31T23:59:59.999Z");
        assert_eq!(as_of_iso(951_782_400_000), "2000-02-29T00:00:00.000Z");
    }
}
