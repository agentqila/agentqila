"""A database whose cc_runs lacks the optional (guarded-ALTER) columns: the dashboard reads stand-ins and the
proxy writes run deltas without them, instead of failing every runs page / losing every delta."""
from __future__ import annotations

import os
import time
import uuid
from urllib.parse import quote

import pytest

from context_compiler.dashboard.server import RUN_OPTIONAL_COLS, runs_source_sql, _RUN_FAMILY_SQL, RUN_LIST_SQL
from context_compiler.metrics.postgres import RUN_OPTIONAL_COLUMNS, upsert_run_sql

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
DROP = ("agent_name", "agent_type", "retries", "compression_tokens_saved", "compression_tokens_added",
        "compression_usd_saved", "compression_approx_requests")


def test_runs_source_sql_aliases_every_cc_runs_reference():
    assert runs_source_sql(_RUN_FAMILY_SQL, frozenset()) == _RUN_FAMILY_SQL
    fam = runs_source_sql(_RUN_FAMILY_SQL, {"agent_name"})
    assert "FROM (SELECT *, ''::text AS agent_name FROM cc_runs) AS cc_runs WHERE" in fam
    lst = runs_source_sql(RUN_LIST_SQL, {"retries"})
    assert ") AS r\n" in lst and ") AS k WHERE" in lst and lst.count("0::int AS retries") == 4  # r, the lateral k, and the two window-prefilter references
    assert set(RUN_OPTIONAL_COLS) >= set(RUN_OPTIONAL_COLUMNS)


def test_upsert_without_optional_columns():
    sql = upsert_run_sql(["agent_name", "agent_type", "retries"])
    assert "agent_name" not in sql and "retries" not in sql and "r.requests + EXCLUDED.requests" in sql
    assert "agent_name = CASE WHEN r.agent_name = ''" in upsert_run_sql()


@pytest.fixture
def schema():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # the full schema, in the default schema
    name = "compat_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {name}")
        # A copy of every table's shape (schema.sql's guards are not all schema-scoped, so it is not re-run here).
        for (t,) in conn.execute("""SELECT table_name FROM information_schema.tables
                                    WHERE table_schema = current_schema() AND table_name LIKE 'cc%%'""").fetchall():
            conn.execute(f"CREATE TABLE {name}.{t} (LIKE {t} INCLUDING ALL)")
    sep = "&" if "?" in POSTGRES_DSN else "?"
    dsn = f"{POSTGRES_DSN}{sep}options={quote('-csearch_path=' + name)}"
    try:
        yield dsn
    finally:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")


def _sink(dsn):
    """A sink on the test schema, started as PostgresSink starts (minus schema.sql): columns detected."""
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(dsn, pool=ConnectionPool(dsn, min_size=1, max_size=1))
    sink._detect_run_columns()
    return sink


def _drop(dsn, cols=DROP):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("ALTER TABLE cc_runs " + ", ".join(f"DROP COLUMN {c}" for c in cols))


def _delta(rid, **kw):
    now = time.time()
    return {"run_id": rid, "started_at": now, "ended_at": now, "requests": 1, "title": "t", "agent_name": "Rev",
            "retries": 1, **kw}


@requires_postgres
def test_proxy_writes_run_deltas_without_the_missing_columns(schema):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    sink = _sink(schema)
    try:
        _drop(schema)
        assert sink._detect_run_columns() is True
        rid = str(uuid.uuid4())
        sink.emit_run(_delta(rid))
        sink.emit_run(_delta(rid))
        assert sink.flush(10.0) and sink.failed == 0
        with psycopg.connect(schema) as conn:
            assert conn.execute("SELECT requests, title FROM cc_runs WHERE run_id = %s", (rid,)).fetchone() == (2, "t")
    finally:
        sink.close()


@requires_postgres
def test_proxy_redetects_when_a_column_disappears_after_start(schema):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    sink = _sink(schema)
    try:
        _drop(schema, ("agent_name", "agent_type"))  # the sink still has the full upsert
        rid = str(uuid.uuid4())
        sink.emit_run(_delta(rid))
        assert sink.flush(10.0) and sink.failed == 0
        with psycopg.connect(schema) as conn:
            assert conn.execute("SELECT requests, retries FROM cc_runs WHERE run_id = %s", (rid,)).fetchone() == (1, 1)
    finally:
        sink.close()


def _seed(dsn):
    import psycopg
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, requests, cost_usd) VALUES (%s, 'main', 2, 0.5)", (root,))
        conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, requests)
                        VALUES (%s, %s, 'toolu_X', 'sub prompt', 1)""", (child, root))
        conn.commit()
    return root, child


def _check_pages(db, root, child):
    from datetime import datetime, timedelta, timezone
    since = datetime.now(timezone.utc) - timedelta(days=1)
    runs = db.query_runs(since, 50)
    mine = [r for r in runs if r["run_id"] == root]
    assert mine and mine[0]["retries"] == 0 and mine[0]["agent_name"] == "" and mine[0]["subagents"] == 1
    detail = db.query_run(root)
    assert detail["children"][0]["run_id"] == child and detail["children"][0]["agent_name"] == ""
    assert detail["run"]["total_compression_tokens_saved"] == 0
    a = db.query_run_agents(root)
    assert {x["run_id"]: x["name"] for x in a["agents"]}[child] == "sub prompt"
    assert db.query_overview(since)["runs"] is not None


@requires_postgres
def test_dashboard_reads_stand_ins_for_missing_columns(schema):
    from context_compiler.dashboard.server import _DashboardDB
    _drop(schema)
    root, child = _seed(schema)
    db = _DashboardDB(schema)  # re-adds the columns (best effort) ...
    try:
        _drop(schema)           # ... so drop them again: as if the ALTER could not take the lock
        db._detect_run_columns()
        assert db._runs_missing == frozenset(DROP)
        _check_pages(db, root, child)
    finally:
        db._pool.close()


@requires_postgres
def test_dashboard_redetects_once_on_undefined_column(schema):
    from context_compiler.dashboard.server import _DashboardDB
    root, child = _seed(schema)
    db = _DashboardDB(schema)
    try:
        assert db._runs_missing == frozenset()
        _drop(schema)  # gone after start: the first query fails, re-detects, retries
        _check_pages(db, root, child)
        assert db._runs_missing == frozenset(DROP)
    finally:
        db._pool.close()
