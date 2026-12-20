"""Runs sorted by cost (the Overview's top runs) follow the recomputed cost that is shown, not the stored cache."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def test_top_runs_are_ordered_by_the_recomputed_cost():
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    cheap_stored_high, real_high = str(uuid.uuid4()), str(uuid.uuid4())
    with scratch_dsn("cc_srt") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            # the stored write-time cost says A > B, the usage rows say B > A
            for rid, stored, tokens in ((cheap_stored_high, 99.0, 1000), (real_high, 0.01, 2_000_000)):
                c.execute("INSERT INTO cc_runs (run_id, model, started_at, ended_at, requests, cost_usd) VALUES (%s, 'claude-sonnet-5-5', %s, %s, 1, %s)",
                          (rid, now - timedelta(hours=1), now, stored))
                c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id, request_id, created_at)"
                          " VALUES ('ag', 'claude-sonnet-5-5', %s, 10, %s, %s, %s)", (tokens, rid, str(uuid.uuid4()), now))

            class Pool:
                def connection(self):
                    return psycopg.connect(dsn)
            db = server._DashboardDB.__new__(server._DashboardDB)
            db._pool = Pool()
            top = db.query_runs(now - timedelta(hours=24), 2, "cost", "")
    assert [r["run_id"] for r in top] == [real_high, cheap_stored_high]
    assert top[0]["total_cost_usd"] > top[1]["total_cost_usd"]
