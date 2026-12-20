"""The embedded `exec` record (execution lifecycle event, plan Task 3): validated by the Rust ingest check, stored
append-only in cc_exec_events, idempotent on (workspace, event_id), isolated per workspace. Postgres tests run on a
scratch database."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import embedded_core, runtime_api

pytestmark = requires_postgres

WS, WS2 = "ws_agents", "ws_other"


def facts(ws):
    return {"org": "org_default", "workspace": ws, "principal": "fin", "chain": ["fin"]}


@pytest.fixture
def pg():
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_exec") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            for ws in (WS, WS2):
                conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s) "
                             "ON CONFLICT DO NOTHING", (ws, ws))
            conn.commit()
        yield dsn, psycopg


def write(conn, batch, ws=WS):
    out = embedded_core.handle("ingest_check", batch=batch, facts=facts(ws))
    assert out.get("ok") is True, out
    assert not out["refused"], out["refused"]
    b = runtime_api._Batch(conn, SimpleNamespace(workspace=ws, credential_id=None, principal="p_test"), "host1", time.time())
    return [b.write(r) for r in out["accepted"]]


def ev(event_id, exec_id="e1", phase="started", type="tool", run_id="run_1", **kw):
    return {"kind": "exec", "v": 1, "event_id": event_id, "run_id": run_id, "ts": int(time.time() * 1000),
            "exec_id": exec_id, "type": type, "phase": phase, **kw}


def count(conn, ws=WS):
    return conn.execute("SELECT count(*) FROM cc_exec_events WHERE workspace_id = %s", (ws,)).fetchone()[0]


def test_duplicate_event_id_stored_once(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        first = ev("ev_1", op_id="op1", attempt=1, retry_layer="tool", links=["a", "b"], error_class="Timeout")
        assert write(conn, [first, first]) == [None, None]
        assert write(conn, [first]) == [None]  # a later upload repeats it: accepted, no new row
        conn.commit()
        assert count(conn) == 1
        row = conn.execute("SELECT exec_id, type, phase, op_id, attempt, links, fact FROM cc_exec_events").fetchone()
    assert row[:6] == ("e1", "tool", "started", "op1", 1, ["a", "b"])
    assert row[6]["retry_layer"] == "tool" and row[6]["error_class"] == "Timeout"
    assert "args" not in row[6] and "prompt" not in row[6]


def test_events_of_different_ids_are_all_kept_in_any_order(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, [ev("ev_b", exec_id="child", parent_exec_id="root", type="agent"),
                     ev("ev_a", exec_id="root", type="workflow")])
        conn.commit()
        assert count(conn) == 2


def test_other_workspace_run_refused(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        # a run that WS owns, claimed by WS2's upload: the owner row names another workspace
        victim = runtime_api.run_uuid(WS2, "run_x")
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s::uuid, %s)", (victim, WS))
        assert write(conn, [ev("ev_x", run_id="run_x")], ws=WS2) == ["record_scope_mismatch"]
        conn.commit()
        assert count(conn, WS2) == 0 and count(conn, WS) == 0


def test_same_exec_id_in_two_workspaces_isolated(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        # the same event_id, run id and exec_id in two workspaces: two rows, two runs, no collision
        write(conn, [ev("ev_1", phase="succeeded")], ws=WS)
        write(conn, [ev("ev_1", phase="failed", error_class="Boom")], ws=WS2)
        conn.commit()
        rows = dict(conn.execute("SELECT workspace_id, phase FROM cc_exec_events").fetchall())
        runs = {r[0] for r in conn.execute("SELECT run_id FROM cc_exec_events").fetchall()}
    assert rows == {WS: "succeeded", WS2: "failed"} and len(runs) == 2


def test_a_content_field_is_refused():
    out = embedded_core.handle("ingest_check", batch=[ev("ev_9", args="rm -rf")], facts=facts(WS))
    assert out["accepted"] == [] and out["refused"], out


def test_flat_run_without_exec_events_still_reads(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        out = write(conn, [{"kind": "run_begin", "run_id": "flat_1", "ts": int(time.time() * 1000)}])
        conn.commit()
        assert out == [None]
        assert count(conn) == 0
        assert conn.execute("SELECT count(*) FROM cc_runs WHERE run_id = %s::uuid",
                            (runtime_api.run_uuid(WS, "flat_1"),)).fetchone()[0] == 1
