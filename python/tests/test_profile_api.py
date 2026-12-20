"""Profile page API (profile_api.py): own identity and preferences, password change, ending other sign-ins, and the
admin's read-only view of another account."""
from __future__ import annotations

import logging

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_password_reset import FakeDB, _ensure  # noqa: E402  (the fake database that records audit rows)

NEW = "a-brand-new-passphrase-42"


class DB(FakeDB):
    def local_workspaces_upgrade(self, users):  # the hierarchy upgrade step a restart runs; nothing to do here
        return None


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: DB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def test_get_profile_shape_and_no_secrets(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    r = c.get("/api/profile", headers=auth(op.token))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    d = r.json()
    assert d["username"] == op.name and d["role"] == "operator" and d["is_admin"] is False
    assert d["preferences"] == {"theme": "system", "ui_mode": "default", "landing_page": "overview",
                                "time_zone": "browser", "date_format": "browser"}
    assert {o["value"] for o in d["options"]["theme"]["options"]} == {"system", "light", "dark"}
    assert d["sessions"]["listed"] is False and d["sessions"]["can_end_others"] is True
    assert d["password"]["can_change"] is True and len(d["password"]["rules"]) >= 5
    assert op.password not in r.text and "scrypt$" not in r.text and "password_hash" not in r.text


def test_unauthenticated_is_refused(app):
    c = remote_client(app)
    assert c.get("/api/profile").status_code == 401
    assert c.patch("/api/profile", json={"display_name": "x"}).status_code == 401


def test_patch_display_name_email_and_preferences_persist(app):
    c = remote_client(app)
    v = make_user(app, "viewer")
    r = c.patch("/api/profile", headers=auth(v.token), json={
        "display_name": "  Ada Lovelace ", "email": "ada@example.org",
        "preferences": {"theme": "light", "landing_page": "runs"}})
    assert r.status_code == 200, r.text
    d = c.get("/api/profile", headers=auth(v.token)).json()
    assert d["display_name"] == "Ada Lovelace" and d["email"] == "ada@example.org"
    assert d["preferences"]["theme"] == "light" and d["preferences"]["landing_page"] == "runs"
    assert app.state.users.get_user(v.name).prefs["theme"] == "light"
    rows = [a for a in FakeDB.audit if a["action"] == "profile_update"]
    assert len(rows) == 1 and rows[0]["actor"] == v.name and "ada@example.org" not in rows[0]["detail"]
    assert app.state.users.get_user(v.name).role == "viewer"
    c.patch("/api/profile", headers=auth(v.token), json={"email": ""})
    assert c.get("/api/profile", headers=auth(v.token)).json()["email"] == ""


def test_patch_rejects_values_outside_rust_lists_and_unknown_fields(app):
    c = remote_client(app)
    v = make_user(app, "viewer")
    r = c.patch("/api/profile", headers=auth(v.token), json={"preferences": {"theme": "neon", "time_zone": "Mars/Base"}})
    assert r.status_code == 422 and set(r.json()["fields"]) == {"theme", "time_zone"}
    assert c.patch("/api/profile", headers=auth(v.token), json={"email": "not-an-address"}).status_code == 422
    assert c.patch("/api/profile", headers=auth(v.token), json={"role": "admin"}).status_code == 400
    assert c.patch("/api/profile", headers=auth(v.token), json={"username": "admin"}).status_code == 400
    assert app.state.users.get_user(v.name).role == "viewer"


def test_a_person_edits_only_their_own_profile(app):
    c = remote_client(app)
    a, b = make_user(app, "viewer"), make_user(app, "viewer")
    c.patch("/api/profile", headers=auth(a.token), json={"display_name": "Aye"})
    assert app.state.users.get_user(a.name).display_name == "Aye"
    assert app.state.users.get_user(b.name).display_name == ""
    assert c.get("/api/profile", headers=auth(b.token)).json()["display_name"] == ""
    # the admin view is refused to non-admins whatever the name: no existence leak
    assert c.get(f"/api/admin/users/{a.name}/profile", headers=auth(b.token)).status_code == 403
    assert c.get("/api/admin/users/nobody/profile", headers=auth(b.token)).status_code == 403


def test_admin_reads_another_account_read_only(app):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    r = c.get(f"/api/admin/users/{op.name}/profile", headers=auth(admin.token))
    assert r.status_code == 200 and r.json()["username"] == op.name and r.json()["read_only"] is True
    assert op.password not in r.text and "scrypt$" not in r.text
    assert c.get("/api/admin/users/nobody/profile", headers=auth(admin.token)).status_code == 404
    assert c.put(f"/api/admin/users/{op.name}/profile", headers=auth(admin.token), json={}).status_code in (404, 405)


def test_password_change_happy_path_audited_and_ends_other_sessions(app, caplog):
    c = remote_client(app)
    op = make_user(app, "operator")
    caplog.set_level(logging.DEBUG)
    r = c.post("/api/profile/password", headers=auth(op.token), json={"current_password": op.password, "new_password": NEW})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["other_sessions_ended"] is True and body["token"]
    assert NEW not in r.text and op.password not in r.text
    assert app.state.users.authenticate(op.name, NEW) is not None
    assert app.state.users.authenticate(op.name, op.password) is None
    assert c.get("/api/auth/me", headers=auth(op.token)).status_code == 401  # the old session ended
    assert c.get("/api/auth/me", headers=auth(body["token"])).status_code == 200  # this browser carries on
    rows = [a for a in FakeDB.audit if a["action"] == "password_change"]
    assert len(rows) == 1 and rows[0]["actor"] == op.name
    assert NEW not in repr(FakeDB.audit) and NEW not in caplog.text and op.password not in caplog.text


def test_password_change_refuses_wrong_current_and_weak_new(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    r = c.post("/api/profile/password", headers=auth(op.token), json={"current_password": "nope-nope-nope", "new_password": NEW})
    assert r.status_code == 403 and r.json()["error"] == "current_password_wrong"
    assert any(a["action"] == "password_change_failed" for a in FakeDB.audit)
    weak = c.post("/api/profile/password", headers=auth(op.token), json={"current_password": op.password, "new_password": "short1"})
    assert weak.status_code == 422 and "too_short" in weak.json()["broken"]
    same = c.post("/api/profile/password", headers=auth(op.token), json={"current_password": op.password, "new_password": op.password})
    assert same.status_code == 422 and "same_as_current" in same.json()["broken"]
    assert app.state.users.authenticate(op.name, op.password) is not None


def test_password_attempts_are_rate_limited_like_login(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    codes = [c.post("/api/profile/password", headers=auth(op.token),
                    json={"current_password": "wrong-wrong-wrong", "new_password": NEW}).status_code for _ in range(12)]
    assert codes[0] == 403 and 429 in codes
    r = c.post("/api/profile/password", headers=auth(op.token), json={"current_password": op.password, "new_password": NEW})
    assert r.status_code == 429 and r.headers["retry-after"] == "60"


def test_password_change_fails_closed_when_audit_fails(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    FakeDB.fail_audit = True
    r = c.post("/api/profile/password", headers=auth(op.token), json={"current_password": op.password, "new_password": NEW})
    assert r.status_code == 503
    assert app.state.users.authenticate(op.name, op.password) is not None


def test_password_change_refused_for_sso_made_account(app):
    c = remote_client(app)
    _ensure(app, "ssoed", "a-long-local-password-1")
    tok = create_token("ssoed", "viewer")
    d = c.get("/api/profile", headers=auth(tok)).json()
    assert d["sso"] is True and d["password"]["can_change"] is False and "identity provider" in d["password"]["reason"]
    r = c.post("/api/profile/password", headers=auth(tok),
               json={"current_password": "a-long-local-password-1", "new_password": NEW})
    assert r.status_code == 422


def test_end_other_sessions_keeps_this_browser(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    r = c.post("/api/profile/sessions/end-others", headers=auth(op.token))
    assert r.status_code == 200 and r.json()["token"]
    assert c.get("/api/auth/me", headers=auth(op.token)).status_code == 401
    assert c.get("/api/auth/me", headers=auth(r.json()["token"])).status_code == 200
    assert any(a["action"] == "sessions_end_others" for a in FakeDB.audit)
