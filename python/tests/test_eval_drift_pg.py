"""Judged-score drift per client, agent and metric (plan 2026-11-07, Task 14). Scratch database; needs
CC_TEST_POSTGRES_DSN. The existing CBE drift cases stay in test_quality_drift_gate.py, unchanged."""
from __future__ import annotations

import contextlib
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_drift as drift

pytestmark = requires_postgres
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)


@contextlib.contextmanager
def world():
    import psycopg
    from context_compiler import runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_evdr") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
        yield dsn


def put(c, client, agent, metric, value, hours_ago, *, ws="ws_a", run="prod-2026-11-08", unscored=False, n=1):
    for i in range(n):
        c.execute("""INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, unscored, judge_model, judge_provider,
                     rubric_id, rubric_version, dataset_id, dataset_version, cost_usd, trace_ref, client, agent, created_at)
                     VALUES (%s,%s,%s,%s,%s,%s,'j','p','r',1,'d','v',0,%s,%s,%s,%s)""",
                  (ws, run, uuid.uuid4().hex, metric, None if unscored else value, unscored, uuid.uuid4().hex, client, agent,
                   NOW - timedelta(hours=hours_ago, minutes=i)))


def seed(c):
    # codex drops from 0.9 to 0.6; claude_code stays at 0.9; both have 25 baseline and 22 recent rows
    for client, recent in (("codex", 0.6), ("claude_code", 0.9)):
        put(c, client, "agent-a", "answer_correctness", 0.9, 48, n=25)
        put(c, client, "agent-a", "answer_correctness", recent, 3, n=22)


def conn_of(dsn):
    import psycopg
    return psycopg.connect(dsn, autocommit=True)


def test_one_alert_for_the_client_that_drifted_with_its_agent_and_metric():
    with world() as dsn, conn_of(dsn) as c:
        seed(c)
        alerts = drift.check(c, now=NOW)
        assert len(alerts) == 1
        a = alerts[0]
        assert (a["source"], a["client"], a["agent_id"], a["metric"], a["workspace_id"]) == ("eval", "codex", "agent-a", "answer_correctness", "ws_a")
        assert a["delta_pct"] == pytest.approx(30.0) and (a["recent_count"], a["baseline_count"]) == (22, 25)
        assert (a["window_minutes"], a["baseline_hours"]) == (24 * 60, 7 * 24)


def test_per_client_counts_partition_the_unfiltered_count_and_the_filter_narrows():
    with world() as dsn, conn_of(dsn) as c:
        seed(c)
        put(c, "", "agent-a", "answer_correctness", 0.5, 3, n=4)  # the unknown client
        total = drift.counts_per_client(c, now=NOW)
        assert total == {"codex": 47, "claude_code": 47, "": 4}
        parts = [drift.counts_per_client(c, now=NOW, clients=[k]) for k in total]
        assert sum(sum(p.values()) for p in parts) == sum(total.values()) == 98
        assert drift.check(c, now=NOW, clients=["claude_code"]) == []
        assert len(drift.check(c, now=NOW, clients=["codex", "claude_code"])) == 1
        assert drift.counts_per_client(c, now=NOW, clients=["nobody"]) == {}, "an unknown token gives nothing, not everything"


def test_unscored_rows_other_runs_and_other_windows_are_ignored():
    with world() as dsn, conn_of(dsn) as c:
        seed(c)
        put(c, "claude_code", "agent-a", "answer_correctness", None, 3, unscored=True, n=40)  # judge failures
        put(c, "claude_code", "agent-a", "answer_correctness", 0.0, 3, run="ev-manual-run", n=40)  # not production
        put(c, "claude_code", "agent-a", "answer_correctness", 0.0, 24 * 30, n=40)  # older than the baseline window
        assert [a["client"] for a in drift.check(c, now=NOW)] == ["codex"]


def test_judge_and_rubric_changes_do_not_create_false_drift():
    with world() as dsn, conn_of(dsn) as c:
        put(c, "codex", "a", "m", .9, 48, n=25)
        put(c, "codex", "a", "m", .3, 3, n=25)
        c.execute("UPDATE cc_eval_scores SET judge_model='new-judge', rubric_version=2 WHERE created_at > %s",
                  (NOW - timedelta(hours=24),))
        assert drift.check(c, now=NOW) == []
        put(c, "codex", "a", "m", .9, 50, n=25)
        c.execute("UPDATE cc_eval_scores SET judge_model='new-judge', rubric_version=2 WHERE created_at < %s",
                  (NOW - timedelta(hours=49),))
        alert, = drift.check(c, now=NOW)
        assert (alert["judge_model"], alert["rubric_version"]) == ("new-judge", 2)


def test_workspaces_are_separate_groups():
    with world() as dsn, conn_of(dsn) as c:
        put(c, "codex", "a", "m", 0.9, 48, ws="ws_a", n=15)
        put(c, "codex", "a", "m", 0.5, 3, ws="ws_b", n=15)  # B's recent rows must not meet A's baseline
        assert drift.check(c, now=NOW) == [], "each side is short of samples within its own workspace"
        put(c, "codex", "a", "m", 0.9, 48, ws="ws_b", n=20)  # now B has 20 baseline and 15 recent rows of its own
        put(c, "codex", "a", "m", 0.5, 3, ws="ws_b", n=5)
        alerts = drift.check(c, now=NOW)
        assert [a["workspace_id"] for a in alerts] == ["ws_b"]


def _alert(**kw):
    base = {"source": "eval", "workspace_id": "ws_a", "client": "codex", "agent_id": "agent-a", "metric": "m", "recent_avg": 0.6,
            "baseline_avg": 0.9, "delta_pct": 30.0, "recent_count": 22, "baseline_count": 25, "window_minutes": 1440, "baseline_hours": 168}
    base.update(kw)
    return base


def test_two_replicas_write_one_row_and_sources_do_not_suppress_each_other():
    from context_compiler.dashboard.server import _DashboardDB
    with world() as dsn:
        replicas = [_DashboardDB(dsn), _DashboardDB(dsn)]
        start, wrote = threading.Barrier(2), []

        def run(db):
            start.wait()
            wrote.append(db.record_quality_alert(_alert()))

        threads = [threading.Thread(target=run, args=(db,)) for db in replicas]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sorted(wrote) == [False, True]
        assert replicas[0].record_quality_alert(_alert()) is False, "same window again"
        assert replicas[1].record_quality_alert(_alert(metric="other")) is True, "another metric"
        assert replicas[1].record_quality_alert(_alert(client="claude_code")) is True, "another client"
        assert replicas[1].record_quality_alert(_alert(workspace_id="ws_b")) is True, "another workspace"
        cbe = {"agent_id": "agent-a", "recent_avg": 0.5, "baseline_avg": 0.8, "delta_pct": 37.5, "recent_count": 10,
               "baseline_count": 10, "window_minutes": 60, "baseline_hours": 24}
        assert replicas[0].record_quality_alert(dict(cbe)) is True, "an eval alert does not suppress the CBE alert for the agent"
        assert replicas[1].record_quality_alert(dict(cbe)) is False
        rows = replicas[0].query_quality_alerts(limit=50)
        assert sorted(r["source"] for r in rows) == ["cbe", "eval", "eval", "eval", "eval"]
        assert {r["client"] for r in rows if r["source"] == "cbe"} == {""}


def test_check_eval_drift_through_the_dashboard_object():
    from context_compiler.dashboard.server import _DashboardDB
    with world() as dsn:
        db = _DashboardDB(dsn)
        with conn_of(dsn) as c:
            seed(c)
        alerts = db.check_eval_drift(now=NOW)
        assert [a["client"] for a in alerts] == ["codex"]
        assert db.record_quality_alert(alerts[0]) is True
        assert db.query_quality_alerts(limit=5)[0]["metric"] == "answer_correctness"


def test_the_alert_listing_is_scoped_to_the_request_workspace_and_labels_org_wide_views():
    from context_compiler.dashboard import scope
    from context_compiler.dashboard.server import _DashboardDB
    with world() as dsn:
        db = _DashboardDB(dsn)
        assert db.record_quality_alert(_alert(workspace_id="ws_a", agent_id="agent-a"))
        assert db.record_quality_alert(_alert(workspace_id="ws_b", agent_id="agent-b"))
        assert db.record_quality_alert({"agent_id": "cbe-agent", "recent_avg": 0.5, "baseline_avg": 0.8, "delta_pct": 37.5, "recent_count": 10,
                                        "baseline_count": 10, "window_minutes": 60, "baseline_hours": 24})
        def listing(sc):
            tok = scope._scope.set(sc)
            try:
                return db.query_quality_alerts(limit=50)
            finally:
                scope._scope.reset(tok)
        a = listing({"workspace": "ws_a", "all": False, "org_wide": False, "namespaces": []})
        assert sorted(r["agent_id"] for r in a) == ["agent-a", "cbe-agent"], "ws_b's judged-score alert is not shown to ws_a"
        assert "ws_b" not in str(a)
        b = listing({"workspace": "ws_b", "all": False, "org_wide": False, "namespaces": []})
        assert sorted(r["agent_id"] for r in b) == ["agent-b", "cbe-agent"]
        org = listing({"workspace": "ws_a", "all": False, "org_wide": True, "namespaces": []})
        assert sorted(r["agent_id"] for r in org) == ["agent-a", "agent-b", "cbe-agent"]
        assert {r["agent_id"]: r["workspace_id"] for r in org} == {"agent-a": "ws_a", "agent-b": "ws_b", "cbe-agent": ""}, "an org-wide view sees the workspace"
        assert len(db.query_quality_alerts(limit=50)) == 3, "no scope (a local install) lists everything"


def test_the_periodic_check_reads_every_workspace_through_the_system_connection():
    from context_compiler.dashboard.server import _DashboardDB
    with world() as dsn:
        db = _DashboardDB(dsn)
        with conn_of(dsn) as c:
            seed(c)
            put(c, "codex", "agent-z", "m", 0.9, 48, ws="ws_b", n=25)
            put(c, "codex", "agent-z", "m", 0.5, 3, ws="ws_b", n=22)
        used = []
        orig = db._system_connection
        db._system_connection = lambda *a, **k: used.append(1) or orig(*a, **k)
        alerts = db.check_eval_drift(now=NOW)
        assert used and sorted((a["workspace_id"], a["client"]) for a in alerts) == [("ws_a", "codex"), ("ws_b", "codex")]
