"""F-09: sign-in throttle and request rate limit key on the client address; behind CC_TRUSTED_PROXIES the address a
trusted proxy forwarded, never one an untrusted peer claims. The decision itself is cc-core (TrustedProxies)."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler import catalog  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.security import InsecureStartup  # noqa: E402
from _dash import remote_client  # noqa: E402

PEER = "203.0.113.7"  # the client address _dash.REMOTE reports


@pytest.fixture
def app_for(monkeypatch):
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)

    def build(trusted: str = ""):
        monkeypatch.delenv("CC_TRUSTED_PROXIES", raising=False)
        if trusted:
            monkeypatch.setenv("CC_TRUSTED_PROXIES", trusted)
        return server.create_app("")
    return build


def _login(c, name, xff=None):
    h = {"X-Forwarded-For": xff} if xff else {}
    return c.post("/api/auth/login", json={"username": name, "password": "wrong-password-1"}, headers=h).status_code


def test_core_decision_spoofing():
    t = catalog.TrustedProxies("203.0.113.0/24")
    assert t.client_address(PEER, "6.6.6.6, 198.51.100.4") == "198.51.100.4"
    assert t.client_address("198.51.100.99", "6.6.6.6") == "198.51.100.99"  # untrusted peer: header ignored
    assert catalog.TrustedProxies("").client_address(PEER, "6.6.6.6") == PEER
    with pytest.raises(ValueError):
        catalog.TrustedProxies("not-a-cidr")


def test_default_everyone_behind_the_peer_shares_one_bucket_and_xff_is_not_believed(app_for):
    c = remote_client(app_for())
    for i in range(11):  # more than 10 failures a minute blocks
        assert _login(c, f"nobody{i}", xff=f"198.51.100.{i}") == 401
    # a spoofed rotating X-Forwarded-For does not evade the per-peer limit; another client name is refused too
    assert _login(c, "someone-else", xff="198.51.100.200") == 429


def test_trusted_proxy_gives_each_client_its_own_bucket(app_for):
    c = remote_client(app_for("203.0.113.0/24"))
    for i in range(11):  # more than 10 failures a minute blocks
        assert _login(c, f"nobody{i}", xff="198.51.100.1") == 401
    assert _login(c, "nobody-x", xff="198.51.100.1") == 429   # that client is throttled
    assert _login(c, "someone-else", xff="198.51.100.2") == 401  # another client behind the same proxy is not
    # a client forging a leftmost entry cannot dodge its own bucket: the proxy-appended rightmost one counts
    assert _login(c, "nobody-y", xff="9.9.9.9, 198.51.100.1") == 429


def test_rate_limit_uses_the_client_address(app_for, monkeypatch):
    monkeypatch.setenv("CC_DASHBOARD_RATE_LIMIT_PER_MIN", "3")
    c = remote_client(app_for("203.0.113.0/24"))
    codes = [c.get("/api/health", headers={"X-Forwarded-For": "198.51.100.1"}).status_code for _ in range(5)]
    assert 429 in codes
    assert c.get("/api/health", headers={"X-Forwarded-For": "198.51.100.2"}).status_code != 429


def test_bad_list_refuses_the_start(app_for):
    with pytest.raises(InsecureStartup):
        app_for("10.0.0.0/99")
