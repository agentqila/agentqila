"""Dashboard performance fixes: pool session options, trace hierarchy predicate, run lineage, heatmap and context-diff routes."""
from __future__ import annotations

import os
import uuid

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


def test_pool_options_turn_jit_off_and_keep_the_other_options():
    from context_compiler.dashboard.server import _pool_session_options as o
    assert o("postgresql://u@h/db", False) == "-c jit=off"
    assert o("postgresql://u@h/db", True) == "-c jit=off -c default_transaction_read_only=on"
    assert o("postgresql://u@h/db?options=-c%20statement_timeout%3D5000", True) == \
        "-c statement_timeout=5000 -c jit=off -c default_transaction_read_only=on"
    assert o("postgresql://u@h/db?options=-c%20jit%3Don", False) == "-c jit=on"  # an explicit choice in the DSN wins


@pytest.fixture(scope="module")
def scratch_dsn():
    """A throwaway database (schema applied by a normal _DashboardDB start), dropped at the end."""
    import psycopg
    import psycopg.conninfo
    name = "perf_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    dsn = psycopg.conninfo.make_conninfo(POSTGRES_DSN, dbname=name)
    yield dsn
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@requires_postgres
def test_dashboard_connections_have_jit_off_and_read_only_still_refuses_writes(scratch_dsn):
    import psycopg
    import psycopg.conninfo
    from context_compiler.dashboard.server import _DashboardDB
    db = _DashboardDB(scratch_dsn)
    db._pool.close()
    ro = _DashboardDB(scratch_dsn, read_only=True)
    try:
        with ro._pool.connection() as c:
            assert c.execute("SHOW jit").fetchone()[0] == "off"
            assert c.execute("SHOW default_transaction_read_only").fetchone()[0] == "on"
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                c.execute("CREATE TABLE perf_x (a int)")
            c.rollback()
    finally:
        ro._pool.close()
    rw = _DashboardDB(scratch_dsn)
    try:
        with rw._pool.connection() as c:
            assert c.execute("SHOW jit").fetchone()[0] == "off"
            assert c.execute("SHOW default_transaction_read_only").fetchone()[0] == "off"
    finally:
        rw._pool.close()
