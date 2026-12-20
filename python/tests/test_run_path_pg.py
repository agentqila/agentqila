"""Run path (proxy | embedded | gateway | hybrid), the origin reason and the legacy clean-up, against Postgres:
the two migrations apply twice with no second change, the SQL merge agrees with the Rust rule, a decided origin
drops its reason, and the Overview reads (path split, classification coverage) and the Runs path filter."""
from __future__ import annotations

import itertools
import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

psycopg = pytest.importorskip("psycopg")
from context_compiler import runs  # noqa: E402
from context_compiler.metrics.postgres import _RUN_DEFAULTS, UPSERT_RUN_SQL, PostgresSink  # noqa: E402

DAY = 86400.0


def _row(run_id=None, **kw):
    now = time.time()
    return {**_RUN_DEFAULTS, "run_id": run_id or str(uuid.uuid4()), "parent_run_id": None, "started_at": now,
            "ended_at": now, "requests": 1, **kw}


def _insert_old(conn, started_epoch, origin, client):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, client, origin, started_at, ended_at) "
                 "VALUES (%s::uuid, %s, %s, to_timestamp(%s), to_timestamp(%s))",
                 (rid, client, origin, started_epoch, started_epoch + 60))
    return rid


def _snapshot(conn):
    return conn.execute("SELECT run_id::text, origin, client, origin_reason, path FROM cc_runs ORDER BY run_id").fetchall()


def _old_shape(conn):
    """The database as it was before the change: no path, no origin_reason."""
    conn.execute("ALTER TABLE cc_runs DROP COLUMN path, DROP COLUMN origin_reason")


@pytest.fixture
def db():
    with scratch_dsn("t_path") as dsn:
        PostgresSink(dsn, pool_size=1).close()  # the full schema
        yield dsn


@requires_postgres
def test_legacy_migration_relabels_only_runs_before_the_first_classified_run_and_applies_twice(db):
    t0 = time.time() - 20 * DAY
    with psycopg.connect(db, autocommit=True) as c:
        _old_shape(c)
        old_empty = _insert_old(c, t0, "unknown", "")
        old_named = _insert_old(c, t0 + 3600, "unknown", "claude_code")
        first = _insert_old(c, t0 + 2 * DAY, "human", "claude_code")  # the first classified run: the boundary
        later_unknown = _insert_old(c, t0 + 3 * DAY, "unknown", "")  # a genuine undecidable one, after the boundary
        c.execute(runs.RUN_TABLES_SQL)
        after = {r[0]: r for r in _snapshot(c)}
        assert after[old_empty][1:3] == ("legacy", "legacy")
        assert after[old_named][1:3] == ("legacy", "claude_code")  # a real client name is kept
        assert after[first][1:3] == ("human", "claude_code")
        assert after[later_unknown][1:3] == ("unknown", "")  # stays unknown: undecidable, not legacy
        assert all(r[3] is None and r[4] is None for r in after.values())  # old rows: no reason, no path
        once = _snapshot(c)
        c.execute(runs.RUN_TABLES_SQL)  # the whole migration block again
        assert _snapshot(c) == once
        # the UPDATE itself is also a no-op the second time (a guard against the block ever re-running)
        c.execute("UPDATE cc_runs SET origin = 'legacy', client = CASE WHEN client = '' THEN 'legacy' ELSE client END "
                  "WHERE origin = 'unknown' AND started_at < (SELECT MIN(started_at) FROM cc_runs "
                  "WHERE origin NOT IN ('unknown', 'legacy'))")
        assert _snapshot(c) == once


@requires_postgres
def test_legacy_migration_changes_nothing_when_no_run_was_ever_classified(db):
    t0 = time.time() - 5 * DAY
    with psycopg.connect(db, autocommit=True) as c:
        _old_shape(c)
        a, b = _insert_old(c, t0, "unknown", ""), _insert_old(c, t0 + 60, "unknown", "claude_code")
        c.execute(runs.RUN_TABLES_SQL)
        rows = {r[0]: r for r in _snapshot(c)}
        assert rows[a][1:3] == ("unknown", "") and rows[b][1:3] == ("unknown", "claude_code")


@requires_postgres
def test_a_fresh_install_never_relabels_its_own_early_unknown_runs(db):
    """Once origin_reason exists the block never runs again: an unknown run before the first human one stays unknown."""
    with psycopg.connect(db, autocommit=True) as c:
        early = _insert_old(c, time.time() - 3600, "unknown", "claude_code")
        _insert_old(c, time.time(), "human", "claude_code")
        c.execute(runs.RUN_TABLES_SQL)
        assert {r[0]: r for r in _snapshot(c)}[early][1] == "unknown"


@requires_postgres
@pytest.mark.parametrize("current,new", list(itertools.product([None, "proxy", "embedded", "gateway", "hybrid"], repeat=2)))
def test_sql_path_merge_agrees_with_the_rust_rule(db, current, new):
    rid = str(uuid.uuid4())
    with psycopg.connect(db, autocommit=True) as c:
        c.execute(UPSERT_RUN_SQL, _row(rid, path=current))
        c.execute(UPSERT_RUN_SQL, _row(rid, path=new))
        assert c.execute("SELECT path FROM cc_runs WHERE run_id = %s::uuid", (rid,)).fetchone()[0] == runs.merge_path(current, new)


def test_rust_path_rule_hybrid_and_not_recorded():
    assert runs.merge_path("proxy", "embedded") == "hybrid"
    assert runs.merge_path("embedded", "proxy") == "hybrid"
    assert runs.merge_path(None, None) is None  # never invented
    assert runs.merge_path("gateway", None) == "gateway"
    assert runs.merge_path("proxy", "proxy") == "proxy"


@requires_postgres
def test_origin_reason_is_kept_while_undecided_and_dropped_once_decided(db):
    rid = str(uuid.uuid4())
    with psycopg.connect(db, autocommit=True) as c:
        c.execute(UPSERT_RUN_SQL, _row(rid, origin="unknown", origin_reason="continued"))
        assert c.execute("SELECT origin, origin_reason FROM cc_runs WHERE run_id = %s::uuid", (rid,)).fetchone() == ("unknown", "continued")
        c.execute(UPSERT_RUN_SQL, _row(rid, origin="human", origin_reason=None))
        assert c.execute("SELECT origin, origin_reason FROM cc_runs WHERE run_id = %s::uuid", (rid,)).fetchone() == ("human", None)


def test_reason_codes_come_from_the_rust_rule():
    assert runs.run_origin_reason("continued", "", False, "claude_code") == "continued"
    assert runs.run_origin_reason("hook", "", False, "claude_code") == "hook"
    assert runs.run_origin_reason("notification", "", False, "claude_code") == "notification"
    assert runs.run_origin_reason("nudge", "", False, "claude_code") == "nudge"
    assert runs.run_origin_reason("none", "", False, "claude_code") == "no_prompt"
    assert runs.run_origin_reason("human", "", False, "claude_code") == ""


@requires_postgres
def test_overview_reads_split_by_path_and_report_coverage_without_legacy(db):
    from context_compiler.dashboard.server import _DashboardDB, origin_coverage
    now = time.time()
    since = __import__("datetime").datetime.fromtimestamp(now - DAY, __import__("datetime").timezone.utc)
    ids = {p: str(uuid.uuid4()) for p in ("proxy", "embedded", "none")}
    with psycopg.connect(db, autocommit=True) as c:
        c.execute(UPSERT_RUN_SQL, _row(ids["proxy"], path="proxy", origin="human", compression_usd_saved=0.5))
        c.execute(UPSERT_RUN_SQL, _row(ids["embedded"], path="embedded", origin="unknown", origin_reason="no_prompt",
                                       compression_usd_saved=0.25))
        c.execute(UPSERT_RUN_SQL, _row(ids["none"], origin="legacy"))  # path NULL: not recorded
        for p, rid in ids.items():
            c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id) "
                      "VALUES ('', 'claude-haiku-4-5', 1000, 100, %s::uuid)", (rid,))
    d = _DashboardDB(db)
    try:
        split = d.query_path_split(since)
        by = {r["path"]: r for r in split["paths"]}
        assert set(by) == {"proxy", "embedded", "unrecorded"} and split["available"] is True
        assert by["proxy"]["requests"] == by["embedded"]["requests"] == by["unrecorded"]["requests"] == 1
        assert by["proxy"]["savings_usd"] == 0.5 and by["embedded"]["savings_usd"] == 0.25 and by["unrecorded"]["savings_usd"] == 0
        assert split["totals"]["requests"] == 3 and split["totals"]["runs"] == 3
        cov = d.query_origin_coverage(since)
        assert cov["total"] == 3 and cov["legacy"] == 1 and cov["judged"] == 2 and cov["unknown"] == 1
        assert cov["unknown_rate"] == 0.5 and cov["unknown_reasons"] == {"no_prompt": 1}
        # the Runs list filter by path, and `unrecorded` for the runs written before the label existed
        got = lambda **k: {r["run_id"] for r in d.query_runs(since, 50, "recent", "", "", **k)}  # noqa: E731
        assert got(path="embedded") == {ids["embedded"]} and got(path="unrecorded") == {ids["none"]}
        assert got(path="") == set(ids.values())
        row = {r["run_id"]: r for r in d.query_runs(since, 50, "recent", "", "")}
        assert row[ids["embedded"]]["path"] == "embedded" and row[ids["none"]]["path"] is None
        assert row[ids["none"]]["origin"] == "legacy" and row[ids["embedded"]]["origin_reason"] == "no_prompt"
    finally:
        d._pool.close()


def test_origin_coverage_leaves_legacy_out_of_every_rate():
    from context_compiler.dashboard.server import origin_coverage
    c = origin_coverage([("legacy", None, 90), ("human", None, 6), ("unknown", "hook", 3), ("unknown", None, 1)])
    assert c["total"] == 100 and c["judged"] == 10 and c["unknown"] == 4 and c["unknown_rate"] == 0.4
    assert c["unknown_reasons"] == {"hook": 3, "not_recorded": 1}
    assert origin_coverage([("legacy", None, 5)])["unknown_rate"] is None  # nothing left to judge
    assert origin_coverage([])["unknown_rate"] is None
