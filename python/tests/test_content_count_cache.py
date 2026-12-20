"""The cc_content counts behind Settings > Content/Privacy/Key management are served from a background, single-flight
cache (dashboard/count_cache.py): a request never scans the table, never waits for a scan, and a failed scan never
replaces a good value."""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.dashboard.count_cache import CountCache

EMPTY = {"rows": 0}


class SlowScan:
    """A fake scan that blocks until released (a cold 2 GB table), counting how often it was started."""

    def __init__(self, value=None, fail=False):
        self.release = threading.Event()
        self.calls = 0
        self.value = value or {"rows": 42}
        self.fail = fail
        self._lock = threading.Lock()

    def __call__(self, key):
        with self._lock:
            self.calls += 1
        self.release.wait(10)
        if self.fail:
            raise TimeoutError("canceling statement due to statement timeout")
        return dict(self.value)


def test_first_request_returns_at_once_while_the_scan_runs():
    scan = SlowScan()
    cache = CountCache(scan, ttl=600)
    t0 = time.monotonic()
    out = cache.get("all", EMPTY)
    assert time.monotonic() - t0 < 0.5
    assert out == {"rows": 0, "counts_state": "computing", "counts_at": None}
    scan.release.set()
    cache.wait()
    out = cache.get("all", EMPTY)
    assert out["rows"] == 42 and out["counts_state"] == "fresh" and out["counts_at"]


def test_twenty_concurrent_requests_start_exactly_one_scan():
    scan = SlowScan()
    cache = CountCache(scan, ttl=600)
    with ThreadPoolExecutor(20) as ex:
        outs = list(ex.map(lambda _: cache.get("all", EMPTY), range(20)))
    assert all(o["counts_state"] == "computing" for o in outs)
    scan.release.set()
    cache.wait()
    for _ in range(20):
        cache.get("all", EMPTY)
    assert scan.calls == 1 and cache.scans == 1


def test_a_failed_scan_is_unavailable_and_does_not_poison_the_cache():
    clock = [1000.0]
    scan = SlowScan(fail=True)
    scan.release.set()
    cache = CountCache(scan, ttl=600, retry=60, clock=lambda: clock[0])
    cache.get("all", EMPTY)
    cache.wait()
    out = cache.get("all", EMPTY)
    assert out["counts_state"] == "unavailable" and out["rows"] == 0
    assert cache.scans == 1, "no retry inside the retry window"
    clock[0] += 61
    scan.fail = False
    assert cache.get("all", EMPTY)["counts_state"] == "computing"  # retried
    cache.wait()
    good = cache.get("all", EMPTY)
    assert (good["counts_state"], good["rows"]) == ("fresh", 42)
    # a later failure keeps serving the last good value (stale), never zeros
    clock[0] += 700
    scan.fail = True
    stale = cache.get("all", EMPTY)
    cache.wait()
    stale = cache.get("all", EMPTY)
    assert (stale["counts_state"], stale["rows"]) == ("stale", 42)


def test_ttl_expiry_serves_the_old_value_and_refreshes_once_in_the_background():
    clock = [1000.0]
    scan = SlowScan()
    scan.release.set()
    cache = CountCache(scan, ttl=600, clock=lambda: clock[0])
    cache.get("all", EMPTY)
    cache.wait()
    assert cache.get("all", EMPTY)["counts_state"] == "fresh"
    clock[0] += 599
    assert cache.get("all", EMPTY)["counts_state"] == "fresh" and cache.scans == 1
    clock[0] += 2
    scan.release.clear()
    scan.value = {"rows": 50}
    out = cache.get("all", EMPTY)
    assert (out["counts_state"], out["rows"]) == ("stale", 42) and cache.scans == 2
    assert cache.get("all", EMPTY)["counts_state"] == "stale" and cache.scans == 2  # single flight
    scan.release.set()
    cache.wait()
    out = cache.get("all", EMPTY)
    assert (out["counts_state"], out["rows"]) == ("fresh", 50)


def test_ttl_is_env_tunable(monkeypatch):
    from context_compiler.dashboard import count_cache
    monkeypatch.setenv("CC_CONTENT_COUNTS_TTL_S", "30")
    assert count_cache.ttl_seconds() == 30.0
    monkeypatch.setenv("CC_CONTENT_COUNTS_TTL_S", "junk")
    assert count_cache.ttl_seconds() == 600.0


# --- against Postgres: the endpoints answer in well under a second while a slow scan runs ---------------------------

SLOW_SQL = ("SELECT protection, count(*), 0, 0 FROM cc_content, (SELECT pg_sleep(%s)) s GROUP BY protection")


def _seed(dsn, n=3000):
    import psycopg
    from importlib.resources import files
    ddl = files("context_compiler.metrics").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(ddl)
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens,"
                " source_type, protection) VALUES (%s, %s, %s, 1, 1, 'tool', %s)",
                [(str(uuid.uuid4()), ("ccenc2:x" if i % 3 == 0 else "text"), "c",
                  ("encrypted" if i % 3 == 0 else "redacted")) for i in range(n)])
        conn.execute("ANALYZE cc_content")
        conn.commit()


@requires_postgres
def test_endpoints_answer_fast_while_a_slow_background_scan_runs(monkeypatch):
    from context_compiler.dashboard import server
    with scratch_dsn("cc_counts") as dsn:
        _seed(dsn)
        monkeypatch.setattr(server, "_proxy_status", lambda: {})
        made = []
        real = server._get_db
        monkeypatch.setattr(server, "_get_db", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
        app = server.create_app(dsn)
        db = made[0]
        try:
            db._COUNTS_SQL = SLOW_SQL % 4  # a deliberately slow scan (a cold multi-GB table)
            from _dash import auth, make_user, remote_client
            client, hdr = remote_client(app), auth(make_user(app, "admin").token)
            for _ in range(5):
                t0 = time.monotonic()
                r = client.get("/api/content-storage", headers=hdr)
                assert time.monotonic() - t0 < 1.0 and r.status_code == 200
            body = r.json()
            assert body["counts_state"] == "computing" and body["counts_at"] is None
            assert body.get("approximate") is True and body["rows"] == 3000  # the planner's estimate after ANALYZE
            assert db._count_cache().scans == 1
            db._count_cache().wait(10)
            body = client.get("/api/content-storage", headers=hdr).json()
            assert body["counts_state"] == "fresh" and body["rows"] == 3000 and "approximate" not in body
            assert body["by_protection"] == {"encrypted": 1000, "redacted": 2000}
        finally:
            db._pool.close()


@requires_postgres
def test_a_scan_over_its_statement_timeout_is_unavailable_not_a_hang(monkeypatch):
    from context_compiler.dashboard.server import _DashboardDB
    monkeypatch.setenv("CC_CONTENT_COUNTS_TIMEOUT_S", "1")
    with scratch_dsn("cc_counts") as dsn:
        _seed(dsn, 50)
        db = _DashboardDB(dsn)
        try:
            db._COUNTS_SQL = SLOW_SQL % 5
            db.cached_counts()
            t0 = time.monotonic()
            db._count_cache().wait(10)
            assert time.monotonic() - t0 < 3.0, "the statement_timeout cancelled the scan"
            assert db.cached_counts()["counts_state"] == "unavailable"
            assert db.key_row_counts()["counts_state"] == "unavailable"
        finally:
            db._pool.close()


@requires_postgres
def test_scan_counts_match_the_old_queries():
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn("cc_counts") as dsn:
        _seed(dsn, 30)
        db = _DashboardDB(dsn)
        try:
            db.cached_counts()
            db._count_cache().wait(10)
            c = db.cached_counts()
            assert (c["rows"], c["legacy_rows"], c["by_protection"]) == (30, 0, {"encrypted": 10, "redacted": 20})
            k = db.key_row_counts()
            assert (k["envelope_rows"], k["legacy_rows"], k["counts_state"]) == (10, 0, "fresh")
        finally:
            db._pool.close()
