"""The output split and the calling harness stored on each cc_llm_usage row. A fresh scratch database per test."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

NEW = "thinking_tokens, text_tokens, tool_tokens, output_split_basis, harness"


def _sink(dsn):
    from context_compiler.metrics.postgres import PostgresSink
    return PostgresSink(dsn, pool_size=1)  # applies schema.sql


def _usage(**extra):
    from context_compiler.llm_usage import usage_row
    return {**usage_row("claude-opus-5-5", {"input_tokens": 10, "output_tokens": 100}), **extra}


def test_row_round_trips_split_and_harness():
    with scratch_dsn("cc_split") as dsn:
        sink = _sink(dsn)
        try:
            rid = str(uuid.uuid4())
            sink.emit_llm_usage(_usage(request_id=rid, thinking_tokens=60, text_tokens=30, tool_tokens=10,
                                       output_split_basis="measured", harness="claude-code"))
            with sink._pool.connection() as conn:
                got = conn.execute(f"SELECT {NEW}, output_tokens FROM cc_llm_usage WHERE request_id = %s",
                                   (rid,)).fetchone()
        finally:
            sink._pool.close()
    assert got == (60, 30, 10, "measured", "claude-code", 100)


def test_sink_round_trips_measured_timing_and_leaves_others_null():
    """Task 11: the proxy's streamed block times reach the four columns; a row without them stays NULL."""
    with scratch_dsn("cc_test_blocks") as dsn:
        sink = _sink(dsn)
        try:
            a, b = str(uuid.uuid4()), str(uuid.uuid4())
            sink.emit_llm_usage(_usage(request_id=a, thinking_ms=1000, answer_ms=300, tool_request_ms=100,
                                       output_timing_basis="measured"))
            sink.emit_llm_usage(_usage(request_id=b))
            q = "SELECT thinking_ms, answer_ms, tool_request_ms, output_timing_basis FROM cc_llm_usage WHERE request_id = %s"
            with sink._pool.connection() as conn:
                got = [conn.execute(q, (r,)).fetchone() for r in (a, b)]
        finally:
            sink._pool.close()
    assert got == [(1000, 300, 100, "measured"), (None, None, None, None)]


def test_usage_inserts_when_the_timing_columns_are_absent(monkeypatch):
    """A database whose timing ALTER has not run: the sink detects it at start and still records usage."""
    import psycopg
    from context_compiler.metrics import postgres as pgm
    with scratch_dsn("cc_test_blocks") as dsn:
        _sink(dsn)._pool.close()
        with psycopg.connect(dsn, autocommit=True) as c:
            for col in ("thinking_ms", "answer_ms", "tool_request_ms", "output_timing_basis"):
                c.execute(f"ALTER TABLE cc_llm_usage DROP COLUMN {col}")
        monkeypatch.setattr(pgm.PostgresSink, "_ensure_schema", lambda self: None)  # schema.sql would re-add them
        sink = _sink(dsn)
        try:
            assert sink._usage_timing is False
            rid = str(uuid.uuid4())
            sink.emit_llm_usage(_usage(request_id=rid, thinking_ms=1000, answer_ms=300, tool_request_ms=100,
                                       output_timing_basis="measured"))
            with sink._pool.connection() as conn:
                got = conn.execute("SELECT output_tokens FROM cc_llm_usage WHERE request_id = %s", (rid,)).fetchone()
        finally:
            sink._pool.close()
    assert got == (100,)


def test_row_without_the_new_keys_inserts_with_defaults():
    with scratch_dsn("cc_split") as dsn:
        sink = _sink(dsn)
        try:
            rid = str(uuid.uuid4())
            row = _usage(request_id=rid)
            for k in ("thinking_tokens", "text_tokens", "tool_tokens", "output_split_basis", "harness"):
                row.pop(k, None)
            sink.emit_llm_usage(row)
            with sink._pool.connection() as conn:
                got = conn.execute(f"SELECT {NEW} FROM cc_llm_usage WHERE request_id = %s", (rid,)).fetchone()
        finally:
            sink._pool.close()
    assert got == (0, 0, 0, "", "")


def test_schema_applies_twice():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_split") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(SCHEMA_SQL)
            cols = {r[0]: r[1:] for r in c.execute(
                "SELECT column_name, data_type, column_default, is_nullable, character_maximum_length "
                "FROM information_schema.columns WHERE table_name = 'cc_llm_usage'")}
    for name in ("thinking_tokens", "text_tokens", "tool_tokens"):
        assert cols[name][0] == "integer" and cols[name][2] == "NO" and cols[name][1] == "0"
    assert cols["output_split_basis"][3] == 12 and cols["harness"][3] == 16
    assert cols["harness"][2] == "NO"


# ── Task 9: thinking time per call and per model, measured or estimated ──

def _timing_seed(dsn, plan):
    """plan: {client: [call, ...]}; a call is a dict of model, out, thinking/text/tool tokens, split basis and optional
    measured (thinking_ms, answer_ms, tool_request_ms). One run and one span per client. Returns {client: span_id}."""
    import psycopg
    from datetime import datetime, timedelta, timezone
    from context_compiler.dashboard.server import _DashboardDB
    _sink(dsn).close()
    _DashboardDB(dsn)._pool.close()
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    spans = {}
    with psycopg.connect(dsn) as conn:
        for client, calls in plan.items():
            rid, span = str(uuid.uuid4()), str(uuid.uuid4())
            spans[client] = span
            conn.execute("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES (%s, 't', %s, %s, %s)",
                         (rid, client, t0, t0 + timedelta(minutes=30)))
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata)
                            VALUES (%s, 'h-test', %s, %s, %s, 'run', 'main', '{}'::jsonb)""",
                         (span, t0, t0 + timedelta(minutes=30), rid))
            for k, c in enumerate(calls):
                m = c.get("measured")
                conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id,
                                run_id, span_id, turn_seq, latency_ms, thinking_tokens, text_tokens, tool_tokens,
                                output_split_basis, thinking_ms, answer_ms, tool_request_ms, output_timing_basis)
                                VALUES (%s, %s, 10, %s, %s, %s, %s, %s, 30000, %s, %s, %s, %s, %s, %s, %s, %s)""",
                             (t0 + timedelta(seconds=k), c["model"], c["out"], str(uuid.uuid4()), rid, span, k + 1,
                              c.get("thinking", 0), c.get("text", 0), c.get("tool", 0), c.get("basis", "reported"),
                              *(m if m else (None, None, None)), "measured" if m else None))
        conn.commit()
    return spans


def _db(dsn):
    from context_compiler.dashboard.server import _DashboardDB
    return _DashboardDB(dsn)


def test_calls_carry_output_timing():
    plan = {"claude_code": [
        {"model": "claude-sonnet-4-5", "out": 300, "thinking": 200, "text": 100, "measured": (1200, 800, 0)},
        {"model": "claude-sonnet-4-5", "out": 300, "thinking": 200, "text": 100},  # no timing: estimated at 50 tok/s
        {"model": "claude-sonnet-4-5", "out": 300, "basis": "none"},  # no split: none
    ]}
    with scratch_dsn("cc_test_thinking") as dsn:
        spans = _timing_seed(dsn, plan)
        db = _db(dsn)
        try:
            calls = db.query_llm_calls(spans["claude_code"])["calls"]
            models = db.query_llm_usage(24)["models"]
        finally:
            db._pool.close()
    t = [c["output_timing"] for c in calls]
    assert t[0] == {"thinking_ms": 1200, "answer_ms": 800, "tool_request_ms": 0, "basis": "measured", "speed_basis": "default", "speed_samples": 0}
    assert t[1] == {"thinking_ms": 4000, "answer_ms": 2000, "tool_request_ms": 0, "basis": "estimated", "speed_basis": "default", "speed_samples": 0}
    assert t[2] == {"thinking_ms": None, "answer_ms": None, "tool_request_ms": None, "basis": "none", "speed_basis": "default", "speed_samples": 0}
    (m,) = models
    assert m["thinking_ms_total"] == 5200 and m["thinking_basis"] == "mixed"
    assert m["speed_basis"] == "default" and m["speed_samples"] == 0  # 1 timed sample < 20


def test_haiku_without_samples_uses_haiku_default():
    plan = {"claude_code": [{"model": "claude-haiku-4-5", "out": 100, "thinking": 100}]}
    with scratch_dsn("cc_test_thinking") as dsn:
        spans = _timing_seed(dsn, plan)
        db = _db(dsn)
        try:
            calls = db.query_llm_calls(spans["claude_code"])["calls"]
            models = db.query_llm_usage(24)["models"]
        finally:
            db._pool.close()
    assert calls[0]["output_timing"]["thinking_ms"] == 1000  # 100 tok at haiku's 100 tok/s, not 'other' 40 (2500)
    assert models[0]["thinking_ms_total"] == 1000 and models[0]["thinking_basis"] == "estimated"


def test_thinking_time_filtered_by_client():
    def timed(speed):  # 25 measured calls of 1000 output tokens at `speed` tok/s
        return [{"model": "claude-sonnet-4-5", "out": 1000, "text": 1000, "measured": (0, int(1e6 / speed), 0)}] * 25
    probe = {"model": "claude-sonnet-4-5", "out": 1000, "thinking": 1000}
    plan = {"fast": timed(100) + [probe], "slow": timed(20) + [probe], "few": timed(10)[:5] + [probe]}
    with scratch_dsn("cc_test_thinking") as dsn:
        spans = _timing_seed(dsn, plan)
        db = _db(dsn)
        try:
            est = {c: db.query_llm_calls(spans[c], clients=[c])["calls"][-1]["output_timing"] for c in plan}
            unfiltered = db.query_llm_calls(spans["fast"])["calls"][-1]["output_timing"]
            per_model = {c: db.query_llm_usage(24, clients=[c])["models"][0] for c in plan}
        finally:
            db._pool.close()
    assert est["fast"] == {"thinking_ms": 10000, "answer_ms": 0, "tool_request_ms": 0, "basis": "estimated",
                           "speed_basis": "measured_median", "speed_samples": 25}
    assert (est["few"]["speed_basis"], est["few"]["speed_samples"]) == ("default", 0)
    assert (unfiltered["speed_basis"], unfiltered["speed_samples"]) == ("measured_median", 55)
    assert est["slow"]["thinking_ms"] == 50000
    assert est["few"]["thinking_ms"] == 20000  # 5 samples < 20: sonnet's default 50 tok/s
    # all clients: 55 samples (5 at 10, 25 at 20, 25 at 100 tok/s), median 20; the fast client alone gets 100
    assert unfiltered["thinking_ms"] == 50000 != est["fast"]["thinking_ms"]
    assert per_model["fast"]["thinking_ms_total"] == 10000 and per_model["fast"]["thinking_basis"] == "mixed"  # 25 measured (0 ms) + 1 estimated
    assert per_model["slow"]["thinking_ms_total"] == 50000
    assert {c: (m["speed_basis"], m["speed_samples"]) for c, m in per_model.items()} == {
        "fast": ("measured_median", 25), "slow": ("measured_median", 25), "few": ("default", 0)}


def test_old_core_leaves_calls_and_models_without_timing(monkeypatch):
    from context_compiler import _core
    plan = {"claude_code": [{"model": "claude-sonnet-4-5", "out": 300, "thinking": 200, "text": 100}]}
    with scratch_dsn("cc_test_thinking") as dsn:
        spans = _timing_seed(dsn, plan)
        db = _db(dsn)
        try:
            for name in ("output_timing", "median_speed"):
                monkeypatch.delattr(_core, name, raising=False)
            calls = db.query_llm_calls(spans["claude_code"])["calls"]
            models = db.query_llm_usage(24)["models"]
        finally:
            db._pool.close()
    assert len(calls) == 1 and "output_timing" not in calls[0]
    assert not {"thinking_ms_total", "thinking_basis", "speed_basis", "speed_samples"} & set(models[0])


def test_older_writer_row_with_null_basis_is_unmeasured():
    """An older writer filled the time columns but left output_timing_basis NULL: not 'measured', not a speed sample."""
    import psycopg
    timed = [{"model": "claude-sonnet-4-5", "out": 1000, "thinking": 1000, "measured": (0, 1000, 0)}] * 25
    with scratch_dsn("cc_test_thinking") as dsn:
        spans = _timing_seed(dsn, {"old": timed})
        with psycopg.connect(dsn) as conn:
            conn.execute("UPDATE cc_llm_usage SET output_timing_basis = NULL")
            conn.commit()
        db = _db(dsn)
        try:
            calls = db.query_llm_calls(spans["old"])["calls"]
            (m,) = db.query_llm_usage(24)["models"]
        finally:
            db._pool.close()
    assert {c["output_timing"]["basis"] for c in calls} == {"estimated"}
    assert calls[0]["output_timing"]["thinking_ms"] == 20000  # sonnet default 50 tok/s, not the 1000 tok/s rows
    assert (calls[0]["output_timing"]["speed_basis"], calls[0]["output_timing"]["speed_samples"]) == ("default", 0)
    assert m["thinking_basis"] == "estimated" and m["speed_basis"] == "default"


def test_relay_rows_stay_out_of_the_speed_sample():
    import psycopg
    timed = [{"model": "claude-sonnet-4-5", "out": 1000, "text": 1000, "measured": (0, 10000, 0)}] * 25
    with scratch_dsn("cc_test_thinking") as dsn:
        spans = _timing_seed(dsn, {"c": timed + [{"model": "claude-sonnet-4-5", "out": 1000, "thinking": 1000}]})
        db = _db(dsn)
        with psycopg.connect(dsn) as conn:
            ids = [r[0] for r in conn.execute("SELECT request_id FROM cc_llm_usage WHERE output_timing_basis = "
                                              "'measured' ORDER BY id LIMIT 10").fetchall()]
            for rid in ids:
                conn.execute("INSERT INTO cc_request_gateways (request_id, gateway_id, direction, relay_of) "
                             "VALUES (%s, 'gw', 'inbound', 'outer')", (str(rid),))
            conn.commit()
        try:
            t = db.query_llm_calls(spans["c"])["calls"][-1]["output_timing"]
        finally:
            db._pool.close()
    assert (t["speed_basis"], t["speed_samples"]) == ("default", 0)  # 15 non-relay samples < 20


class _LookupPool:
    """Wraps a pool: the information_schema lookup on cc_llm_usage raises (`fail`) or finds nothing; else delegates."""

    def __init__(self, pool, fail):
        self.pool, self.fail = pool, fail

    def connection(self):
        import contextlib
        outer = self

        @contextlib.contextmanager
        def cm():
            with outer.pool.connection() as conn:
                class C:
                    def execute(self, sql, *a, **k):
                        if "information_schema" in sql and "cc_llm_usage" in sql:
                            if outer.fail:
                                raise RuntimeError("lookup failed")
                            return type("R", (), {"fetchall": lambda s: []})()
                        return conn.execute(sql, *a, **k)

                    def __getattr__(self, n):
                        return getattr(conn, n)
                yield C()
        return cm()


@pytest.mark.parametrize("fail", [True, False])
def test_timing_detection_fails_closed(fail):
    """M1: a failed or empty information_schema lookup means 'timing columns absent'; usage still inserts."""
    with scratch_dsn("cc_test_blocks") as dsn:
        sink = _sink(dsn)
        real = sink._pool
        try:
            sink._pool = _LookupPool(real, fail)
            sink._usage_timing = True
            sink._detect_usage_timing()
            assert sink._usage_timing is False
            sink._pool = real
            rid = str(uuid.uuid4())
            sink.emit_llm_usage(_usage(request_id=rid, thinking_ms=1000, answer_ms=300, tool_request_ms=100,
                                       output_timing_basis="measured"))
            with real.connection() as conn:
                got = conn.execute("SELECT output_tokens, thinking_ms FROM cc_llm_usage WHERE request_id = %s",
                                   (rid,)).fetchone()
        finally:
            real.close()
    assert got == (100, None)
