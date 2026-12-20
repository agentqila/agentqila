"""The run-ETA aggregate queries (run_eta.history_rows / live_rows / one_rows) on a scratch Postgres database:
per-run request times, the last latency, the live window, and the shared-mode run-set scope."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, run_eta

pytestmark = requires_postgres


@pytest.fixture
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    ids = {k: str(uuid.uuid4()) for k in ("old", "live", "child", "nousage")}
    with scratch_dsn("cc_eta") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)

            def run(key, parent, start, end, origin="subagent", agent="general-purpose"):
                c.execute("INSERT INTO cc_runs (run_id, parent_run_id, client, origin, agent_type, agent_name, model,"
                          " started_at, ended_at, requests, cost_usd) VALUES (%s, %s, 'claude_code', %s, %s, 'nm', 'm',"
                          " %s, %s, 3, 0.25)", (ids[key], ids.get(parent), origin, agent, start, end))

            def usage(key, at, latency):
                c.execute("INSERT INTO cc_llm_usage (created_at, run_id, model, latency_ms) VALUES (%s, %s, 'm', %s)",
                          (at, ids[key], latency))
            run("old", None, now - timedelta(days=2), now - timedelta(days=2) + timedelta(seconds=40))
            for i, s in enumerate((0, 10, 40)):
                usage("old", now - timedelta(days=2) + timedelta(seconds=s), 1500 + i)
            run("live", None, now - timedelta(seconds=60), now - timedelta(seconds=5), origin="human", agent="")
            usage("live", now - timedelta(seconds=60), 900)
            usage("live", now - timedelta(seconds=5), 700)
            run("child", "live", now - timedelta(seconds=30), now - timedelta(seconds=8))
            usage("child", now - timedelta(seconds=30), 100)
            run("nousage", None, now - timedelta(seconds=30), now - timedelta(seconds=2))
            c.commit()
        yield d, ids


def _conn(d):
    import psycopg
    return psycopg.connect(d)


def test_history_has_request_times_and_the_last_latency(world):
    d, ids = world
    with _conn(d) as c:
        rows = {r["run_id"]: r for r in run_eta.history_rows(c)}
    old = rows[ids["old"]]
    assert [round(t - old["ts"][0]) for t in old["ts"]] == [0, 10, 40]
    assert old["last_latency_s"] == pytest.approx(1.502)
    assert old["origin"] == "subagent" and old["agent_type"] == "general-purpose" and old["name"] == "nm"
    assert old["requests"] == 3 and old["cost_usd"] == pytest.approx(0.25)
    assert ids["nousage"] not in rows, "a run with no request rows has nothing to time"


def test_live_rows_are_the_recently_active_runs(world):
    d, ids = world
    with _conn(d) as c:
        got = {r["run_id"] for r in run_eta.live_rows(c, window_s=300)}
        assert got == {ids["live"], ids["child"]}
        one = {r["run_id"]: r for r in run_eta.one_rows(c, ids["live"])}
    assert set(one) == {ids["live"], ids["child"]} and one[ids["child"]]["parent_run_id"] == ids["live"]
    assert len(one[ids["live"]]["ts"]) == 2


def test_shared_mode_keeps_only_the_callers_run_set(world):
    d, ids = world
    mine = {"workspace": "ws_default", "namespaces": [store.NS_UNASSIGNED] if hasattr(store, "NS_UNASSIGNED") else ["ns_unassigned"]}
    with _conn(d) as c:
        assert {r["run_id"] for r in run_eta.live_rows(c, mine)} == {ids["live"], ids["child"]}, "a child counts through its parent"
        assert run_eta.live_rows(c, {"workspace": "ws_elsewhere", "namespaces": mine["namespaces"]}) == []
        assert run_eta.history_rows(c, {"workspace": "ws_default", "namespaces": []}) == []
