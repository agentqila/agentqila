//! The client address behind a reverse proxy (finding F-09).
//!
//! The dashboard keys its sign-in throttle and request rate limit on one address per request. Behind a reverse proxy
//! the TCP peer is the proxy, so everyone behind it would share one bucket. `TrustedProxies` (the admin-set list of
//! CIDRs, `CC_TRUSTED_PROXIES`) decides when a forwarding header may be believed:
//!
//! - The direct peer is not in the list (or is not an IP address): the peer is the client; `X-Forwarded-For` and
//!   `Forwarded` are ignored whatever they say. The default (empty list) is therefore today's behaviour.
//! - The peer is in the list: the hops of `X-Forwarded-For` (else `Forwarded: for=`) are walked from the right, the
//!   side our own proxies append to. Each hop that is itself a trusted proxy is skipped; the first one that is not is
//!   the client. All hops trusted: the leftmost. A hop that is not an IP address (`unknown`, an obfuscated token, junk)
//!   stops the walk and the last address that was vouched for is used, so a header can never make up a name.
//!
//! Only addresses are returned, never header text.

use std::net::{IpAddr, Ipv6Addr};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Cidr {
    base: IpAddr,
    bits: u8,
}

fn norm(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(IpAddr::V6(v6), IpAddr::V4),
        v4 => v4,
    }
}

fn mask6(bits: u8) -> u128 {
    if bits == 0 {
        0
    } else {
        u128::MAX << (128 - u32::from(bits))
    }
}

impl Cidr {
    fn parse(s: &str) -> Result<Cidr, String> {
        let s = s.trim();
        let bad = || format!("not an address or CIDR: {s:?}");
        let (addr, bits) = match s.split_once('/') {
            Some((a, b)) => (a, Some(b.parse::<u8>().map_err(|_| bad())?)),
            None => (s, None),
        };
        let parsed = addr.parse::<IpAddr>().map_err(|_| bad())?;
        let base = norm(parsed);
        let max = if base.is_ipv4() { 32 } else { 128 };
        let mut bits = bits.unwrap_or(if parsed.is_ipv6() && base.is_ipv4() { 128 } else { max });
        // `::ffff:1.2.3.4/120` was written against the mapped form: the same network in IPv4 terms.
        if parsed.is_ipv6() && base.is_ipv4() {
            if bits < 96 {
                return Err(bad());
            }
            bits -= 96;
        }
        if bits > max {
            return Err(bad());
        }
        Ok(Cidr { base, bits })
    }

    fn contains(&self, ip: IpAddr) -> bool {
        match (self.base, norm(ip)) {
            (IpAddr::V4(b), IpAddr::V4(a)) => {
                let m = if self.bits == 0 { 0 } else { u32::MAX << (32 - u32::from(self.bits)) };
                u32::from(b) & m == u32::from(a) & m
            }
            (IpAddr::V6(b), IpAddr::V6(a)) => {
                let m = mask6(self.bits);
                u128::from(b) & m == u128::from(Ipv6Addr::from(a)) & m
            }
            _ => false,
        }
    }
}

/// The list of proxies whose forwarding headers are believed. Empty by default.
#[derive(Debug, Clone, Default)]
pub struct TrustedProxies {
    list: Vec<Cidr>,
}

fn parse_hop(raw: &str) -> Option<IpAddr> {
    let mut h = raw.trim().trim_matches('"');
    if let Some(rest) = h.strip_prefix('[') {
        h = rest.split(']').next()?; // [v6] or [v6]:port
    } else if h.matches(':').count() == 1 {
        h = h.split(':').next()?; // v4:port
    }
    h.split('%').next()?.parse::<IpAddr>().ok().map(norm)
}

fn xff_hops(v: &str) -> Vec<String> {
    v.split(',').map(str::trim).filter(|s| !s.is_empty()).map(String::from).collect()
}

fn forwarded_hops(v: &str) -> Vec<String> {
    let mut out = Vec::new();
    for element in v.split(',') {
        for pair in element.split(';') {
            if let Some((k, val)) = pair.split_once('=') {
                if k.trim().eq_ignore_ascii_case("for") {
                    out.push(val.trim().to_string());
                }
            }
        }
    }
    out
}

impl TrustedProxies {
    /// Parse a comma or space separated list of addresses and CIDRs. An entry that is not one is an error (the start
    /// is refused rather than silently trusting less or more than the admin wrote).
    pub fn parse(list: &str) -> Result<TrustedProxies, String> {
        let mut out = Vec::new();
        for item in list.split(|c: char| c == ',' || c.is_whitespace()).filter(|s| !s.is_empty()) {
            out.push(Cidr::parse(item)?);
        }
        Ok(TrustedProxies { list: out })
    }

    /// Whether no proxy is trusted (the default).
    pub fn is_empty(&self) -> bool {
        self.list.is_empty()
    }

    fn trusted(&self, ip: IpAddr) -> bool {
        self.list.iter().any(|c| c.contains(ip))
    }

    /// The address to key limits on. `peer` is the TCP peer; the headers are the raw values (or `None`).
    pub fn client_address(&self, peer: &str, xff: Option<&str>, forwarded: Option<&str>) -> String {
        let Some(peer_ip) = parse_hop(peer) else { return peer.to_string() };
        if self.list.is_empty() || !self.trusted(peer_ip) {
            return peer.to_string();
        }
        let from_xff = xff.map(xff_hops).unwrap_or_default();
        let hops = if from_xff.is_empty() { forwarded.map(forwarded_hops).unwrap_or_default() } else { from_xff };
        let mut vouched = peer_ip;
        for raw in hops.iter().rev() {
            match parse_hop(raw) {
                None => return vouched.to_string(),
                Some(ip) => {
                    vouched = ip;
                    if !self.trusted(ip) {
                        return ip.to_string();
                    }
                }
            }
        }
        vouched.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tp(s: &str) -> TrustedProxies {
        TrustedProxies::parse(s).unwrap()
    }

    #[test]
    fn empty_list_is_todays_behaviour() {
        let t = tp("");
        assert_eq!(t.client_address("10.0.0.5", Some("1.2.3.4"), None), "10.0.0.5");
    }

    #[test]
    fn untrusted_peer_cannot_spoof() {
        let t = tp("10.0.0.0/8");
        assert_eq!(t.client_address("203.0.113.9", Some("1.2.3.4"), None), "203.0.113.9");
        assert_eq!(t.client_address("203.0.113.9", None, Some("for=1.2.3.4")), "203.0.113.9");
        assert_eq!(t.client_address("not-an-ip", Some("1.2.3.4"), None), "not-an-ip");
    }

    #[test]
    fn trusted_peer_uses_rightmost_untrusted_hop() {
        let t = tp("10.0.0.0/8, 192.168.1.1");
        // the client spoofs the leftmost entry; the proxy appended the real address on the right
        assert_eq!(t.client_address("10.0.0.5", Some("6.6.6.6, 198.51.100.7"), None), "198.51.100.7");
        assert_eq!(t.client_address("10.0.0.5", Some("198.51.100.7, 10.1.1.1, 192.168.1.1"), None), "198.51.100.7");
        assert_eq!(t.client_address("10.0.0.5", Some("10.2.2.2, 10.1.1.1"), None), "10.2.2.2");
        assert_eq!(t.client_address("10.0.0.5", None, None), "10.0.0.5");
    }

    #[test]
    fn junk_hop_stops_the_walk() {
        let t = tp("10.0.0.0/8");
        assert_eq!(t.client_address("10.0.0.5", Some("1.1.1.1, unknown, 10.9.9.9"), None), "10.9.9.9");
        assert_eq!(t.client_address("10.0.0.5", Some("1.1.1.1, <script>"), None), "10.0.0.5");
    }

    #[test]
    fn forwarded_header_ports_and_v6() {
        let t = tp("10.0.0.0/8, fd00::/8");
        assert_eq!(
            t.client_address("10.0.0.5", None, Some("for=192.0.2.60;proto=http, for=\"[2001:db8::1]:4711\"")),
            "2001:db8::1"
        );
        assert_eq!(t.client_address("10.0.0.5", Some("198.51.100.7:5555"), None), "198.51.100.7");
        assert_eq!(t.client_address("fd00::1", Some("203.0.113.1"), None), "203.0.113.1");
        assert_eq!(t.client_address("10.0.0.5", None, Some("for=_hidden")), "10.0.0.5");
    }

    #[test]
    fn mapped_v4_peer_matches_v4_cidr() {
        let t = tp("10.0.0.0/8");
        assert_eq!(t.client_address("::ffff:10.0.0.5", Some("198.51.100.7"), None), "198.51.100.7");
    }

    #[test]
    fn xff_preferred_and_bad_config_rejected() {
        let t = tp("10.0.0.0/8");
        assert_eq!(t.client_address("10.0.0.5", Some("198.51.100.7"), Some("for=192.0.2.1")), "198.51.100.7");
        assert!(TrustedProxies::parse("10.0.0.0/33").is_err());
        assert!(TrustedProxies::parse("proxy.local").is_err());
        assert!(TrustedProxies::parse("10.0.0.0/8,").is_ok());
    }
}
