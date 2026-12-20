"""The Overview's "Pipeline across runs" graph scoped to a run, a session or one agent, on a scratch Postgres database:
the scoped graph equals the Overview graph over the same steps, the click-through is limited to the scope, and no route
reads another workspace's runs (leakage)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store

pytestmark = requires_postgres

NOW = datetime.now(timezone.utc)


def _seed(c, ids):
    """Runs: a (+ subagent a_sub) and b in sess-1, other in sess-2. One request per step row."""
    def run(key, parent, session, title):
        c.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, session_id, client, title, model, started_at,"
                  " ended_at, requests) VALUES (%s, %s, %s, %s, 'claude-code', %s, 'm', %s, %s, 1)",
                  (ids[key], ids.get(parent), "tu1" if parent else "", session, title,
                   NOW - timedelta(days=3), NOW - timedelta(days=3) + timedelta(minutes=5)))
    run("a", None, "sess-1", "first")
    run("a_sub", "a", "", "sub")
    run("b", None, "sess-1", "second")
    run("other", None, "sess-2", "elsewhere")

    def step(key, comp, action, before=0, after=0, hours_ago=1.0):
        c.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id, turn_seq, tokens_before,"
                  " tokens_after, detail, decision) VALUES (%s, %s, 1, %s, %s, %s, 1, %s, %s, %s, %s)",
                  (NOW - timedelta(hours=hours_ago), str(uuid.uuid4()), comp, action, ids[key], before, after,
                   json.dumps({"usd_saved": 0.01}), "did something"))
    step("a", "log_collapse", "applied", 500, 200)
    step("a", "log_collapse", "passed")
    step("a_sub", "dedup", "applied", 200, 100)
    step("b", "log_collapse", "applied", 100, 50, hours_ago=100.0)   # outside 24h and 7d... inside 7d? 100h < 168h
    step("b", "forward", "error")
    step("other", "log_collapse", "applied", 1000, 100)
    step("other", "forward", "applied")


@pytest.fixture
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn("cc_pipescope") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            ids = {k: str(uuid.uuid4()) for k in ("a", "a_sub", "b", "other")}
            _seed(c, ids)
            c.commit()
        yield _DashboardDB(d), ids, d


def _node(g, node_id):
    return next(n for n in g["nodes"] if n["id"] == node_id)


def test_scoped_graph_equals_the_overview_graph_over_the_same_steps(world):
    db, ids, _ = world
    since = datetime(2000, 1, 1, tzinfo=timezone.utc)
    scoped = db.query_pipeline_graph(list(ids.values()), since)
    overall = db.query_trace_graph(since, detail=False)
    from context_compiler.trace import build_graph
    whole = build_graph(overall["components"], overall["actions"], overall["requests"], since.isoformat(), [],
                        overall.get("decisions"), overall.get("substages"))
    assert scoped == whole, "all four runs = every step in the database: the same graph"
    assert scoped["requests"] == 7


def test_a_run_graph_counts_only_its_family(world):
    db, ids, _ = world
    since = datetime(2000, 1, 1, tzinfo=timezone.utc)
    g = db.query_pipeline_graph([ids["a"], ids["a_sub"]], since)
    assert g["requests"] == 3
    assert _node(g, "log_collapse")["ran"] == 2 and _node(g, "dedup")["ran"] == 1
    assert _node(g, "forward")["ran"] == 0, "a stage of another run does not leak in"


def test_the_range_bounds_the_scope(world):
    db, ids, _ = world
    day = NOW - timedelta(hours=24)
    g = db.query_pipeline_graph([ids["b"]], day)
    assert g["requests"] == 1 and _node(g, "forward")["errors"] == 1  # the 100 h old step is outside 24 h
    assert db.query_pipeline_graph([ids["b"]], datetime(2000, 1, 1, tzinfo=timezone.utc))["requests"] == 2


def test_the_click_through_is_limited_to_the_scope(world):
    db, ids, _ = world
    since = datetime(2000, 1, 1, tzinfo=timezone.utc)
    own = db.query_fired("log_collapse", ["applied"], since, 200, run_ids=[ids["a"]])
    assert len(own["requests"]) == 1 and [r["run_id"] for r in own["runs"]] == [ids["a"]]
    assert own["summary"]["by_action"] == {"applied": 1, "passed": 1}
    both = db.query_fired("log_collapse", ["applied"], since, 200)
    assert len(both["requests"]) == 3, "unscoped (the Overview) is unchanged"
    nobody = db.query_fired("log_collapse", ["applied"], since, 200, run_ids=[str(uuid.uuid4())])
    assert nobody["requests"] == [] and nobody["runs"] == []


def test_graph_doc_through_the_rust_scope_and_the_empty_state(world):
    db, ids, _ = world
    from context_compiler.dashboard import pipeline_scope as ps
    d = ps.graph_doc(db, "session", [ids["a"], ids["a"].upper(), ids["a_sub"]], "all")
    assert d["scope"]["runs"] == 2 and d["scope"]["state"] == "ok" and d["graph"]["requests"] == 3  # duplicate id counted once
    e = ps.graph_doc(db, "agent", [], "all")
    assert e["graph"] is None and e["scope"]["state"] == "empty" and e["scope"]["reason"].startswith("no pipeline data")
    quiet = ps.graph_doc(db, "run", [str(uuid.uuid4())], "24h")
    assert quiet["graph"]["requests"] == 0, "runs with no traced step in the range: a graph with no requests (the page says so)"
    with pytest.raises(RuntimeError):
        ps.graph_doc(db, "run", ["x'; drop table cc_runs;--"], "all")


def test_a_workspace_run_set_keeps_other_runs_out_of_the_scope(world):
    import psycopg
    db, ids, dsn = world
    with psycopg.connect(dsn) as c:
        cat = store.create_catalog(c, "Finance", "setup")
        ns = store.create_namespace(c, cat, "Payroll", "setup")
        store.assign_runs(c, ns, [ids["a"], ids["b"]], "setup")
        c.commit()
    mine = {"workspace": "ws_default", "namespaces": [ns], "org_wide": False}
    nothing = {"workspace": "ws_default", "namespaces": [], "org_wide": False}
    from context_compiler.dashboard import pipeline_scope as ps
    seen = [str(r[0]) for r in db.resolve_scope({"runs": [], "session": "sess-1"}, mine)]
    assert sorted(seen) == sorted([ids["a"], ids["a_sub"], ids["b"]])
    assert ps.graph_doc(db, "session", seen, "all")["graph"]["requests"] == 5
    assert db.resolve_scope({"runs": [ids["other"]], "session": ""}, mine) == [], "another namespace's run is not resolvable"
    assert db.resolve_scope({"runs": [ids["a"]], "session": ""}, nothing) == []


def test_agent_runs_are_the_workspaces_own_run_facts(world):
    import psycopg
    db, ids, dsn = world
    from context_compiler import application_store
    from context_compiler.dashboard import pipeline_scope as ps
    with psycopg.connect(dsn) as c:
        c.execute(application_store.SCHEMA)
        for run, ws, app in ((ids["a"], "ws_a", "app_1"), (ids["b"], "ws_a", "app_2"), (ids["other"], "ws_b", "app_9")):
            c.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id) VALUES (%s, 'planner', %s, %s)",
                      (run, ws, app))
        c.commit()
        assert set(ps.agent_run_ids(c, "ws_a", "planner")) == {ids["a"], ids["b"]}
        assert ps.agent_run_ids(c, "ws_a", "planner", "app_1") == [ids["a"]]
        assert ps.agent_run_ids(c, "ws_b", "planner") == [ids["other"]], "the same agent name in another workspace is another agent"
        assert ps.agent_run_ids(c, "ws_a", "nobody") == []
        # the agent graph of ws_a never contains ws_b's steps
        g = ps.graph_doc(db, "agent", ps.agent_run_ids(c, "ws_a", "planner"), "all")["graph"]
        assert g["requests"] == 4 and _node(g, "forward")["ran"] == 1  # a: 2, b: 2; ws_b's 'other' steps are absent
