"""1-hour cache writes stored in cc_llm_usage and priced by the dashboard queries.

Requires a live PostgreSQL; skipped when CC_TEST_POSTGRES_DSN is not set.
"""
import os
import uuid

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")

MODEL = "claude-opus-5-5"
# 1M cache writes, 400k to the 1-hour cache: 600k x $5/M + 400k x $8/M = $6.20
SPLIT = {"cache_creation_input_tokens": 1_000_000,
         "cache_creation": {"ephemeral_5m_input_tokens": 600_000, "ephemeral_1h_input_tokens": 400_000}}


@pytest.fixture
def span():
    from context_compiler.llm_usage import usage_row
    from context_compiler.metrics.postgres import PostgresSink

    sid = str(uuid.uuid4())
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)  # applies schema.sql, adding the column
    try:
        sink.emit_llm_usage({**usage_row(MODEL, SPLIT), "span_id": sid, "agent_id": "test-1h"})
        # An old-style row: no split recorded, priced as 5-minute writes ($5).
        sink.emit_llm_usage({**usage_row(MODEL, {"cache_creation_input_tokens": 1_000_000}),
                             "span_id": sid, "agent_id": "test-1h"})
        yield sid
    finally:
        with sink._pool.connection() as conn:
            conn.execute("DELETE FROM cc_llm_usage WHERE span_id = %s", (sid,))
            conn.commit()
        sink._pool.close()


@requires_postgres
def test_emit_stores_one_hour_split(span):
    import psycopg
    with psycopg.connect(POSTGRES_DSN) as conn:
        rows = conn.execute("SELECT cache_write_tokens, cache_write_1h_tokens FROM cc_llm_usage "
                            "WHERE span_id = %s ORDER BY id", (span,)).fetchall()
    assert rows == [(1_000_000, 400_000), (1_000_000, 0)]


@requires_postgres
def test_query_llm_calls_prices_one_hour_writes(span):
    from context_compiler.dashboard.server import _DashboardDB
    d = _DashboardDB(POSTGRES_DSN).query_llm_calls(span)
    assert [c["cache_write_1h_tokens"] for c in d["calls"]] == [400_000, 0]
    assert d["calls"][0]["cost"] == pytest.approx(6.20)
    assert d["calls"][1]["cost"] == pytest.approx(5.00)
    assert d["pricing"][MODEL]["cache_write"] == pytest.approx(5.00)
    assert d["pricing"][MODEL]["cache_write_1h"] == pytest.approx(8.00)


@requires_postgres
def test_query_llm_usage_sums_one_hour_writes(span):
    from context_compiler.dashboard.server import _DashboardDB
    d = _DashboardDB(POSTGRES_DSN).query_llm_usage(span_id=span)
    assert d["totals"]["cache_write_1h_tokens"] == 400_000
    assert d["totals"]["cost"] == pytest.approx(11.20)
    assert sum(h["cost"] for h in d["hourly"]) == pytest.approx(11.20)


@requires_postgres
def test_completion_columns_nullable_additive():
    """Proxy hardening D5/D10: completion, termination and usage_basis are nullable and additive. An INSERT that names
    none of them still works (NULL), and applying schema.sql twice changes nothing."""
    from pathlib import Path

    import psycopg

    ddl = (Path(__file__).resolve().parents[1] / "context_compiler" / "metrics" / "schema.sql").read_text(encoding="utf-8")
    cols_q = ("SELECT column_name, data_type, character_maximum_length, is_nullable, column_default "
              "FROM information_schema.columns WHERE table_name = 'cc_llm_usage' ORDER BY column_name")
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(ddl)
        first = conn.execute(cols_q).fetchall()
        conn.execute(ddl)
        assert conn.execute(cols_q).fetchall() == first
        new = {r[0]: r for r in first if r[0] in ("completion", "termination", "usage_basis")}
        assert {k: (v[1], v[2], v[3], v[4]) for k, v in new.items()} == {
            "completion": ("character varying", 16, "YES", None),
            "termination": ("character varying", 32, "YES", None),
            "usage_basis": ("character varying", 16, "YES", None)}
        rid = conn.execute("INSERT INTO cc_llm_usage (agent_id, model) VALUES ('test-completion', 'm') "
                           "RETURNING id").fetchone()[0]
        try:
            assert conn.execute("SELECT completion, termination, usage_basis FROM cc_llm_usage WHERE id = %s",
                                (rid,)).fetchone() == (None, None, None)
        finally:
            conn.execute("DELETE FROM cc_llm_usage WHERE id = %s", (rid,))


@pytest.fixture
def four_models():
    from context_compiler.llm_usage import usage_row
    from context_compiler.metrics.postgres import PostgresSink

    sid = str(uuid.uuid4())
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    plain = {"input_tokens": 1000, "output_tokens": 100}
    try:
        def emit(model, usage, latency):
            sink.emit_llm_usage({**usage_row(model, usage), "span_id": sid, "agent_id": "test-ms",
                                 "latency_ms": latency})
        for ms in (100, 200, 300):
            emit("claude-sonnet-5-5", {**plain, "cache_read_input_tokens": 5000}, ms)
        for ms in (1000, 3000):
            emit("claude-opus-5-5", {**plain, "cache_read_input_tokens": 3000}, ms)
        emit("gpt-6.1-sol", plain, None)
        emit("claude-sonnet-5", {**plain, "cache_creation_input_tokens": 400}, None)
        yield sid
    finally:
        with sink._pool.connection() as conn:
            conn.execute("DELETE FROM cc_llm_usage WHERE span_id = %s", (sid,))
            conn.commit()
        sink._pool.close()


@requires_postgres
def test_models_carry_derived_stats(four_models):
    from context_compiler.dashboard.server import _DashboardDB
    d = _DashboardDB(POSTGRES_DSN).query_llm_usage(span_id=four_models)
    by = {m["model"]: m for m in d["models"]}
    priced = [m for m in d["models"] if not m["unpriced"]]
    total = sum(m["cost"] for m in priced)
    assert sum(m["share"] for m in priced) == pytest.approx(1.0)
    s55, opus, gpt, s5 = (by[k] for k in ("claude-sonnet-5-5", "claude-opus-5-5", "gpt-6.1-sol", "claude-sonnet-5"))
    assert s55["share"] == pytest.approx(s55["cost"] / total)
    assert not s55["concentrated"] and s55["savings_note"] is None
    assert s55["cache_hit_rate"] == pytest.approx(5000 / 6000)
    assert s55["avg_cost_per_call"] == pytest.approx(s55["cost"] / 3)
    assert (s55["p50_ms"], s55["timed_requests"]) == (pytest.approx(200), 3)
    assert s55["p95_ms"] == pytest.approx(290)
    assert (opus["p50_ms"], opus["timed_requests"]) == (pytest.approx(2000), 2)
    assert gpt["unpriced"] is True and gpt["share"] is None and gpt["avg_cost_per_call"] is None
    assert gpt["priced"] is False  # the existing key is unchanged
    assert gpt["p50_ms"] is None and gpt["p95_ms"] is None and gpt["timed_requests"] == 0
    assert s5["savings_note"].startswith("cache written but never read")
    assert s5["p50_ms"] is None


OLD_KEYS = {"model", "requests", "billed_requests", "input_tokens", "cache_read_tokens", "cache_write_tokens",
            "cache_write_1h_tokens", "output_tokens", "request_bytes_original", "request_bytes_sent", "cost",
            "cost_without_cache", "cache_savings", "cache_misses", "miss_cost_usd", "unpriced_requests",
            "approx_requests", "priced", "cost_approximate"}
#: Thinking-time fields (Rust output_timing, a separate core function): independent of model_stats failing open.
TIMING_KEYS = {"speed_basis", "speed_samples", "thinking_ms_total", "thinking_basis"}
NEW_KEYS = {"share", "concentrated", "unpriced", "cache_hit_rate", "avg_cost_per_call", "savings_note",
            "p50_ms", "p95_ms", "timed_requests"}


@requires_postgres
def test_old_core_without_model_stats_keeps_old_keys(four_models, monkeypatch):
    from context_compiler import _core
    from context_compiler.dashboard.server import _DashboardDB
    monkeypatch.delattr(_core, "model_stats", raising=False)
    d = _DashboardDB(POSTGRES_DSN).query_llm_usage(span_id=four_models)
    assert len(d["models"]) == 4
    for m in d["models"]:
        assert set(m) - TIMING_KEYS == OLD_KEYS and not (set(m) & NEW_KEYS)


@requires_postgres
def test_failing_model_stats_keeps_old_keys(four_models, monkeypatch):
    from context_compiler import _core
    from context_compiler.dashboard.server import _DashboardDB

    def boom(_rows):
        raise RuntimeError("core exploded")
    monkeypatch.setattr(_core, "model_stats", boom, raising=False)
    d = _DashboardDB(POSTGRES_DSN).query_llm_usage(span_id=four_models)
    assert len(d["models"]) == 4
    for m in d["models"]:
        assert set(m) - TIMING_KEYS == OLD_KEYS and not (set(m) & NEW_KEYS)


@requires_postgres
def test_short_model_stats_result_updates_nothing(four_models, monkeypatch):
    from context_compiler import _core
    from context_compiler.dashboard.server import _DashboardDB
    monkeypatch.setattr(_core, "model_stats", lambda _rows: "[]", raising=False)
    d = _DashboardDB(POSTGRES_DSN).query_llm_usage(span_id=four_models)
    assert all(not (set(m) & NEW_KEYS) for m in d["models"])


@pytest.fixture
def mixed_latency():
    from context_compiler.llm_usage import usage_row
    from context_compiler.metrics.postgres import PostgresSink

    sid = str(uuid.uuid4())
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    try:
        for ms in (100, None, 300, None):
            sink.emit_llm_usage({**usage_row("claude-sonnet-5-5", {"input_tokens": 1000, "output_tokens": 100}),
                                 "span_id": sid, "agent_id": "test-mixed", "latency_ms": ms})
        yield sid
    finally:
        with sink._pool.connection() as conn:
            conn.execute("DELETE FROM cc_llm_usage WHERE span_id = %s", (sid,))
            conn.commit()
        sink._pool.close()


@requires_postgres
def test_model_with_timed_and_null_latency_rows(mixed_latency):
    from context_compiler.dashboard.server import _DashboardDB
    (m,) = _DashboardDB(POSTGRES_DSN).query_llm_usage(span_id=mixed_latency)["models"]
    assert m["requests"] == 4 and m["timed_requests"] == 2
    assert m["p50_ms"] == pytest.approx(200)  # NULL rows do not drag the percentile toward zero
    assert m["avg_cost_per_call"] == pytest.approx(m["cost"] / 4)


TIMING_COLUMNS = {"thinking_ms": ("integer", None), "answer_ms": ("integer", None),
                  "tool_request_ms": ("integer", None), "output_timing_basis": ("character varying", 16)}


@requires_postgres
def test_timing_columns_nullable_additive():
    """Four nullable timing columns; an insert and a SELECT * reader written before them keep working."""
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import SCHEMA_SQL, PostgresSink

    sid = str(uuid.uuid4())
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)  # applies schema.sql
    try:
        with psycopg.connect(POSTGRES_DSN) as conn:
            def shape():
                return conn.execute("SELECT column_name, ordinal_position, data_type, is_nullable, column_default "
                                    "FROM information_schema.columns WHERE table_name = 'cc_llm_usage' "
                                    "AND table_schema = current_schema() ORDER BY ordinal_position").fetchall()
            cols = {r[0]: r for r in shape()}
            for name, (dtype, _) in TIMING_COLUMNS.items():
                assert name in cols, name
                assert cols[name][2] == dtype and cols[name][3] == "YES" and cols[name][4] is None
            assert conn.execute("SELECT character_maximum_length FROM information_schema.columns WHERE "
                                "table_name = 'cc_llm_usage' AND column_name = 'output_timing_basis'"
                                ).fetchone()[0] == 16
            # Additive: applying the schema again changes no column.
            before = shape()
            conn.execute(SCHEMA_SQL)
            conn.commit()
            assert shape() == before
            # An INSERT written before the columns existed (the sink's and the runtime API's shape) still works.
            from context_compiler.llm_usage import usage_row
            sink.emit_llm_usage({**usage_row(MODEL, {"input_tokens": 5, "output_tokens": 7}), "span_id": sid,
                                 "agent_id": "test-timing"})
            conn.execute("INSERT INTO cc_llm_usage (agent_id, span_id, model, input_tokens, output_tokens) "
                         "VALUES ('test-timing', %s, %s, 1, 2)", (sid, MODEL))
            conn.commit()
            rows = conn.execute("SELECT thinking_ms, answer_ms, tool_request_ms, output_timing_basis "
                                "FROM cc_llm_usage WHERE span_id = %s", (sid,)).fetchall()
            assert rows == [(None, None, None, None)] * 2
            # A SELECT * reader (the advisor's usage query) still returns its rows.
            from context_compiler.dashboard import server
            got = conn.execute(server.ADVISOR_USAGE_SQL, {"ids": [], "limit": 5}).fetchall()
            assert got == []
            # The dashboard's best-effort column check adds the same four columns when they are missing.
            for name in TIMING_COLUMNS:
                conn.execute(f"ALTER TABLE cc_llm_usage DROP COLUMN {name}")
            conn.commit()
        db = _DashboardDB.__new__(_DashboardDB)
        db._pool = sink._pool
        db._ensure_llm_usage_columns()
        with psycopg.connect(POSTGRES_DSN) as conn:
            assert set(TIMING_COLUMNS) <= {r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'cc_llm_usage'")}
    finally:
        with sink._pool.connection() as conn:
            conn.execute("DELETE FROM cc_llm_usage WHERE span_id = %s", (sid,))
            conn.commit()
        sink._pool.close()
