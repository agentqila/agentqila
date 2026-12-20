"""GET /api/runs?q= on a scratch Postgres database: _DashboardDB.query_runs with a text filter (run id, title, client,
agent name, model; case-insensitive; LIKE wildcards escaped). test_dashboard_scope.py checks the SQL text and parameters
against a stub; these run the statement."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store

pytestmark = requires_postgres


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_runsq") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            c.commit()
        yield d


def _db(dsn):
    from context_compiler.dashboard.server import _DashboardDB
    return _DashboardDB(dsn)


def _seed(dsn):
    import psycopg
    ids = {k: str(uuid.uuid4()) for k in ("pay", "inv", "pct", "us")}
    rows = [("pay", "Payroll batch", "claude-code", "Sonnet-5"), ("inv", "Invoice check", "cursor", "gpt-5"),
            ("pct", "100% done_ok", "claude-code", "haiku"), ("us", "A_B", "codex", "o9")]
    with psycopg.connect(dsn) as c:
        for k, title, client, model in rows:
            c.execute("INSERT INTO cc_runs (run_id, title, client, model, requests, turns, input_tokens, output_tokens,"
                      " cost_usd, started_at) VALUES (%s, %s, %s, %s, 1, 1, 10, 5, 0.1, %s)",
                      (ids[k], title, client, model, datetime.now(timezone.utc) - timedelta(minutes=5)))
        c.commit()
    return ids


def _found(db, q, **kw):
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    return {r["run_id"] for r in db.query_runs(since, 50, "recent", "", q=q, **kw)}


def test_q_matches_title_client_model_and_id_case_insensitively(dsn):
    ids = _seed(dsn)
    db = _db(dsn)
    try:
        assert _found(db, "payroll") == {ids["pay"]}
        assert _found(db, "CURSOR") == {ids["inv"]}
        assert _found(db, "sonnet") == {ids["pay"]}
        assert _found(db, ids["pct"][:8].upper()) == {ids["pct"]}
        assert _found(db, "claude-code") == {ids["pay"], ids["pct"]}
        assert _found(db, "") == set(ids.values())
        assert _found(db, "no-such-thing") == set()
    finally:
        db.close() if hasattr(db, "close") else None


def test_q_escapes_like_wildcards_and_quotes(dsn):
    ids = _seed(dsn)
    db = _db(dsn)
    try:
        assert _found(db, "%") == {ids["pct"]}          # a literal percent sign, not "match everything"
        assert _found(db, "_") == {ids["pct"], ids["us"]}  # a literal underscore, not "any one character"
        assert _found(db, "'; DROP TABLE cc_runs; --") == set()
        assert _found(db, "x" * 500) == set()           # capped at 64 characters, still a plain search
        assert len(_found(db, "")) == 4                 # the table is intact
    finally:
        db.close() if hasattr(db, "close") else None
