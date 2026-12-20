"""Connect page (OC3): the catalogue, the proxy URL rules, the proxy's content-free recent-clients ring, the passive
check, the optional test, and the routes on the real dashboard app (viewer vs admin). No real provider, key or token."""
from __future__ import annotations

import json
import re
import time

import pytest

import proxy_session as ps
from context_compiler import connect
from context_compiler.trace import TraceWriter

fastapi = pytest.importorskip("fastapi")
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402


# -- catalogue ---------------------------------------------------------------------------------------------------------

def test_catalogue_shape_and_ids():
    cat = connect.load_catalogue()
    ids = [s["id"] for s in cat["snippets"]]
    assert len(ids) == len(set(ids))
    paths = {p["id"] for p in cat["paths"]}
    assert {s["path"] for s in cat["snippets"]} <= paths
    assert {n["path"] for n in cat["not_covered"]} <= paths
    for s in cat["snippets"]:
        assert s["language"] in ("python", "node", "shell", "json", "toml"), s["id"]
        assert s["template"].strip() and s["title"].strip()
        assert set(re.findall(r"\{\{([A-Z_]+)\}\}", s["template"])) <= set(cat["placeholders"]), s["id"]


def test_the_token_is_always_a_placeholder_never_a_value():
    cat = connect.load_catalogue()
    assert cat["placeholders"]["WORKSPACE_TOKEN"] == "<your-workspace-token>"
    for s in cat["snippets"]:
        assert "ccwt_" not in s["template"], s["id"]
    # filling the proxy URL does not touch the token
    out = connect.fill("{{PROXY_URL}} {{WORKSPACE_TOKEN}} {{OTHER}}",
                       connect.placeholder_values("https://cc.example.com:8760/"))
    assert out == "https://cc.example.com:8760 <your-workspace-token> {{OTHER}}"


def test_every_path_says_what_it_does_not_cover():
    cat = connect.load_catalogue()
    for p in cat["paths"]:
        assert any(n["path"] == p["id"] for n in cat["not_covered"]), p["id"]
    text = json.dumps(cat["not_covered"])
    assert "BedrockModel" in text and "proxy only" in text


# -- proxy URL ---------------------------------------------------------------------------------------------------------

def test_proxy_url_is_never_guessed_in_shared_mode():
    assert connect.proxy_url_info({}, "shared")["url"] is None
    assert "CC_PROXY_URL" in connect.proxy_url_info({}, "shared")["guidance"]
    info = connect.proxy_url_info({"CC_PROXY_URL": "https://cc.example.com:8760/"}, "shared")
    assert info == {**info, "url": "https://cc.example.com:8760", "source": "CC_PROXY_URL"}
    bad = connect.proxy_url_info({"CC_PROXY_URL": "ftp://x"}, "local")
    assert bad["url"] is None and bad["source"] == "unknown"  # a set but invalid value is not replaced by a default
    for evil in ("http://user:pw@host:1", "http://h:1/?q=1", "javascript:alert(1)"):
        assert connect.proxy_url_info({"CC_PROXY_URL": evil}, "local")["url"] is None


def test_local_mode_offers_the_loopback_default_labelled_as_a_default():
    info = connect.proxy_url_info({}, "local")
    assert info["url"] == connect.LOCAL_PROXY_DEFAULT and info["source"] == "default"


# -- the ring and the passive check ------------------------------------------------------------------------------------

def test_ring_is_bounded_and_holds_no_content():
    ring = connect.SeenRing(maxlen=5)
    for i in range(12):
        ring.note(path="/v1/messages?secret=abc", status=200, user_agent="Anthropic/Python 0.86.0\x00\n" + "x" * 200,
                  model="claude-haiku-4-5", workspace="ws_a", token_id="ccwt_0123456789abcdef", now=1000 + i)
    rows = ring.snapshot()
    assert len(rows) == 5 and rows[-1]["seq"] == 12
    e = rows[-1]
    assert e["route"] == "/v1/messages" and len(e["client"]) <= 60 and "\x00" not in e["client"]
    assert set(e) == {"ts", "route", "status", "client", "model", "workspace", "token_id", "seq"}
    ring.note(path="/v1/responses/resp_0123456789abcdef0123456789", status=200)
    assert ring.snapshot()[-1]["route"] == "/v1/responses/:id"


def test_last_seen_filters_by_workspace_in_shared_mode_and_by_time():
    rows = [{"ts": 10, "route": "/v1/messages", "status": 200, "client": "a", "model": "m", "workspace": "ws_a"},
            {"ts": 20, "route": "/v1/messages", "status": 401, "client": "b", "model": "", "workspace": "ws_b"}]
    a = connect.last_seen(rows, "ws_a", 0, "shared")
    assert a["seen"] and a["count"] == 1 and a["latest"]["client"] == "a" and a["latest"]["status"] == 200
    assert not connect.last_seen(rows, "ws_a", 10, "shared")["seen"]  # only newer than `since`
    assert connect.last_seen(rows, "ws_c", 0, "shared")["latest"] is None
    local = connect.last_seen(rows, "ws_default", 15, "local")
    assert local["seen"] and local["latest"]["client"] == "b"  # one workspace in local mode
    assert "workspace" not in a["latest"]  # not echoed


# -- the optional test -------------------------------------------------------------------------------------------------

def test_send_test_sends_one_tiny_request_and_never_returns_the_token():
    seen = []

    def transport(url, headers, body, timeout):
        seen.append((url, headers, json.loads(body)))
        return 200, b"{}"

    out = connect.send_test("http://127.0.0.1:8760/", "ccwt_0123456789abcdef_" + "a" * 20, "anthropic",
                            transport=transport)
    url, headers, body = seen[0]
    assert url == "http://127.0.0.1:8760/v1/messages" and body["max_tokens"] == 1 and len(seen) == 1
    assert headers["X-CC-Token"].startswith("ccwt_") and headers["user-agent"] == connect.TEST_MARK
    assert out["ok"] and out["status"] == 200 and "ccwt_" not in json.dumps(out)
    refused = connect.send_test("http://127.0.0.1:8760", "t", "openai",
                                transport=lambda *a: (401, b'{"error": "invalid_credential"}'))
    assert not refused["ok"] and refused["code"] == "invalid_credential" and refused["route"] == "/v1/chat/completions"

    def boom(*a):
        raise OSError("connect to http://secret-host failed")

    down = connect.send_test("http://127.0.0.1:8760", "", transport=boom)
    assert down["code"] == "unreachable" and "secret-host" not in json.dumps(down)
    with pytest.raises(ValueError):
        connect.send_test("file:///etc/passwd", "")
    with pytest.raises(ValueError):
        connect.send_test("http://127.0.0.1:8760", "", family="gemini")


# -- the proxy records requests (live proxy over a fake upstream) -------------------------------------------------------

def _proxy(monkeypatch):
    proxy = ps.load_proxy("cc_proxy_connect_test")
    monkeypatch.setattr(proxy, "SEEN", connect.SeenRing())
    return proxy, ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))


def test_proxy_ring_records_a_request_content_free_and_reports_it_in_status(monkeypatch):
    proxy, s = _proxy(monkeypatch)
    try:
        t0 = time.time()
        body = {"model": "claude-haiku-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "TOPSECRET-PROMPT"}]}
        status, _raw = s.post(body, headers={"User-Agent": "Anthropic/Python 9.9.9"})
        assert status == 200 and s.settle(1)
        st = json.loads(s.get("/__cc_status")[1])
        rows = st["recent_clients"]
        assert len(rows) == 1
        e = rows[0]
        assert e["route"] == "/v1/messages" and e["status"] == 200 and e["client"] == "Anthropic/Python 9.9.9"
        assert e["model"] == "claude-haiku-4-5" and e["ts"] >= t0 - 1 and e["workspace"] == "ws_default"
        assert "TOPSECRET" not in json.dumps(st["recent_clients"])
        # the status endpoint's own calls are not "requests from an agent"
        assert len(json.loads(s.get("/__cc_status")[1])["recent_clients"]) == 1
    finally:
        s.close()


def test_proxy_ring_records_a_refused_request_with_its_status(monkeypatch):
    proxy, s = _proxy(monkeypatch)
    try:
        status, _ = s.post({"model": "m"}, path="/v1/gemini-nope:generateContent")
        assert status >= 400 and s.settle(1)
        rows = json.loads(s.get("/__cc_status")[1])["recent_clients"]
        assert rows and rows[-1]["status"] == status
    finally:
        s.close()


# -- the routes on the real dashboard app ------------------------------------------------------------------------------

class _Db:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        _Db.audit.append(kw)


_Db.audit = []


@pytest.fixture
def app(monkeypatch):
    _Db.audit = []
    monkeypatch.setattr(server, "_get_db", lambda dsn: _Db())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")  # nothing listens: never the real proxy on 8760
    return server.create_app("")


def test_routes_are_declared_with_permission_and_scope():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    assert ROUTE_PERMISSIONS[("GET", "/api/connect")] == "read"
    assert ROUTE_PERMISSIONS[("GET", "/api/connect/last-seen")] == "read"
    assert ROUTE_PERMISSIONS[("POST", "/api/connect/test")] == "config"
    for k in ROUTE_PERMISSIONS:
        if k[1] == "/api/connect" or k[1].startswith("/api/connect/"):  # not /api/connectors (the data connectors, org scope)
            # the client-config route serves the org-level client profile defaults (scope org), not one workspace's data
            # the org-level routing, client and upstream settings are org scope; the rest is one workspace's data
            # the clients and upstreams routes are install scope (scope.py: install-wide config of an install admin)
            assert ROUTE_SCOPES[k] in ("workspace", "org", "install"), k
            if k[1] not in ("/api/connect/routing",) and not k[1].startswith(("/api/connect/clients/", "/api/connect/upstreams/", "/api/connect/provider-keys")):
                assert ROUTE_SCOPES[k] == "workspace", k


def test_viewer_reads_the_page_but_only_admin_may_send_the_test(app, monkeypatch):
    v, a = make_user(app, Role.VIEWER), make_user(app, Role.ADMIN)
    c = local_client(app)
    r = c.get("/api/connect", headers=auth(v.token))
    assert r.status_code == 200
    d = r.json()
    assert d["mode"] == "local" and d["proxy_url"]["source"] == "CC_PROXY_URL" and d["status"]["proxy_reachable"] is False
    assert {p["id"] for p in d["catalogue"]["paths"]} == {"base_url", "sdk", "headers"}
    assert "ccwt_" not in json.dumps(d)
    ls = c.get("/api/connect/last-seen?since=0", headers=auth(v.token)).json()
    assert ls["reachable"] is False and ls["seen"] is False and ls["latest"] is None
    assert c.get("/api/connect/last-seen?since=abc", headers=auth(v.token)).status_code == 400
    assert c.post("/api/connect/test", json={"confirm": True}, headers=auth(v.token)).status_code == 403


def test_test_route_needs_confirm_sends_one_request_and_audits_without_the_token(app, monkeypatch):
    sent = []
    from context_compiler import connect_api
    real = connect.send_test
    monkeypatch.setattr(connect_api.connect, "send_test", lambda u, t, f="anthropic", m=None, transport=None, timeout=20.0:
                        real(u, t, f, m, transport=lambda url, h, b, to: (sent.append((url, h)), (200, b"{}"))[1]))
    a = make_user(app, Role.ADMIN)
    c = local_client(app)
    assert c.post("/api/connect/test", json={}, headers=auth(a.token)).status_code == 400
    assert c.post("/api/connect/test", json={"confirm": False}, headers=auth(a.token)).json()["error"] == "confirm_required"
    assert not sent  # nothing was sent without the confirmation
    for bad in ({"confirm": True, "family": "gemini"}, {"confirm": True, "token": "a b"},
                {"confirm": True, "token": "a\r\nX: y"}, {"confirm": True, "model": "../x y"}):
        assert c.post("/api/connect/test", json=bad, headers=auth(a.token)).status_code == 400
    tok = "ccwt_0123456789abcdef_" + "z" * 30
    r = c.post("/api/connect/test", json={"confirm": True, "token": tok, "proxy_url": "http://evil.example"},
               headers=auth(a.token))
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["token_used"] is True
    assert len(sent) == 1 and sent[0][0].startswith("http://127.0.0.1:9/")  # the body's URL is ignored
    assert sent[0][1]["X-CC-Token"] == tok
    assert tok not in r.text
    assert [x for x in _Db.audit if x["action"] == "connect_test"] and len([x for x in _Db.audit if x["action"] == "connect_test"]) == 1
    assert tok not in json.dumps(_Db.audit) and "z" * 10 not in json.dumps(_Db.audit)


def test_last_seen_route_flips_to_seen_through_a_live_proxy(app, monkeypatch):
    """The whole passive check: a request through a real proxy instance, the dashboard route reading its status."""
    proxy, s = _proxy(monkeypatch)
    try:
        host, port = s.addr
        monkeypatch.setenv("CC_PROXY_URL", f"http://127.0.0.1:{port}")
        v = make_user(app, Role.VIEWER)
        c = local_client(app)
        t0 = time.time()
        assert c.get(f"/api/connect/last-seen?since={t0}", headers=auth(v.token)).json()["seen"] is False
        assert s.post({"model": "claude-haiku-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]},
                      headers={"User-Agent": "my-agent/1.0"})[0] == 200
        assert s.settle(1)
        out = c.get(f"/api/connect/last-seen?since={t0 - 1}", headers=auth(v.token)).json()
        assert out["reachable"] and out["seen"] and out["latest"]["client"] == "my-agent/1.0"
        assert out["latest"]["route"] == "/v1/messages" and out["latest"]["status"] == 200
        page = c.get("/api/connect", headers=auth(v.token)).json()
        assert page["status"]["proxy_reachable"] is True and page["proxy_url"]["url"] == f"http://127.0.0.1:{port}"
        # the optional test, end to end through the same proxy and its FAKE upstream (no provider is reached)
        a = make_user(app, Role.ADMIN)
        r = c.post("/api/connect/test", json={"confirm": True}, headers=auth(a.token)).json()
        assert r["ok"] and r["status"] == 200
        assert any(u[0] == "POST" and u[1] == "/v1/messages" for u in ps.Upstream.requests)
    finally:
        s.close()
