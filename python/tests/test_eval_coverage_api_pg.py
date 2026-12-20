"""Coverage settings and pipeline routes (phase E8) on a scratch Postgres: the exact refusals, audit-first, who may write,
the live estimate for unsaved values, status, retry and the per-run jobs; the erase list covers the queue. A small app with
the real routes. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from _e8_world import KEY_ENV, T0, WS, Db, jobs, q, seed_run, world  # noqa: E402
from _scratch_pg import requires_postgres  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.setenv(KEY_ENV, "test-key")


pytestmark = requires_postgres


def app_for(dsn, workers=None):
    from context_compiler import eval_pipeline_api
    app = FastAPI()
    audit = []

    def scoped(request, write=False):
        if write and request.headers.get("x-perms", "read") != "config":
            return None, JSONResponse({"error": "needs workspace admin and config"}, status_code=403)
        return request.headers.get("x-ws", WS), None

    async def strict(actor, action, resource, request, detail=""):
        if getattr(app.state, "audit_down", False):
            raise RuntimeError("down")
        audit.append((actor, action, resource, detail))

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = {"sub": request.headers.get("x-user", "alice")}
        return await call_next(request)

    eval_pipeline_api.register_routes(app, lambda: Db(dsn), strict, scoped, lambda ws: ("standard", True, "content"), lambda: workers)
    return TestClient(app), audit, app


ADMIN = {"x-perms": "config"}


def test_view_shows_settings_metric_table_estimate_and_judging():
    with world() as (dsn, w, judge, clock):
        seed_run(dsn, ended=T0)
        c, audit, app = app_for(dsn, w)
        v = c.get("/api/settings/evaluation/coverage").json()
        assert v["values"]["coverage_mode"] == "all" and v["judging"]["effective"] == "content" and v["price"]["known"] is True
        ids = [m["id"] for m in v["metrics"]]
        assert ids == ["faithfulness", "groundedness", "answer_relevancy", "completeness", "context_relevance", "hallucination_judged", "plan_adherence"]
        assert next(m for m in v["metrics"] if m["id"] == "faithfulness")["needs"] == ["response", "retrieval_context"]
        assert "per day at current traffic" in v["estimate"]["headline"] and v["estimate"]["lines"][0]["metric"] == "answer_relevancy"
        assert v["can_edit"] is False and v["errors"] == [] and v["modes"] == ["off", "sample", "budget", "all"]
        assert c.get("/api/settings/evaluation/coverage", headers=ADMIN).json()["can_edit"] is True


def test_preview_estimates_unsaved_values_and_lists_refusals_without_writing():
    with world() as (dsn, w, judge, clock):
        c, audit, app = app_for(dsn, w)
        pv = json.dumps({"coverage_mode": "all", "budget_daily_usd": "", "coverage_metrics": "faithfulness,groundedness"})
        v = c.get("/api/settings/evaluation/coverage", params={"preview": pv}).json()
        assert v["values"]["coverage_mode"] == "all" and v["errors"][0].startswith("Evaluating every run needs a spend ceiling")
        assert len(v["estimate"]["lines"]) == 1  # one pass feeds both
        assert c.get("/api/settings/evaluation/coverage").json()["values"]["budget_daily_usd"] == "50"  # nothing was written
        assert c.get("/api/settings/evaluation/coverage", params={"preview": "[1]"}).status_code == 400


def test_put_refuses_with_exact_reasons_and_audits_first():
    with world() as (dsn, w, judge, clock):
        c, audit, app = app_for(dsn, w)
        assert c.put("/api/settings/evaluation/coverage", json={"values": {"coverage_mode": "sample"}}).status_code == 403  # not admin
        r = c.put("/api/settings/evaluation/coverage", json={"values": {"budget_daily_usd": ""}}, headers=ADMIN)  # all, no ceiling
        assert r.status_code == 422 and r.json()["error"] == "coverage_not_allowed" and r.json()["errors"][0].startswith("Evaluating every run needs a spend ceiling")
        assert audit == []  # a refused change is answered before anything is audited
        r = c.put("/api/settings/evaluation/coverage", json={"values": {"coverage_mode": "sample", "coverage_sample_rate": "10",
                  "metric_overrides": json.dumps({"faithfulness": {"coverage": "sample", "sample_rate": 20}})}}, headers=ADMIN)
        assert r.status_code == 422 and r.json()["errors"] == ["faithfulness: sample rate 20% is above the workspace sample rate 10%; a metric can only be narrowed."]
        r = c.put("/api/settings/evaluation/coverage", json={"values": {"coverage_mode": "everything", "nope": "1"}}, headers=ADMIN)
        assert r.status_code == 422 and any("coverage_mode: must be one of" in e for e in r.json()["errors"]) and "nope: not_editable" in r.json()["errors"]
        app.state.audit_down = True
        r = c.put("/api/settings/evaluation/coverage", json={"values": {"coverage_mode": "sample"}}, headers=ADMIN)
        assert r.status_code == 503 and c.get("/api/settings/evaluation/coverage").json()["values"]["coverage_mode"] == "all"  # nothing applied
        app.state.audit_down = False
        r = c.put("/api/settings/evaluation/coverage", json={"values": {"coverage_mode": "budget", "budget_priority": "failures_first", "budget_monthly_usd": "20"}}, headers=ADMIN)
        assert r.status_code == 200 and r.json()["values"]["coverage_mode"] == "budget" and r.json()["values"]["budget_priority"] == "failures_first"
        assert [a[1] for a in audit] == ["evaluation_coverage_change"] and "failures_first" in audit[0][3]


def test_all_without_a_ceiling_needs_the_acknowledged_estimate():
    with world() as (dsn, w, judge, clock):
        c, audit, app = app_for(dsn, w)
        body = {"coverage_mode": "all", "budget_daily_usd": "", "no_ceiling_confirmed": "on"}
        r = c.put("/api/settings/evaluation/coverage", json={"values": body}, headers=ADMIN)
        assert r.status_code == 422 and "needs the acknowledged estimate" in r.json()["errors"][0]
        r = c.put("/api/settings/evaluation/coverage", json={"values": {**body, "no_ceiling_ack_usd": "0.01"}}, headers=ADMIN)
        assert r.status_code == 200, r.text  # an empty workspace estimates $0: 0.01 covers it


def test_unknown_price_refuses_any_mode_but_off():
    with world(judging={"judge_price_in": "", "judge_price_out": ""}, coverage={"coverage_mode": "off"}) as (dsn, w, judge, clock):
        c, audit, app = app_for(dsn, w)
        r = c.put("/api/settings/evaluation/coverage", json={"values": {"coverage_mode": "sample"}}, headers=ADMIN)
        assert r.status_code == 422 and "price per million tokens" in r.json()["errors"][0]
        v = c.get("/api/settings/evaluation/coverage").json()
        assert v["estimate"]["error"] and v["price"]["known"] is False


def test_status_retry_and_jobs_of_a_run():
    with world(coverage={"worker_concurrency": "1", "coverage_metrics": "answer_relevancy,plan_adherence"}) as (dsn, w, judge, clock):
        ok = seed_run(dsn)
        c, audit, app = app_for(dsn, w)
        judge.mode = "down"
        w.tick()
        s = c.get("/api/eval/pipeline/status").json()
        assert s["queue"]["depth"] >= 1 and s["workers"]["concurrency"] == 1 and s["coverage_mode"] == "all"
        assert c.post("/api/eval/pipeline/retry").status_code == 403
        j = c.get("/api/eval/jobs", params={"run_id": ok}).json()
        by = {x["metric"]: x for x in j["jobs"]}
        assert by["plan_adherence"]["state"] == "skipped_not_measurable" and by["plan_adherence"]["reason"] == "not_measurable_no_plan"
        assert by["answer_relevancy"]["state"] == "queued" and by["answer_relevancy"]["attempts"] == 1
        assert j["selected"] == ["answer_relevancy", "plan_adherence"] and j["units"]["groundedness"] == "faithfulness"
        assert c.get("/api/eval/jobs").status_code == 422
        q(dsn, "UPDATE cc_eval_jobs SET state = 'dead' WHERE metric = 'answer_relevancy'")
        r = c.post("/api/eval/pipeline/retry", headers=ADMIN)
        assert r.json() == {"requeued": 1} and audit[-1][1] == "evaluation_pipeline_retry"
        judge.mode = "ok"
        from datetime import datetime, timedelta, timezone
        clock[0] = datetime.now(timezone.utc) + timedelta(minutes=1)  # the route stamps the retry with the wall clock
        w.tick()
        j = c.get("/api/eval/jobs", params={"run_id": ok}).json()
        assert {x["metric"]: x["state"] for x in j["jobs"]}["answer_relevancy"] == "done" and j["scores"][0]["score"] is not None


def test_workspace_erase_covers_the_queue():
    import psycopg
    from context_compiler import workspace_erase as we
    with world() as (dsn, w, judge, clock):
        seed_run(dsn)
        w.tick()
        assert len(jobs(dsn)) == 1
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("BEGIN")
            out = we.erase_workspace_data(c, WS)
            c.execute("COMMIT")
        assert out["cc_eval_jobs"] == 1 and jobs(dsn) == []
