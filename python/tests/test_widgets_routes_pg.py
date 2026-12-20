"""The dashboard and widget routes through the real app (local mode, scratch Postgres): every new route is in both access
tables; a viewer reads and queries but cannot change a dashboard; an admin creates, saves, conflicts, defaults, exports,
imports and deletes; the query route answers JSON and CSV."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

READ = [("GET", "/api/dashboards/schema"), ("GET", "/api/dashboards"), ("GET", "/api/dashboards/{dashboard_id}"),
        ("GET", "/api/dashboards/{dashboard_id}/export"), ("POST", "/api/widgets/query"), ("POST", "/api/widgets/query.csv")]
CONFIG = [("POST", "/api/dashboards"), ("PUT", "/api/dashboards/{dashboard_id}"), ("DELETE", "/api/dashboards/{dashboard_id}"),
          ("POST", "/api/dashboards/{dashboard_id}/default"), ("POST", "/api/dashboards/{dashboard_id}/adopt-original"),
          ("POST", "/api/dashboards/{dashboard_id}/my-copy"), ("POST", "/api/dashboards/import")]


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_widgets_api") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            store.apply_r2_migration(conn, [("root", "admin", True)])
            conn.commit()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        app.test_dsn = dsn
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:  # local mode with workspaces: the accounts are members of ws_default
            wstore.mirror_users(conn, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            wstore.set_member(conn, "ws_default", admin.name, "admin", "setup")
            wstore.set_member(conn, "ws_default", viewer.name, "user", "setup")
            conn.commit()
        yield app, auth(admin.token), auth(viewer.token)


def test_every_new_route_is_registered(world):
    app, _, _ = world
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    for key in READ + CONFIG:
        assert key in served, key
        assert key in ROUTE_PERMISSIONS and key in ROUTE_SCOPES and ROUTE_SCOPES[key] == WORKSPACE, key
    assert all(ROUTE_PERMISSIONS[k] == "read" for k in READ) and all(ROUTE_PERMISSIONS[k] == "config" for k in CONFIG)


def test_viewer_403_on_config_routes_200_on_read_routes(world):
    app, admin, viewer = world
    c = local_client(app)
    made = c.post("/api/dashboards", json={"page": "overview", "name": "Team view"}, headers=admin)
    assert made.status_code == 200, made.text
    did = made.json()["id"]
    for method, path, body in (("POST", "/api/dashboards", {"page": "overview", "name": "x"}),
                               ("PUT", f"/api/dashboards/{did}", {"expected_version": 1, "spec": {"widgets": []}}),
                               ("DELETE", f"/api/dashboards/{did}", None),
                               ("POST", f"/api/dashboards/{did}/default", {}),
                               ("POST", f"/api/dashboards/{did}/adopt-original", {"expected_version": 1}),
                               ("POST", "/api/dashboards/curated:overview/my-copy", {}),
                               ("POST", "/api/dashboards/import", {"dashboard": {}})):
        r = c.request(method, path, json=body, headers=viewer)
        assert r.status_code == 403, (method, path, r.status_code)
    assert c.get("/api/dashboards/schema", headers=viewer).status_code == 200
    assert c.get("/api/dashboards?page=overview", headers=viewer).status_code == 200
    assert c.get(f"/api/dashboards/{did}", headers=viewer).status_code == 200
    assert c.get(f"/api/dashboards/{did}/export", headers=viewer).status_code == 200
    q = c.post("/api/widgets/query", json={"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"window": "7d"}}, headers=viewer)
    assert q.status_code == 200 and q.json()["error"] is None
    assert c.post("/api/widgets/query.csv", json={"spec": {"id": "a", "kind": "stat", "metric": "runs"}}, headers=viewer).status_code == 200
    assert c.get("/api/dashboards/schema").status_code in (401, 403), "anonymous callers are refused"


def test_original_changed_flow_and_unnamed_duplicates_over_http(world):
    app, admin, viewer = world
    c = local_client(app)
    a = c.post("/api/dashboards", json={"page": "cost", "from": "curated:cost"}, headers=admin)
    b = c.post("/api/dashboards", json={"page": "cost", "from": "curated:cost"}, headers=admin)
    assert a.status_code == b.status_code == 200 and a.json()["name"] != b.json()["name"]
    assert b.json()["name"].endswith(", my copy 2")
    assert c.post("/api/dashboards", json={"page": "cost", "from": "curated:cost", "name": a.json()["name"]},
                  headers=admin).status_code == 409
    did = a.json()["id"]
    # the original moved on (the copy remembers an older version)
    import psycopg
    with psycopg.connect(app.test_dsn) as conn:
        conn.execute("UPDATE cc_dashboards SET curated_version = curated_version - 1 WHERE dashboard_id = %s", (did,))
        conn.commit()
    assert c.get(f"/api/dashboards/{did}", headers=viewer).json()["curated_changed"] is True
    keep = c.put(f"/api/dashboards/{did}", json={"expected_version": 1, "spec": {"widgets": []}, "acknowledge_original": True}, headers=admin)
    assert keep.status_code == 200 and keep.json()["curated_changed"] is False and keep.json()["spec"]["widgets"] == []
    with psycopg.connect(app.test_dsn) as conn:
        conn.execute("UPDATE cc_dashboards SET curated_version = curated_version - 1 WHERE dashboard_id = %s", (did,))
        conn.commit()
    stale = c.post(f"/api/dashboards/{did}/adopt-original", json={"expected_version": 1}, headers=admin)
    assert stale.status_code == 409 and stale.json()["error"] == "dashboard_version_conflict"
    adopted = c.post(f"/api/dashboards/{did}/adopt-original", json={"expected_version": 2}, headers=admin)
    assert adopted.status_code == 200 and adopted.json()["curated_changed"] is False and adopted.json()["version"] == 3
    assert adopted.json()["spec"]["widgets"], "the original's widgets are back"
    assert c.post(f"/api/dashboards/{did}/adopt-original", json={"expected_version": 3, "x": 1}, headers=admin).status_code == 422
    assert c.post("/api/dashboards/curated:cost/adopt-original", json={"expected_version": 1}, headers=admin).status_code == 403
    blank = c.post("/api/dashboards", json={"page": "cost", "name": "Blank"}, headers=admin).json()
    assert c.post(f"/api/dashboards/{blank['id']}/adopt-original", json={"expected_version": 1}, headers=admin).json()["error"] == "no_original"


def test_admin_lifecycle_over_http(world):
    app, admin, viewer = world
    c = local_client(app)
    listing = c.get("/api/dashboards?page=cost", headers=viewer).json()
    assert listing["default"] == "curated:cost" and listing["dashboards"][0]["read_only"] is True
    cur = c.get("/api/dashboards/curated:overview", headers=viewer).json()
    assert cur["read_only"] and cur["spec"]["widgets"]
    # curated ones cannot be changed or removed
    assert c.put("/api/dashboards/curated:overview", json={"expected_version": 1, "spec": {"widgets": []}}, headers=admin).status_code == 403
    assert c.delete("/api/dashboards/curated:overview", headers=admin).status_code == 403
    # duplicate, save, conflict
    dup = c.post("/api/dashboards", json={"page": "overview", "name": "Copy", "from": "curated:overview"}, headers=admin).json()
    assert dup["curated_key"] == "overview" and dup["version"] == 1
    spec = {"widgets": [w for w in dup["spec"]["widgets"] if w["kind"] == "stat"][:2], "regions": dup["spec"]["regions"]}
    ok = c.put(f"/api/dashboards/{dup['id']}", json={"expected_version": 1, "spec": spec}, headers=admin)
    assert ok.status_code == 200 and ok.json()["version"] == 2
    clash = c.put(f"/api/dashboards/{dup['id']}", json={"expected_version": 1, "spec": spec}, headers=admin)
    assert clash.status_code == 409 and clash.json()["error"] == "dashboard_version_conflict"
    bad = c.put(f"/api/dashboards/{dup['id']}", json={"expected_version": 2, "spec": {"widgets": [{"id": "z", "kind": "stat", "metric": "x"}]}}, headers=admin)
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_dashboard" and bad.json()["errors"]
    assert c.put(f"/api/dashboards/{dup['id']}", json={"expected_version": 2, "spec": spec, "junk": 1}, headers=admin).status_code == 422
    # default, export, import, delete
    d = c.post(f"/api/dashboards/{dup['id']}/default", json={}, headers=admin).json()
    assert d["default"] == dup["id"]
    doc = c.get(f"/api/dashboards/{dup['id']}/export", headers=viewer).json()
    imp = c.post("/api/dashboards/import", json={"dashboard": doc, "name": "Imported"}, headers=admin)
    assert imp.status_code == 200 and imp.json()["name"] == "Imported"
    next(w for w in doc["spec"]["widgets"] if w["kind"] == "stat")["metric"] = "no_such_metric"
    refused = c.post("/api/dashboards/import", json={"dashboard": doc, "name": "Nope"}, headers=admin)
    assert refused.status_code == 422 and "unknown metric" in refused.json()["message"]
    names = [x["name"] for x in c.get("/api/dashboards?page=overview", headers=viewer).json()["dashboards"]]
    assert "Nope" not in names and {"Copy", "Imported"} <= set(names)
    assert c.delete(f"/api/dashboards/{dup['id']}", headers=admin).json() == {"deleted": dup["id"]}
    assert c.get(f"/api/dashboards/{dup['id']}", headers=viewer).status_code == 404
    assert c.get("/api/dashboards?page=nowhere", headers=viewer).status_code == 422


def test_schema_and_query_over_http(world):
    app, admin, viewer = world
    c = local_client(app)
    s = c.get("/api/dashboards/schema", headers=viewer).json()
    assert len(s["metrics"]) == 32 and any(p["key"] == "pipeline_graph" for p in s["panels"])
    r = c.post("/api/widgets/query", json={"spec": {"id": "a", "kind": "stat", "metric": "spend"}, "filter": {"window": "24h"}}, headers=viewer)
    body = r.json()
    assert r.status_code == 200 and body["rows"] == [] and body["empty"] is True and body["error"] is None, "an empty install is 'needs data'"
    bad = c.post("/api/widgets/query", json={"spec": {"id": "a", "kind": "stat", "metric": "nope"}}, headers=viewer)
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_widget"
    csv = c.post("/api/widgets/query.csv", json={"spec": {"id": "a", "kind": "series", "metric": "runs", "dimension": "day", "chart_type": "bar"}}, headers=viewer)
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv") and csv.text.startswith("key,value")
    assert c.post("/api/widgets/query", content=b"not json", headers={**viewer, "content-type": "application/json"}).status_code == 400


def test_the_org_level_query_is_an_org_admins_in_local_mode_too(world):
    app, admin, viewer = world
    c = local_client(app)
    body = {"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"window": "7d", "scope": "org"}}
    assert c.post("/api/widgets/query", json=body, headers=admin).status_code == 200
    refused = c.post("/api/widgets/query", json=body, headers=viewer)
    assert refused.status_code == 403 and refused.json()["error"] == "org_scope_needs_org_admin"
    assert c.post("/api/widgets/query", json={**body, "filter": {"scope": "all"}}, headers=admin).status_code == 422


def test_my_copy_is_created_once_reused_and_named_for_the_original(world):
    app, admin, viewer = world
    c = local_client(app)
    # a viewer is refused (403) and nothing is created
    assert c.post("/api/dashboards/curated:overview/my-copy", json={}, headers=viewer).status_code == 403
    assert [d["id"] for d in c.get("/api/dashboards?page=overview", headers=admin).json()["dashboards"]] == ["curated:overview"]
    first = c.post("/api/dashboards/curated:overview/my-copy", json={}, headers=admin)
    assert first.status_code == 200, first.text
    one = first.json()
    assert one["created"] is True and one["name"] == "Overview: my copy" and one["curated_key"] == "overview" and one["read_only"] is False
    assert one["spec"]["widgets"], "the copy starts as the curated layout"
    # idempotent: the same copy comes back, no second dashboard
    again = c.post("/api/dashboards/curated:overview/my-copy", json={}, headers=admin).json()
    assert again["created"] is False and again["id"] == one["id"] and again["version"] == one["version"]
    assert len(c.get("/api/dashboards?page=overview", headers=admin).json()["dashboards"]) == 2
    # the copy keeps being reused after the admin edited it
    saved = c.put(f"/api/dashboards/{one['id']}", json={"expected_version": 1, "spec": {"widgets": []}}, headers=admin)
    assert saved.status_code == 200
    reused = c.post("/api/dashboards/curated:overview/my-copy", json={}, headers=admin).json()
    assert reused["id"] == one["id"] and reused["spec"]["widgets"] == [] and reused["version"] == 2
    # a taken name is skipped for a fresh copy; another curated dashboard gets its own copy
    c.post("/api/dashboards", json={"page": "cost", "name": "Cost: my copy"}, headers=admin)
    cost = c.post("/api/dashboards/curated:cost/my-copy", json={}, headers=admin).json()
    assert cost["created"] is True and cost["name"] == "Cost: my copy 2"
    # input is checked: a workspace dashboard, an unknown curated key, an extra key
    assert c.post(f"/api/dashboards/{one['id']}/my-copy", json={}, headers=admin).status_code == 422
    assert c.post("/api/dashboards/curated:nope/my-copy", json={}, headers=admin).status_code == 404
    assert c.post("/api/dashboards/curated:overview/my-copy", json={"name": "x"}, headers=admin).status_code == 422
    # Reset to original = adopt-original on the copy: version-checked, the curated layout is back
    stale = c.post(f"/api/dashboards/{one['id']}/adopt-original", json={"expected_version": 1}, headers=admin)
    assert stale.status_code == 409
    back = c.post(f"/api/dashboards/{one['id']}/adopt-original", json={"expected_version": 2}, headers=admin).json()
    assert back["spec"]["widgets"] and back["name"] == "Overview: my copy" and back["version"] == 3
    import psycopg
    with psycopg.connect(app.test_dsn) as conn:
        assert [r[0] for r in conn.execute("SELECT DISTINCT action FROM cc_audit_log WHERE action LIKE 'dashboard_%' ORDER BY 1").fetchall()]


def test_my_copy_of_one_workspace_is_never_seen_by_another(world):
    app, admin, viewer = world
    c = local_client(app)
    mine = c.post("/api/dashboards/curated:overview/my-copy", json={}, headers=admin).json()
    import psycopg
    from context_compiler import dashboard_store as ds
    with psycopg.connect(app.test_dsn) as conn:
        other = wstore.create_workspace(conn, "Other", "", [], None, [], [], False, "root")
        conn.commit()
        theirs = ds.my_copy(conn, other, "curated:overview", "root")
        conn.commit()
        assert theirs["created"] is True and theirs["id"] != mine["id"] and theirs["workspace_id"] == other
        assert [d["id"] for d in ds.list_for_page(conn, other, "overview")["dashboards"] if not d["read_only"]] == [theirs["id"]]
        assert ds.my_copy(conn, other, "curated:overview", "root")["id"] == theirs["id"]
        with pytest.raises(ds.NotFound):
            ds.get(conn, other, mine["id"])
        assert ds.get(conn, "ws_default", mine["id"])["id"] == mine["id"]
