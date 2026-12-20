"""Cost of workspace budgets on the proxy (slice 4 spec 9), on a scratch Postgres on loopback (never ccdb): the proxy
budget step (`check` through the wrapper, book warm, 200 budgets), combined warm governance (slice 1 identify cache
hit + slice 2 tool filter of 50 tools + the budget check), and the counter sync round trip (20 workspaces, 2 replica
rows each). Prints p50/p95/p99; asserts the targets only with CC_PERF_GATE=1 (targets become gates once baselined)."""
from __future__ import annotations

import os
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import budget_sync as bsync, catalog_store as store, cost_store as cs, identity, tool_access
from context_compiler import workspace_store as ws

pytestmark = [pytest.mark.perf, requires_postgres]

GATE = os.environ.get("CC_PERF_GATE") == "1"
STEP_P95_US, GOVERNANCE_P95_US, SYNC_P95_MS = 100.0, 500.0, 20.0
OPUS = "claude-opus-5-5"


def _p(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def _report(label, xs, unit, scale):
    p50, p95, p99 = (_p(xs, q) * scale for q in (0.5, 0.95, 0.99))
    print(f"\n{label}: p50 {p50:.1f} {unit}, p95 {p95:.1f} {unit}, p99 {p99:.1f} {unit}")
    return p95


@pytest.fixture(scope="module")
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from psycopg_pool import ConnectionPool
    with scratch_dsn("cc_bperf") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True), ("bob", "viewer", True)])
            store.set_grant(c, "bob", "ns_default", "read", "alice")
            tok = ws.create_token(c, "ws_default", "bob", "perf", 30, None, actor="bob")["token"]
            with c.cursor() as cur:
                cur.executemany("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
                                   VALUES (%s, 'ns_default', 'tool', %s, '', 'alice')""",
                                [(f"asset_{i:016x}", f"tool_{i}") for i in range(1000)])
            wids = [ws.create_workspace(c, f"Team {i}", "", [], None, [], [], False, "alice") for i in range(20)]
            for w in wids:
                cs.put_budget(c, w, "1000.00", 80, "block", "alice")
            cs.put_budget(c, "ws_default", "1000.00", 80, "warn", "alice")
            c.commit()
        pool = ConnectionPool(dsn, min_size=2, max_size=4, open=True)
        try:
            yield {"pool": pool, "token": tok, "workspaces": wids}
        finally:
            pool.close()


def _book_with_200_budgets(now: float) -> bsync.BudgetSync:
    s = bsync.BudgetSync(None, "rep_perf")
    period = bsync.periods_for(now)[0]
    names = [f"ws_{i:016x}" for i in range(200)]
    assert s.book.load({"fail": "open", "budgets": [{"workspace": w, "limit_usd": "500.00", "warn_pct": 80,
                                                     "enforce": "block"} for w in names]}) == {"ok": True,
                                                                                               "count": 200}
    assert s.book.set_shared({"periods": [period], "totals": [{"workspace": w, "period": period, "micros": 1000}
                                                              for w in names]}, now)["ok"]
    return s


def test_proxy_budget_step_book_warm():
    now = time.time()
    s = _book_with_200_budgets(now)
    ws_id = "ws_0000000000000064"
    times = []
    for i in range(5500):
        t0 = time.perf_counter()
        v = s.check(ws_id, now)
        if i >= 500:
            times.append(time.perf_counter() - t0)
    assert v["reason"] == "within"
    p95 = _report("proxy budget step (check through the wrapper, 200 budgets, warm)", times, "us", 1e6)
    if GATE:
        assert p95 <= STEP_P95_US, p95


class _Healthy:
    def healthy(self):
        return True


def test_combined_warm_governance(world):
    pool = world["pool"]
    resolver = identity.WorkspaceTokenResolver(pool, mode="shared")
    ta = tool_access.ToolAccess(pool, None, mode="shared")
    ta.policy._listener = ta.facts._listener = _Healthy()
    now = time.time()
    budgets = _book_with_200_budgets(now)
    assert budgets.book.load({"fail": "open", "budgets": [{"workspace": "ws_default", "limit_usd": "500.00"}]})["ok"]
    assert budgets.book.set_shared({"periods": bsync.periods_for(now), "totals": []}, now)["ok"]
    headers = {"x-api-key": world["token"], "content-type": "application/json"}
    fields = {"tools": [{"name": f"tool_{i * 7}", "input_schema": {"type": "object"}} for i in range(45)]
              + [{"name": f"free_{i}", "input_schema": {"type": "object"}} for i in range(5)]}
    times = []
    try:
        assert resolver.listener.wait_healthy(10)
        for i in range(2200):
            t0 = time.perf_counter()
            ident = resolver.resolve(headers, "127.0.0.1")
            out = ta.gate(ident, "anthropic_messages").filter(fields)
            v = budgets.check(ident.workspace, now)
            if i >= 200:
                times.append(time.perf_counter() - t0)
        assert isinstance(ident, identity.Identity) and out["ok"] is True and v["reason"] == "within"
    finally:
        resolver.close()
        ta.close()
    p95 = _report("combined warm governance (identify hit + tool filter of 50 + budget check)", times, "us", 1e6)
    if GATE:
        assert p95 <= GOVERNANCE_P95_US, p95


def test_sync_round_trip_20_workspaces_2_replicas(world):
    pool, wids = world["pool"], world["workspaces"]
    other = bsync.BudgetSync(pool, "rep_other")
    for w in wids:
        other.charge(w, OPUS, {"input_tokens": 10, "output_tokens": 1})
    assert other.sync_once()
    s = bsync.BudgetSync(pool, "rep_perf")
    times = []
    for i in range(550):
        for w in wids:
            s.charge(w, OPUS, {"input_tokens": 10, "output_tokens": 1})
        t0 = time.perf_counter()
        assert s.sync_once()
        if i >= 50:
            times.append(time.perf_counter() - t0)
    with pool.connection() as c:
        rows = c.execute("SELECT COUNT(*) FROM cc_budget_ledger WHERE workspace_id = ANY(%s)", (wids,)).fetchone()[0]
    assert rows == 40
    p95 = _report("counter sync round trip (20 workspaces x 2 replica rows)", times, "ms", 1e3)
    if GATE:
        assert p95 <= SYNC_P95_MS, p95
