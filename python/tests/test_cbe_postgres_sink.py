"""Tests for PostgresSink.emit_cbe_evaluation.

Follows the same pattern as test_postgres_sink.py: integration tests that
touch a live PostgreSQL are marked with CC_TEST_POSTGRES_DSN and skipped
when that env var is not set.
"""
from __future__ import annotations
import json
import os

import pytest

from context_compiler import cbe


# ── Unit tests (no database needed) ─────────────────────────────

def test_insert_cbe_evaluation_sql_uses_parameterized_placeholders():
    """INSERT SQL uses %(name)s placeholders, never f-strings or %s."""
    from context_compiler.metrics.postgres import INSERT_CBE_EVALUATION_SQL
    assert "%(packet_id)s" in INSERT_CBE_EVALUATION_SQL
    assert "%(agent_id)s" in INSERT_CBE_EVALUATION_SQL
    assert "%(breakdown)s" in INSERT_CBE_EVALUATION_SQL
    assert "f'" not in INSERT_CBE_EVALUATION_SQL
    assert "f\"" not in INSERT_CBE_EVALUATION_SQL


def test_schema_sql_has_cbe_evaluations_table():
    """The schema SQL file defines cc_cbe_evaluations."""
    from context_compiler.metrics.postgres import SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS cc_cbe_evaluations" in SCHEMA_SQL
    assert "idx_cbe_eval_agent" in SCHEMA_SQL


# ── Integration tests (require live PostgreSQL) ──────────────────

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(
    not POSTGRES_DSN,
    reason="CC_TEST_POSTGRES_DSN not set"
)


@requires_postgres
def test_emit_cbe_evaluation_writes_row():
    """Write a real evaluate_for_storage() result and read it back."""
    from context_compiler.metrics.postgres import PostgresSink

    evaluation = cbe.evaluate_for_storage(
        context="The capital of France is Paris.",
        task="What is the capital of France?",
        response="The capital of France is Paris.",
    )

    import uuid

    sink = PostgresSink(POSTGRES_DSN)
    try:
        # Unique ids: the table has no unique key on packet_id, so a fixed id
        # would read back a row written by an earlier run of this test.
        packet_id = str(uuid.uuid4())
        span_id = str(uuid.uuid4())
        sink.emit_cbe_evaluation(
            evaluation,
            packet_id=packet_id,
            span_id=span_id,
            agent_id="test-agent",
            timestamp=1700000000.0,
        )

        import psycopg
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute(
                """SELECT overall_score, policy_violation_count, signal_count, breakdown
                   FROM cc_cbe_evaluations WHERE packet_id = %s""",
                (packet_id,),
            ).fetchone()
        assert row is not None
        overall_score, policy_violation_count, signal_count, breakdown = row
        assert overall_score == pytest.approx(evaluation["overall_score"])
        assert policy_violation_count == len(evaluation.get("policy_violations") or [])
        assert signal_count == evaluation["signal_count"]
        parsed_breakdown = breakdown if isinstance(breakdown, dict) else json.loads(breakdown)
        assert parsed_breakdown == evaluation["breakdown"]
    finally:
        sink.close()


@requires_postgres
def test_emit_cbe_evaluation_coerces_empty_ids_to_null():
    """Empty packet_id and span_id should be coerced to NULL, not empty strings."""
    from context_compiler.metrics.postgres import PostgresSink
    import uuid

    evaluation = cbe.evaluate_for_storage(
        context="Test context",
        task="Test task",
        response="Test response",
    )

    sink = PostgresSink(POSTGRES_DSN)
    try:
        # A unique agent_id identifies this test's row (insert-only: nothing is deleted).
        agent_id = f"test-agent-empty-ids-{uuid.uuid4().hex[:12]}"

        # Call with empty strings for packet_id and span_id
        sink.emit_cbe_evaluation(
            evaluation,
            packet_id="",
            span_id="",
            agent_id=agent_id,
            timestamp=1700000000.0,
        )

        # Query the row back using the agent_id to find it
        import psycopg
        with psycopg.connect(POSTGRES_DSN) as conn:
            rows = conn.execute(
                """SELECT packet_id, span_id FROM cc_cbe_evaluations
                   WHERE agent_id = %s ORDER BY timestamp DESC LIMIT 1""",
                (agent_id,),
            ).fetchall()

        assert len(rows) > 0, "No rows found with the test agent_id"
        packet_id_val, span_id_val = rows[0]

        # Both should be NULL, not empty strings
        assert packet_id_val is None, f"packet_id should be NULL, got {packet_id_val}"
        assert span_id_val is None, f"span_id should be NULL, got {span_id_val}"
    finally:
        sink.close()


def test_scores_outside_zero_to_one_are_refused_before_any_write():
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink.__new__(PostgresSink)  # no pool: the guard must raise before touching it
    for bad in (100.0, -0.1, 1.01):
        with pytest.raises(ValueError):
            sink.emit_cbe_evaluation({"overall_score": bad}, None, None, "a", 0.0)
    with pytest.raises(ValueError):
        sink.emit_cbe_evaluation({"overall_score": 0.5, "hallucination_score": 3}, None, None, "a", 0.0)
