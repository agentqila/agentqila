"""Server cost of Account › Cost (slice 4 spec 9), on a scratch Postgres on loopback (never ccdb): 20 workspaces,
2,000 root runs (100 per workspace, every tenth with no workspace row: ws_default), 100,000 usage rows over 30 days
(2% unattributed), 10 budgets, shared mode. `GET /api/account/cost?window=30d` as an org admin: 5 warm-up calls,
then 50 timed calls through FastAPI's TestClient. Prints p50 / p95; asserts the target (p95 <= 1.5 s) only with
CC_PERF_GATES=1 (or CC_PERF_GATE=1): a target until a baseline is recorded. A miss is recorded as a decision
(a daily rollup table, additive), not a cut in what the page shows."""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = [pytest.mark.perf, requires_postgres]
fastapi = pytest.importorskip("fastapi")

from _dash import auth, make_user, remote_client  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import cost_store as cs  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402

GATE = os.environ.get("CC_PERF_GATES") == "1" or os.environ.get("CC_PERF_GATE") == "1"
WORKSPACES, RUNS, USAGE, DAYS = 20, 2_000, 100_000, 30
WARM, CALLS = 5, 50
TARGET_S = 1.5
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5")


def _p(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def test_account_cost_30d_p95(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_cost_perf") as dsn:
        now = datetime.now(timezone.utc)
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        admin = make_user(app, Role.ADMIN)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(admin.name, Role.ADMIN, True)], complete=False)
            wss = [wstore.create_workspace(conn, f"Team {i:02d}", "", [], None, [], [], False, "setup")
                   for i in range(WORKSPACES)]
            runs, attrib = [], []
            for i in range(RUNS):
                rid = str(uuid.uuid4())
                started = now - timedelta(days=DAYS - 1) + timedelta(seconds=i * (DAYS - 2) * 86400 // RUNS)
                runs.append((rid, started, started + timedelta(minutes=30), (i % 7) * 0.01))
                if i % 10:
                    attrib.append((rid, wss[i % WORKSPACES], f"user{i % 40}"))
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests,
                                   compression_usd_saved) VALUES (%s, 't', 'claude-opus-5-5', %s, %s, 1, %s)""",
                                runs)
            for rid, wid, who in attrib:
                wstore.attribute_run(conn, {"run_id": rid, "workspace": wid, "principal": who})
            usage = []
            per_run = USAGE // RUNS
            for i in range(USAGE):
                run = runs[i // per_run % RUNS]
                t = run[1] + timedelta(seconds=(i % per_run) * 30)
                rid = None if i % 50 == 0 else run[0]
                usage.append((t, MODELS[i % 3], 10 + i % 90, 0 if i % per_run == 0 else 20_000, 400, 120, rid,
                              None if rid is None else i % per_run + 1, str(uuid.uuid4())))
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens,
                                   cache_read_tokens, cache_write_tokens, output_tokens, run_id, turn_seq,
                                   request_id) VALUES (%s, 'agent', %s, %s, %s, %s, %s, %s, %s, %s)""", usage)
            for wid in wss[:10]:
                cs.put_budget(conn, wid, "1000", 80, "block", "setup")
            conn.execute("ANALYZE")
            conn.commit()
        c = remote_client(app)
        h = auth(admin.token)
        times = []
        for i in range(WARM + CALLS):
            t0 = time.perf_counter()
            r = c.get("/api/account/cost?window=30d", headers=h)
            dt = time.perf_counter() - t0
            assert r.status_code == 200, r.text
            if i >= WARM:
                times.append(dt)
        body = r.json()
        assert len(body["workspaces"]) == WORKSPACES + 1  # ws_default too
        assert sum(w["requests"] for w in body["workspaces"]) + body["unattributed"]["requests"] == USAGE
        p50, p95 = _p(times, 0.5), _p(times, 0.95)
        print(f"\nGET /api/account/cost?window=30d ({WORKSPACES} workspaces, {RUNS} runs, {USAGE} usage rows): "
              f"p50 {p50 * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms (target p95 <= {TARGET_S * 1000:.0f} ms)")
        if GATE:
            assert p95 <= TARGET_S
