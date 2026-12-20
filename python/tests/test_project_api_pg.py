"""Project API (C3 v3 scopes part 1, Task 6; spec 2026-10-20 section 6) on a scratch Postgres database, shared mode:
the seven `/api/w/{workspace}/projects...` routes are in both route tables; a member lists the projects Rust lets them
enter (their own personal project is created on first use); only workspace admins create projects and manage members and
catalogs; a foreign, private or unknown project is one 404; personal projects are not editable; every write is audited."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import project_store as pstore  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WS_MANAGE, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

PROJECT_ROUTES = sorted(k for k in ROUTE_SCOPES if "/projects" in k[1])


@pytest.fixture
def w(monkeypatch):
    """ws_a (bound to Finance) with bob and carol (users) and wsadm (ws admin); ws_b (bound to Support) with wsadm2;
    `team` in ws_a with member bob and catalog Finance; carol's personal project; `team_b` in ws_b; `stray` is a catalog
    ws_a does not bind; out is in no workspace; admin is the org admin."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_prjapi") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin = store.create_catalog(conn, "Finance", "setup")
            fin_ns = store.create_namespace(conn, fin, "Payroll", "setup")
            sup = store.create_catalog(conn, "Support", "setup")
            sup_ns = store.create_namespace(conn, sup, "Tier1", "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"bob": Role.OPERATOR, "carol": Role.VIEWER, "wsadm": Role.VIEWER, "wsadm2": Role.VIEWER,
                 "out": Role.VIEWER, "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        nm = {n: u.name for n, u in users.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(nm[n], r, True) for n, r in roles.items()], complete=False)
            ws_a = wstore.create_workspace(conn, "Alpha", "", [{"catalog": fin, "access": "read_write"}], fin_ns,
                                           [nm["bob"], nm["carol"]], [nm["wsadm"]], False, "setup")
            ws_b = wstore.create_workspace(conn, "Beta", "", [{"catalog": sup, "access": "read_write"}], sup_ns,
                                           [], [nm["wsadm2"]], False, "setup")
            team = pstore.create_project(conn, ws_a, "Close", [nm["bob"]], [fin], "setup")
            team_b = pstore.create_project(conn, ws_b, "Queue", [nm["wsadm2"]], [sup], "setup")
            carol_personal = pstore.personal_project(conn, ws_a, nm["carol"])
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, nm=nm, ws=ws_a, ws_b=ws_b, fin=fin, sup=sup,
                              team=team, team_b=team_b, carol_personal=carol_personal, c=remote_client(app))


def _call(w, who, method, path, body=None):
    kw = {"headers": auth(w.users[who].token)}
    if body is not None:
        kw["json"] = body
    return w.c.request(method, path, **kw)


def _sql(w, q, args=()):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return conn.execute(q, args).fetchall()


def _audit(w, action):
    return [(a, r, d) for a, r, d in _sql(w, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s "
                                             "ORDER BY id", (action,))]


def test_the_project_routes_are_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    assert len(PROJECT_ROUTES) == 7 and set(PROJECT_ROUTES) <= served
    assert all(ROUTE_PERMISSIONS[k] == "read" for k in PROJECT_ROUTES)
    manage = {k for k in PROJECT_ROUTES if ROUTE_SCOPES[k] == WS_MANAGE}
    assert manage == {k for k in PROJECT_ROUTES if k[0] != "GET"} - set()
    assert {k for k in PROJECT_ROUTES if ROUTE_SCOPES[k] == WS_MEMBER} == {k for k in PROJECT_ROUTES if k[0] == "GET"}


def test_a_member_lists_own_personal_and_team_projects(w):
    r = _call(w, "bob", "GET", f"/api/w/{w.ws}/projects")
    assert r.status_code == 200
    assert sorted(p["kind"] for p in r.json()["projects"]) == ["personal", "team"]
    assert all(p["workspace"] == w.ws for p in r.json()["projects"])
    # the personal project was created by that first listing and is the caller's alone
    assert _sql(w, "SELECT COUNT(*) FROM cc_projects WHERE kind = 'personal' AND owner_id = %s",
                (w.nm["bob"],))[0][0] == 1
    # carol is in no team project: only her own personal one; the other workspace's projects never show
    carol = _call(w, "carol", "GET", f"/api/w/{w.ws}/projects").json()["projects"]
    assert [(p["kind"], p["id"]) for p in carol] == [("personal", w.carol_personal)]


def test_a_non_member_of_the_workspace_gets_workspace_not_found(w):
    r = _call(w, "out", "GET", f"/api/w/{w.ws}/projects")
    assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}


def test_only_a_workspace_admin_creates_projects(w):
    path = f"/api/w/{w.ws}/projects"
    assert _call(w, "carol", "POST", path, {"name": "X"}).status_code == 403
    r = _call(w, "wsadm", "POST", path, {"name": "X", "catalogs": [w.fin], "members": [w.nm["carol"]]})
    assert r.status_code == 201 and r.json()["id"].startswith("prj_")
    pid = r.json()["id"]
    one = _call(w, "carol", "GET", f"{path}/{pid}")
    assert one.status_code == 200
    assert one.json()["members"] == [w.nm["carol"]] and one.json()["catalogs"] == [w.fin]
    assert _call(w, "admin", "POST", path, {"name": "Y"}).status_code == 201  # an org admin may
    assert [a for a in _audit(w, "project_created")][0][1] == pid


def test_creating_with_a_duplicate_name_or_a_bad_catalog_or_body(w):
    path = f"/api/w/{w.ws}/projects"
    r = _call(w, "wsadm", "POST", path, {"name": "Close"})
    assert r.status_code == 409 and r.json() == {"error": "name_taken"}
    r = _call(w, "wsadm", "POST", path, {"name": "Z", "catalogs": [w.sup]})
    assert r.status_code == 400 and r.json() == {"error": "catalog_not_bound"}
    assert _call(w, "wsadm", "POST", path, {"name": ""}).status_code == 400
    assert _call(w, "wsadm", "POST", path, {"name": "N", "members": "bob"}).status_code == 400
    assert _call(w, "wsadm", "POST", path, {"name": "N", "members": ["nobody-here"]}).status_code == 400
    assert _sql(w, "SELECT COUNT(*) FROM cc_projects WHERE name IN ('Z', 'N')")[0][0] == 0  # nothing half-created
    assert _audit(w, "project_created") == []


def test_a_foreign_or_private_or_unknown_project_is_not_found(w):
    base = f"/api/w/{w.ws}/projects"
    for pid in (w.team_b, w.carol_personal, "prj_0000000000000000", "not-a-project"):
        r = _call(w, "bob", "GET", f"{base}/{pid}")
        assert r.status_code == 404 and r.json() == {"error": "project_not_found"}, pid
    # a team project the caller is not a member of looks the same
    r = _call(w, "carol", "GET", f"{base}/{w.team}")
    assert r.status_code == 404 and r.json() == {"error": "project_not_found"}
    # a project of another workspace is not found through this workspace even for its admin
    r = _call(w, "wsadm", "GET", f"{base}/{w.team_b}")
    assert r.status_code == 404 and r.json() == {"error": "project_not_found"}
    ok = _call(w, "bob", "GET", f"{base}/{w.team}")
    assert ok.status_code == 200 and ok.json()["name"] == "Close" and ok.json()["runs"] == 0


def test_writes_on_a_foreign_project_are_not_found(w):
    base = f"/api/w/{w.ws}/projects/{w.team_b}"
    for method, tail in (("PUT", f"/members/{w.nm['bob']}"), ("DELETE", f"/members/{w.nm['bob']}"),
                         ("PUT", f"/catalogs/{w.fin}"), ("DELETE", f"/catalogs/{w.fin}")):
        r = _call(w, "wsadm", method, base + tail, {} if method == "PUT" else None)
        assert r.status_code == 404 and r.json() == {"error": "project_not_found"}, (method, tail)
    assert _audit(w, "project_member_set") == []


def test_personal_projects_are_not_editable(w):
    base = f"/api/w/{w.ws}/projects/{w.carol_personal}"
    for method, tail in (("PUT", f"/members/{w.nm['bob']}"), ("DELETE", f"/members/{w.nm['bob']}"),
                         ("PUT", f"/catalogs/{w.fin}"), ("DELETE", f"/catalogs/{w.fin}")):
        r = _call(w, "wsadm", method, base + tail, {} if method == "PUT" else None)
        assert r.status_code == 400 and r.json() == {"error": "personal_project"}, (method, tail)
    assert _sql(w, "SELECT COUNT(*) FROM cc_project_members WHERE project_id = %s", (w.carol_personal,))[0][0] == 0


def test_members_and_catalogs_happy_paths_are_audited(w):
    base = f"/api/w/{w.ws}/projects/{w.team}"
    carol = w.nm["carol"]
    assert _call(w, "carol", "GET", base).status_code == 404
    assert _call(w, "wsadm", "PUT", f"{base}/members/{carol}", {}).json() == {"ok": True}
    assert _call(w, "carol", "GET", base).status_code == 200  # the snapshot moved: carol is in now
    assert _call(w, "wsadm", "DELETE", f"{base}/members/{carol}").json() == {"ok": True}
    assert _call(w, "carol", "GET", base).status_code == 404
    assert _call(w, "carol", "PUT", f"{base}/members/{carol}", {}).status_code == 403  # plain member cannot
    # catalogs
    assert _call(w, "wsadm", "DELETE", f"{base}/catalogs/{w.fin}").json() == {"ok": True}
    assert _call(w, "bob", "GET", base).json()["catalogs"] == []
    assert _call(w, "wsadm", "PUT", f"{base}/catalogs/{w.fin}", {}).json() == {"ok": True}
    assert _call(w, "bob", "GET", base).json()["catalogs"] == [w.fin]
    r = _call(w, "wsadm", "PUT", f"{base}/catalogs/{w.sup}", {})
    assert r.status_code == 400 and r.json() == {"error": "catalog_not_bound"}
    assert _call(w, "wsadm", "PUT", f"{base}/members/bad%20id", {}).status_code in (400, 404)
    wsadm = w.nm["wsadm"]
    assert _audit(w, "project_member_set") == [(wsadm, w.team, f"principal={carol}")]
    assert _audit(w, "project_member_removed") == [(wsadm, w.team, f"principal={carol}")]
    assert _audit(w, "project_catalog_bound") == [(wsadm, w.team, f"catalog={w.fin}")]
    assert _audit(w, "project_catalog_unbound") == [(wsadm, w.team, f"catalog={w.fin}")]


def test_a_member_without_an_account_is_refused(w):
    r = _call(w, "wsadm", "PUT", f"/api/w/{w.ws}/projects/{w.team}/members/nobody-here", {})
    assert r.status_code == 400 and r.json() == {"error": "unknown_principal"}


def test_local_mode_answers_like_the_other_workspace_routes(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from _dash import local_client
    with scratch_dsn("cc_prjlocal") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setenv("CC_LOCAL_WORKSPACES", "off")  # with workspaces on, projects work (test_local_ws_l3_pg.py)
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn, bind_host="127.0.0.1")
        admin = make_user(app, Role.ADMIN)
        c = local_client(app)
        h = auth(admin.token)
        r = c.get("/api/w/ws_other/projects", headers=h)
        assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}
        r = c.post("/api/w/ws_other/projects", headers=h, json={"name": "x"})
        assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}
        # projects exist only in shared mode, or in a local install with workspaces on
        r = c.get("/api/w/ws_default/projects", headers=h)
        assert r.status_code == 404 and r.json()["error"] == "projects_need_shared_mode"
        r = c.post("/api/w/ws_default/projects", headers=h, json={"name": "x"})
        assert r.status_code == 404 and r.json()["error"] == "projects_need_shared_mode"
