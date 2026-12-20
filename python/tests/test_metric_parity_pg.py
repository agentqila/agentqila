"""Shared metric definitions (cc_observe::metric_defs): the Overview, the Control Tower, the Cost view and the
application usage view give the same answer for runs, failed runs, blocked, requests and spend in one window.

Seeded on a scratch Postgres: top-level runs with a sub-agent run (errors and blocked steps in the child), a run with no
cc_run_workspaces row (counts under ws_default in local mode), a run before the window, usage rows of every run and
usage with no run. The one tolerated delta is asserted explicitly: the Control Tower's spend is the budget month, the
other views' is the chosen window, so the test reads the Cost view at the month start for that comparison."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytest.importorskip("fastapi")
from context_compiler import application_store as apps, catalog_store as store, cost_store as cs, metric_defs, monitoring  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

pytestmark = requires_postgres
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def _seed(c):
    now = datetime.now(timezone.utc)
    w = ws.create_workspace(c, "Finance", "", [], None, [], [], False, "alice")
    app = apps.create(c, w, {"name": "Fin app", "client_profile": "codex"}, "setup")["application_id"]
    a, a1, b, d, old = (str(uuid.uuid4()) for _ in range(5))
    #            run, parent, tool_use, started, errors, blocked, requests
    runs = [(a, None, "", now - timedelta(hours=6), 0, 1, 2), (a1, a, "toolu_1", now - timedelta(hours=5), 1, 3, 2),
            (b, None, "", now - timedelta(hours=4), 1, 2, 1), (d, None, "", now - timedelta(hours=3), 0, 1, 1),
            (old, None, "", now - timedelta(days=40), 1, 9, 1)]
    for rid, parent, tid, started, errors, blocked, n in runs:
        c.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, model, started_at, ended_at, requests,
                     errors, blocked, cost_usd) VALUES (%s, %s, %s, 't', %s, %s, %s, %s, %s, %s, 0.01)""",
                  (rid, parent, tid, OPUS, started, started + timedelta(minutes=10), n, errors, blocked))
    ws.attribute_run(c, {"run_id": a, "workspace": w, "principal": "alice"})
    ws.attribute_run(c, {"run_id": b, "workspace": w, "principal": "alice"})
    for rid in (a, b):
        apps.attribute_run(c, rid, {"application_id": app, "workspace_id": w, "version": 1, "config": {}, "agents": {}})
    rows = [(now - timedelta(hours=6), a, OPUS), (now - timedelta(hours=6, minutes=-1), a, OPUS),
            (now - timedelta(hours=5), a1, SONNET), (now - timedelta(hours=5, minutes=-1), a1, SONNET),
            (now - timedelta(hours=4), b, OPUS), (now - timedelta(hours=3), d, OPUS),
            (now - timedelta(hours=2), None, OPUS), (now - timedelta(hours=2, minutes=-1), None, OPUS),
            (now - timedelta(days=40), old, OPUS)]
    with c.cursor() as cur:
        cur.executemany("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                           cache_write_tokens, output_tokens, run_id, turn_seq, request_id)
                           VALUES (%s, 'agent', %s, 1000, 0, 500, 200, %s, 1, %s)""",
                        [(t, m, run, str(uuid.uuid4())) for t, run, m in rows])
    c.commit()
    return w, app, now - timedelta(days=30), now


@pytest.fixture
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_parity") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
            w, app, since, now = _seed(c)
        yield dsn, w, app, since, now


def test_overview_control_tower_cost_and_applications_agree(world):
    import psycopg
    dsn, w, app, since, now = world
    db = srv._DashboardDB(dsn)
    ov = db.query_overview(since)
    with psycopg.connect(dsn) as c:
        ct = monitoring.gather(c, [w, "ws_default"], [app], "30d", now=now.timestamp(), local=True)
        cost = cs.workspace_spend(c, since)
        month = cs.workspace_spend(c, datetime(now.year, now.month, 1, tzinfo=timezone.utc))
        used = apps.usage(c, w, since)
    rows = ct["workspaces"]
    # runs: top-level runs that started in the window (the run before the window and the sub-agent run do not count)
    assert ov["runs"]["count"] == sum(r["runs"] for r in rows.values()) == 3
    assert rows[w]["runs"] == 2 and rows["ws_default"]["runs"] == 1, "a run with no attribution row is ws_default"
    assert used[app]["runs"] == 2
    # failed runs: the run or one of its sub-agents errored (A through its child, B)
    assert ov["safety"]["failed_runs"] == sum(r["failed"] for r in rows.values()) == 2
    # blocked: every blocked call of the families of those runs, sub-agents included
    assert ov["safety"]["blocked"] == sum(r["denied"] for r in rows.values()) == 1 + 3 + 2 + 1
    # requests and spend: priced usage in the window; the Overview also holds the unattributed rows
    cost_requests = sum(int(s["requests"]) for k, s in cost.items())
    assert ov["spend"]["requests"] == cost_requests == 8
    assert ov["spend"]["in_runs_requests"] + ov["spend"]["unattributed_requests"] == cost_requests
    assert abs(ov["spend"]["cost"] - sum(s["cost_usd"] for s in cost.values())) < 1e-9
    assert int(cost[""]["requests"]) == ov["spend"]["unattributed_requests"] == 2
    # application usage: its families' priced usage (A + its sub-agent + B), the Cost view's pricing
    assert used[app]["requests"] == 5
    assert abs(used[app]["cost_usd"] - cost[w]["cost_usd"]) < 1e-9
    # Control Tower spend: the priced usage of the budget month (not the ledger, which is empty here)
    for wid in (w, "ws_default"):
        assert rows[wid]["spent_micros"] == round(month[wid]["cost_usd"] * 1_000_000) > 0
        assert rows[wid]["metered_micros"] == 0


def test_every_view_labels_its_figures_from_the_rust_definitions(world):
    dsn, w, app, since, now = world
    ov = srv._DashboardDB(dsn).query_overview(since)
    d = ov["definitions"]
    assert d["runs"] == metric_defs.definition("runs") and d["runs"]["label"] == "runs (top-level)"
    assert d["blocked"]["label"] == "blocked requests (all agents)" and d["blocked"]["includes_children"]
    assert d["spend"]["unit"] == "usd" and d["spend"]["anchor"] == "usage_created_at"
    import psycopg
    with psycopg.connect(dsn) as c:
        fig = monitoring._figures(list(monitoring.gather(c, [w], [], "30d", now=now.timestamp(), local=True)["workspaces"].values()), [])
    assert fig["definitions"]["spend"] == d["spend"] and fig["definitions"]["budget_metered"]["unit"] == "budget_usd"
