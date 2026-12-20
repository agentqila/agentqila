"""Security audit M1: the proxy refuses a request whose Host is not one of its own names (DNS rebinding) and a
request a browser sent from another site (Origin / Sec-Fetch-Site), before anything is forwarded or a key is added."""
import http.client
import json

import pytest

import proxy_session as ps
from context_compiler import proxy_origin as po
from context_compiler.trace import TraceWriter

BODY = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}


# ── the rules ──

def test_split_host_forms():
    assert po.split_host("LocalHost:8760") == ("localhost", 8760)
    assert po.split_host("[::1]:8760") == ("::1", 8760)
    assert po.split_host("proxy.example") == ("proxy.example", None)
    for bad in ("", "*", "*.example", "a/b", "user@host", "host:0", "host:99999", "host:x", "[::1", "[::1]x"):
        assert po.split_host(bad) is None, bad


def test_local_mode_host_rule():
    g = po.OriginGuard.from_env({})
    assert g.host_checked(shared=False)
    for ok in ("localhost", "localhost:8760", "LOCALHOST:1", "127.0.0.1:8760", "[::1]:8760", "192.168.1.20:8760",
               "10.0.0.5"):
        assert g.check([("Host", ok)]) is None, ok
    for bad in ("evil.example", "evil.example:8760", "localhost.evil.example", "127.0.0.1.evil.example:8760",
                "localhost.", "a b", ""):
        assert g.check([("Host", bad)]) == po.HOST_REFUSED, bad
    assert g.check([]) is None  # no Host at all: not a browser
    assert g.check([("Host", "localhost"), ("host", "evil.example")]) == po.HOST_REFUSED
    assert g.status()["refused"][po.HOST_REFUSED] == 8


def test_allowed_hosts_by_name_and_port():
    g = po.OriginGuard.from_env({po.HOSTS_ENV: "proxy.example, box.lan:8760, *.bad"})
    assert g.check([("Host", "proxy.example")]) is None
    assert g.check([("Host", "Proxy.Example:443")]) is None
    assert g.check([("Host", "box.lan:8760")]) is None
    assert g.check([("Host", "box.lan:9999")]) == po.HOST_REFUSED
    assert g.check([("Host", "x.bad")]) == po.HOST_REFUSED  # the wildcard entry was ignored
    assert g.status()["invalid_settings"] == [po.HOSTS_ENV]


def test_shared_mode_checks_host_only_when_the_operator_lists_names():
    g = po.OriginGuard.from_env({})  # behind a reverse proxy under a name only the operator knows
    assert not g.host_checked(shared=True) and g.check([("Host", "llm.corp.example")], shared=True) is None
    assert g.status(shared=True)["host_check"] is False and g.status()["host_check"] is True
    assert g.check([("Host", "llm.corp.example"), ("Origin", "https://evil.example")], shared=True) == po.ORIGIN_REFUSED
    g = po.OriginGuard.from_env({po.HOSTS_ENV: "llm.corp.example"})
    assert g.host_checked(shared=True) and g.check([("Host", "llm.corp.example")], shared=True) is None
    assert g.check([("Host", "other.example")], shared=True) == po.HOST_REFUSED
    assert g.check([("Host", "proxy:8760")], shared=True) == po.HOST_REFUSED  # a service name must be listed too


def test_origin_rule():
    g = po.OriginGuard.from_env({po.ORIGINS_ENV: "https://app.example/, null, nonsense"})
    host = ("Host", "localhost:8760")
    assert g.check([host]) is None  # command-line clients and SDKs send no Origin
    assert g.check([host, ("Origin", "https://APP.example")]) is None
    assert g.check([host, ("Origin", "null")]) is None
    for bad in ("https://evil.example", "http://localhost:3000", "http://localhost:8760", "https://app.example:444"):
        assert g.check([host, ("Origin", bad)]) == po.ORIGIN_REFUSED, bad
    assert g.check([host, ("Origin", "https://app.example"), ("Origin", "https://app.example")]) == po.ORIGIN_REFUSED
    # a browser's request from another site that carries no Origin (an image, a link)
    assert g.check([host, ("Sec-Fetch-Site", "cross-site")]) == po.ORIGIN_REFUSED
    assert g.check([host, ("Sec-Fetch-Site", "same-site")]) == po.ORIGIN_REFUSED
    assert g.check([host, ("Sec-Fetch-Site", "none")]) is None  # typed into the address bar
    assert g.check([host, ("Sec-Fetch-Site", "same-origin")]) is None
    assert g.check([host, ("Sec-Fetch-Site", "cross-site"), ("Origin", "https://app.example")]) is None
    assert g.status()["invalid_settings"] == [po.ORIGINS_ENV]
    assert po.OriginGuard.from_env({}).check([host, ("Origin", "null")]) == po.ORIGIN_REFUSED


def test_gateway_routes_keep_their_own_origin_lists():
    g = po.OriginGuard.from_env({})
    assert g.check([("Host", "localhost"), ("Origin", "https://agent.example")], origin=False) is None
    assert g.check([("Host", "evil.example"), ("Origin", "https://agent.example")], origin=False) == po.HOST_REFUSED


# ── on the wire ──

@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_origin_guard_test")


@pytest.fixture
def live(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "ORIGIN_GUARD", po.OriginGuard.from_env({}))
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    yield s
    s.close()


def _send(s, method="POST", path="/v1/messages", host=None, headers=None, body=BODY):
    c = http.client.HTTPConnection(*s.addr, timeout=30)
    try:
        c.putrequest(method, path, skip_host=True)
        if host is not None:
            c.putheader("Host", host)
        raw = json.dumps(body).encode() if body is not None else b""
        if body is not None:
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        c.endheaders(raw if body is not None else None)
        r = c.getresponse()
        return r.status, r.read(), {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


def test_a_rebound_host_is_refused_and_nothing_is_forwarded(live):
    status, body, headers = _send(live, host="evil.example:8760")
    assert status == 403
    err = json.loads(body)["error"]
    assert "AgentQila" in err["message"] and "host_not_allowed" in err["message"]
    assert "evil.example" not in body.decode()  # the header value is never echoed
    assert headers.get("x-should-retry") == "false"
    assert ps.Upstream.requests == []


def test_loopback_names_and_addresses_are_served(live):
    for host in ("localhost:%d" % live.addr[1], "127.0.0.1:%d" % live.addr[1], "[::1]:%d" % live.addr[1]):
        status, _, _ = _send(live, host=host)
        assert status == 200, host
    assert len(ps.Upstream.requests) == 3


def test_a_browser_origin_is_refused_and_nothing_is_forwarded(live):
    host = "localhost:%d" % live.addr[1]
    status, body, _ = _send(live, host=host, headers={"Origin": "https://evil.example"})
    assert status == 403 and "origin_not_allowed" in json.loads(body)["error"]["message"]
    status, body, _ = _send(live, "GET", "/v1/models", host=host, headers={"Sec-Fetch-Site": "cross-site"}, body=None)
    assert status == 403 and "origin_not_allowed" in json.loads(body)["error"]["message"]
    status, _, _ = _send(live, "DELETE", "/v1/files/file_1", host=host, headers={"Origin": "https://evil.example"},
                         body=None)
    assert status == 403
    assert ps.Upstream.requests == []


def test_an_allow_listed_origin_and_a_listed_host_are_served(live, proxy, monkeypatch):
    monkeypatch.setattr(proxy, "ORIGIN_GUARD", po.OriginGuard.from_env(
        {po.ORIGINS_ENV: "https://app.example", po.HOSTS_ENV: "llm.corp.example"}))
    status, _, _ = _send(live, host="llm.corp.example", headers={"Origin": "https://app.example"})
    assert status == 200 and len(ps.Upstream.requests) == 1


def test_the_proxys_own_endpoints_follow_the_host_rule(live):
    status, body, _ = _send(live, "GET", "/__cc_live", host="evil.example", body=None)
    assert status == 403 and b"host_not_allowed" in body
    status, _, _ = _send(live, "GET", "/__cc_live", host="localhost", body=None)
    assert status == 200
    status, body, _ = _send(live, "GET", "/__cc_status", host="localhost", body=None)
    assert status == 200 and json.loads(body)["origin_guard"]["refused"]["host_not_allowed"] == 1
