"""The opt-in scheduled retention run (retention_job.py) and the new retained tables."""
import logging

import pytest

from context_compiler import retention_job as rj
from context_compiler.metrics import postgres as pgm


def test_governed_telemetry_and_rules_tables_are_retained_but_not_the_audit_log():
    tables = dict(pgm.RETENTION_TABLES)
    assert tables["cc_tool_decisions"] == "created_at"
    assert tables["cc_guard_events"] == "created_at"
    assert tables["cc_rule_firings"] == "created_at"
    assert "cc_audit_log" not in tables
    assert not any(t in pgm.RETENTION_FIXED_DAYS or t in pgm.RETENTION_MIN_DAYS
                   for t in ("cc_tool_decisions", "cc_guard_events", "cc_rule_firings"))


def test_each_new_table_has_a_created_at_index():
    from context_compiler import tool_decisions_store
    sql = pgm.SCHEMA_SQL + tool_decisions_store.TOOL_DECISIONS_DDL
    for idx in ("idx_tool_decisions_created ON cc_tool_decisions(created_at", "idx_guard_events_created ON cc_guard_events(created_at",
                "idx_rule_firings_created ON cc_rule_firings(created_at)"):
        assert idx in sql


def test_off_by_default_and_opt_in():
    assert rj.config({})["enabled"] is False
    assert rj.config({"CC_RETENTION_JOB": "1"})["enabled"] is True
    assert rj.config({"CC_RETENTION_JOB": "on"})["enabled"] is True
    assert rj.config({"CC_RETENTION_JOB": "0"})["enabled"] is False


def test_window_interval_and_batch_limits_are_bounded():
    c = rj.config({"CC_RETENTION_JOB": "1", "CC_RETENTION_DAYS": "0", "CC_RETENTION_INTERVAL_S": "1", "CC_RETENTION_MAX_BATCHES": "x"})
    assert c["days"] == rj.DEFAULT_DAYS and c["interval_s"] == rj.MIN_INTERVAL_S and c["max_batches"] == rj.DEFAULT_MAX_BATCHES
    c = rj.config({"CC_RETENTION_DAYS": "45", "CC_RETENTION_INTERVAL_S": "3600", "CC_RETENTION_MAX_BATCHES": "7"})
    assert (c["days"], c["interval_s"], c["max_batches"]) == (45, 3600.0, 7)


class _Cur:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Conn:
    def __init__(self, lock=True):
        self.lock, self.calls = lock, []

    def execute(self, sql, params=None):
        self.calls.append(sql)
        return _Cur((self.lock,))

    def rollback(self):
        self.calls.append("rollback")

    def commit(self):
        self.calls.append("commit")


def test_a_replica_that_does_not_get_the_lock_deletes_nothing(monkeypatch):
    monkeypatch.setattr(pgm, "purge_old_rows", lambda *a, **k: pytest.fail("must not purge"))
    assert rj.run_once(_Conn(lock=False), days=30, max_batches=5) == {"skipped": True}


def test_run_once_logs_rows_removed_per_table_and_unlocks(monkeypatch, caplog):
    seen = {}

    def fake(conn, days, max_batches=None):
        seen.update(days=days, max_batches=max_batches)
        return {"cc_guard_events": 12, "cc_rule_firings": 0, "cc_tool_decisions": -1}

    monkeypatch.setattr(pgm, "purge_old_rows", fake)
    conn = _Conn()
    with caplog.at_level(logging.INFO, logger="context_compiler.retention_job"):
        out = rj.run_once(conn, days=14, max_batches=9)
    assert out["purged"]["cc_guard_events"] == 12 and seen == {"days": 14, "max_batches": 9}
    text = caplog.text
    assert "cc_guard_events=12" in text and "cc_tool_decisions" in text and "cc_rule_firings" not in text.split("failed")[0]
    assert any("pg_advisory_unlock" in c for c in conn.calls)


def test_purge_stops_after_max_batches():
    deleted = []

    class C:
        def commit(self):
            pass

        def transaction(self):
            import contextlib
            return contextlib.nullcontext()

        def execute(self, sql, params):
            deleted.append(sql)
            class R:
                rowcount = pgm.PURGE_BATCH
            return R()

    out = pgm.purge_old_rows(C(), 30, max_batches=2)
    assert out["cc_guard_events"] == 2 * pgm.PURGE_BATCH
    assert len(deleted) == 2 * (len(pgm.RETENTION_TABLES) + 1)
