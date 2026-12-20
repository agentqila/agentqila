"""The embedded `agent` record on the control plane (plan Task 14): the Rust check refuses anything but ids, one label,
counts and a bool (no plan item title fits); an accepted record creates the child run with its parent link, so the
delegation and plan APIs return the embedded run tree with no code change; the plan tally becomes one counts-only
snapshot when it changed. Postgres tests run on a scratch database."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import embedded_core, runtime_api

pytestmark = requires_postgres

WS = "ws_agents"
FACTS = {"org": "org_default", "workspace": WS, "principal": "fin", "chain": ["fin"]}


@pytest.fixture
def pg():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_agentrec") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            from context_compiler import catalog_store as store
            store.ensure_schema(conn)
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', 'Agents') ON CONFLICT DO NOTHING", (WS,))
            conn.commit()
        yield dsn, psycopg


def _check(batch):
    out = embedded_core.handle("ingest_check", batch=batch, facts=FACTS)
    assert out.get("ok") is True, out
    return out


def _write(conn, rows):
    caller = SimpleNamespace(workspace=WS, credential_id=None, principal="p_test")
    b = runtime_api._Batch(conn, caller, "host1", time.time())
    return [b.write(r) for r in rows]


def _agent(run, **kw):
    return {"kind": "agent", "run_id": run, "ts": 5, **kw}


def test_the_check_refuses_titles_text_and_wrong_types():
    bad = [
        _agent("r", plan={"rotate the production token": 1}),
        _agent("r", plan={"pending": "rotate the token"}),
        _agent("r", todo_title="rotate the token"),
        _agent("r", plan_text="x"),
        _agent("r", spawns="two"),
        _agent("r", planned=1),
        _agent("r", subagent_type="two  spaces"),
        {"kind": "agent", "ts": 5},
    ]
    out = _check(bad)
    assert not out["accepted"] and len(out["refused"]) == len(bad)
    assert {r["code"] for r in out["refused"]} <= {"invalid_field", "field_not_allowed", "missing_field"}
    ok = _check([_agent("run_1", parent_run_id="run_0", subagent_type="Explore",
                        plan={"pending": 1, "in_progress": 1, "completed": 2, "other": 0}, replans=1, spawns=2,
                        depth=1, tool_errors=0, retries=0, turns=3, planned=True)])
    assert len(ok["accepted"]) == 1 and ok["accepted"][0]["run_id"] == f"ws:{WS}/run_1"


def test_an_agent_record_builds_the_run_tree_and_one_plan_snapshot_per_change(pg):
    dsn, psycopg = pg
    rows = _check([
        {"kind": "run_begin", "run_id": "run_main", "ts": 1},
        _agent("run_main", spawns=2, depth=0, turns=2, planned=True,
               plan={"pending": 1, "in_progress": 1, "completed": 0, "other": 0}),
        {"kind": "run_begin", "run_id": "run_main.sub-a", "ts": 2, "parent_run_id": "run_main"},
        _agent("run_main.sub-a", parent_run_id="run_main", subagent_type="Explore", depth=1, turns=1, tool_errors=2),
    ])["accepted"]
    with psycopg.connect(dsn) as conn:
        assert _write(conn, rows) == [None] * 4
        conn.commit()
        main = runtime_api.run_uuid(WS, f"ws:{WS}/run_main")
        sub = runtime_api.run_uuid(WS, f"ws:{WS}/run_main.sub-a")
        row = conn.execute("SELECT parent_run_id::text, agent_type, errors, turns FROM cc_runs WHERE run_id = %s::uuid", (sub,)).fetchone()
        assert row == (main, "Explore", 2, 1)
        assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s::uuid", (main,)).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots WHERE run_id = %s::uuid", (main,)).fetchone()[0] == 1
        # the same tally again: nothing new; a changed tally: a second snapshot
        again = _check([_agent("run_main", turns=3, plan={"pending": 1, "in_progress": 1, "completed": 0, "other": 0})])["accepted"]
        changed = _check([_agent("run_main", turns=4, plan={"pending": 0, "in_progress": 1, "completed": 1, "other": 0})])["accepted"]
        _write(conn, again)
        assert conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots WHERE run_id = %s::uuid", (main,)).fetchone()[0] == 1
        _write(conn, changed)
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots WHERE run_id = %s::uuid", (main,)).fetchone()[0] == 2
        assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s::uuid", (main,)).fetchone()[0] == 4


def test_the_delegation_and_plan_apis_return_the_embedded_tree_unchanged(pg):
    from context_compiler.dashboard import server
    dsn, psycopg = pg
    rows = _check([
        {"kind": "run_begin", "run_id": "run_main", "ts": 1},
        _agent("run_main", planned=True, plan={"pending": 1, "in_progress": 0, "completed": 1, "other": 0}),
        {"kind": "run_begin", "run_id": "run_main.sub-a", "ts": 2, "parent_run_id": "run_main"},
        _agent("run_main.sub-a", parent_run_id="run_main", subagent_type="Explore"),
        {"kind": "run_begin", "run_id": "run_main.sub-b", "ts": 3, "parent_run_id": "run_main"},
        _agent("run_main.sub-b", parent_run_id="run_main", subagent_type="Plan"),
    ])["accepted"]
    with psycopg.connect(dsn) as conn:
        _write(conn, rows)
        conn.commit()
    main = runtime_api.run_uuid(WS, f"ws:{WS}/run_main")
    db = server._DashboardDB(dsn)
    try:
        d = db.query_run_delegation(main)
        p = db.query_run_plan(main)
    finally:
        db._pool.close()
    assert d["available"] is True and d["subagents"] == 2 and d["root"]["fan_out"] == 2
    assert p["recorded"] is True and p["snapshots"][0]["completed"] == 1 and p["snapshots"][0]["items"] == 2
    assert {a["label"] for a in p["agents"]} == {"Explore", "Plan"}


def test_the_agent_kind_is_known_to_the_handlers():
    import inspect
    assert '"agent": self.agent' in inspect.getsource(runtime_api._Batch.write)
    assert uuid.UUID(runtime_api.run_uuid(WS, f"ws:{WS}/x"))


def _plan(p, i, o, c, **kw):
    return {"kind": "agent", "run_id": "run_main", "ts": 5, "planned": True,
            "plan": {"pending": p, "in_progress": i, "completed": c, "other": o}, **kw}


def test_plan_snapshots_are_capped_per_run_and_statuses_are_capped(pg):
    dsn, psycopg = pg
    a, b = (_check([_plan(1, 1, 0, 0)])["accepted"], _check([_plan(0, 1, 0, 1)])["accepted"])
    big = _check([_plan(600, 0, 0, 0)])["accepted"]
    with psycopg.connect(dsn) as conn:
        run = runtime_api.run_uuid(WS, f"ws:{WS}/run_main")
        codes = []
        for i in range(runtime_api.PLAN_SNAPSHOTS_PER_RUN + 5):  # alternating tallies: every one is a change
            codes += _write(conn, a if i % 2 == 0 else b)
        n = conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots WHERE run_id = %s::uuid", (run,)).fetchone()[0]
        assert n == runtime_api.PLAN_SNAPSHOTS_PER_RUN
        assert codes[:runtime_api.PLAN_SNAPSHOTS_PER_RUN] == [None] * runtime_api.PLAN_SNAPSHOTS_PER_RUN
        # past the cap a changed tally is refused; one equal to the last stored is no change, so it is accepted unstored
        assert codes[runtime_api.PLAN_SNAPSHOTS_PER_RUN:] == ["plan_snapshot_cap", None, "plan_snapshot_cap", None, "plan_snapshot_cap"]
        # a refused record writes nothing else (turns stay as they were)
        assert _write(conn, _check([_plan(2, 0, 0, 0, turns=9)])["accepted"]) == ["plan_snapshot_cap"]
        assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s::uuid", (run,)).fetchone()[0] != 9
    # a 600-item plan keeps the count and at most PLAN_STATUSES_MAX status codes
    with psycopg.connect(dsn) as conn2:
        conn2.execute("DELETE FROM cc_plan_snapshots")
        assert _write(conn2, big) == [None]
        items, statuses = conn2.execute("SELECT items, cardinality(statuses) FROM cc_plan_snapshots").fetchone()
        assert (items, statuses) == (600, runtime_api.PLAN_STATUSES_MAX)


def test_an_empty_or_oversized_plan_is_refused_not_dropped(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        assert _write(conn, _check([_plan(0, 0, 0, 0)])["accepted"]) == ["invalid_plan"]
        assert _write(conn, _check([_plan(1001, 0, 0, 0)])["accepted"]) == ["invalid_plan"]
        assert _write(conn, _check([_plan(1000, 0, 0, 0)])["accepted"]) == [None]
        assert conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots").fetchone()[0] == 1


def test_a_parent_in_another_workspace_is_refused(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_other', 'org_default', 'Other') ON CONFLICT DO NOTHING")
        # a run that this workspace's ids map to, owned by another workspace
        foreign = runtime_api.run_uuid(WS, f"ws:{WS}/run_p")
        conn.execute("INSERT INTO cc_runs (run_id, title) VALUES (%s::uuid, 'x')", (foreign,))
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s::uuid, 'ws_other', 'seed')", (foreign,))
        conn.commit()
        rec = _check([_agent("run_child", parent_run_id="run_p", turns=1)])["accepted"]
        assert _write(conn, rec) == ["record_scope_mismatch"]
        assert conn.execute("SELECT COUNT(*) FROM cc_runs WHERE parent_run_id = %s::uuid", (foreign,)).fetchone()[0] == 0


def test_a_repeated_identical_agent_batch_adds_no_rows(pg):
    dsn, psycopg = pg
    rows = _check([_plan(1, 1, 0, 0, turns=2), _agent("run_main.sub-a", parent_run_id="run_main", subagent_type="Explore", turns=1)])["accepted"]
    with psycopg.connect(dsn) as conn:
        for _ in range(4):
            assert _write(conn, rows) == [None, None]
        assert conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM cc_runs").fetchone()[0] == 2
