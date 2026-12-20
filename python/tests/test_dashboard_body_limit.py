"""The dashboard refuses oversized request bodies before routing (413 `request_too_large`), and the public
(unauthenticated) routes count against the per-address rate limiter (audit finding M4)."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import access, server  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402


def _app(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def test_the_default_limit_is_ten_megabytes_and_a_bad_setting_falls_back(monkeypatch):
    monkeypatch.delenv("CC_DASHBOARD_MAX_BODY_BYTES", raising=False)
    assert access.max_body_bytes() == 10 * 1024 * 1024
    monkeypatch.setenv("CC_DASHBOARD_MAX_BODY_BYTES", "2048")
    assert access.max_body_bytes() == 2048
    for bad in ("", "abc", "0", "-5"):
        monkeypatch.setenv("CC_DASHBOARD_MAX_BODY_BYTES", bad)
        assert access.max_body_bytes() == 10 * 1024 * 1024


def test_a_declared_oversized_body_is_refused_before_the_handler(monkeypatch):
    c = remote_client(_app(monkeypatch, CC_DASHBOARD_MAX_BODY_BYTES="1000"))
    r = c.post("/api/auth/login", content=b"x" * 1001, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert r.json()["code"] == "request_too_large" and r.json()["max_bytes"] == 1000
    assert "x-content-type-options" in r.headers  # the security headers are on the refusal too


def test_a_streamed_oversized_body_is_refused_without_a_content_length(monkeypatch):
    c = remote_client(_app(monkeypatch, CC_DASHBOARD_MAX_BODY_BYTES="1000"))

    def chunks():
        for _ in range(8):
            yield b"y" * 300

    r = c.post("/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"})
    assert "content-length" not in r.request.headers
    assert r.status_code == 413 and r.json()["code"] == "request_too_large"


def test_a_malformed_content_length_is_refused(monkeypatch):
    c = remote_client(_app(monkeypatch, CC_DASHBOARD_MAX_BODY_BYTES="1000"))
    r = c.post("/api/auth/login", content=b"{}", headers={"Content-Length": "abc"})
    assert r.status_code in (400, 413)  # never parsed as "no limit"


def test_a_body_at_the_limit_reaches_the_handler(monkeypatch):
    app = _app(monkeypatch, CC_DASHBOARD_MAX_BODY_BYTES="1000")
    c = remote_client(app)
    body = b'{"username": "nobody", "password": "' + b"p" * (1000 - 38) + b'"}'
    assert len(body) == 1000
    assert c.post("/api/auth/login", content=body, headers={"Content-Type": "application/json"}).status_code == 401
    a = make_user(app, "admin")
    assert c.get("/api/auth/users", headers=auth(a.token)).status_code == 200  # bodiless requests are untouched


def test_an_authenticated_route_is_limited_too(monkeypatch):
    app = _app(monkeypatch, CC_DASHBOARD_MAX_BODY_BYTES="1000")
    a = make_user(app, "admin")
    r = remote_client(app).post("/api/auth/users", content=b"z" * 5000, headers=auth(a.token))
    assert r.status_code == 413 and r.json()["code"] == "request_too_large"


def test_public_routes_count_against_the_rate_limiter(monkeypatch):
    c = remote_client(_app(monkeypatch, CC_DASHBOARD_RATE_LIMIT_PER_MIN="3"))
    codes = [c.post("/api/auth/login", json={"username": "nobody", "password": "wrong-password-1"}).status_code
             for _ in range(5)]
    assert codes == [401, 401, 401, 429, 429]
    r = c.get("/")
    assert r.status_code == 429 and r.headers.get("retry-after")
    assert c.get("/api/live").status_code == 200  # the probes are never counted or refused


def test_public_and_signed_in_requests_share_one_budget_per_address(monkeypatch):
    app = _app(monkeypatch, CC_DASHBOARD_RATE_LIMIT_PER_MIN="3")
    a = make_user(app, "admin")
    c = remote_client(app)
    assert [c.post("/api/auth/logout").status_code for _ in range(2)] == [200, 200]
    assert c.get("/api/auth/users", headers=auth(a.token)).status_code == 200
    assert c.get("/api/auth/users", headers=auth(a.token)).status_code == 429


def test_the_rate_table_is_bounded(monkeypatch):
    ac = access.AccessControl(lambda *a: None, routes_app=None, users=None, bind_host="127.0.0.1", rate_limit_per_min=5)
    from types import SimpleNamespace
    for i in range(access.RATE_TABLE_CAP + 50):
        req = SimpleNamespace(client=SimpleNamespace(host=f"10.{i >> 16 & 255}.{i >> 8 & 255}.{i & 255}"), headers={})
        ac._rate_limited(req)
    assert len(ac._rates) <= access.RATE_TABLE_CAP


def test_a_full_rate_table_drops_finished_windows_first_and_keeps_the_address_just_seen(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(access, "RATE_TABLE_CAP", 4)
    clock = [1000.0]
    monkeypatch.setattr(access.time, "time", lambda: clock[0])
    ac = access.AccessControl(lambda *a: None, routes_app=None, users=None, bind_host="127.0.0.1", rate_limit_per_min=5)

    def hit(ip):
        ac._rate_limited(SimpleNamespace(client=SimpleNamespace(host=ip), headers={}))

    hit("a")                      # window ends at 1060
    clock[0] = 1030.0
    for ip in ("b", "c", "d"):    # windows end at 1090
        hit(ip)
    clock[0] = 1061.0
    hit("a")                      # a's window finished and a new one starts: it is the address just seen
    hit("e")                      # over the cap: no window has finished, so the least recently seen goes (b)
    assert set(ac._rates) == {"a", "c", "d", "e"} and ac._rates["a"]["count"] == 1
    clock[0] = 1091.0             # b-d would be finished; a and e (opened at 1061) are not
    hit("f")                      # over the cap again: the finished windows go, the open ones stay
    assert set(ac._rates) == {"a", "e", "f"}
