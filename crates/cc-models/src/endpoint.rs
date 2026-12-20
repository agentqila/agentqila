//! Which address a model connection may be called at (Test, Discover, and the judge call of a bound connection).
//!
//! The base rule is the outbound URL guard (`cc_catalog::outbound`): link-local, unspecified, multicast and metadata
//! targets never; on a shared install also no loopback, private or other non-global address. That shuts out a private
//! Ollama or vLLM server on a shared install, so the OPERATOR (the person who starts the server, never the dashboard)
//! can name what stays reachable for model connections only, in [`ALLOW_ENV`], comma-separated:
//!
//! - an address (`10.0.0.5`, `::1`) or a CIDR range (`10.20.0.0/16`, `fd12:3456::/32`): a literal endpoint in it, or
//!   a DNS name whose every answer is in it (or passes the base rule), is allowed;
//! - an exact host name (`ollama.internal`, `localhost`): that name is allowed whatever private or loopback address it
//!   resolves to. No wildcard, no suffix match, no port.
//!
//! The list only widens the shared-mode part of the rule. The never-rules are applied first and cannot be listed away:
//! `169.254.169.254`, `0.0.0.0`, multicast and the metadata names stay refused even inside a listed range, and so do
//! the numeric spellings the guard refuses (`127.1`, `2130706433`). Redirects and connect-time pinning are the
//! caller's (unchanged): every DNS answer is judged here and the caller connects to the address that comes back.
//!
//! Pure decisions: no lookup happens here and nothing is read but [`ALLOW_ENV`] (in the `_op` entry points).

use crate::s;
use cc_catalog::outbound as o;
use serde_json::{json, Value};
use std::net::IpAddr;

/// Operator variable: the hosts and ranges model connections may reach on a shared install.
pub const ALLOW_ENV: &str = "CC_MODEL_ENDPOINT_ALLOW";

/// The operator's list, parsed. An entry that is not an address, a range or a host name is dropped (fail closed).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Allow {
    names: Vec<String>,
    nets: Vec<(IpAddr, u32)>,
}

fn unmapped(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v) => v.to_ipv4_mapped().map_or(ip, IpAddr::V4),
        v => v,
    }
}

fn norm(host: &str) -> String {
    host.trim().trim_matches(|c| c == '[' || c == ']').to_lowercase().trim_end_matches('.').to_string()
}

fn host_name_ok(n: &str) -> bool {
    !n.is_empty()
        && n.len() <= 253
        && n.split('.').all(|l| !l.is_empty() && l.len() <= 63 && !l.starts_with('-') && !l.ends_with('-') && l.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_'))
}

fn in_net(ip: IpAddr, net: IpAddr, bits: u32) -> bool {
    match (ip, net) {
        (IpAddr::V4(a), IpAddr::V4(n)) => {
            let mask = if bits == 0 { 0 } else { u32::MAX << (32 - bits) };
            (u32::from(a) & mask) == (u32::from(n) & mask)
        }
        (IpAddr::V6(a), IpAddr::V6(n)) => {
            let mask = if bits == 0 { 0 } else { u128::MAX << (128 - bits) };
            (u128::from(a) & mask) == (u128::from(n) & mask)
        }
        _ => false,
    }
}

impl Allow {
    /// Parse the operator's comma-separated list.
    pub fn parse(csv: &str) -> Allow {
        let mut out = Allow::default();
        for raw in csv.split(',') {
            let entry = norm(raw);
            if entry.is_empty() {
                continue;
            }
            if let Some((addr, bits)) = entry.split_once('/') {
                // plain decimal prefix length only (`parse` alone would take `+8`)
                let (Ok(Some(ip)), true, Ok(n)) = (o::host_ip(addr), bits.bytes().all(|b| b.is_ascii_digit()) && !(bits.len() > 1 && bits.starts_with('0')), bits.parse::<u32>()) else { continue };
                if n <= if ip.is_ipv4() { 32 } else { 128 } {
                    out.nets.push((ip, n));
                }
                continue;
            }
            match o::host_ip(&entry) {
                Ok(Some(ip)) => out.nets.push((ip, if ip.is_ipv4() { 32 } else { 128 })),
                Ok(None) if host_name_ok(&entry) && !o::is_metadata_name(&entry) => out.names.push(entry),
                _ => {} // a refused numeric spelling, a name with a port or other characters, a metadata name
            }
        }
        out
    }

    /// The list of this process ([`ALLOW_ENV`]).
    pub fn from_env() -> Allow {
        Allow::parse(&std::env::var(ALLOW_ENV).unwrap_or_default())
    }

    /// Nothing listed.
    pub fn is_empty(&self) -> bool {
        self.names.is_empty() && self.nets.is_empty()
    }

    fn names_host(&self, name: &str) -> bool {
        self.names.iter().any(|n| n == name)
    }

    fn covers(&self, ip: IpAddr) -> bool {
        let ip = unmapped(ip);
        self.nets.iter().any(|(net, bits)| in_net(ip, *net, *bits))
    }
}

/// What to do with a model endpoint's host before any lookup.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Plan {
    /// The host may not be called.
    Refused,
    /// An address literal that passed: connect to it.
    Connect(String),
    /// A name: resolve it, then [`pick`].
    Resolve,
}

/// Judge the host of a model endpoint before any lookup (the model-connection form of `outbound::plan_host`).
pub fn plan(host: &str, shared: bool, allow: &Allow) -> Plan {
    let name = norm(host);
    if name.is_empty() || o::is_metadata_name(&name) {
        return Plan::Refused;
    }
    let Ok(ip) = o::host_ip(&name) else { return Plan::Refused };
    match ip {
        Some(i) if o::never(i) => Plan::Refused,
        Some(i) if !o::address_refused(i, shared) || allow.covers(i) => Plan::Connect(i.to_string()),
        Some(_) => Plan::Refused,
        None if allow.names_host(&name) => Plan::Resolve,
        None if shared && o::is_localhost_name(&name) => Plan::Refused,
        None => Plan::Resolve,
    }
}

/// The outcome of judging a name's DNS answers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Pick {
    /// Connect to this answer (verbatim).
    Address(String),
    /// Refused.
    Refused,
    /// The lookup returned nothing.
    NoAddress,
}

/// Judge every DNS answer of `host` and pick the one to connect to (the first). One answer that does not parse, breaks
/// a never-rule, or is refused by the base rule without being covered by the operator's list refuses the whole name.
pub fn pick(host: &str, answers: &[String], shared: bool, allow: &Allow) -> Pick {
    let name = norm(host);
    if !matches!(plan(&name, shared, allow), Plan::Resolve) {
        return Pick::Refused;
    }
    let listed = allow.names_host(&name);
    for a in answers {
        let Some(ip) = o::parse_ip(a).map(unmapped) else { return Pick::Refused };
        if o::never(ip) || (o::address_refused(ip, shared) && !listed && !allow.covers(ip)) {
            return Pick::Refused;
        }
    }
    // A name that is only this machine (`localhost`): servers such as Ollama listen on 127.0.0.1 alone while the
    // resolver may answer `::1` first, so the IPv4 loopback answer is the pin when there is one.
    let parsed: Vec<IpAddr> = answers.iter().filter_map(|a| o::parse_ip(a)).collect();
    if !parsed.is_empty() && parsed.iter().all(IpAddr::is_loopback) {
        if let Some(i) = parsed.iter().position(IpAddr::is_ipv4) {
            return Pick::Address(answers[i].clone());
        }
    }
    answers.first().map_or(Pick::NoAddress, |a| Pick::Address(a.clone()))
}

fn plan_json(p: Plan) -> Value {
    match p {
        Plan::Refused => json!({"plan": "refused"}),
        Plan::Connect(a) => json!({"plan": "connect", "address": a}),
        Plan::Resolve => json!({"plan": "resolve"}),
    }
}

/// `{host, shared, scheme?, has_credentials?}` -> `{plan: refused | connect (address) | resolve}`. With a scheme the
/// URL rules of the guard apply too (http or https only, no user info).
pub fn plan_with(v: &Value, allow: &Allow) -> Value {
    let shared = v.get("shared").and_then(Value::as_bool).unwrap_or(true);
    if let Some(scheme) = v.get("scheme").and_then(Value::as_str) {
        let creds = v.get("has_credentials").and_then(Value::as_bool).unwrap_or(true);
        if (scheme != "http" && scheme != "https") || creds {
            return plan_json(Plan::Refused);
        }
    }
    plan_json(plan(s(v, "host"), shared, allow))
}

/// `{host, answers: [text], shared}` -> `{pick: refused | none | address (address)}`.
pub fn pick_with(v: &Value, allow: &Allow) -> Value {
    let shared = v.get("shared").and_then(Value::as_bool).unwrap_or(true);
    let Some(list) = v.get("answers").and_then(Value::as_array) else { return json!({"pick": "refused"}) };
    let mut answers = Vec::with_capacity(list.len());
    for a in list {
        match a.as_str() {
            Some(t) => answers.push(t.to_string()),
            None => return json!({"pick": "refused"}),
        }
    }
    match pick(s(v, "host"), &answers, shared, allow) {
        Pick::Refused => json!({"pick": "refused"}),
        Pick::NoAddress => json!({"pick": "none"}),
        Pick::Address(a) => json!({"pick": "address", "address": a}),
    }
}

/// [`plan_with`] under this process's list. A missing `shared` is read as shared (the stricter mode).
pub fn plan_op(v: &Value) -> Value {
    plan_with(v, &Allow::from_env())
}

/// [`pick_with`] under this process's list.
pub fn pick_op(v: &Value) -> Value {
    pick_with(v, &Allow::from_env())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answers(a: &[&str]) -> Vec<String> {
        a.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn without_a_list_the_rule_is_the_outbound_guard() {
        let none = Allow::parse("");
        assert!(none.is_empty());
        // local install: loopback and private stay reachable; shared: they do not
        assert_eq!(plan("127.0.0.1", false, &none), Plan::Connect("127.0.0.1".into()));
        assert_eq!(plan("10.0.0.5", false, &none), Plan::Connect("10.0.0.5".into()));
        assert_eq!(plan("localhost", false, &none), Plan::Resolve);
        for h in ["127.0.0.1", "::1", "10.0.0.5", "192.168.1.9", "172.16.3.3", "100.64.0.1", "fd12::1", "localhost", "a.localhost", "::ffff:10.0.0.5"] {
            assert_eq!(plan(h, true, &none), Plan::Refused, "{h}");
        }
        assert_eq!(plan("8.8.8.8", true, &none), Plan::Connect("8.8.8.8".into()));
        assert_eq!(plan("models.example.com", true, &none), Plan::Resolve);
        assert_eq!(pick("models.example.com", &answers(&["93.184.216.34"]), true, &none), Pick::Address("93.184.216.34".into()));
        assert_eq!(pick("models.example.com", &answers(&["10.0.0.5"]), true, &none), Pick::Refused);
        assert_eq!(pick("models.example.com", &answers(&["10.0.0.5"]), false, &none), Pick::Address("10.0.0.5".into()));
        assert_eq!(pick("models.example.com", &answers(&[]), true, &none), Pick::NoAddress);
    }

    #[test]
    fn a_listed_address_or_range_is_reachable_on_a_shared_install() {
        let a = Allow::parse(" 10.20.0.0/16 , 127.0.0.1, fd12:3456::/32 ,[::1]");
        assert_eq!(plan("10.20.3.4", true, &a), Plan::Connect("10.20.3.4".into()));
        assert_eq!(plan("127.0.0.1", true, &a), Plan::Connect("127.0.0.1".into()));
        assert_eq!(plan("::1", true, &a), Plan::Connect("::1".into()));
        assert_eq!(plan("[::1]", true, &a), Plan::Connect("::1".into()));
        assert_eq!(plan("fd12:3456::9", true, &a), Plan::Connect("fd12:3456::9".into()));
        assert_eq!(plan("::ffff:10.20.3.4", true, &a), Plan::Connect("10.20.3.4".into()));
        for h in ["10.21.0.1", "10.0.0.5", "127.0.0.2", "192.168.1.1", "fd12:3457::9", "localhost"] {
            assert_eq!(plan(h, true, &a), Plan::Refused, "{h}");
        }
        // a name whose every answer is listed (or public) is allowed; one unlisted private answer refuses the name
        assert_eq!(pick("ollama.corp.example", &answers(&["10.20.3.4"]), true, &a), Pick::Address("10.20.3.4".into()));
        assert_eq!(pick("ollama.corp.example", &answers(&["10.20.3.4", "8.8.8.8"]), true, &a), Pick::Address("10.20.3.4".into()));
        assert_eq!(pick("ollama.corp.example", &answers(&["10.20.3.4", "10.21.0.1"]), true, &a), Pick::Refused);
        assert_eq!(pick("ollama.corp.example", &answers(&["192.168.1.1"]), true, &a), Pick::Refused);
        assert_eq!(pick("ollama.corp.example", &answers(&["not-an-ip"]), true, &a), Pick::Refused);
        // `localhost` is a name: listing 127.0.0.1 does not list it
        assert_eq!(pick("localhost", &answers(&["127.0.0.1"]), true, &a), Pick::Refused);
    }

    #[test]
    fn a_listed_host_name_is_exact() {
        let a = Allow::parse("Ollama.Internal., localhost");
        assert_eq!(plan("ollama.internal", true, &a), Plan::Resolve);
        assert_eq!(plan("OLLAMA.internal.", true, &a), Plan::Resolve);
        assert_eq!(plan("localhost", true, &a), Plan::Resolve);
        assert_eq!(pick("ollama.internal", &answers(&["10.0.0.5"]), true, &a), Pick::Address("10.0.0.5".into()));
        // loopback-only answers: the IPv4 one is the pin (a local model server usually listens on 127.0.0.1 alone)
        assert_eq!(pick("localhost", &answers(&["::1", "127.0.0.1"]), true, &a), Pick::Address("127.0.0.1".into()));
        assert_eq!(pick("localhost", &answers(&["::1"]), true, &a), Pick::Address("::1".into()));
        assert_eq!(pick("localhost", &answers(&["::1", "127.0.0.1"]), false, &Allow::parse("")), Pick::Address("127.0.0.1".into()));
        assert_eq!(pick("ollama.internal", &answers(&["fd00::5", "10.0.0.5"]), true, &a), Pick::Address("fd00::5".into()));
        // no suffix, prefix or sibling match
        assert_eq!(plan("a.localhost", true, &a), Plan::Refused);
        for h in ["x.ollama.internal", "ollama.internal.evil.example", "ollama-internal", "notollama.internal"] {
            assert_eq!(plan(h, true, &a), Plan::Resolve, "{h}"); // an ordinary name ...
            assert_eq!(pick(h, &answers(&["10.0.0.5"]), true, &a), Pick::Refused, "{h}"); // ... held to the base rule
        }
        // a listed name does not list the address it resolves to
        assert_eq!(plan("10.0.0.5", true, &a), Plan::Refused);
        assert_eq!(plan("127.0.0.1", true, &a), Plan::Refused);
    }

    #[test]
    fn the_never_rules_cannot_be_listed_away() {
        let a = Allow::parse("0.0.0.0/0, ::/0, 169.254.0.0/16, 169.254.169.254, fe80::/10, 224.0.0.0/4, metadata.google.internal, instance-data, evil.example");
        assert!(!a.names_host("metadata.google.internal") && !a.names_host("instance-data"));
        for h in ["169.254.169.254", "169.254.1.1", "0.0.0.0", "::", "fe80::1", "224.0.0.1", "ff02::1", "::ffff:169.254.169.254", "metadata.google.internal",
                  "METADATA.GOOG.", "instance-data", "instance-data.ec2.internal", "", "2130706433", "127.1", "0x7f.1", "0177.0.0.1", "2852039166"] {
            for shared in [true, false] {
                assert_eq!(plan(h, shared, &a), Plan::Refused, "{h} shared={shared}");
            }
        }
        // a listed name that answers with a never address is refused, with or without other answers
        for bad in [vec!["169.254.169.254"], vec!["10.0.0.5", "169.254.169.254"], vec!["fe80::1%eth0"], vec!["0.0.0.0"], vec!["::ffff:169.254.169.254"], vec!["224.0.0.1"]] {
            for shared in [true, false] {
                assert_eq!(pick("evil.example", &answers(&bad), shared, &a), Pick::Refused, "{bad:?} shared={shared}");
            }
        }
        assert_eq!(pick("metadata.google.internal", &answers(&["8.8.8.8"]), true, &a), Pick::Refused);
        // the wide ranges still open the private space the operator asked for
        assert_eq!(plan("10.0.0.5", true, &a), Plan::Connect("10.0.0.5".into()));
    }

    #[test]
    fn a_malformed_entry_is_dropped_not_guessed() {
        for bad in ["10.0.0.0/33", "10.0.0.0/-1", "10.0.0.0/8/8", "10.0.0.0/", "10.0.0.0/+8", "10.0.0.0/08", "fd00::/129", "127.1", "2130706433", "0x7f000001",
                    "ollama.internal:11434", "http://ollama.internal", "*.internal", ".internal", "a b", "-x.example", "10.0.0.0/8 extra", "ollama/8"] {
            assert!(Allow::parse(bad).is_empty(), "{bad}");
        }
        let a = Allow::parse(",, bad entry ,10.0.0.0/8,,");
        assert_eq!(plan("10.1.2.3", true, &a), Plan::Connect("10.1.2.3".into()));
        assert_eq!(plan("192.168.0.1", true, &a), Plan::Refused);
        // an IPv4 range never covers an IPv6 address and the other way round
        assert_eq!(plan("fd00::1", true, &a), Plan::Refused);
    }

    #[test]
    fn the_json_ops_apply_the_url_rules_and_default_to_shared() {
        let a = Allow::parse("10.0.0.0/8");
        assert_eq!(plan_with(&json!({"host": "10.1.2.3", "shared": true, "scheme": "http", "has_credentials": false}), &a), json!({"plan": "connect", "address": "10.1.2.3"}));
        assert_eq!(plan_with(&json!({"host": "10.1.2.3"}), &Allow::parse("")), json!({"plan": "refused"})); // no `shared`: shared
        assert_eq!(plan_with(&json!({"host": "10.1.2.3", "shared": false}), &Allow::parse("")), json!({"plan": "connect", "address": "10.1.2.3"}));
        for (scheme, creds) in [("file", false), ("ftp", false), ("", false), ("https", true)] {
            assert_eq!(plan_with(&json!({"host": "10.1.2.3", "shared": true, "scheme": scheme, "has_credentials": creds}), &a), json!({"plan": "refused"}), "{scheme} {creds}");
        }
        assert_eq!(plan_with(&json!({"host": "10.1.2.3", "shared": true, "scheme": "https"}), &a), json!({"plan": "refused"})); // credentials unknown: refused
        assert_eq!(plan_with(&json!({"host": "m.example.com", "shared": true, "scheme": "https", "has_credentials": false}), &a), json!({"plan": "resolve"}));
        assert_eq!(pick_with(&json!({"host": "m.example.com", "answers": ["10.1.2.3"], "shared": true}), &a), json!({"pick": "address", "address": "10.1.2.3"}));
        assert_eq!(pick_with(&json!({"host": "m.example.com", "answers": ["192.168.1.1"], "shared": true}), &a), json!({"pick": "refused"}));
        assert_eq!(pick_with(&json!({"host": "m.example.com", "answers": [], "shared": true}), &a), json!({"pick": "none"}));
        assert_eq!(pick_with(&json!({"host": "m.example.com", "answers": [7], "shared": true}), &a), json!({"pick": "refused"}));
        assert_eq!(pick_with(&json!({"host": "m.example.com", "shared": true}), &a), json!({"pick": "refused"}));
    }
}
