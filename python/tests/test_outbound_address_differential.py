"""The MCP and A2A gateways' address decisions now come from the core (`_core.outbound_*`,
cc_catalog::outbound). This keeps the Python rules they replaced and compares old against new over a corpus of hosts
and addresses: zero mismatches. A core without the contract refuses everything."""
from __future__ import annotations

import ipaddress
import re

import pytest

from context_compiler import a2a_store, mcp_store, outbound_url

# ---- the rules that were in mcp_store / a2a_store before the rewire (kept here, verbatim in behaviour) ----------------
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_DOTTED_QUAD = re.compile(rf"{_OCTET}(?:\.{_OCTET}){{3}}")
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9a-fA-F]*")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def old_host_ip(host):
    name = host.lower().rstrip(".")
    if ":" in name:
        ip = ipaddress.ip_address(name)
        return ip.ipv4_mapped or ip
    if _NUMERIC_LABEL.fullmatch(name.rsplit(".", 1)[-1]):
        if not _DOTTED_QUAD.fullmatch(name):
            raise ValueError("not dotted-decimal")
        return ipaddress.ip_address(name)
    return None


def old_address_allowed(addr, loopback):
    try:
        ip = ipaddress.ip_address(str(addr))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if (ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None or ip in _NAT64
                or (int(ip) >> 32 == 0 and not ip.is_loopback)):
            return False
    if ip.is_loopback:
        return loopback
    return bool(ip.is_global) and not ip.is_multicast


def old_link_local(ip):
    return ip is not None and (ip.is_link_local or ip.is_unspecified or ip.is_multicast)


def old_loopback(host, ip):
    name = host.lower().rstrip(".")
    return name == "localhost" or name.endswith(".localhost") or (ip is not None and ip.is_loopback)


def old_a2a_allowed(address, loopback_env):
    try:
        ip = ipaddress.ip_address(str(address))
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and mapped.is_loopback:
        return False
    if ip.is_loopback:
        return loopback_env
    return a2a_store.address_public(str(address))


V4 = ["0.0.0.0", "1.1.1.1", "8.8.8.8", "9.255.255.255", "10.0.0.1", "100.64.0.1", "100.127.255.255", "100.128.0.1",
      "127.0.0.1", "127.255.255.254", "169.254.169.254", "169.254.0.1", "172.15.255.255", "172.16.0.1", "172.31.255.255",
      "172.32.0.1", "192.0.0.1", "192.0.0.170", "192.0.2.5", "192.88.99.1", "192.168.1.1", "198.18.0.1", "198.19.255.255",
      "198.51.100.7", "203.0.113.9", "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255", "93.184.216.34",
      "172.217.14.206", "52.95.110.1", "11.0.0.1", "1.0.0.0", "223.255.255.255"]
V6 = ["::", "::1", "::2", "2001:db8::1", "2001::1", "2001:4860:4860::8888", "2606:4700:4700::1111", "fe80::1", "fc00::1",
      "fd12:3456::1", "ff02::1", "ff00::", "::ffff:127.0.0.1", "::ffff:8.8.8.8", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
      "::8.8.8.8", "::127.0.0.1", "64:ff9b::808:808", "64:ff9b::7f00:1", "2002:808:808::", "2002:7f00:1::", "2001:0:4136:e378::1",
      "2001:0:0:0::1", "2a00:1450:4001:81d::200e", "100::1", "100::", "2001:2::1", "2001:10::1", "2001:20::1", "3fff::1",
      "5f00::1", "::ffff:0:0", "0:0:0:0:0:0:0:1", "[::1]", "::1%lo", "fe80::1%eth0", "::ffff:7f00:1"]
JUNK = ["", " ", "localhost", "example.com", "010.0.0.1", "1.2.3", "1.2.3.4.5", "256.1.1.1", "+1.2.3.4", "1.2.3.4 ", " 1.2.3.4",
        "0x7f.0.0.1", "2130706433", "::g", "gggg::1", "1:2:3:4:5:6:7:8:9", "١.٢.٣.٤", "1.2.3.4%eth0", "fe80::1%", "::1%%", "0177.0.0.1"]
HOSTS = ["localhost", "LOCALHOST.", "a.localhost", "x.y.localhost", "metadata.google.internal", "example.com", "EXAMPLE.COM.",
         "2130706433", "127.1", "0x7f.1", "0177.0.0.1", "127.0.0.1", "127.000.000.001", "1.2.3.4", "1.2.3.4.", "8.8.8.8",
         "169.254.169.254", "0xa9.0xfe.0xa9.0xfe", "017700000001", "::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
         "::ffff:7f00:1", "fe80::1", "fe80::1%eth0", "2001:db8::1", "[::1]", "a-b.example", "xn--bcher-kva.example",
         "1.2.3", "1.2", "4294967295", "4294967296", "0x", "0X7F.0.0.1", "0x7f.0x0.0x0.0x1", "10.0.0.1", "100.64.0.1",
         "192.168.0.1", "1.2.3.04", "01.2.3.4", "1.2.3.4.5", "foo.123", "foo.0x1f", "foo.0xzz", "a.b.c.d", "999.1.1.1",
         "0.0.0.0", "224.0.0.1", "255.255.255.255", "10.0.0.1.", "::", "::ffff:0:0", "1::1", "1:2:3:4:5:6:7:8"]


@pytest.fixture(autouse=True)
def _contract():
    assert outbound_url._SUPPORTED, "the loaded core must answer the outbound contract: rebuild it"


def _norm(f, *a):
    try:
        r = f(*a)
    except ValueError:
        return "ValueError"
    # a `%scope` suffix is dropped by the core and never changes a decision: compare the address without it
    return None if r is None else str(r).split("%")[0]


def test_host_normalisation_matches_over_the_host_corpus():
    mism = [(h, _norm(old_host_ip, h), _norm(mcp_store._host_ip, h)) for h in HOSTS + JUNK + V4 + V6
            if _norm(old_host_ip, h) != _norm(mcp_store._host_ip, h)]
    assert mism == [], mism


def test_address_allowed_matches_for_every_address_and_both_loopback_settings():
    mism = []
    for a in V4 + V6 + JUNK:
        for lb in (False, True):
            if old_address_allowed(a, lb) != mcp_store.address_allowed(a, lb):
                mism.append((a, lb, old_address_allowed(a, lb), mcp_store.address_allowed(a, lb)))
    assert mism == [], mism


def test_link_local_and_loopback_classification_match():
    mism = []
    for h in HOSTS + V4 + V6:
        try:
            ip_old = old_host_ip(h)
            ip_new = mcp_store._host_ip(h)
        except ValueError:
            continue
        if old_link_local(ip_old) != mcp_store._link_local(ip_new):
            mism.append((h, "link_local"))
        if old_loopback(h, ip_old) != mcp_store._loopback(h, ip_new):
            mism.append((h, "loopback"))
    assert mism == [], mism


def test_the_a2a_gateway_address_rule_matches(monkeypatch):
    mism = []
    for env in ("0", "1"):
        monkeypatch.setenv(a2a_store.LOOPBACK_ENV, env)
        for a in V4 + V6 + JUNK:
            if old_a2a_allowed(a, env == "1") != a2a_store.address_allowed(a):
                mism.append((a, env, old_a2a_allowed(a, env == "1"), a2a_store.address_allowed(a)))
    assert mism == [], mism


def test_a_core_without_the_contract_refuses_everything(monkeypatch):
    monkeypatch.setattr(outbound_url, "_SUPPORTED", False)
    assert mcp_store.address_allowed("8.8.8.8", False) is False
    assert a2a_store.address_allowed("8.8.8.8") is False
    with pytest.raises(ValueError):
        mcp_store._host_ip("example.com")
    with pytest.raises(mcp_store.McpStoreError):
        mcp_store.check_endpoint("https://example.com/mcp")
