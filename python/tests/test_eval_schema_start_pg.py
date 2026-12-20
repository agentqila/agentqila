"""release-4 review: the start-time eval DDL waits at most lock_timeout for a held lock and fails open (logged), the
constraint lookup is schema-bound, and the drift / production reads use the partial production index. Needs
CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import logging
import threading

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_runner as er

pytestmark = requires_postgres


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    def connection(self):
        import psycopg
        return psycopg.connect(self.dsn)


def _db(dsn):
    from context_compiler.dashboard.server import _DashboardDB
    db = _DashboardDB.__new__(_DashboardDB)
    db._pool = _Pool(dsn)
    return db


def test_the_start_ddl_gives_up_after_the_lock_timeout_when_a_table_is_locked(caplog, monkeypatch):
    import psycopg
    import time
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "EVAL_DDL_LOCK_TIMEOUT", "300ms", raising=False)
    with scratch_dsn("cc_evlock") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            er.ensure_schema(c)
            c.execute("CREATE TABLE IF NOT EXISTS cc_quality_alerts (id BIGSERIAL PRIMARY KEY)")
        holder = psycopg.connect(dsn)
        holder.execute("LOCK TABLE cc_eval_scores IN ACCESS EXCLUSIVE MODE")
        holder.execute("LOCK TABLE cc_quality_alerts IN ACCESS EXCLUSIVE MODE")
        try:
            caplog.set_level(logging.WARNING, logger="context_compiler.dashboard.server")
            done = threading.Event()

            def run():
                _db(dsn)._ensure_eval_schema()
                _db(dsn)._ensure_quality_alert_columns()
                done.set()
            t0 = time.monotonic()
            th = threading.Thread(target=run, daemon=True)
            th.start()
            finished = done.wait(8)
            took = time.monotonic() - t0
        finally:
            holder.rollback()
            holder.close()
        th.join(30)
        assert finished, "the start DDL waited on a held lock"
        assert took < 8, f"the start DDL waited {took:.1f} s on a held lock"
        assert any("eval tables" in r.getMessage() for r in caplog.records)
        assert any("cc_quality_alerts" in r.getMessage() for r in caplog.records)


def test_the_unscored_constraint_lookup_is_bound_to_the_table_s_schema():
    import psycopg
    with scratch_dsn("cc_evschema") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            # a same-named constraint in another schema must not make the migration skip this one
            c.execute("CREATE SCHEMA other")
            c.execute("CREATE TABLE other.t (x int, CONSTRAINT cc_eval_scores_unscored_matches CHECK (x > 0))")
            er.ensure_schema(c)
            n = c.execute("SELECT COUNT(*) FROM pg_constraint WHERE conname = 'cc_eval_scores_unscored_matches' "
                          "AND conrelid = 'cc_eval_scores'::regclass").fetchone()[0]
        assert n == 1


def test_drift_and_production_reads_name_the_partial_index_predicate():
    import inspect
    from context_compiler import eval_api, eval_drift
    assert "trace_ref IS NOT NULL" in inspect.getsource(eval_drift.collect)
    assert "trace_ref IS NOT NULL" in inspect.getsource(eval_api.register_routes)
