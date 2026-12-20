"""Session revocation: a per-user `token_version` in the users file, carried in sign-in tokens as `ver`. A password
reset, a deactivation and a role change bump it; a token below the stored version is refused (401)."""
from __future__ import annotations

import contextlib

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import auth as auth_mod  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.security import InsecureStartup  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_password_reset import FakeDB  # noqa: E402

class NoMirrorDB(FakeDB):
    """The workspace mirror is not under test here: without `mirror_users` the routes change the user store only."""

    def __getattribute__(self, name):
        if name == "mirror_users":
            raise AttributeError(name)
        return super().__getattribute__(name)


PROBE = "/api/auth/users"  # admin-only; a viewer/operator gets 403, an unauthenticated caller 401


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: NoMirrorDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def _status(c, token):
    return c.get(PROBE, headers=auth(token)).status_code


def _login(c, name, pw):
    r = c.post("/api/auth/login", json={"username": name, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_unversioned_token_works_until_first_bump(app):
    c = remote_client(app)
    admin = make_user(app, "admin")  # make_user tokens carry no `ver`
    other = make_user(app, "admin")
    assert "ver" not in auth_mod.verify_token(admin.token)
    assert _status(c, admin.token) == 200
    app.state.users.set_password(admin.name, "another-long-password-9")
    assert _status(c, admin.token) == 401
    assert _status(c, other.token) == 200  # others untouched


def test_reset_rejects_old_token_and_new_login_works(app):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    before = _login(c, op.name, op.password)
    assert _status(c, before) == 403  # authenticated
    pw = c.post(f"/api/auth/users/{op.name}/password-reset", headers=auth(admin.token)).json()["password"]
    assert _status(c, before) == 401
    after = _login(c, op.name, pw)
    assert auth_mod.verify_token(after)["ver"] == 1
    assert _status(c, after) == 403


def test_deactivate_rejects_and_reactivation_keeps_old_token_dead(app):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    tok = _login(c, op.name, op.password)
    assert c.patch(f"/api/auth/users/{op.name}", json={"active": False}, headers=auth(admin.token)).status_code == 200
    assert _status(c, tok) == 401
    assert c.patch(f"/api/auth/users/{op.name}", json={"active": True}, headers=auth(admin.token)).status_code == 200
    assert _status(c, tok) == 401  # re-enabling does not revive it
    assert auth_mod.verify_token(_login(c, op.name, op.password))["ver"] == 1


def test_role_change_rejects_old_token_and_new_token_has_new_role(app):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    old = _login(c, op.name, op.password)
    assert c.patch(f"/api/auth/users/{op.name}", json={"role": "viewer"}, headers=auth(admin.token)).status_code == 200
    assert _status(c, old) == 401
    new = _login(c, op.name, op.password)
    claims = auth_mod.verify_token(new)
    assert claims["role"] == "viewer" and claims["ver"] == 1
    assert _status(c, new) == 403


def test_same_role_does_not_bump(app):
    users = app.state.users
    op = make_user(app, "operator")
    users.update_role(op.name, "operator")
    users.set_active(op.name, True)
    assert users.get_user(op.name).token_version == 0


def test_scim_style_deactivation_bumps(app):
    users = app.state.users
    op = make_user(app, "operator")
    make_user(app, "admin")
    users.set_active(op.name, False)  # what scim_api._sync_dashboard_user calls
    assert users.get_user(op.name).token_version == 1
    assert not auth_mod.session_current(auth_mod.verify_token(op.token), users.get_user(op.name))


def test_bump_is_seen_by_another_store_on_the_same_file(app):
    """No per-request query and no stale cache: the store re-reads the file when its stamp changes, so a second
    process (or store) sees a bump at once."""
    users = app.state.users
    op = make_user(app, "operator")
    other = auth_mod.UserStore(users._path)
    assert other.get_user(op.name).token_version == 0
    users.set_password(op.name, "another-long-password-9")
    assert other.get_user(op.name).token_version == 1


def test_version_is_persisted_and_counts_up(app):
    users = app.state.users
    op = make_user(app, "operator")
    users.set_password(op.name, "another-long-password-9")
    users.set_password(op.name, "yet-another-long-password-9")
    assert auth_mod.UserStore(users._path).get_user(op.name).token_version == 2


@pytest.mark.parametrize("ver", ["1", 1.5, True, None, [1]])
def test_malformed_version_claim_fails_closed(ver):
    user = auth_mod.User(username="u", password_hash="x", token_version=0)
    assert not auth_mod.session_current({"sub": "u", "ver": ver}, user)


def test_version_comparison():
    user = auth_mod.User(username="u", password_hash="x", token_version=1)
    assert auth_mod.session_current({"sub": "u", "ver": 1}, user)
    assert auth_mod.session_current({"sub": "u", "ver": 2}, user)
    assert not auth_mod.session_current({"sub": "u"}, user)
    assert not auth_mod.session_current({"sub": "u", "ver": 0}, user)


def test_reset_and_patch_fail_closed_when_the_store_is_unreachable(app, monkeypatch):
    c = remote_client(app)
    admin, op = make_user(app, "admin"), make_user(app, "operator")
    tok = _login(c, op.name, op.password)

    @contextlib.contextmanager
    def locked(path):
        raise InsecureStartup("the dashboard users file is locked")
        yield

    with monkeypatch.context() as m:
        m.setattr(auth_mod, "_users_file_lock", locked)
        r = c.post(f"/api/auth/users/{op.name}/password-reset", headers=auth(admin.token))
        assert r.status_code == 503 and "password" not in r.json()
        r = c.patch(f"/api/auth/users/{op.name}", json={"role": "viewer"}, headers=auth(admin.token))
        assert r.status_code == 503
    user = app.state.users.get_user(op.name)
    assert user.token_version == 0 and user.role == "operator"
    assert _status(c, tok) == 403  # still signed in
