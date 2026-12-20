"""Install-wide routes (provider keys, instance settings, debug switch) in shared mode with more than one organization.

Provider keys and instance settings are one per installation, not per organization. In shared mode with a second
organization an org admin is no longer the install admin: only an install administrator (CC_INSTALL_ADMINS, default
the bootstrap `admin` account) may read or change them; every other org admin gets 403 `install_admin_required`.
With one organization (and in local mode) the org admin is the install admin, as before. Scratch Postgres only."""
from __future__ import annotations

import secrets
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role, create_token  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

#: (method, path, body): every install-wide route; a body that fails validation is fine, only the 403 matters.
INSTALL_CALLS = (
    ("GET", "/api/connect/provider-keys", None),
    # an unknown family: the handler answers 422 before any store or provider call (no outbound request in a test)
    ("PUT", "/api/connect/provider-keys/zz_unknown", {"key": "not-a-key"}),
    ("DELETE", "/api/connect/provider-keys/zz_unknown", None),
    ("POST", "/api/connect/provider-keys/check", {"family": "zz_unknown"}),
    ("GET", "/api/settings/instance", None),
    ("GET", "/api/settings/story", None),
    ("GET", "/api/switchboard", None),
    ("PUT", "/api/settings/instance/CC_ANOMALY", {"value": "on"}),
    ("DELETE", "/api/settings/instance/CC_ANOMALY", None),
    ("PUT", "/api/debug/setup/switch", {"on": False}),
)


def _bootstrap_admin(app):
    users = app.state.users
    if users.get_user("admin") is None:
        users.create_user("admin", secrets.token_urlsafe(18), Role.ADMIN)
    return SimpleNamespace(name="admin", token=create_token("admin", Role.ADMIN))


def _app(monkeypatch, dsn, *, second_org: bool):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        store.ensure_schema(conn)
        conn.commit()
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.delenv("CC_INSTALL_ADMINS", raising=False)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    from context_compiler import provider_keys_api
    monkeypatch.setattr(provider_keys_api, "fetch_proxy_status", lambda: None)  # never the running proxy
    app = server.create_app(dsn)
    who = {"a1": make_user(app, Role.ADMIN), "a2": make_user(app, Role.ADMIN), "admin": _bootstrap_admin(app)}
    with psycopg.connect(dsn) as conn:
        wstore.mirror_users(conn, [(u.name, Role.ADMIN, True) for u in who.values()], complete=False)
        if second_org:
            conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_other', 'Other') ON CONFLICT DO NOTHING")
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_other00000000', 'org_other',"
                         " 'Gamma') ON CONFLICT DO NOTHING")
            wstore.set_member(conn, "ws_other00000000", who["a2"].name, "user", "setup")
        conn.commit()
    t = _T()
    t.c, t.who, t.app, t.dsn = remote_client(app), who, app, dsn
    return t


class _T:
    """The fixture's handles; its repr never shows the DSN (it carries the scratch password)."""

    def __repr__(self):
        return "<install-scope fixture>"


def _call(t, who, method, path, body):
    kw = {"headers": auth(t.who[who].token)}
    if body is not None:
        kw["json"] = body
    return t.c.request(method, path, **kw)


@pytest.fixture
def multi(monkeypatch):
    with scratch_dsn("cc_install_multi") as dsn:
        yield _app(monkeypatch, dsn, second_org=True)


@pytest.fixture
def single(monkeypatch):
    with scratch_dsn("cc_install_single") as dsn:
        yield _app(monkeypatch, dsn, second_org=False)


def test_org_admins_are_refused_install_wide_routes_with_two_organizations(multi):
    for who in ("a1", "a2"):
        for method, path, body in INSTALL_CALLS:
            r = _call(multi, who, method, path, body)
            assert r.status_code == 403 and r.json().get("error") == "install_admin_required", (who, method, path, r.status_code, r.text[:200])


def test_the_bootstrap_admin_is_the_install_admin_by_default(multi):
    for method, path, body in INSTALL_CALLS:
        r = _call(multi, "admin", method, path, body)
        assert r.status_code not in (401, 403), (method, path, r.status_code, r.text[:200])  # the handler's own answer
    assert _call(multi, "admin", "GET", "/api/connect/provider-keys", None).status_code == 200
    assert _call(multi, "admin", "GET", "/api/settings/instance", None).status_code == 200


def test_cc_install_admins_names_the_install_admins_and_replaces_the_default(multi, monkeypatch):
    monkeypatch.setenv("CC_INSTALL_ADMINS", f" {multi.who['a1'].name} , someone@example.com")
    assert _call(multi, "a1", "GET", "/api/connect/provider-keys", None).status_code == 200
    assert _call(multi, "a1", "GET", "/api/settings/instance", None).status_code == 200
    for who in ("a2", "admin"):
        r = _call(multi, who, "GET", "/api/connect/provider-keys", None)
        assert r.status_code == 403 and r.json().get("error") == "install_admin_required", who


def test_one_organization_keeps_the_org_admin_as_the_install_admin(single):
    for who in ("a1", "a2", "admin"):
        for method, path, body in INSTALL_CALLS:
            r = _call(single, who, method, path, body)
            assert r.status_code not in (401, 403), (who, method, path, r.status_code, r.text[:200])
        assert _call(single, who, "GET", "/api/settings/instance", None).status_code == 200


#: More install-wide routes (round 1: upstreams, client profiles, features, extensions, page use). Only the refusal is
#: exercised: an allowed write would change the install-wide files on this machine.
MORE_INSTALL_CALLS = (
    ("GET", "/api/connect/upstreams/config", None), ("PUT", "/api/connect/upstreams/config", {}),
    ("POST", "/api/connect/upstreams/revert", {}), ("POST", "/api/connect/upstreams/test", {}),
    ("GET", "/api/connect/clients/config", None), ("PUT", "/api/connect/clients/config", {}),
    ("POST", "/api/connect/clients/revert", {}), ("GET", "/api/connect/routing", None),
    ("GET", "/api/features/control", None), ("POST", "/api/features/kill", {"id": "judges_rules"}),
    ("POST", "/api/features/override", {}), ("GET", "/api/extensions", None), ("POST", "/api/extensions/install", {}),
    ("PUT", "/api/usage/settings", {}), ("GET", "/api/usage/pages", None),
)


def test_round1_install_routes_refuse_org_admins_with_the_exact_body(multi):
    for method, path, body in MORE_INSTALL_CALLS:
        r = _call(multi, "a2", method, path, body)
        assert r.status_code == 403, (method, path, r.status_code, r.text[:200])
        assert r.json() == {"error": "install_admin_required",
                            "detail": "this covers the whole installation; ask an install administrator"}, (method, path)


def test_a_level_header_does_not_open_an_install_route(multi):
    r = multi.c.get("/api/connect/provider-keys", headers={**auth(multi.who["a2"].token), "X-CC-Level": "org"})
    assert r.status_code == 403 and r.json()["error"] == "install_admin_required"


def _refused(r):
    return r.status_code == 403 and r.json().get("error") == "install_admin_required"


def test_an_org_admin_cannot_take_over_the_install_admin_account(multi):
    a2 = "a2"
    assert _refused(_call(multi, a2, "POST", "/api/auth/users/admin/password-reset", None))
    assert _refused(_call(multi, a2, "POST", "/api/auth/users/admin/mfa-reset", None))
    assert _refused(_call(multi, a2, "PATCH", "/api/auth/users/admin", {"role": "viewer"}))
    assert _refused(_call(multi, a2, "PATCH", "/api/auth/users/admin", {"active": False}))
    assert _refused(_call(multi, a2, "DELETE", "/api/auth/users/admin", None))
    for name in ("Admin", " admin", "ａdmin"):  # a lookalike of the install admin's name is refused too
        r = _call(multi, a2, "POST", "/api/auth/users", {"username": name, "password": "a-long-password-123", "role": "admin"})
        assert r.status_code in (400, 403), (name, r.status_code, r.text[:200])
        if r.status_code == 403:
            assert r.json()["error"] == "install_admin_required"
    assert multi.app.state.users.get_user("admin") is not None
    # the install admin may still administer another org admin's account
    r = _call(multi, "admin", "POST", f"/api/auth/users/{multi.who['a1'].name}/password-reset", None)
    assert r.status_code == 200


def test_reserved_names_cannot_be_created(multi):
    for name in ("api-key", "push-token", "local", "API-KEY"):
        r = _call(multi, "admin", "POST", "/api/auth/users", {"username": name, "password": "a-long-password-123", "role": "viewer"})
        assert r.status_code == 400, (name, r.status_code, r.text[:200])


def test_the_last_install_admin_is_not_deleted_or_demoted(multi, monkeypatch):
    r = _call(multi, "admin", "DELETE", "/api/auth/users/admin", None)
    assert r.status_code == 400 and r.json()["error"] == "last_install_admin"
    r = _call(multi, "admin", "PATCH", "/api/auth/users/admin", {"role": "viewer"})
    assert r.status_code == 400 and r.json()["error"] == "last_install_admin"
    monkeypatch.setenv("CC_INSTALL_ADMINS", f"admin,{multi.who['a1'].name}")
    r = _call(multi, "admin", "PATCH", f"/api/auth/users/{multi.who['a1'].name}", {"role": "operator"})
    assert r.status_code == 200, r.text[:200]  # another install admin remains


def test_an_sso_namesake_of_an_install_admin_does_not_inherit_it(multi, monkeypatch):
    import psycopg
    sso_name = multi.who["a1"].name
    monkeypatch.setenv("CC_INSTALL_ADMINS", f"admin,{sso_name}")
    assert _call(multi, "a1", "GET", "/api/connect/provider-keys", None).status_code == 200
    with psycopg.connect(multi.dsn) as conn:  # the account is now one SSO sign-in made (cc_sso_accounts)
        conn.execute("INSERT INTO cc_sso_accounts (username, principal_id) VALUES (%s, %s)", (sso_name, sso_name))
        conn.commit()
    assert _refused(_call(multi, "a1", "GET", "/api/connect/provider-keys", None))
    assert _call(multi, "admin", "GET", "/api/connect/provider-keys", None).status_code == 200


def test_an_allow_listed_operator_is_not_an_install_admin(multi, monkeypatch):
    op = make_user(multi.app, Role.OPERATOR)
    monkeypatch.setenv("CC_INSTALL_ADMINS", f"admin,{op.name}")
    r = multi.c.get("/api/connect/provider-keys", headers=auth(op.token))
    assert r.status_code == 403  # the config permission (role) refuses it first
