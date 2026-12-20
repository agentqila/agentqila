"""cc_plan_snapshots and its writer: structure only (no title ever stored), fail open, additive schema."""
from __future__ import annotations

import json
import logging
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import plan_record
from context_compiler.metrics.postgres import SCHEMA_SQL

core = pytest.importorskip("context_compiler._core")
RUN = str(uuid.uuid4())
SECRET = "SECRET-TITLE-do-not-store"
TODOS = {"todos": [{"content": SECRET, "activeForm": SECRET, "status": "completed"},
                   {"content": SECRET + "2", "activeForm": "x", "status": "in_progress"},
                   {"content": "c", "activeForm": "x", "status": "pending"}]}


@pytest.fixture()
def conn():
    import psycopg
    with scratch_dsn("cc_plan") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            yield c


@requires_postgres
def test_plan_snapshot_is_structure_only(conn):
    assert plan_record.record(conn, RUN, None, 4, "TodoWrite", TODOS) is True
    row = conn.execute("SELECT tool, kind, items, pending, in_progress, completed, other, statuses, turn_seq "
                       "FROM cc_plan_snapshots WHERE run_id = %s", (RUN,)).fetchone()
    assert row == ("TodoWrite", "todo", 3, 1, 1, 1, 0, [2, 1, 0], 4)
    dumped = conn.execute("SELECT row_to_json(s)::text FROM cc_plan_snapshots s").fetchone()[0]
    assert SECRET not in dumped and "content" not in dumped


@requires_postgres
def test_unknown_tool_writes_no_row(conn):
    assert plan_record.record(conn, RUN, None, 1, "Read", {"file_path": "a"}) is False
    assert conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots").fetchone()[0] == 0


@requires_postgres
def test_schema_reapply_is_idempotent(conn):
    conn.execute(SCHEMA_SQL)
    conn.execute(SCHEMA_SQL)
    assert conn.execute("SELECT to_regclass('cc_plan_snapshots') IS NOT NULL").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM pg_indexes WHERE tablename = 'cc_plan_snapshots'").fetchone()[0] == 2


class _Rec:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def execute(self, sql, params=()):
        if self.fail:
            raise RuntimeError(SECRET)
        self.calls.append(params)


def test_core_without_the_binding_returns_false_and_logs_the_type(monkeypatch, caplog):
    monkeypatch.delattr(core, "plan_snapshot")
    w = _Rec()
    with caplog.at_level(logging.DEBUG, logger="context_compiler.plan_record"):
        assert plan_record.record(w, RUN, None, 1, "TodoWrite", TODOS) is False
    assert w.calls == [] and "AttributeError" in caplog.text and SECRET not in caplog.text


def test_writer_failure_is_swallowed_and_message_not_logged(caplog):
    with caplog.at_level(logging.DEBUG, logger="context_compiler.plan_record"):
        assert plan_record.record(_Rec(fail=True), RUN, None, 1, "TodoWrite", TODOS) is False
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


def test_params_carry_counts_only():
    w = _Rec()
    assert plan_record.record(w, RUN, None, 2, "TodoWrite", json.dumps(TODOS)) is True
    assert SECRET not in repr(w.calls)
