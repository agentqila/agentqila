"""Control tower roll-up in local mode (plan 2026-11-20-control-tower-rollup): GET /api/monitor/org on a local install
counts runs that have no workspace attribution (they predate cc_run_workspaces) as ws_default's. Scratch Postgres only."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

import _local_ws_world as lw  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def dsn():
    with scratch_dsn("cc_ctr") as d:
        yield d


def _runs(dsn, attributed, unattributed, ws="ws_default"):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for i in range(attributed + unattributed):
            rid = str(uuid.uuid4())
            conn.execute("INSERT INTO cc_runs(run_id, errors, started_at) VALUES (%s, %s, now())", (rid, 1 if i == 0 else 0))
            if i < attributed:
                conn.execute("INSERT INTO cc_run_workspaces(run_id, workspace_id) VALUES (%s, %s)", (rid, ws))
        conn.commit()


def _org(w, **headers):
    r = w.client.get("/api/monitor/org", headers=w.h(w.admin, **headers))
    return r


def _counts(body):
    return body["figures"]["runs"], body["workspaces"][0]["figures"]["runs"]


def test_local_rollup_counts_unattributed_runs_as_ws_default(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    _runs(dsn, 2, 3)
    for hdr in ({}, {"X-CC-Workspace": "ws_default"}):
        r = _org(w, **hdr)
        assert r.status_code == 200, r.text
        assert _counts(r.json()) == (5, 5), hdr


def test_local_insights_count_unattributed_runs_too(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    _runs(dsn, 1, 2)
    r = w.client.get("/api/monitor/insights", headers=w.h(w.admin))
    assert r.status_code == 200, r.text
    assert r.json()["savings"]["runs"] == 3


def test_attributed_to_another_workspace_stays_out_of_ws_default(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    r = w.client.post("/api/account/workspaces", headers=w.h(w.admin), json={"name": "Second"})
    assert r.status_code == 200, r.text
    _runs(dsn, 4, 1, ws=r.json()["id"])
    assert _counts(_org(w).json()) == (1, 1)
