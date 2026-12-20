"""Running now (GET /api/runs/running): root runs with a usage row or an open span active in the last 2 minutes; the inverse of
the quiet-run list. No schema change; a recent-activity signal, never a verdict. Postgres tests run on a scratch database."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _client, _db, dsn  # noqa: E402,F401
from test_stale_runs_api import _root, _span, _usage  # noqa: E402
from test_workspace_scope import _get, ws_world  # noqa: E402,F401


def _running(db, f=None):
    try:
        return db.query_running_runs(f)
    finally:
        db._pool.close()


def _usage_secs(conn, rid, ago_s, model="claude-opus-5-5", inp=10, out=10):
    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id)
                    VALUES (NOW() - make_interval(secs => %s), %s, %s, %s, %s, %s)""",
                 (ago_s, model, inp, out, str(uuid.uuid4()), rid))


@requires_postgres
def test_running_is_the_inverse_of_quiet(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        busy = _root(conn, title="TOPSECRET title")
        _usage_secs(conn, busy, 30, inp=1000, out=500)
        _usage_secs(conn, busy, 60, inp=1000, out=500)
        _span(conn, busy, "tool", 1, name="Bash")                 # open tool, started 1 min ago
        quiet = _root(conn)
        _usage(conn, quiet, 10)
        _span(conn, quiet, "tool", 12)                            # open but quiet for 10 min: the stale list, not this one
        done = _root(conn)
        _usage_secs(conn, done, 20)                               # a recent call, nothing open: still running (usage in window)
        old = _root(conn)
        _usage(conn, old, 30)                                     # finished long ago
        via_child = _root(conn)
        child = _root(conn, parent=via_child)
        _usage_secs(conn, child, 15)                              # a sub-agent's call counts for its root
        conn.commit()
    d = _running(_db(dsn))
    by = {r["run_id"]: r for r in d["runs"]}
    assert set(by) == {busy, done, via_child} and d["count"] == 3 and d["truncated"] is False
    assert old not in by and quiet not in by
    b = by[busy]
    assert b["tool_in_flight"] == "Bash" and b["calls"] == 2 and b["model"] == "claude-opus-5-5"
    assert b["cost_usd"] is not None and b["cost_usd"] > 0 and b["cost_label"] == "estimate"
    assert b["client"] == "claude-code" and b["client_label"] and b["started_at"] and b["last_activity_at"]
    assert by[done]["tool_in_flight"] is None
    assert by[via_child]["calls"] == 1
    assert d["window_s"] == 120 and "TOPSECRET" not in json.dumps(d) and "cannot see a run's true state" in d["note"]


@requires_postgres
def test_unknown_values_are_null_not_invented(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _span(conn, r, "run", 1, name="turn")                     # open span, no model call recorded
        conn.commit()
    d = _running(_db(dsn))
    x = d["runs"][0]
    assert x["run_id"] == r and x["calls"] == 0 and x["cost_usd"] is None and x["model"] is None and x["tool_in_flight"] is None


@requires_postgres
def test_cap_and_true_count(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for i in range(3):
            _usage_secs(conn, _root(conn), 10 + i)
        conn.commit()
    monkeypatch.setattr(server, "RUNNING_LIST_LIMIT", 2)
    d = _running(_db(dsn))
    assert d["count"] == 3 and len(d["runs"]) == 2 and d["truncated"] is True
    assert d["runs"][0]["last_activity_at"] >= d["runs"][1]["last_activity_at"]  # newest activity first


@requires_postgres
def test_the_client_filter_narrows_the_list(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for client in ("claude-code", "codex"):
            _usage_secs(conn, _root(conn, client=client), 10)
        conn.commit()
    assert {r["client"] for r in _running(_db(dsn))["runs"]} == {"claude-code", "codex"}
    assert {r["client"] for r in _running(_db(dsn), {"clients": ["codex"]})["runs"]} == {"codex"}


@requires_postgres
def test_a_hostile_tool_name_is_not_shown(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _usage_secs(conn, r, 10)
        _span(conn, r, "tool", 1, name="rm -rf / <script>alert(1)</script> sk-live-123456")
        conn.commit()
    d = _running(_db(dsn))
    assert d["runs"][0]["tool_in_flight"] is None and "script" not in json.dumps(d) and "sk-live" not in json.dumps(d)


@requires_postgres
def test_workspace_isolation_and_foreign_children_are_excluded(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        for rid in (w.fin[0], w.sup[1]):
            _usage_secs(conn, rid, 10)
        conn.commit()
    fin = _get(w, "fin", "/api/runs/running", w.ws_fin)
    sup = _get(w, "sup", "/api/runs/running", w.ws_sup)
    assert fin.status_code == 200 and sup.status_code == 200, (fin.text, sup.text)
    # the fixture itself records a call now on fin[1] and sup[0]; only the caller's own workspace's runs are listed
    assert {r["run_id"] for r in fin.json()["runs"]} == {w.fin[0], w.fin[1]} and fin.json()["count"] == 2
    assert {r["run_id"] for r in sup.json()["runs"]} == {w.sup[0], w.sup[1]} and sup.json()["count"] == 2
    assert not any(x in fin.text for x in w.sup) and not any(x in sup.text for x in w.fin)
    assert _get(w, "sup", "/api/runs/running", w.ws_fin).json()["runs"] == []
    # a child attributed to another workspace adds no call, cost, model or tool to the caller's run
    with psycopg.connect(w.dsn) as conn:
        alien = _root(conn, parent=w.fin[0])
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (alien, w.ws_sup))
        _span(conn, alien, "tool", 1, name="ALIEN-TOOL")
        _usage_secs(conn, alien, 5, model="alien-model", inp=9_000_000, out=9_000_000)
        conn.commit()
    d = _running(_db(w.dsn), {"workspace": w.ws_fin, "namespaces": [w.fin_ns]})
    mine = {x["run_id"]: x for x in d["runs"]}[w.fin[0]]
    assert mine["calls"] == 1 and mine["tool_in_flight"] is None and "ALIEN" not in json.dumps(d) and "alien-model" not in json.dumps(d)
    assert mine["cost_usd"] < 1


@requires_postgres
def test_a_read_that_hits_the_statement_timeout_answers_unavailable_not_an_error(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _usage_secs(conn, _root(conn), 10)
        conn.commit()
    monkeypatch.setattr(server, "READ_TIMEOUT_MS", 200)
    monkeypatch.setattr(server._DashboardDB, "_runs_query", lambda self, conn, sql, params: conn.execute("SELECT pg_sleep(3)"))
    db = _db(dsn)
    try:
        d = db.query_running_runs(None)
    finally:
        db._pool.close()
    assert d["available"] is False and d["timed_out"] is True and "stopped" in d["reason"]
    assert d["count"] == 0 and d["runs"] == []


class FakeDB:
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_running_runs(self, f=None):
        self.calls.append(f)
        return {"window_s": 120, "count": 0, "runs": [], "truncated": False, "note": "x"}


def test_route_validates_is_not_shadowed_by_the_run_id_route_and_is_cached(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/runs/running").json()["window_s"] == 120          # not the {run_id} route (that would 400)
    c.get("/api/runs/running")                                            # within 15 s: from the cache
    assert len(db.calls) == 1
    assert c.get("/api/runs/running?clients=codex").status_code == 200
    assert db.calls[-1] == {"clients": ["codex"]} and len(db.calls) == 2
    assert c.get("/api/runs/running?clients=a%01b").status_code == 422
    assert c.get("/api/runs/running?minutes=9").status_code == 200       # the window is a server constant: the parameter is ignored
    assert len(db.calls) == 2                                             # ...and shares the cache entry
