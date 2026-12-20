"""A shell tool call's allow-listed command head is recorded beside its span (cc_spans.command_head).

Rust extracts the head (cc_safety::command_head, exposed as `_core.tool_command_heads`); the tracker passes it to the span
start, the Postgres sink stores it, and the advisor's statistics group by it. The head holds no argument, so it is kept
whatever CC_PROXY_STORE_CONTENT says. Postgres tests run on a scratch database (CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
if str(_DEMO) not in sys.path:
    sys.path.insert(0, str(_DEMO))

import context_compiler  # noqa: E402
from cc_runs import RunTracker  # noqa: E402
from context_compiler import _core  # noqa: E402
from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn  # noqa: E402


class FakeCC:
    def __init__(self):
        self.starts = []

    def _emit_span_start(self, span_id, name, start, parent, kind, conv, tool_use_id="", prompt_preview="",
                         prompt_kind="", prompt_sender="", command_head=""):
        self.starts.append({"span_id": span_id, "name": name, "parent": parent, "kind": kind, "start": start,
                            "tool_use_id": tool_use_id, "command_head": command_head})

    def _emit_span_summary(self, *a, **k):
        pass


def _tool_starts(tool, inp, tid="toolu_1"):
    cc = FakeCC()
    first = [{"role": "user", "content": "go"}]
    RunTracker(cc).begin(first + [
        {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": tool, "input": inp}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}])
    return [s for s in cc.starts if s["kind"] == "tool"]


def test_the_binding_returns_the_rust_heads():
    assert _core.tool_command_heads("Bash", json.dumps({"command": "cargo test -p x"})) == ["cargo test"]
    assert _core.tool_command_heads("Read", json.dumps({"command": "cargo test"})) == []
    assert _core.tool_command_heads("Bash", "not json") == []


def test_a_bash_call_is_stored_with_its_head():
    (s,) = _tool_starts("Bash", {"command": "cargo test -p x"})
    assert s["command_head"] == "cargo test"


def test_chained_commands_keep_only_allow_listed_heads():
    (s,) = _tool_starts("Bash", {"command": "cd x && cargo test | tee out"})
    assert s["command_head"] == "cargo test"  # cd and tee are not allow-listed; no argument (x, out) appears


def test_a_shell_wrapper_stores_no_head():
    (s,) = _tool_starts("Bash", {"command": 'bash -c "cargo test"'})
    assert not s["command_head"]


def test_a_non_shell_tool_stores_no_head():
    (s,) = _tool_starts("Read", {"file_path": "/etc/passwd", "command": "cargo test"})
    assert not s["command_head"]


def test_the_stored_text_holds_no_argument_or_secret():
    (s,) = _tool_starts("Bash", {"command": "API_KEY=sk-live-123 cargo test --token=sk-abc /secret/path"})
    head = s["command_head"]
    assert head in ("", "cargo test")
    for leak in ("sk-", "API_KEY", "--token", "/secret", "123"):
        assert leak not in head


def test_the_head_is_still_stored_with_content_storage_off_and_nothing_else_changes(monkeypatch):
    def run(value):
        monkeypatch.setenv("CC_PROXY_STORE_CONTENT", value)
        (s,) = _tool_starts("Bash", {"command": "git status"}, tid="toolu_X")
        return {k: v for k, v in s.items() if k not in ("span_id", "start", "parent")}

    off, on = run("0"), run("1")
    assert off == on and off["command_head"] == "git status"


def test_the_interceptor_puts_the_head_on_the_span_start_row():
    from context_compiler import ContextInterceptor
    rows = []

    class Sink:
        def emit_span(self, d):
            rows.append(d)

        def emit(self, *a, **k):
            pass

    cc = ContextInterceptor(level="O2", agent_id="t", metrics_sink=Sink())
    cc._emit_span_start(str(uuid.uuid4()), "Bash", 1.0, None, "tool", "c", tool_use_id="t1", command_head="cargo test")
    cc._emit_span_start(str(uuid.uuid4()), "Read", 1.0, None, "tool", "c", tool_use_id="t2")
    heads = [r["command_head"] for r in rows if r.get("is_start")]
    assert heads == ["cargo test", None]


def test_the_migration_adds_one_nullable_column_and_drops_nothing():
    from context_compiler.runs import RUN_TABLES_SQL
    schema = (Path(context_compiler.__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    assert RUN_TABLES_SQL.strip() in schema
    block = RUN_TABLES_SQL.split("column_name = 'command_head'", 1)[1].split("END IF;", 1)[0]
    assert re.search(r"ADD COLUMN IF NOT EXISTS command_head VARCHAR\(255\);", block)
    assert "NOT NULL" not in block and "DEFAULT" not in block
    assert not re.search(r"\b(DROP|RENAME|ALTER COLUMN)\b", RUN_TABLES_SQL, re.IGNORECASE)


# ── Postgres (scratch database) ─────────────────────────────────────────────────────────────

def _columns(c) -> list:
    return c.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default
                        FROM information_schema.columns WHERE table_schema = current_schema()
                        ORDER BY table_name, ordinal_position""").fetchall()


@pytest.fixture
def dsn():
    with scratch_dsn("cc_head") as d:
        yield d


@requires_postgres
def test_applying_the_migration_twice_changes_nothing(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler.runs import RUN_TABLES_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        c.commit()
        before = _columns(c)
        col = [r for r in before if r[0] == "cc_spans" and r[1] == "command_head"]
        assert col and col[0][3] == "YES" and col[0][4] is None
        c.execute(SCHEMA_SQL)
        c.execute(RUN_TABLES_SQL)
        c.commit()
        assert _columns(c) == before


@requires_postgres
def test_an_existing_database_gains_the_column_without_touching_rows(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    sid = str(uuid.uuid4())
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, kind, name) VALUES (%s, 'a', NOW(), 'tool', 'Bash')", (sid,))
        c.execute("ALTER TABLE cc_spans DROP COLUMN command_head")
        c.commit()
        c.execute(SCHEMA_SQL)
        c.commit()
        assert c.execute("SELECT command_head, name FROM cc_spans WHERE span_id = %s", (sid,)).fetchone() == (None, "Bash")


@requires_postgres
def test_the_sink_stores_the_head_and_the_statistics_group_by_it(dsn):
    from context_compiler.dashboard.server import ADVISOR_TOOL_HEAD_STATS_SQL
    from context_compiler.metrics.postgres import PostgresSink
    import psycopg
    PostgresSink(dsn, pool_size=1).close()  # schema
    run = str(uuid.uuid4())
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO cc_runs (run_id, title, model, started_at, requests) VALUES (%s, 'm', 'x', %s, 1)", (run, t0))
        # (name, head, seconds, errored)
        for name, head, secs, err in (("Bash", "cargo test", 10, False), ("Bash", "cargo test", 30, True),
                                      ("Bash", "git status", 1, False), ("Bash", None, 5, False),
                                      ("Read", None, 1, False)):
            c.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name,
                         command_head, task_completed, error_patterns, metadata)
                         VALUES (%s, 'a', %s, %s, %s, 1, 'tool', %s, %s, %s, %s, '{"error_tracked": true}')""",
                      (str(uuid.uuid4()), t0, t0 + timedelta(seconds=secs), run, name, head, not err,
                       ["tool returned an error"] if err else None))
        c.commit()
        rows = c.execute(ADVISOR_TOOL_HEAD_STATS_SQL, {"ids": [run]}).fetchall()
    by = {(r[0], r[1]): r for r in rows}
    assert set(by) == {("Bash", "cargo test"), ("Bash", "git status")}
    name, head, calls, p50, p95, errors = by[("Bash", "cargo test")]
    assert calls == 2 and errors == 1 and abs(p50 - 20000) < 1 and 29000 <= p95 < 30000


@requires_postgres
def test_a_real_span_start_row_reaches_the_table(dsn):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(dsn, pool_size=1)
    sid, other = str(uuid.uuid4()), str(uuid.uuid4())
    base = {"agent_id": "a", "environment": "t", "start_time": 1.7e9, "is_start": True, "kind": "tool", "metadata": "{}"}
    sink.emit_span({**base, "span_id": sid, "name": "Bash", "command_head": "cargo test"})
    sink.emit_span({**base, "span_id": other, "name": "Read"})  # a row without the key (older emitters)
    sink.flush() if hasattr(sink, "flush") else None
    sink.close()
    with psycopg.connect(dsn) as c:
        got = dict(c.execute("SELECT span_id::text, command_head FROM cc_spans WHERE span_id IN (%s, %s)", (sid, other)).fetchall())
    assert got == {sid: "cargo test", other: None}


@requires_postgres
def test_spans_still_record_when_the_column_is_missing(dsn):
    """An un-migrated cc_spans (no command_head): span starts are written without the head, not lost."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(dsn, pool_size=1)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("ALTER TABLE cc_spans DROP COLUMN command_head")
    sid = str(uuid.uuid4())
    sink.emit_span({"agent_id": "a", "environment": "t", "start_time": 1.7e9, "is_start": True, "kind": "tool",
                    "metadata": "{}", "span_id": sid, "name": "Bash", "command_head": "cargo test"})
    sink.flush()
    sink.close()
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT name FROM cc_spans WHERE span_id = %s", (sid,)).fetchone() == ("Bash",)
    assert sink.failed == 0


def test_the_span_start_statement_can_leave_the_head_out():
    from context_compiler.metrics.postgres import span_start_sql, SPAN_START_SQL
    assert span_start_sql() == SPAN_START_SQL
    sql = span_start_sql(head=False)
    assert "command_head" not in sql and "%(turn_seq)s)" in sql and "ON CONFLICT (span_id) DO NOTHING" in sql
