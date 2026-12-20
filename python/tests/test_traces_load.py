"""Traces page loading: the paging contract of /api/spans/{id}/calls and /messages (fake DB), and the query shape of the
span-calls read against a larger synthetic set (Postgres; CC_TEST_POSTGRES_DSN, insert-and-delete only).

The page used to wait 1-3 s per request on the live store: the span-calls filter was `span_id = X OR (span_id IS NULL AND
... EXISTS (...))`, which scanned every span-less packet (500k+ rows) with a sub-plan per row, and /calls returned a
long span whole. docs/handoff/traces-perf/measurements.md has the numbers."""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")

T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
SID = "3f1b9c7e-0000-4000-8000-000000000001"


def _call(i):
    return {"seq": i + 1, "packet_id": str(uuid.UUID(int=i + 1)), "source_type": "llm_call", "source_name": "",
            "input_tokens": 1, "output_tokens": 1, "compression_ratio": 1.0, "quality_score": 1.0, "latency_ms": 1.0,
            "pii_count": 0, "blocked": False, "timestamp": (T0 + timedelta(seconds=i)).isoformat(),
            "completeness": 1.0, "redundancy_removed": 0.0, "structure_preserved": 1.0}


class FakeDB:
    """250 calls of one span; the window method answers like the real one (newest `limit`, oldest first)."""
    def __init__(self):
        self.all = [_call(i) for i in range(250)]
        self.window_calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_span_calls(self, span_id, limit=None):
        return self.all if limit is None else self.all[-limit:]

    def query_span_calls_window(self, span_id, limit, before=None):
        self.window_calls.append((limit, before))
        rows = self.all
        if before is not None:
            rows = [r for r in rows if (r["timestamp"], r["packet_id"]) < (before[0].isoformat(), before[1])]
        page = rows[-limit:]
        return page, len(rows) > limit

    def query_content_batch(self, ids):
        return {}


def _client(monkeypatch, db):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_calls_without_limit_keep_the_original_contract(monkeypatch):
    db = FakeDB()
    r = _client(monkeypatch, db).get(f"/api/spans/{SID}/calls")
    assert r.status_code == 200 and len(r.json()) == 250
    assert "x-has-more" not in r.headers and db.window_calls == []


@pytest.mark.parametrize("path", ["calls", "messages"])
def test_paging_walks_a_span_newest_first_without_gaps_or_repeats(monkeypatch, path):
    db = FakeDB()
    c = _client(monkeypatch, db)
    seen, url = [], f"/api/spans/{SID}/{path}?limit=100"
    pages = 0
    while url:
        r = c.get(url)
        assert r.status_code == 200
        rows = r.json()
        assert len(rows) <= 100
        ts = [x["timestamp"] for x in rows]
        assert ts == sorted(ts), "each page reads oldest first"
        seen = [x["packet_id"] for x in rows] + seen  # the next page is older
        pages += 1
        if r.headers["x-has-more"] == "1":
            from urllib.parse import quote
            url = f"/api/spans/{SID}/{path}?limit=100&before=" + quote(r.headers["x-next-before"], safe="")
        else:
            assert "x-next-before" not in r.headers
            url = ""
    assert pages == 3
    assert seen == [c_["packet_id"] for c_ in db.all], "every row once, in order"


def test_an_unescaped_plus_in_the_cursor_still_works(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    r = c.get(f"/api/spans/{SID}/calls?limit=100")
    r2 = c.get(f"/api/spans/{SID}/calls?limit=100&before=" + r.headers["x-next-before"])  # '+' not escaped
    assert r2.status_code == 200 and len(r2.json()) == 100


@pytest.mark.parametrize("bad", ["nonsense", "2026-12-01T10:00:00+00:00|not-a-uuid", "|"])
def test_a_malformed_cursor_is_a_400_not_a_500(monkeypatch, bad):
    r = _client(monkeypatch, FakeDB()).get(f"/api/spans/{SID}/calls?limit=10&before={bad}")
    assert r.status_code == 400


def test_the_limit_is_bounded(monkeypatch):
    assert _client(monkeypatch, FakeDB()).get(f"/api/spans/{SID}/calls?limit=999999").status_code == 422


def test_the_api_doc_lists_the_traces_routes_and_params():
    text = (Path(__file__).resolve().parents[2] / "docs" / "api" / "traces.md").read_text(encoding="utf-8")
    for needle in ("GET /api/spans", "GET /api/spans/{span_id}/calls", "GET /api/spans/{span_id}/messages",
                   "limit", "before", "X-Has-More", "X-Next-Before"):
        assert needle in text, needle


# --- the query shape, against a larger synthetic set ------------------------------------------------------------------

def _walk(plan):
    yield plan
    for p in plan.get("Plans", []):
        yield from _walk(p)


@pytest.fixture
def pg():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    db = _DashboardDB(POSTGRES_DSN)
    conn = psycopg.connect(POSTGRES_DSN, autocommit=True)
    run_id, span_id, other_run = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    start = datetime.now(timezone.utc) - timedelta(hours=2)
    cols = ("packet_id, agent_id, span_id, run_id, timestamp, input_tokens, output_tokens, compression_ratio, quality_score, "
            "latency_ms, source_type")
    conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, call_count) "
                 "VALUES (%s, 'tl-test', %s, %s, %s, 'run', 600)", (span_id, start, start + timedelta(hours=1), run_id))
    # the span's own packets (span id set) and the run's packets (run id only), interleaved in time
    conn.execute(f"INSERT INTO cc_telemetry ({cols}) SELECT gen_random_uuid(), 'tl-test', %s, %s, %s + g * interval '1 second', 5, 5, 0.5, 1, 1, 'llm_call' "
                 "FROM generate_series(1, 300) g", (span_id, run_id, start))
    conn.execute(f"INSERT INTO cc_telemetry ({cols}) SELECT gen_random_uuid(), 'tl-test', NULL, %s, %s + g * interval '1 second' + interval '500 milliseconds', 5, 5, 0.5, 1, 1, 'llm_call' "
                 "FROM generate_series(1, 300) g", (run_id, start))
    # noise: span-less packets of other runs, outside the window and inside (the old plan scanned all of them)
    conn.execute(f"INSERT INTO cc_telemetry ({cols}) SELECT gen_random_uuid(), 'tl-test', NULL, %s, %s + g * interval '1 second', 5, 5, 0.5, 1, 1, 'llm_call' "
                 "FROM generate_series(1, 30000) g", (other_run, start))
    conn.execute("ANALYZE cc_telemetry")
    try:
        yield db, conn, span_id
    finally:
        conn.execute("DELETE FROM cc_telemetry WHERE agent_id = 'tl-test'")
        conn.execute("DELETE FROM cc_spans WHERE agent_id = 'tl-test'")
        conn.close()


@requires_postgres
def test_window_pages_are_complete_and_ordered(pg):
    db, _conn, span_id = pg
    everything = db.query_span_calls(span_id)
    assert len(everything) == 600
    assert [c["timestamp"] for c in everything] == sorted(c["timestamp"] for c in everything)
    seen, before = [], None
    for _ in range(10):
        rows, more = db.query_span_calls_window(span_id, 250, before)
        assert len(rows) <= 250
        seen = rows + seen
        if not more:
            break
        before = (datetime.fromisoformat(rows[0]["timestamp"]), rows[0]["packet_id"])
    assert [r["packet_id"] for r in seen] == [r["packet_id"] for r in everything]


@requires_postgres
def test_one_query_per_page_and_a_loose_time_budget(pg):
    db, _conn, span_id = pg
    n = 0
    real = db._pool.connection

    class Counting:
        def __init__(self, cm):
            self.cm = cm

        def __enter__(self):
            self.c = self.cm.__enter__()
            outer = self
            class Proxy:
                def execute(self, *a, **k):
                    nonlocal n
                    n += 1
                    return outer.c.execute(*a, **k)
                def __getattr__(self, name):
                    return getattr(outer.c, name)
            return Proxy()

        def __exit__(self, *a):
            return self.cm.__exit__(*a)

    db._pool.connection = lambda *a, **k: Counting(real(*a, **k))
    try:
        t = time.perf_counter()
        rows, _more = db.query_span_calls_window(span_id, 200)
        ms = (time.perf_counter() - t) * 1000
    finally:
        db._pool.connection = real
    assert len(rows) == 200 and n == 1, f"{n} queries"
    assert ms < 2000, f"{ms:.0f} ms for a page of 200 over 30k noise rows"


@requires_postgres
def test_the_plan_never_scans_the_span_less_packets_of_other_runs(pg):
    import json
    db, conn, span_id = pg
    sql = db._span_calls_sql(201, False)
    row = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, {"span_id": span_id, "limit": 201}).fetchone()[0]
    plan = (row if isinstance(row, list) else json.loads(row))[0]["Plan"]
    nodes = list(_walk(plan))
    assert not any("SubPlan" in str(n.get("Parent Relationship", "")) for n in nodes), "no per-row sub-plan"
    scanned = sum(n.get("Actual Rows", 0) * n.get("Actual Loops", 1) + n.get("Rows Removed by Filter", 0)
                  for n in nodes if n.get("Relation Name") == "cc_telemetry")
    assert scanned < 5000, f"{scanned} telemetry rows visited for a page of 200 (30k noise rows)"
