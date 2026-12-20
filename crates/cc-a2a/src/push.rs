//! The push-notification URL rule (AG24, the static part) and the address rule the relay applies to every resolved
//! address before it connects.
//!
//! [`check_url`] accepts a caller's webhook URL only when it is `https://`, has no userinfo and no fragment, its host
//! is a DNS name (no IP literal of any spelling: `[…]`, dotted quads, or a last label that is decimal or `0x` hex,
//! which resolvers read as an address) and the host is on the allow-list (`CC_A2A_PUSH_ALLOWED_HOSTS`: `.suffix`
//! entries match any host ending with the suffix, other entries match exactly; an empty list allows nothing). The URL
//! is printable ASCII (an internationalised host must be given in its `xn--` form), at most 2,048 bytes. The answer
//! carries the normalised URL (lowercase scheme and host), the host and the port.
//!
//! [`is_public`] is the connect-time rule: the relay resolves the host once and connects only if every address is
//! public. IPv4: not `0/8`, `10/8`, `100.64/10` (CGNAT, incl. the 100.100.100.200 metadata address), `127/8`,
//! `169.254/16` (link-local, incl. 169.254.169.254 metadata), `172.16/12`, `192.0.0/24`, `192.0.2/24`, `192.88.99/24`,
//! `192.168/16`, `198.18/15`, `198.51.100/24`, `203.0.113/24`, multicast `224/4`, reserved `240/4` or broadcast.
//! IPv6: only global unicast `2000::/3`, without `2001::/23` (IETF protocol assignments, incl. Teredo), `2001:db8::/32`
//! and `3fff::/20` (documentation) and `2002::/16` (6to4). So the unspecified and loopback addresses, IPv4-mapped
//! (`::ffff:0:0/96`) and IPv4-compatible forms, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), discard, ULA `fc00::/7`
//! (incl. cloud metadata such as `fd00:ec2::254`), link-local, site-local and multicast are never public — the
//! IPv4-embedding forms are refused whatever they embed, as the MCP gateway's Python rule (`mcp_store.address_allowed`)
//! does; this is the same rule, in Rust, because no shared Rust copy existed.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

/// Most bytes of a push URL.
pub const MAX_PUSH_URL_BYTES: usize = 2048;

/// An accepted push URL.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PushUrl {
    /// The URL with its scheme and host lowercased (the host's trailing dot removed).
    pub url: String,
    pub host: String,
    /// The explicit port, if any (443 otherwise).
    pub port: Option<u16>,
}

fn dns_name_valid(host: &str) -> bool {
    host.len() <= 253
        && host.split('.').count() >= 2
        && host.split('.').all(|l| {
            !l.is_empty()
                && l.len() <= 63
                && !l.starts_with('-')
                && !l.ends_with('-')
                && l.bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        })
}

/// A last label that a URL parser or resolver reads as (part of) an IPv4 address: decimal, or `0x` hex.
fn numeric_label(l: &str) -> bool {
    (!l.is_empty() && l.bytes().all(|b| b.is_ascii_digit()))
        || l.strip_prefix("0x")
            .is_some_and(|h| h.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// Whether `host` (lowercase, no trailing dot) is on the allow-list.
pub fn host_allowed(host: &str, allowed: &[String]) -> bool {
    allowed.iter().any(|e| {
        let e = e.trim().to_ascii_lowercase();
        let e = e.strip_suffix('.').unwrap_or(&e);
        if e.len() > 1 && e.starts_with('.') {
            host.ends_with(e)
        } else {
            !e.is_empty() && host == e
        }
    })
}

/// Checks a caller's push URL (see the module documentation). Errors: `push_url_invalid`, `push_url_not_https`,
/// `push_url_userinfo`, `push_url_fragment`, `push_url_ip_literal`, `push_url_host_not_allowed`.
pub fn check_url(url: &str, allowed: &[String]) -> Result<PushUrl, &'static str> {
    const INVALID: &str = "push_url_invalid";
    if url.is_empty()
        || url.len() > MAX_PUSH_URL_BYTES
        || !url.bytes().all(|b| (0x21..0x7f).contains(&b) && b != b'\\')
    {
        return Err(INVALID);
    }
    let Some((scheme, rest)) = url.split_once("://") else {
        return Err(INVALID);
    };
    if !scheme.eq_ignore_ascii_case("https") {
        return Err("push_url_not_https");
    }
    if url.contains('#') {
        return Err("push_url_fragment");
    }
    let end = rest.find(['/', '?']).unwrap_or(rest.len());
    let (authority, tail) = rest.split_at(end);
    if authority.contains('@') {
        return Err("push_url_userinfo");
    }
    if authority.starts_with('[') {
        return Err("push_url_ip_literal");
    }
    let (host, port) = match authority.split_once(':') {
        None => (authority, None),
        Some((h, p)) => {
            if p.is_empty() || p.len() > 5 || !p.bytes().all(|b| b.is_ascii_digit()) {
                return Err(INVALID);
            }
            match p.parse::<u16>() {
                Ok(n) if n > 0 => (h, Some(n)),
                _ => return Err(INVALID),
            }
        }
    };
    let host = host.to_ascii_lowercase();
    let host = host.strip_suffix('.').unwrap_or(&host).to_owned();
    if numeric_label(host.rsplit('.').next().unwrap_or("")) || host.parse::<IpAddr>().is_ok() {
        return Err("push_url_ip_literal");
    }
    if !dns_name_valid(&host) {
        return Err(INVALID);
    }
    if !host_allowed(&host, allowed) {
        return Err("push_url_host_not_allowed");
    }
    let url = match port {
        Some(p) => format!("https://{host}:{p}{tail}"),
        None => format!("https://{host}{tail}"),
    };
    Ok(PushUrl { url, host, port })
}

fn v4_public(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    !(a == 0
        || a == 10
        || (a == 100 && (64..128).contains(&b))
        || a == 127
        || (a == 169 && b == 254)
        || (a == 172 && (16..32).contains(&b))
        || (a == 192 && b == 0 && c == 0)
        || (a == 192 && b == 0 && c == 2)
        || (a == 192 && b == 88 && c == 99)
        || (a == 192 && b == 168)
        || (a == 198 && (b == 18 || b == 19))
        || (a == 198 && b == 51 && c == 100)
        || (a == 203 && b == 0 && c == 113)
        || a >= 224)
}

fn v6_public(ip: Ipv6Addr) -> bool {
    let s = ip.segments();
    (s[0] & 0xe000) == 0x2000
        && (s[0] != 0x2001 || s[1] >= 0x0200)
        && !(s[0] == 0x2001 && s[1] == 0x0db8)
        && s[0] != 0x2002
        && (s[0] & 0xfff0) != 0x3ff0
}

/// Whether the relay may connect to `ip` (see the module documentation).
pub fn is_public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4_public(v4),
        IpAddr::V6(v6) => v6_public(v6),
    }
}

/// [`is_public`] of an address's text (dotted-decimal IPv4 or IPv6, no zone, no brackets); anything else is not.
pub fn address_public(text: &str) -> bool {
    text.parse::<IpAddr>().is_ok_and(is_public)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn allow() -> Vec<String> {
        vec![".hooks.example.com".into(), "push.example.org".into()]
    }

    #[test]
    fn urls() {
        let ok = check_url("HTTPS://A.Hooks.Example.com:8443/cb?x=1", &allow()).unwrap();
        assert_eq!(ok.url, "https://a.hooks.example.com:8443/cb?x=1");
        assert_eq!(ok.port, Some(8443));
        assert!(check_url("https://push.example.org/x", &allow()).is_ok());
        for (u, e) in [
            ("http://a.hooks.example.com/", "push_url_not_https"),
            ("https://u:p@a.hooks.example.com/", "push_url_userinfo"),
            ("https://a.hooks.example.com/#f", "push_url_fragment"),
            ("https://[::1]/", "push_url_ip_literal"),
            ("https://127.0.0.1/", "push_url_ip_literal"),
            ("https://2130706433/", "push_url_ip_literal"),
            ("https://a.0x7f/", "push_url_ip_literal"),
            ("https://hooks.example.com/", "push_url_host_not_allowed"),
            (
                "https://evil.com/.hooks.example.com",
                "push_url_host_not_allowed",
            ),
            ("https://sub.push.example.org/", "push_url_host_not_allowed"),
            ("https://a.hooks.example.com:0/", "push_url_invalid"),
            ("https://a.hooks.example.com:99999/", "push_url_invalid"),
            ("https://a hooks.example.com/", "push_url_invalid"),
        ] {
            assert_eq!(check_url(u, &allow()), Err(e), "{u}");
        }
        assert_eq!(
            check_url("https://a.hooks.example.com/", &[]),
            Err("push_url_host_not_allowed")
        );
    }

    #[test]
    fn addresses() {
        for a in [
            "8.8.8.8",
            "1.1.1.1",
            "2606:4700:4700::1111",
            "2001:4860:4860::8888",
        ] {
            assert!(address_public(a), "{a}");
        }
        for a in [
            "0.0.0.0",
            "10.1.2.3",
            "100.64.0.1",
            "100.100.100.200",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.1.1",
            "192.0.2.1",
            "198.18.0.1",
            "203.0.113.9",
            "224.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::ffff:8.8.8.8",
            "::ffff:127.0.0.1",
            "::127.0.0.1",
            "64:ff9b::808:808",
            "64:ff9b:1::1",
            "fc00::1",
            "fd00:ec2::254",
            "fe80::1",
            "fec0::1",
            "ff02::1",
            "2001:db8::1",
            "2001::1",
            "2002:7f00:1::",
            "3fff::1",
            "100::1",
            "127.1",
            "01.2.3.4",
            "fe80::1%eth0",
        ] {
            assert!(!address_public(a), "{a}");
        }
    }
}
