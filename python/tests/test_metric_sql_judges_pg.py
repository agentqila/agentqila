"""The eight judge catalogue metrics (anchors EvalScoreCreatedAt and JudgeExecCreatedAt) on a scratch Postgres: every metric
and every dimension the Rust matrix allows runs, the numbers equal what the execution log holds, an empty window gives no row
(the page reads "needs data", never 0) and a dimension the matrix does not offer is refused. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from _judge_world import jworld
from _scratch_pg import requires_postgres

pytestmark = requires_postgres

JUDGE_METRICS = ["judge_score_mean", "judge_pass_rate", "judge_runs_scored", "judge_coverage", "judge_spend_usd", "judge_executions",
                 "judge_error_rate", "judge_agreement_kappa"]
T = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
WIN = {"since": T - timedelta(days=1), "until": T + timedelta(days=1)}


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def seed(c):
    ex = "INSERT INTO cc_judge_executions (workspace_id, run_id, judge_id, judge_version, rule_id, trigger, state, skip_code, cost_usd, agent, application_id, model_returned, created_at) VALUES (%s,%s,%s,1,%s,'rule',%s,%s,%s,%s,%s,'m1',%s)"
    rows = [("ws_a", "r1", "jA", "rule1", "done", "", 0.04, "bot", "app1"), ("ws_a", "r2", "jA", "rule1", "done", "", 0.06, "bot", "app1"),
            ("ws_a", "r3", "jA", "rule1", "failed", "", 0.0, "bot", "app1"), ("ws_a", "r4", "jA", "rule1", "skipped_budget", "rule_cap", 0.0, "bot", "app1"),
            ("ws_a", "r5", "jB", "rule2", "done", "", 0.10, "other", "app2"), ("ws_b", "r6", "jA", "ruleX", "done", "", 9.0, "zzz", "app9")]
    for r in rows:
        c.execute(ex, (*r, T))
    sc = ("INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, pass, unscored, judge_model, judge_provider, rubric_id, rubric_version, dataset_id, "
          "dataset_version, cost_usd, client, agent, judge_id, judge_version, rule_id, execution_id, created_at) VALUES (%s,'prod-x',%s,%s,%s,%s,%s,'m','stub','x',1,'d','v',0,'c',%s,%s,1,%s,%s,%s)")
    for ws, item, metric, score, passed, unsc, agent, jid, rule, eid in [
            ("ws_a", "r1", "a", 1.0, True, False, "bot", "jA", "rule1", 1), ("ws_a", "r2", "a", 0.5, False, False, "bot", "jA", "rule1", 2),
            ("ws_a", "r5", "b", 0.75, True, False, "other", "jB", "rule2", 5), ("ws_a", "r7", "a", None, None, True, "bot", "jA", "rule1", None)]:
        c.execute(sc, (ws, item, metric, score, passed, unsc, agent, jid, rule, eid, T))
    for i in range(30):  # 30 labels of judge A (slug 'a') in agreement: enough for a kappa
        c.execute("INSERT INTO cc_eval_labels (workspace_id, run_id, item_id, metric, rubric_id, rubric_version, judge_model, kind, judge_label, human_label, labeller, created_at) "
                  "VALUES ('ws_a','prod-x',%s,'a','a',1,'m','binary',%s,%s,'h',%s)", (f"l{i}", i % 2, i % 2, T))
    for i in range(5):  # judge B has too few
        c.execute("INSERT INTO cc_eval_labels (workspace_id, run_id, item_id, metric, rubric_id, rubric_version, judge_model, kind, judge_label, human_label, labeller, created_at) "
                  "VALUES ('ws_a','prod-x',%s,'b','b',1,'m','binary',%s,%s,'h',%s)", (f"m{i}", i % 2, i % 2, T))
    for jid, slug in (("jA", "a"), ("jB", "b")):
        c.execute("INSERT INTO cc_judges (judge_id, slug, name, scope_kind, scope_id, org_id) VALUES (%s,%s,%s,'workspace','ws_a','org_t')", (jid, slug, slug))


def run_metric(c, metric, dimension="none", filters=None, scoped=False, window=WIN, params=None):
    from context_compiler import metric_sql as ms
    p = ms.plan(metric, dimension, filters, scoped, {"since": "%(since)s", "until": "%(until)s"})
    args = {**window, **(params or {})}
    for k, v in (filters or {}).items():
        args[f"f_{k}"] = v
    return ms.run(c, p, args)


def values(rows):
    return {r["key"]: r["value"] for r in rows}


def test_every_judge_metric_and_every_allowed_dimension_runs():
    import psycopg
    from context_compiler import metric_defs as md
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            seed(c)
            for m in JUDGE_METRICS:
                for dim in md.definition(m)["dimensions"]:
                    run_metric(c, m, dim)  # no SQL error for any cell of the matrix


def test_numbers_equal_the_execution_log_and_scores():
    import psycopg
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            seed(c)
            log = c.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM cc_judge_executions").fetchone()[0]
            assert abs(values(run_metric(c, "judge_spend_usd"))[""] - log) < 1e-9
            assert values(run_metric(c, "judge_spend_usd", "judge")) == pytest.approx({"jA": 9.10, "jB": 0.10})
            assert values(run_metric(c, "judge_executions", "state")) == {"done": 4, "failed": 1, "skipped_budget": 1}
            assert values(run_metric(c, "judge_executions", "skip_code")) == {"none": 5, "rule_cap": 1}
            assert values(run_metric(c, "judge_error_rate", "judge"))["jA"] == pytest.approx(1 / 4)  # failed / (done x3 + failed) of jA
            assert values(run_metric(c, "judge_coverage", "rule"))["rule1"] == pytest.approx(2 / 4)  # 2 done of 4 queued
            assert values(run_metric(c, "judge_score_mean", "judge")) == pytest.approx({"jA": 0.75, "jB": 0.75})  # the unscored row is not a zero
            assert values(run_metric(c, "judge_runs_scored", "judge")) == {"jA": 2, "jB": 1}
            assert values(run_metric(c, "judge_pass_rate", "judge")) == pytest.approx({"jA": 0.5, "jB": 1.0})
            assert values(run_metric(c, "judge_score_mean", "agent", {"judge": ["jA"]})) == pytest.approx({"bot": 0.75})
            assert values(run_metric(c, "judge_spend_usd", "application"))["app1"] == pytest.approx(0.10)
            assert values(run_metric(c, "judge_spend_usd", "model")) == pytest.approx({"m1": 9.20})


def test_scope_keeps_one_workspace():
    import psycopg
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            seed(c)
            rows = run_metric(c, "judge_spend_usd", "none", scoped=True, params={"scope_workspaces": ["ws_a"]})
            assert values(rows)[""] == pytest.approx(0.20)  # ws_b's $9 is not in it
            assert values(run_metric(c, "judge_executions", "none", scoped=True, params={"scope_workspaces": ["ws_b"]})) == {"": 1}


def test_an_empty_window_gives_no_row_never_zero():
    import psycopg
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            seed(c)
            far = {"since": T + timedelta(days=30), "until": T + timedelta(days=31)}
            for m in JUDGE_METRICS:
                assert run_metric(c, m, "none", window=far) == [], m


def test_kappa_needs_enough_labels_and_the_matrix_refuses_what_it_cannot_compute():
    import psycopg
    from context_compiler import metric_sql as ms
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            seed(c)
            k = values(run_metric(c, "judge_agreement_kappa", "judge"))
            assert k == {"jA": pytest.approx(1.0)}  # judge B has 5 labels: no figure, so "needs data"
    for bad in (("judge_agreement_kappa", "day"), ("judge_spend_usd", "state"), ("judge_executions", "client"), ("judge_score_mean", "model")):
        with pytest.raises(ms.UnsupportedMetric):
            ms.plan(*bad)
    with pytest.raises(ms.UnsupportedMetric):
        ms.plan("judge_executions", "none", {"agent": ["x"]})
