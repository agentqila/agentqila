//! Outbound URL decisions (security review F-01, F-07, F-08), moved out of `outbound_url.py` so the rules live in one
//! place and the language bindings only do I/O (DNS lookups, sockets, TLS, environment reading).
//!
//! What is decided here, never on the caller's side:
//!
//! - which address is refused: link-local, unspecified and multicast always (IPv4-mapped IPv6 judged as its IPv4
//!   address); in shared mode also everything that is not a global unicast address ([`address_allowed`]);
//! - which host *spellings* are refused: the integer, octal, hex and short IPv4 forms a resolver would accept
//!   (`2130706433`, `127.1`, `0x7f.1`, `0177.0.0.1`) are refused outright ([`host_ip`]), and the metadata names always,
//!   `localhost` in shared mode;
//! - which of a set of DNS answers to connect to ([`pick_answer`]): every answer must pass, then the first is used;
//! - the URL scheme and credential rules ([`url_check`]);
//! - the `CC_OUTBOUND_PROXY` shape ([`proxy_check`]) and `NO_PROXY` matching ([`no_proxy_match`]).
//!
//! The decisions are pure: no lookup happens here. The caller resolves the name, hands the answers in, and connects to
//! the address that comes back (the pin).

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

/// Contract number a binding checks before it trusts these functions (a core without it fails closed).
pub const OUTBOUND_CONTRACT: u32 = 1;

/// Cloud metadata host names, refused in every mode.
pub const METADATA_NAMES: [&str; 4] = ["metadata.google.internal", "metadata.goog", "instance-data", "instance-data.ec2.internal"];

fn norm_name(host: &str) -> String {
    host.to_lowercase().trim_end_matches('.').to_string()
}

/// A metadata host name (any case, optional trailing dot).
pub fn is_metadata_name(host: &str) -> bool {
    let n = norm_name(host);
    METADATA_NAMES.contains(&n.as_str())
}

/// `localhost` or any `*.localhost` name.
pub fn is_localhost_name(host: &str) -> bool {
    let n = norm_name(host);
    n == "localhost" || n.ends_with(".localhost")
}

// --- address literals --------------------------------------------------------------------------------------------------

fn dotted_quad(s: &str) -> Option<Ipv4Addr> {
    // strict: four decimal octets, no leading zeros (std's parser already refuses those), nothing else
    if s.split('.').count() != 4 || !s.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
        return None;
    }
    s.parse().ok()
}

fn numeric_label(label: &str) -> bool {
    if !label.is_empty() && label.bytes().all(|b| b.is_ascii_digit()) {
        return true;
    }
    let b = label.as_bytes();
    b.len() >= 2 && b[0] == b'0' && (b[1] == b'x' || b[1] == b'X') && b[2..].iter().all(|c| c.is_ascii_hexdigit())
}

fn parse_v6(s: &str) -> Option<Ipv6Addr> {
    let (addr, scope) = match s.split_once('%') {
        Some((a, sc)) => {
            if sc.is_empty() || sc.contains('%') || sc.contains('/') {
                return None;
            }
            (a, true)
        }
        None => (s, false),
    };
    let _ = scope;
    addr.parse().ok()
}

/// An address as the resolver hands it back: IPv4, or IPv6 with an optional `%scope` (dropped; it never changes the
/// decision). `None` when it does not parse.
pub fn parse_ip(text: &str) -> Option<IpAddr> {
    if text.contains(':') {
        parse_v6(text).map(IpAddr::V6)
    } else {
        text.parse::<Ipv4Addr>().ok().map(IpAddr::V4)
    }
}

/// The host normalised for the address checks. `Ok(None)`: a DNS name. `Ok(Some(ip))`: an address literal, an
/// IPv4-mapped IPv6 literal replaced by its IPv4 address. `Err(())`: a malformed IPv6 literal or a numeric IPv4 form
/// that is not strict dotted-decimal, refused outright.
#[allow(clippy::result_unit_err)]
pub fn host_ip(host: &str) -> Result<Option<IpAddr>, ()> {
    let name = norm_name(host);
    if name.contains(':') {
        let ip = parse_v6(&name).ok_or(())?;
        return Ok(Some(ip.to_ipv4_mapped().map_or(IpAddr::V6(ip), IpAddr::V4)));
    }
    let last = name.rsplit('.').next().unwrap_or("");
    if numeric_label(last) {
        return dotted_quad(&name).map(|v| Some(IpAddr::V4(v))).ok_or(());
    }
    Ok(None)
}

fn v4_in(ip: Ipv4Addr, base: [u8; 4], bits: u32) -> bool {
    let mask = if bits == 0 { 0 } else { u32::MAX << (32 - bits) };
    (u32::from(ip) & mask) == (u32::from_be_bytes(base) & mask)
}

fn v6_in(ip: Ipv6Addr, base: u128, bits: u32) -> bool {
    let mask = if bits == 0 { 0 } else { u128::MAX << (128 - bits) };
    (u128::from(ip) & mask) == (base & mask)
}

fn v4_private(ip: Ipv4Addr) -> bool {
    const NETS: [([u8; 4], u32); 14] = [
        ([0, 0, 0, 0], 8),
        ([10, 0, 0, 0], 8),
        ([127, 0, 0, 0], 8),
        ([169, 254, 0, 0], 16),
        ([172, 16, 0, 0], 12),
        ([192, 0, 0, 0], 29),
        ([192, 0, 0, 170], 31),
        ([192, 0, 2, 0], 24),
        ([192, 168, 0, 0], 16),
        ([198, 18, 0, 0], 15),
        ([198, 51, 100, 0], 24),
        ([203, 0, 113, 0], 24),
        ([240, 0, 0, 0], 4),
        ([255, 255, 255, 255], 32),
    ];
    NETS.iter().any(|(b, bits)| v4_in(ip, *b, *bits))
}

fn v6_private(ip: Ipv6Addr) -> bool {
    const NETS: [(u128, u32); 10] = [
        (1, 128),                                   // ::1
        (0, 128),                                   // ::
        (0xffff_0000_0000, 96),                     // ::ffff:0:0/96
        (0x0100u128 << 112, 64),                    // 100::/64
        (0x2001u128 << 112, 23),                    // 2001::/23
        ((0x2001u128 << 112) | (2u128 << 96), 48),  // 2001:2::/48
        ((0x2001u128 << 112) | (0xdb8u128 << 96), 32), // 2001:db8::/32
        ((0x2001u128 << 112) | (0x10u128 << 96), 28), // 2001:10::/28
        (0xfc00u128 << 112, 7),                     // fc00::/7
        (0xfe80u128 << 112, 10),                    // fe80::/10
    ];
    NETS.iter().any(|(b, bits)| v6_in(ip, *b, *bits))
}

fn is_link_local(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => v.is_link_local(),
        IpAddr::V6(v) => v6_in(v, 0xfe80u128 << 112, 10),
    }
}

fn is_multicast(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => v.is_multicast(),
        IpAddr::V6(v) => v.is_multicast(),
    }
}

/// Link-local, unspecified or multicast: never a legitimate target in any mode.
pub fn never(ip: IpAddr) -> bool {
    is_link_local(ip) || ip.is_unspecified() || is_multicast(ip)
}

/// Whether a gateway may connect to `ip`: a global unicast address; a loopback address only when `loopback`; never
/// private, shared (100.64/10), ULA, link-local, unspecified, multicast, reserved, IPv4-mapped / IPv4-compatible IPv6,
/// NAT64, 6to4 or Teredo.
pub fn address_allowed(ip: IpAddr, loopback: bool) -> bool {
    match ip {
        IpAddr::V6(v) => {
            let n = u128::from(v);
            let nat64 = v6_in(v, 0x0064_ff9b_u128 << 96, 96);
            if v.to_ipv4_mapped().is_some() || (n >> 112) == 0x2002 || (n >> 96) == 0x2001_0000 || nat64 || ((n >> 32) == 0 && !v.is_loopback())
            {
                return false;
            }
            if v.is_loopback() {
                return loopback;
            }
            !v6_private(v) && !v.is_multicast()
        }
        IpAddr::V4(v) => {
            if v.is_loopback() {
                return loopback;
            }
            !v4_in(v, [100, 64, 0, 0], 10) && !v4_private(v) && !v.is_multicast()
        }
    }
}

/// An address the outbound rules refuse: the never-rules always, and in `shared` mode anything `address_allowed`
/// (without loopback) does not allow. An IPv4-mapped IPv6 address is judged as its IPv4 address.
pub fn address_refused(ip: IpAddr, shared: bool) -> bool {
    let ip = match ip {
        IpAddr::V6(v) => v.to_ipv4_mapped().map_or(ip, IpAddr::V4),
        v => v,
    };
    never(ip) || (shared && !address_allowed(ip, false))
}

/// `never_reachable_host`: a link-local / unspecified / multicast literal (any spelling), a malformed or non-strict
/// numeric spelling, or a metadata name. No lookup.
pub fn never_reachable_host(host: &str) -> bool {
    if is_metadata_name(host) {
        return true;
    }
    match host_ip(host) {
        Ok(Some(ip)) => never(ip),
        Ok(None) => false,
        Err(()) => true,
    }
}

// --- connect-time decisions --------------------------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
/// What to do with a host before any lookup.
pub enum HostPlan {
    /// The host may not be called.
    /// Refused.
    Refused,
    /// An address literal that passed: connect to this.
    Connect(String),
    /// A name: resolve it, then call [`pick_answer`]. `loopback_only`: the name is `localhost` and loopback is allowed
    /// by the caller, so every answer must be a loopback address.
    Resolve {
        /// Every answer must be a loopback address.
        loopback_only: bool,
    },
}

/// Step one of `resolve_validated`: judge the host before any lookup. `loopback_ok`: a loopback literal or `localhost`
/// stays allowed in shared mode too (the SSO provider on this machine); a DNS name that resolves to loopback is never
/// exempted.
pub fn plan_host(host: &str, shared: bool, loopback_ok: bool) -> HostPlan {
    let name = norm_name(host);
    if name.is_empty() || METADATA_NAMES.contains(&name.as_str()) {
        return HostPlan::Refused;
    }
    let Ok(ip) = host_ip(&name) else { return HostPlan::Refused };
    let local_ok = loopback_ok && (name == "localhost" || ip.is_some_and(|i| i.is_loopback()));
    let shared = shared && !local_ok; // still never link-local / unspecified / multicast
    if shared && is_localhost_name(&name) {
        return HostPlan::Refused;
    }
    if local_ok && ip.is_none() {
        return HostPlan::Resolve { loopback_only: true };
    }
    match ip {
        Some(i) if address_refused(i, shared) => HostPlan::Refused,
        Some(i) => HostPlan::Connect(i.to_string()),
        None => HostPlan::Resolve { loopback_only: false },
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
/// The outcome of validating a set of DNS answers.
pub enum Pick {
    /// Connect to this answer (verbatim, scope id kept).
    Address(String),
    /// Refused.
    Refused,
    /// The lookup returned nothing: the caller raises its "no address" I/O error.
    NoAddress,
}

fn parse_answer(a: &str) -> Option<IpAddr> {
    let bare = a.split('%').next().unwrap_or("");
    bare.parse().ok()
}

/// Step two of `resolve_validated`: validate every DNS answer and pick the one to connect to (the first). Any answer
/// that does not parse or is refused refuses the whole name. `loopback_only` names (see [`HostPlan`]) accept loopback
/// answers only and are pinned to `127.0.0.1` when any answer is IPv4, else `::1`.
pub fn pick_answer(answers: &[String], shared: bool, loopback_only: bool) -> Pick {
    if loopback_only {
        let mut any_v4 = false;
        for a in answers {
            match parse_answer(a) {
                Some(ip) if ip.is_loopback() => any_v4 |= ip.is_ipv4(),
                _ => return Pick::Refused,
            }
        }
        return Pick::Address(if any_v4 { "127.0.0.1" } else { "::1" }.to_string());
    }
    for a in answers {
        match parse_answer(a) {
            Some(ip) if !address_refused(ip, shared) => {}
            _ => return Pick::Refused,
        }
    }
    answers.first().map_or(Pick::NoAddress, |a| Pick::Address(a.clone()))
}

/// `host_resolves_refused` precondition: a name (not a literal, not `localhost`) is worth resolving.
pub fn is_resolvable_name(host: &str) -> bool {
    let name = norm_name(host);
    if name == "localhost" {
        return false;
    }
    matches!(host_ip(&name), Ok(None))
}

// --- URL checks --------------------------------------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
/// The outcome of the scheme, credential and host rules.
pub enum UrlVerdict {
    /// Refused.
    Refused,
    /// Allowed as it stands (an address literal that passed).
    Allowed,
    /// A name: the caller resolves it ([`plan_host`] / [`pick_answer`]); an unresolvable name is still allowed.
    ResolveName,
}

/// The text of a URL when it is worth parsing: a non-empty string of at most 2048 characters, trimmed.
pub fn url_precheck(url: &str) -> Option<&str> {
    if url.trim().is_empty() || url.chars().count() > 2048 {
        None
    } else {
        Some(url.trim())
    }
}

/// The scheme, host and credential rules of `check_outbound_url` for an already split URL (`host` as the parser gives
/// it, `has_credentials`: user name or password present).
pub fn url_check(scheme: &str, host: &str, has_credentials: bool, https_only: bool, shared: bool) -> UrlVerdict {
    let name = norm_name(host);
    let scheme_ok = scheme == "https" || (!https_only && scheme == "http");
    if !scheme_ok || name.is_empty() || has_credentials || METADATA_NAMES.contains(&name.as_str()) {
        return UrlVerdict::Refused;
    }
    let Ok(ip) = host_ip(&name) else { return UrlVerdict::Refused };
    if ip.is_some_and(never) {
        return UrlVerdict::Refused;
    }
    if shared && is_localhost_name(&name) {
        return UrlVerdict::Refused;
    }
    match ip {
        Some(i) if shared && !address_allowed(i, false) => UrlVerdict::Refused,
        Some(_) => UrlVerdict::Allowed,
        None => UrlVerdict::ResolveName,
    }
}

// --- corporate proxy ---------------------------------------------------------------------------------------------------

/// `CC_OUTBOUND_PROXY` shape for an already split value: http or https, a host, no path beyond `/`, no query or
/// fragment, never a link-local/unspecified/multicast address or a metadata name. Returns the port to use (the given
/// one, else 443 for https and 80 for http), or `None` when refused. The caller then resolves the host with
/// `loopback_ok` and applies [`pick_answer`].
pub fn proxy_check(scheme: &str, host: &str, port: Option<u16>, path: &str, query: &str, fragment: &str) -> Option<u16> {
    let name = norm_name(host);
    if (scheme != "http" && scheme != "https")
        || name.is_empty()
        || !(path.is_empty() || path == "/")
        || !query.is_empty()
        || !fragment.is_empty()
        || never_reachable_host(&name)
    {
        return None;
    }
    Some(port.unwrap_or(if scheme == "https" { 443 } else { 80 }))
}

/// `NO_PROXY` matching: comma separated exact names, `.suffix` entries (the bare name matches too) and `*`.
pub fn no_proxy_match(host: &str, no_proxy: &str) -> bool {
    let name = norm_name(host);
    for tok in no_proxy.split(',') {
        let tok = norm_name(tok.trim());
        if tok == "*" {
            return true;
        }
        if !tok.is_empty() {
            let bare = tok.trim_start_matches('.');
            if name == bare || name.ends_with(&format!(".{bare}")) {
                return true;
            }
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_resolver_answer_parses_with_or_without_a_scope() {
        assert_eq!(parse_ip("8.8.8.8"), Some(IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8))));
        assert!(parse_ip("fe80::1%eth0").is_some_and(|ip| never(ip)));
        assert!(parse_ip("::1%lo").is_some_and(|ip| ip.is_loopback()));
        for bad in ["", "1.2.3", "::g", "fe80::1%", "::1%%", "010.0.0.1", " 1.2.3.4"] {
            assert_eq!(parse_ip(bad), None, "{bad:?}");
        }
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }
    fn answers(a: &[&str]) -> Vec<String> {
        a.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn host_ip_spellings() {
        // (host, expected): Ok(None) name, Ok(Some) literal, Err refused spelling
        let ok_none = ["example.com", "localhost", "a.b.c.d.example", "1password.com", "10.example.com", "x.0x.com"];
        for h in ok_none {
            assert_eq!(host_ip(h), Ok(None), "{h}");
        }
        let literals = [("8.8.8.8", "8.8.8.8"), ("127.0.0.1", "127.0.0.1"), ("::1", "::1"), ("::ffff:127.0.0.1", "127.0.0.1"), ("::ffff:7f00:1", "127.0.0.1"), ("169.254.169.254.", "169.254.169.254"), ("[::1]".trim_matches(|c| c == '[' || c == ']'), "::1"), ("fe80::1%eth0", "fe80::1")];
        for (h, want) in literals {
            assert_eq!(host_ip(h), Ok(Some(ip(want))), "{h}");
        }
        let refused = [
            "2130706433", "127.1", "0x7f.1", "0x7f000001", "0177.0.0.1", "127.0.0.01", "127.0.0", "1.2.3.4.5", "0x", "4294967295",
            "169.254.43518", "0251.0376.0251.0376", "::ffff:1.2.3", "fe80::1%", "::1/128", "12345::", "1:2:3:4:5:6:7:8:9", "1.2.3.256",
        ];
        for h in refused {
            assert_eq!(host_ip(h), Err(()), "{h}");
        }
    }

    #[test]
    fn address_tables() {
        // (address, never, allowed_without_loopback, allowed_with_loopback)
        let t = [
            ("169.254.169.254", true, false, false),
            ("0.0.0.0", true, false, false),
            ("224.0.0.1", true, false, false),
            ("::", true, false, false),
            ("ff02::1", true, false, false),
            ("fe80::1", true, false, false),
            ("127.0.0.1", false, false, true),
            ("::1", false, false, true),
            ("10.0.0.1", false, false, false),
            ("172.16.0.1", false, false, false),
            ("172.32.0.1", false, true, true),
            ("192.168.1.1", false, false, false),
            ("100.64.0.1", false, false, false),
            ("198.18.0.1", false, false, false),
            ("240.0.0.1", false, false, false),
            ("255.255.255.255", false, false, false),
            ("fc00::1", false, false, false),
            ("fd12::1", false, false, false),
            ("2002::1", false, false, false),
            ("2001::1", false, false, false),
            ("2001:db8::1", false, false, false),
            ("64:ff9b::808:808", false, false, false),
            ("::ffff:8.8.8.8", false, false, false),
            ("::8.8.8.8", false, false, false),
            ("8.8.8.8", false, true, true),
            ("93.184.216.34", false, true, true),
            ("2606:4700:4700::1111", false, true, true),
        ];
        for (a, nv, al, all) in t {
            assert_eq!(never(ip(a)), nv, "never {a}");
            assert_eq!(address_allowed(ip(a), false), al, "allowed {a}");
            assert_eq!(address_allowed(ip(a), true), all, "allowed(lo) {a}");
        }
    }

    #[test]
    fn refused_by_mode() {
        // (address, refused local, refused shared)
        let t = [
            ("169.254.169.254", true, true),
            ("::ffff:169.254.169.254", true, true),
            ("127.0.0.1", false, true),
            ("::ffff:127.0.0.1", false, true),
            ("10.1.2.3", false, true),
            ("::ffff:10.1.2.3", false, true),
            ("8.8.8.8", false, false),
            ("::ffff:8.8.8.8", false, false),
            ("2606:4700::1", false, false),
        ];
        for (a, l, s) in t {
            assert_eq!(address_refused(ip(a), false), l, "local {a}");
            assert_eq!(address_refused(ip(a), true), s, "shared {a}");
        }
    }

    #[test]
    fn names() {
        for n in ["metadata.google.internal", "METADATA.GOOG.", "instance-data", "instance-data.ec2.internal"] {
            assert!(is_metadata_name(n), "{n}");
            assert!(never_reachable_host(n), "{n}");
        }
        assert!(!is_metadata_name("example.com"));
        for n in ["localhost", "LOCALHOST.", "a.localhost"] {
            assert!(is_localhost_name(n), "{n}");
        }
        assert!(!is_localhost_name("notlocalhost"));
        // never_reachable_host: literals in any spelling, malformed spellings, but not loopback/private
        for h in ["169.254.169.254", "0.0.0.0", "::", "ff02::1", "2852039166", "127.1", "::ffff:169.254.169.254"] {
            assert!(never_reachable_host(h), "{h}");
        }
        for h in ["127.0.0.1", "10.0.0.1", "example.com", "localhost", "8.8.8.8"] {
            assert!(!never_reachable_host(h), "{h}");
        }
    }

    #[test]
    fn plan_host_table() {
        use HostPlan::*;
        let t: Vec<(&str, bool, bool, HostPlan)> = vec![
            ("", false, false, Refused),
            ("metadata.google.internal", false, false, Refused),
            ("169.254.169.254", false, false, Refused),
            ("2130706433", false, false, Refused),
            ("0x7f.1", false, true, Refused),
            ("127.0.0.1", false, false, Connect("127.0.0.1".into())),
            ("127.0.0.1", true, false, Refused),
            ("127.0.0.1", true, true, Connect("127.0.0.1".into())),
            ("::1", true, true, Connect("::1".into())),
            ("::ffff:127.0.0.1", true, true, Connect("127.0.0.1".into())),
            ("::ffff:169.254.169.254", true, true, Refused),
            ("169.254.169.254", true, true, Refused),
            ("10.0.0.5", false, false, Connect("10.0.0.5".into())),
            ("10.0.0.5", true, false, Refused),
            ("10.0.0.5", true, true, Refused),
            ("8.8.8.8", true, false, Connect("8.8.8.8".into())),
            ("example.com", false, false, Resolve { loopback_only: false }),
            ("example.com.", true, false, Resolve { loopback_only: false }),
            ("localhost", false, false, Resolve { loopback_only: false }),
            ("localhost", true, false, Refused),
            ("a.localhost", true, true, Refused),
            ("localhost", true, true, Resolve { loopback_only: true }),
            ("localhost", false, true, Resolve { loopback_only: true }),
        ];
        for (h, shared, lo, want) in t {
            assert_eq!(plan_host(h, shared, lo), want, "{h} shared={shared} loopback_ok={lo}");
        }
    }

    #[test]
    fn pick_answer_table() {
        use Pick::*;
        // (answers, shared, loopback_only, expected)
        let t: Vec<(Vec<String>, bool, bool, Pick)> = vec![
            (answers(&["93.184.216.34"]), false, false, Address("93.184.216.34".into())),
            (answers(&["93.184.216.34", "169.254.169.254"]), false, false, Refused),
            (answers(&["169.254.169.254"]), false, false, Refused),
            (answers(&["10.0.0.1"]), false, false, Address("10.0.0.1".into())),
            (answers(&["10.0.0.1"]), true, false, Refused),
            (answers(&["8.8.8.8", "127.0.0.1"]), true, false, Refused),
            (answers(&["::ffff:169.254.169.254"]), false, false, Refused),
            (answers(&["fe80::1%eth0"]), false, false, Refused),
            (answers(&["2606:4700::1%2"]), true, false, Address("2606:4700::1%2".into())),
            (answers(&["not-an-ip"]), false, false, Refused),
            (answers(&[]), false, false, NoAddress),
            (answers(&["127.0.0.1"]), true, true, Address("127.0.0.1".into())),
            (answers(&["::1", "127.0.0.1"]), true, true, Address("127.0.0.1".into())),
            (answers(&["::1"]), true, true, Address("::1".into())),
            (answers(&["127.0.0.1", "8.8.8.8"]), false, true, Refused),
            (answers(&["10.0.0.1"]), false, true, Refused),
        ];
        for (a, shared, lo, want) in t {
            assert_eq!(pick_answer(&a, shared, lo), want, "{a:?} shared={shared} lo={lo}");
        }
    }

    #[test]
    fn url_check_table() {
        use UrlVerdict::*;
        // (scheme, host, creds, https_only, shared, expected)
        let t = [
            ("https", "example.com", false, false, false, ResolveName),
            ("http", "example.com", false, false, false, ResolveName),
            ("http", "example.com", false, true, false, Refused),
            ("ftp", "example.com", false, false, false, Refused),
            ("file", "x", false, false, false, Refused),
            ("", "example.com", false, false, false, Refused),
            ("https", "", false, false, false, Refused),
            ("https", "example.com", true, false, false, Refused),
            ("https", "metadata.google.internal", false, false, false, Refused),
            ("https", "169.254.169.254", false, false, false, Refused),
            ("https", "2852039166", false, false, false, Refused),
            ("https", "127.0.0.1", false, false, false, Allowed),
            ("https", "127.0.0.1", false, false, true, Refused),
            ("https", "[::1]".trim_matches(|c| c == '[' || c == ']'), false, false, true, Refused),
            ("https", "::ffff:127.0.0.1", false, false, true, Refused),
            ("https", "10.0.0.1", false, false, false, Allowed),
            ("https", "10.0.0.1", false, false, true, Refused),
            ("https", "8.8.8.8", false, false, true, Allowed),
            ("https", "localhost", false, false, false, ResolveName),
            ("https", "localhost", false, false, true, Refused),
            ("https", "x.localhost", false, false, true, Refused),
        ];
        for (s, h, c, ho, sh, want) in t {
            assert_eq!(url_check(s, h, c, ho, sh), want, "{s}://{h} creds={c} https_only={ho} shared={sh}");
        }
        assert_eq!(url_precheck("  https://a.example  "), Some("https://a.example"));
        assert_eq!(url_precheck("   "), None);
        assert_eq!(url_precheck(&"a".repeat(2049)), None);
        assert!(url_precheck(&"a".repeat(2048)).is_some());
    }

    #[test]
    fn proxy_check_table() {
        let t: Vec<(&str, &str, Option<u16>, &str, &str, &str, Option<u16>)> = vec![
            ("http", "proxy.corp", Some(3128), "", "", "", Some(3128)),
            ("https", "proxy.corp", None, "/", "", "", Some(443)),
            ("http", "proxy.corp", None, "", "", "", Some(80)),
            ("socks5", "proxy.corp", None, "", "", "", None),
            ("http", "", None, "", "", "", None),
            ("http", "proxy.corp", None, "/x", "", "", None),
            ("http", "proxy.corp", None, "", "q=1", "", None),
            ("http", "proxy.corp", None, "", "", "f", None),
            ("http", "169.254.169.254", None, "", "", "", None),
            ("http", "2852039166", None, "", "", "", None),
            ("http", "metadata.google.internal", None, "", "", "", None),
            ("http", "0.0.0.0", None, "", "", "", None),
            ("http", "127.0.0.1", Some(8080), "", "", "", Some(8080)),
            ("http", "10.1.1.1", Some(3128), "", "", "", Some(3128)),
        ];
        for (s, h, p, path, q, f, want) in t {
            assert_eq!(proxy_check(s, h, p, path, q, f), want, "{s}://{h}");
        }
    }

    #[test]
    fn no_proxy_table() {
        let t = [
            ("a.example.com", "", false),
            ("a.example.com", "*", true),
            ("a.example.com", "example.com", true),
            ("a.example.com", ".example.com", true),
            ("example.com", ".example.com", true),
            ("badexample.com", "example.com", false),
            ("badexample.com", ".example.com", false),
            ("a.example.com", "other.org, example.com", true),
            ("A.EXAMPLE.COM.", "Example.Com.", true),
            ("a.example.com", " , ,", false),
            ("example.com", "a.example.com", false),
        ];
        for (h, np, want) in t {
            assert_eq!(no_proxy_match(h, np), want, "{h} vs {np:?}");
        }
    }

    #[test]
    fn resolvable_name() {
        assert!(is_resolvable_name("example.com"));
        assert!(!is_resolvable_name("localhost"));
        assert!(!is_resolvable_name("8.8.8.8"));
        assert!(!is_resolvable_name("::1"));
        assert!(!is_resolvable_name("2130706433")); // a refused spelling is judged elsewhere
    }
}
