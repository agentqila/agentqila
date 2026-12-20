"""Every cost and count figure adds up, from cc_llm_usage alone (context_compiler.spend / cc_rules::spend), against a
scratch Postgres: a family of > 5000 usage rows and > 200 run spans, so no 5000-row or 200-span cap can hide a
row. Needs CC_TEST_POSTGRES_DSN (a scratch database is created and dropped)."""
from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytest.importorskip("fastapi")
pytestmark = requires_postgres

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
N_ROWS = 5400
N_SPANS = 230


def _row_cost(model, inp, cr, cw, cw1h, out):
    from context_compiler.llm_usage import cost_of
    from context_compiler.cost_tracker import price_known
    return cost_of(model, inp, out, cr, cw, cw1h)["cost"] if price_known(model) else 0.0


def _seed(dsn):
    """Root R (+ 3 subagents, every row lifetime), root R2 (half its rows before the 24 h window), unattributed
    rows, an unpriced row. cc_runs.cost_usd / cache_misses hold deliberately wrong values: nothing may read them."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1).close()  # the full schema
    rnd = random.Random(7)
    now = datetime.now(timezone.utc)
    root, root2 = str(uuid.uuid4()), str(uuid.uuid4())
    kids = [str(uuid.uuid4()) for _ in range(3)]
    spans = [str(uuid.uuid4()) for _ in range(N_SPANS)]
    rows = []  # (created_at, run_id, span_id, model, inp, cr, cw, cw1h, out, turn)
    t = now - timedelta(hours=20)
    for i in range(N_ROWS):
        run = root if i % 4 else kids[i % 3]
        model = SONNET if run != root else (OPUS if i % 50 else SONNET)
        t += timedelta(seconds=rnd.choice((1, 3, 10, 400, 4000)) if i % 97 == 0 else 2)
        kind = rnd.random()
        if kind < 0.05:      # rewrote the cache: a miss when warm
            inp, cr, cw, cw1h = 5, 0, 60_000, rnd.choice((0, 60_000))
        elif kind < 0.06:    # errored: no tokens
            inp, cr, cw, cw1h = 0, 0, 0, 0
        else:
            inp, cr, cw, cw1h = 3, 50_000 + i, 800, rnd.choice((0, 800))
        rows.append((t, run, spans[i % N_SPANS], model, inp, cr, cw, cw1h, 0 if kind < 0.06 and inp == 0 else 120,
                     1 + i // 90))
    for i in range(40):  # root2: 20 rows 30 h ago (outside the 24 h window), 20 rows 2 h ago
        ts = now - timedelta(hours=30 if i < 20 else 2, seconds=-i)
        rows.append((ts, root2, None, OPUS, 4, 0 if i in (5, 25) else 70_000, 900, 900, 50, 1 + i // 10))
    rows.append((now - timedelta(hours=3), root2, None, "", 10, 0, 0, 0, 10, 4))  # unpriced
    for i in range(30):  # unattributed
        rows.append((now - timedelta(hours=1, seconds=i), None, None, OPUS, 100, 0, 2000, 0, 30, None))
    with psycopg.connect(dsn) as conn:
        for rid, parent, tid in [(root, None, ""), (root2, None, "")] + [(k, root, f"toolu_{k[:6]}") for k in kids]:
            conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, model, started_at,
                            ended_at, requests, cost_usd, cache_misses, miss_cost_usd)
                            VALUES (%s, %s, %s, 't', %s, %s, %s, 1, 999.0, 77, 55.0)""",
                         (rid, parent, tid, OPUS, now - timedelta(hours=31), now - timedelta(minutes=1)))
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, call_count)
                               VALUES (%s, 'agent', %s, %s, 1)""",
                            [(s, now - timedelta(hours=21), now - timedelta(minutes=1)) for s in spans])
            cur.executemany("""INSERT INTO cc_llm_usage (created_at, agent_id, span_id, model, input_tokens,
                               cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, output_tokens, run_id,
                               turn_seq, request_id) VALUES (%s, 'agent', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                            [(ts, sid, m, a, b, c, d, e, run, turn, str(uuid.uuid4()))
                             for ts, run, sid, m, a, b, c, d, e, turn in rows])
        conn.commit()
    return root, root2, rows, now


def _cents(x):
    return round(float(x) + 1e-9, 2)


def test_every_figure_adds_up_from_the_usage_rows(monkeypatch):
    from context_compiler import spend as sp
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    from _dash import auth, make_user, remote_client
    with scratch_dsn("cc_cost") as dsn:
        root, root2, rows, now = _seed(dsn)
        db = server._DashboardDB(dsn)
        try:
            since = now - timedelta(hours=24)
            run = db.query_run(root)
            tl = db.query_run_timeline(root)
            reqs = db.query_run_requests(root)
            agents = db.query_run_agents(root)
            listed = {r["run_id"]: r for r in db.query_runs(since, 1000, "recent")}
            ov = db.query_overview(since)
            monkeypatch.setattr(server, "_get_db", lambda d: db)
            monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
            app = server.create_app("")
            v = make_user(app, Role.VIEWER)
            fin = remote_client(app).get("/api/agent-analytics?hours=24", headers=auth(v.token)).json()
            from context_compiler.runs_reprice import reprice
            import psycopg
            dry = reprice(lambda: psycopg.connect(dsn), apply=False, out=lambda s: None)
            done = reprice(lambda: psycopg.connect(dsn), apply=True, out=lambda s: None)
            again = reprice(lambda: psycopg.connect(dsn), apply=False, out=lambda s: None)
        finally:
            db._pool.close()

    fam = [r for r in rows if r[1] is not None and r[1] != root2]
    assert len(fam) > 5000
    expected = sum(_row_cost(m, a, b, c, d, e) for _t, _r, _s, m, a, b, c, d, e, _turn in fam)
    # the rule in Rust, in memory, over the rows in time order
    flags = sp.row_misses([{"run_id": r[1], "model": r[3], "t": r[0].timestamp(), "input_tokens": r[4],
                            "cache_read_tokens": r[5], "cache_write_tokens": r[6], "cache_write_1h_tokens": r[7]}
                           for r in sorted(fam, key=lambda r: r[0])])
    misses = sum(flags)
    assert misses > 0

    # lifetime: run header = timeline turns = LLM-calls panel total = Agent Map = Runs list, to the cent
    header = run["run"]["total_cost_usd"]
    assert _cents(header) == _cents(expected)
    assert _cents(sum(t["cost_usd"] for t in tl["turns"])) == _cents(header)
    assert _cents(sum(t["cost_usd"] for t in run["turns"])) == _cents(header)
    assert _cents(reqs["totals"]["cost_usd"]) == _cents(header)
    assert reqs["usage_total"] == len(fam) and reqs["usage_rows"] == 5000  # a capped list says N of M
    assert _cents(sum(a["cost_usd"] for a in agents["agents"])) == _cents(header)
    assert _cents(listed[root]["total_cost_usd"]) == _cents(header)
    assert run["run"]["cost_usd"] != 999.0  # the stored cache is not shown
    # misses: one number everywhere, equal to the in-memory rule
    assert run["run"]["total_cache_misses"] == listed[root]["total_cache_misses"] == misses
    assert sum(a["cache_misses"] for a in agents["agents"]) == misses
    assert sum(t.get("cache_misses", 0) for t in tl["turns"]) == misses
    assert reqs["totals"]["cache_misses"] == misses
    assert {m["model"] for m in run["run"]["total_models_used"]} == {OPUS, SONNET}

    # window: Overview Spend = Σ runs in window + unattributed
    in_window = [r for r in rows if r[0] >= since]
    exp_window = sum(_row_cost(m, a, b, c, d, e) for _t, _r, _s, m, a, b, c, d, e, _turn in in_window)
    spend = ov["spend"]
    assert _cents(spend["cost"]) == _cents(exp_window)
    assert _cents(spend["in_runs_usd"] + spend["unattributed_usd"]) == _cents(spend["cost"])
    assert _cents(sum(r["window_cost_usd"] for r in listed.values()) + ov["unattributed"]["cost_usd"]) == _cents(spend["cost"])
    assert spend["requests"] == len(in_window) and spend["unpriced_requests"] == 1
    # root2 lifetime > in window (its first 20 rows are older than the window)
    assert listed[root2]["total_cost_usd"] > listed[root2]["window_cost_usd"] > 0
    assert ov["cache"]["misses"] == sum(r["window_cache_misses"] for r in listed.values())
    # FinSecOps / Agent Analytics LLM cost = Overview Spend (no 200-span cap)
    assert _cents(fin["totals"]["llm_cost"]) == _cents(spend["cost"])
    assert fin["totals"]["llm_calls"] == spend["requests"]

    # reprice: dry run writes nothing, apply fixes every cached run, and is idempotent
    assert dry["changed"] == 5 and not dry["applied"]
    assert done["changed"] == 5 and again["changed"] == 0
