"""Tests for _DashboardDB.query_span_calls_page / query_content_batch —
the fix for the Agent Run page hanging on a long-running span.

Before this, /api/spans/{id}/enriched-calls fetched and Python-looped over
EVERY telemetry row for a span (to compute a running cumulative-tokens
total) before slicing to the requested page, and /api/spans/{id}/messages
looked up each packet's content with one query per row. Both became
unusable once a span passed a few thousand calls. The fix pushes the
cumulative sum into a SQL window function and batches the content lookup,
so only the requested page is ever fetched into Python.
"""
import os
import uuid

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")  # test-only: never the product database variable
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@requires_postgres
def test_query_span_calls_page_cumulative_tokens_is_correct_across_pages():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    span_id = str(uuid.uuid4())
    conn = psycopg.connect(POSTGRES_DSN)
    try:
        for i in range(10):
            conn.execute(
                """INSERT INTO cc_telemetry (packet_id, agent_id, span_id, timestamp,
                    input_tokens, output_tokens, compression_ratio, quality_score, latency_ms)
                   VALUES (gen_random_uuid(), 'test-agent', %s, now() + (%s || ' seconds')::interval,
                    10, 5, 0.5, 1.0, 1.0)""",
                (span_id, i),
            )
        conn.commit()

        db = _DashboardDB(POSTGRES_DSN)

        page1, total1 = db.query_span_calls_page(span_id, limit=4, offset=0)
        page2, total2 = db.query_span_calls_page(span_id, limit=4, offset=4)
        page3, total3 = db.query_span_calls_page(span_id, limit=4, offset=8)

        assert total1 == total2 == total3 == 10
        assert len(page1) == 4 and len(page2) == 4 and len(page3) == 2

        # cumulative_tokens is a running sum of output_tokens (5 each) over
        # the WHOLE span in chronological order, regardless of which page
        # a row lands on — this is the thing the Python-loop version got
        # right too; the SQL window function must match it exactly.
        assert [c["cumulative_tokens"] for c in page1] == [5, 10, 15, 20]
        assert [c["cumulative_tokens"] for c in page2] == [25, 30, 35, 40]
        assert [c["cumulative_tokens"] for c in page3] == [45, 50]

        # seq/index must be globally consistent across pages, not restart per page
        assert [c["seq"] for c in page2] == [5, 6, 7, 8]
    finally:
        conn.execute("DELETE FROM cc_telemetry WHERE span_id = %s", (span_id,))
        conn.commit()
        conn.close()


@requires_postgres
def test_query_span_calls_page_unbounded_when_limit_zero():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    span_id = str(uuid.uuid4())
    conn = psycopg.connect(POSTGRES_DSN)
    try:
        for i in range(5):
            conn.execute(
                """INSERT INTO cc_telemetry (packet_id, agent_id, span_id, timestamp,
                    input_tokens, output_tokens, compression_ratio, quality_score, latency_ms)
                   VALUES (gen_random_uuid(), 'test-agent', %s, now() + (%s || ' seconds')::interval,
                    1, 1, 1.0, 1.0, 1.0)""",
                (span_id, i),
            )
        conn.commit()

        db = _DashboardDB(POSTGRES_DSN)
        calls, total = db.query_span_calls_page(span_id, limit=0, offset=0)
        assert total == 5
        assert len(calls) == 5
    finally:
        conn.execute("DELETE FROM cc_telemetry WHERE span_id = %s", (span_id,))
        conn.commit()
        conn.close()


@requires_postgres
def test_query_content_batch_returns_only_matching_and_handles_missing():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    pid_present = str(uuid.uuid4())
    pid_missing = str(uuid.uuid4())
    conn = psycopg.connect(POSTGRES_DSN)
    try:
        conn.execute(
            """INSERT INTO cc_content (packet_id, source_type, source_name, original_text, compressed_text, original_tokens, compressed_tokens)
               VALUES (%s, 'tool', 'test', 'hello world', 'hi', 2, 1)""",
            (pid_present,),
        )
        conn.commit()

        db = _DashboardDB(POSTGRES_DSN)
        result = db.query_content_batch([pid_present, pid_missing])

        assert pid_present in result
        assert result[pid_present]["original"] == "hello world"
        assert pid_missing not in result  # missing packet silently absent, not an error
    finally:
        conn.execute("DELETE FROM cc_content WHERE packet_id = %s", (pid_present,))
        conn.commit()
        conn.close()


def test_query_content_batch_empty_input_returns_empty_dict():
    from context_compiler.dashboard.server import _DashboardDB
    # No DB connection needed — the empty-list short circuit must not try
    # to open a pool connection at all.
    db = _DashboardDB.__new__(_DashboardDB)
    assert db.query_content_batch([]) == {}
