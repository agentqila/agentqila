"""cc_runs upsert through the async writer, run keys on fact rows, schema and retention."""
from __future__ import annotations

import os
import time
import uuid

import pytest

from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.postgres import (PURGE_BATCH, RETENTION_TABLES, SCHEMA_SQL, PostgresSink,
                                               purge_old_rows)
from context_compiler.runs import RUN_INDEX_STATEMENTS, RUN_TABLES_SQL, apply_run_indexes

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
FAKE_DSN = "postgresql://" "cc_user:hunter2-pw@db.internal:5432/cc"
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
SPAN, SPAN2 = "11111111-2222-4333-8444-555555555555", "22222222-3333-4444-8555-666666666666"
REQ = "5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a"
FACT_TABLES = ("cc_telemetry", "cc_llm_usage", "cc_trace_steps", "cc_cbe_evaluations", "cc_guardrail_events",
               "cc_prompt_usage", "cc_ask_first_events")
RUNS_TABLE_INDEXES = {"idx_runs_started", "idx_runs_parent", "idx_runs_cost"}
RUN_INDEXES = {"idx_runs_started", "idx_runs_parent", "idx_runs_cost", "idx_telemetry_run", "idx_llm_usage_run",
               "idx_trace_steps_run", "idx_cbe_eval_run", "idx_guardrail_run", "idx_prompt_usage_run",
               "idx_ask_first_run", "idx_spans_run", "idx_llm_usage_span_time", "idx_spans_parent",
               "idx_spans_conversation", "idx_trace_steps_component", "idx_runs_ended", "idx_telemetry_request",
               "idx_spans_open_run"}


class _Cur:
    def __init__(self, pool):
        self.pool = pool

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self.pool.calls.append((" ".join(sql.split()), list(rows)))


class _Conn(_Cur):
    def cursor(self):
        return _Cur(self.pool)

    def execute(self, sql, params=None):
        self.pool.calls.append((" ".join(sql.split()), [params]))

    def commit(self):
        pass


class RecPool:
    def __init__(self, sleep=0.0):
        self.calls, self.sleep = [], sleep

    def connection(self):
        if self.sleep:
            time.sleep(self.sleep)
        return _Conn(self)

    def close(self):
        pass


def _table(sql):
    for name, key in (("cc_runs", "runs"), ("cc_telemetry", "telemetry"), ("cc_llm_usage", "llm_usage"),
                      ("cc_trace_steps", "trace_steps"), ("cc_guardrail_events", "guardrail"),
                      ("cc_cbe_evaluations", "cbe")):
        if f"INTO {name}" in sql:
            return key
    if "INTO cc_spans" in sql:
        return "span_start" if "DO NOTHING" in sql else "span_end"
    return sql[:40]


def _delta(run_id, **kw):
    now = time.time()
    d = {"run_id": run_id, "parent_run_id": None, "tool_use_id": "", "session_id": "", "client": "", "provider": "",
         "title": "", "model": "", "started_at": now, "ended_at": now, "requests": 1, "turns": 0,
         "input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0,
         "output_tokens": 5, "cost_usd": 0.0, "cache_misses": 0, "miss_cost_usd": 0.0, "warned": 0, "blocked": 0,
         "errors": 0}
    d.update(kw)
    return d


def _span(sid, **kw):
    return {"span_id": sid, "agent_id": "t", "environment": "dev", "start_time": time.time(), "is_start": True,
            "name": "run", "kind": "run", "conversation_id": "c", **kw}


def test_run_deltas_are_upserted_after_every_other_row_of_the_batch():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit_run(_delta(RUN))
    sink.emit(TelemetryPacket(agent_id="t"))
    sink.emit_span(_span(SPAN))
    sink.emit_span({"span_id": SPAN, "agent_id": "t", "environment": "dev", "start_time": time.time(),
                    "duration_ms": 1.0})
    assert sink.flush(5.0)
    tables = [_table(s) for s, _ in pool.calls]
    assert tables[-1] == "runs" and tables.index("span_end") < tables.index("runs")
    (sql, rows), = [(s, r) for s, r in pool.calls if _table(s) == "runs"]
    assert "ON CONFLICT (run_id) DO UPDATE" in sql and "r.requests + EXCLUDED.requests" in sql
    assert rows[0]["run_id"] == RUN
    sink.close()


def test_run_text_fields_are_clipped_to_their_column_widths():
    # runs.title_of returns up to 400 chars; cc_runs.title is VARCHAR(200). An over-long value would
    # fail the row (DataError) and lose the whole delta.
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit_run(_delta(RUN, title="t" * 400, model="m" * 150, client="c" * 40, session_id="s" * 80))
    assert sink.flush(5.0)
    (_, rows), = [(s, r) for s, r in pool.calls if _table(s) == "runs"]
    row = rows[0]
    assert (len(row["title"]), len(row["model"]), len(row["client"]), len(row["session_id"])) == (200, 100, 32, 64)
    sink.close()


def test_emit_run_never_waits_for_the_database():
    sink = PostgresSink(FAKE_DSN, pool=RecPool(sleep=0.05))
    t0 = time.perf_counter()
    for _ in range(50):
        sink.emit_run(_delta(RUN))
    assert time.perf_counter() - t0 < 0.25
    sink.close(timeout=0.2)


def test_fact_rows_carry_run_keys():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit(TelemetryPacket(agent_id="t", run_id=RUN, turn_seq=2))
    sink.emit(TelemetryPacket(agent_id="t"))
    sink.emit_span(_span(SPAN, run_id=RUN, turn_seq=4))
    sink.emit_span(_span(SPAN2))
    assert sink.flush(5.0)
    rows = lambda t: [r for s, rs in pool.calls if _table(s) == t for r in rs]
    assert {(r["run_id"], r["turn_seq"]) for r in rows("telemetry")} == {(RUN, 2), (None, None)}
    assert {(r["run_id"], r["turn_seq"]) for r in rows("span_start")} == {(RUN, 4), (None, None)}
    assert "turn_seq" in next(s for s, _ in pool.calls if _table(s) == "span_start")
    usage = {"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1}
    sink.emit_llm_usage({**usage, "run_id": RUN, "turn_seq": 1})
    sink.emit_llm_usage(usage)
    sink.emit_trace_steps([{"request_id": REQ, "conversation_id": "", "agent_id": "", "span_id": None, "seq": 1,
                            "component": "forward", "action": "passed", "decision": "", "tokens_before": 0,
                            "tokens_after": 0, "duration_ms": 0.0, "detail": "{}"}])
    sink.emit_guardrail({"packet_id": None, "agent_id": "t", "timestamp": time.time(), "rule_name": "r",
                         "action_taken": "warn", "source_type": "tool", "source_name": "Bash", "detail": ""})
    sink.emit_cbe_evaluation({"overall_score": 0.9}, None, None, "t", time.time(), run_id=RUN, turn_seq=1)
    assert sink.flush(5.0)  # the guardrail row is queued like the others
    assert [(r["run_id"], r["turn_seq"]) for r in rows("llm_usage")] == [(RUN, 1), (None, None)]
    for t in ("trace_steps", "guardrail", "cbe"):
        assert rows(t) and all("run_id" in r and "turn_seq" in r for r in rows(t))
    assert rows("cbe")[0]["run_id"] == RUN
    sink.close()


def test_schema_sql_has_the_run_tables_but_builds_no_fact_table_index():
    # P17: schema.sql runs at proxy start; index builds on the fact tables only via apply_run_indexes.
    assert RUN_TABLES_SQL.strip() in SCHEMA_SQL
    # The lock_timeout is part of RUN_TABLES_SQL itself (its first statement), so the dashboard's copy has it too.
    first = next(ln for ln in RUN_TABLES_SQL.splitlines() if ln.strip() and not ln.lstrip().startswith("--"))
    assert first == "SET LOCAL lock_timeout = '5s';"
    assert SCHEMA_SQL.index("lock_timeout") < SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS cc_runs")
    assert "ON cc_telemetry(span_id) WHERE" not in SCHEMA_SQL
    assert "DROP INDEX" not in SCHEMA_SQL
    for name in RUN_INDEXES - RUNS_TABLE_INDEXES:
        assert name not in SCHEMA_SQL and name not in RUN_TABLES_SQL
    for name in RUNS_TABLE_INDEXES:
        assert f"CREATE INDEX IF NOT EXISTS {name} ON cc_runs(" in RUN_TABLES_SQL
    assert "table_schema = current_schema()" in RUN_TABLES_SQL
    # cc_spans.turn_seq: guarded like the other cc_spans columns (no table lock once it exists)
    assert ("AND table_name = 'cc_spans' AND column_name = 'turn_seq') THEN\n"
            "        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS turn_seq INTEGER;") in RUN_TABLES_SQL


def test_span_end_rows_default_is_error_to_unknown():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    end = {"span_id": SPAN, "agent_id": "t", "environment": "dev", "start_time": time.time(), "duration_ms": 1.0}
    sink.emit_span(end)
    sink.emit_span({**end, "is_error": True})
    assert sink.flush(5.0)
    rows = [r for s, rs in pool.calls if _table(s) == "span_end" for r in rs]
    assert [r["is_error"] for r in rows] == [None, True]
    sql = next(s for s, _ in pool.calls if _table(s) == "span_end")
    assert "COALESCE(EXCLUDED.task_completed, cc_spans.task_completed)" in sql
    sink.close()


@requires_postgres
def test_span_end_records_tool_errors():
    import psycopg
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    ok, bad = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        t = time.time()
        for sid in (ok, bad):
            sink.emit_span(_span(sid, kind="tool", name="Bash"))
        end = {"agent_id": "t", "environment": "dev", "start_time": t, "duration_ms": 5.0}
        sink.emit_span({**end, "span_id": ok, "is_error": False})
        sink.emit_span({**end, "span_id": bad, "is_error": True})
        assert sink.flush(10.0)
        sink.emit_span({**end, "span_id": bad})  # a later end without the flag keeps it
        assert sink.flush(10.0)
        with psycopg.connect(POSTGRES_DSN) as conn:
            rows = dict((str(r[0]), r[1:]) for r in conn.execute(
                "SELECT span_id, task_completed, error_patterns FROM cc_spans WHERE span_id = ANY(%s::uuid[])",
                ([ok, bad],)).fetchall())
        assert rows[ok] == (True, None)
        assert rows[bad][0] is False and rows[bad][1] == ["tool returned an error"]
    finally:
        sink.close()


@requires_postgres
def test_span_start_writes_turn_seq_to_postgres():
    import psycopg
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    sid, rid = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        sink.emit_span(_span(sid, run_id=rid, turn_seq=7, kind="tool", name="Bash"))
        assert sink.flush(10.0)
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute("SELECT run_id::text, turn_seq, kind FROM cc_spans WHERE span_id = %s", (sid,)).fetchone()
        assert row == (rid, 7, "tool")
    finally:
        sink.close()


def test_run_index_statements_are_concurrent_single_statements():
    assert len(RUN_INDEX_STATEMENTS) == len(RUN_INDEXES - RUNS_TABLE_INDEXES) + 3  # + idx_audit_actor + idx_telemetry_findings + the final DROP
    for name in RUN_INDEXES - RUNS_TABLE_INDEXES:
        assert sum(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON " in st for st in RUN_INDEX_STATEMENTS) == 1
    for st in RUN_INDEX_STATEMENTS:
        assert "CONCURRENTLY" in st and ";" not in st
    assert RUN_INDEX_STATEMENTS[-1] == "DROP INDEX CONCURRENTLY IF EXISTS idx_telemetry_span"


def test_apply_run_indexes_reports_error_types_only():
    out = apply_run_indexes("postgresql://" "cc_user:hunter2-pw@db.invalid:1/cc?connect_timeout=1")
    assert len(out) == len(RUN_INDEX_STATEMENTS)
    assert all(v != "ok" and "hunter2" not in v and " " not in v for v in out.values())


def test_run_rows_never_carry_empty_uuids_and_get_defaults():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit_run({"run_id": RUN, "parent_run_id": "", "title": None, "requests": 1})
    sink.emit_run({"run_id": "", "requests": 1})  # no run id: dropped, not written
    sink.emit_span(_span(SPAN, run_id=""))
    assert sink.flush(5.0)
    rows = lambda t: [r for s, rs in pool.calls if _table(s) == t for r in rs]
    (run,) = rows("runs")
    assert run["parent_run_id"] is None and run["title"] == "" and run["cost_usd"] == 0.0
    assert run["errors"] == 0 and run["started_at"] > 0 and sink.dropped == 1
    assert rows("span_start")[0]["run_id"] is None
    usage = {"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1}
    sink.emit_llm_usage({**usage, "run_id": ""})
    sink.emit_trace_steps([{"request_id": REQ, "conversation_id": "", "agent_id": "", "span_id": None, "seq": 1,
                            "component": "forward", "action": "passed", "decision": "", "tokens_before": 0,
                            "tokens_after": 0, "duration_ms": 0.0, "detail": "{}", "run_id": ""}])
    sink.emit_guardrail({"packet_id": None, "agent_id": "t", "timestamp": time.time(), "rule_name": "r",
                         "action_taken": "warn", "source_type": "tool", "source_name": "Bash", "detail": "",
                         "run_id": ""})
    assert sink.flush(5.0)
    for t in ("llm_usage", "trace_steps", "guardrail"):
        assert rows(t)[0]["run_id"] is None
    sink.close()


def test_suite_keeps_the_proxy_off_the_configured_database():
    assert os.environ.get("CC_PROXY_NO_DB") == "1"


class _PurgeConn:
    def __init__(self, fail=(), counts=None):
        self.sql, self.fail, self.committed = [], set(fail), False
        self.counts = dict(counts or {})  # table -> rowcounts returned by successive batches

    def transaction(self):
        conn = self

        class _T:
            def __enter__(self):
                return conn

            def __exit__(self, *a):
                return False
        return _T()

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if any(t in sql for t in self.fail):
            raise RuntimeError("relation does not exist " "postgresql://" "u:hunter2@h")

        table = sql.split()[2]
        seq = self.counts.get(table)

        class _R:
            rowcount = seq.pop(0) if seq else 3
        return _R()

    def commit(self):
        self.committed = True


def test_purge_covers_every_table_and_isolates_failures():
    conn = _PurgeConn(fail={"cc_pii_vault"})
    out = purge_old_rows(conn, 30)
    for t in ("cc_llm_usage", "cc_trace_steps", "cc_prompt_usage", "cc_ask_first_events", "cc_telemetry",
              "cc_content", "cc_spans", "cc_runs"):
        assert out[t] == 3
    assert out["cc_pii_vault"] == -1 and conn.committed
    assert len(out) == len(RETENTION_TABLES) + 1
    runs_sql = next(s for s in conn.sql if "cc_runs" in s)
    assert "NOT EXISTS" in runs_sql and "parent_run_id" in runs_sql and "LIMIT" in runs_sql
    assert all("WHERE ctid IN (" in s and "LIMIT %(batch)s" in s for s in conn.sql)


def test_purge_deletes_in_batches_until_a_short_batch():
    conn = _PurgeConn(counts={"cc_telemetry": [PURGE_BATCH, PURGE_BATCH, 7]})
    out = purge_old_rows(conn, 30)
    assert out["cc_telemetry"] == 2 * PURGE_BATCH + 7
    assert sum(1 for s in conn.sql if s.split()[2] == "cc_telemetry") == 3


@pytest.mark.parametrize("days", [0, -5])
def test_purge_rejects_a_window_under_one_day(days):
    conn = _PurgeConn()
    with pytest.raises(ValueError):
        purge_old_rows(conn, days)
    assert conn.sql == []


@requires_postgres
def test_schema_adds_run_columns_and_indexes():
    import psycopg
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    assert set(apply_run_indexes(POSTGRES_DSN).values()) == {"ok"}
    assert set(apply_run_indexes(POSTGRES_DSN).values()) == {"ok"}  # idempotent
    with psycopg.connect(POSTGRES_DSN) as conn:
        cols = set(conn.execute(
            """SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()
               AND column_name IN ('run_id', 'turn_seq', 'parent_span_id', 'conversation_id', 'kind', 'name')"""
        ).fetchall())
        idx = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")}
    for t in FACT_TABLES:
        assert (t, "run_id") in cols and (t, "turn_seq") in cols
    for c in ("run_id", "turn_seq", "parent_span_id", "conversation_id", "kind", "name"):
        assert ("cc_spans", c) in cols
    assert RUN_INDEXES <= idx and "idx_telemetry_span" not in idx


@requires_postgres
def test_run_upsert_adds_totals_and_keeps_first_values():
    import psycopg
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    rid, parent, t = str(uuid.uuid4()), str(uuid.uuid4()), time.time()
    try:
        sink.emit_run(_delta(rid, title="first prompt", model="claude-opus-5-5", started_at=t, ended_at=t + 1,
                             cost_usd=0.5, turns=1, client="claude_code"))
        assert sink.flush(10.0)
        # A proxy restart: the same run id again, with fresh in-memory state.
        sink.emit_run(_delta(rid, title="later prompt", model="claude-haiku-5", parent_run_id=parent,
                             started_at=t - 5, ended_at=t + 9, cost_usd=0.25, cache_misses=1))
        sink.emit_run(_delta(rid, model="claude-opus-5-5", started_at=t + 2, ended_at=t + 3, cost_usd=0.25))
        assert sink.flush(10.0)
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute(
                """SELECT requests, turns, cost_usd, cache_misses, title, model, models, parent_run_id::text,
                          extract(epoch from started_at), extract(epoch from ended_at), client
                   FROM cc_runs WHERE run_id = %s""", (rid,)).fetchone()
        req, turns, cost, misses, title, model, models, par, s, e, client = row
        assert (req, turns, misses) == (3, 1, 1) and abs(cost - 1.0) < 1e-9
        assert title == "first prompt" and model == "claude-opus-5-5"
        assert models == {"claude-opus-5-5": 2, "claude-haiku-5": 1}
        assert par == parent and client == "claude_code"
        assert abs(float(s) - (t - 5)) < 1e-3 and abs(float(e) - (t + 9)) < 1e-3
    finally:
        sink.close()


@requires_postgres
def test_run_upsert_adds_compression_totals_and_old_deltas_default_to_zero():
    import psycopg
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    rid = str(uuid.uuid4())
    try:
        sink.emit_run(_delta(rid, compression_tokens_saved=600, compression_tokens_added=20,
                             compression_usd_saved=0.003))
        sink.emit_run(_delta(rid, compression_tokens_saved=400, compression_tokens_added=0,
                             compression_usd_saved=0.002))
        sink.emit_run(_delta(rid))  # a delta without the keys (older caller): adds 0
        assert sink.flush(10.0)
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute("""SELECT requests, compression_tokens_saved, compression_tokens_added,
                                         compression_usd_saved FROM cc_runs WHERE run_id = %s""", (rid,)).fetchone()
        assert row[:3] == (3, 1000, 20) and abs(row[3] - 0.005) < 1e-12
    finally:
        sink.close()


@requires_postgres
def test_run_tables_sql_adds_compression_columns_to_an_existing_cc_runs():
    import psycopg
    schema = "old_runs_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN) as conn:
        try:
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"SET search_path TO {schema}")
            conn.execute("CREATE TABLE cc_spans (span_id UUID PRIMARY KEY)")
            conn.execute("""CREATE TABLE cc_runs (run_id UUID PRIMARY KEY, parent_run_id UUID,
                            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                            requests INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("INSERT INTO cc_runs (run_id, requests) VALUES (%s, 4)", (str(uuid.uuid4()),))
            conn.execute(RUN_TABLES_SQL)
            conn.execute(RUN_TABLES_SQL)  # idempotent
            row = conn.execute("""SELECT compression_tokens_saved, compression_tokens_added, compression_usd_saved,
                                         compression_approx_requests FROM cc_runs""").fetchone()
            assert row == (0, 0, 0.0, 0)
        finally:
            conn.rollback()
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()


@pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
def test_dashboard_applies_run_tables_inside_a_transaction_so_set_local_holds():
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    db = _DashboardDB(POSTGRES_DSN)
    with db._pool.connection() as conn:
        conn.execute(RUN_TABLES_SQL)  # as _ensure_run_schema does
        assert conn.execute("SHOW lock_timeout").fetchone()[0] == "5s"
        conn.commit()
        assert conn.execute("SHOW lock_timeout").fetchone()[0] == "0"  # LOCAL: gone with the transaction
        conn.rollback()


def test_run_upserts_are_written_in_run_id_order_fifo_within_a_run():
    """Every writer locks cc_runs rows in the same order, so two proxy processes can't deadlock."""
    from context_compiler.metrics.postgres import _RUN, PostgresSink
    a, b = "0" * 8 + "-0000-4000-8000-" + "0" * 12, "f" * 8 + "-0000-4000-8000-" + "0" * 12
    batch = [(_RUN, {"run_id": b, "n": 1}), (_RUN, {"run_id": a, "n": 2}), (_RUN, {"run_id": b, "n": 3})]
    assert [(r["run_id"], r["n"]) for r in PostgresSink._prepare(batch)[_RUN]] == [(a, 2), (b, 1), (b, 3)]


def test_agent_name_and_type_are_clipped_to_their_column_widths():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit_run(_delta(RUN, agent_name="n" * 300, agent_type="t" * 90))
    sink.emit_run(_delta(RUN))  # an older delta without the keys gets ""
    assert sink.flush(5.0)
    rows = [r for s, rs in pool.calls if _table(s) == "runs" for r in rs]
    assert (len(rows[0]["agent_name"]), len(rows[0]["agent_type"])) == (200, 64)
    assert (rows[1]["agent_name"], rows[1]["agent_type"]) == ("", "")
    sink.close()


@requires_postgres
def test_run_upsert_keeps_the_first_non_empty_agent_name():
    import psycopg
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    rid = str(uuid.uuid4())
    try:
        sink.emit_run(_delta(rid))
        sink.emit_run(_delta(rid, agent_name="Review report", agent_type="code-reviewer"))
        sink.emit_run(_delta(rid, agent_name="other", agent_type="other-type"))
        assert sink.flush(10.0)
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute("SELECT agent_name, agent_type FROM cc_runs WHERE run_id = %s", (rid,)).fetchone()
        assert row == ("Review report", "code-reviewer")
    finally:
        sink.close()


@requires_postgres
def test_run_tables_sql_adds_agent_columns_to_an_existing_cc_runs():
    import psycopg
    schema = "old_runs_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN) as conn:
        try:
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"SET search_path TO {schema}")
            conn.execute("CREATE TABLE cc_spans (span_id UUID PRIMARY KEY)")
            conn.execute("""CREATE TABLE cc_runs (run_id UUID PRIMARY KEY, parent_run_id UUID,
                            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                            requests INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("INSERT INTO cc_runs (run_id) VALUES (%s)", (str(uuid.uuid4()),))
            conn.execute(RUN_TABLES_SQL)
            conn.execute(RUN_TABLES_SQL)  # idempotent
            assert conn.execute("SELECT agent_name, agent_type FROM cc_runs").fetchone() == ("", "")
        finally:
            conn.rollback()
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()


def test_guard_events_are_queued_redacted_and_written_last():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit_guard_event({"run_id": RUN, "root_run_id": RUN, "request_id": REQ, "kind": "session_usd",
                           "action": "warn", "message": "key " + "sk-ant-" "api03-" + "A" * 30, "usd": 21.5})
    sink.emit_run(_delta(RUN))
    sink.emit_guard_event({"kind": "x" * 50, "action": "warn", "message": "m"})
    assert sink.flush(5.0)
    order = [s for s, _ in pool.calls]
    assert "INTO cc_guard_events" in order[-1]
    rows = [r for s, rs in pool.calls if "INTO cc_guard_events" in s for r in rs]
    assert "A" * 30 not in rows[0]["message"] and rows[0]["usd"] == 21.5 and rows[0]["run_id"] == RUN
    assert rows[1]["run_id"] is None and len(rows[1]["kind"]) == 32
    assert "CREATE TABLE IF NOT EXISTS cc_guard_events" in RUN_TABLES_SQL
    sink.close()


@requires_postgres
def test_guard_events_table_round_trip():
    import psycopg
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    try:
        sink.emit_guard_event({"run_id": RUN, "root_run_id": RUN, "request_id": REQ, "kind": "loop",
                               "action": "block", "message": "AgentQila guard: x — y", "usd": 0})
        assert sink.flush(5.0)
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute("SELECT kind, action, message FROM cc_guard_events WHERE request_id = %s",
                               (REQ,)).fetchone()
        assert row == ("loop", "block", "AgentQila guard: x — y")
    finally:
        sink.close()
