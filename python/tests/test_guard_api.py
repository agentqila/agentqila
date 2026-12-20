"""Dashboard guard endpoints (fake DB) and their SQL (throwaway Postgres via CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.guard import Limit  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


class FakeDB:
    read_only = False

    def __init__(self):
        self.set, self.reset, self.stops = [], [], {}

    def reap_stale_spans(self, *a, **k):
        return 0

    def guard_settings(self):
        from context_compiler.guard_store import settings_rows
        return settings_rows([])

    def set_guard_setting(self, scope, limit, by="dashboard"):
        self.set.append((scope, limit))

    def reset_guard_setting(self, scope):
        self.reset.append(scope)

    def guard_stops(self):
        return [{"run_id": k, "stopped_at": "2026-10-12T00:00:00+00:00", "note": v} for k, v in self.stops.items()]

    def set_guard_stop(self, run_id, stopped, note=""):
        if stopped:
            self.stops[run_id] = note
        else:
            self.stops.pop(run_id, None)

    def guard_events(self, run=None, limit=100):
        return [{"run_id": RUN, "kind": "loop", "action": "warn", "message": "m", "usd": 0.0}][:limit]

    def guard_summary(self, since):
        return {"warnings": 3, "blocks": 1}

    def guard_counts(self, ids):
        return {RUN: (2, 1)}

    def query_runs(self, since, limit, sort, client, origin=""):
        return [{"run_id": RUN, "title": "t"}, {"run_id": CHILD, "title": "u"}]

    def run_guard(self, run_id):
        return None if run_id != RUN else {"run_id": RUN, "root_run_id": RUN, "limits": [], "events": []}


@pytest.fixture(autouse=True)
def no_real_proxy(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "safe_to_restart": False,
                                                          "active_sessions": 2, "recache_usd": 4.2})


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_settings_read_and_write(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    d = c.get("/api/guard/settings").json()
    assert d["read_only"] is False and [s["scope"] for s in d["settings"]][0] == "session_usd"
    r = c.put("/api/guard/settings/session_usd", json={"warn": 30, "block": 60, "enabled": True})
    assert r.status_code == 200 and db.set == [("session_usd", Limit(30.0, 60.0, True))]
    assert c.put("/api/guard/settings/session_usd", json={"warn": 30, "block": 5}).json() == {
        "error": "block must be at least warn"}
    assert c.put("/api/guard/settings/bogus", json={}).status_code == 404
    assert c.put("/api/guard/settings/session_usd", content=b"warn=1",
                 headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 415
    assert c.put("/api/guard/settings/session_usd", content=b"{" * 5000,
                 headers={"Content-Type": "application/json"}).status_code == 413
    assert c.put("/api/guard/settings/session_usd", content=b"{nope",
                 headers={"Content-Type": "application/json"}).status_code == 400
    assert c.delete("/api/guard/settings/session_usd").status_code == 200 and db.reset == ["session_usd"]


def test_writes_are_refused_on_a_read_only_dashboard(monkeypatch):
    db = FakeDB()
    db.read_only = True
    c = _client(monkeypatch, db)
    assert c.get("/api/guard/settings").json()["read_only"] is True
    for r in (c.put("/api/guard/settings/session_usd", json={"warn": 30}),
              c.delete("/api/guard/settings/session_usd"),
              c.post("/api/guard/stops", json={"run_id": RUN}),
              c.delete(f"/api/guard/stops/{RUN}")):
        assert r.status_code == 403 and r.json() == {"error": "dashboard is read-only"}
    assert db.set == [] and db.stops == {}


def test_read_only_refuses_a_setting_write_before_validating_it(monkeypatch):
    db = FakeDB()
    db.read_only = True
    c = _client(monkeypatch, db)
    for r in (c.put("/api/guard/settings/session_usd", json={"warn": "abc"}),
              c.put("/api/guard/settings/session_usd", json={"bogus": 1}),
              c.put("/api/guard/settings/session_usd", content=b"not json", headers={"Content-Type": "application/json"})):
        assert r.status_code == 403 and r.json() == {"error": "dashboard is read-only"}
    assert c.put("/api/guard/settings/nope", json={"warn": 1}).status_code == 404
    assert db.set == []


def test_read_only_refuses_a_stop_write_before_validating_it(monkeypatch):
    db = FakeDB()
    db.read_only = True
    c = _client(monkeypatch, db)
    for r in (c.post("/api/guard/stops", json={"run_id": "not-a-uuid"}),
              c.post("/api/guard/stops", json={"bogus": 1}),
              c.post("/api/guard/stops", json={"run_id": RUN, "note": "x" * 500}),
              c.post("/api/guard/stops", content=b"not json", headers={"Content-Type": "application/json"}),
              c.delete("/api/guard/stops/not-a-uuid")):
        assert r.status_code == 403 and r.json() == {"error": "dashboard is read-only"}
    assert db.stops == {}


def test_stops(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.post("/api/guard/stops", json={"run_id": RUN.upper(), "note": "too pricey"}).json() == {
        "ok": True, "run_id": RUN}
    assert c.get("/api/guard/stops").json()["stops"][0]["run_id"] == RUN
    assert c.post("/api/guard/stops", json={"run_id": "x"}).status_code == 400
    assert c.post("/api/guard/stops", json={"run_id": RUN, "note": "n" * 300}).status_code == 400
    assert c.delete(f"/api/guard/stops/{RUN}").status_code == 200 and db.stops == {}
    assert c.delete("/api/guard/stops/nope").status_code == 400


def test_events_summary_restart_and_run_strip(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/guard/events?run={RUN}&limit=5").json()["events"][0]["kind"] == "loop"
    assert c.get("/api/guard/events?run=bad").status_code == 400
    s = c.get("/api/guard/summary?days=7").json()
    assert s["warnings"] == 3 and s["blocks"] == 1 and "since" in s
    assert c.get("/api/guard/summary?days=99").status_code == 422
    assert c.get("/api/guard/restart").json() == {"reachable": True, "safe_to_restart": False,
                                                  "active_sessions": 2, "recache_usd": 4.2}
    g = c.get(f"/api/runs/{RUN}/guard").json()
    assert g["run_id"] == RUN and g["read_only"] is False
    assert c.get(f"/api/runs/{CHILD}/guard").status_code == 404
    assert c.get("/api/runs/x/guard").status_code == 400


def test_runs_list_gets_guard_counts_softly(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    runs = {r["run_id"]: r for r in c.get("/api/runs").json()["runs"]}
    assert (runs[RUN]["guard_warnings"], runs[RUN]["guard_blocks"]) == (2, 1)
    assert (runs[CHILD]["guard_warnings"], runs[CHILD]["guard_blocks"]) == (0, 0)

    def boom(ids):
        raise RuntimeError("down")
    db.guard_counts = boom
    assert c.get("/api/runs").status_code == 200


def test_failures_are_503_without_leaking(monkeypatch):
    db = FakeDB()

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")
    db.guard_settings = boom
    r = _client(monkeypatch, db).get("/api/guard/settings")
    assert r.status_code == 503 and "hunter2" not in r.text
    assert _client(monkeypatch, None).get("/api/guard/settings").status_code == 503
    assert _client(monkeypatch, FakeDB(), auth=False).get("/api/guard/settings").status_code == 401


def test_proxy_status_never_raises(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_PROXY_URL", "http://localhost:9")
    assert server._proxy_status_raw() == {"reachable": False}


@requires_postgres
def test_guard_methods_against_postgres():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, cost_usd, turns) VALUES (%s, 3.5, 12)", (root,))
        conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, cost_usd) VALUES (%s, %s, 't', 1.5)",
                     (child, root))
        # warnings and blocks are rule firings now (cc_guard_events only fills in history before the first firing)
        conn.execute("""INSERT INTO cc_rule_firings (run_id, root_run_id, rule_id, trigger, mode, actions, outcome)
                        VALUES (%s, %s, 'builtin.loop', 'before_request', 'enforce',
                                '[{"action": "warn", "outcome": "done", "text": "m"}]', 'done'),
                               (%s, %s, 'builtin.stopped', 'before_request', 'enforce',
                                '[{"action": "block", "outcome": "done", "text": "b"}]', 'done')""",
                     (child, root, root, root))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        db.set_guard_setting("session_usd", Limit(4.0, None, True))
        db.set_guard_stop(root, True, "n")
        g = db.run_guard(child)
        lim = {l["scope"]: l for l in g["limits"]}
        assert g["root_run_id"] == root and g["is_subagent"] is True and g["stopped"] is True
        assert g["stopped_run_id"] == root and lim["session_usd"]["used"] == 5.0 and lim["session_usd"]["warn"] == 4.0
        assert lim["subagent_usd"]["used"] == 1.5 and lim["session_turns"]["used"] == 12
        # repeat: the session warning (crossing / double) at $5 of $4 warns next at $8; 12 turns of 200: next at 200
        assert lim["session_usd"]["repeat"] == {"mode": "crossing", "step": "double"} and lim["session_usd"]["next_warn_at"] == 8.0
        assert lim["session_turns"]["repeat"] == {"mode": "crossing", "step": "double"} and lim["session_turns"]["next_warn_at"] == 200.0
        assert (g["warnings"], g["blocks"]) == (1, 1) and len(g["events"]) == 2
        assert db.guard_counts([root, child]) == {root: (1, 1)}
        assert db.guard_summary(datetime(2000, 1, 1, tzinfo=timezone.utc))["blocks"] >= 1
        db.set_guard_stop(root, False)
        db.reset_guard_setting("session_usd")
        assert db.run_guard(child)["stopped"] is False
        assert {s["scope"]: s for s in db.guard_settings()}["session_usd"]["custom"] is False
    finally:
        db._pool.close()


@requires_postgres
def test_guard_reads_on_unmigrated_database():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    name = "guard_bare_" + uuid.uuid4().hex[:8]  # an empty database: no guard tables (never migrated)
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    db = _DashboardDB(POSTGRES_DSN.rsplit("/", 1)[0] + "/" + name, read_only=True)
    try:
        assert len(db.guard_settings()) == 7 and db.guard_stops() == [] and db.guard_events() == []
        assert db.guard_counts([RUN]) == {} and db.guard_summary(datetime.now(timezone.utc)) == {
            "warnings": 0, "blocks": 0}
        with pytest.raises(PermissionError):
            db.set_guard_stop(RUN, True)
        with psycopg.connect(POSTGRES_DSN.rsplit("/", 1)[0] + "/" + name) as conn:  # a read-only dashboard creates nothing
            assert conn.execute("SELECT to_regclass('cc_guard_settings'), to_regclass('cc_guard_stops'), "
                                "to_regclass('cc_guard_events')").fetchone() == (None, None, None)
    finally:
        db._pool.close()
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_bad_bodies_and_ids_are_fixed_400s_never_500(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    for r in (c.put("/api/guard/settings/session_usd", json=[1, 2]),
              c.put("/api/guard/settings/session_usd", json={"warn": "lots"}),
              c.put("/api/guard/settings/session_usd", json={"warn": 1, "extra": 2}),
              c.post("/api/guard/stops", json=[RUN]),
              c.post("/api/guard/stops", json={"run_id": 7}),
              c.post("/api/guard/stops", json={"run_id": RUN, "note": 5}),
              c.post("/api/guard/stops", json={"run_id": RUN, "other": 1}),
              c.post("/api/guard/stops", json={"run_id": RUN.replace("-", "")}),
              c.post("/api/guard/stops", json={"run_id": "{" + RUN + "}"}),
              c.delete("/api/guard/stops/" + RUN.replace("-", "")),
              c.get("/api/guard/events?run=" + RUN.replace("-", "")),
              c.get("/api/runs/" + RUN.replace("-", "") + "/guard")):
        assert r.status_code == 400 and set(r.json()) == {"error"}, r.text
    assert c.delete("/api/guard/settings/bogus").status_code == 404
    assert c.get("/api/guard/events?limit=501").status_code == 422
    assert db.set == [] and db.stops == {}


def test_write_failures_are_503_without_leaking(monkeypatch):
    db = FakeDB()

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")
    db.set_guard_setting = db.reset_guard_setting = db.set_guard_stop = boom
    db.guard_events = db.guard_summary = db.guard_stops = db.run_guard = boom
    c = _client(monkeypatch, db)
    for r in (c.put("/api/guard/settings/session_usd", json={"warn": 30}),
              c.delete("/api/guard/settings/session_usd"),
              c.post("/api/guard/stops", json={"run_id": RUN}),
              c.delete(f"/api/guard/stops/{RUN}"),
              c.get("/api/guard/stops"), c.get("/api/guard/events"), c.get("/api/guard/summary"),
              c.get(f"/api/runs/{RUN}/guard")):
        assert r.status_code == 503 and "hunter2" not in r.text and set(r.json()) == {"error"}
