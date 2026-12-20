"""Org/workspace/install feature narrowings are ENFORCED (E3 follow-up): the CapabilityGate refuses an owned route with
`feature_disabled_for_scope`, /api/features/state and /api/capabilities/effective follow the caller's scope, a switch or kill
takes effect on the next request (cache invalidation), unreadable state fails open, and the Features page is never blocked.
The first block needs no database; the second needs CC_TEST_POSTGRES_DSN (scratch database, never ccdb)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import feature_control as fc
from context_compiler import feature_scope as fs


class FakeConn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, *_a):
        if "COALESCE((SELECT org_id" in sql and "feature_id" not in sql:  # the caller's org
            return SimpleNamespace(fetchone=lambda: ("org_default",))
        if "plan->>'override_at'" in sql:  # the organization allowed overriding down to workspaces
            return SimpleNamespace(fetchall=lambda: [("quality_monitor", "workspace"), ("judges_rules", "workspace")])
        return SimpleNamespace(fetchall=lambda: self.rows)

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeDb:
    def __init__(self, rows=None, fail=False):
        self.rows, self.fail, self.reads = rows or [], fail, 0

    def feature_state_connection(self):
        self.reads += 1
        if self.fail:
            raise RuntimeError("down")
        return FakeConn(self.rows)


@pytest.fixture(autouse=True)
def _fresh():
    fs.invalidate()
    yield
    fs.invalidate()


def test_resolve_is_rust_highest_level_wins_and_lifted_ignored():
    rows = [("quality_monitor", "workspace", "active"), ("quality_monitor", "org", "active"), ("judges_rules", "org", "lifted")]
    assert fc.resolve(rows) == {"quality_monitor": "org"}


def test_cache_ttl_and_invalidation():
    db, t = FakeDb([("quality_monitor", "org", "active")]), [0.0]
    clock = lambda: t[0]  # noqa: E731
    assert fs.narrowings(db, "ws1", True, clock) == {"quality_monitor": "org"}
    assert fs.narrowings(db, "ws1", True, clock) == {"quality_monitor": "org"} and db.reads == 1
    t[0] = fs.TTL_S + 0.1  # expired: read again
    fs.narrowings(db, "ws1", True, clock)
    assert db.reads == 2
    fs.invalidate()  # a switch or kill: the very next request reads again
    fs.narrowings(db, "ws1", True, clock)
    assert db.reads == 3


def test_unreadable_state_fails_open_with_a_short_negative_cache():
    db, t = FakeDb(fail=True), [0.0]
    clock = lambda: t[0]  # noqa: E731
    assert fs.narrowings(db, "ws1", True, clock) == {}
    fs.narrowings(db, "ws1", True, clock)
    assert db.reads == 1, "a down database is not hammered"
    t[0] = fs.FAIL_TTL_S + 0.1
    fs.narrowings(db, "ws1", True, clock)
    assert db.reads == 2
    assert fs.narrowings(None, "ws1", True) == {}


def test_gate_refusal_body_and_never_the_features_routes():
    from context_compiler.dashboard.capability_gate import scope_refusal
    db = FakeDb([("quality_monitor", "workspace", "active")])
    r = scope_refusal("/api/quality-monitor/x", db, True, "ws1")
    assert r["code"] == "feature_disabled_for_scope" and r["status"] == 403 and r["feature_id"] == "quality_monitor"
    assert r["level"] == "workspace" and "workspace" in r["why"] and r["see"] == "GET /api/features/state"
    core = [("feature_map", "install", "active"), ("runs_traces", "install", "active")]
    for p in ("/api/features/control", "/api/features/state", "/api/runs", "/api/audit", "/api/nothing"):
        fs.invalidate()
        assert scope_refusal(p, FakeDb(core), True, "w") is None, p


def test_hidden_nav_for_the_ui():
    h = fs.hidden({"quality_monitor": "org"})
    assert "quality" in h["nav_hidden"] and h["features"][0]["id"] == "quality_monitor"
    assert fs.hidden({}) == {"features": [], "nav_hidden": []}


# ---- the real app ----
pytest.importorskip("fastapi")


@pytest.fixture(params=["local", "shared"])
def world(request, monkeypatch):
    import psycopg
    from test_feature_control_pg import _prepare, _schema
    from _dash import auth, local_client, make_user, remote_client
    from context_compiler import instance_settings as iset
    from context_compiler import workspace_store as wstore
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    shared = request.param == "shared"
    sql = _prepare(monkeypatch, shared)
    with scratch_dsn("cc_test_scope") as dsn:
        _schema(psycopg, dsn, sql)
        app = server.create_app(dsn)
        a, v = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(a.name, Role.ADMIN, True), (v.name, Role.VIEWER, True)], complete=False)
            conn.commit()
        client = remote_client(app) if shared else local_client(app)
        yield SimpleNamespace(client=client, a=auth(a.token), viewer=auth(v.token), shared=shared, dsn=dsn, psycopg=psycopg)
    iset.set_snapshot({})


def _switch(w, **body):
    return w.client.post("/api/features/switch", json={**body, "confirm": True}, headers=w.a)


def _refused(r):
    return r.status_code == 403 and r.json().get("code") == "feature_disabled_for_scope"


@requires_postgres
def test_instance_narrowing_is_enforced_at_once_and_lifted_at_once(world):
    w = world
    assert not _refused(w.client.get("/api/quality-monitor/status", headers=w.a))  # warms the cache
    assert _switch(w, id="quality_monitor", desired="off", scope="instance").status_code == 200
    r = w.client.get("/api/quality-monitor/status", headers=w.viewer)
    assert _refused(r), r.text
    assert r.json()["feature"] == "quality_monitor" and r.json()["level"] == "install" and r.json()["see"] == "GET /api/features/state"
    # the state itself and the Features page are never blocked, and the viewer's access answer is unchanged
    assert w.client.get("/api/features/state", headers=w.viewer).status_code == 200
    assert w.client.get("/api/features/control", headers=w.a).status_code == 200
    assert w.client.get("/api/features/control", headers=w.viewer).status_code == 403
    eff = w.client.get("/api/capabilities/effective", headers=w.viewer).json()
    assert "quality" in eff["nav_hidden"] and eff["features_off"][0]["id"] == "quality_monitor"
    assert _switch(w, id="quality_monitor", desired="on", scope="instance").status_code == 200
    assert not _refused(w.client.get("/api/quality-monitor/status", headers=w.viewer))
    assert "quality" not in w.client.get("/api/capabilities/effective", headers=w.viewer).json()["nav_hidden"]


@requires_postgres
def test_org_and_workspace_narrowings_follow_the_caller(world):
    w = world
    if not w.shared:
        pytest.skip("org and workspace scopes exist on a shared install")
    assert _switch(w, id="quality_monitor", desired="off", scope="org").status_code == 200
    assert _refused(w.client.get("/api/quality-monitor/status", headers=w.viewer))
    st = {x["id"]: x for x in w.client.get("/api/features/state", headers=w.viewer).json()["states"]}["quality_monitor"]
    assert st["enabled"] is False and st["reason"] == "disabled_by_scope" and "organization" in st["why"]
    assert _switch(w, id="quality_monitor", desired="on", scope="org").status_code == 200
    # a workspace record narrows only that workspace, where the organization allowed overriding down to workspaces
    assert w.client.post("/api/features/override", json={"id": "quality_monitor", "override_at": "workspace", "confirm": True}, headers=w.a).status_code == 200
    with w.psycopg.connect(w.dsn) as c:
        c.execute("INSERT INTO cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, workspace_id, desired, state, requested_by) "
                  "VALUES (%s, 'quality_monitor', 'workspace', 'ws_default', 'org_default', 'ws_default', 'off', 'active', 't')",
                  ("fs_" + "a" * 24,))
        c.commit()
    fs.invalidate()
    assert _refused(w.client.get("/api/quality-monitor/status", headers={**w.viewer, "X-CC-Workspace": "ws_default"}))
    st = {x["id"]: x for x in w.client.get("/api/features/state", headers=w.viewer).json()["states"]}["quality_monitor"]
    assert st["reason"] == "disabled_by_scope"
    from context_compiler import catalog
    from context_compiler.dashboard import server
    db = SimpleNamespace(feature_state_connection=lambda: w.psycopg.connect(w.dsn))
    fs.invalidate()
    assert fs.narrowings(db, "ws_default", True) == {"quality_monitor": "workspace"}
    assert fs.narrowings(db, "ws_elsewhere", True) == {}, "another workspace is untouched"
    assert catalog.ORG_DEFAULT


@requires_postgres
def test_an_admin_is_never_locked_out_of_the_features_page(world):
    w = world
    for fid in ("quality_monitor", "widget_dashboards", "incident_detector", "cost_finops"):
        _switch(w, id=fid, desired="off", scope="instance")
    for p in ("/api/features/control", "/api/features/state", "/api/features/requests", "/api/features/map"):
        assert w.client.get(p, headers=w.a).status_code == 200, p
    assert _switch(w, id="quality_monitor", desired="on", scope="instance").status_code == 200


@requires_postgres
def test_unreadable_state_fails_open(world, monkeypatch):
    w = world
    assert _switch(w, id="quality_monitor", desired="off", scope="instance").status_code == 200
    monkeypatch.setattr(fs, "narrowings", lambda *a, **k: {})  # state cannot be read: behave as before
    assert not _refused(w.client.get("/api/quality-monitor/status", headers=w.a))
