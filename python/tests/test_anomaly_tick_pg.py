"""The detector tick (I-4) on seeded synthetic usage rows in a scratch Postgres database: opens an incident for a
cache-miss burst, notifies once, is idempotent across ticks and replicas, closes a recovered one without a notice, fails
safe, never writes outside the incident tables and tells the truth about history. No live data."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import anomaly_tick as tick, incident_store as st
from context_compiler.metrics.postgres import SCHEMA_SQL

core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "baseline_lifecycle"):
    pytest.skip("core built before the incident lifecycle", allow_module_level=True)

SEED = """
insert into cc_llm_usage (created_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, latency_ms)
select date_trunc('hour', now()) - h * interval '1 hour' + i * interval '1 minute', 1000, 9000,
       case when h between %(lo)s and %(hi)s then 6000 else 100 + (h %% 5) * 10 end, 500, 800 + (h %% 7) * 5
from generate_series(0, 16 * 24) h, generate_series(0, 19) i
"""


def _conn(dsn):
    import psycopg
    return psycopg.connect(dsn)


@pytest.fixture()
def seeded():
    import psycopg
    with scratch_dsn("cc_tick") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(SEED, {"lo": 2, "hi": 5})
        yield dsn


class Collect:
    def __init__(self):
        self.notices = []

    def __call__(self, n):
        self.notices.append(n)


def test_switch_and_interval_defaults():
    assert tick.enabled({}) is False and tick.enabled({"CC_ANOMALY": "off"}) is False
    assert tick.enabled({"CC_ANOMALY": "on"}) is True and tick.enabled({"CC_ANOMALY": " ON "}) is True
    assert tick.interval_s({}) == 300.0 and tick.interval_s({"CC_ANOMALY_INTERVAL_S": "x"}) == 300.0
    assert tick.interval_s({"CC_ANOMALY_INTERVAL_S": "1"}) == 30.0  # clamped


@requires_postgres
def test_a_burst_opens_one_incident_notified_once_and_ticks_are_idempotent(seeded):
    c = _conn(seeded)
    got = Collect()
    now = int(time.time())
    r = tick.run_once(c, now, got)
    assert r["series"] >= 4
    miss = [n for n in got.notices if "Cache-miss" in n["title"]]
    assert len(miss) == 1 and miss[0]["kind"] == "opened", got.notices
    before = len(got.notices)
    r2 = tick.run_once(c, now + 60, got)
    assert r2["notices"] == 0 and len(got.notices) == before  # the same detections every tick, nothing new
    inc = [i for i in st.list_incidents(c) if i["series"] == "cache_miss_rate"]
    assert len(inc) == 1 and inc[0]["status"] == "open" and inc[0]["summary"]["observed"] > 0.2
    assert inc[0]["summary"]["baseline"] < 0.05
    c.close()


@requires_postgres
def test_two_replicas_ticking_together_notify_once(seeded):
    got = Collect()
    now = int(time.time())
    barrier = threading.Barrier(2)
    errors = []

    def replica():
        try:
            c = _conn(seeded)
            barrier.wait()
            tick.run_once(c, now, got)
            c.close()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=replica) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert not errors, errors
    c = _conn(seeded)
    per_series = {}
    for i in st.list_incidents(c):
        per_series[i["series"]] = per_series.get(i["series"], 0) + 1
    assert all(n == 1 for n in per_series.values()), per_series
    opened = [n for n in got.notices if n["kind"] == "opened"]
    assert len(opened) == len(per_series)  # one notice per incident across both replicas
    c.close()


@requires_postgres
def test_a_recovered_burst_is_closed_without_a_notice():
    import psycopg
    with scratch_dsn("cc_tick2") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c0:
            c0.execute(SCHEMA_SQL)
            c0.execute(SEED, {"lo": 12, "hi": 15})  # the burst ended 12 hours ago: 11 normal hours since
        c = _conn(dsn)
        got = Collect()
        r = tick.run_once(c, int(time.time()), got)
        assert r["resolved"] >= 1 and got.notices == []
        inc = [i for i in st.list_incidents(c) if i["series"] == "cache_miss_rate"]
        assert len(inc) == 1 and inc[0]["status"] == "resolved" and inc[0]["auto_resolved"] is True
        c.close()


@requires_postgres
def test_the_tick_writes_only_the_incident_tables(seeded):
    c = _conn(seeded)
    tables = [r[0] for r in c.execute("select tablename from pg_tables where schemaname = current_schema() and tablename like 'cc\\_%'").fetchall()]
    c.rollback()
    mine = {"cc_anomalies", "cc_incidents", "cc_incident_events", "cc_incident_links"}

    def counts():
        out = {}
        for t in tables:
            out[t] = c.execute(f"select count(*) from {t}").fetchone()[0]
        c.rollback()
        return out
    before = counts()
    tick.run_once(c, int(time.time()), Collect())
    after = counts()
    assert {t for t in tables if before[t] != after[t]} <= mine
    c.close()


@requires_postgres
def test_history_days_says_what_is_missing(seeded):
    c = _conn(seeded)
    h = tick.history_days(c)
    assert h["cache_miss_rate"]["enough"] is True and h["cache_miss_rate"]["history_days"] > 15
    assert h["cost_per_run"]["enough"] is False and h["cost_per_run"]["unit"] == "runs"
    assert h["tool_error_rate"]["enough"] is False and h["tool_error_rate"]["history_days"] == 0.0  # no such rows / table
    c.close()


def test_the_ticker_fails_safe_and_logs_once_per_type(caplog):
    class Boom:
        read_only = False

        @contextmanager
        def incident_connection(self):
            raise ValueError("secret detail must not be logged")
            yield

    t = tick.AnomalyTicker(lambda: Boom(), env={"CC_ANOMALY": "on"})
    with caplog.at_level("WARNING", logger="context_compiler.anomaly_tick"):
        t.tick()
        t.tick()
    msgs = [r.getMessage() for r in caplog.records if "anomaly tick failed" in r.getMessage()]
    assert len(msgs) == 1 and "ValueError" in msgs[0] and "secret" not in msgs[0]
    s = t.state()
    assert s["last_error"] == "ValueError" and s["ticks"] == 2 and s["last_ok_at"] is None
    t2 = tick.AnomalyTicker(lambda: None, env={})
    t2.tick()
    assert t2.state()["last_error"] == "RuntimeError"


# ---- per workspace: each workspace's own runs, its own incidents, the feature gate resolved per workspace ----
SEED_WS = """
insert into cc_llm_usage (created_at, run_id, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, latency_ms)
select date_trunc('hour', now()) - h * interval '1 hour' + i * interval '1 minute', %(run)s::uuid, 1000, 9000,
       case when %(burst)s and h between 2 and 5 then 6000 else 100 + (h %% 5) * 10 end, 500, 800 + (h %% 7) * 5
from generate_series(0, 16 * 24) h, generate_series(0, 19) i
"""
RUN_A, RUN_B, RUN_C = ("00000000-0000-0000-0000-00000000000%d" % i for i in (1, 2, 3))


@pytest.fixture()
def multi():
    """ws_default (unattributed usage, a burst), w_a (a burst), w_b (a burst), w_c (flat)."""
    import psycopg
    from context_compiler import catalog, catalog_store
    with scratch_dsn("cc_test_tickws") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            catalog_store.ensure_schema(c)
            c.execute("ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS run_id UUID")
            c.execute(SEED, {"lo": 2, "hi": 5})
            for ws, run, burst in (("w_a", RUN_A, True), ("w_b", RUN_B, True), ("w_c", RUN_C, False)):
                c.execute("insert into cc_workspaces (workspace_id, org_id, name) values (%s, %s, %s)", (ws, catalog.ORG_DEFAULT, ws))
                c.execute("insert into cc_runs (run_id) values (%s)", (run,))
                c.execute("insert into cc_run_workspaces (run_id, workspace_id) values (%s, %s)", (run, ws))
                c.execute(SEED_WS, {"run": run, "burst": burst})
        yield dsn


def _incident_workspaces(c):
    c.rollback()
    return sorted({r[0] for r in c.execute("select workspace_id from cc_incidents where series = 'cache_miss_rate'").fetchall()})


@requires_postgres
def test_each_workspace_gets_incidents_from_its_own_runs_only(multi):
    c = _conn(multi)
    got = Collect()
    r = tick.run_once(c, int(time.time()), got)
    assert set(r["workspaces"]) == {"ws_default", "w_a", "w_b", "w_c"} and r["skipped"] == []
    assert _incident_workspaces(c) == ["w_a", "w_b", "ws_default"]  # the flat workspace has none, none is tagged for it
    assert sorted(n["workspace_id"] for n in got.notices if "Cache-miss" in n["title"]) == ["w_a", "w_b", "ws_default"]
    n_before = len(got.notices)
    assert tick.run_once(c, int(time.time()) + 60, got)["notices"] == 0 and len(got.notices) == n_before  # idempotent per workspace
    c.close()


@requires_postgres
def test_a_workspace_with_the_feature_off_is_skipped_only_when_the_org_allows_the_override(multi):
    c = _conn(multi)
    c.execute("""insert into cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, desired, state)
                 values ('r1', 'incident_detector', 'workspace', 'w_b', 'org_default', 'off', 'active')""")
    c.commit()
    r = tick.run_once(c, int(time.time()), Collect())  # not delegated: the workspace row is ignored
    assert "w_b" in r["workspaces"] and r["skipped"] == []
    c.execute("delete from cc_incidents")
    c.execute("delete from cc_anomalies")
    c.execute("""insert into cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, desired, state, plan)
                 values ('r2', 'override:incident_detector', 'org', 'org_default', 'org_default', 'on', 'active',
                         '{"override_at": "workspace"}'::jsonb)""")
    c.commit()
    r = tick.run_once(c, int(time.time()), Collect())
    assert [s["id"] for s in r["skipped"]] == ["w_b"] and "w_b" not in r["workspaces"]
    assert _incident_workspaces(c) == ["w_a", "ws_default"]
    c.close()
