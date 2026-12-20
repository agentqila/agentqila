"""A throwaway dashboard on a real port over a scratch Postgres database, for the browser tests that drive the real
stack (no mocked API). Never the live ports (8741 / 8760) and never the live database: the DSN comes from
CC_TEST_POSTGRES_DSN (scratch server) and the database is created fresh and dropped afterwards."""
from __future__ import annotations

import contextlib
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from _isolate import ensure_throwaway

ensure_throwaway()


def apply_schemas(dsn: str) -> None:
    """Every table the dashboard pages read, as the proxy and the dashboard create them at start."""
    import psycopg
    from context_compiler import attachments_store, runs, tool_decisions_store, trace
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        with c.transaction():
            c.execute(runs.RUN_TABLES_SQL)
        store.ensure_schema(c)
        c.execute(trace.TRACE_TABLE_DDL)
        c.execute(attachments_store.ATTACHMENTS_DDL)
        c.execute(tool_decisions_store.TOOL_DECISIONS_DDL)
        c.commit()


def seed_rows(dsn: str) -> SimpleNamespace:
    """Runs (one session), tool decisions over 12 tools, attachment events, guard events and a breakpoint event."""
    import psycopg
    now = datetime.now(timezone.utc)
    ids = SimpleNamespace(run=str(uuid.uuid4()), sub=str(uuid.uuid4()), other=str(uuid.uuid4()), session="sess-browser-1")
    with psycopg.connect(dsn) as c:
        for rid, parent, sess, title in ((ids.run, None, ids.session, "Browser walkthrough run"), (ids.sub, ids.run, "", "sub"),
                                         (ids.other, None, "sess-browser-2", "Other session run")):
            c.execute("INSERT INTO cc_runs (run_id, parent_run_id, session_id, client, title, model, started_at, requests, cost_usd)"
                      " VALUES (%s, %s, %s, 'claude-code', %s, 'claude-sonnet-5-5', %s, 3, 0.5)",
                      (rid, parent, sess, title, now - timedelta(hours=2)))
        tools = [f"Tool{i:02d}" for i in range(12)]
        for i, tool in enumerate(tools):  # 12 tools in the run's session: the by-tool table is long enough to filter
            c.execute("INSERT INTO cc_tool_decisions (created_at, request_id, run_id, tool, outcome) VALUES (%s, %s, %s, %s, 'approved')",
                      (now - timedelta(hours=1), str(uuid.uuid4()), ids.run, tool))
        for _ in range(3):
            c.execute("INSERT INTO cc_tool_decisions (created_at, request_id, run_id, tool, outcome) VALUES (%s, %s, %s, 'Bash', 'rejected_user')",
                      (now - timedelta(hours=1), str(uuid.uuid4()), ids.other))
        for ev, n, run in (("inclusion", 4, ids.run), ("upload", 2, ids.run), ("inclusion", 3, ids.other)):
            for _ in range(n):
                c.execute("INSERT INTO cc_attachment_events (created_at, request_id, run_id, event, block, est_status, est_tokens, "
                          "attachment_id, repeat) VALUES (%s, %s, %s, %s, 'user', 'estimated', 25, %s, false)",
                          (now - timedelta(hours=1), str(uuid.uuid4()), run, ev, uuid.uuid4().hex[:20]))
        for kind, action in (("loop", "warn"), ("spend", "block")):
            c.execute("INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, usd) VALUES (%s, %s, %s, %s, %s, 0.5)",
                      (ids.run, ids.run, str(uuid.uuid4()), kind, action))
        c.execute("INSERT INTO cc_breakpoint_events (breakpoint_id, agent_id, trigger_type, trigger_detail, mode, action_taken) "
                  "VALUES (%s, 'claude-code', 'always', %s::jsonb, 'prod', 'log')",
                  (str(uuid.uuid4()), '{"condition": "seeded-watch"}'))
        c.commit()
    return ids


class Server:
    """uvicorn on 127.0.0.1:`port` in a thread, serving `app`."""

    def __init__(self, app, port: int):
        import uvicorn
        self.port = port
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> "Server":
        self.thread.start()
        end = time.monotonic() + 30
        while time.monotonic() < end:
            with contextlib.suppress(OSError):
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return self
            time.sleep(0.2)
        raise RuntimeError("dashboard did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"
