"""Eval runner on Postgres (plan 2026-11-07, Task 6): the `cc_eval_*` block applies, the schema itself refuses an
incomplete score row (E3), a run resumes without re-charging, and a capped run keeps partial results.
Needs CC_TEST_POSTGRES_DSN (a scratch database is created and dropped per test)."""
from __future__ import annotations

import contextlib
import json

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er

pytestmark = requires_postgres
ON = {"eval.judge_content": "on"}


def test_legacy_ownership_migration_is_idempotent_and_preserves_results(tmp_path):
    with store() as (s, connection):
        ds, cfg = setup(tmp_path, ej.StubRubricJudge(), n=1)
        run_id = er.start_run(s, cfg)
        er.run(s, run_id, cfg)
        scores = s.list_scores(run_id)
        with connection() as c:
            c.execute('ALTER TABLE cc_eval_datasets DROP COLUMN namespace_id CASCADE')
            c.execute('ALTER TABLE cc_eval_runs DROP COLUMN namespace_id CASCADE')
            er.ensure_schema(c)
            er.ensure_schema(c)
        assert s.get_run(run_id)['namespace_id'] == 'ns_unassigned'
        assert s.get_dataset(ds.name).meta['namespace_id'] == 'ns_unassigned'
        assert s.list_scores(run_id) == scores
        assert er.PgStore(connection, namespaces=['ns_unassigned']).get_run(run_id) is not None
        assert er.PgStore(connection, namespaces=['ns_hidden']).get_run(run_id) is None


def test_two_replicas_reserve_one_remaining_monthly_call(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    with store() as (s, conn):
        _, cfg = setup(tmp_path, Priced(.004), n=1, budget_usd=.006)
        cfg.env = {"CC_EVAL_MONTH_CAP_USD": ".006"}
        ids = [er.start_run(s, cfg), er.start_run(s, cfg)]
        barrier = threading.Barrier(2)
        def reserve(run_id):
            replica = er.PgStore(conn)
            barrier.wait()
            return replica.reserve_cost(run_id, .004, .006)
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(reserve, ids))
        assert sum(value is not None for value in result) == 1
        assert s.month_spent_usd("default") == pytest.approx(.004)


@contextlib.contextmanager
def store():
    import psycopg
    with scratch_dsn("cc_eval") as dsn:
        with psycopg.connect(dsn, autocommit=True) as boot:
            er.ensure_schema(boot)
            er.ensure_schema(boot)  # idempotent

        @contextlib.contextmanager
        def conn():
            with psycopg.connect(dsn, autocommit=True) as c:
                yield c
        yield er.PgStore(conn), conn


class Priced:
    live, name, provider = True, "fake-judge", "fake"

    def __init__(self, cost):
        self.cost, self.calls, self.policy = cost, 0, ej.JudgePolicy(ON, "standard", {})

    def estimate_cost(self, n):
        return self.cost

    def score(self, rubric, *, input, output, expected="", context=()):
        self.calls += 1
        return ej.JudgeReply('{"score": 4, "reason": "ok"}', rubric.id, rubric.version, 1, 1, self.cost, True)


def setup(tmp_path, judge, n=6, **kw):
    ds = ed.from_items("golden", [{"item_id": f"i{i}", "input": f"q{i}", "expected_output": f"a{i}"} for i in range(n)])
    p = tmp_path / "o.jsonl"
    p.write_text("".join(json.dumps({"item_id": i["item_id"], "output": i["expected_output"]}) + "\n" for i in ds.items), encoding="utf-8")
    return ds, er.EvalConfig(dataset=ds, target=er.RecordedTarget(p), judge=judge, metrics=["answer_correctness"], env={},
                             git_sha="abc", **kw)


def test_schema_refuses_an_incomplete_score_row(tmp_path):
    import psycopg
    with store() as (_s, conn):
        with conn() as c:
            with pytest.raises(psycopg.errors.CheckViolation):
                c.execute("""INSERT INTO cc_eval_scores (run_id,item_id,metric,score,unscored,judge_model,judge_provider,rubric_id,
                             rubric_version,dataset_id,dataset_version,cost_usd) VALUES ('r','i','m',1.0,false,'','p','r',1,'d','v',0)""")
            with pytest.raises(psycopg.errors.CheckViolation):  # scored and unscored at once
                c.execute("""INSERT INTO cc_eval_scores (run_id,item_id,metric,score,unscored,judge_model,judge_provider,rubric_id,
                             rubric_version,dataset_id,dataset_version,cost_usd) VALUES ('r','i','m',1.0,true,'j','p','r',1,'d','v',0)""")


def test_run_stores_every_e3_field_and_resume_recharges_nothing(tmp_path):
    with store() as (s, conn):
        judge = Priced(0.001)
        ds, cfg = setup(tmp_path, judge, budget_usd=1.0, run_id="r1")
        res = er.run(s, er.start_run(s, cfg), cfg)
        assert res["status"] == "complete" and res["scored"] == 6 and judge.calls == 6
        rows = s.list_scores("r1")
        assert len(rows) == 6 and all(r[k] not in (None, "") for r in rows for k in er.SCORE_REQUIRED)
        assert {(r["judge_model"], r["rubric_id"], r["rubric_version"], r["dataset_id"], r["dataset_version"]) for r in rows} == \
            {("fake-judge", "answer_correctness", 1, "golden", ds.version)}
        again = er.run(s, "r1", cfg)
        assert judge.calls == 6 and again["calls"] == 0 and again["spend_usd"] == res["spend_usd"]
        run = s.get_run("r1")
        assert run["status"] == "complete" and run["spend_usd"] == pytest.approx(0.006) and run["judge_model"] == "fake-judge"
        assert s.month_spent_usd("default") == pytest.approx(0.006)
        with conn() as c:
            assert c.execute("SELECT count(*) FROM cc_eval_items").fetchone()[0] == 6
            assert c.execute("SELECT count(*) FROM cc_eval_datasets").fetchone()[0] == 1
        rep = er.report(s, "r1", fail_under=0.5)
        assert rep["aggregates"][0]["mean"] == 0.75 and rep["gate"]["pass"] is True


def test_cap_stops_a_run_capped_with_partial_results_in_postgres(tmp_path):
    with store() as (s, _conn):
        judge = Priced(0.004)
        _ds, cfg = setup(tmp_path, judge, budget_usd=0.01, run_id="cap")
        res = er.run(s, er.start_run(s, cfg), cfg)
        assert res["status"] == "capped" and judge.calls == 2 and s.get_run("cap")["status"] == "capped"
        assert len(s.list_scores("cap")) == 2 and s.get_run("cap")["spend_usd"] == pytest.approx(0.008)


def test_sealed_run_stores_scores_without_content_in_postgres(tmp_path):
    with store() as (s, conn):
        ds2 = ed.from_items("g2", [{"item_id": "a", "input": "q", "expected_output": "a", "check": {"type": "exact", "expected": "a"}}])
        p = tmp_path / "o2.jsonl"
        p.write_text(json.dumps({"item_id": "a", "output": "a"}) + "\n", encoding="utf-8")
        cfg2 = er.EvalConfig(dataset=ds2, target=er.RecordedTarget(p), metrics=["reference_check"], privacy_mode="sealed",
                             run_id="sealed", env={}, git_sha="")
        er.run(s, er.start_run(s, cfg2), cfg2)
        with conn() as c:
            assert c.execute("SELECT output FROM cc_eval_outputs").fetchone()[0] is None
            assert c.execute("SELECT score, reason FROM cc_eval_scores").fetchone() == (1.0, None)


def test_a_store_never_reads_another_workspaces_run_scores_or_baseline(tmp_path):
    import psycopg
    with store() as (_s, conn):
        a, b = er.PgStore(conn, workspace_id="ws_a"), er.PgStore(conn, workspace_id="ws_b")
        ds, cfg = setup(tmp_path, ej.StubRubricJudge(), run_id="run-a", workspace_id="ws_a")
        er.run(a, er.start_run(a, cfg), cfg)
        assert a.get_run("run-a") and len(a.list_scores("run-a")) == 6
        assert b.get_run("run-a") is None and b.list_scores("run-a") == [] and b.get_output("run-a", "i0") is None
        _ds, cfg_b = setup(tmp_path, ej.StubRubricJudge(), run_id="run-b", workspace_id="ws_b")
        er.run(b, er.start_run(b, cfg_b), cfg_b)
        with pytest.raises(KeyError):
            er.report(b, "run-b", baseline="run-a")  # B cannot use A's run as a baseline
        assert er.report(a, "run-a")["aggregates"][0]["n"] == 6
        with conn() as c:  # every row of the five tables carries its own workspace
            for t in ("cc_eval_datasets", "cc_eval_items", "cc_eval_runs", "cc_eval_outputs", "cc_eval_scores"):
                assert {r[0] for r in c.execute(f"SELECT DISTINCT workspace_id FROM {t}").fetchall()} == {"ws_a", "ws_b"}, t
        with pytest.raises(ValueError):
            er.start_run(b, cfg)  # a config for another workspace is refused, not recorded under the wrong one


def test_an_older_database_without_workspace_id_migrates_in_place(tmp_path):
    import psycopg
    with scratch_dsn("cc_evalmig") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("CREATE TABLE cc_eval_outputs (run_id TEXT NOT NULL, item_id TEXT NOT NULL, output TEXT, context JSONB, "
                      "tool_calls JSONB, steps INTEGER, error TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (run_id, item_id))")
            c.execute("CREATE TABLE cc_eval_scores (run_id TEXT NOT NULL, item_id TEXT NOT NULL, metric TEXT NOT NULL, score DOUBLE PRECISION, "
                      "pass BOOLEAN, unscored BOOLEAN NOT NULL DEFAULT FALSE, unscored_code TEXT, reason TEXT, judge_model TEXT NOT NULL, "
                      "judge_provider TEXT NOT NULL, rubric_id TEXT NOT NULL, rubric_version INTEGER NOT NULL, dataset_id TEXT NOT NULL, "
                      "dataset_version TEXT NOT NULL, cost_usd DOUBLE PRECISION NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
                      "PRIMARY KEY (run_id, item_id, metric), CHECK (NOT unscored OR score IS NULL))")
            c.execute("INSERT INTO cc_eval_outputs (run_id, item_id) VALUES ('r', 'i')")
            er.ensure_schema(c)
            er.ensure_schema(c)
            for t in ("cc_eval_datasets", "cc_eval_items", "cc_eval_runs", "cc_eval_outputs", "cc_eval_scores"):
                assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = %s AND column_name = 'workspace_id'",
                                 (t,)).fetchone()[0] == 1, t
            assert c.execute("SELECT workspace_id FROM cc_eval_outputs").fetchone()[0] == "default"
            with pytest.raises(psycopg.errors.CheckViolation):  # a scored cell with no score is refused by the database
                c.execute("INSERT INTO cc_eval_scores (run_id,item_id,metric,score,unscored,judge_model,judge_provider,rubric_id,rubric_version,"
                          "dataset_id,dataset_version,cost_usd) VALUES ('r','i','m',NULL,false,'j','p','r',1,'d','v',0)")


def test_a_planted_secret_in_retrieved_context_is_not_stored_in_postgres(tmp_path):
    key = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"
    with store() as (s, conn):
        ds = ed.from_items("g", [{"item_id": "a", "input": "q", "expected_output": "e"}])
        cfg = er.EvalConfig(dataset=ds, metrics=["step_efficiency"], env={}, git_sha="", run_id="ctx",
                            target=er.CallableTarget(lambda x: {"output": "o", "context": [f"doc {key}"],
                                                                "tool_calls": [{"name": "t", "args": {"k": key}}]}))
        er.run(s, er.start_run(s, cfg), cfg)
        with conn() as c:
            row = c.execute("SELECT context::text, tool_calls::text, output FROM cc_eval_outputs").fetchone()
        assert key not in " ".join(x or "" for x in row) and "REDACTED" in row[0]
