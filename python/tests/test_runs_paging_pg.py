"""Run pagination against a real Postgres (scratch database, never ccdb): every run appears exactly once across pages,
in a stable order, for sort=recent and sort=cost (distinct and tied keys), and the namespace scope still applies."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def _page_all(db, since, sort, size, **extra):
    seen, off = [], 0
    while True:
        rows = db.query_runs(since, size, sort, "", offset=off, **extra)
        seen.append([r["run_id"] for r in rows])
        if len(rows) < size:
            return seen
        off += size


def test_pages_cover_every_run_once_in_a_stable_order():
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    ids = [str(uuid.uuid4()) for _ in range(7)]
    with scratch_dsn("cc_pg") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            with c.transaction():
                store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T')")
            c.execute("INSERT INTO cc_catalogs (catalog_id, org_id, name) VALUES ('cat_t', 'org_t', 'T')")
            c.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name) VALUES ('ns_a', 'cat_t', 'A')")
            for i, rid in enumerate(ids):
                # runs 0-3 share one start time and stored cost (ties); 4-6 are distinct
                started = now - timedelta(hours=2) if i < 4 else now - timedelta(minutes=10 * (i + 1))
                stored = 1.0 if i < 4 else 0.1 * i
                c.execute("INSERT INTO cc_runs (run_id, model, started_at, ended_at, requests, cost_usd) VALUES (%s,'claude-sonnet-5-5',%s,%s,1,%s)",
                          (rid, started, started + timedelta(minutes=1), stored))
                # the recomputed cost deliberately disagrees with the stored cache
                c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id, request_id, created_at)"
                          " VALUES ('ag','claude-sonnet-5-5',%s,10,%s,%s,%s)", (1000 * (7 - i) ** 3, rid, str(uuid.uuid4()), now))
            scoped = ids[:3]
            for rid in scoped:
                c.execute("INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by) VALUES (%s, 'ns_a', 'test')", (rid,))

        class Pool:
            def connection(self):
                return psycopg.connect(dsn)
        db = server._DashboardDB.__new__(server._DashboardDB)
        db._pool = Pool()
        since = now - timedelta(hours=24)
        for sort in ("recent", "cost"):
            pages = _page_all(db, since, sort, 3)
            flat = [r for p in pages for r in p]
            assert sorted(flat) == sorted(ids), (sort, pages)  # each run exactly once
            assert [len(p) for p in pages] == [3, 3, 1]
            assert flat == [r for p in _page_all(db, since, sort, 3) for r in p]  # stable on a re-read
            one = [r["run_id"] for r in db.query_runs(since, 7, sort, "", offset=0)]
            assert one == flat  # page boundaries do not change the order
            # the namespace scope applies to every page
            sc = [r for p in _page_all(db, since, sort, 2, namespaces=["ns_a"]) for r in p]
            assert sorted(sc) == sorted(scoped), sort
            un = [r for p in _page_all(db, since, sort, 2, namespaces=["ns_unassigned"]) for r in p]
            assert sorted(un) == sorted(ids[3:]), sort
