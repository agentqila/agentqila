"""Admin password reset (access plan, phase A follow-up): POST /api/auth/users/{username}/password-reset, and
`org_role_managed` / `org_role` in the user lists."""
from __future__ import annotations

import contextlib
import logging

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import access_view  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

SSO = {"ssoed"}  # accounts SSO made
MAPPED = {"ssoed": [("grp_ops", "operator")], "plain": [("grp_ops", "operator")]}  # user -> group role mappings


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _Conn:
    def execute(self, sql, params=()):
        q = " ".join(sql.split())
        if q.startswith("SELECT principal_id FROM cc_sso_accounts"):
            return _Cur([(params[0],)] if params[0] in SSO else [])
        if q.startswith("SELECT username FROM cc_sso_accounts"):
            return _Cur([(u,) for u in params[0] if u in SSO])
        if "FROM cc_group_members gm" in q:
            return _Cur([(u, g, r) for u in params[0] for g, r in MAPPED.get(u, [])])
        raise AssertionError("unexpected statement: " + q[:100])

    def rollback(self):
        pass


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield _Conn()


class FakeDB:
    read_only = False
    _pool = _Pool()
    audit: list = []
    fail_audit = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):
        return _Conn()

    def mirror_users(self, *a, **k):
        return None

    def log_audit(self, **kw):
        if FakeDB.fail_audit:
            raise RuntimeError("down")
        FakeDB.audit.append(kw)

    def guard_settings(self):
        from context_compiler.guard_store import settings_rows
        return settings_rows([])


def _ensure(app, name, pw):
    if app.state.users.get_user(name) is None:
        app.state.users.create_user(name, pw, "viewer")


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def test_reset_gives_one_time_password_once(app, caplog):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    caplog.set_level(logging.DEBUG)
    r = c.post(f"/api/auth/users/{op.name}/password-reset", headers=auth(admin.token))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    pw = r.json()["password"]
    assert set(r.json()) == {"password"} and len(pw) >= 20
    assert app.state.users.authenticate(op.name, pw) is not None  # works
    assert app.state.users.authenticate(op.name, op.password) is None  # the old one does not
    rows = [a for a in FakeDB.audit if a["action"] == "user_password_reset"]
    assert len(rows) == 1 and rows[0]["resource_id"] == op.name and rows[0]["actor"] == admin.name
    assert pw not in repr(FakeDB.audit) and pw not in caplog.text
    pw2 = c.post(f"/api/auth/users/{op.name}/password-reset", headers=auth(admin.token)).json()["password"]
    assert pw2 != pw


def test_reset_refuses_non_admin_unknown_and_sso(app):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    make_user(app, "viewer")
    assert c.post(f"/api/auth/users/{op.name}/password-reset", headers=auth(op.token)).status_code == 403
    assert c.post("/api/auth/users/nobody/password-reset", headers=auth(admin.token)).status_code == 404
    _ensure(app, "ssoed", "a-long-local-password-1")
    r = c.post("/api/auth/users/ssoed/password-reset", headers=auth(admin.token))
    assert r.status_code == 422 and "identity provider" in r.json()["error"]
    assert app.state.users.authenticate("ssoed", "a-long-local-password-1") is not None  # untouched


def test_reset_fails_closed_when_audit_fails(app):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    FakeDB.fail_audit = True
    r = c.post(f"/api/auth/users/{op.name}/password-reset", headers=auth(admin.token))
    assert r.status_code == 503 and "password" not in r.json()
    assert app.state.users.authenticate(op.name, op.password) is not None  # nothing changed


def test_users_list_marks_managed_roles(app):
    c = remote_client(app)
    admin = make_user(app, "admin")
    _ensure(app, "ssoed", "a-long-local-password-1")
    _ensure(app, "plain", "a-long-local-password-2")
    rows = {r["username"]: r for r in c.get("/api/auth/users", headers=auth(admin.token)).json()}
    assert rows["ssoed"]["org_role_managed"] is True  # SSO-made and a group maps a role
    assert rows["plain"]["org_role_managed"] is False  # hand-made: its own role, whatever the mappings say
    assert rows[admin.name]["org_role_managed"] is False


def test_org_roles_bulk_matches_the_view_decision():
    out = access_view.org_roles(_Conn(), ["ssoed", "plain", "ghost"], {"ssoed": {"role": "viewer"}, "plain": {"role": "viewer"}})
    assert out["ssoed"] == {"role": "operator", "managed": True}
    assert out["plain"] == {"role": "viewer", "managed": False}
    assert out["ghost"] == {"role": "", "managed": False}  # no account, no mapping
    MAPPED["ghost"] = [("grp_ops", "operator")]
    try:  # no account and a mapped group: managed, like the access view
        assert access_view.org_roles(_Conn(), ["ghost"], {})["ghost"] == {"role": "operator", "managed": True}
    finally:
        del MAPPED["ghost"]


def test_principals_rows_carry_org_role(app):
    from context_compiler import workspace_api, workspace_store
    c = remote_client(app)
    admin = make_user(app, "admin")
    _ensure(app, "plain", "a-long-local-password-2")
    orig = workspace_store.list_principals
    workspace_store.list_principals = lambda conn, kind=None, q=None: [
        {"id": "plain", "kind": "user", "name": "Plain", "status": "active", "created_at": "x"},
        {"id": "grp_1", "kind": "group", "name": "G", "status": "active", "created_at": "x", "members": 1}]
    try:
        r = c.get("/api/account/principals", headers=auth(admin.token))
    finally:
        workspace_store.list_principals = orig
    if r.status_code == 404:
        pytest.skip("account routes are not served in this mode")
    rows = {p["id"]: p for p in r.json()["principals"]}
    assert rows["plain"]["org_role"] == {"role": "viewer", "managed": False}
    assert "org_role" not in rows["grp_1"]
