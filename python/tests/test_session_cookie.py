"""The browser session cookie: HttpOnly, accepted on every API call, but a change made by cookie also needs the CSRF header (and a
same-origin Origin when the browser sends one). A bearer header needs neither, and wins when both are present."""
from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import API_COOKIE_NAME  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_profile_api import DB  # noqa: E402
from test_password_reset import FakeDB  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: DB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def _client_with_cookie(app, user):
    c = remote_client(app)
    c.cookies.set(API_COOKIE_NAME, user.token, path="/api")
    return c


def test_a_sign_in_sets_an_httponly_strict_cookie_for_the_api(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    r = c.post("/api/auth/login", json={"username": op.name, "password": op.password})
    assert r.status_code == 200, r.text
    cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith(API_COOKIE_NAME + "="))
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict") and "Path=/api" in cookie
    paths = {h.split("Path=")[1].split(";")[0] for h in r.headers.get_list("set-cookie") if h.startswith(API_COOKIE_NAME + "=")}
    assert paths == {"/api", "/v1"}  # the /v1/debug routes are dashboard routes too


def test_a_read_by_cookie_alone_is_authenticated(app):
    op = make_user(app, "operator")
    c = _client_with_cookie(app, op)
    r = c.get("/api/auth/me")
    assert r.status_code == 200 and r.json()["username"] == op.name


def test_a_change_by_cookie_needs_the_csrf_header(app):
    op = make_user(app, "operator")
    c = _client_with_cookie(app, op)
    body = {"preferences": {"theme": "dark"}}
    assert c.patch("/api/profile", json=body).status_code == 401  # no header: not authenticated as a cookie change
    assert c.patch("/api/profile", json=body, headers={"X-CC-CSRF": "1"}).status_code == 200
    assert c.patch("/api/profile", json=body, headers={"X-CC-CSRF": "0"}).status_code == 401


def test_a_foreign_origin_is_refused_even_with_the_header(app):
    op = make_user(app, "operator")
    c = _client_with_cookie(app, op)
    r = c.patch("/api/profile", json={"preferences": {"theme": "dark"}},
                headers={"X-CC-CSRF": "1", "Origin": "https://evil.example"})
    assert r.status_code == 401
    ok = c.patch("/api/profile", json={"preferences": {"theme": "dark"}},
                 headers={"X-CC-CSRF": "1", "Origin": "http://dash.example:8741"})
    assert ok.status_code == 200


def test_a_bearer_header_needs_no_csrf_header_and_wins_over_the_cookie(app):
    op, other = make_user(app, "operator"), make_user(app, "operator")
    c = _client_with_cookie(app, other)
    r = c.patch("/api/profile", json={"preferences": {"theme": "dark"}}, headers=auth(op.token))
    assert r.status_code == 200 and r.json()["username"] == op.name


def test_signing_out_clears_the_cookie(app):
    op = make_user(app, "operator")
    c = _client_with_cookie(app, op)
    r = c.post("/api/auth/logout")
    cleared = [h for h in r.headers.get_list("set-cookie") if h.startswith(API_COOKIE_NAME + "=")]
    assert cleared and "Max-Age=0" in cleared[0]
