"""Sign-out revokes the sign-in token on the server (audit finding M2): a revocation record (the token's digest and
its expiry) in the users file, which every dashboard process sharing that file reads."""
from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import auth as auth_mod  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import COOKIE_NAME  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

PROBE = "/api/auth/me"


class AuditDB:
    read_only = False

    def __init__(self):
        self.rows = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        self.rows.append(kw)


@pytest.fixture
def setup(monkeypatch):
    db = AuditDB()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app(""), db


def _login(c, u):
    r = c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_logout_revokes_the_token_and_only_that_session(setup):
    app, db = setup
    u = make_user(app, "viewer")
    c = remote_client(app)
    first, second = _login(c, u), _login(c, u)
    assert first != second  # two sign-ins are two sessions, even in the same second
    c.cookies.clear()
    assert c.get(PROBE, headers=auth(first)).status_code == 200
    r = c.post("/api/auth/logout", headers=auth(first))
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert c.get(PROBE, headers=auth(first)).status_code == 401
    assert c.get(PROBE, headers=auth(second)).status_code == 200
    assert [(x["actor"], x["action"]) for x in db.rows if x["action"] == "logout"] == [(u.name, "logout")]


def test_the_revoked_token_is_refused_on_the_cookie_routes_too(setup):
    app, _ = setup
    u = make_user(app, "viewer")
    c = remote_client(app)
    token = _login(c, u)
    c.cookies.clear()
    assert c.post("/api/auth/logout", headers=auth(token)).status_code == 200
    r = c.get("/api/events", cookies={COOKIE_NAME: token})
    assert r.status_code == 401


def test_logout_with_only_the_session_cookie_revokes_the_token(setup):
    """The page drops its token before it calls sign-out, so the request carries only the HttpOnly cookie scoped to
    the sign-out path."""
    app, _ = setup
    u = make_user(app, "viewer")
    c = remote_client(app)
    r = c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    token = r.json()["token"]
    paths = {h.split("Path=")[1].split(";")[0] for h in r.headers.get_list("set-cookie")}
    assert "/api/auth/logout" in paths
    out = c.post("/api/auth/logout")  # the client sends the cookie the sign-in set for this path
    assert out.status_code == 200
    assert all("Max-Age=0" in h for h in out.headers.get_list("set-cookie"))
    c.cookies.clear()
    assert c.get(PROBE, headers=auth(token)).status_code == 401


def test_logout_without_a_valid_token_records_nothing(setup):
    app, db = setup
    u = make_user(app, "viewer")
    c = remote_client(app)
    before = app.state.users.revoked_count()  # the throwaway users file is shared by the test session
    assert c.post("/api/auth/logout").status_code == 200
    assert c.post("/api/auth/logout", headers=auth("not.a-token")).status_code == 200
    forged = u.token.rsplit(".", 1)[0] + "." + "0" * 64
    assert c.post("/api/auth/logout", headers=auth(forged)).status_code == 200
    assert app.state.users.revoked_count() == before
    assert not [x for x in db.rows if x["action"] == "logout"]
    assert c.get(PROBE, headers=auth(u.token)).status_code == 200


def test_the_api_key_is_not_a_session_and_survives_logout(monkeypatch):
    monkeypatch.setenv("CC_DASHBOARD_API_KEY", "k" * 40)
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    app = server.create_app("")
    c = remote_client(app)
    before = app.state.users.revoked_count()
    assert c.post("/api/auth/logout", headers=auth("k" * 40)).status_code == 200
    assert c.get(PROBE, headers=auth("k" * 40)).status_code == 200
    assert app.state.users.revoked_count() == before


def test_a_second_process_sharing_the_users_file_sees_the_revocation(tmp_path):
    path = tmp_path / "users.json"
    a, b = auth_mod.UserStore(path), auth_mod.UserStore(path)
    a.create_user("alice", "a-long-enough-password-1", "viewer")
    token = auth_mod.create_token("alice", "viewer")
    assert not b.session_revoked(token)
    assert a.revoke_session(token) is True
    assert b.session_revoked(token) and a.session_revoked(token)
    assert token not in path.read_text(encoding="utf-8")  # a digest is stored, never the token
    assert b.get_user("alice") is not None  # the users are untouched


def test_records_expire_with_their_token_so_the_store_stays_bounded(tmp_path, monkeypatch):
    path = tmp_path / "users.json"
    s = auth_mod.UserStore(path)
    s.create_user("alice", "a-long-enough-password-1", "viewer")
    short = auth_mod.create_token("alice", "viewer", ttl_s=60)
    assert s.revoke_session(short)
    assert s.revoked_count() == 1
    real = time.time
    monkeypatch.setattr(auth_mod.time, "time", lambda: real() + 120)
    assert s.revoke_session("garbage") is False  # not a valid token: nothing is added
    long = auth_mod.create_token("alice", "viewer")
    assert s.revoke_session(long)
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert len(doc["revoked_sessions"]) == 1  # the expired record was dropped by the next write
    assert s.revoked_count() == 1


def test_a_full_revocation_list_ends_all_of_the_accounts_sessions_instead(tmp_path, monkeypatch):
    monkeypatch.setattr(auth_mod, "REVOKED_SESSIONS_CAP", 2)
    s = auth_mod.UserStore(tmp_path / "users.json")
    s.create_user("alice", "a-long-enough-password-1", "viewer")
    tokens = [auth_mod.create_token("alice", "viewer") for _ in range(3)]
    assert s.revoke_session(tokens[0]) and s.revoke_session(tokens[1])
    assert s.revoke_session(tokens[2])  # the list is full: the account's session version moves up instead
    assert s.revoked_count() == 2 and s.get_user("alice").token_version == 1
    assert not auth_mod.session_current(auth_mod.verify_token(tokens[2]), s.get_user("alice"))


def test_an_in_memory_store_revokes_too():
    s = auth_mod.UserStore(None)
    s.create_user("alice", "a-long-enough-password-1", "viewer")
    token = auth_mod.create_token("alice", "viewer")
    assert s.revoke_session(token) and s.session_revoked(token)


def test_an_invalid_revocation_list_is_an_invalid_users_file(tmp_path):
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"version": 1, "users": [], "revoked_sessions": ["x"]}), encoding="utf-8")
    with pytest.raises(auth_mod.InsecureStartup):
        auth_mod.UserStore(path)
