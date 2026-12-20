"""Tests for the automated quality-drift gate (_DashboardDB.check_quality_drift).

Uses a real throwaway Postgres (CC_TEST_POSTGRES_DSN only) since the
drift check is a nontrivial SQL query (two time-windowed aggregates joined
per agent) — a DB-free unit test would just be re-testing the query string,
not the actual windowing/threshold logic. Matches the existing convention in
test_cbe_postgres_sink.py (skip cleanly if no DSN is configured).
"""
from __future__ import annotations
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")  # test-only: never the product database variable
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


def _insert_eval(conn, agent_id, ts, score):
    conn.execute(
        """INSERT INTO cc_cbe_evaluations (packet_id, agent_id, timestamp, overall_score, signal_count)
           VALUES (gen_random_uuid(), %s, %s, %s, 1)""",
        (agent_id, ts, score),
    )


@requires_postgres
def test_drift_detected_when_recent_scores_drop():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    agent_id = f"test-drift-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    conn = psycopg.connect(POSTGRES_DSN)
    try:
        for i in range(10):
            _insert_eval(conn, agent_id, now - timedelta(hours=2, minutes=i * 5), 0.85)
        for i in range(8):
            _insert_eval(conn, agent_id, now - timedelta(minutes=i * 5), 0.55)
        conn.commit()

        db = _DashboardDB(POSTGRES_DSN)
        alerts = db.check_quality_drift()
        matching = [a for a in alerts if a["agent_id"] == agent_id]
        assert len(matching) == 1
        alert = matching[0]
        assert alert["recent_avg"] < alert["baseline_avg"]
        assert alert["delta_pct"] > 15.0
        assert alert["recent_count"] == 8
        assert alert["baseline_count"] == 10
    finally:
        conn.execute("DELETE FROM cc_cbe_evaluations WHERE agent_id = %s", (agent_id,))
        conn.commit()
        conn.close()


@requires_postgres
def test_no_alert_when_scores_are_stable():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    agent_id = f"test-stable-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    conn = psycopg.connect(POSTGRES_DSN)
    try:
        for i in range(10):
            _insert_eval(conn, agent_id, now - timedelta(hours=2, minutes=i * 5), 0.85)
        for i in range(8):
            _insert_eval(conn, agent_id, now - timedelta(minutes=i * 5), 0.84)  # negligible drop
        conn.commit()

        db = _DashboardDB(POSTGRES_DSN)
        alerts = db.check_quality_drift()
        matching = [a for a in alerts if a["agent_id"] == agent_id]
        assert matching == []
    finally:
        conn.execute("DELETE FROM cc_cbe_evaluations WHERE agent_id = %s", (agent_id,))
        conn.commit()
        conn.close()


@requires_postgres
def test_no_alert_with_insufficient_samples():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    agent_id = f"test-sparse-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    conn = psycopg.connect(POSTGRES_DSN)
    try:
        # Only 2 samples in each window — below the default min_samples=5,
        # so this must not fire even though the drop is large.
        _insert_eval(conn, agent_id, now - timedelta(hours=2), 0.90)
        _insert_eval(conn, agent_id, now - timedelta(hours=1, minutes=55), 0.90)
        _insert_eval(conn, agent_id, now - timedelta(minutes=5), 0.30)
        _insert_eval(conn, agent_id, now - timedelta(minutes=2), 0.30)
        conn.commit()

        db = _DashboardDB(POSTGRES_DSN)
        alerts = db.check_quality_drift()
        matching = [a for a in alerts if a["agent_id"] == agent_id]
        assert matching == []
    finally:
        conn.execute("DELETE FROM cc_cbe_evaluations WHERE agent_id = %s", (agent_id,))
        conn.commit()
        conn.close()


@requires_postgres
def test_record_and_query_quality_alert():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    db = _DashboardDB(POSTGRES_DSN)
    alert = {
        "agent_id": f"test-record-{uuid.uuid4().hex[:8]}",
        "recent_avg": 0.5, "baseline_avg": 0.8, "delta_pct": 37.5,
        "recent_count": 10, "baseline_count": 10,
        "window_minutes": 60, "baseline_hours": 24,
    }
    db.record_quality_alert(alert)
    try:
        queried = db.query_quality_alerts(limit=200)
        matching = [a for a in queried if a["agent_id"] == alert["agent_id"]]
        assert len(matching) == 1
        assert matching[0]["delta_pct"] == 37.5
    finally:
        conn = psycopg.connect(POSTGRES_DSN)
        conn.execute("DELETE FROM cc_quality_alerts WHERE agent_id = %s", (alert["agent_id"],))
        conn.commit()
        conn.close()


@requires_postgres
def test_two_replicas_write_the_alert_exactly_once():
    """Two dashboard replicas (two _DashboardDB, each with its own pool) find the same drift in the same check and race
    to record it: one row, one writer; a later check in the same window writes nothing more."""
    import threading

    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    agent = f"test-replicas-{uuid.uuid4().hex[:8]}"
    alert = {"agent_id": agent, "recent_avg": 0.5, "baseline_avg": 0.8, "delta_pct": 37.5, "recent_count": 10,
             "baseline_count": 10, "window_minutes": 60, "baseline_hours": 24}
    replicas = [_DashboardDB(POSTGRES_DSN), _DashboardDB(POSTGRES_DSN)]
    start, wrote = threading.Barrier(2), []

    def run(db):
        start.wait()
        wrote.append(db.record_quality_alert(dict(alert)))

    try:
        threads = [threading.Thread(target=run, args=(db,)) for db in replicas]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sorted(wrote) == [False, True]
        assert replicas[0].record_quality_alert(dict(alert)) is False  # next check, same window
        assert len([a for a in replicas[1].query_quality_alerts(limit=200) if a["agent_id"] == agent]) == 1
        other = dict(alert, agent_id=agent + "-b")  # another agent is not suppressed
        assert replicas[1].record_quality_alert(other) is True
    finally:
        conn = psycopg.connect(POSTGRES_DSN)
        conn.execute("DELETE FROM cc_quality_alerts WHERE agent_id LIKE %s", (agent + "%",))
        conn.commit()
        conn.close()
