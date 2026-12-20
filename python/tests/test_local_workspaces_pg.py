"""Local mode with the workspace hierarchy on (CC_LOCAL_WORKSPACES, default on), phase L1: membership upgrade, scope
decisions on the shared path with one organization, the account class, the routes that are enabled, the last-admin and
default-workspace protections, and what the flag off restores. Scratch Postgres only (never ccdb)."""
from __future__ import annotations

import json

import psycopg
import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

import _gate_matrix as gm  # noqa: E402
import _local_ws_world as lw  # noqa: E402
from context_compiler import catalog_store, workspace_store  # noqa: E402
from context_compiler.dashboard import scope  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    """The machine's CC_METRICS_DSN points at the real database: no test here may reach it."""
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def dsn():
    with scratch_dsn("cc_lw") as d:
        yield d


@pytest.fixture
def world(monkeypatch, dsn):
    return lw.make_world(monkeypatch, dsn)


def _members(dsn, ws="ws_default"):
    return dict(lw.sql(dsn, "SELECT principal_id, ws_role FROM cc_workspace_members WHERE workspace_id = %s", (ws,)))


def _new_ws(w, name, **body):
    r = w.client.post("/api/account/workspaces", headers=w.h(w.admin), json={"name": name, **body})
    assert r.status_code == 200, r.text
    return r.json()["id"]


# --- (6) the membership upgrade ---------------------------------------------------------------------------------------

def _live_shape(dsn):
    """What the live database looks like: ws_default made by the R2 migration with `admin` only an operator member,
    a token, and more accounts that exist as principals but are not members."""
    lw.prepare(dsn)
    accounts = [("admin", "admin", True, 5.0), ("ada", "admin", True, 1.0), ("op1", "operator", True, 6.0),
                ("view1", "viewer", True, 7.0), ("cust1", "custodian", True, 8.0), ("gone", "viewer", False, 9.0)]
    with psycopg.connect(dsn) as conn:
        catalog_store.apply_r2_migration(conn, [("admin", "admin", True)])
        workspace_store.mirror_users(conn, [(u, r, a) for u, r, a, _c in accounts], complete=False)
        tok = workspace_store.create_token(conn, "ws_default", "admin", "ci", 30, workspace_store.get_settings(conn))
        conn.commit()
    return accounts, tok


def _state(dsn):
    return (lw.sql(dsn, "SELECT workspace_id, principal_id, ws_role, added_at FROM cc_workspace_members ORDER BY 1, 2"),
            lw.sql(dsn, "SELECT token_id, principal_id, revoked_at FROM cc_workspace_tokens ORDER BY 1"))


def test_the_upgrade_adds_every_active_account_makes_the_oldest_admin_a_workspace_admin_and_is_idempotent(dsn):
    accounts, tok = _live_shape(dsn)
    before_tokens = lw.sql(dsn, "SELECT token_id, principal_id, revoked_at, expires_at FROM cc_workspace_tokens")
    assert _members(dsn) == {"admin": "operator"}
    with psycopg.connect(dsn) as conn:
        first = workspace_store.local_workspaces_upgrade(conn, accounts)
        conn.commit()
    assert first["first"] is True and first["admin"] == "ada"  # the oldest admin account
    assert sorted(first["added"]) == ["ada", "cust1", "op1", "view1"]
    assert _members(dsn) == {"admin": "operator", "ada": "admin", "op1": "operator", "view1": "viewer", "cust1": "viewer"}
    assert "gone" not in _members(dsn)  # a disabled account is not added
    assert lw.sql(dsn, "SELECT token_id, principal_id, revoked_at, expires_at FROM cc_workspace_tokens") == before_tokens  # untouched
    snapshot = _state(dsn)
    with psycopg.connect(dsn) as conn:
        second = workspace_store.local_workspaces_upgrade(conn, accounts)
        conn.commit()
    assert second == {"added": [], "admin": None, "first": False}
    assert _state(dsn) == snapshot  # a second run changes nothing, not even a timestamp


def test_an_existing_workspace_admin_is_kept_and_nobody_is_promoted_over_it(dsn):
    accounts, _tok = _live_shape(dsn)
    with psycopg.connect(dsn) as conn:
        workspace_store.set_member(conn, "ws_default", "op1", "admin", "setup")
        out = workspace_store.local_workspaces_upgrade(conn, accounts)
        conn.commit()
    assert out["admin"] is None and _members(dsn)["op1"] == "admin" and _members(dsn)["ada"] == "operator"


def test_a_membership_removed_on_purpose_stays_removed_after_the_first_run(dsn):
    accounts, _tok = _live_shape(dsn)
    with psycopg.connect(dsn) as conn:
        workspace_store.local_workspaces_upgrade(conn, accounts)
        ws = workspace_store.create_workspace(conn, "Elsewhere", "", [], None, ["view1"], [], False, "setup")
        workspace_store.remove_member(conn, "ws_default", "view1", "setup")  # moved to its own workspace on purpose
        out = workspace_store.local_workspaces_upgrade(conn, accounts)  # the next start
        conn.commit()
    assert "view1" not in _members(dsn) and out["added"] == []
    assert "view1" in _members(dsn, ws)


def test_a_new_account_with_no_workspace_at_all_is_picked_up_by_the_next_start(dsn):
    accounts, _tok = _live_shape(dsn)
    with psycopg.connect(dsn) as conn:
        workspace_store.local_workspaces_upgrade(conn, accounts)
        workspace_store.mirror_users(conn, [("late", "viewer", True)], complete=False)  # made outside the dashboard
        out = workspace_store.local_workspaces_upgrade(conn, accounts + [("late", "viewer", True, 10.0)])
        conn.commit()
    assert out["added"] == ["late"] and _members(dsn)["late"] == "viewer"


def test_without_ws_default_the_upgrade_does_nothing(dsn):
    lw.prepare(dsn)
    with psycopg.connect(dsn) as conn:
        out = workspace_store.local_workspaces_upgrade(conn, [("admin", "admin", True, 1.0)])
        conn.commit()
    assert out == {"added": [], "admin": None, "first": False}


def test_startup_runs_the_upgrade_once_and_records_it_in_the_audit_log(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    rows = lw.sql(dsn, "SELECT detail FROM cc_audit_log WHERE action = 'local_workspaces_upgrade'")
    assert len(rows) == 1, rows  # the first start
    assert "workspace_admin=admin" in rows[0][0]  # the store's oldest admin account
    assert _members(dsn)["admin"] == "admin" and w.admin.name in _members(dsn)
    lw.make_app(monkeypatch, dsn)  # a restart
    assert len(lw.sql(dsn, "SELECT detail FROM cc_audit_log WHERE action = 'local_workspaces_upgrade'")) == 1
    assert _members(dsn)["admin"] == "admin"


def test_a_new_account_made_on_the_users_page_joins_ws_default(world, dsn):
    r = world.client.post("/api/auth/users", headers=world.h(world.admin),
                          json={"username": "newbie", "password": "a-long-enough-password-1", "role": "viewer"})
    assert r.status_code == 200, r.text
    assert _members(dsn)["newbie"] == "viewer"
    # the member can read their workspace list
    from context_compiler.dashboard.auth import create_token
    tok = create_token("newbie", "viewer")
    got = world.client.get("/api/workspaces", headers={"Authorization": "Bearer " + tok})
    assert [x["id"] for x in got.json()["workspaces"]] == ["ws_default"]


# --- (4)/(7)/(8) scope decisions, last admin, cross-workspace -------------------------------------------------------------

def test_first_load_for_the_admin_shows_ws_default_and_no_refusal_on_the_legacy_pages(monkeypatch, dsn):
    on = lw.make_world(monkeypatch, dsn)
    got = on.client.get("/api/workspaces", headers=on.h(on.admin)).json()["workspaces"]
    assert [(x["id"], x["ws_role"]) for x in got] == [("ws_default", "admin")]
    legacy = ["/api/runs", "/api/runs/stale", "/api/runs/running", "/api/catalog/context", "/api/catalog/tree",
              "/api/monitor/options", "/api/monitor/org", "/api/monitor/alerts", "/api/monitor/insights",
              "/api/settings/instance", "/api/settings/readiness", "/api/settings/evaluation", "/api/settings/protection",
              "/api/overview", "/api/stats", "/api/guard/summary", "/api/auth/users", "/api/audit", "/api/users",
              "/api/sessions", "/api/guard/events", "/api/llm-usage", "/api/clients"]
    got_on = {p: on.client.get(p, headers=on.h(on.admin)).status_code for p in legacy}
    off_app = lw.make_app(monkeypatch, dsn, flag="off")
    off = lw.remote_client(off_app)
    got_off = {p: off.get(p, headers=on.h(on.admin)).status_code for p in legacy}
    assert got_on == got_off, {p: (got_off[p], got_on[p]) for p in legacy if got_on[p] != got_off[p]}
    assert all(code not in (403, 404) for code in got_on.values()), got_on


def test_a_member_works_in_their_workspace_and_a_non_member_is_refused_with_the_same_answer_as_an_unknown_one(world, dsn):
    ws_b = _new_ws(world, "Beta")
    op = lw.account(world.app, dsn, Role.OPERATOR, member="operator")
    loner = lw.account(world.app, dsn, Role.OPERATOR)  # a mirrored account that is a member of nothing
    c = world.client
    assert c.get("/api/overview", headers=world.h(op)).status_code == 200
    assert c.get("/api/w/ws_default/summary", headers=world.h(op)).status_code == 200
    # a workspace the account is not in, and one that does not exist, answer identically
    refused = c.get(f"/api/w/{ws_b}/summary", headers=world.h(op))
    missing = c.get("/api/w/ws_nope/summary", headers=world.h(op))
    assert (refused.status_code, refused.json()) == (missing.status_code, missing.json()) == (404, {"error": "workspace_not_found"})
    h_b = world.h(op, **{"X-CC-Workspace": ws_b})
    assert c.get("/api/overview", headers=h_b).json() == {"error": "workspace_not_found"}
    assert c.get("/api/overview", headers=world.h(op, **{"X-CC-Workspace": "ws_nope"})).json() == {"error": "workspace_not_found"}
    # an account that is in no workspace reaches none, ws_default included
    assert c.get("/api/overview", headers=world.h(loner)).status_code == 404
    assert c.get("/api/runs/00000000-0000-4000-8000-000000000001", headers=world.h(loner)).json() == {"error": "run not found"}
    # the dashboard admin role is the org admin: every workspace
    assert c.get(f"/api/w/{ws_b}/summary", headers=world.h(world.admin)).status_code == 200
    assert c.get("/api/overview", headers=world.h(world.admin, **{"X-CC-Workspace": ws_b})).status_code == 200
    ids = [x["id"] for x in c.get("/api/workspaces", headers=world.h(world.admin)).json()["workspaces"]]
    assert sorted(ids) == sorted(["ws_default", ws_b])
    assert [x["id"] for x in c.get("/api/workspaces", headers=world.h(op)).json()["workspaces"]] == ["ws_default"]


def _make_admin_of(dsn, ws, user):
    """A stored workspace-admin row for an account whose org role is below admin: the API refuses to write one (Rust's
    cap, 422 above_org_role), but a row from before the cap, or a delegation, still means workspace admin to the guard."""
    with psycopg.connect(dsn) as conn:
        workspace_store.set_member(conn, ws, user.name, "admin", "setup")
        conn.commit()


def test_a_workspace_admin_of_a_is_refused_on_b_and_admin_of_b_is_allowed(world, dsn):
    ws_a, ws_b = _new_ws(world, "Alpha"), _new_ws(world, "Beta")
    boss = lw.account(world.app, dsn, Role.OPERATOR)
    mate = lw.account(world.app, dsn, Role.OPERATOR)
    c = world.client
    _make_admin_of(dsn, ws_a, boss)
    assert c.put(f"/api/w/{ws_b}/members/{mate.name}", headers=world.h(world.admin), json={"ws_role": "operator"}).status_code == 200
    assert c.put(f"/api/w/{ws_a}/members/{mate.name}", headers=world.h(boss), json={"ws_role": "operator"}).status_code == 200
    # the org role still caps what a workspace admin may hand out
    r = c.put(f"/api/w/{ws_a}/members/{mate.name}", headers=world.h(boss), json={"ws_role": "admin"})
    assert (r.status_code, r.json()["error"]) == (422, "above_org_role")
    # admin of A on B: not a member of B (404, as an unknown workspace) ...
    r = c.put(f"/api/w/{ws_b}/members/{boss.name}", headers=world.h(boss), json={"ws_role": "operator"})
    assert (r.status_code, r.json()) == (404, {"error": "workspace_not_found"})
    # ... and as a plain member of B, refused as not an admin
    assert c.put(f"/api/w/{ws_b}/members/{boss.name}", headers=world.h(world.admin), json={"ws_role": "operator"}).status_code == 200
    r = c.put(f"/api/w/{ws_b}/members/{mate.name}", headers=world.h(boss), json={"ws_role": "viewer"})
    assert (r.status_code, r.json()["error"]) == (403, "ws_admin_required")
    assert _members(dsn, ws_b)[mate.name] == "operator"
    for method, path, body in (("PUT", f"/api/w/{ws_b}/context-budgets", {}), ("POST", f"/api/w/{ws_b}/applications", {}),
                               ("POST", f"/api/account/workspaces/{ws_b}/transfer-ownership", {"to_principal": boss.name})):
        assert c.request(method, path, headers=world.h(boss), json=body).status_code == 403, path
    # the organization-level console is the admin role's, whatever the workspace role
    assert c.get("/api/account/workspaces", headers=world.h(boss)).status_code == 403
    # and admin of B is allowed on B
    _make_admin_of(dsn, ws_b, boss)
    assert c.put(f"/api/w/{ws_b}/members/{mate.name}", headers=world.h(boss), json={"ws_role": "viewer"}).status_code == 200


def test_the_last_workspace_admin_cannot_be_removed_or_demoted_and_ownership_can_be_transferred(world, dsn):
    ws = _new_ws(world, "Gamma")
    owner = lw.account(world.app, dsn, Role.ADMIN)
    heir = lw.account(world.app, dsn, Role.ADMIN)
    c, h = world.client, world.h
    for u, role in ((owner, "admin"), (heir, "operator")):
        assert c.put(f"/api/w/{ws}/members/{u.name}", headers=h(world.admin), json={"ws_role": role}).status_code == 200
    r = c.delete(f"/api/w/{ws}/members/{owner.name}", headers=h(owner))
    assert (r.status_code, r.json()["error"]) == (409, "last_workspace_admin")
    r = c.put(f"/api/w/{ws}/members/{owner.name}", headers=h(owner), json={"ws_role": "operator"})
    assert (r.status_code, r.json()["error"]) == (409, "last_workspace_admin")
    r = c.post(f"/api/account/workspaces/{ws}/transfer-ownership", headers=h(owner), json={"to_principal": heir.name})
    assert r.status_code == 200, r.text
    assert _members(dsn, ws)[heir.name] == "admin" and _members(dsn, ws)[owner.name] == "operator"
    # ws_default: after the upgrade the oldest admin account is a real workspace admin, and the last one is protected
    only = [m for m, role in _members(dsn).items() if role == "admin"]
    assert len(only) == 1, only
    r = c.delete(f"/api/w/ws_default/members/{only[0]}", headers=h(world.admin))
    assert (r.status_code, r.json()["error"]) == (409, "last_workspace_admin")


def test_ws_default_can_never_be_archived_or_deleted(world, dsn):
    c, h = world.client, world.h
    r = c.patch("/api/account/workspaces/ws_default", headers=h(world.admin), json={"status": "archived"})
    assert r.status_code == 400 and "default workspace" in r.json()["error"]
    r = c.request("DELETE", "/api/account/workspaces/ws_default", headers=h(world.admin), json={"confirm": "Default"})
    assert r.status_code in (403, 409, 422) and r.status_code != 200, r.text
    assert lw.sql(dsn, "SELECT status FROM cc_workspaces WHERE workspace_id = 'ws_default'") == [("active",)]


# --- (3) the account class in local ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("flag_off", [False, True], ids=["workspaces_on", "workspaces_off"])
def test_every_account_class_route_is_the_admin_roles_in_local_mode(monkeypatch, dsn, flag_off):
    lw.prepare(dsn)
    with psycopg.connect(dsn) as conn:
        catalog_store.apply_r2_migration(conn, [(gm.username(c), r, True) for c, r in gm.ACCOUNTS.items()])
        conn.commit()
    from context_compiler.dashboard import server
    db = server._get_db(dsn)
    app = gm.build_app("local", db, local_off=flag_off)
    account_routes = {k for k in gm.routes() if scope.scope_class(k) == scope.ACCOUNT}
    assert len(account_routes) > 60
    got = gm.compute(app, "local", only=account_routes)
    for label, row in got.items():
        assert row["admin"].startswith("200"), (label, row["admin"])
        for cred in ("operator", "viewer", "custodian", "wsadmin", "pusher"):
            assert row[cred].startswith("403"), (label, cred, row[cred])
        assert row["anonymous"].startswith("401")


# --- (5) the routes that are enabled ----------------------------------------------------------------------------------------

def test_departments_workspaces_and_delegations_work_in_local_mode(world, dsn):
    c, h, a = world.client, world.h, world.admin
    dep = c.post("/api/account/departments", headers=h(a), json={"name": "Engineering"})
    assert dep.status_code == 200, dep.text
    dep_id = dep.json()["id"]
    r = c.patch(f"/api/account/departments/{dep_id}", headers=h(a), json={"description": "builds things", "expected_version": 1})
    assert r.status_code == 200, r.text
    names = [d["name"] for d in c.get("/api/account/departments", headers=h(a)).json()["departments"]]
    assert sorted(names) == ["Engineering", "General"]
    ws = _new_ws(world, "Platform")
    assert c.get(f"/api/w/{ws}/department", headers=h(a)).status_code == 200
    got = c.get(f"/api/account/workspaces/{ws}", headers=h(a)).json()
    v = c.put(f"/api/account/workspaces/{ws}/department", headers=h(a),
              json={"department_id": dep_id, "expected_version": got["department_version"]})
    assert v.status_code == 200, v.text
    assert c.get(f"/api/w/{ws}/department", headers=h(a)).json()["department_id"] == dep_id
    # a delegated department admin
    lead = lw.account(world.app, dsn, Role.VIEWER, member="viewer")
    d = c.post("/api/account/delegations", headers=h(a),
               json={"scope_kind": "department", "scope_id": dep_id, "principal_id": lead.name, "role": "department_admin"})
    assert d.status_code == 200, d.text
    mine = c.get("/api/account/me/scopes", headers=h(lead)).json()
    assert mine["department_admin"] == [dep_id]
    assert [x["delegation_id"] for x in c.get("/api/account/delegations", headers=h(a)).json()["delegations"]]
    # the delegate sees their department's workspace list through the delegated path, not the whole console
    assert c.get("/api/account/workspaces", headers=h(lead)).status_code == 403
    assert c.post("/api/account/departments", headers=h(lead), json={"name": "Nope"}).status_code == 403


def test_access_roles_reports_and_reviews_answer_in_local_mode(world, dsn):
    c, h, a = world.client, world.h, world.admin
    for path in ("/api/account/access-reviews", "/api/account/custom-roles", "/api/account/role-assignments",
                 "/api/account/access-report", "/api/account/access-history", "/api/account/roles",
                 f"/api/account/users/{a.name}/access", "/api/account/principals", "/api/account/groups"):
        r = c.get(path, headers=h(a))
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    viewer = lw.account(world.app, dsn, Role.VIEWER, member="viewer")
    assert c.get("/api/account/custom-roles", headers=h(viewer)).status_code == 403
    assert c.get("/api/account/access-report", headers=h(viewer)).status_code == 403


def test_custom_roles_and_role_assignments_can_be_written_in_local_mode(world, dsn):
    c, h, a = world.client, world.h, world.admin
    made = c.post("/api/account/custom-roles", headers=h(a),
                  json={"name": "Workspace reader", "description": "", "level": "workspace", "actions": ["read"]})
    assert made.status_code == 201, made.text
    role_id = made.json()["role"]["id"]
    who = lw.account(world.app, dsn, Role.VIEWER, member="viewer")
    ws = _new_ws(world, "Roles")
    got = c.post("/api/account/role-assignments", headers=h(a),
                 json={"role_id": role_id, "principal_id": who.name, "node_kind": "workspace", "node_id": ws})
    assert got.status_code in (200, 201), got.text
    listed = c.get("/api/account/role-assignments", headers=h(a)).json()["assignments"]
    assert [x["principal_id"] if "principal_id" in x else x.get("principal") for x in listed] == [who.name]
    assert c.delete(f"/api/account/role-assignments/{listed[0]['id']}", headers=h(a)).status_code == 200
    assert c.delete(f"/api/account/custom-roles/{role_id}", headers=h(a)).status_code == 200


def test_a_database_without_the_hierarchy_keeps_the_single_implicit_workspace(dsn):
    """No catalog tables (the dashboard never ran its schema step): nothing to decide on, so today's local answers; any
    other failure of the read is still a denial."""
    import contextlib

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            with psycopg.connect(dsn) as conn:
                yield conn

    class Db:
        _pool = Pool()

    app = gm.build_app("local", Db())
    c = gm.client(app, "local")
    tk = gm.tokens()
    h = {"Authorization": "Bearer " + tk["viewer"]}
    assert c.get("/api/overview", headers=h).status_code == 200  # ws_default, as before
    assert c.get("/api/overview", headers={**h, "X-CC-Workspace": "ws_other"}).status_code == 404
    assert c.put("/api/w/ws_default/members/x1", headers={"Authorization": "Bearer " + tk["admin"]}, json={}).status_code == 200


def test_an_unreadable_hierarchy_is_a_denial_not_an_open_door(dsn, monkeypatch):
    from context_compiler.dashboard import server
    lw.prepare(dsn)
    db = server._get_db(dsn)

    def boom(self, conn):
        raise RuntimeError("catalog unreadable")
    monkeypatch.setattr(catalog_store.SnapshotCache, "get", boom)
    app = gm.build_app("local", db)
    c = gm.client(app, "local")
    r = c.get("/api/overview", headers={"Authorization": "Bearer " + gm.tokens()["admin"]})
    assert (r.status_code, r.json()["error"]) == (503, "scope_unavailable")


def test_what_stays_shared_only_says_why(world):
    c, h, a = world.client, world.h, world.admin
    reasons = {"/api/account/identity/settings": "needs_identity_provider",
               "/api/account/identity/saml": "needs_identity_provider",
               "/api/account/identity/break-glass": "needs_identity_provider",
               "/api/account/identity/workload-mappings": "needs_identity_provider",
               "/api/account/connectors": "needs_hosted_control_plane",
               "/api/account/gateways": "needs_hosted_control_plane",
               "/api/account/capmesh": "needs_hosted_control_plane",
               "/api/account/mcp-servers": "needs_hosted_control_plane",
               "/api/account/a2a-agents": "needs_hosted_control_plane"}
    for path, code in reasons.items():
        r = c.get(path, headers=h(a))
        assert r.status_code == 404, (path, r.status_code, r.text[:200])
        body = r.json()
        assert body.get("code") == code and body.get("reason"), (path, body)


# --- the flag off ---------------------------------------------------------------------------------------------------------------

def test_with_the_flag_off_local_mode_is_the_single_implicit_workspace(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn, flag="off")
    c, h, a = w.client, w.h, w.admin
    assert c.get("/api/catalog/context", headers=h(a)).json()["workspace_ui"] is False
    assert lw.sql(dsn, "SELECT count(*) FROM cc_audit_log WHERE action = 'local_workspaces_upgrade'") == [(0,)]  # no upgrade
    ws = _new_ws(w, "Delta")  # the Account console route itself has no mode guard (as before)
    assert c.get(f"/api/w/{ws}/summary", headers=h(a)).json() == {"error": "workspace_not_found"}  # but no other workspace is reachable
    assert c.get("/api/overview", headers=h(a, **{"X-CC-Workspace": ws})).status_code == 404
    assert c.get("/api/w/ws_default/summary", headers=h(a)).status_code == 200
    for path in ("/api/account/departments", "/api/account/delegations", "/api/account/me/scopes", "/api/account/access-reviews",
                 "/api/account/custom-roles", "/api/account/access-report", "/api/account/roles"):
        r = c.get(path, headers=h(a))
        assert r.status_code == 404, (path, r.status_code)
    r = c.get("/api/account/departments", headers=h(a)).json()
    assert r["error"] == "department_shared_mode_required" and r["code"] == "workspaces_switched_off"
    viewer = lw.account(w.app, dsn, Role.VIEWER)  # a viewer who is a member of nothing still reads ws_default
    assert c.get("/api/overview", headers=h(viewer)).status_code == 200
