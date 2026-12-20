"""Runs operations queue (GET /api/runs/ops, ops slice O3): run states from existing rows via the core (cc-runstate).
Workspace-scoped, read permission, timeboxed, cached 15 s. Postgres tests run on a scratch database."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import runs_ops, server  # noqa: E402,F401
from test_delegation_api import _client, _db, dsn  # noqa: E402,F401
from test_stale_runs_api import _root, _span, _usage  # noqa: E402
from test_workspace_scope import _get, ws_world  # noqa: E402,F401


def _ops(db, view="all", f=None):
    try:
        return db.query_runs_ops(view, f)
    finally:
        db._pool.close()


def _turn(conn, rid, ago_min):
    conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name, turn_seq)
                    VALUES (%s, 'h', NOW() - make_interval(mins => %s), %s, 'run', 'turn', 1)""",
                 (str(uuid.uuid4()), ago_min, rid))


@requires_postgres
def test_states_views_and_counts_from_existing_rows(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        tool = _root(conn, title="TOPSECRET title")
        _turn(conn, tool, 30)
        _usage(conn, tool, 29)
        _span(conn, tool, "tool", 20, name="cargo")     # open 20 min > default tool_min 10: possibly stalled
        gen = _root(conn)
        _turn(conn, gen, 2)                              # a request 2 min ago, no reply yet: generating
        session = _root(conn)
        _span(conn, session, "run", 5, name="claude-code-session")  # a session span without a turn: not a turn
        conn.commit()
    d = _ops(_db(dsn), "all")
    by = {r["run_id"]: r for r in d["rows"]}
    assert set(by) == {tool, gen, session} and d["counts"]["all"] == 3 and d["truncated"] is False
    assert (by[tool]["state"], by[tool]["cause"], by[tool]["basis"]) == ("possibly_stalled", "tool_over_limit", "inferred")
    assert by[tool]["threshold"]["rule"] == "tool_min" and by[tool]["age_s"] >= 20 * 60 - 5
    assert by[gen]["state"] == "generating"
    assert by[session]["state"] == "unknown"  # a session span is no turn: no evidence, said as unknown
    assert d["counts"]["stalled"] == 1 and d["counts"]["needs-me"] == 0
    s = _ops(_db(dsn), "stalled")
    assert [r["run_id"] for r in s["rows"]] == [tool] and s["view"] == "stalled"
    assert "TOPSECRET" not in json.dumps(d) and "not a verdict" in d["note"]


@requires_postgres
def test_thresholds_are_the_workspace_stuck_settings(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _turn(conn, r, 10)
        _usage(conn, r, 9)
        _span(conn, r, "tool", 4, name="ls")
        conn.execute("INSERT INTO cc_stuck_settings (workspace_id, settings, updated_by) VALUES ('ws_default', %s, 't')",
                     (json.dumps({"tool_min": 3}),))
        conn.commit()
    row = _ops(_db(dsn))["rows"][0]
    assert (row["state"], row["threshold"]) == ("possibly_stalled", {"value_s": 180, "rule": "tool_min"})


@requires_postgres
def test_a_hostile_tool_name_is_not_shown_and_an_unknown_view_is_all(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn)
        _span(conn, r, "tool", 1, name="rm -rf / <script>alert(1)</script>")
        conn.commit()
    d = _ops(_db(dsn), "bogus")
    assert d["view"] == "all" and d["rows"][0]["state"] == "tool_running" and "script" not in json.dumps(d)


@requires_postgres
def test_the_route_validates_and_answers(dsn, monkeypatch):
    c = _client(monkeypatch, _db(dsn))
    assert c.get("/api/runs/ops?view=nonsense").status_code == 422
    assert c.get("/api/runs/ops?clients=" + "x" * 700).status_code == 422
    ok = c.get("/api/runs/ops?view=stalled")
    assert ok.status_code == 200 and ok.json()["view"] == "stalled", ok.text


@requires_postgres
def test_workspace_isolation(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        for rid in (w.fin[0], w.sup[1]):
            _span(conn, rid, "tool", 30, name="cargo")
        alien = _root(conn, parent=w.fin[0])
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (alien, w.ws_sup))
        _span(conn, alien, "tool", 40, name="ALIEN-TOOL")
        conn.commit()
    fin = _get(w, "fin", "/api/runs/ops", w.ws_fin)
    sup = _get(w, "sup", "/api/runs/ops", w.ws_sup)
    assert fin.status_code == 200 and sup.status_code == 200, (fin.text, sup.text)
    fids = {r["run_id"] for r in fin.json()["rows"]}
    assert w.fin[0] in fids and not any(x in fin.text for x in w.sup) and "ALIEN" not in fin.text
    assert not any(x in sup.text for x in w.fin)
    assert _get(w, "sup", "/api/runs/ops", w.ws_fin).json()["rows"] == []
    # shared mode (a workspace in the filter, as /api/runs/running is tested): the foreign child's older open tool does
    # not become the caller's run's state
    d = _ops(_db(w.dsn), "all", {"workspace": w.ws_fin, "namespaces": [w.fin_ns]})
    mine = {r["run_id"]: r for r in d["rows"]}[w.fin[0]]
    assert mine["age_s"] < 35 * 60, mine


def test_shape_keeps_order_and_drops_bad_names():
    from datetime import datetime, timezone
    t = datetime(2026, 11, 9, tzinfo=timezone.utc)
    out = runs_ops.shape(["b", "a"], [("a", "s1", "tool", "bad name!", t, None), ("b", "s2", "run", "turn", t, t)],
                         [("a", t)], [("k", "TASK_STATE_WORKING", "b", None, t, None)], lambda s: " " not in s and "!" not in s)
    assert [r["run_id"] for r in out] == ["b", "a"]
    assert out[1]["spans"][0]["name"] == "" and out[0]["spans"][0]["kind"] == "turn"
    assert out[0]["a2a"][0]["role"] == "caller" and out[1]["usage"][0]["ts_ms"] > 0


def test_shape_skips_a_stored_row_that_is_not_a_fact():
    """A row of cc_run_events without the contract's keys must not reach the core (it refuses the whole queue)."""
    good = {"kind": "activity_start", "source": "proxy", "seq": 1, "ts": 5, "basis": "observed"}
    out = runs_ops.shape(["a"], [], [], [], lambda s: True, events=[("a", {}), ("a", {"kind": "x"}), ("a", good)])
    assert [f["kind"] for f in out[0]["facts"]] == ["activity_start"]
