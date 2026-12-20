"""Overview Evaluation and Observability tiles: aggregates, workspace scoping, honest minimum-data states."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from context_compiler.dashboard import server as srv  # noqa: E402


def test_evaluation_aggregate_and_coverage():
    e = srv.overview_evaluation(40, 0.81234, 200, 2)
    assert (e["avg_score"], e["scored"], e["calls"], e["coverage_pct"], e["drift_agents"]) == (0.8123, 40, 200, 20.0, 2)
    assert e["estimate"] is True


def test_evaluation_nothing_scored_has_no_average():
    e = srv.overview_evaluation(0, None, 50, None)
    assert e["avg_score"] is None and e["coverage_pct"] == 0.0 and e["drift_agents"] is None
    assert srv.overview_evaluation(0, None, 0, 0)["coverage_pct"] == 0.0


def test_observability_aggregate_without_latency_or_requests():
    o = srv.overview_observability(200, 5, 150, 800.2, 2400.7, 5000)
    assert (o["ok_pct"], o["p50_ms"], o["p95_ms"], o["p99_ms"], o["latency_calls"]) == (97.5, 800, 2401, 5000, 150)
    assert o["stalled"] is None  # no stored fact for a stalled run: never invented
    none = srv.overview_observability(0, 0, 0, None, None, None)
    assert none["ok_pct"] is None and none["p95_ms"] is None


def test_tile_states_come_from_the_rust_core():
    core = pytest.importorskip("context_compiler._core")
    if not hasattr(core, "overview_tile_states"):
        pytest.skip("compiled core predates overview_tile_states")
    ev = srv.overview_evaluation(0, None, 10, 0)
    ob = srv.overview_observability(100, 10, 100, 1, 2, 3)
    srv.overview_tile_states(ev, ob)
    assert ev["state"] == "needs_data" and ob["state"] == "act" and ob["watch"]


class _Cur:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Conn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if "cc_cbe_evaluations" in sql:
            return _Cur((4, 0.5))
        if "cc_trace_steps" in sql:
            return _Cur((10, 1))
        return _Cur((8, 100.0, 900.0, 1200.0))


class _Pool:
    def __init__(self):
        self.log = []

    def connection(self):
        return _Conn(self.log)


def _overview_db():
    cls = next(c for c in vars(srv).values() if isinstance(c, type) and hasattr(c, "_overview_eval_obs"))
    db = cls.__new__(cls)
    db._pool = _Pool()
    return db


def test_org_overview_reads_drift_and_workspace_overview_does_not():
    from datetime import datetime, timezone
    db = _overview_db()
    db.check_quality_drift = lambda: [{"agent_id": "a"}]
    since = datetime.now(timezone.utc)
    org = db._overview_eval_obs(since, "", {}, 40, drift=True)
    assert org["evaluation"]["drift_agents"] == 1 and org["evaluation"]["coverage_pct"] == 10.0
    assert org["observability"]["ok_pct"] == 90.0 and org["observability"]["p95_ms"] == 900
    assert all(" AND run_id IN" not in sql for sql, _ in db._pool.log)
    ws = db._overview_eval_obs(since, " AND run_id IN (X)", {"workspace": "w"}, 40, drift=False)
    assert ws["evaluation"]["drift_agents"] is None
    assert sum(" AND run_id IN (X)" in sql for sql, _ in db._pool.log) == 3


def test_a_failed_read_leaves_the_tiles_out():
    db = _overview_db()
    db._pool = None
    assert db._overview_eval_obs(None, "", {}, 0, drift=False) == {}
