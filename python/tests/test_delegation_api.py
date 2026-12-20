"""Delegation and plan APIs (agent-planning Task 4): the delegation tree of a run, its plan snapshots, the summary per
client. Structure only (counts, ids, costs), never content. Postgres tests run on a fresh scratch database each."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from _dash import AlertJobsStub  # noqa: E402

from context_compiler.dashboard import server  # noqa: E402

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
NOW = datetime.now(timezone.utc)


def _at(s):
    return NOW - timedelta(hours=2) + timedelta(seconds=s)


def _run(conn, client="claude-code", parent=None, start=0, end=600, name="", tool_use_id=""):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, client, title, started_at, ended_at, agent_name, "
                 "tool_use_id) VALUES (%s, %s, %s, 'synthetic', %s, %s, %s, %s)",
                 (rid, parent, client, _at(start), _at(end), name, tool_use_id))
    return rid


def _usage(conn, rid, sec, inp=1000, out=100):
    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens, cache_write_tokens,
                    output_tokens, request_id, run_id, latency_ms) VALUES (%s, 'claude-opus-5-5', %s, 0, 0, %s, %s, %s,
                    1000)""", (_at(sec), inp, out, str(uuid.uuid4()), rid))


def _tool(conn, rid, sec, failed=False):
    conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, task_completed,
                    metadata) VALUES (%s, 'h-test', %s, %s, %s, 'tool', 'Bash', %s, '{}'::jsonb)""",
                 (str(uuid.uuid4()), _at(sec), _at(sec + 5), rid, not failed))


def _m1(conn):
    """M1: a root, 3 children spawned in one turn (overlapping), 1 grandchild under the first child."""
    root = _run(conn, start=0, end=900)
    kids = [_run(conn, parent=root, start=100 + i, end=400 + i, name="explore", tool_use_id=f"tu{i}")
            for i in range(3)]
    grand = _run(conn, parent=kids[0], start=150, end=300, name="search", tool_use_id="tug")
    for i, rid in enumerate([root] + kids + [grand]):
        for k in range(i + 1):
            _usage(conn, rid, 160 + 10 * k, inp=1000 * (i + 1))
    _tool(conn, kids[1], 200, failed=True)
    _tool(conn, kids[1], 220)
    return root, kids, grand


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_deleg") as d:
        with psycopg.connect(d) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        yield d


def _db(d):
    return server._DashboardDB(d)


def _nodes(n):
    yield n
    for c in n["children"]:
        yield from _nodes(c)


# -- M1 --------------------------------------------------------------------------------------------------------------

@requires_postgres
def test_delegation_sums_to_family_cost(dsn):
    import psycopg
    from context_compiler import spend as sp
    with psycopg.connect(dsn) as conn:
        root, kids, grand = _m1(conn)
        conn.commit()
        fam = [root] + kids + [grand]
        family_cost = sp.spend(conn, sp.FAMILY_PRE, "'all'", {"ids": fam})["all"]["cost_usd"]
    db = _db(dsn)
    try:
        d = db.query_run_delegation(root)
        assert db.query_run_delegation(str(uuid.uuid4())) is None
    finally:
        db._pool.close()
    json.dumps(d)
    assert d["available"] is True and d["client"] == "claude-code" and d["client_label"]
    assert d["depth"] == 2 and d["max_fan_out"] == 3 and d["subagents"] == 4
    assert d["truncated_nodes"] == 0 and d["truncated"] is False
    nodes = list(_nodes(d["root"]))
    assert {n["run_id"] for n in nodes} == set(fam)  # the grandchild is in the tree of its (visible) root
    assert family_cost > 0
    assert sum(n["self_cost_usd"] for n in nodes) == pytest.approx(family_cost, abs=0.005)  # to the cent
    assert d["root"]["subtree_cost_usd"] == pytest.approx(family_cost, abs=0.005)
    assert d["family_cost_usd"] == pytest.approx(family_cost, abs=1e-9)
    assert "root and every descendant" in d["attribution"]
    assert d["family_scope"] == "all_descendants" and "direct children" in d["family_scope_note"]
    assert d["redacted_descendants"] == 0
    errs = {n["run_id"]: n for n in nodes}
    assert errs[kids[1]]["tool_errors"] == 1 and errs[kids[1]]["self_calls"] == 3
    assert errs[root]["self_time"]["wall_ms"] == 900_000  # per-node time use from core.time_use
    assert d["tool_error_rate_basis"] == "tool errors per model call"
    assert all(t["label"] for t in d["types"])


@requires_postgres
def test_delegation_without_time_use_says_not_available(dsn, monkeypatch):
    import psycopg
    from context_compiler import _core
    with psycopg.connect(dsn) as conn:
        root, _k, _g = _m1(conn)
        conn.commit()
    monkeypatch.delattr(_core, "time_use", raising=False)
    db = _db(dsn)
    try:
        d = db.query_run_delegation(root)
    finally:
        db._pool.close()
    assert d["available"] is True and d["time"] == "not available"
    assert all(n.get("self_time") is None for n in _nodes(d["root"]))


# -- M8 --------------------------------------------------------------------------------------------------------------

@requires_postgres
def test_clients_partition(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _m1(conn)
        _m1(conn)
        for _ in range(3):
            r = _run(conn, client="codex")
            _usage(conn, r, 10)
        _run(conn, client="")  # the unknown client
        _run(conn, client="codex", start=-10 * 86400, end=-10 * 86400 + 60)  # outside the 7-day window
        conn.commit()
    db = _db(dsn)
    try:
        allc = db.query_delegation_summary(7, None)
        codex = db.query_delegation_summary(7, {"clients": ["codex"]})
        every = db.query_delegation_summary(7, {"clients": ["claude-code", "codex", ""]})
    finally:
        db._pool.close()
    json.dumps(allc)
    assert allc["available"] is True and allc["filtered_by_client"] is False and allc["truncated"] is False
    assert codex["filtered_by_client"] is True
    assert set(codex["per_client"]) == {"codex"}
    assert codex["per_client"]["codex"]["runs"] == 3 and codex["per_client"]["codex"]["delegating_runs"] == 0
    assert codex["types"] == []  # Codex runs here spawn no sub-agents
    assert every["per_client"] == allc["per_client"] and every["types"] == allc["types"]
    assert set(allc["per_client"]) == {"claude-code", "codex", "(unknown)"}
    assert sum(c["runs"] for c in allc["per_client"].values()) == allc["runs"] == 6
    cc = allc["per_client"]["claude-code"]
    assert cc["delegating_runs"] == 2 and cc["median_depth"] == 2 and cc["median_fan_out"] == 3
    # the recorder is not wired yet: no ratio, a label
    assert cc["planned_share"] is None and cc["planned_share_note"] == "not recorded" and cc["plan_recorded_runs"] == 0
    assert allc["tool_error_rate_basis"] == "tool errors per model call"


# -- Plan ------------------------------------------------------------------------------------------------------------

@requires_postgres
def test_plan_not_recorded_label(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        root = _run(conn, client="codex")
        kid = _run(conn, client="codex", parent=root, start=10, end=500)
        for k in range(12):  # enough calls for no_plan, were the recorder live
            _usage(conn, root, 20 + k)
        conn.execute("INSERT INTO cc_plan_snapshots (run_id, turn_seq, tool, kind, items, pending, in_progress, "
                     "completed, other, statuses, created_at) VALUES (%s, 2, 'update_plan', 'steps', 2, 1, 0, 1, 0, "
                     "ARRAY[2,0]::smallint[], %s)", (kid, _at(30)))
        conn.commit()
    db = _db(dsn)
    try:
        p = db.query_run_plan(root)
        assert db.query_run_plan(str(uuid.uuid4())) is None
    finally:
        db._pool.close()
    json.dumps(p)
    assert p["recorded"] is False and p["snapshots"] == [] and p["metrics"]["planned"] is False
    assert "no_plan" not in {x["code"] for x in p["divergence"]}
    assert "not recorded" in p["note"]
    sub = {a["run_id"]: a for a in p["agents"]}[kid]
    assert sub["recorded"] is True and sub["metrics"]["planned"] is True
    assert sub["snapshots"] == [{"tool": "update_plan", "kind": "steps", "items": 2, "pending": 1, "in_progress": 0,
                                 "completed": 1, "turn_seq": 2, "at": _at(30).isoformat(), "titles_state": "withheld"}]
    assert {x["code"] for x in sub["divergence"]} == {"abandoned"}  # ended with 1 of 2 pending


# -- Routes (fake DB): validation, old core ------------------------------------------------------------------------

class FakeDB(AlertJobsStub):
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_delegation(self, run_id, runs_filter=None):
        return None if run_id != RUN else {"run_id": RUN, "available": True}

    def query_run_plan(self, run_id, runs_filter=None, can_view_content=False):
        return None if run_id != RUN else {"run_id": RUN, "recorded": False}

    def query_delegation_summary(self, days, f=None):
        self.calls.append((days, f))
        return {"available": True, "days": days, "clients": (f or {}).get("clients")}


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_routes_validate_and_pass_the_client_filter(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    for tail in ("delegation", "plan"):
        assert c.get(f"/api/runs/{RUN}/{tail}").json()["run_id"] == RUN
        assert c.get(f"/api/runs/{uuid.uuid4()}/{tail}").status_code == 404
        assert c.get(f"/api/runs/x/{tail}").status_code == 400
    assert c.get("/api/delegation/summary").json()["days"] == 7
    assert c.get("/api/delegation/summary?days=30&clients=codex").json() == {
        "available": True, "days": 30, "clients": ["codex"]}
    assert c.get("/api/delegation/summary?clients=a%01b").status_code == 422
    for bad in ("0", "31", "x"):
        assert c.get(f"/api/delegation/summary?days={bad}").status_code == 422


def test_old_core_is_unavailable_not_an_error(monkeypatch):
    from context_compiler import _core
    from context_compiler import delegation as dl
    for name in ("delegation_tree", "delegation_types", "plan_metrics", "delegation_summary"):
        monkeypatch.delattr(_core, name, raising=False)
    assert dl.available() is False
    db = server._DashboardDB.__new__(server._DashboardDB)  # never touches the pool when the core is old
    for d in (db.query_run_delegation(RUN), db.query_run_plan(RUN), db.query_delegation_summary(7, None)):
        assert d["available"] is False and "newer core" in d["reason"]


# -- Shared mode: the caller's workspace run set ----------------------------------------------------------------------

from test_workspace_scope import _get, ws_world  # noqa: E402,F401  (the shared-mode world: ws_fin / ws_sup)


@requires_postgres
def test_shared_mode_caller_sees_only_own_runs(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        grand = _run(conn, parent=w.child)  # a grandchild of a ws_fin root
        conn.commit()
    own, foreign = w.fin[0], w.sup[0]
    for tail in ("delegation", "plan"):
        r = _get(w, "fin", f"/api/runs/{own}/{tail}", w.ws_fin)
        assert r.status_code == 200, r.text
        missing = _get(w, "fin", f"/api/runs/{uuid.uuid4()}/{tail}", w.ws_fin)
        f = _get(w, "fin", f"/api/runs/{foreign}/{tail}", w.ws_fin)
        assert f.status_code == 404 and f.content == missing.content
        # Grandchildren: the spend reads' run family (RUN_SET_SQL + direct children, Decision 24) leaves them out
        # (fails closed). These reads walk the tree from a visible root instead, and the RUN guard places a run in
        # the workspace of its nearest attributed ancestor (RUN_WORKSPACE_SQL), so a grandchild is the root's
        # workspace's: visible there, missing anywhere else.
        assert _get(w, "fin", f"/api/runs/{grand}/{tail}", w.ws_fin).status_code == 200
        g = _get(w, "sup", f"/api/runs/{grand}/{tail}", w.ws_sup)
        assert g.status_code == 404 and g.content == _get(w, "sup", f"/api/runs/{uuid.uuid4()}/{tail}",
                                                          w.ws_sup).content
    tree = _get(w, "fin", f"/api/runs/{own}/delegation", w.ws_fin).json()
    assert grand in {n["run_id"] for n in _nodes(tree["root"])}
    fin = _get(w, "fin", "/api/delegation/summary", w.ws_fin).json()
    sup = _get(w, "sup", "/api/delegation/summary", w.ws_sup).json()
    assert fin["runs"] == len(w.fin) and sup["runs"] == len(w.sup)
    # the same URL for a non-member of ws_fin: nothing, never the cached fin answer
    assert _get(w, "sup", "/api/delegation/summary", w.ws_fin).json()["runs"] == 0
    assert _get(w, "fin", "/api/delegation/summary", w.ws_fin).json()["runs"] == len(w.fin)


@requires_postgres
def test_summary_skips_nothing_but_a_span_cap_is_not_truncation(dsn, monkeypatch):
    """TypeStats' redo rate needs `redone` (agent spans): the summary reads them, and a span cap marks the redo
    figures partial without calling the summary truncated; the medians do not move."""
    import psycopg
    with psycopg.connect(dsn) as conn:
        _m1(conn)
        conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata) "
                     "SELECT gen_random_uuid(), 'h', started_at, ended_at, run_id, 'agent', 'Task', '{}'::jsonb "
                     "FROM cc_runs")
        conn.commit()
    db = _db(dsn)
    try:
        full = db.query_delegation_summary(7, None)
        monkeypatch.setattr(server, "AGENT_SPANS_LIMIT", 1)
        capped = db.query_delegation_summary(7, None)
    finally:
        db._pool.close()
    assert full["redone_partial"] is False and capped["redone_partial"] is True
    assert capped["truncated"] is False and capped["per_client"] == full["per_client"]


@requires_postgres
def test_summary_node_cap_cuts_at_whole_families(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _m1(conn)  # 5 runs each
        _m1(conn)
        _run(conn, client="codex")
        conn.commit()
    monkeypatch.setattr(server, "DELEGATION_SUMMARY_NODES", 6)
    db = _db(dsn)
    try:
        d = db.query_delegation_summary(7, None)
    finally:
        db._pool.close()
    assert d["truncated"] is True and d["roots_dropped"] >= 1 and d["runs"] + d["roots_dropped"] == 3
    cc = d["per_client"].get("claude-code")
    if cc:  # a kept family is whole: never a family cut mid-way
        assert cc["median_depth"] == 2 and cc["median_fan_out"] == 3
    assert sum(t["runs"] for t in d["types"]) == 4 * (cc["runs"] if cc else 0)


@requires_postgres
def test_a_descendant_of_another_workspace_is_redacted(ws_world):  # noqa: F811
    import psycopg
    from context_compiler import spend as sp
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        alien = _run(conn, parent=w.fin[0])
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (alien, w.ws_sup))
        _usage(conn, alien, 10, inp=50000)
        _usage(conn, w.fin[0], 10)
        conn.commit()
        own_cost = sp.spend(conn, sp.FAMILY_PRE, "'f'", {"ids": [w.fin[0], w.child]})["f"]["cost_usd"]
    d = _get(w, "fin", f"/api/runs/{w.fin[0]}/delegation", w.ws_fin).json()
    ids = {n["run_id"] for n in _nodes(d["root"])}
    assert alien not in ids and alien not in json.dumps(d)
    assert d["redacted_descendants"] == 1
    assert d["family_cost_usd"] == pytest.approx(own_cost, abs=1e-9)
    p = _get(w, "fin", f"/api/runs/{w.fin[0]}/plan", w.ws_fin).json()
    assert alien not in json.dumps(p) and p["redacted_descendants"] == 1
    s = _get(w, "fin", "/api/delegation/summary", w.ws_fin).json()
    assert alien not in json.dumps(s) and s["redacted_descendants"] == 1
    # sup's own view of that run is the RUN guard's decision, unchanged by this (the same as the run's own page)
    base = _get(w, "sup", f"/api/runs/{alien}", w.ws_sup).status_code
    assert _get(w, "sup", f"/api/runs/{alien}/delegation", w.ws_sup).status_code == base
    assert _get(w, "fin", f"/api/runs/{alien}/delegation", w.ws_fin).status_code == 404


@requires_postgres
def test_nested_foreign_runs_are_removed_whole_and_counted_once(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        alien = _run(conn, parent=w.fin[0])
        alien2 = _run(conn, parent=alien)  # a foreign run below a foreign run
        grand = _run(conn, parent=alien)   # an unattributed grandchild under the alien run
        for rid in (alien, alien2):
            conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                         (rid, w.ws_sup))
        conn.commit()
    for tail in ("delegation", "plan"):
        d = _get(w, "fin", f"/api/runs/{w.fin[0]}/{tail}", w.ws_fin).json()
        assert d["redacted_descendants"] == 1, tail
        assert not ({alien, alien2, grand} & set(json.dumps(d).replace('"', " ").split()))
    d = _get(w, "fin", f"/api/runs/{w.fin[0]}/delegation", w.ws_fin).json()
    assert not ({alien, alien2, grand} & {n["run_id"] for n in _nodes(d["root"])})
    assert "counted once" in d["redacted_note"]


def test_the_query_rechecks_the_callers_workspace():
    db = server._DashboardDB.__new__(server._DashboardDB)
    assert db._in_callers_workspace(None, RUN, None) is True
    assert db._in_callers_workspace(None, RUN, {"namespaces": [], "org_wide": False}) is False


def test_in_callers_workspace_with_a_workspace_key(monkeypatch):
    db = server._DashboardDB.__new__(server._DashboardDB)
    monkeypatch.setattr(db, "_root_workspaces", lambda conn, ids: ["ws_a"])
    assert db._in_callers_workspace(None, RUN, {"workspace": "ws_a"}) is True
    assert db._in_callers_workspace(None, RUN, {"workspace": "ws_b"}) is False
