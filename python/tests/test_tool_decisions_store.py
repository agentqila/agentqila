"""cc_tool_decisions: DDL kept in schema.sql, insert parameters, the sink write, and the writer order."""
import os
import uuid
from pathlib import Path

import pytest

from context_compiler.metrics.postgres import PostgresSink
from context_compiler.tool_decisions_store import INSERT_SQL, TOOL_DECISIONS_DDL, insert_params
from context_compiler.trace import TraceRecorder, TraceWriter

SCHEMA = Path(__file__).resolve().parents[1] / "context_compiler" / "metrics" / "schema.sql"
ROW = {"created_at": 1_760_000_000.5, "request_id": "11111111-2222-4333-8444-555555555555",
       "run_id": "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e", "conversation_id": "c" * 80, "agent_id": "claude-code",
       "client": "claude_code", "client_version": "2.1.291", "tool_use_id": "toolu_1", "tool": "Bash",
       "command_class": "rm", "outcome": "rejected_user", "interrupted": True, "gap_ms": 4200,
       "prev_request_id": None}


def test_ddl_is_kept_identical_in_schema_sql():
    assert TOOL_DECISIONS_DDL.strip() in SCHEMA.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_insert_params_are_bounded_and_typed():
    p = insert_params(ROW)
    assert len(p["conversation_id"]) == 64 and p["interrupted"] is True and p["gap_ms"] == 4200
    assert p["prev_request_id"] is None and p["created_at"] == 1_760_000_000.5
    assert insert_params({**ROW, "gap_ms": None, "run_id": ""})["gap_ms"] is None
    assert insert_params({**ROW, "run_id": ""})["run_id"] is None


class _Cur:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self.log.append((sql, list(rows)))


class _Conn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _Cur(self.log)

    def commit(self):
        self.log.append(("commit", []))


class _Pool:
    def __init__(self):
        self.log = []

    def connection(self, timeout=None):
        return _Conn(self.log)

    def close(self):
        pass


def test_sink_writes_one_batch_in_one_transaction():
    pool = _Pool()
    sink = PostgresSink("", pool=pool)
    try:
        sink.emit_tool_decisions([ROW, {**ROW, "tool_use_id": "toolu_2", "outcome": "approved"}])
        sink.emit_tool_decisions([])
    finally:
        sink.close()
    assert pool.log[0][0] == INSERT_SQL and len(pool.log[0][1]) == 2 and pool.log[1][0] == "commit"
    assert len(pool.log) == 2


class _Sink:
    def __init__(self):
        self.order = []

    def emit_trace_steps(self, rows):
        self.order.append("steps")

    def emit_tool_decisions(self, rows):
        self.order.append(("decisions", len(rows)))


def test_writer_writes_decisions_after_steps_and_counts_failures():
    t = TraceRecorder()
    t.step("forward", "passed", "HTTP 200")
    t.tool_decisions = [ROW]
    sink = _Sink()
    w = TraceWriter(sink)
    w.submit(t)
    assert w.drain(5) and sink.order == ["steps", ("decisions", 1)]

    class Boom(_Sink):
        def emit_tool_decisions(self, rows):
            raise RuntimeError("db down")

    w = TraceWriter(Boom())
    w.submit(t)
    assert w.drain(5) and w.failed == 1


@pytest.mark.skipif(not os.environ.get("CC_TEST_POSTGRES_DSN"), reason="CC_TEST_POSTGRES_DSN not set")
def test_postgres_round_trip_applies_the_table_and_casts():
    import psycopg
    dsn = os.environ["CC_TEST_POSTGRES_DSN"]
    sink = PostgresSink(dsn, pool_size=1)  # applies schema.sql, so the table exists (idempotent on a second start)
    sink.close()
    sink = PostgresSink(dsn, pool_size=1)
    req = str(uuid.uuid4())
    try:
        sink.emit_tool_decisions([{**ROW, "request_id": req, "run_id": None, "gap_ms": None,
                                   "prev_request_id": str(uuid.uuid4())}])
    finally:
        sink.close()
    with psycopg.connect(dsn) as conn:
        got = conn.execute("SELECT outcome, command_class, interrupted, gap_ms, run_id, length(conversation_id), "
                           "extract(epoch FROM created_at) FROM cc_tool_decisions WHERE request_id = %s",
                           (req,)).fetchall()
    assert len(got) == 1
    outcome, cls, interrupted, gap, run_id, conv_len, at = got[0]
    assert (outcome, cls, interrupted, gap, run_id, conv_len) == ("rejected_user", "rm", True, None, None, 64)
    assert abs(float(at) - ROW["created_at"]) < 0.01
