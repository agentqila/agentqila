"""Identify cost on loopback Postgres (scratch database, never ccdb): a cache hit (token_check in Rust over cached
facts) and a miss (one primary-key lookup on a pooled connection, then token_check). Spec 10 targets: hit p95 <= 100 us,
miss p95 <= 3 ms; asserted only with CC_PERF_GATE=1 until the baseline is recorded."""
from __future__ import annotations

import os
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, identity, workspace_store as ws

pytestmark = [pytest.mark.perf, requires_postgres]

HIT_P95_US, MISS_P95_US = 100.0, 3000.0


def _pct(samples, p):
    s = sorted(samples)
    return s[min(len(s) - 1, int(len(s) * p))]


def test_identify_cache_hit_and_miss_latency():
    import psycopg
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_idperf") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("bob", "viewer", True)])
            tok = ws.create_token(c, "ws_default", "bob", "perf", 30, None, actor="bob")["token"]
            c.commit()
        pool = ConnectionPool(dsn, min_size=2, max_size=4, open=True)
        r = identity.WorkspaceTokenResolver(pool, mode="shared")
        try:
            assert r.listener.wait_healthy(10)
            headers = {"x-api-key": tok, "content-type": "application/json"}
            assert isinstance(r.resolve(headers, "127.0.0.1"), identity.Identity)
            hits, misses = [], []
            for _ in range(200):
                r.resolve(headers, "127.0.0.1")
            for _ in range(2000):
                s = time.perf_counter()
                out = r.resolve(headers, "127.0.0.1")
                hits.append((time.perf_counter() - s) * 1e6)
                assert isinstance(out, identity.Identity)
            for _ in range(300):
                r.clear_cache()
                s = time.perf_counter()
                out = r.resolve(headers, "127.0.0.1")
                misses.append((time.perf_counter() - s) * 1e6)
                assert isinstance(out, identity.Identity)
            st = r.status()
            assert st["cache_hits"] >= 2200 and st["lookups"] >= 300
        finally:
            r.close()
            pool.close()
    h50, h95, m50, m95 = _pct(hits, .5), _pct(hits, .95), _pct(misses, .5), _pct(misses, .95)
    print(f"\nidentify cache hit: p50 {h50:.1f} us, p95 {h95:.1f} us (target {HIT_P95_US:.0f} us); "
          f"miss: p50 {m50:.1f} us, p95 {m95:.1f} us (target {MISS_P95_US:.0f} us)")
    if os.environ.get("CC_PERF_GATE") == "1":
        assert h95 <= HIT_P95_US and m95 <= MISS_P95_US, (h95, m95)
