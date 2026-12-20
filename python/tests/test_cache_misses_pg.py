"""cc_cache_misses on a scratch Postgres database: the writer's SQL, the summary's counts (by cause, would-block at a
limit, unpriced, top conversations) and the workspace filter."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def _rows(run):
    base = {"run_id": run, "root_run_id": run, "request_id": None, "model": "claude-sonnet-5-5", "ttl_1h": False}
    return [
        {**base, "conversation_id": "c1", "cause": "system_changed", "action": "warned", "prefix_tokens": 400000,
         "est_usd": 1.4, "priced": True},
        {**base, "conversation_id": "c1", "cause": "ttl_expired", "action": "warned", "prefix_tokens": 100000,
         "est_usd": 0.35, "priced": True},
        {**base, "conversation_id": "c2", "cause": "history_edited", "action": "blocked", "prefix_tokens": 900000,
         "est_usd": 3.1, "priced": True},
        {**base, "conversation_id": "c2", "cause": "ours", "action": "reverted", "prefix_tokens": 900000,
         "est_usd": 3.1, "priced": True},
        {**base, "conversation_id": "c3", "cause": "model_changed", "action": "warned", "prefix_tokens": 5000,
         "est_usd": None, "priced": False},
        {**base, "conversation_id": "c3", "cause": "first_request", "action": "allowed", "prefix_tokens": 0,
         "est_usd": 0.0, "priced": True},
    ]


def test_writer_sql_and_summary_counts():
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import INSERT_CACHE_MISS_SQL, SCHEMA_SQL
    run = str(uuid.uuid4())
    with scratch_dsn("cc_cm") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            for r in _rows(run):
                c.execute(INSERT_CACHE_MISS_SQL, r)

            class Pool:
                def connection(self):
                    return psycopg.connect(dsn)
            db = server._DashboardDB.__new__(server._DashboardDB)
            db._pool = Pool()
            out = db.cache_miss_summary("24h", 1.0)
        by = {r["cause"]: r for r in out["by_cause"]}
        assert by["system_changed"]["would_block"] == 1 and by["history_edited"]["would_block"] == 1
        # `ours` and `first_request` are never blocked whatever the limit; ttl_expired 0.35 is under $1
        assert by["ours"]["would_block"] == 0 and by["first_request"]["would_block"] == 0
        assert by["ttl_expired"]["would_block"] == 0
        assert by["model_changed"]["unpriced"] == 1 and by["model_changed"]["would_block"] == 0
        assert round(sum(r["extra_usd"] for r in out["by_cause"]), 2) == 7.95
        assert out["by_cause"][0]["cause"] in ("history_edited", "ours")  # ordered by extra cost
        assert [c["conversation_id"] for c in out["top_conversations"]] == ["c2", "c1", "c3"]
        assert all(c["top_cause"] != "first_request" for c in out["top_conversations"])
        assert out["by_action"]["blocked"] == 1 and out["by_action"]["reverted"] == 1
        with psycopg.connect(dsn, autocommit=True) as c:
            db2 = server._DashboardDB.__new__(server._DashboardDB)
            db2._pool = Pool()
            low = db2.cache_miss_summary("24h", 0.2)
        assert {r["cause"]: r["would_block"] for r in low["by_cause"]}["ttl_expired"] == 1


def test_observed_misses_are_the_predictions_whose_response_read_nothing():
    """A guard row is a prediction. It is observed only when cc_llm_usage shows the request read 0 cached tokens;
    a request whose response still read the cache is counted as predicted-but-hit, and a row with no usage row is neither."""
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import INSERT_CACHE_MISS_SQL, SCHEMA_SQL
    run = str(uuid.uuid4())
    reqs = [str(uuid.uuid4()) for _ in range(3)]
    with scratch_dsn("cc_cm") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            base = {"run_id": run, "root_run_id": run, "model": "claude-sonnet-5-5", "ttl_1h": False,
                    "conversation_id": "c1", "cause": "history_edited", "action": "warned", "prefix_tokens": 1000,
                    "est_usd": 2.0, "priced": True}
            for rq in reqs:
                c.execute(INSERT_CACHE_MISS_SQL, {**base, "request_id": rq})
            for rq, read in ((reqs[0], 0), (reqs[1], 900)):  # reqs[2] has no usage row
                c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens, cache_write_tokens,"
                          " output_tokens, run_id, request_id) VALUES ('a', 'm', 10, %s, 0, 5, %s, %s)", (read, run, rq))

            class Pool:
                def connection(self):
                    return psycopg.connect(dsn)
            db = server._DashboardDB.__new__(server._DashboardDB)
            db._pool = Pool()
            out = db.cache_miss_summary("24h", 1.0)
        row = out["by_cause"][0]
        assert (row["count"], row["observed"], row["still_hit"]) == (3, 1, 1)  # predicted 3, observed 1
        assert row["observed_usd"] == 2.0 and row["extra_usd"] == 6.0
        assert out["first_row_at"]


def test_quality_alerts_honour_the_range():
    import psycopg
    from datetime import datetime, timedelta, timezone
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_qa") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            for age in (timedelta(hours=2), timedelta(days=3), timedelta(days=20)):
                c.execute("INSERT INTO cc_quality_alerts (agent_id, timestamp, recent_avg, baseline_avg, delta_pct,"
                          " recent_count, baseline_count, window_minutes, baseline_hours) VALUES ('a', %s, 0.4, 0.8, -50, 5, 50, 60, 24)",
                          (now - age,))

            class Pool:
                def connection(self):
                    return psycopg.connect(dsn)
            db = server._DashboardDB.__new__(server._DashboardDB)
            db._system_connection = Pool().connection
            assert len(db.query_quality_alerts(20)) == 3
            assert len(db.query_quality_alerts(20, since=now - timedelta(hours=24))) == 1
            assert len(db.query_quality_alerts(20, since=now - timedelta(days=7))) == 2
