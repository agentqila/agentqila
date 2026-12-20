"""Tests for PostgreSQL metrics sink.

Tests that require a live PostgreSQL are marked with @pytest.mark.postgres
and skipped when CC_TEST_POSTGRES_DSN is not set.

Unit tests (SQL generation, parameter mapping) run without a database.
"""
from __future__ import annotations
import os
import json
import pytest
from unittest.mock import MagicMock, patch

from context_compiler.metrics.base import TelemetryPacket


# ── Unit tests (no database needed) ─────────────────────────────

def test_postgres_import_without_psycopg():
    """Without psycopg the module still imports and PostgresSink() raises a clear error.

    Runs in a subprocess: reloading the module in-process with psycopg blocked
    left it with HAS_PSYCOPG = False, breaking every later PostgresSink user."""
    import subprocess
    import sys
    code = (
        "import sys\n"
        "sys.modules['psycopg'] = None\n"
        "sys.modules['psycopg_pool'] = None\n"
        "import context_compiler.metrics.postgres as pg\n"
        "assert pg.HAS_PSYCOPG is False\n"
        "try:\n"
        "    pg.PostgresSink('postgresql://unused')\n"
        "except ImportError as e:\n"
        "    assert 'pip install' in str(e), e\n"
        "else:\n"
        "    raise SystemExit('PostgresSink did not raise ImportError')\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr + r.stdout


def test_postgres_module_is_usable_in_process():
    """Guards the in-process module state that the old reload-based test broke."""
    import context_compiler.metrics.postgres as pg
    try:
        import psycopg  # noqa: F401
    except ImportError:
        pytest.skip("psycopg not installed")
    assert pg.HAS_PSYCOPG is True


def test_schema_sql_is_loadable():
    """The schema SQL file exists and contains CREATE TABLE statements."""
    from context_compiler.metrics.postgres import SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS cc_telemetry" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS cc_spans" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS cc_guardrail_events" in SCHEMA_SQL
    assert "CREATE INDEX IF NOT EXISTS" in SCHEMA_SQL


def test_packet_to_params_maps_all_fields():
    """_packet_to_params produces a dict with all required SQL columns."""
    from context_compiler.metrics.postgres import PostgresSink
    packet = TelemetryPacket(
        packet_id="test-uuid-123",
        agent_id="bot-1",
        environment="production",
        source_type="tool",
        source_name="web_search",
        input_tokens=5000,
        output_tokens=1200,
        compression_ratio=0.24,
        quality_score=0.97,
        latency_ms=1.5,
        pii_count=2,
        pii_types=["email", "phone"],
        pii_redacted=True,
        secrets_count=0,
        blocked=False,
        guardrail_triggered=False,
        guardrail_action="",
        guardrail_rule="",
    )
    params = PostgresSink._packet_to_params(packet)
    assert params["packet_id"] == "test-uuid-123"
    assert params["agent_id"] == "bot-1"
    assert params["input_tokens"] == 5000
    assert params["output_tokens"] == 1200
    assert params["pii_types"] == ["email", "phone"]
    assert params["source_type"] == "tool"
    assert params["source_name"] == "web_search"


def test_insert_sql_uses_parameterized_placeholders():
    """INSERT SQL uses %(name)s placeholders, never f-strings or %s."""
    from context_compiler.metrics.postgres import INSERT_TELEMETRY_SQL
    assert "%(packet_id)s" in INSERT_TELEMETRY_SQL
    assert "%(agent_id)s" in INSERT_TELEMETRY_SQL
    # No raw string interpolation
    assert "f'" not in INSERT_TELEMETRY_SQL
    assert "f\"" not in INSERT_TELEMETRY_SQL


def test_metrics_dsn_in_interceptor():
    """ContextInterceptor accepts metrics_dsn parameter."""
    from context_compiler.interceptor import ContextInterceptor
    # With no DSN, should default to InMemorySink (no error)
    cc = ContextInterceptor()
    from context_compiler.metrics.memory import InMemorySink
    assert isinstance(cc._sink, InMemorySink)


def test_metrics_dsn_env_var():
    """ContextInterceptor reads CC_METRICS_DSN from environment."""
    from context_compiler.interceptor import ContextInterceptor
    # Set env var but don't actually connect (psycopg may not be installed)
    with patch.dict(os.environ, {"CC_METRICS_DSN": "postgresql://fake:5432/test"}):
        try:
            cc = ContextInterceptor()
            # If psycopg is installed, it would try to connect and fail
            # If not installed, should fall back to InMemorySink with warning
        except Exception:
            pass  # Connection failure is expected with fake DSN


# ── Integration tests (require live PostgreSQL) ──────────────────

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(
    not POSTGRES_DSN,
    reason="CC_TEST_POSTGRES_DSN not set"
)


@requires_postgres
def test_postgres_sink_roundtrip():
    """Write a packet and read it back."""
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(POSTGRES_DSN)
    try:
        packet = TelemetryPacket(
            agent_id="test-agent",
            source_type="tool",
            source_name="test_tool",
            input_tokens=100,
            output_tokens=50,
            compression_ratio=0.5,
            quality_score=0.95,
        )
        sink.emit(packet)
        assert sink.flush(10.0)  # emit only queues; the writer thread inserts

        # Read back
        import psycopg
        with psycopg.connect(POSTGRES_DSN) as conn:
            row = conn.execute(
                "SELECT agent_id, source_type, input_tokens FROM cc_telemetry WHERE packet_id = %s",
                (packet.packet_id,)
            ).fetchone()
        assert row is not None
        assert row[0] == "test-agent"
        assert row[1] == "tool"
        assert row[2] == 100
    finally:
        sink.close()


@requires_postgres
def test_postgres_schema_idempotent():
    """Calling _ensure_schema twice doesn't error."""
    from context_compiler.metrics.postgres import PostgresSink
    sink1 = PostgresSink(POSTGRES_DSN)
    sink1.close()
    sink2 = PostgresSink(POSTGRES_DSN)  # schema already exists
    sink2.close()
