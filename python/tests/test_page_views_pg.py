"""The page-view counter over a real Postgres (CC_TEST_POSTGRES_DSN): off by default and then writes nothing, admin-only
setting and read, route patterns only, counts only (no content column), 90-day retention, CSV."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler import page_views as pv  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("cc_pv") as dsn:
        PostgresSink(dsn, pool_size=1).close()  # applies schema.sql
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        yield app, dsn, psycopg


def _rows(psycopg, dsn):
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT org_id, page_id, day, count FROM cc_page_views ORDER BY page_id, day").fetchall()


def _post(c, token, page):
    return c.post("/api/usage/page", json={"page": page}, headers=auth(token))


@requires_postgres
def test_off_by_default_writes_nothing(world):
    app, dsn, psycopg = world
    viewer = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert c.get("/api/usage/settings", headers=auth(viewer.token)).json() == {"page_views": False}
    for page in ("/runs", "/budget", "/runs/:runId", "garbage"):
        r = _post(c, viewer.token, page)
        assert r.status_code == 200 and r.json() == {"counted": False, "reason": "off"}
    assert _rows(psycopg, dsn) == []


@requires_postgres
def test_only_an_admin_switches_it_on_and_reads_it(world):
    app, dsn, psycopg = world
    admin, viewer, operator = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER), make_user(app, Role.OPERATOR)
    c = remote_client(app)
    for u in (viewer, operator):
        assert c.put("/api/usage/settings", json={"page_views": True}, headers=auth(u.token)).status_code == 403
        assert c.get("/api/usage/pages", headers=auth(u.token)).status_code == 403
    assert c.get("/api/usage/pages").status_code in (401, 403)
    assert c.put("/api/usage/settings", json={"page_views": "yes"}, headers=auth(admin.token)).status_code == 400
    r = c.put("/api/usage/settings", json={"page_views": True}, headers=auth(admin.token))
    assert r.status_code == 200 and r.json() == {"page_views": True, "changed": True}
    assert c.put("/api/usage/settings", json={"page_views": True}, headers=auth(admin.token)).json()["changed"] is False
    assert c.get("/api/usage/settings", headers=auth(viewer.token)).json() == {"page_views": True}
    with psycopg.connect(dsn) as conn:
        actions = [a for (a,) in conn.execute("SELECT action FROM cc_audit_log WHERE action LIKE 'usage_page_views%'").fetchall()]
    assert actions == ["usage_page_views_on"]


@requires_postgres
def test_counts_route_patterns_per_day_and_nothing_else(world):
    app, dsn, psycopg = world
    admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
    c = remote_client(app)
    c.put("/api/usage/settings", json={"page_views": True}, headers=auth(admin.token))
    for page in ("/runs", "/runs", "/w/ws_a/budget", "/runs/:runId"):
        assert _post(c, viewer.token, page).json()["counted"] is True
    for bad in ("/runs/run_8f3a2c1d", "/runs?token=abc", "/runs#x", "runs", "", "/a b", "/x" * 40):
        r = _post(c, viewer.token, bad)
        assert r.json() == {"counted": False, "reason": "invalid"}, bad
    assert c.post("/api/usage/page", json=["/runs"], headers=auth(viewer.token)).json() == {"counted": False, "reason": "invalid"}
    assert c.post("/api/usage/page", content=b"not json", headers=auth(viewer.token)).status_code == 400
    got = {(p, n) for (_, p, _, n) in _rows(psycopg, dsn)}
    assert got == {("/runs", 2), ("/budget", 1), ("/runs/:runId", 1)}
    # the table holds counts only: these four columns, nothing a person or a run could be found by
    with psycopg.connect(dsn) as conn:
        cols = [r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'cc_page_views' "
                                           "ORDER BY ordinal_position").fetchall()]
    assert tuple(cols) == pv.PAGE_VIEW_COLUMNS


@requires_postgres
def test_switching_off_stops_new_rows_and_keeps_the_old(world):
    app, dsn, psycopg = world
    admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
    c = remote_client(app)
    c.put("/api/usage/settings", json={"page_views": True}, headers=auth(admin.token))
    _post(c, viewer.token, "/runs")
    c.put("/api/usage/settings", json={"page_views": False}, headers=auth(admin.token))
    assert _post(c, viewer.token, "/runs").json() == {"counted": False, "reason": "off"}
    assert [(p, n) for (_, p, _, n) in _rows(psycopg, dsn)] == [("/runs", 1)]


@requires_postgres
def test_admin_read_json_csv_and_90_day_retention(world):
    app, dsn, psycopg = world
    admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
    c = remote_client(app)
    c.put("/api/usage/settings", json={"page_views": True}, headers=auth(admin.token))
    for page in ("/runs", "/runs", "/guard"):
        _post(c, viewer.token, page)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO cc_page_views (org_id, page_id, day, count) VALUES "
                     "('org_default', '/old', CURRENT_DATE - 95, 9), ('org_default', '/recent', CURRENT_DATE - 40, 3)")
    j = c.get("/api/usage/pages?days=30", headers=auth(admin.token)).json()
    assert j["enabled"] is True and j["total"] == 3 and j["days"] == 30
    assert [(p["page_id"], p["total"]) for p in j["pages"]] == [("/runs", 2), ("/guard", 1)]
    assert set(j) >= {"from", "to", "pages", "daily", "total"} and len(j["daily"]) == 30
    j90 = c.get("/api/usage/pages?days=90", headers=auth(admin.token)).json()
    assert ("/recent", 3) in [(p["page_id"], p["total"]) for p in j90["pages"]]
    assert "/old" not in str(j90), "older than 90 days is out"
    assert "/old" not in [p for (_, p, _, _) in _rows(psycopg, dsn)], "the read purged the expired row"
    r = c.get("/api/usage/pages?days=7&format=csv", headers=auth(admin.token))
    assert r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().splitlines()
    assert lines[0] == "page_id,total,days_seen,last_day" and lines[1].startswith("/runs,2,1,")
    assert c.get("/api/usage/pages?days=0", headers=auth(admin.token)).status_code == 422
    assert c.get("/api/usage/pages?days=91", headers=auth(admin.token)).status_code == 422


@requires_postgres
def test_the_retention_job_also_covers_the_table(world):
    app, dsn, psycopg = world
    from context_compiler.metrics.postgres import RETENTION_FIXED_DAYS, RETENTION_TABLES, purge_old_rows
    assert ("cc_page_views", "day") in RETENTION_TABLES and RETENTION_FIXED_DAYS["cc_page_views"] == pv.RETENTION_DAYS == 90
    with psycopg.connect(dsn) as conn:
        pv.ensure_schema(conn)
        conn.execute("INSERT INTO cc_page_views (org_id, page_id, day, count) VALUES "
                     "('org_default', '/old', CURRENT_DATE - 91, 1), ('org_default', '/new', CURRENT_DATE - 89, 1)")
        conn.commit()
        out = purge_old_rows(conn, 365)  # even a long general retention keeps this table to 90 days
    assert out["cc_page_views"] == 1
    assert [p for (_, p, _, _) in _rows(psycopg, dsn)] == ["/new"]
