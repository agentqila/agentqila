"""The embedded `run_state` record (ops slice O4): host/SDK facts, ids, enums and times only, stored in cc_run_events
(one heartbeat row per run, source and epoch), then read by GET /api/runs/ops as observed facts next to the proxy rows.
Postgres tests run on a scratch database."""
from __future__ import annotations

import time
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
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_rstate") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', 'Agents') "
                         "ON CONFLICT DO NOTHING", (WS,))
            conn.commit()
        yield dsn, psycopg


def _write(conn, batch):
    out = embedded_core.handle("ingest_check", batch=batch, facts=FACTS)
    assert out.get("ok") is True, out
    assert not out["refused"], out["refused"]
    b = runtime_api._Batch(conn, SimpleNamespace(workspace=WS, credential_id=None, principal="p_test"), "host1", time.time())
    return [b.write(r) for r in out["accepted"]]


def test_a_content_field_is_refused():
    out = embedded_core.handle("ingest_check", batch=[{"kind": "run_state", "run_id": "r", "ts": 1, "event": "progress",
                                                     "source": "embed", "seq": 1, "basis": "observed", "prompt": "x"}], facts=FACTS)
    assert out["accepted"] == [] and out["refused"][0]["code"] == "field_not_allowed"


def test_facts_are_stored_and_heartbeats_collapse(pg):
    dsn, psycopg = pg
    now = int(time.time() * 1000)
    rec = lambda **k: {"kind": "run_state", "run_id": "run_1", "source": "embed", "basis": "observed", "epoch": "p1", **k}  # noqa: E731
    import json
    batch = [rec(ts=now - 60_000, event="wait_start", seq=1, wait="user"),
             rec(ts=now - 50_000, event="heartbeat", seq=7), rec(ts=now - 10_000, event="heartbeat", seq=8),
             rec(ts=now - 60_000, event="wait_start", seq=1, wait="user")]  # a duplicate: kept once
    with psycopg.connect(dsn) as conn:
        assert _write(conn, batch) == [None, None, None, None]
        conn.commit()
        rows = conn.execute("SELECT kind, seq, (extract(epoch FROM ts) * 1000)::bigint, fact FROM cc_run_events "
                            "WHERE workspace_id = %s ORDER BY seq", (WS,)).fetchall()
    assert [(k, s) for k, s, _, _ in rows] == [("heartbeat", 0), ("wait_start", 1)]
    assert abs(rows[0][2] - (now - 10_000)) < 5 and rows[0][3]["ts"] == now - 10_000
    assert rows[1][3]["wait"] == "user" and rows[1][3]["basis"] == "observed"
    assert "prompt" not in json.dumps([r[3] for r in rows])


def test_the_ops_queue_reads_embedded_facts(pg):
    dsn, psycopg = pg
    import json
    now = int(time.time() * 1000)
    rec = lambda **k: {"kind": "run_state", "run_id": "run_2", "source": "embed", "basis": "observed", "epoch": "p1", **k}  # noqa: E731
    with psycopg.connect(dsn) as conn:
        _write(conn, [rec(ts=now - 120_000, event="activity_start", seq=1, activity="model", activity_id="q1"),
                                 rec(ts=now - 90_000, event="wait_start", seq=2, wait="approval", wait_ref="ap_9"),
                                 rec(ts=now - 5_000, event="heartbeat", seq=3)])
        conn.commit()
    from context_compiler.dashboard import server
    db = server._DashboardDB(dsn)
    try:
        d = db.query_runs_ops("needs-me")  # local mode (the default deployment): every workspace
    finally:
        db._pool.close()
    assert len(d["rows"]) == 1, d
    r = d["rows"][0]
    assert (r["state"], r["basis"], r["confidence"]) == ("waiting_approval", "observed", "high")
    assert "heartbeat" not in r["missing"] and d["counts"]["needs-me"] == 1
