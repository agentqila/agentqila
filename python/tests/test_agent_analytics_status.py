"""Run status in /api/agent-analytics.

The Claude Code proxy (proxy/cc_runs.py) refreshes a run's end_time after
every request, so an in-progress conversation always has end_time set.
Recent activity must still win over that, or a conversation that is
running right now shows as "Done" and never appears under Live.

Requires a live PostgreSQL; skipped when CC_TEST_POSTGRES_DSN is not set.
"""
from __future__ import annotations
import os
import uuid

import pytest

DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="CC_TEST_POSTGRES_DSN not set")


@pytest.fixture
def client_and_db():
    from fastapi.testclient import TestClient
    from context_compiler.dashboard.server import create_app
    from context_compiler.dashboard.auth import create_token

    app = create_app(DSN)
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    agent_id = f"test-status-{uuid.uuid4().hex[:8]}"

    import psycopg
    conn = psycopg.connect(DSN, autocommit=True)
    if conn.execute("SELECT to_regclass('cc_spans')").fetchone()[0] is None:
        # The proxy applies schema.sql; on a fresh database (a CI shard that ran no other proxy test first) do it here.
        from pathlib import Path
        from context_compiler.metrics import postgres
        conn.execute((Path(postgres.__file__).parent / "schema.sql").read_text(encoding="utf-8"))
    yield client, conn, agent_id  # insert-only: rows carry a unique agent_id and are left in place
    conn.close()


def _insert_run(conn, agent_id, *, start_ago_s, end_ago_s, last_activity_ago_s):
    span_id = str(uuid.uuid4())
    conn.execute(
        """INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, kind, name)
           VALUES (%s, %s, NOW() - make_interval(secs => %s),
                   CASE WHEN %s::float IS NULL THEN NULL ELSE NOW() - make_interval(secs => %s) END,
                   'run', 'run')""",
        (span_id, agent_id, start_ago_s, end_ago_s, end_ago_s),
    )
    if last_activity_ago_s is not None:
        conn.execute(
            """INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, span_id, input_tokens,
                   output_tokens, compression_ratio, quality_score, latency_ms)
               VALUES (%s, %s, NOW() - make_interval(secs => %s), %s, 1, 1, 1.0, 1.0, 0)""",
            (str(uuid.uuid4()), agent_id, last_activity_ago_s, span_id),
        )
    return span_id


def _status(client, agent_id, span_id):
    data = client.get(f"/api/agent-analytics?hours=1&agent_id={agent_id}").json()
    run = next(r for r in data["runs"] if r["span_id"] == span_id)
    return run["status"], run["is_active"]


def test_run_with_recent_activity_is_live_even_if_end_time_set(client_and_db):
    client, conn, agent_id = client_and_db
    # Proxy pattern: end_time refreshed 5s ago, telemetry 5s ago.
    span = _insert_run(conn, agent_id, start_ago_s=300, end_ago_s=5, last_activity_ago_s=5)
    assert _status(client, agent_id, span) == ("active", True)


def test_ended_run_with_no_recent_activity_is_done(client_and_db):
    client, conn, agent_id = client_and_db
    span = _insert_run(conn, agent_id, start_ago_s=900, end_ago_s=600, last_activity_ago_s=600)
    assert _status(client, agent_id, span) == ("done", False)


def test_open_run_with_no_recent_activity_is_idle(client_and_db):
    client, conn, agent_id = client_and_db
    span = _insert_run(conn, agent_id, start_ago_s=900, end_ago_s=None, last_activity_ago_s=600)
    assert _status(client, agent_id, span) == ("idle", True)
