"""The outbound decisions are Rust (`cc_catalog::outbound`); this module checks the wrapper: the handshake, the fail-closed
path for a core without the contract, and the integer / mapped-IPv6 spellings through the Python API."""
import pytest

from context_compiler import _core, outbound_url
from context_compiler.outbound_url import OutboundUrlError, check_outbound_url, never_reachable_host, resolve_validated


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.delenv("CC_OUTBOUND_PROXY", raising=False)


def test_core_answers_the_outbound_contract():
    assert _core.outbound_contract() == outbound_url.OUTBOUND_CONTRACT
    assert outbound_url._SUPPORTED


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "0177.0.0.1", "127.1", "169.254.43518", "::ffff:169.254.169.254",
                                   "metadata.google.internal", "0.0.0.0", "ff02::1"])
def test_spellings_are_refused_everywhere(host):
    assert never_reachable_host(host) or host in ("0x7f000001", "0177.0.0.1", "127.1")
    with pytest.raises(OutboundUrlError):
        resolve_validated(host, 443)


def test_mapped_ipv6_is_judged_as_its_ipv4_address(monkeypatch):
    assert resolve_validated("::ffff:8.8.8.8", 443) == "8.8.8.8"
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    with pytest.raises(OutboundUrlError):
        resolve_validated("::ffff:127.0.0.1", 443)


def test_a_core_without_the_contract_refuses_everything(monkeypatch):
    monkeypatch.setattr(outbound_url, "_SUPPORTED", False)
    with pytest.raises(OutboundUrlError):
        check_outbound_url("https://example.com/")
    with pytest.raises(OutboundUrlError):
        resolve_validated("8.8.8.8", 443)
    assert never_reachable_host("example.com") is True
    assert outbound_url.host_resolves_refused("example.com") is True
    assert not outbound_url.outbound_allowed("https://8.8.8.8/")
    assert outbound_url.parse_outbound_proxy("") is None
    with pytest.raises(OutboundUrlError):
        outbound_url.parse_outbound_proxy("http://proxy.corp:3128")


def test_handshake_fails_closed_on_a_core_without_the_symbol(monkeypatch):
    monkeypatch.delattr(_core, "outbound_contract")
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    assert outbound_url._handshake() is False
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    with pytest.raises(ImportError):
        outbound_url._handshake()
