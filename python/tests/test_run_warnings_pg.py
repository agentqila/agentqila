"""Warnings & guard drill-down against a scratch Postgres: the headline is the Runs list number, groups are
per-component distinct-request counts. Needs CC_TEST_POSTGRES_DSN (a scratch database is created and dropped)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def _seed(dsn):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1).close()  # the full schema
    run, r1, r2, r3 = (str(uuid.uuid4()) for _ in range(4))
    t0 = datetime.now(timezone.utc) - timedelta(minutes=5)
    with psycopg.connect(dsn) as conn:
        # warned = 1: only r1 counts (run_delta ignores the guard components, so r2 adds nothing)
        conn.execute("""INSERT INTO cc_runs (run_id, title, started_at, ended_at, warned, blocked)
                        VALUES (%s, 't', %s, %s, 1, 0)""", (run, t0, t0 + timedelta(minutes=1)))
        steps = [(r1, 1, "pii", "warned", 1), (r1, 2, "secrets", "warned", 1),   # one request, two components
                 (r1, 3, "pii", "warned", 1),                                     # same component twice: still one request
                 (r2, 1, "runaway_guard", "blocked", 2), (r3, 1, "compiler", "applied", 3)]
        for i, (req, seq, comp, action, turn) in enumerate(steps):
            conn.execute("""INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id, turn_seq)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                         (t0 + timedelta(seconds=i), req, seq, comp, action, run, turn))
        conn.commit()
    return run, r1, r2


def test_headline_equals_the_list_row_and_groups_count_distinct_requests():
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn() as dsn:
        run, r1, r2 = _seed(dsn)
        db = _DashboardDB(dsn)
        try:
            row = next(r for r in db.query_runs(datetime.now(timezone.utc) - timedelta(days=1), 10, "recent", "")
                       if r["run_id"] == run)
            d = db.query_run_warnings(run)
            page = db.query_run_warning_items(run, "pii", 0, 10)
        finally:
            db._pool.close()
    # row number == headline
    assert d["totals"]["warnings"] == row["total_warnings"] == 1
    groups = {g["component"]: g for g in d["warnings"]}
    # a request with two warning components counts once in the headline and once in each group
    assert groups["pii"]["requests"] == 1 and groups["secrets"]["requests"] == 1
    assert [i["request_id"] for i in groups["pii"]["items"]] == [r1]
    # runaway_guard is its own group, not hidden
    assert groups["runaway_guard"]["requests"] == 1 and groups["runaway_guard"]["blocked"] == 1
    assert "compiler" not in groups  # only components that warned or blocked
    # every request the counters saw has trace rows
    assert d["ungrouped"]["warnings"] == 0
    assert [i["request_id"] for i in page["items"]] == [r1] and page["has_more"] is False
