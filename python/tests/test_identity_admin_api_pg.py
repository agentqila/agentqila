"""Account console Identity API (C3 R3, Task 8) on a scratch Postgres database: settings (a secret value is never
accepted or returned; the first SSO enable marks the dashboard admins break-glass), group and org-role mappings (each
write recomputes the affected principals in the same transaction), the SCIM token (shown once) and break-glass
accounts. Org admins only; local mode answers 404."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from types import SimpleNamespace  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import idp_store as ids  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402

BASE = "/api/account/identity"
SSO = {"issuer": "https://login.example.com/tenant/v2.0", "client_id": "abc", "client_secret_ref": "env:CC_OIDC_SECRET"}


@pytest.fixture
def s(monkeypatch, tmp_path):
    import psycopg
    # Its own dashboard users file: the session-wide one fills with admin-<hex> accounts from other tests, and the
    # first SSO enable marks every dashboard admin break-glass (the audit detail then outgrows its 1000 characters).
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "dashboard-users.json"))
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_idadm") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
        with psycopg.connect(dsn) as c:
            ws.mirror_users(c, [(admin.name, "admin", True), (viewer.name, "viewer", True)], complete=False)
            c.commit()
        yield SimpleNamespace(app=app, dsn=dsn, admin=admin, viewer=viewer, c=remote_client(app), h=auth(admin.token))


def q(dsn, sql, params=()):
    import psycopg
    with psycopg.connect(dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def seed(dsn):
    """A group with one SSO user in it, and a second workspace: `(group, user, workspace)`."""
    import psycopg
    with psycopg.connect(dsn) as c:
        g = ws.create_group(c, "finance", "alice")
        u = ids.upsert_idp_user(c, "entra", "oid-1", "bob", "Bob", "bob@example.com", True)
        ws.add_group_member(c, g, u, "alice")
        w = ws.create_workspace(c, "Fin", "", [], None, [], [], False, "alice")
        c.commit()
    return g, u, w


def members(dsn, wid, pid):
    return q(dsn, "SELECT ws_role, added_by FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s",
             (wid, pid))


# -- settings --

def test_settings_read_has_no_secret_and_put_validates(s):
    r = s.c.get(BASE + "/settings", headers=s.h)
    assert r.status_code == 200 and r.json()["settings"]["sso_enabled"] is False
    for bad in ({}, {"client_secret": "hunter2"}, {"client_secret_ref": "hunter2"}, {"client_secret_ref": "env:PATH"},
                {"issuer": "http://evil.example.com"}, {"sso_enabled": True}, {"sso_enabled": "yes"}):
        assert s.c.put(BASE + "/settings", json=bad, headers=s.h).status_code == 400, bad
    r = s.c.put(BASE + "/settings", json={**SSO, "provider_name": "entra"}, headers=s.h)
    assert r.status_code == 200 and r.json()["changed"] is True
    got = s.c.get(BASE + "/settings", headers=s.h).json()["settings"]
    assert got["client_secret_ref"] == "env:CC_OIDC_SECRET" and "client_secret" not in got
    assert q(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'identity_settings_update'")
    assert s.c.put(BASE + "/settings", json={"client_id": "abc"}, headers=s.h).json()["changed"] is False


def test_first_sso_enable_marks_the_dashboard_admins_break_glass(s):
    assert s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h).status_code == 200
    rows = {r["username"] for r in s.c.get(BASE + "/break-glass", headers=s.h).json()["break_glass"]}
    assert s.admin.name in rows and s.viewer.name not in rows


# -- mappings recompute --

def test_group_mapping_write_and_delete_recompute_the_members(s):
    g, u, w = seed(s.dsn)
    r = s.c.put(f"{BASE}/group-mappings/{g}/{w}", json={"ws_role": "user"}, headers=s.h)
    assert r.status_code == 200, r.text
    assert members(s.dsn, w, u) == [("operator", "mapping:" + g)]
    assert s.c.put(f"{BASE}/group-mappings/{g}/{w}", json={"ws_role": "admin"}, headers=s.h).status_code == 200
    assert members(s.dsn, w, u) == [("admin", "mapping:" + g)]
    listing = s.c.get(BASE + "/group-mappings", headers=s.h).json()["group_mappings"]
    assert [(m["group"], m["workspace"], m["ws_role"]) for m in listing] == [(g, w, "admin")]
    token_epoch = q(s.dsn, "SELECT epoch FROM cc_auth_meta")[0][0]
    d = s.c.delete(f"{BASE}/group-mappings/{g}/{w}", headers=s.h)
    assert d.status_code == 200 and d.json()["replicas"]["pending"] == 0
    assert members(s.dsn, w, u) == []
    assert q(s.dsn, "SELECT epoch FROM cc_auth_meta")[0][0] > token_epoch  # access removed: withdrawn
    assert s.c.delete(f"{BASE}/group-mappings/{g}/{w}", headers=s.h).status_code == 404
    assert q(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'group_mapping_delete'")


def test_group_mapping_validates(s):
    g, u, w = seed(s.dsn)
    assert s.c.put(f"{BASE}/group-mappings/{g}/{w}", json={"ws_role": "owner"}, headers=s.h).status_code == 400
    assert s.c.put(f"{BASE}/group-mappings/grp_nope/{w}", json={"ws_role": "user"}, headers=s.h).status_code == 400
    assert s.c.put(f"{BASE}/group-mappings/{g}/ws_nope", json={"ws_role": "user"}, headers=s.h).status_code == 400
    assert members(s.dsn, w, u) == []


def test_a_hand_added_membership_survives_mapping_removal(s):
    import psycopg
    g, u, w = seed(s.dsn)
    with psycopg.connect(s.dsn) as c:
        ws.set_member(c, w, u, "user", "alice")
        c.commit()
    s.c.put(f"{BASE}/group-mappings/{g}/{w}", json={"ws_role": "admin"}, headers=s.h)
    s.c.delete(f"{BASE}/group-mappings/{g}/{w}", headers=s.h)
    assert members(s.dsn, w, u) == [("operator", "alice")]


def test_role_mappings_crud_and_validation(s):
    g, u, w = seed(s.dsn)
    assert s.c.put(f"{BASE}/role-mappings/{g}", json={"role": "root"}, headers=s.h).status_code == 400
    assert s.c.put(f"{BASE}/role-mappings/grp_nope", json={"role": "admin"}, headers=s.h).status_code == 400
    assert s.c.put(f"{BASE}/role-mappings/{g}", json={"role": "operator"}, headers=s.h).status_code == 200
    listing = s.c.get(BASE + "/role-mappings", headers=s.h).json()["role_mappings"]
    assert [(m["group"], m["role"]) for m in listing] == [(g, "operator")]
    assert s.c.delete(f"{BASE}/role-mappings/{g}", headers=s.h).status_code == 200
    assert s.c.delete(f"{BASE}/role-mappings/{g}", headers=s.h).status_code == 404
    assert q(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'role_mapping_set'")


# -- SCIM token --

def test_scim_token_is_shown_once_and_rotation_revokes_the_old_one(s):
    import psycopg
    r = s.c.post(BASE + "/scim-token", headers=s.h)
    assert r.status_code == 200 and r.json()["token"].startswith("scim_")
    tok = r.json()["token"]
    assert tok not in s.c.get(BASE + "/settings", headers=s.h).text
    with psycopg.connect(s.dsn) as c:
        assert ids.scim_token_ok(c, tok)
    tok2 = s.c.post(BASE + "/scim-token", headers=s.h).json()["token"]
    with psycopg.connect(s.dsn) as c:
        assert not ids.scim_token_ok(c, tok) and ids.scim_token_ok(c, tok2)
    audit = q(s.dsn, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = 'scim_token_create'")
    assert audit and all(t not in " ".join(map(str, a)) for a in audit for t in (tok, tok2))
    assert s.c.get(BASE + "/settings", headers=s.h).json()["settings"]["scim_token_active"] is True


# -- break-glass --

def test_break_glass_crud(s):
    n = s.admin.name
    assert s.c.put(f"{BASE}/break-glass/nobody-here", headers=s.h).status_code == 400
    assert s.c.put(f"{BASE}/break-glass/{n}", headers=s.h).status_code == 200
    assert [r["username"] for r in s.c.get(BASE + "/break-glass", headers=s.h).json()["break_glass"]] == [n]
    assert s.c.delete(f"{BASE}/break-glass/{n}", headers=s.h).status_code == 200
    assert s.c.delete(f"{BASE}/break-glass/{n}", headers=s.h).status_code == 404
    assert q(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'break_glass_set'")


# -- access --

ALL = [("GET", "/settings", None), ("PUT", "/settings", {"client_id": "x"}), ("GET", "/group-mappings", None),
       ("PUT", "/group-mappings/g/w", {"ws_role": "user"}), ("DELETE", "/group-mappings/g/w", None),
       ("GET", "/role-mappings", None), ("PUT", "/role-mappings/g", {"role": "admin"}),
       ("DELETE", "/role-mappings/g", None), ("POST", "/scim-token", None), ("GET", "/break-glass", None),
       ("PUT", "/break-glass/u", None), ("DELETE", "/break-glass/u", None)]


def test_only_org_admins_may(s):
    v = auth(s.viewer.token)
    for m, p, body in ALL:
        assert s.c.request(m, BASE + p, json=body, headers=v).status_code == 403, (m, p)
        assert s.c.request(m, BASE + p, json=body).status_code == 401, (m, p)


def test_routes_are_in_both_tables(s):
    from fastapi.routing import APIRoute
    served = {(m, r.path) for r in s.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}
              if r.path.startswith(BASE + "/")}
    for m, p, _ in ALL:
        pat = {"/group-mappings/g/w": "/group-mappings/{group_id}/{workspace_id}", "/role-mappings/g":
               "/role-mappings/{group_id}", "/break-glass/u": "/break-glass/{username}"}.get(p, p)
        key = (m, BASE + pat)
        assert key in served and ROUTE_SCOPES[key] == ACCOUNT, key
        want = "users" if "mapping" in p else "config"
        assert ROUTE_PERMISSIONS[key] == want, key


def test_local_mode_answers_404(monkeypatch):
    with scratch_dsn("cc_idadm_local") as dsn:
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        c = local_client(app)
        h = auth(make_user(app, "admin").token)
        for m, p, body in ALL:
            assert c.request(m, BASE + p, json=body, headers=h).status_code == 404, (m, p)


# -- fix round 1: SSO never on with no way in --

def sso_state(dsn):
    return q(dsn, "SELECT sso_enabled FROM cc_idp_settings")[0][0], q(dsn, "SELECT count(*) FROM cc_break_glass")[0][0]


def test_enabling_sso_with_no_break_glass_is_refused_and_changes_nothing(s, monkeypatch):
    monkeypatch.setattr(s.app.state.users, "list_users", lambda: [])  # no active dashboard admin to mark
    r = s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h)
    assert r.status_code == 400 and "no_break_glass" in r.json()["error"], r.text
    assert sso_state(s.dsn) == (False, 0)
    assert q(s.dsn, "SELECT client_id FROM cc_idp_settings")[0][0] == "", "the whole write rolled back"


def test_an_unreadable_user_store_is_a_503_never_an_empty_admin_list(s, monkeypatch):
    def boom():
        raise OSError("users file unreadable")
    monkeypatch.setattr(s.app.state.users, "list_users", boom)
    r = s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h)
    assert r.status_code == 503 and "unreadable" not in r.text
    assert sso_state(s.dsn) == (False, 0)
    q(s.dsn, "INSERT INTO cc_break_glass (username, created_by) VALUES (%s, 'test')", (s.viewer.name,))
    assert s.c.delete(f"{BASE}/break-glass/{s.viewer.name}", headers=s.h).status_code == 503
    assert q(s.dsn, "SELECT count(*) FROM cc_break_glass")[0][0] == 1


def test_the_last_active_admin_break_glass_cannot_be_removed_while_sso_is_on(s):
    assert s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h).status_code == 200
    a, v = s.admin.name, s.viewer.name
    assert s.c.put(f"{BASE}/break-glass/{v}", headers=s.h).status_code == 400  # the route takes admins only
    q(s.dsn, "INSERT INTO cc_break_glass (username, created_by) VALUES (%s, 'test')", (v,))  # a viewer: no way in
    q(s.dsn, "DELETE FROM cc_break_glass WHERE username NOT IN (%s, %s)", (a, v))  # other admins marked on enable
    r = s.c.delete(f"{BASE}/break-glass/{a}", headers=s.h)
    assert r.status_code == 409 and "last_break_glass" in r.json()["error"], r.text
    assert {x["username"] for x in s.c.get(BASE + "/break-glass", headers=s.h).json()["break_glass"]} == {a, v}
    # a second active admin lets the first go
    s.app.state.users.create_user("second-admin", "a-long-enough-password-1", "admin")
    assert s.c.put(f"{BASE}/break-glass/second-admin", headers=s.h).status_code == 200
    assert s.c.delete(f"{BASE}/break-glass/{a}", headers=s.h).status_code == 200
    assert s.c.delete(f"{BASE}/break-glass/second-admin", headers=s.h).status_code == 409
    # SSO off: nothing to protect
    assert s.c.put(BASE + "/settings", json={"sso_enabled": False}, headers=s.h).status_code == 200
    assert s.c.delete(f"{BASE}/break-glass/second-admin", headers=s.h).status_code == 200


# -- fix round 2: the dashboard users routes keep a break-glass way in --

def other_admin(s):
    import secrets
    name = "oa-" + secrets.token_hex(3)
    s.app.state.users.create_user(name, "a-long-enough-password-1", "admin")
    return name


def bg_only(s, *names):
    """SSO on, with exactly `names` as break-glass accounts."""
    assert s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h).status_code == 200
    q(s.dsn, "DELETE FROM cc_break_glass")
    for n in names:
        q(s.dsn, "INSERT INTO cc_break_glass (username, created_by) VALUES (%s, 'test')", (n,))


def bg_names(dsn):
    return {r[0] for r in q(dsn, "SELECT username FROM cc_break_glass")}


def users_route(s, method, name, body=None):
    return s.c.request(method, f"/api/auth/users/{name}", json=body, headers=s.h)


@pytest.mark.parametrize("method,body", [("PATCH", {"active": False}), ("PATCH", {"role": "viewer"}),
                                         ("DELETE", None)])
def test_users_routes_refuse_to_remove_the_last_break_glass_admin_while_sso_is_on(s, method, body):
    a = s.admin.name
    oa = other_admin(s)
    bg_only(s, a)
    r = users_route(s, method, a, body)
    assert r.status_code == 409 and "last_break_glass" in r.json()["error"], r.text
    assert s.app.state.users.get_user(a).active and s.app.state.users.get_user(a).role == "admin"
    assert bg_names(s.dsn) == {a}


@pytest.mark.parametrize("method,body", [("PATCH", {"active": False}), ("PATCH", {"role": "operator"}),
                                         ("DELETE", None)])
def test_users_routes_are_unchanged_with_sso_off_or_another_break_glass_admin(s, method, body):
    a = s.admin.name
    oa = other_admin(s)
    bg_only(s, a)
    assert s.c.put(BASE + "/settings", json={"sso_enabled": False}, headers=s.h).status_code == 200
    q(s.dsn, "INSERT INTO cc_break_glass (username, created_by) VALUES (%s, 't') ON CONFLICT DO NOTHING", (oa,))
    assert users_route(s, method, a, body).status_code == 200  # SSO off: nothing to protect
    assert (bg_names(s.dsn) == {oa}) if method == "DELETE" else True  # the row went with the account


@pytest.mark.parametrize("method,body", [("PATCH", {"active": False}), ("DELETE", None)])
def test_another_active_admin_break_glass_account_lets_one_go_with_sso_on(s, method, body):
    a = s.admin.name
    oa = other_admin(s)
    bg_only(s, a, oa)
    assert users_route(s, method, a, body).status_code == 200
    assert (oa in bg_names(s.dsn)) and (a not in bg_names(s.dsn) or method == "PATCH")


def test_a_non_break_glass_user_is_not_checked(s):
    oa = other_admin(s)
    bg_only(s, s.admin.name)
    assert users_route(s, "PATCH", oa, {"active": False}).status_code == 200
    assert users_route(s, "DELETE", s.viewer.name).status_code == 200


def test_sso_cannot_be_enabled_when_only_a_non_admin_is_break_glass(s):
    q(s.dsn, "INSERT INTO cc_break_glass (username, created_by) VALUES (%s, 't')", (s.viewer.name,))
    s.app.state.users.list_users = lambda: []
    r = s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h)
    assert r.status_code == 400 and "no_break_glass" in r.json()["error"], r.text
    assert sso_state(s.dsn)[0] is False


# -- final fix wave --

def test_first_sso_enable_audits_the_accounts_it_marked_break_glass(s):
    assert s.c.put(BASE + "/settings", json={**SSO, "sso_enabled": True}, headers=s.h).status_code == 200
    details = [d for (d,) in q(s.dsn, "SELECT detail FROM cc_audit_log WHERE action = 'identity_settings_update'")]
    assert any("break_glass_marked=" in d and s.admin.name in d for d in details), details


def test_break_glass_put_takes_only_an_active_local_admin(s):
    import psycopg
    assert s.c.put(f"{BASE}/break-glass/{s.viewer.name}", headers=s.h).status_code == 400  # not an admin
    off = make_user(s.app, "admin")
    s.app.state.users.set_active(off.name, False)
    assert s.c.put(f"{BASE}/break-glass/{off.name}", headers=s.h).status_code == 400  # not active
    sso = make_user(s.app, "admin")
    with psycopg.connect(s.dsn) as c:
        ws.mirror_users(c, [(sso.name, "admin", True)], complete=False)
        ids.mark_sso_account(c, sso.name, sso.name)
        c.commit()
    assert s.c.put(f"{BASE}/break-glass/{sso.name}", headers=s.h).status_code == 400  # SSO-made: no password way in
    assert s.c.put(f"{BASE}/break-glass/{s.admin.name}", headers=s.h).status_code == 200
    assert {r["username"] for r in s.c.get(BASE + "/break-glass", headers=s.h).json()["break_glass"]} == {s.admin.name}
