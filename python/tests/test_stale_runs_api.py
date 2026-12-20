"""Quiet open runs (GET /api/runs/stale): root runs with an open span and no usage or span activity for N minutes.
No schema change; wording is "no activity", never a verdict. Postgres tests run on a scratch database."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _client, _db, dsn  # noqa: E402,F401


def _root(conn, client="claude-code", parent=None, title="TOPSECRET prompt title", started_min=60):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, client, title, started_at, ended_at) "
                 "VALUES (%s, %s, %s, %s, NOW() - make_interval(mins => %s), NOW() - make_interval(mins => %s))",
                 (rid, parent, client, title, started_min, started_min))
    return rid


def _usage(conn, rid, ago_min):
    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id)
                    VALUES (NOW() - make_interval(mins => %s), 'claude-opus-5-5', 10, 10, %s, %s)""",
                 (ago_min, str(uuid.uuid4()), rid))


def _span(conn, rid, kind, start_ago_min, open_=True, name="Bash"):
    conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name)
                    VALUES (%s, 'h', NOW() - make_interval(mins => %s), %s, %s, %s, %s)""",
                 (str(uuid.uuid4()), start_ago_min,
                  None if open_ else None, rid, kind, name))
    if not open_:
        conn.execute("UPDATE cc_spans SET end_time = start_time + interval '1 second' WHERE run_id = %s", (rid,))


def _stale(db, minutes=5, f=None):
    try:
        return db.query_stale_runs(minutes, f)
    finally:
        db._pool.close()


@requires_postgres
def test_only_open_runs_quiet_for_n_minutes_are_listed(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        quiet = _root(conn)
        _usage(conn, quiet, 10)
        _span(conn, quiet, "tool", 12, name="Bash")           # open tool, last event 10 min ago
        busy = _root(conn)
        _usage(conn, busy, 1)
        _span(conn, busy, "tool", 12)                          # open, but a call 1 min ago
        done = _root(conn)
        _usage(conn, done, 30)
        _span(conn, done, "tool", 40, open_=False)             # nothing open: a finished run, never listed
        via_child = _root(conn)
        child = _root(conn, parent=via_child)
        _usage(conn, child, 9)
        _span(conn, child, "tool", 20, name="Read")            # an open tool of a sub-agent counts for its root
        conn.commit()
    d = _stale(_db(dsn), 5)
    ids = {r["run_id"]: r for r in d["runs"]}
    assert set(ids) == {quiet, via_child} and d["count"] == 2 and d["truncated"] is False
    assert ids[quiet]["tool_in_flight"] == "Bash" and ids[via_child]["tool_in_flight"] == "Read"
    assert ids[quiet]["client"] == "claude-code" and ids[quiet]["client_label"]
    assert 540 <= ids[quiet]["idle_s"] <= 700 and ids[quiet]["last_activity_at"]
    # a longer threshold leaves the 9-10 minute runs out
    assert _stale(_db(dsn), 15)["runs"] == []


@requires_postgres
def test_the_answer_holds_no_title_and_never_says_dead(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _usage(conn, r, 10)
        _span(conn, r, "run", 12, name="turn")
        conn.commit()
    d = _stale(_db(dsn), 5)
    body = json.dumps(d)
    assert d["count"] == 1 and "TOPSECRET" not in body
    low = body.lower()
    for w in ("dead", "crash", "died", "killed"):
        assert w not in low
    assert "cannot tell a finished run from one that stopped" in d["note"]


@requires_postgres
def test_the_client_filter_narrows_the_list(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for client in ("claude-code", "codex", ""):
            r = _root(conn, client=client)
            _usage(conn, r, 10)
            _span(conn, r, "tool", 12)
        conn.commit()
    assert {r["client"] for r in _stale(_db(dsn), 5)["runs"]} == {"claude-code", "codex", ""}
    assert {r["client"] for r in _stale(_db(dsn), 5, {"clients": ["codex"]})["runs"]} == {"codex"}


@requires_postgres
def test_a_run_of_another_workspace_is_not_listed(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        for rid in (w.fin[0], w.sup[1]):
            _usage(conn, rid, 10)
            _span(conn, rid, "tool", 12)
        conn.commit()
    allr = _stale(_db(w.dsn), 5)
    assert {r["run_id"] for r in allr["runs"]} >= {w.fin[0], w.sup[1]}  # the seed itself is right
    fin = _get(w, "fin", "/api/runs/stale", w.ws_fin)
    sup = _get(w, "sup", "/api/runs/stale", w.ws_sup)
    assert fin.status_code == 200 and sup.status_code == 200, (fin.text, sup.text)
    assert {r["run_id"] for r in fin.json()["runs"]} == {w.fin[0]}
    assert {r["run_id"] for r in sup.json()["runs"]} == {w.sup[1]}
    assert w.sup[1] not in fin.text and w.fin[0] not in sup.text
    assert _get(w, "sup", "/api/runs/stale", w.ws_fin).json()["runs"] == []


from test_workspace_scope import _get, ws_world  # noqa: E402,F401


class FakeDB:
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_stale_runs(self, minutes, f=None):
        self.calls.append((minutes, f))
        return {"minutes": minutes, "count": 0, "runs": [], "truncated": False, "note": "x"}


def test_route_validates_and_is_not_shadowed_by_the_run_id_route(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/runs/stale").json()["minutes"] == 5
    assert c.get("/api/runs/stale?minutes=25&clients=codex").json()["minutes"] == 25
    assert db.calls[-1] == (25, {"clients": ["codex"]})
    for bad in ("minutes=0", "minutes=26", "minutes=30", "minutes=241", "minutes=x"):  # the reaper closes spans at 30 min
        assert c.get(f"/api/runs/stale?{bad}").status_code == 422
    assert c.get("/api/runs/stale?clients=a%01b").status_code == 422


@requires_postgres
def test_a_hostile_tool_name_is_not_shown(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _usage(conn, r, 10)
        _span(conn, r, "tool", 12, name="rm -rf / <script>alert(1)</script> sk-live-123456")
        ok = _root(conn)
        _usage(conn, ok, 10)
        _span(conn, ok, "tool", 12, name="mcp__github__list_issues")
        conn.commit()
    d = _stale(_db(dsn), 5)
    by = {x["run_id"]: x for x in d["runs"]}
    assert by[r]["tool_in_flight"] is None and "script" not in json.dumps(d) and "sk-live" not in json.dumps(d)
    assert by[ok]["tool_in_flight"] == "mcp__github__list_issues"


@requires_postgres
def test_the_limit_marks_the_answer_truncated(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for _ in range(3):
            r = _root(conn)
            _usage(conn, r, 10)
            _span(conn, r, "tool", 12)
        conn.commit()
    monkeypatch.setattr(server, "STALE_RUNS_LIMIT", 2)
    d = _stale(_db(dsn), 5)
    assert d["truncated"] is True and d["count"] == 2 and len(d["runs"]) == 2


@requires_postgres
def test_a_run_with_only_its_open_span_counts_from_that_span_and_a_runless_span_is_ignored(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn, started_min=90)           # no usage at all: the open span (12 min ago) is its only activity
        _span(conn, r, "run", 12, name="turn")
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name)
                        VALUES (%s, 'h', NOW() - interval '20 minutes', NULL, 'tool', 'Bash')""", (str(uuid.uuid4()),))
        conn.commit()
    d = _stale(_db(dsn), 5)
    assert [x["run_id"] for x in d["runs"]] == [r]
    assert 11 * 60 <= d["runs"][0]["idle_s"] <= 14 * 60  # counted from the span, not from the run's start 90 min ago


@requires_postgres
def test_a_foreign_child_does_not_open_or_name_a_tool_in_the_callers_list(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        alien = _root(conn, parent=w.fin[0])
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (alien, w.ws_sup))
        _span(conn, alien, "tool", 12, name="ALIEN-TOOL")   # the only open span of the family is the foreign child's
        _usage(conn, alien, 10)
        conn.commit()
    d = _stale(_db(w.dsn), 5, {"workspace": w.ws_fin, "namespaces": [w.fin_ns]})
    assert w.fin[0] not in {x["run_id"] for x in d["runs"]} and "ALIEN" not in json.dumps(d)
    with psycopg.connect(w.dsn) as conn:  # an own open tool: listed, and the alien one is still never named
        _span(conn, w.fin[0], "tool", 11, name="Bash")
        conn.commit()
    d = _stale(_db(w.dsn), 5, {"workspace": w.ws_fin, "namespaces": [w.fin_ns]})
    mine = {x["run_id"]: x for x in d["runs"]}[w.fin[0]]
    assert mine["tool_in_flight"] == "Bash" and "ALIEN" not in json.dumps(d)


@requires_postgres
def test_a_read_that_hits_the_statement_timeout_answers_unavailable_not_an_error(dsn, monkeypatch):
    """The heavy planning reads run under READ_TIMEOUT_MS: a statement that outlives it is cancelled and the read says so
    (`available: false`, `timed_out`, the reason), never a 500, and never a held database."""
    import psycopg
    from context_compiler.dashboard import server as srv
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _usage(conn, r, 10)
        _span(conn, r, "tool", 12)
        conn.commit()
    monkeypatch.setattr(srv, "READ_TIMEOUT_MS", 200)
    monkeypatch.setattr(srv._DashboardDB, "_runs_query", lambda self, conn, sql, params: conn.execute("SELECT pg_sleep(3)"))
    db = _db(dsn)
    try:
        st = db.query_stale_runs(5, None)
        pe = db.query_prompt_effectiveness(7, 50, None)
        sm = db.query_delegation_summary(7, None)
        dg = db.query_run_delegation(r, None)
        pl = db.query_run_plan(r, None)
    finally:
        db._pool.close()
    for d in (st, pe, sm, dg, pl):
        assert d["available"] is False and d["timed_out"] is True and "stopped" in d["reason"]
    assert st["count"] == 0 and st["runs"] == [] and pe["segments"] == 0 and sm["per_client"] == {}
    assert dg["run_id"] == r and pl["run_id"] == r


@requires_postgres
def test_the_stale_route_is_cached_per_minutes_and_clients(dsn, monkeypatch):
    calls = []

    class Counting(FakeDB):
        def query_stale_runs(self, minutes, f=None):
            calls.append((minutes, f))
            return super().query_stale_runs(minutes, f)

    c = _client(monkeypatch, Counting())
    c.get("/api/runs/stale?minutes=5")
    c.get("/api/runs/stale?minutes=5")  # within 15 s: served from the cache
    c.get("/api/runs/stale?minutes=10")
    c.get("/api/runs/stale?minutes=5&clients=codex")
    assert [m for m, _ in calls] == [5, 10, 5]
