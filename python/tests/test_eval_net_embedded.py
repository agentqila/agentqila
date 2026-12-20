"""Embedded IPv4 behind IPv6 prefixes: every rule applies to the embedded address too (review round 4)."""
from __future__ import annotations

import ipaddress

import pytest

from context_compiler import eval_net


@pytest.mark.parametrize("addr", ["64:ff9b::10.0.0.1", "64:ff9b::127.0.0.1", "::10.0.0.1", "2002:7f00:1::", "::ffff:10.0.0.1",
                                  "2002:0a00:0001::", "64:ff9b::192.168.1.1", "::ffff:127.0.0.1", "64:ff9b:1::10.0.0.1"])
def test_private_or_loopback_v4_behind_a_v6_prefix_is_refused_on_a_shared_install(addr):
    assert eval_net.blocked(ipaddress.ip_address(addr), False) is not None


@pytest.mark.parametrize("addr", ["64:ff9b::169.254.169.254", "2002:a9fe:a9fe::", "::a9fe:a9fe", "::ffff:169.254.169.254",
                                  "64:ff9b::100.100.100.200", "2002:6464:c8::", "64:ff9b::0.0.0.0"])
def test_metadata_and_shared_addresses_behind_a_v6_prefix_are_refused_even_for_a_local_install(addr):
    assert eval_net.blocked(ipaddress.ip_address(addr), True) is not None


@pytest.mark.parametrize("addr", ["64:ff9b::10.0.0.1", "::ffff:10.0.0.1", "2002:7f00:1::", "::1", "::ffff:127.0.0.1"])
def test_a_local_install_still_allows_private_and_loopback_forms(addr):
    assert eval_net.blocked(ipaddress.ip_address(addr), True) is None


def test_a_public_v4_behind_a_prefix_and_plain_public_addresses_pass():
    for addr in ("64:ff9b::93.184.216.34", "2002:5db8:d822::", "::ffff:93.184.216.34", "93.184.216.34", "2606:2800:220:1::1"):
        assert eval_net.blocked(ipaddress.ip_address(addr), False) is None, addr


def test_the_url_check_uses_the_same_rule():
    for url in ("http://[64:ff9b::10.0.0.1]/", "http://[2002:7f00:1::]/", "http://[::ffff:10.0.0.1]/"):
        eval_net.check_url(url, local_ok=True)
        with pytest.raises(eval_net.NetRefused):
            eval_net.check_url(url, local_ok=False)


def _teredo(server: str, client: str) -> ipaddress.IPv6Address:
    s, c = int(ipaddress.IPv4Address(server)), int(ipaddress.IPv4Address(client))
    return ipaddress.IPv6Address((0x20010000 << 96) | (s << 64) | (0x8000 << 48) | ((0x1234 ^ 0xFFFF) << 32) | (c ^ 0xFFFFFFFF))


def test_teredo_carries_its_server_and_its_obfuscated_client_v4():
    got = eval_net._embedded_v4(_teredo("93.184.216.34", "10.0.0.1"))
    assert ipaddress.IPv4Address("93.184.216.34") in got and ipaddress.IPv4Address("10.0.0.1") in got


@pytest.mark.parametrize("server,client", [("93.184.216.34", "169.254.169.254"), ("169.254.169.254", "93.184.216.34"),
                                           ("93.184.216.34", "100.100.100.200")])
def test_metadata_behind_teredo_is_refused_even_for_a_local_install(server, client):
    assert eval_net.blocked(_teredo(server, client), True) is not None


@pytest.mark.parametrize("server,client", [("93.184.216.34", "10.0.0.1"), ("93.184.216.34", "127.0.0.1"), ("10.0.0.1", "93.184.216.34")])
def test_private_or_loopback_behind_teredo_is_refused_on_a_shared_install(server, client):
    assert eval_net.blocked(_teredo(server, client), False) is not None
