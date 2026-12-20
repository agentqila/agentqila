"""Authenticated key check: states, guard, no key in result/logs/exceptions, and the route."""
import logging
import socket

import pytest

from context_compiler import provider_key_check as PKC
from context_compiler.dashboard import upstreams_api as UA

KEY = "sk-ant-api03-SECRETSECRETSECRET1234"


class T:
    def __init__(self, status=200, exc=None):
        self.status, self.exc, self.calls = status, exc, []

    def __call__(self, scheme, host, path, headers):
        self.calls.append((scheme, host, path, dict(headers)))
        if self.exc:
            raise self.exc
        return self.status


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for v in ("CC_UPSTREAM", "CC_INSTALL_MODE", "CC_SANDBOX"):
        monkeypatch.delenv(v, raising=False)


def test_check_valid_on_200():
    t = T(200)
    r = PKC.check("anthropic", KEY, transport=t)
    assert r["state"] == "valid" and r["host"] == "api.anthropic.com" and r["message"]
    assert t.calls == [("https", "api.anthropic.com", "/v1/models", {"x-api-key": KEY, "anthropic-version": "2023-06-01"})]
    r = PKC.check("openai", "sk-abcdefghijklmnop1234", transport=(t := T(200)))
    assert r["host"] == "api.openai.com" and t.calls[0][3] == {"Authorization": "Bearer sk-abcdefghijklmnop1234"}


@pytest.mark.parametrize("status,state", [(401, "rejected"), (403, "rejected"), (429, "rate_limited"), (500, "unknown"), (302, "unknown")])
def test_check_status_states(status, state):
    assert PKC.check("anthropic", KEY, transport=T(status))["state"] == state


def test_check_unreachable_on_timeout_and_dns_error():
    for exc in (socket.timeout(), TimeoutError(), socket.gaierror("nope"), UA.Refused("dns_failed"), ConnectionError()):
        assert PKC.check("anthropic", KEY, transport=T(exc=exc))["state"] == "unreachable"


def test_configured_upstream_host_is_used(monkeypatch):
    monkeypatch.setenv("CC_UPSTREAM", "https://gw.example.com:8443/anthropic")
    t = T(200)
    r = PKC.check("anthropic", KEY, transport=t)
    assert r["host"] == "gw.example.com:8443" and t.calls[0][2] == "/anthropic/v1/models"


def test_check_never_follows_redirect_and_blocks_private_address(monkeypatch):
    assert PKC.check("anthropic", KEY, transport=T(302))["state"] == "unknown"
    t = T(200)
    monkeypatch.setenv("CC_UPSTREAM", "https://127.0.0.1")
    assert PKC.check("anthropic", KEY, transport=t)["state"] == "unreachable" and t.calls == []
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setenv("CC_UPSTREAM", "https://10.0.0.5")
    assert PKC.check("anthropic", KEY, transport=t)["state"] == "unreachable" and t.calls == []
    # the real transport: a name resolving to a private address is refused before any connection
    monkeypatch.delenv("CC_INSTALL_MODE")
    monkeypatch.setenv("CC_UPSTREAM", "https://gw.corp.net")
    monkeypatch.setattr(UA, "_getaddrinfo", lambda h, p: [(0, 0, 0, "", ("10.1.2.3", p))])
    monkeypatch.setattr(UA, "_connect", lambda *a: pytest.fail("connected to a private address"))
    assert PKC.check("anthropic", KEY)["state"] == "unreachable"


def test_result_and_logs_never_contain_the_key(caplog):
    caplog.set_level(logging.DEBUG)
    out = []
    for t in (T(200), T(401), T(exc=RuntimeError("boom " + KEY))):
        out.append(str(PKC.check("anthropic", KEY, transport=t)))
    assert KEY not in "".join(out) and "SECRETSECRET" not in caplog.text + "".join(out)


@pytest.mark.parametrize("up", ["http://gw.example.com:443", "http://gw.example.com:8443", "http://gw.example.com", "http://127.0.0.1:8443"])
def test_plain_http_is_never_used_for_a_key(monkeypatch, up):
    monkeypatch.setenv("CC_UPSTREAM", up)
    t = T(200)
    r = PKC.check("anthropic", KEY, transport=t)
    assert r["state"] == "unreachable" and t.calls == [] and "not allowed" in r["message"] and KEY not in str(r)


def test_http_loopback_only_under_sandbox_and_https_still_works(monkeypatch):
    monkeypatch.setenv("CC_UPSTREAM", "http://127.0.0.1:9000")
    monkeypatch.setenv("CC_SANDBOX", "1")
    t = T(200)
    assert PKC.check("anthropic", KEY, transport=t)["state"] == "valid" and t.calls[0][0] == "http"
    monkeypatch.setenv("CC_UPSTREAM", "http://gw.example.com:443")  # sandbox does not open non-loopback http
    assert PKC.check("anthropic", KEY, transport=T(200))["state"] == "unreachable"
    monkeypatch.setenv("CC_UPSTREAM", "https://gw.corp.net:443")
    assert PKC.check("anthropic", KEY, transport=T(200))["state"] == "valid"


@pytest.mark.parametrize("up", ["gw.example.com", "//gw.example.com", "http://", "ftp://x.com", "https://[bad"])
def test_scheme_less_or_unparseable_upstream_falls_back_to_public_host(monkeypatch, up):
    monkeypatch.setenv("CC_UPSTREAM", up)
    t = T(200)
    r = PKC.check("anthropic", KEY, transport=t)
    assert r["host"] == "api.anthropic.com" and t.calls[0][0] == "https"
