"""PostgresSink writes telemetry off the caller's thread, in batches (stub pool, no database).

emit / emit_content / emit_span only enqueue; one writer thread groups rows per table and
writes each group with executemany in one transaction.
"""
from __future__ import annotations

import logging
import math
import threading
import time

import pytest

from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.postgres import PostgresSink

FAKE_DSN = "postgresql://cc_user:hunter2-pw@db.internal:5432/cc"


class _Cursor:
    def __init__(self, pool):
        self._pool = pool

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self._pool.on_write(sql, list(rows))


class _Conn:
    def __init__(self, pool):
        self._pool = pool

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _Cursor(self._pool)

    def execute(self, sql, params=None):
        self._pool.on_write(sql, [params])

    def commit(self):
        self._pool.commits += 1


class StubPool:
    """Records every executemany as (table, rows). Can sleep, block or raise per call."""

    def __init__(self, sleep=0.0, fail_first=0, gate=None):
        self.calls = []
        self.commits = 0
        self.sleep = sleep
        self.fail_first = fail_first
        self.gate = gate  # threading.Event the writer waits on before each write
        self.closed = False

    def connection(self):
        return _Conn(self)

    def on_write(self, sql, rows):
        if self.gate is not None:
            self.gate.wait(10)
        if self.sleep:
            time.sleep(self.sleep)
        if self.fail_first > 0:
            self.fail_first -= 1
            raise ConnectionError(f"could not connect to {FAKE_DSN}")
        self.calls.append((_table(sql), rows))

    def close(self):
        self.closed = True


class DownPool:
    """Every connection attempt fails, with the DSN in the message (as psycopg's do)."""

    def connection(self):
        raise ConnectionError(f"connection to {FAKE_DSN} failed")

    def close(self):
        pass


def _table(sql):
    s = " ".join(sql.split())
    if "INTO cc_telemetry" in s:
        return "telemetry"
    if "INTO cc_content" in s:
        return "content"
    if "INTO cc_spans" in s:
        return "span_start" if "DO NOTHING" in s else "span_end"
    return s[:40]


def _packet(i=0, span_id=""):
    return TelemetryPacket(agent_id="t", source_type="tool", source_name=f"n{i}", input_tokens=10,
                           output_tokens=5, span_id=span_id)


def _span_start(sid):
    return {"span_id": sid, "agent_id": "t", "environment": "dev", "start_time": time.time(),
            "is_start": True, "name": "run", "kind": "run", "conversation_id": "c"}


def _span_end(sid):
    return {"span_id": sid, "agent_id": "t", "environment": "dev", "start_time": time.time(),
            "duration_ms": 5.0}


def _sink(pool, **kw):
    return PostgresSink(FAKE_DSN, pool=pool, **kw)


def _timings_ms(fn, n=50):
    out = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000)
    return sorted(out)


def _fast(fn, n=50):
    """p95 under 1 ms, and no call anywhere near a database round trip (the stub DB
    takes 50 ms per write). p95 rather than max: a GIL hand-off to the writer thread
    can cost one call a few ms on a busy machine; that is not the DB on the caller."""
    t = _timings_ms(fn, n)
    return t[int(n * 0.95) - 1] < 1.0 and t[-1] < 25.0


@pytest.mark.parametrize("pool_factory", [lambda: StubPool(sleep=0.05), DownPool],
                         ids=["slow-db", "db-down"])
def test_emits_return_fast_and_never_raise(pool_factory):
    sink = _sink(pool_factory())
    try:
        assert _fast(lambda: sink.emit(_packet()))
        assert _fast(lambda: sink.emit_content("p", "tool", "Bash", "a" * 5000, "b", 10, 1))
        assert _fast(lambda: sink.emit_span(_span_start("11111111-1111-1111-1111-111111111111")))
        assert _fast(lambda: sink.emit_span(_span_end("11111111-1111-1111-1111-111111111111")))
    finally:
        sink.close(timeout=0.2)


def test_rows_are_batched_with_executemany():
    pool = StubPool()
    sink = _sink(pool, batch_size=500)
    n = 1234
    for i in range(n):
        sink.emit(_packet(i))
    assert sink.flush(5.0)
    tel = [rows for table, rows in pool.calls if table == "telemetry"]
    assert sum(len(r) for r in tel) == n
    assert len(tel) <= math.ceil(n / 500) + 1
    assert sink.queued == n and sink.written == n and sink.dropped == 0 and sink.failed == 0
    sink.close()


def test_content_and_telemetry_interleaved_still_batch_per_table():
    """The interceptor emits content then packet for every piece: they must not
    degrade into one executemany per row."""
    pool = StubPool()
    sink = _sink(pool, batch_size=500)
    for i in range(300):
        sink.emit_content(f"p{i}", "tool", "Bash", "orig", "comp", 10, 5)
        sink.emit(_packet(i))
    assert sink.flush(5.0)
    assert len(pool.calls) <= 2 * (math.ceil(600 / 500) + 1)
    assert sink.written == 600
    sink.close()


def test_span_start_precedes_span_end_and_end_follows_its_telemetry():
    pool = StubPool()
    sink = _sink(pool)
    sid = "22222222-2222-2222-2222-222222222222"
    sink.emit_span(_span_start(sid))
    for i in range(5):
        sink.emit(_packet(i, span_id=sid))
    sink.emit_span(_span_end(sid))
    assert sink.flush(5.0)
    order = [table for table, _ in pool.calls]
    assert order.index("span_start") < order.index("telemetry") < order.index("span_end")
    sink.close()


def test_span_end_in_a_later_batch_than_its_start():
    pool = StubPool()
    sink = _sink(pool)
    sid = "33333333-3333-3333-3333-333333333333"
    sink.emit_span(_span_start(sid))
    assert sink.flush(5.0)
    sink.emit_span(_span_end(sid))
    sink.emit_span(_span_end(sid))  # a second end (end_request runs every request) stays after the first
    assert sink.flush(5.0)
    order = [table for table, _ in pool.calls]
    assert order == ["span_start", "span_end"]
    assert len(pool.calls[1][1]) == 2
    sink.close()


def test_queue_full_drops_and_counts_without_blocking():
    gate = threading.Event()
    pool = StubPool(gate=gate)
    sink = _sink(pool, max_queue=10, batch_size=5)
    try:
        assert _fast(lambda: sink.emit(_packet()), n=100)
        assert sink.dropped > 0
        assert sink.queued + sink.dropped == 100
    finally:
        gate.set()
    assert sink.flush(5.0)
    assert sink.written == sink.queued
    sink.close()


def test_db_error_is_counted_logged_by_type_only_and_writer_keeps_going(caplog):
    pool = StubPool(fail_first=1)
    sink = _sink(pool)
    with caplog.at_level(logging.WARNING, logger="context_compiler.metrics.postgres"):
        for i in range(3):
            sink.emit(_packet(i))
        assert sink.flush(5.0)
        for i in range(4):
            sink.emit(_packet(i))
        assert sink.flush(5.0)
    assert sink.failed == 3 and sink.written == 4
    log = caplog.text
    assert "ConnectionError" in log
    assert "hunter2" not in log and "db.internal" not in log
    sink.close()


def test_db_down_counts_failures_and_never_raises(caplog):
    sink = _sink(DownPool())
    with caplog.at_level(logging.WARNING, logger="context_compiler.metrics.postgres"):
        sink.emit(_packet())
        sink.emit_content("p", "tool", "Bash", "o", "c", 1, 1)
        assert sink.flush(5.0)
    assert sink.failed == 2 and sink.written == 0
    assert "hunter2" not in caplog.text
    sink.close()


def test_flush_is_bounded_when_the_writer_is_stuck():
    gate = threading.Event()
    sink = _sink(StubPool(gate=gate))
    sink.emit(_packet())
    t0 = time.perf_counter()
    assert sink.flush(0.2) is False
    assert time.perf_counter() - t0 < 1.0
    gate.set()
    assert sink.flush(5.0)
    sink.close()


def test_close_flushes_pending_rows_and_later_emits_are_dropped():
    pool = StubPool()
    sink = _sink(pool)
    for i in range(7):
        sink.emit(_packet(i))
    sink.close()
    assert sink.written == 7 and pool.closed
    sink.emit(_packet())  # must not raise
    assert sink.dropped == 1


def test_content_is_redacted_by_the_writer():
    secret = "sk-" + "ant-" + "oat01-" + "Wq6SdvJuRvulqXiil2cW" * 4
    pool = StubPool()
    sink = _sink(pool)
    sink.emit_content("p1", "tool", "Bash", f"token {secret}", f"token {secret}", 10, 10)
    assert sink.flush(5.0)
    (table, rows), = pool.calls
    assert table == "content"
    assert secret not in rows[0]["original"] and secret not in rows[0]["compressed"]
    sink.close()


class RowCheckingPool(StubPool):
    """Fails any executemany that contains a row named BAD, with the given error type."""

    def __init__(self, error):
        super().__init__()
        self.error = error
        self.attempts = 0

    def on_write(self, sql, rows):
        self.attempts += 1
        if any(r.get("source_name") == "BAD" for r in rows):
            raise self.error("invalid input for column")
        self.calls.append((_table(sql), rows))


def test_one_bad_row_costs_only_itself():
    import psycopg
    pool = RowCheckingPool(psycopg.DataError)
    sink = _sink(pool)
    for name in ("a", "b", "BAD", "c", "d"):
        sink.emit(TelemetryPacket(agent_id="t", source_name=name))
    sink.emit_content("p", "tool", "BAD", "o", "c", 1, 1)
    sink.emit_content("q", "tool", "ok", "o", "c", 1, 1)
    assert sink.flush(5.0)
    written = sorted(r["source_name"] for _, rows in pool.calls for r in rows)
    assert written == ["a", "b", "c", "d", "ok"]
    assert sink.written == 5 and sink.failed == 2
    sink.close()


def test_connection_errors_drop_the_batch_without_row_retries():
    import psycopg
    pool = RowCheckingPool(psycopg.OperationalError)
    sink = _sink(pool)
    for name in ("a", "BAD", "c"):
        sink.emit(TelemetryPacket(agent_id="t", source_name=name))
    assert sink.flush(5.0)
    assert pool.attempts == 1 and sink.failed == 3 and sink.written == 0
    sink.close()


def test_nul_characters_are_stripped_from_text_values():
    pool = StubPool()
    sink = _sink(pool)
    sink.emit_content("p", "tool", "Ba\x00sh", "a\x00b", "a\x00b", 1, 1)
    sink.emit(TelemetryPacket(agent_id="t\x00", source_name="n", pii_types=["em\x00ail"]))
    assert sink.flush(5.0)
    rows = {table: rows[0] for table, rows in pool.calls}
    assert rows["content"]["original"] == "ab" and rows["content"]["compressed"] == "ab"
    assert rows["content"]["source_name"] == "Bash"
    assert rows["telemetry"]["agent_id"] == "t" and rows["telemetry"]["pii_types"] == ["email"]
    sink.close()


def test_nul_split_secret_is_redacted_not_stored():
    """NULs are stripped before redaction: a key split by NULs is still a key once they go."""
    halves = ("N" * 15, "N" * 15)
    split_key = "sk-" + "ant-" + "api03-" + halves[0] + "\x00" + halves[1]
    pool = StubPool()
    sink = _sink(pool)
    sink.emit_content("p", "tool", "Read", f"key {split_key}", f"key {split_key}!", 1, 1)
    assert sink.flush(5.0)
    (table, rows), = pool.calls
    assert table == "content"
    for col in ("original", "compressed"):
        assert "N" * 20 not in rows[0][col] and "\x00" not in rows[0][col]
        assert "[REDACTED_SECRET_" in rows[0][col]  # the storage gate's marker
    sink.close()


# ── Live PostgreSQL (insert-only; skipped unless CC_TEST_POSTGRES_DSN is set) ──

POSTGRES_DSN = __import__("os").environ.get("CC_TEST_POSTGRES_DSN", "")


@pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
def test_live_batched_span_telemetry_content_round_trip():
    import uuid

    import psycopg

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    try:
        sid = str(uuid.uuid4())
        sink.emit_span({**_span_start(sid), "agent_id": "test-async-writer"})
        packets = [_packet(i, span_id=sid) for i in range(3)]
        for p in packets:
            sink.emit_content(p.packet_id, "tool", "Bash", "original text", "compressed", 10, 5)
            sink.emit(p)
        sink.emit_span({**_span_end(sid), "agent_id": "test-async-writer"})
        assert sink.flush(10.0)
        assert sink.failed == 0 and sink.written == 8
        with psycopg.connect(POSTGRES_DSN) as conn:
            span = conn.execute("SELECT call_count, end_time IS NOT NULL, kind FROM cc_spans WHERE span_id = %s",
                                (sid,)).fetchone()
            content = conn.execute("SELECT count(*) FROM cc_content WHERE packet_id = ANY(%s::uuid[])",
                                   ([p.packet_id for p in packets],)).fetchone()[0]
        assert span == (3, True, "run")
        assert content == 3
    finally:
        sink.close()
