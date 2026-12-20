//! Python binding for the outbound URL decisions (`cc_catalog::outbound`). Pure functions: the caller does the DNS
//! lookup, the connect and the environment reading.

use cc_catalog::outbound as o;
use pyo3::prelude::*;

/// The outbound contract this core answers (a binding refuses everything when it does not see the number it expects).
#[pyfunction]
pub fn outbound_contract() -> u32 {
    o::OUTBOUND_CONTRACT
}

/// Judge a host before any lookup: `("refused", "")`, `("connect", ip)` or `("resolve", "any" | "loopback")`.
#[pyfunction]
pub fn outbound_plan_host(host: &str, shared: bool, loopback_ok: bool) -> (&'static str, String) {
    match o::plan_host(host, shared, loopback_ok) {
        o::HostPlan::Refused => ("refused", String::new()),
        o::HostPlan::Connect(ip) => ("connect", ip),
        o::HostPlan::Resolve { loopback_only } => ("resolve", if loopback_only { "loopback" } else { "any" }.to_string()),
    }
}

/// Validate the DNS answers and pick the address: `("address", ip)`, `("refused", "")` or `("none", "")`.
#[pyfunction]
pub fn outbound_pick(answers: Vec<String>, shared: bool, loopback_only: bool) -> (&'static str, String) {
    match o::pick_answer(&answers, shared, loopback_only) {
        o::Pick::Address(a) => ("address", a),
        o::Pick::Refused => ("refused", String::new()),
        o::Pick::NoAddress => ("none", String::new()),
    }
}

#[pyfunction]
pub fn outbound_is_resolvable_name(host: &str) -> bool {
    o::is_resolvable_name(host)
}

#[pyfunction]
pub fn outbound_never_reachable_host(host: &str) -> bool {
    o::never_reachable_host(host)
}

/// The trimmed URL text when it is worth parsing, else None.
#[pyfunction]
pub fn outbound_url_precheck(url: &str) -> Option<String> {
    o::url_precheck(url).map(str::to_string)
}

/// 0 refused, 1 allowed as it stands, 2 a name to resolve.
#[pyfunction]
pub fn outbound_url_check(scheme: &str, host: &str, has_credentials: bool, https_only: bool, shared: bool) -> u8 {
    match o::url_check(scheme, host, has_credentials, https_only, shared) {
        o::UrlVerdict::Refused => 0,
        o::UrlVerdict::Allowed => 1,
        o::UrlVerdict::ResolveName => 2,
    }
}

/// The port to use for an acceptable `CC_OUTBOUND_PROXY`, else None.
#[pyfunction]
#[pyo3(signature = (scheme, host, port, path, query, fragment))]
pub fn outbound_proxy_check(scheme: &str, host: &str, port: Option<u16>, path: &str, query: &str, fragment: &str) -> Option<u16> {
    o::proxy_check(scheme, host, port, path, query, fragment)
}

#[pyfunction]
pub fn outbound_no_proxy(host: &str, no_proxy: &str) -> bool {
    o::no_proxy_match(host, no_proxy)
}

/// The host normalised for the address checks: `("name", "")` for a DNS name, `("ip", address)` for a literal (an
/// IPv4-mapped IPv6 literal as its IPv4 address), `("bad", "")` for a malformed or non-dotted-decimal numeric form.
#[pyfunction]
pub fn outbound_host_ip(host: &str) -> (&'static str, String) {
    match o::host_ip(host) {
        Ok(None) => ("name", String::new()),
        Ok(Some(ip)) => ("ip", ip.to_string()),
        Err(()) => ("bad", String::new()),
    }
}

/// Whether a gateway may connect to the address (text; one that does not parse is refused).
#[pyfunction]
pub fn outbound_address_allowed(addr: &str, loopback: bool) -> bool {
    o::parse_ip(addr).is_some_and(|ip| o::address_allowed(ip, loopback))
}

/// `(is_loopback, never)` of an address: the never-rules are link-local, unspecified and multicast. An unparsable
/// address is `(false, false)`.
#[pyfunction]
pub fn outbound_ip_facts(addr: &str) -> (bool, bool) {
    o::parse_ip(addr).map_or((false, false), |ip| (ip.is_loopback(), o::never(ip)))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(outbound_contract, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_plan_host, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_pick, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_is_resolvable_name, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_never_reachable_host, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_url_precheck, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_url_check, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_proxy_check, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_no_proxy, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_host_ip, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_address_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(outbound_ip_facts, m)?)?;
    Ok(())
}
