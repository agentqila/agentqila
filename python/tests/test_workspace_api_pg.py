"""Workspace and Account console API (R2 slice 1, Task 9; spec 7.2, 7.3, 7.6, 9) on a scratch Postgres database
(never ccdb), in shared mode: every route is in both tables; account routes are org-admin only; workspace routes are
404 to non-members and 403 to plain members where they manage; a token is shown once; revocation answers the replica
acknowledgement and audits it; audit rows never hold a token; users are mirrored into cc_principals."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_api  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES, WS_MANAGE, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

#: Slice 1's routes (slice 2's tool routes are covered by test_tool_access_api_pg.py, slice 4's cost and budget
#: routes by test_cost_api_pg.py; the later R3 gateway, MCP, quota and runtime routes by their own table tests).
_LATER = ("/tool", "/cost", "/budget", "/projects", "/identity", "/connectors", "/gateways", "/mcp-servers", "/quotas", "/dataplane",
          "/runtime", "/a2a-agents", "/{workspace_id}/agents",
          "/context-budgets", "/applications", "/application-proposals", "/agent-registry", "/application-defaults", "/department", "/onboarding", "/agent-status",
          # later families, each with its own route tests: access reviews, custom roles and assignments, capmesh,
          # access history and report, the role matrix, local attribution, ownership transfer
          "/access-reviews", "/custom-roles", "/role-assignments", "/capmesh",
          "/access-history", "/access-report", "/account/roles", "/account/role-schema", "/attribution", "/transfer-ownership",
          "/users/{user_id}/access", "/reconcile")
_SLICE1 = {k: v for k, v in ROUTE_SCOPES.items() if not any(x in k[1] for x in _LATER)}
ACCOUNT_ROUTES = sorted(k for k, v in _SLICE1.items() if v == ACCOUNT)
MEMBER_ROUTES = sorted(k for k, v in _SLICE1.items() if v == WS_MEMBER)
MANAGE_ROUTES = sorted(k for k, v in _SLICE1.items() if v == WS_MANAGE)


@pytest.fixture
def w(monkeypatch):
    """ws_a (bound to Finance, runs schema Payroll) with members alice (viewer, user), bob (operator, user) and
    wsadm (viewer, ws admin); out (viewer) is in no workspace; admin is the org admin."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_wsapi") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin_cat = store.create_catalog(conn, "Finance", "setup")
            fin_ns = store.create_namespace(conn, fin_cat, "Payroll", "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"alice": Role.VIEWER, "bob": Role.OPERATOR, "wsadm": Role.VIEWER, "out": Role.VIEWER,
                 "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws_a = wstore.create_workspace(conn, "Alpha", "", [{"catalog": fin_cat, "access": "read_write"}], fin_ns,
                                           [users["alice"].name, users["bob"].name], [users["wsadm"].name], False,
                                           "setup")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws_a, fin_cat=fin_cat, fin_ns=fin_ns,
                              c=remote_client(app))


def _h(w, who):
    return auth(w.users[who].token)


def _call(w, who, method, path, body=None):
    kw = {"headers": _h(w, who)}
    if body is not None:
        kw["json"] = body
    return w.c.request(method, path, **kw)


def _fill(path, w, **ids):
    vals = {"workspace_id": w.ws, "principal_id": w.users["alice"].name, "token_id": "0" * 16,
            "group_id": "grp_" + "0" * 16, "catalog_id": w.fin_cat, **ids}
    for k, v in vals.items():
        path = path.replace("{" + k + "}", v)
    return path


def _secret(token):
    """The secret part of `ccwt_<16 hex id>_<secret>` (the secret itself may contain `_`)."""
    return token[len("ccwt_") + 17:]


def _sql(w, q, args=()):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return conn.execute(q, args).fetchall()


def test_every_new_route_is_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    # slice 2's tool routes and slice 4's cost and budget routes have their own table test
    # (test_tool_access_api_pg.py, test_cost_api_pg.py); the project routes by test_project_api_pg.py; the identity
    # routes by test_service_principals_pg.py; the connector routes by test_connector_api_pg.py; the context-budget routes
    # by test_context_budgets_pg.py
    new = {k for k in served if (k[1].startswith(("/api/w/", "/api/account/"))
                                 and not any(x in k[1] for x in _LATER))
           or k[1] == "/api/workspaces"}
    assert len(new) == 40  # slice 1 (28) + C3 R4 RA12 GET/PUT responses-policy + key management (GET/PUT, enable, disable, rotate) + delegated administration (5, D-E1)
    assert new <= set(ROUTE_PERMISSIONS) and new <= set(ROUTE_SCOPES)
    assert {("PATCH", "/api/auth/users/{username}"), ("DELETE", "/api/auth/users/{username}")} <= served
    assert {("PATCH", "/api/auth/users/{username}"), ("DELETE", "/api/auth/users/{username}")} <= set(ROUTE_PERMISSIONS)
    assert ROUTE_SCOPES[("GET", "/api/workspaces")] == "global"
    assert all(ROUTE_PERMISSIONS[k] in ("config", "users") for k in ACCOUNT_ROUTES)
    # + R4 responses-policy GET / PUT; members: + GET resource-use (application use list)
    assert len(ACCOUNT_ROUTES) == 24 and len(MEMBER_ROUTES) == 7 and len(MANAGE_ROUTES) == 4


def test_account_routes_refuse_non_admins_403(w):
    for who in ("alice", "bob", "wsadm", "out"):
        for method, path in ACCOUNT_ROUTES:
            # E1b (decided matrix): a workspace admin may VIEW their own workspace's account record
            # (delegated.workspace.view, resource = that workspace); every other account route stays refused
            if who == "wsadm" and (method, path) in (("GET", "/api/account/workspaces/{workspace_id}"),
                                                       ("PATCH", "/api/account/workspaces/{workspace_id}")):
                continue  # PATCH: allowed to attempt (workspace.administer); an empty body is then a 400 validation error
            r = _call(w, who, method, _fill(path, w), {} if method in ("POST", "PUT", "PATCH") else None)
            assert r.status_code == 403, (who, method, path, r.text)
    r = _call(w, "wsadm", "GET", _fill("/api/account/workspaces/{workspace_id}", w))
    assert r.status_code == 200, r.text
    r = _call(w, "wsadm", "PATCH", _fill("/api/account/workspaces/{workspace_id}", w), {"status": "archived"})
    assert r.status_code == 403, r.text  # E1b: a workspace admin cannot change the lifecycle status
    r = _call(w, "wsadm", "GET", _fill("/api/account/workspaces/{workspace_id}", w, workspace_id="ws_0000000000000000"))
    assert r.status_code in (403, 404), r.text  # never another workspace
    r = _call(w, "admin", "GET", "/api/account/workspaces")
    assert r.status_code == 200 and {x["name"] for x in r.json()["workspaces"]} >= {"Alpha", "Default"}


def test_ws_member_routes_answer_404_to_non_members(w):
    for method, path in MEMBER_ROUTES + MANAGE_ROUTES:
        r = _call(w, "out", method, _fill(path, w), {"name": "x"} if method in ("POST", "PUT") else None)
        assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}, (method, path, r.text)
        # an unknown workspace answers exactly the same, for a member of another one
        r2 = _call(w, "alice", method, _fill(path, w, workspace_id="ws_0000000000000000"),
                   {"name": "x"} if method in ("POST", "PUT") else None)
        assert (r2.status_code, r2.json()) == (r.status_code, r.json())
    s = _call(w, "alice", "GET", f"/api/w/{w.ws}/summary").json()
    assert set(s) >= {"id", "name", "description", "my_role", "bindings", "runs_schema_id", "proxy_public_url",
                      "status", "token_default_days", "token_max_days"}
    assert s["my_role"] == "operator" and s["bindings"] == [{"catalog": w.fin_cat, "name": "Finance",
                                                         "access": "read_write"}]
    assert s["proxy_public_url"].startswith("http")
    mine = _call(w, "alice", "GET", "/api/workspaces").json()["workspaces"]
    dept = {k: s[k] for k in ("department_id", "department_name") if s.get(k) is not None}
    assert mine == [{"id": w.ws, "name": "Alpha", "ws_role": "operator", **dept}]
    assert _call(w, "out", "GET", "/api/workspaces").json() == {"workspaces": []}
    members = _call(w, "alice", "GET", f"/api/w/{w.ws}/members").json()["members"]
    assert {m["principal_id"]: m["ws_role"] for m in members} == {
        w.users["alice"].name: "operator", w.users["bob"].name: "operator", w.users["wsadm"].name: "admin"}
    assert all(set(m) >= {"principal_id", "kind", "display_name", "ws_role", "via"} for m in members)


def test_ws_manage_routes_answer_403_to_plain_members(w):
    for method, path in MANAGE_ROUTES:
        r = _call(w, "alice", method, _fill(path, w, principal_id=w.users["bob"].name),
                  {"ws_role": "admin"} if method == "PUT" else None)
        assert r.status_code == 403 and r.json() == {"error": "ws_admin_required"}, (method, path)
    # the workspace admin may; a group member shows with `via`
    out_ = w.users["out"].name
    assert _call(w, "wsadm", "PUT", f"/api/w/{w.ws}/members/{out_}", {"ws_role": "viewer"}).json() == {"ok": True}
    r = _call(w, "wsadm", "DELETE", f"/api/w/{w.ws}/members/{out_}")
    assert r.status_code == 200 and r.json()["ok"] is True and set(r.json()["replicas"]) == {"acked", "pending"}
    assert _call(w, "wsadm", "DELETE", f"/api/w/{w.ws}/members/{out_}").status_code == 404
    gid = _call(w, "admin", "POST", "/api/account/groups", {"name": "Auditors"}).json()["id"]
    assert _call(w, "admin", "PUT", f"/api/account/groups/{gid}/members/{out_}", {}).json() == {"ok": True}
    assert _call(w, "wsadm", "PUT", f"/api/w/{w.ws}/members/{gid}", {"ws_role": "operator"}).status_code == 200
    members = _call(w, "alice", "GET", f"/api/w/{w.ws}/members").json()["members"]
    assert {"principal_id": out_, "via": gid} in [{k: m[k] for k in ("principal_id", "via")} for m in members]
    detail = _call(w, "admin", "GET", f"/api/account/groups/{gid}").json()
    assert detail["name"] == "Auditors" and [m["id"] for m in detail["members"]] == [out_]
    assert gid in {g["id"] for g in _call(w, "admin", "GET", "/api/account/groups").json()["groups"]}
    assert _call(w, "admin", "GET", "/api/account/groups/grp_" + "1" * 16).status_code == 404


def test_create_token_shows_the_secret_once(w):
    r = _call(w, "alice", "POST", f"/api/w/{w.ws}/tokens", {"name": "laptop", "expires_days": 30})
    assert r.status_code == 200, r.text
    t = r.json()
    assert set(t) == {"token", "token_id", "prefix", "expires_at", "snippets_base_url"}
    assert t["token"].startswith(f"ccwt_{t['token_id']}_") and t["prefix"] == f"ccwt_{t['token_id']}"
    for path in (f"/api/w/{w.ws}/tokens", ):
        r = _call(w, "alice", "GET", path)
        assert t["token"] not in r.text and _secret(t["token"]) not in r.text
        rows = r.json()["tokens"]
        assert [x["token_id"] for x in rows] == [t["token_id"]]
        assert set(rows[0]) >= {"token_id", "name", "prefix", "created_at", "last_used_at", "expires_at",
                                "revoked_at", "principal_id"}
    for who, path in (("wsadm", f"/api/w/{w.ws}/tokens/all"), ("admin", "/api/account/tokens")):
        r = _call(w, who, "GET", path)
        assert r.status_code == 200 and _secret(t["token"]) not in r.text
        assert t["token_id"] in {x["token_id"] for x in r.json()["tokens"]}
    assert _call(w, "bob", "GET", f"/api/w/{w.ws}/tokens").json() == {"tokens": []}
    assert _call(w, "alice", "POST", f"/api/w/{w.ws}/tokens", {"name": "x", "expires_days": 99999}).status_code == 400


def test_a_member_cannot_revoke_another_members_token(w):
    t = _call(w, "bob", "POST", f"/api/w/{w.ws}/tokens", {"name": "ci"}).json()
    missing = _call(w, "alice", "DELETE", f"/api/w/{w.ws}/tokens/{'f' * 16}")
    other = _call(w, "alice", "DELETE", f"/api/w/{w.ws}/tokens/{t['token_id']}")
    assert (other.status_code, other.json()) == (missing.status_code, missing.json()) == (404, {"error": "token not found"})
    assert _sql(w, "SELECT revoked_at FROM cc_workspace_tokens WHERE token_id = %s", (t["token_id"],))[0][0] is None
    r = _call(w, "wsadm", "DELETE", f"/api/w/{w.ws}/tokens/{t['token_id']}")
    assert r.status_code == 200 and r.json()["ok"] is True
    mine = _call(w, "alice", "POST", f"/api/w/{w.ws}/tokens", {"name": "own"}).json()
    assert _call(w, "alice", "DELETE", f"/api/w/{w.ws}/tokens/{mine['token_id']}").status_code == 200


def test_revoke_answers_ack_counts_and_audits_them(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:  # one live replica far ahead of any epoch: it has acknowledged
        conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
                        VALUES ('r1', 'proxy', NOW(), NOW(), 1000000000)""")
        conn.commit()
    t = _call(w, "alice", "POST", f"/api/w/{w.ws}/tokens", {"name": "laptop"}).json()
    r = _call(w, "alice", "DELETE", f"/api/w/{w.ws}/tokens/{t['token_id']}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    rows = _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'ws_token_revoke' AND resource_id = %s",
                (t["token_id"],))
    assert rows == [(w.users["alice"].name, f"workspace={w.ws} acked=1 pending=0")]
    t2 = _call(w, "alice", "POST", f"/api/w/{w.ws}/tokens", {"name": "second"}).json()
    r = _call(w, "admin", "DELETE", f"/api/account/tokens/{t2['token_id']}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _call(w, "admin", "DELETE", f"/api/account/tokens/{t2['token_id']}").status_code == 404
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'token_revoke'") == [("acked=1 pending=0",)]


def test_create_workspace_in_one_transaction(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        other_ns = store.create_namespace(conn, store.create_catalog(conn, "Support", "setup"), "Tier 1", "setup")
        conn.commit()
    before = _sql(w, "SELECT COUNT(*) FROM cc_workspaces")[0][0]
    body = {"name": "Beta", "description": "team b", "bindings": [{"catalog": w.fin_cat, "access": "read_write"}],
            "runs_schema_id": other_ns, "members": [w.users["out"].name], "admins": [], "grant_runs_read": True}
    r = _call(w, "admin", "POST", "/api/account/workspaces", body)  # the runs schema is in an unbound catalog
    assert r.status_code == 400 and r.json() == {"error": "the runs schema must be in a catalog bound read_write"}
    r = _call(w, "admin", "POST", "/api/account/workspaces", {**body, "runs_schema_id": w.fin_ns,
                                                              "members": [w.users["out"].name, "nobody-here"]})
    assert r.status_code == 400 and r.json() == {"error": "unknown principal"}  # failed after the insert
    assert _sql(w, "SELECT COUNT(*) FROM cc_workspaces")[0][0] == before
    assert _sql(w, "SELECT COUNT(*) FROM cc_workspaces w WHERE name = 'Beta'")[0][0] == 0
    r = _call(w, "admin", "POST", "/api/account/workspaces", {**body, "runs_schema_id": w.fin_ns})
    assert r.status_code == 200, r.text
    wid = r.json()["id"]
    d = _call(w, "admin", "GET", f"/api/account/workspaces/{wid}").json()
    assert d["name"] == "Beta" and d["runs_schema_id"] == w.fin_ns and d["members"] == 1
    # the list answers each workspace's bound catalogs and creation, as the detail does (Catalogs, Created columns)
    row = next(x for x in _call(w, "admin", "GET", "/api/account/workspaces").json()["workspaces"] if x["id"] == wid)
    assert row["bindings"] == d["bindings"] == [{"catalog": w.fin_cat, "name": "Finance", "access": "read_write"}]
    assert row["created_at"] == d["created_at"] and row["created_by"] == d["created_by"] == w.users["admin"].name
    assert _sql(w, "SELECT privilege FROM cc_catalog_grants WHERE principal = %s AND scope_id = %s",
                (w.users["out"].name, w.fin_ns)) == [("read",)]
    assert _call(w, "out", "GET", f"/api/w/{wid}/summary").status_code == 200
    assert _sql(w, "SELECT actor FROM cc_audit_log WHERE action = 'workspace_create' AND resource_id = %s",
                (wid,)) == [(w.users["admin"].name,)]
    # rename, unbind refused for the runs schema's catalog, archive
    assert _call(w, "admin", "PATCH", f"/api/account/workspaces/{wid}", {"name": "Beta 2"}).json() == {"ok": True}
    assert _call(w, "admin", "DELETE", f"/api/account/workspaces/{wid}/bindings/{w.fin_cat}").status_code == 400
    r = _call(w, "admin", "PATCH", f"/api/account/workspaces/{wid}", {"status": "archived"})
    assert r.status_code == 200 and "replicas" in r.json()
    assert _call(w, "out", "GET", f"/api/w/{wid}/summary").status_code == 404


def test_a_group_id_is_a_valid_grant_principal(w):
    gid = _call(w, "admin", "POST", "/api/account/groups", {"name": "Finance readers"}).json()["id"]
    r = _call(w, "admin", "PUT", "/api/admin/catalog/grants", {"principal": gid, "scope": w.fin_ns, "privilege": "read"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert {"principal": gid, "privilege": "read"} in [
        {k: g[k] for k in ("principal", "privilege")}
        for g in _call(w, "admin", "GET", f"/api/admin/catalog/grants?scope={w.fin_ns}").json()["grants"]]
    r = _call(w, "admin", "PUT", "/api/admin/catalog/grants",
              {"principal": "grp_" + "a" * 16, "scope": w.fin_ns, "privilege": "read"})
    assert r.status_code == 400 and r.json() == {"error": "no such user or group"}
    assert _call(w, "admin", "PUT", "/api/admin/catalog/grants",
                 {"principal": "nobody", "scope": w.fin_ns, "privilege": "read"}).json() == {"error": "no such user"}


def _principal(w, name):
    rows = _sql(w, "SELECT kind, status FROM cc_principals WHERE principal_id = %s", (name,))
    return rows[0] if rows else None


def test_user_create_role_change_and_delete_are_mirrored(w):
    h = _h(w, "admin")
    r = w.c.post("/api/auth/users", json={"username": "carol", "password": "x" * 8 + "A1b2c3d4e5", "role": "viewer"},
                 headers=h)
    assert r.status_code == 200, r.text
    assert _principal(w, "carol") == ("user", "active")
    assert _sql(w, "SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id = 'carol'")[0][0] == 0
    r = w.c.patch("/api/auth/users/carol", json={"role": "operator"}, headers=h)
    assert r.status_code == 200 and r.json()["role"] == "operator"
    assert w.app.state.users.get_user("carol").role == "operator"
    r = w.c.patch("/api/auth/users/carol", json={"active": False}, headers=h)
    assert r.status_code == 200 and r.json()["active"] is False and "replicas" in r.json()
    assert _principal(w, "carol") == ("user", "disabled")
    assert w.c.patch("/api/auth/users/carol", json={"active": True}, headers=h).status_code == 200
    assert _principal(w, "carol") == ("user", "active")
    assert w.c.delete("/api/auth/users/carol", headers=h).json()["ok"] is True
    assert w.app.state.users.get_user("carol") is None and _principal(w, "carol") == ("user", "disabled")
    assert w.c.delete("/api/auth/users/carol", headers=h).status_code == 404
    server._get_db(w.dsn).mirror_users(w.app.state.users)  # a restart's mirror keeps it disabled
    assert _principal(w, "carol") == ("user", "disabled")
    actions = [a for (a,) in _sql(w, "SELECT action FROM cc_audit_log WHERE resource_id = 'carol' ORDER BY id")]
    assert actions == ["user_create", "user_update", "user_update", "user_update", "user_delete"]
    assert w.c.patch("/api/auth/users/carol", json={"active": "no"}, headers=h).status_code == 400
    assert w.c.patch(f"/api/auth/users/{w.users['alice'].name}", json={"role": "admin"},
                     headers=_h(w, "alice")).status_code == 403


def test_reserved_prefixes_are_refused_for_new_users(w):
    for name in ("grp_0123456789abcdef", "sp_x", "asset_x", "ws_x", "ccwt_x", "GRP_upper"):
        r = w.c.post("/api/auth/users", json={"username": name, "password": "x" * 8 + "A1b2c3d4e5", "role": "viewer"},
                     headers=_h(w, "admin"))
        assert r.status_code == 400 and "may not start with" in r.json()["error"], name
        assert w.app.state.users.get_user(name) is None and _principal(w, name) is None


def test_no_audit_row_contains_a_token_secret(w):
    tokens = [_call(w, who, "POST", f"/api/w/{w.ws}/tokens", {"name": "t"}).json()["token"]
              for who in ("alice", "bob", "wsadm")]
    for tok in tokens[:2]:
        assert _call(w, "wsadm", "DELETE", f"/api/w/{w.ws}/tokens/{tok.split('_')[1]}").status_code == 200
    rows = _sql(w, "SELECT action, resource_id, detail FROM cc_audit_log")
    assert sum(1 for a, _r, _d in rows if a == "ws_token_create") == 3
    text = repr(rows)
    for tok in tokens:
        assert tok not in text and _secret(tok) not in text
    import re
    assert not re.search(r"ccwt_[0-9a-f]{16}_", text)


def test_lists_are_capped():
    assert workspace_api._cap(list(range(5000))) == list(range(1000))


def test_an_org_admin_who_is_not_a_member_cannot_mint_a_token_there(w):
    # Rust token_check would refuse it at use (not_member): it is never created, and nothing is audited
    r = _call(w, "admin", "POST", f"/api/w/{w.ws}/tokens", {"name": "x"})
    assert r.status_code == 403 and r.json() == {"error": "not_a_member"}, r.text
    assert _sql(w, "SELECT COUNT(*) FROM cc_workspace_tokens")[0][0] == 0
    assert _sql(w, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'ws_token_create'")[0][0] == 0
    assert _call(w, "admin", "PUT", f"/api/w/{w.ws}/members/{w.users['admin'].name}", {"ws_role": "user"}).status_code == 200
    assert _call(w, "admin", "POST", f"/api/w/{w.ws}/tokens", {"name": "x"}).status_code == 200


def test_a_disable_or_delete_that_cannot_withdraw_access_changes_nothing(w, monkeypatch):
    h = _h(w, "admin")
    name = w.users["alice"].name
    monkeypatch.setattr(wstore, "mirror_users", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    r = w.c.patch(f"/api/auth/users/{name}", json={"active": False}, headers=h)
    assert r.status_code == 503 and "nothing was changed" in r.json()["error"]
    assert w.app.state.users.get_user(name).active is True and _principal(w, name) == ("user", "active")
    r = w.c.delete(f"/api/auth/users/{name}", headers=h)
    assert r.status_code == 503 and w.app.state.users.get_user(name) is not None
    assert _principal(w, name) == ("user", "active")

def test_the_node_summary_counts_only_the_request_workspace_runs(w):
    import uuid
    import psycopg
    with psycopg.connect(w.dsn) as conn:  # a second workspace sharing the Payroll schema
        ws_b = wstore.create_workspace(conn, "Beta", "", [{"catalog": w.fin_cat, "access": "read_write"}], w.fin_ns,
                                       [w.users["alice"].name], [], False, "setup")
        for ws, cost in ((w.ws, 1.0), (w.ws, 2.0), (ws_b, 40.0)):
            rid = uuid.uuid4()
            conn.execute("INSERT INTO cc_runs (run_id, cost_usd) VALUES (%s, %s)", (rid, cost))
            conn.execute("INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by) VALUES (%s, %s, 'test')",
                         (rid, w.fin_ns))
            conn.execute("""INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id)
                            VALUES (%s, %s, %s)""", (rid, ws, w.users["alice"].name))
        store.set_grant(conn, w.users["alice"].name, w.fin_cat, "read", "test")
        conn.commit()
    for ws, runs, usd in ((w.ws, 2, 3.0), (ws_b, 1, 40.0)):
        h = {**_h(w, "alice"), "X-CC-Workspace": ws}
        s = w.c.get(f"/api/catalog/nodes/{w.fin_ns}", headers=h).json()["summary"]
        assert (s["runs"], s["month_usd"]) == (runs, usd), (ws, s)
        s = w.c.get(f"/api/catalog/nodes/{w.fin_cat}", headers=h).json()["summary"]
        assert (s["runs"], s["month_usd"]) == (runs, usd), (ws, s)
    # without a workspace (local mode, R1) every run counts
    with psycopg.connect(w.dsn) as conn:
        s = store.namespace_summary(conn, [w.fin_ns])[w.fin_ns]
    assert (s["runs"], s["month_usd"]) == (3, 43.0)


def test_local_mode_ws_manage_routes_are_admin_only(monkeypatch):
    """Local mode has no workspace admins: managing ws_default (members, every member's tokens) is the admin role's,
    as the local token revoke decides; a viewer or an operator gets 403 and nothing changes."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from _dash import local_client
    with scratch_dsn("cc_wslocal") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn, bind_host="127.0.0.1")
        assert app.state.install_mode == "local"
        users = {r: make_user(app, r) for r in (Role.VIEWER, Role.OPERATOR, Role.ADMIN)}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(u.name, r, True) for r, u in users.items()], complete=False)
            wstore.set_member(conn, "ws_default", users[Role.OPERATOR].name, "user", "setup")
            wstore.set_member(conn, "ws_default", users[Role.VIEWER].name, "viewer", "setup")  # a plain member (local workspaces: membership counts)
            conn.commit()
        c = local_client(app)
        target = users[Role.OPERATOR].name

        def call(role, method, path):
            path = path.replace("{workspace_id}", "ws_default").replace("{principal_id}", target)
            return c.request(method, path, headers=auth(users[role].token),
                             **({"json": {"ws_role": "user"}} if method == "PUT" else {}))

        def members():
            with psycopg.connect(dsn) as conn:
                return sorted(conn.execute("SELECT principal_id, ws_role FROM cc_workspace_members "
                                           "WHERE workspace_id = 'ws_default'").fetchall())

        before = members()
        assert MANAGE_ROUTES
        for role in (Role.VIEWER, Role.OPERATOR):
            for method, path in MANAGE_ROUTES:
                r = call(role, method, path)
                assert r.status_code == 403 and r.json() == {"error": "ws_admin_required"}, (role, method, path)
        assert members() == before
        for method, path in sorted(MANAGE_ROUTES, key=lambda k: k[0] == "DELETE"):  # the delete last
            r = call(Role.ADMIN, method, path)
            if path.endswith("/context-budgets"):  # C3 R3 CT25: a shared-mode setting (the proxy reads it there only)
                assert (r.status_code, r.json()["error"]) == (404, "context_budgets_shared_only"), (method, path)
            elif path.endswith("/responses-policy"):  # C3 R4 RA12 / RA15: the same, a shared-mode setting
                assert (r.status_code, r.json()["error"]) == (404, "responses_policy_shared_only"), (method, path)
            else:
                assert r.status_code == 200, (method, path)


# ── C3 R3 final fix wave: group edits keep mapped access correct ─────────────────────────────────────────────────

def _mapped_group(w, name="Mapped"):
    """A hand-made group mapped onto a new workspace (ws_role user): `(group, workspace)`."""
    import psycopg
    from context_compiler import idp_store as ids
    gid = _call(w, "admin", "POST", "/api/account/groups", {"name": name}).json()["id"]
    with psycopg.connect(w.dsn) as conn:
        wid = wstore.create_workspace(conn, name + " WS", "", [], None, [], [], False, "setup")
        ids.set_group_mapping(conn, gid, wid, "user", "setup")
        conn.commit()
    return gid, wid


def _membership(w, wid, pid):
    return _sql(w, "SELECT ws_role, added_by FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s",
                (wid, pid))


def test_hand_group_member_edits_recompute_mapped_access(w):
    gid, wid = _mapped_group(w)
    out_ = w.users["out"].name
    r = _call(w, "admin", "PUT", f"/api/account/groups/{gid}/members/{out_}", {})
    assert r.status_code == 200, r.text
    assert _membership(w, wid, out_) == [("operator", "mapping:" + gid)]  # granted in the same transaction
    epoch = _sql(w, "SELECT epoch FROM cc_auth_meta")[0][0]
    r = _call(w, "admin", "DELETE", f"/api/account/groups/{gid}/members/{out_}")
    assert r.status_code == 200 and r.json()["replicas"]["pending"] == 0, r.text
    assert _membership(w, wid, out_) == []
    assert _sql(w, "SELECT epoch FROM cc_auth_meta")[0][0] > epoch


def test_a_mapped_group_can_be_deleted_and_its_grants_go(w):
    gid, wid = _mapped_group(w, "Doomed")
    out_ = w.users["out"].name
    assert _call(w, "admin", "PUT", f"/api/account/groups/{gid}/members/{out_}", {}).status_code == 200
    assert _membership(w, wid, out_)
    r = _call(w, "admin", "DELETE", f"/api/account/groups/{gid}")
    assert r.status_code == 200, r.text
    assert _membership(w, wid, out_) == []
    assert _sql(w, "SELECT COUNT(*) FROM cc_group_mappings WHERE group_id = %s", (gid,))[0][0] == 0
    assert _principal(w, gid) is None


def test_idp_groups_cannot_be_edited_by_hand(w):
    gid = "grp_" + "a" * 16
    _sql_write = __import__("psycopg").connect(w.dsn)
    with _sql_write as conn:
        conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, source, external_id, created_by)
                        VALUES (%s, 'group', 'Entra group', 'entra', 'ext-g', 'scim')""", (gid,))
        conn.commit()
    out_ = w.users["out"].name
    r = _call(w, "admin", "PUT", f"/api/account/groups/{gid}/members/{out_}", {})
    assert r.status_code == 409 and r.json()["error"] == "idp_owned_group", r.text
    r = _call(w, "admin", "DELETE", f"/api/account/groups/{gid}/members/{out_}")
    assert r.status_code == 409 and r.json()["error"] == "idp_owned_group", r.text
    assert _sql(w, "SELECT COUNT(*) FROM cc_group_members WHERE group_id = %s", (gid,))[0][0] == 0
