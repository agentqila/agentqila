"""Backfill maps pre-run data to runs, best effort and idempotently (live Postgres, insert/update only)."""
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler.runs import fallback_run_id

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


def _seed(conn):
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    conv = "bf" + uuid.uuid4().hex[:14]
    t0 = datetime.now(timezone.utc) - timedelta(hours=2)
    conv_span, r1, r2, tool = (str(uuid.uuid4()) for _ in range(4))
    for sid, kind, parent, dt in ((conv_span, "conversation", None, 0), (r1, "run", conv_span, 1),
                                  (r2, "run", conv_span, 60), (tool, "tool", r2, 61)):
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, kind, conversation_id,
                        parent_span_id, name) VALUES (%s, 'bf-test', %s, %s, %s, %s, %s, %s)""",
                     (sid, t0 + timedelta(seconds=dt), t0 + timedelta(seconds=dt + 5), kind, conv, parent, kind))
    p1, p2 = str(uuid.uuid4()), str(uuid.uuid4())
    for pid, span, name in ((p1, r1, "user_message"), (p2, tool, "Bash")):
        conn.execute("""INSERT INTO cc_telemetry (packet_id, agent_id, span_id, input_tokens, output_tokens,
                        compression_ratio, quality_score, latency_ms, source_type, source_name)
                        VALUES (%s, 'bf-test', %s, 10, 5, 0.5, 1.0, 1.0, 'llm_call', %s)""", (pid, span, name))
    conn.execute("""INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens,
                    compressed_tokens, source_type) VALUES (%s, %s, 'x', 5, 1, 'llm_call')""",
                 (p1, "<system-reminder>ctx</system-reminder>Fix   the flaky test"))
    for span, cr, cw, dt in ((r1, 0, 4000, 2), (r2, 100, 5000, 62)):
        conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, span_id, model, input_tokens,
                        cache_read_tokens, cache_write_tokens, output_tokens)
                        VALUES (%s, 'bf-test', %s, 'claude-opus-5-5', 10, %s, %s, 50)""",
                     (t0 + timedelta(seconds=dt), span, cr, cw))
    req = str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_trace_steps (request_id, conversation_id, span_id, seq, component, action, detail)
                    VALUES (%s, %s, %s, 1, 'provider_policy', 'applied', %s)""",
                 (req, conv, r1, json.dumps({"client": "claude_code", "provider": "anthropic"})))
    conn.execute("""INSERT INTO cc_trace_steps (request_id, conversation_id, span_id, seq, component, action)
                    VALUES (%s, %s, NULL, 2, 'forward', 'warned')""", (req, conv))
    conn.commit()
    return conv, (r1, r2, tool), (p1, p2), req


def test_backfill_maps_rows_to_runs_and_is_idempotent():
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
        rid = fallback_run_id(conv)
        dry = backfill(conn, conversation_ids=[conv], apply=False)
        assert dry["runs"] == 1 and dry["cc_telemetry"] == 2
        stats = backfill(conn, conversation_ids=[conv])
        assert stats["runs"] == 1 and stats["cc_runs"] == 1
        tel = dict(conn.execute("SELECT packet_id::text, turn_seq FROM cc_telemetry WHERE packet_id IN (%s, %s)",
                                (p1, p2)).fetchall())
        assert tel == {p1: 1, p2: 2}
        assert {r[0] for r in conn.execute("SELECT run_id::text FROM cc_telemetry WHERE packet_id IN (%s, %s)",
                                           (p1, p2))} == {rid}
        assert conn.execute("SELECT COUNT(*) FROM cc_trace_steps WHERE request_id = %s AND run_id = %s",
                            (req, rid)).fetchone()[0] == 2
        row = conn.execute("""SELECT turns, requests, cache_misses, warned, client, provider, title, model
                              FROM cc_runs WHERE run_id = %s""", (rid,)).fetchone()
        assert row == (2, 2, 1, 1, "claude_code", "anthropic", "Fix the flaky test", "claude-opus-5-5")
        again = backfill(conn, conversation_ids=[conv])
        assert again["cc_runs"] == 0 and all(v == 0 for k, v in again.items() if k.startswith("cc_"))
        assert conn.execute("SELECT turns, requests FROM cc_runs WHERE run_id = %s", (rid,)).fetchone() == (2, 2)


def test_dry_run_writes_nothing_and_reports_unattributed():
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
        dry = backfill(conn, conversation_ids=[conv], apply=False)
        assert dry["runs_created"] == 1 and dry["runs_already_present"] == 0 and dry["cc_trace_steps"] == 2
        assert conn.execute("SELECT COUNT(*) FROM cc_runs WHERE run_id = %s", (fallback_run_id(conv),)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM cc_spans WHERE conversation_id = %s AND run_id IS NOT NULL",
                            (conv,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM cc_telemetry WHERE packet_id IN (%s, %s) AND run_id IS NOT NULL",
                            (p1, p2)).fetchone()[0] == 0


def test_live_run_row_is_not_merged_and_existing_run_ids_not_overwritten():
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
        rid = fallback_run_id(conv)
        other = str(uuid.uuid4())
        conn.execute("INSERT INTO cc_runs (run_id, requests, turns, cost_usd) VALUES (%s, 7, 3, 1.5)", (rid,))
        conn.execute("UPDATE cc_telemetry SET run_id = %s, turn_seq = 9 WHERE packet_id = %s", (other, p1))
        conn.commit()
        stats = backfill(conn, conversation_ids=[conv])
        assert stats["runs_created"] == 0 and stats["runs_already_present"] == 1 and stats["cc_runs"] == 0
        assert conn.execute("SELECT requests, turns, cost_usd FROM cc_runs WHERE run_id = %s", (rid,)).fetchone() \
            == (7, 3, 1.5)
        rows = dict((r[0], (str(r[1]), r[2])) for r in conn.execute(
            "SELECT packet_id::text, run_id, turn_seq FROM cc_telemetry WHERE packet_id IN (%s, %s)", (p1, p2)))
        assert rows[p1] == (other, 9) and rows[p2][0] == rid


def test_multi_batch_loop_and_unattributed_counts():
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
        # a row on an unknown span can never be placed
        conn.execute("""INSERT INTO cc_telemetry (packet_id, agent_id, span_id, input_tokens, output_tokens,
                        compression_ratio, quality_score, latency_ms, source_type, source_name)
                        VALUES (%s, 'bf-test', %s, 1, 1, 0.5, 1.0, 1.0, 'llm_call', 'x')""",
                     (str(uuid.uuid4()), str(uuid.uuid4())))
        conn.commit()
        dry = backfill(conn, conversation_ids=[conv], apply=False)
        before = dry["unattributed_cc_telemetry"]
        stats = backfill(conn, conversation_ids=[conv], batch=1)  # fewer ids per batch than rows
        assert stats["cc_telemetry"] == 2 and stats["cc_llm_usage"] == 2 and stats["cc_trace_steps"] == 2
        assert stats["cc_spans"] == 4 and stats["cc_runs"] == stats["runs_created"] == 1
        assert stats["unattributed_cc_telemetry"] == before >= 1
        assert stats["unattributed_cc_spans"] >= 0 and stats["unattributed_cc_llm_usage"] >= 0
        assert conn.execute("SELECT COUNT(*) FROM cc_spans WHERE conversation_id = %s AND run_id IS NULL",
                            (conv,)).fetchone()[0] == 0
        assert backfill(conn, conversation_ids=[conv], batch=1)["runs_created"] == 0


def test_prompt_usage_batched_without_id():
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), _, _ = _seed(conn)
        for i, sp in enumerate((r1, r2)):
            conn.execute("INSERT INTO cc_prompt_usage (span_id, hash, kind, conversation_id) VALUES (%s, %s, 'k', %s)",
                         (sp, "h" + uuid.uuid4().hex[:8], conv))
        conn.commit()
        stats = backfill(conn, conversation_ids=[conv], batch=1)
        assert stats["cc_prompt_usage"] == 2
        assert conn.execute("SELECT COUNT(*) FROM cc_prompt_usage WHERE conversation_id = %s AND run_id IS NULL",
                            (conv,)).fetchone()[0] == 0


def test_live_recorded_conversation_creates_no_phantom_run():
    """Spans already on a live run id (the session uuid): the backfill adds no cc_runs row."""
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
        live = str(uuid.uuid4())
        for table in ("cc_spans", "cc_llm_usage", "cc_telemetry", "cc_trace_steps"):
            col = "conversation_id" if table in ("cc_spans", "cc_trace_steps") else "span_id"
            if col == "conversation_id":
                conn.execute(f"UPDATE {table} SET run_id = %s WHERE conversation_id = %s", (live, conv))
            else:
                conn.execute(f"UPDATE {table} SET run_id = %s WHERE span_id = ANY(%s::uuid[])",
                             (live, [r1, r2, tool]))
        conn.commit()
        stats = backfill(conn, conversation_ids=[conv])
        assert stats["runs"] == 0 and stats["cc_runs"] == 0
        assert conn.execute("SELECT COUNT(*) FROM cc_runs WHERE run_id = %s",
                            (fallback_run_id(conv),)).fetchone()[0] == 0


def test_mixed_conversation_aggregates_only_its_unattributed_spans():
    """A conversation with one live span and NULL spans: the run row counts only the backfilled spans."""
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), _, _ = _seed(conn)
        live = str(uuid.uuid4())
        conn.execute("UPDATE cc_spans SET run_id = %s WHERE span_id = %s", (live, r2))
        conn.commit()
        backfill(conn, conversation_ids=[conv])
        assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s",
                            (fallback_run_id(conv),)).fetchone() == (1,)
        # a conversation with spans but no usage and no trace rows still gets its (0-request) row, so its
        # attributed spans are not orphaned
        empty = "bf" + uuid.uuid4().hex[:14]
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, kind, conversation_id, name)
                        VALUES (%s, 'bf-test', NOW(), 'conversation', %s, 'c')""", (str(uuid.uuid4()), empty))
        conn.commit()
        stats = backfill(conn, conversation_ids=[empty])
        assert stats["cc_runs"] == 1
        assert conn.execute("SELECT requests, turns FROM cc_runs WHERE run_id = %s",
                            (fallback_run_id(empty),)).fetchone() == (0, 0)


def test_cache_miss_rule_skips_first_request_per_model():
    """Side call on another model first, then the main model's first call: not a miss; a later main-model
    call with cache_write > cache_read is."""
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), _, _ = _seed(conn)
        t = conn.execute("SELECT MIN(created_at) FROM cc_llm_usage WHERE span_id = %s", (r1,)).fetchone()[0]
        conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, span_id, model, input_tokens,
                        cache_read_tokens, cache_write_tokens, output_tokens)
                        VALUES (%s, 'bf-test', %s, 'claude-haiku-4-5', 10, 0, 0, 5)""",
                     (t - timedelta(seconds=1), r1))
        conn.commit()
        backfill(conn, conversation_ids=[conv])
        # usage: haiku side call (first for haiku), opus cw 4000 > cr 0 (first for opus), opus cw > cr (miss)
        assert conn.execute("SELECT cache_misses FROM cc_runs WHERE run_id = %s",
                            (fallback_run_id(conv),)).fetchone() == (1,)


def test_cost_matches_run_delta_with_one_hour_cache_writes():
    from types import SimpleNamespace
    import psycopg
    from context_compiler.runs import run_delta
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), _, _ = _seed(conn)
        conn.execute("UPDATE cc_llm_usage SET cache_write_1h_tokens = 3000 WHERE span_id = %s", (r1,))
        conn.commit()
        backfill(conn, conversation_ids=[conv])
        rid = fallback_run_id(conv)
        expect = 0.0
        for first, (cr, cw, cw1h) in enumerate(((0, 4000, 3000), (100, 5000, 0))):
            ctx = SimpleNamespace(run_id=rid, counted=True, first_request=first == 0, title="", session_id="",
                                  parent_run_id=None, tool_use_id="", new_turn=False)
            usage = {"model": "claude-opus-5-5", "input_tokens": 10, "cache_read_tokens": cr,
                     "cache_write_tokens": cw, "cache_write_1h_tokens": cw1h, "output_tokens": 50}
            expect += run_delta(SimpleNamespace(run=ctx, usage_row=usage, policy={}, started_at=1.0), [])["cost_usd"]
        got = conn.execute("SELECT cost_usd FROM cc_runs WHERE run_id = %s", (rid,)).fetchone()[0]
        assert abs(got - expect) < 1e-9 and expect > 0


def test_backfill_resumes_after_a_failure_before_the_run_insert(monkeypatch):
    """Spans are attributed last: a failure after the fact tables leaves them NULL, so a re-run picks the
    conversation up again and finishes it (fact rows, cc_runs row, spans)."""
    import psycopg
    from context_compiler import runs_backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
        rid = fallback_run_id(conv)
        real = runs_backfill._run_rows
        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise psycopg.errors.LockNotAvailable("lock timeout")
            return real(*a, **k)

        monkeypatch.setattr(runs_backfill, "_run_rows", flaky)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            runs_backfill.backfill(conn, conversation_ids=[conv])
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM cc_spans WHERE conversation_id = %s AND run_id IS NULL",
                            (conv,)).fetchone()[0] == 4
        stats = runs_backfill.backfill(conn, conversation_ids=[conv])
        assert stats["runs"] == 1 and stats["cc_runs"] == 1 and stats["cc_spans"] == 4
        assert conn.execute("SELECT turns, requests FROM cc_runs WHERE run_id = %s", (rid,)).fetchone() == (2, 2)
        assert conn.execute("SELECT COUNT(*) FROM cc_spans WHERE conversation_id = %s AND run_id IS NULL",
                            (conv,)).fetchone()[0] == 0
        assert {r[0] for r in conn.execute("SELECT run_id::text FROM cc_telemetry WHERE packet_id IN (%s, %s)",
                                           (p1, p2))} == {rid}
        assert conn.execute("SELECT COUNT(*) FROM cc_trace_steps WHERE request_id = %s AND run_id = %s",
                            (req, rid)).fetchone()[0] == 2
        assert backfill_again_is_noop(conn, conv)


def backfill_again_is_noop(conn, conv):
    from context_compiler.runs_backfill import backfill
    again = backfill(conn, conversation_ids=[conv])
    return again["runs"] == 0 and again["cc_runs"] == 0


def _strip_usage_and_trace(conn, conv, spans):
    """Older data: spans + telemetry, recorded before usage tracking (no cc_llm_usage / trace rows)."""
    conn.execute("DELETE FROM cc_llm_usage WHERE span_id = ANY(%s::uuid[])", (list(spans),))
    conn.execute("DELETE FROM cc_trace_steps WHERE conversation_id = %s", (conv,))
    conn.commit()


def test_conversation_with_spans_and_telemetry_but_no_usage_gets_a_run_row():
    import psycopg
    from context_compiler.runs_backfill import backfill
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, spans, (p1, p2), _ = _seed(conn)
        _strip_usage_and_trace(conn, conv, spans)
        rid = fallback_run_id(conv)
        dry = backfill(conn, conversation_ids=[conv], apply=False)
        assert dry["runs_created"] == 1
        stats = backfill(conn, conversation_ids=[conv])
        assert stats["cc_runs"] == stats["runs_created"] == 1 and stats["cc_telemetry"] == 2
        row = conn.execute("SELECT requests, turns, cost_usd, title FROM cc_runs WHERE run_id = %s",
                           (rid,)).fetchone()
        assert row == (0, 2, 0.0, "Fix the flaky test")


def _orphan(conn, recent=False):
    """Spans and facts already on the fallback run id with no cc_runs row (what the old 0-request skip left)."""
    conv, (r1, r2, tool), (p1, p2), req = _seed(conn)
    rid = fallback_run_id(conv)
    if recent:
        conn.execute("UPDATE cc_spans SET start_time = NOW(), end_time = NOW() WHERE conversation_id = %s", (conv,))
    else:  # _seed stamps telemetry and trace rows NOW(): age them like the rest of the old data
        conn.execute("UPDATE cc_telemetry SET timestamp = NOW() - INTERVAL '2 hours' WHERE packet_id IN (%s, %s)",
                     (p1, p2))
        conn.execute("UPDATE cc_trace_steps SET created_at = NOW() - INTERVAL '2 hours' WHERE conversation_id = %s",
                     (conv,))
    for table in ("cc_spans", "cc_trace_steps"):
        conn.execute(f"UPDATE {table} SET run_id = %s WHERE conversation_id = %s", (rid, conv))
    for table in ("cc_telemetry", "cc_llm_usage"):
        conn.execute(f"UPDATE {table} SET run_id = %s WHERE span_id = ANY(%s::uuid[])", (rid, [r1, r2, tool]))
    conn.commit()
    return conv, rid


def test_repair_orphans_inserts_missing_run_rows_dry_run_first():
    import psycopg
    from context_compiler.runs_backfill import backfill, repair_orphans
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, rid = _orphan(conn)
        assert backfill(conn, conversation_ids=[conv])["runs"] == 0  # the normal pass can't see it
        dry = repair_orphans(conn, run_ids=[rid], apply=False)
        assert dry["orphan_runs"] == 1 and dry["orphans_repaired"] == 1 and dry["orphans_recent"] == 0
        assert conn.execute("SELECT COUNT(*) FROM cc_runs WHERE run_id = %s", (rid,)).fetchone()[0] == 0
        stats = repair_orphans(conn, run_ids=[rid])
        assert stats["orphans_repaired"] == 1
        row = conn.execute("""SELECT turns, requests, cache_misses, warned, client, provider, title, model
                              FROM cc_runs WHERE run_id = %s""", (rid,)).fetchone()
        assert row == (2, 2, 1, 1, "claude_code", "anthropic", "Fix the flaky test", "claude-opus-5-5")
        assert repair_orphans(conn, run_ids=[rid]) == {"orphan_runs": 0, "orphans_recent": 0, "orphans_repaired": 0}


def test_repair_orphans_skips_recent_runs_and_runs_that_have_a_row():
    """A live run whose cc_runs row is still queued in the writer must not get a row computed from facts
    (the live delta would then double count); a run that has its row is not an orphan."""
    import psycopg
    from context_compiler.runs_backfill import repair_orphans
    with psycopg.connect(POSTGRES_DSN) as conn:
        _, recent = _orphan(conn, recent=True)
        _, done = _orphan(conn)
        conn.execute("INSERT INTO cc_runs (run_id, requests, turns, cost_usd) VALUES (%s, 7, 3, 1.5)", (done,))
        conn.commit()
        stats = repair_orphans(conn, run_ids=[recent, done])
        assert stats == {"orphan_runs": 0, "orphans_recent": 1, "orphans_repaired": 0}
        assert conn.execute("SELECT COUNT(*) FROM cc_runs WHERE run_id = %s", (recent,)).fetchone()[0] == 0
        assert conn.execute("SELECT requests, turns, cost_usd FROM cc_runs WHERE run_id = %s",
                            (done,)).fetchone() == (7, 3, 1.5)


def test_repair_orphans_finds_fact_only_orphans():
    import psycopg
    from context_compiler.runs_backfill import repair_orphans
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, (r1, r2, tool), (p1, p2), _ = _seed(conn)
        rid = str(uuid.uuid4())
        conn.execute("UPDATE cc_telemetry SET run_id = %s, timestamp = NOW() - INTERVAL '2 hours' "
                     "WHERE packet_id IN (%s, %s)", (rid, p1, p2))
        conn.commit()
        stats = repair_orphans(conn, run_ids=[rid])
        assert stats["orphans_repaired"] == 1
        assert conn.execute("SELECT requests, turns, title FROM cc_runs WHERE run_id = %s",
                            (rid,)).fetchone() == (0, 0, "Fix the flaky test")


def _comp_steps(conn, rid, conv, created):
    """Two traced requests on run `rid`: one with exact totals on its usage_record row (new traces), one
    old-style with only per-component applied rows (json_toon 1000->600, compiler 600->500)."""
    exact, old = str(uuid.uuid4()), str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_trace_steps (created_at, request_id, conversation_id, run_id, seq, component,
                    action, detail) VALUES (%s, %s, %s, %s, 1, 'usage_record', 'applied', %s)""",
                 (created, exact, conv, rid, json.dumps({"compression_tokens_saved": 300,
                                                         "compression_tokens_added": 7,
                                                         "compression_usd_saved": 0.25})))
    for seq, comp, b, a in ((1, "json_toon", 1000, 600), (2, "compiler", 600, 500), (3, "dedup", 0, 0)):
        conn.execute("""INSERT INTO cc_trace_steps (created_at, request_id, conversation_id, run_id, seq, component,
                        action, tokens_before, tokens_after) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                     (created, old, conv, rid, seq, comp, "applied" if b else "passed", b, a))
    conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                    cache_write_tokens, output_tokens, run_id, request_id)
                    VALUES (%s, 'bf-test', 'claude-opus-5-5', 1000, 9000, 0, 5, %s, %s)""", (created, rid, old))
    return exact, old


def _old_price():
    from context_compiler.trace import blended_input_price
    return blended_input_price({"model": "claude-opus-5-5", "input_tokens": 1000, "cache_read_tokens": 9000,
                                "cache_write_tokens": 0})


def test_fill_compression_fills_zero_runs_from_trace_rows_dry_run_first_and_is_idempotent():
    import psycopg
    from context_compiler.runs_backfill import fill_compression
    with psycopg.connect(POSTGRES_DSN) as conn:
        _seed(conn)  # schema
        rid, live, recent = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        old_t = datetime.now(timezone.utc) - timedelta(hours=2)
        for r, ended in ((rid, old_t), (live, old_t), (recent, datetime.now(timezone.utc))):
            conn.execute("INSERT INTO cc_runs (run_id, requests, started_at, ended_at) VALUES (%s, 2, %s, %s)",
                         (r, old_t, ended))
            _comp_steps(conn, r, "bfc", old_t)
        conn.execute("UPDATE cc_runs SET compression_tokens_saved = 5 WHERE run_id = %s", (live,))
        conn.commit()
        ids = [rid, live, recent]
        dry = fill_compression(conn, run_ids=ids)
        assert dry["compression_candidates"] == 1 and dry["compression_filled"] == 1
        assert conn.execute("SELECT compression_tokens_saved FROM cc_runs WHERE run_id = %s",
                            (rid,)).fetchone()[0] == 0
        stats = fill_compression(conn, run_ids=ids, apply=True)
        assert stats["compression_filled"] == 1 and stats["compression_tokens_saved"] == 300 + 500
        row = conn.execute("""SELECT compression_tokens_saved, compression_tokens_added, compression_usd_saved
                              FROM cc_runs WHERE run_id = %s""", (rid,)).fetchone()
        assert row[:2] == (800, 7) and abs(row[2] - (0.25 + 500 * _old_price())) < 1e-9
        assert conn.execute("SELECT compression_approx_requests FROM cc_runs WHERE run_id = %s",
                            (rid,)).fetchone()[0] == 1 and stats["compression_approx_requests"] == 1
        # a run with a value already, and a recent run, are left alone
        assert conn.execute("SELECT compression_tokens_saved FROM cc_runs WHERE run_id = %s",
                            (live,)).fetchone()[0] == 5
        assert conn.execute("SELECT compression_tokens_saved FROM cc_runs WHERE run_id = %s",
                            (recent,)).fetchone()[0] == 0
        again = fill_compression(conn, run_ids=ids, apply=True)
        assert again["compression_candidates"] == 0 and again["compression_filled"] == 0


def test_backfill_and_orphan_repair_compute_compression_columns():
    import psycopg
    from context_compiler.runs_backfill import repair_orphans
    with psycopg.connect(POSTGRES_DSN) as conn:
        conv, rid = _orphan(conn)
        _comp_steps(conn, rid, conv, datetime.now(timezone.utc) - timedelta(hours=2))
        conn.commit()
        assert repair_orphans(conn, run_ids=[rid])["orphans_repaired"] == 1
        row = conn.execute("""SELECT compression_tokens_saved, compression_tokens_added, compression_approx_requests
                              FROM cc_runs WHERE run_id = %s""", (rid,)).fetchone()
        assert row == (800, 7, 1)
    with psycopg.connect(POSTGRES_DSN) as conn:
        from context_compiler.runs_backfill import backfill
        conv, (r1, r2, tool), _, req = _seed(conn)
        conn.execute("""INSERT INTO cc_trace_steps (request_id, conversation_id, span_id, seq, component, action,
                        tokens_before, tokens_after) VALUES (%s, %s, %s, 3, 'log_collapse', 'applied', 900, 100)""",
                     (req, conv, r1))
        conn.commit()
        backfill(conn, conversation_ids=[conv])
        row = conn.execute("""SELECT compression_tokens_saved, compression_usd_saved, compression_approx_requests
                              FROM cc_runs WHERE run_id = %s""", (fallback_run_id(conv),)).fetchone()
        # no usage row linked by request id: the estimate is $0 (never the run's price), and it is flagged
        assert row == (800, 0.0, 1)
        from context_compiler.dashboard.server import _DashboardDB
        d = _DashboardDB(POSTGRES_DSN).query_run(fallback_run_id(conv))["run"]
        assert d["total_compression_approx_requests"] == 1 and d["total_compression_tokens_saved"] == 800
