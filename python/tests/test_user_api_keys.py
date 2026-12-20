"""Personal API keys: minted on the Profile API, shown once, stored as a hash, accepted as a bearer with the account's own
role (read at the request), ended by revocation, expiry, deactivation or a role change; a key cannot mint another."""
from __future__ import annotations

import json
import time

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import API_KEY_LIMIT, API_KEY_PREFIX  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_profile_api import DB  # noqa: E402
from test_password_reset import FakeDB  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: DB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def _mint(c, user, name="ci", days=30):
    r = c.post("/api/profile/api-keys", json={"name": name, "expires_days": days}, headers=auth(user.token))
    assert r.status_code == 201, r.text
    return r.json()


def test_a_key_is_shown_once_and_only_its_hash_is_stored(app, tmp_path):
    c = remote_client(app)
    op = make_user(app, "operator")
    made = _mint(c, op)
    key = made["key"]
    assert key.startswith(API_KEY_PREFIX) and made["record"]["name"] == "ci" and "hash" not in made["record"]
    listed = c.get("/api/profile/api-keys", headers=auth(op.token)).json()["keys"]
    assert [k["id"] for k in listed] == [made["record"]["id"]] and key not in json.dumps(listed) and "hash" not in listed[0]
    stored = open(app.state.users._path, encoding="utf-8").read()
    assert key.split("_", 2)[2] not in stored  # the secret itself never reaches the file
    assert FakeDB.audit and any("api_key_create" in json.dumps(a, default=str) for a in FakeDB.audit)


def test_the_key_signs_requests_with_the_accounts_role(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    key = _mint(c, op)["key"]
    r = c.get("/api/auth/me", headers={"Authorization": "Bearer " + key})
    assert r.status_code == 200 and r.json()["username"] == op.name and r.json()["role"] == "operator"
    assert c.get("/api/auth/users", headers={"Authorization": "Bearer " + key}).status_code == 403  # an operator, not an admin
    assert c.get("/api/auth/me", headers={"Authorization": "Bearer " + key + "x"}).status_code == 401  # a wrong secret


def test_revoking_ends_the_key_at_once(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    made = _mint(c, op)
    h = {"Authorization": "Bearer " + made["key"]}
    assert c.get("/api/auth/me", headers=h).status_code == 200
    assert c.delete(f"/api/profile/api-keys/{made['record']['id']}", headers=auth(op.token)).status_code == 200
    assert c.get("/api/auth/me", headers=h).status_code == 401
    assert c.delete(f"/api/profile/api-keys/{made['record']['id']}", headers=auth(op.token)).status_code == 404


def test_expiry_deactivation_and_a_role_change_take_effect_on_the_next_request(app):
    c = remote_client(app)
    users = app.state.users
    op = make_user(app, "operator")
    key = _mint(c, op)["key"]
    h = {"Authorization": "Bearer " + key}
    # a role change ends the sessions (token version bump) and so the keys made before it: mint again under the new role
    assert users.update_role(op.name, "viewer")
    assert c.get("/api/auth/me", headers=h).status_code == 401
    from context_compiler.dashboard.auth import create_token
    fresh = create_token(op.name, "viewer", version=users.get_user(op.name).token_version)
    key = c.post("/api/profile/api-keys", json={"name": "ci", "expires_days": 30}, headers=auth(fresh)).json()["key"]
    h = {"Authorization": "Bearer " + key}
    assert c.get("/api/auth/me", headers=h).json()["role"] == "viewer"
    # expiry
    user = users.get_user(op.name)
    user.api_keys[-1]["expires_at"] = time.time() - 1
    assert c.get("/api/auth/me", headers=h).status_code == 401
    user.api_keys[-1]["expires_at"] = 0.0
    assert c.get("/api/auth/me", headers=h).status_code == 200
    # an account switched off
    users.set_active(op.name, False)
    assert c.get("/api/auth/me", headers=h).status_code == 401


def test_a_key_cannot_mint_another_and_the_count_is_capped(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    key = _mint(c, op)["key"]
    r = c.post("/api/profile/api-keys", json={"name": "more"}, headers={"Authorization": "Bearer " + key})
    assert r.status_code == 403 and r.json()["error"] == "sign_in_required"
    for i in range(API_KEY_LIMIT - 1):
        _mint(c, op, name=f"k{i}")
    over = c.post("/api/profile/api-keys", json={"name": "one too many"}, headers=auth(op.token))
    assert over.status_code == 409 and over.json()["error"] == "key_limit"


def test_bad_requests_and_other_accounts_keys(app):
    c = remote_client(app)
    a, b = make_user(app, "operator"), make_user(app, "operator")
    assert c.post("/api/profile/api-keys", json={"name": ""}, headers=auth(a.token)).status_code == 400
    assert c.post("/api/profile/api-keys", json={"name": "x", "expires_days": 9999}, headers=auth(a.token)).status_code == 400
    made = _mint(c, a)
    assert c.get("/api/profile/api-keys", headers=auth(b.token)).json()["keys"] == []
    assert c.delete(f"/api/profile/api-keys/{made['record']['id']}", headers=auth(b.token)).status_code == 404
    assert c.get("/api/profile/api-keys").status_code == 401  # anonymous


def test_a_key_cannot_swap_itself_for_a_session(app):
    """A leaked key must not sign the owner out and take a session token (which could mint keys that outlive it)."""
    c = remote_client(app)
    op = make_user(app, "operator")
    h = {"Authorization": "Bearer " + _mint(c, op)["key"]}
    for path, body in (("/api/profile/sessions/end-others", {}),
                       ("/api/profile/password", {"current_password": "x", "new_password": "y"})):
        r = c.post(path, json=body, headers=h)
        assert r.status_code == 403 and r.json()["error"] == "sign_in_required", (path, r.text)
        assert "token" not in r.text
    assert c.get("/api/auth/me", headers=h).status_code == 200  # the key itself is untouched


def test_ending_other_sessions_ends_the_keys_made_before(app):
    c = remote_client(app)
    op = make_user(app, "operator")
    old = {"Authorization": "Bearer " + _mint(c, op)["key"]}
    assert c.get("/api/auth/me", headers=old).status_code == 200
    r = c.post("/api/profile/sessions/end-others", json={}, headers=auth(op.token))
    assert r.status_code == 200, r.text
    assert c.get("/api/auth/me", headers=old).status_code == 401
    new = {"Authorization": "Bearer " + c.post("/api/profile/api-keys", json={"name": "n", "expires_days": 1},
                                               headers=auth(r.json()["token"])).json()["key"]}
    assert c.get("/api/auth/me", headers=new).status_code == 200  # a key made after the bump works


def test_the_proxy_never_forwards_the_dashboard_session_cookie():
    import importlib.util, pathlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "proxy"))
    spec = importlib.util.spec_from_file_location("cc_proxy_cookie", pathlib.Path(__file__).resolve().parents[2] / "proxy" / "cc_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    out = mod._upstream_headers([("Cookie", "a=1; cc_api=SECRET; b=2"), ("X-Other", "y")], 0)
    assert out["Cookie"] == "a=1; b=2" and "SECRET" not in str(out)
    assert "Cookie" not in mod._upstream_headers([("cookie", "cc_api=SECRET; cc_session=S")], 0)
