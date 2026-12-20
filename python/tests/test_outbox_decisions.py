"""Proxy hardening Task 12b (D7): guard, guardrail and breakpoint decision rows are mandatory: a database outage keeps
them in the outbox and replays them; optional rows (spans, telemetry, run deltas) are still dropped and counted."""
import pytest

from context_compiler import outbox as ob
from context_compiler.metrics import postgres as pgm

DAY = 86_400_000


class OperationalError(Exception):
    pass


class _Cur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        if self.conn.pool.down:
            raise OperationalError("server closed the connection")
        self.conn.pool.store.extend((sql, dict(r)) for r in rows)

    def execute(self, sql, params=None):
        self.executemany(sql, [params or {}])


class _Conn:
    def __init__(self, pool):
        self.pool = pool

    def __enter__(self):
        if self.pool.down:
            raise OperationalError("connection refused")
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _Cur(self)

    def execute(self, sql, params=None):
        _Cur(self).execute(sql, params)

    def commit(self):
        pass

    def rollback(self):
        pass


class _Pool:
    def __init__(self):
        self.store, self.down = [], False

    def connection(self, **kw):
        return _Conn(self)


def _sink(tmp_path):
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._pool = _Pool()
    s._usage_timing = s._usage_completion = s._usage_idem = False
    s._write_order = pgm._WRITE_ORDER
    s.failed = s.written = s.dropped = 0
    s.outbox = ob.Outbox(tmp_path)
    return s


GUARD = (pgm._GUARD, {"run_id": None, "root_run_id": None, "request_id": None, "kind": "loop", "action": "warn",
                      "message": "Bash was called 3 times", "usd": 0.0})
GUARDRAIL = (pgm._GUARDRAIL, {"packet_id": None, "agent_id": "a", "timestamp": 1.0, "rule_name": "r",
                              "action_taken": "warn", "source_type": "s", "source_name": None, "detail": None,
                              "run_id": None, "turn_seq": None})
SPAN = (pgm._TELEMETRY, {"x": 1})


def test_an_outage_keeps_decision_rows_and_drops_only_optional_ones(tmp_path, monkeypatch):
    s = _sink(tmp_path)
    monkeypatch.setattr(pgm.PostgresSink, "_prepare", staticmethod(lambda batch: {
        k: [r for kk, r in batch if kk == k] for k, _ in pgm._WRITE_ORDER}))
    s._pool.down = True
    s._write_batch([GUARD, GUARDRAIL, SPAN])
    assert s.outbox.status()["outbox_backlog"] == 2 and s.failed == 1  # the span is the only drop
    s._pool.down = False
    assert s.outbox.replay(open_sink=s.replay_session, now_ms=ob._now_ms() + DAY) == 2
    sqls = [sql for sql, _ in s._pool.store]
    assert any("cc_guard_events" in q for q in sqls) and any("cc_guardrail_events" in q for q in sqls)
    assert s.outbox.status()["outbox_backlog"] == 0


def test_without_an_outbox_the_batch_is_dropped_as_before(tmp_path, monkeypatch):
    s = _sink(tmp_path)
    s.outbox = None
    monkeypatch.setattr(pgm.PostgresSink, "_prepare", staticmethod(lambda batch: {
        k: [r for kk, r in batch if kk == k] for k, _ in pgm._WRITE_ORDER}))
    s._pool.down = True
    s._write_batch([GUARD, SPAN])
    assert s.failed == 2


def test_the_mandatory_kinds_are_the_decision_tables():
    assert set(pgm.MANDATORY_BATCH_KINDS) == {pgm._GUARD, pgm._GUARD_WS, pgm._GUARDRAIL, pgm._BREAKPOINT}
