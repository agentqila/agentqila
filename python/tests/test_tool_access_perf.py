"""Cost of tool access on the proxy path (slice 2 spec 10), on a scratch Postgres on loopback (never ccdb): the proxy
step with warm caches (gate build + filter of 50 tools) and a policy snapshot rebuild with 1,000 registrations.
Prints p50/p95; asserts the targets only with CC_PERF_GATE=1 (targets become gates once a baseline is recorded)."""
from __future__ import annotations

import os
import statistics
import time

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import tool_access

pytestmark = [pytest.mark.perf, requires_postgres]

GATE = os.environ.get("CC_PERF_GATE") == "1"
IDENT = {"org": "org_default", "workspace": "ws_default", "principal": "bob", "role": "viewer",
         "credential_id": None, "chain": ["bob"], "unattributed": False}


def _p(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


@pytest.fixture(scope="module")
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from psycopg_pool import ConnectionPool
    with scratch_dsn("cc_tap") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True), ("bob", "viewer", True)])
            store.set_grant(c, "bob", "ns_default", "read", "alice")
            with c.cursor() as cur:
                cur.executemany("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
                                   VALUES (%s, 'ns_default', 'tool', %s, '', 'alice')""",
                                [(f"asset_{i:016x}", f"tool_{i}") for i in range(1000)])
            c.commit()
        pool = ConnectionPool(dsn, min_size=1, max_size=2, open=True)
        try:
            yield pool
        finally:
            pool.close()


def test_proxy_step_with_warm_caches(world):
    ta = tool_access.ToolAccess(world, None, mode="shared")
    ta.policy._listener = ta.facts._listener = _Healthy()
    fields = {"tools": [{"name": f"tool_{i * 7}", "input_schema": {"type": "object"}} for i in range(45)]
              + [{"name": f"free_{i}", "input_schema": {"type": "object"}} for i in range(5)]}
    times = []
    try:
        for i in range(2200):
            t0 = time.perf_counter()
            out = ta.gate(IDENT, "anthropic_messages").filter(fields)
            if i >= 200:
                times.append(time.perf_counter() - t0)
        assert out["ok"] is True and out["changed"] is False
        p50, p95 = _p(times, 0.5) * 1e6, _p(times, 0.95) * 1e6
        print(f"\nproxy tool step (gate + filter, 50 tools, 1,000 registrations, warm): p50 {p50:.0f} us, "
              f"p95 {p95:.0f} us")
        if GATE:
            assert p95 <= 500
    finally:
        ta.close()


def test_snapshot_rebuild_with_1000_registrations(world):
    cache = tool_access.PolicyCache(world, None)
    times = []
    for i in range(220):
        cache.invalidate()
        t0 = time.perf_counter()
        p = cache._read(0)
        if i >= 20:
            times.append(time.perf_counter() - t0)
    assert p.registered == 1000
    p50, p95 = _p(times, 0.5) * 1e3, _p(times, 0.95) * 1e3
    print(f"\nsnapshot rebuild (1,000 registrations): p50 {p50:.2f} ms, p95 {p95:.2f} ms, "
          f"mean {statistics.mean(times) * 1e3:.2f} ms")
    if GATE:
        assert p95 <= 20


class _Healthy:
    def healthy(self):
        return True
